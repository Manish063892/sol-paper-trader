#!/usr/bin/env python3
"""
Solana memecoin PAPER-trading engine (simulation only).

Nothing here signs, sends or broadcasts a transaction. There is no wallet and no
private key anywhere. "Buys" and "sells" are bookkeeping entries priced from real
public market data (Jupiter quotes where available, DexScreener otherwise), with
fees and slippage deducted.

Runs as a loop for --run-seconds, saving state to <data-dir>/state.json and
(optionally) committing it to git so a dashboard can read it.
"""
import argparse
import json
import math
import os
import random
import re
import statistics
import subprocess
import sys
import time
import traceback
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

# ----------------------------------------------------------------------------
# Config
# ----------------------------------------------------------------------------
INITIAL_CAPITAL = 300.0
EXPERIMENT_HOURS = 24.0
SOL_MINT = "So11111111111111111111111111111111111111112"
USDC_MINT = "EPjFWdd5AufqSSqeM2qN1xzybapC8G4wEGGkZwyTDt1v"

TICK_SEC = 15                # micro-trade scan + micro position checks
PRICE_LOOP_SEC = 60          # refresh swing positions + risk checks
DISCOVERY_EVERY_SEC = 180    # full scan for new opportunities
COMMIT_EVERY_SEC = 300       # push state for the dashboard

# --- Execution cost model: a Phantom wallet swap (Jupiter-routed) -----------------
# Sources (checked Dec 19, 2026):
#  * Phantom help centre: 0.85% aggregator fee on swaps.
#  * Solana docs: base fee 5,000 lamports per signature; priority fee = CU price x CU limit.
#  * Pump.fun fee schedule (via BloFin, CryptoBriefing): bonding curve 1.25% (0.95% protocol +
#    0.30% creator); 0.45% app/web platform fee since Oct 17, 2026; PumpSwap pool fee
#    0.30%-1.25% by market cap. Pool / curve fees are inside the Jupiter quote's output.
PHANTOM_FEE = 0.0085         # Phantom's fee on a swap, buy and sell
PUMPFUN_APP_FEE = 0.0045     # pump.fun app/web platform fee (since Oct 17, 2026), used when the best route is pump.fun's own pool
PUMP_LABELS = {"Pump.fun Amm", "Pump.fun"}
BASE_FEE_LAMPORTS = 5000     # one signature
SWAP_CU_LIMIT = 300000       # compute-unit limit a wallet typically requests for a routed swap
PRIORITY_FLOOR_SOL = 0.0001  # wallets' "auto" priority fee rarely goes lower on busy memecoin pools
PRIORITY_CAP_SOL = 0.005
PRIORITY_FALLBACK_SOL = 0.0005   # used when the live fee sample is unavailable
ATA_RENT_SOL = 0.00203928    # token-account rent, locked on first buy, returned when the account is closed
DELAY_RANGE = (2.0, 6.0)     # seconds between decision and the transaction landing
DROP_RATE = 0.05             # share of transactions that never land (expired blockhash); no fee charged
SLIP_BUY = 0.03              # slippage tolerance on buys (min-out vs the quote you saw)
SLIP_SELL = 0.05             # on normal sells
SLIP_STOP = 0.10             # on stop-loss / risk exits (sell at almost any price)
FALLBACK_COST = 0.021        # valuation only: pool fee + Phantom fee + impact when no quote

RISK = {
    "max_open": 5,
    "max_invested_frac": 0.70,     # keep >= 30% cash
    "base_frac": 0.08,             # 8% of equity per position at score 70
    "min_frac": 0.05,
    "max_frac": 0.12,
    "max_liq_frac": 0.015,         # never more than 1.5% of pool liquidity
    "halt_equity_frac": 0.70,      # stop new entries below 70% of the original $300 (needs a person to restart)
    "flatten_equity_frac": 0.65,   # close everything below 65% of the original $300
    "loss_streak_pause": 5,
    "pause_minutes": 30,
    "day_loss_frac": 0.08,         # equity down 8% from its 24h high: pause entries 3 h
    "day_pause_minutes": 180,
    "cooldown_minutes": 120,       # no re-entry into same token after exit
    "min_trade_usd": 10.0,
}

EXITS = {
    "default": {"stop": 0.15, "tp1": 0.35, "tp1_frac": 0.5, "tp2": 1.00, "tp2_frac": 0.5,
                 "trail": 0.18, "trail_arm": 0.20, "time_h": 4.0, "time_min_gain": 0.05, "max_h": 10.0},
    "EARLY":   {"stop": 0.18, "tp1": 0.40, "tp1_frac": 0.5, "tp2": 1.20, "tp2_frac": 0.5,
                 "trail": 0.22, "trail_arm": 0.25, "time_h": 3.0, "time_min_gain": 0.05, "max_h": 8.0},
}

STRATEGIES = {
    "MOMO": "Momentum continuation: established token, rising price on accelerating volume and net buying; enters on a pause, not a spike.",
    "EARLY": "Early launch breakout: young pool (15 min to 8 h) with deep-enough liquidity, many unique buyers and clean contract checks.",
    "DIP": "Pullback in an uptrend: strong 6h/24h trend, short 1h dip, and a 5m bounce with buyers returning.",
    "ATTN": "Attention + volume: token recently paid for DexScreener promotion or a profile, AND shows real volume/buying. Paid promotion alone is never a reason.",
}

# ----------------------------------------------------------------------------
# Micro trades and strategy versions (pre-registered; the engine never invents new rules)
# ----------------------------------------------------------------------------
MICRO = {"max_open": 8, "frac": 0.05, "min_usd": 12.0, "max_usd": 18.0, "max_liq_frac": 0.008, "min_liq": 60000}
MICRO_COOLDOWN_MIN = 10


def _mx(stop, tp, arm, trail, minutes):
    return {"stop": stop, "tp1": tp, "tp1_frac": 1.0, "tp2": 99.0, "tp2_frac": 1.0, "trail": trail,
            "trail_arm": arm, "time_h": minutes / 60, "time_min_gain": 99.0, "max_h": minutes / 60}


VERSIONS = {
    # swing strategies: same entry rules as the first 24 h, now with realistic Phantom fills
    "MOMO": [{"v": 2, "kind": "swing", "exits": EXITS["default"], "entry": {},
              "note": "Same rules as v1; v2 starts with realistic Phantom fills."}],
    "EARLY": [{"v": 2, "kind": "swing", "exits": EXITS["EARLY"], "entry": {},
               "note": "Same rules as v1; v2 starts with realistic Phantom fills."}],
    "DIP": [{"v": 2, "kind": "swing", "exits": EXITS["default"], "entry": {},
             "note": "Same rules as v1; v2 starts with realistic Phantom fills."}],
    "ATTN": [{"v": 2, "kind": "swing", "exits": EXITS["default"], "entry": {},
              "note": "Same rules as v1; v2 starts with realistic Phantom fills."}],
    # micro strategies (set 2, Dec 19): more frequent entries on liquid pools, trailing exits to lock in small wins
    "BURST": [
        {"v": 1, "kind": "micro", "exits": _mx(0.05, 0.07, 0.035, 0.025, 12),
         "entry": {"r3": [0.015, 0.08], "r1": 0.002, "bs": 1.2, "volx": 1.5, "h1": [-10, 60]},
         "note": "Fresh 3-minute push (+1.5% to +8%) still rising, buyers ahead 1.2:1, 5-minute volume 1.5x the hour's pace. Take profit +7%, stop -5%, trail 2.5% once +3.5%, out after 12 min."},
        {"v": 2, "kind": "micro", "exits": _mx(0.06, 0.10, 0.05, 0.035, 20),
         "entry": {"r3": [0.02, 0.10], "r1": 0.004, "bs": 1.5, "volx": 2.5, "h1": [0, 60]},
         "note": "Stronger push (1.5 buys per sell, 2.5x volume), wider exits: +10% / -6%, trail 3.5% once +5%, out after 20 min."},
    ],
    "PULLBACK": [
        {"v": 1, "kind": "micro", "exits": _mx(0.05, 0.06, 0.03, 0.02, 15),
         "entry": {"h1": [5, 80], "dd": [0.03, 0.10], "r1": 0.002, "bs": 1.0},
         "note": "Coin up 5-80% this hour dips 3-10% from its 10-minute high, then ticks up. +6% / -5%, trail 2% once +3%, out after 15 min."},
        {"v": 2, "kind": "micro", "exits": _mx(0.06, 0.09, 0.045, 0.03, 25),
         "entry": {"h1": [10, 80], "dd": [0.05, 0.14], "r1": 0.004, "bs": 1.15},
         "note": "Deeper dip (5-14%) in a stronger hour, wider exits: +9% / -6%, out after 25 min."},
    ],
    "VOLSPIKE": [
        {"v": 1, "kind": "micro", "exits": _mx(0.045, 0.06, 0.03, 0.02, 10),
         "entry": {"volx6": 3.0, "flat3": 0.025, "bs": 1.3},
         "note": "5-minute volume 3x its 6-hour pace while price has moved under 2.5% in 3 min, buyers ahead 1.3:1. +6% / -4.5%, trail 2% once +3%, out after 10 min."},
        {"v": 2, "kind": "micro", "exits": _mx(0.05, 0.09, 0.045, 0.03, 15),
         "entry": {"volx6": 5.0, "flat3": 0.02, "bs": 1.7},
         "note": "Bigger spike (5x, 1.7 buys per sell), wider exits: +9% / -5%, out after 15 min."},
    ],
    "TREND": [
        {"v": 1, "kind": "micro", "exits": _mx(0.04, 0.05, 0.025, 0.015, 15),
         "entry": {"h1": [3, 40], "h6": 0, "r3": [0.005, 0.03], "r1": 0.0, "bs": 1.15},
         "note": "Steady climber (up 3-40% this hour, up over 6 h) rising gently over 3 min with buyers ahead 1.15:1. +5% / -4%, trail 1.5% once +2.5%, out after 15 min."},
        {"v": 2, "kind": "micro", "exits": _mx(0.05, 0.08, 0.04, 0.025, 25),
         "entry": {"h1": [5, 40], "h6": 5, "r3": [0.01, 0.04], "r1": 0.002, "bs": 1.3},
         "note": "Stronger climber (6 h above +5%), wider exits: +8% / -5%, out after 25 min."},
    ],
}
MICRO_DESC = {
    "BURST": "Micro: ride a fresh 3-minute push that is still accelerating.",
    "PULLBACK": "Micro: buy a short pullback inside a strong hourly move once it turns back up.",
    "VOLSPIKE": "Micro: a sudden volume spike before price has moved.",
    "TREND": "Micro: join a steady climber on a gentle push, exit fast.",
}
SWING_PAUSE_NOTE = ("Paused Dec 19: Manish asked for many small trades and as few losses as possible; slow swing trades "
                    "gapped through their stops for the biggest losses so far.")
JUDGE = {"min_trades": 50, "early_trades": 20, "max_trades": 150, "confirm_trades": 50}
JUDGE_TEXT = ("Each version is judged only on its own closed trades, after all costs. "
              "It needs 50 trades before any verdict. Retired early if, after 20 trades, even the optimistic end of its "
              "95% range is below zero. At 50 trades: retired if the average trade loses money; an 'edge candidate' if the "
              "pessimistic end of the 95% range is above zero; otherwise it keeps running to 150 trades and is retired if it "
              "still hasn't shown an edge. An edge candidate must then stay profitable over 50 fresh trades to count as "
              "confirmed (on paper). When a version retires, the next pre-written version of that strategy starts from zero.")

NOT_MEME = {"WBTC", "WETH", "CBBTC", "ZEC", "USDG", "USD1", "PYUSD", "USDC", "USDT", "USDS", "USDE", "FDUSD", "EURC",
            "JITOSOL", "MSOL", "BSOL", "JUPSOL", "INF", "JUP", "RAY", "PYTH", "JTO", "ORCA", "HNT", "RENDER", "W", "DRIFT", "KMNO", "TNSR", "CASH"}

UA = "sol-paper-trader/1.0 (paper trading research bot)"


def now_ts():
    return time.time()


def iso(ts=None):
    return datetime.fromtimestamp(ts if ts is not None else time.time(), tz=timezone.utc).isoformat(timespec="seconds")


def fnum(x, default=None):
    try:
        if x is None:
            return default
        v = float(x)
        if math.isnan(v) or math.isinf(v):
            return default
        return v
    except (TypeError, ValueError):
        return default


# ----------------------------------------------------------------------------
# HTTP with per-host throttling and health tracking
# ----------------------------------------------------------------------------
class Http:
    MIN_GAP = {
        "api.dexscreener.com": 0.25,
        "api.geckoterminal.com": 2.2,   # ~30 req/min free tier
        "api.rugcheck.xyz": 1.0,
        "lite-api.jup.ag": 1.1,
        "www.reddit.com": 3.0,
        "api.mainnet-beta.solana.com": 0.3,
    }
    API_NAMES = {
        "api.dexscreener.com": "DexScreener",
        "api.geckoterminal.com": "GeckoTerminal",
        "api.rugcheck.xyz": "RugCheck",
        "lite-api.jup.ag": "Jupiter",
        "www.reddit.com": "Reddit",
        "api.mainnet-beta.solana.com": "Solana RPC",
    }

    def __init__(self, health, fetcher=None):
        self.last = {}
        self.health = health
        self.fetcher = fetcher  # test hook

    def _mark(self, host, ok, err=None):
        name = self.API_NAMES.get(host, host)
        apis = self.health.setdefault("apis", {})
        a = apis.setdefault(name, {"ok": None, "last_ok": None, "last_error": None, "fails": 0, "calls": 0})
        a["calls"] = a.get("calls", 0) + 1
        if ok:
            a["ok"] = True
            a["last_ok"] = iso()
            a["fails"] = 0
        else:
            a["ok"] = False
            a["fails"] = a.get("fails", 0) + 1
            a["last_error"] = f"{iso()} {str(err)[:160]}"

    def post_json(self, url, payload, timeout=15):
        host = urllib.parse.urlparse(url).hostname
        if self.fetcher:
            try:
                data = self.fetcher(url, payload)
                self._mark(host, data is not None, None if data is not None else "no data")
                return data
            except Exception as e:  # noqa
                self._mark(host, False, e)
                return None
        gap = self.MIN_GAP.get(host, 0.2)
        wait = self.last.get(host, 0) + gap - time.time()
        if wait > 0:
            time.sleep(wait)
        self.last[host] = time.time()
        try:
            req = urllib.request.Request(url, data=json.dumps(payload).encode(), method="POST",
                                         headers={"User-Agent": UA, "Content-Type": "application/json", "Accept": "application/json"})
            with urllib.request.urlopen(req, timeout=timeout) as r:
                data = json.loads(r.read().decode("utf-8"))
            self._mark(host, True)
            return data
        except urllib.error.HTTPError as e:
            self._mark(host, False, f"HTTP {e.code}")
        except Exception as e:  # noqa
            self._mark(host, False, repr(e))
        return None

    def get(self, url, retries=2, timeout=20):
        host = urllib.parse.urlparse(url).hostname
        if self.fetcher:
            try:
                data = self.fetcher(url)
                self._mark(host, data is not None, None if data is not None else "no data")
                return data
            except Exception as e:  # noqa
                self._mark(host, False, e)
                return None
        for attempt in range(retries + 1):
            gap = self.MIN_GAP.get(host, 0.2)
            wait = self.last.get(host, 0) + gap - time.time()
            if wait > 0:
                time.sleep(wait)
            self.last[host] = time.time()
            try:
                req = urllib.request.Request(url, headers={"User-Agent": UA, "Accept": "application/json"})
                with urllib.request.urlopen(req, timeout=timeout) as r:
                    body = r.read()
                data = json.loads(body.decode("utf-8"))
                self._mark(host, True)
                return data
            except urllib.error.HTTPError as e:
                if e.code == 429 and attempt < retries:
                    time.sleep(5 * (attempt + 1))
                    continue
                if e.code in (404, 400):
                    self._mark(host, True)  # API reachable, item missing
                    return None
                err = f"HTTP {e.code}"
            except Exception as e:  # noqa
                err = repr(e)
            if attempt < retries:
                time.sleep(1.5 * (attempt + 1))
        self._mark(host, False, err)
        return None


# ----------------------------------------------------------------------------
# Market data adapters
# ----------------------------------------------------------------------------
class Market:
    def __init__(self, http):
        self.http = http
        self.decimals = {}

    # --- DexScreener ---
    def ds_profiles(self):
        d = self.http.get("https://api.dexscreener.com/token-profiles/latest/v1")
        return [x for x in (d or []) if isinstance(x, dict) and x.get("chainId") == "solana"]

    def ds_boosts(self, kind="latest"):
        d = self.http.get(f"https://api.dexscreener.com/token-boosts/{kind}/v1")
        return [x for x in (d or []) if isinstance(x, dict) and x.get("chainId") == "solana"]

    def ds_pairs_for(self, mints):
        """Return {mint: best_pair} using the batch tokens endpoint (30 per call)."""
        out = {}
        mints = [m for m in dict.fromkeys(mints) if m]
        for i in range(0, len(mints), 30):
            chunk = mints[i:i + 30]
            d = self.http.get("https://api.dexscreener.com/tokens/v1/solana/" + ",".join(chunk))
            if not isinstance(d, list):
                continue
            for p in d:
                base = (p.get("baseToken") or {}).get("address")
                quote = (p.get("quoteToken") or {}).get("address")
                if base not in chunk or quote not in (SOL_MINT, USDC_MINT):
                    continue
                liq = fnum((p.get("liquidity") or {}).get("usd"), 0)
                cur = out.get(base)
                if cur is None or liq > fnum((cur.get("liquidity") or {}).get("usd"), 0):
                    out[base] = p
        return out

    def sol_price_ds(self):
        d = self.http.get("https://api.dexscreener.com/latest/dex/search?q=SOL%20USDC")
        best = None
        for p in (d or {}).get("pairs", []) or []:
            if p.get("chainId") != "solana":
                continue
            if (p.get("baseToken") or {}).get("address") != SOL_MINT:
                continue
            if (p.get("quoteToken") or {}).get("address") != USDC_MINT:
                continue
            if best is None or fnum((p.get("liquidity") or {}).get("usd"), 0) > fnum((best.get("liquidity") or {}).get("usd"), 0):
                best = p
        return best

    # --- GeckoTerminal ---
    def gt_pools(self, kind="trending_pools", page=1):
        if kind == "top_volume":
            d = self.http.get(f"https://api.geckoterminal.com/api/v2/networks/solana/pools?page={page}&sort=h24_volume_usd_desc")
        else:
            d = self.http.get(f"https://api.geckoterminal.com/api/v2/networks/solana/{kind}?page={page}")
        out = []
        for item in (d or {}).get("data", []) or []:
            a = item.get("attributes") or {}
            rel = item.get("relationships") or {}
            base_id = (((rel.get("base_token") or {}).get("data") or {}).get("id") or "")
            mint = base_id.split("solana_", 1)[-1] if base_id.startswith("solana_") else None
            if not mint or mint in (SOL_MINT, USDC_MINT):
                continue
            tx = a.get("transactions") or {}
            out.append({
                "mint": mint,
                "pool": a.get("address"),
                "name": a.get("name"),
                "created": a.get("pool_created_at"),
                "buyers_h1": fnum((tx.get("h1") or {}).get("buyers")),
                "sellers_h1": fnum((tx.get("h1") or {}).get("sellers")),
                "buyers_m15": fnum((tx.get("m15") or {}).get("buyers")),
                "reserve": fnum(a.get("reserve_in_usd")),
                "source": "GeckoTerminal " + kind.replace("_", " "),
            })
        return out

    def gt_ohlcv(self, pool, aggregate=5, limit=300):
        d = self.http.get(f"https://api.geckoterminal.com/api/v2/networks/solana/pools/{pool}/ohlcv/minute?aggregate={aggregate}&limit={limit}&currency=usd")
        rows = ((((d or {}).get("data") or {}).get("attributes") or {}).get("ohlcv_list")) or []
        rows = [r for r in rows if isinstance(r, list) and len(r) >= 6]
        rows.sort(key=lambda r: r[0])
        return rows

    # --- RugCheck ---
    def rugcheck(self, mint):
        return self.http.get(f"https://api.rugcheck.xyz/v1/tokens/{mint}/report/summary")

    # --- Jupiter ---
    def jup_prices(self, mints):
        out = {}
        mints = list(dict.fromkeys(mints))
        for i in range(0, len(mints), 50):
            d = self.http.get("https://lite-api.jup.ag/price/v3?ids=" + ",".join(mints[i:i + 50]))
            if isinstance(d, dict):
                for k, v in d.items():
                    if isinstance(v, dict):
                        out[k] = v
                        if v.get("decimals") is not None:
                            self.decimals[k] = int(v["decimals"])
        return out

    def jup_token_info(self, mint):
        d = self.http.get("https://lite-api.jup.ag/tokens/v2/search?query=" + mint)
        if isinstance(d, list):
            for t in d:
                if t.get("id") == mint:
                    if t.get("decimals") is not None:
                        self.decimals[mint] = int(t["decimals"])
                    return t
        return None

    def jup_quote(self, input_mint, output_mint, amount_raw, slippage_bps=300):
        if amount_raw <= 0:
            return None
        q = urllib.parse.urlencode({
            "inputMint": input_mint, "outputMint": output_mint, "amount": str(int(amount_raw)),
            "slippageBps": slippage_bps, "restrictIntermediateTokens": "true",
        })
        d = self.http.get("https://lite-api.jup.ag/swap/v1/quote?" + q, retries=1)
        if isinstance(d, dict) and d.get("outAmount"):
            return d
        return None

    # --- Solana RPC: live priority fees paid on this pool ---
    def priority_fee_sol(self, pool):
        """Median/75th-percentile priority fee recently paid by transactions writing to `pool`.
        Returns (sol, note)."""
        if not pool:
            return None, "no pool address"
        d = self.http.post_json("https://api.mainnet-beta.solana.com",
                                {"jsonrpc": "2.0", "id": 1, "method": "getRecentPrioritizationFees", "params": [[pool]]})
        rows = (d or {}).get("result") if isinstance(d, dict) else None
        if not isinstance(rows, list) or not rows:
            return None, "RPC unavailable"
        fees = sorted(fnum(r.get("prioritizationFee"), 0) for r in rows if isinstance(r, dict))
        nz = [f for f in fees if f > 0]
        if not nz:
            return 0.0, "no priority fees paid on this pool recently"
        p75 = nz[min(len(nz) - 1, int(len(nz) * 0.75))]
        lamports = p75 * SWAP_CU_LIMIT / 1e6   # micro-lamports per CU x CU limit
        return lamports / 1e9, f"75th percentile of {len(nz)} recent slots: {p75:,.0f} micro-lamports/CU"

    # --- Reddit (best effort; often blocked from cloud IPs) ---
    def reddit_new(self, sub):
        d = self.http.get(f"https://www.reddit.com/r/{sub}/new.json?limit=50", retries=0)
        posts = []
        for c in ((d or {}).get("data") or {}).get("children", []) or []:
            p = c.get("data") or {}
            posts.append({
                "source": f"r/{sub}", "title": (p.get("title") or "")[:200],
                "text": (p.get("selftext") or "")[:2000],
                "url": "https://www.reddit.com" + (p.get("permalink") or ""),
                "created": p.get("created_utc"), "score": p.get("score"), "comments": p.get("num_comments"),
            })
        return posts


# ----------------------------------------------------------------------------
# Engine
# ----------------------------------------------------------------------------
BASE58_RE = re.compile(r"\b[1-9A-HJ-NP-Za-km-z]{32,44}\b")
TICKER_RE = re.compile(r"\$([A-Za-z][A-Za-z0-9]{1,11})\b")
STOPWORDS = set("the a an and or to of in on for is it this that with my your just new token coin sol solana meme memecoin crypto buy sell now get will from are be was what how who why when".split())


def new_state():
    t = now_ts()
    return {
        "version": 1,
        "simulation_notice": "PAPER TRADING ONLY. No wallet, no keys, no on-chain transactions. All trades are simulated bookkeeping priced from public market data.",
        "experiment": {"start": iso(t), "start_ts": t, "end_ts": t + EXPERIMENT_HOURS * 3600, "end": iso(t + EXPERIMENT_HOURS * 3600),
                        "initial_capital": INITIAL_CAPITAL, "status": "running"},
        "portfolio": {"cash": INITIAL_CAPITAL, "realized_pnl": 0.0, "fees_usd": 0.0, "slippage_usd": 0.0,
                       "peak_equity": INITIAL_CAPITAL, "max_drawdown_pct": 0.0, "equity": INITIAL_CAPITAL,
                       "invested": 0.0, "unrealized_pnl": 0.0, "halted": False, "halt_reason": None,
                       "pause_until": None, "loss_streak": 0},
        "positions": [], "closed": [], "trades": [], "equity_curve": [[t, INITIAL_CAPITAL]],
        "watchlist": [], "signals": [], "rejections": [], "attention": [], "social": [], "narratives": [],
        "alerts": [], "adjustments": [], "cooldown": {}, "pending": {},
        "strategies": {k: {"enabled": True, "size_mult": 1.0, "desc": v} for k, v in STRATEGIES.items()},
        "market": {}, "backtest": None,
        "wallet_tracking": {"status": "unavailable", "note": "Ranking profitable Solana wallets needs an on-chain indexer (e.g. a Helius or Birdeye API key). None is configured, so wallet tracking and copy trading are OFF and nothing about wallets is simulated."},
        "health": {"status": "starting", "apis": {}, "interruptions": [], "errors": [], "runs": []},
        "seq": 0, "versions": {}, "failed_txs": [],
    }


class Engine:
    def __init__(self, data_dir, fetcher=None, clock=None, git=True):
        self.data_dir = data_dir
        self.path = os.path.join(data_dir, "state.json")
        self.clock = clock or time.time
        self.git = git
        self.state = self.load()
        self.http = Http(self.state["health"], fetcher)
        self.mk = Market(self.http)
        self.sol_price = None
        self.ds_cache = {}   # mint -> latest pair
        self.gt_cache = {}   # mint -> gecko pool info
        self.safety_cache = {}  # mint -> (ts, result)
        self.rej_seen = {}
        self.rng = random.Random()
        self.sleep = time.sleep if clock is None else (lambda s: None)
        self.prio_cache = {}    # pool -> (ts, priority_sol, note)
        self.ticks = {}         # mint -> [(ts, price)] sampled every TICK_SEC
        self.hot = {}           # mint -> candidate eligible for micro trades
        self.micro_pending = {} # (mint, version) -> ts first seen
        self.last_fail = None
        self.migrate()

    # ---------------- persistence ----------------
    def load(self):
        if os.path.exists(self.path):
            with open(self.path) as f:
                s = json.load(f)
            # forward-compatible defaults
            base = new_state()
            for k, v in base.items():
                s.setdefault(k, v)
            return s
        return new_state()

    def version_days(self):
        """Per-version, per-day (UTC) results from closed trades, for daily checks."""
        out = {}
        for c in self.state.get("closed", []):
            v = c.get("version")
            d = (c.get("exit_time") or "")[:10]
            if not v or not d:
                continue
            row = out.setdefault(v, {}).setdefault(d, {"trades": 0, "wins": 0, "pnl_usd": 0.0})
            row["trades"] += 1
            row["wins"] += 1 if c.get("pnl_usd", 0) > 0 else 0
            row["pnl_usd"] = round(row["pnl_usd"] + c.get("pnl_usd", 0), 4)
        self.state["version_days"] = out
        # one flat summary table for readers of state.json
        self.state["version_summary"] = [
            {"version": v["id"], "status": v["status"], "kind": v.get("kind"), "trades": v["stats"].get("n", 0),
             "win_rate_pct": v["stats"].get("win_rate"), "avg_win_usd": v["stats"].get("avg_win_usd"),
             "avg_loss_usd": v["stats"].get("avg_loss_usd"), "avg_trade_pct": v["stats"].get("mean_pct"),
             "net_pnl_usd": v["stats"].get("pnl_usd"), "ci95_pct": [v["stats"].get("ci_low"), v["stats"].get("ci_high")],
             "verdict": v.get("verdict")}
            for v in self.state.get("versions", {}).values()]

    def save(self):
        os.makedirs(self.data_dir, exist_ok=True)
        try:
            self.version_days()
        except Exception as e:  # noqa
            self.error(f"version summary failed: {e}")
        tmp = self.path + ".tmp"
        with open(tmp, "w") as f:
            json.dump(self.state, f, separators=(",", ":"))
        os.replace(tmp, self.path)
        self.write_csv()

    def write_csv(self):
        p = os.path.join(self.data_dir, "trades.csv")
        cols = ["time", "side", "symbol", "mint", "strategy", "qty", "price_usd", "usd", "fee_usd", "impact_pct", "method", "pnl_usd", "reason"]
        with open(p, "w") as f:
            f.write(",".join(cols) + "\n")
            for t in self.state["trades"]:
                row = [str(t.get(c, "")).replace(",", ";").replace("\n", " ") for c in cols]
                f.write(",".join(row) + "\n")

    def commit(self, msg):
        if not self.git:
            return
        try:
            subprocess.run(["git", "-C", self.data_dir, "add", "-A"], check=True, capture_output=True, timeout=60)
            r = subprocess.run(["git", "-C", self.data_dir, "commit", "-q", "-m", msg], capture_output=True, timeout=60)
            if r.returncode not in (0, 1):
                raise RuntimeError(r.stderr.decode()[:200])
            r = subprocess.run(["git", "-C", self.data_dir, "push", "-q", "--force", "origin", "HEAD:data"], capture_output=True, timeout=120)
            if r.returncode != 0:
                raise RuntimeError(r.stderr.decode()[:200])
            self.state["health"]["last_commit"] = iso()
        except Exception as e:  # noqa
            self.error(f"State upload failed: {e}")

    # ---------------- logging ----------------
    def alert(self, typ, text, level="info", url=None):
        a = {"time": iso(self.clock()), "type": typ, "level": level, "text": text}
        if url:
            a["url"] = url
        self.state["alerts"].insert(0, a)
        del self.state["alerts"][300:]
        print(f"[{a['time']}] {typ}: {text}", flush=True)

    def error(self, text):
        e = {"time": iso(self.clock()), "text": str(text)[:400]}
        self.state["health"]["errors"].insert(0, e)
        del self.state["health"]["errors"][100:]
        print("ERROR", text, flush=True)

    def adjust(self, text):
        self.state["adjustments"].insert(0, {"time": iso(self.clock()), "text": text})
        self.alert("strategy", text)

    # ---------------- valuation ----------------
    def equity(self):
        p = self.state["portfolio"]
        val = 0.0
        cost = 0.0
        for pos in self.state["positions"]:
            v = pos.get("exit_value")
            if v is None:
                v = pos["remaining_qty"] * (pos.get("last_price") or pos["entry_price"]) * (1 - FALLBACK_COST)
            val += v
            cost += pos["remaining_cost"]
        eq = p["cash"] + val + p.get("rent_locked_usd", 0)
        p["equity"] = round(eq, 4)
        p["invested"] = round(cost, 4)
        p["market_value"] = round(val, 4)
        p["unrealized_pnl"] = round(val - cost, 4)
        p["peak_equity"] = max(p["peak_equity"], eq)
        dd = (p["peak_equity"] - eq) / p["peak_equity"] * 100 if p["peak_equity"] else 0
        p["max_drawdown_pct"] = round(max(p["max_drawdown_pct"], dd), 3)
        p["drawdown_pct"] = round(dd, 3)
        return eq

    # ---------------- simulated execution (Phantom-style swap) ----------------
    def _decimals(self, mint):
        if mint in self.mk.decimals:
            return self.mk.decimals[mint]
        self.mk.jup_prices([mint])
        if mint not in self.mk.decimals:
            self.mk.jup_token_info(mint)
        return self.mk.decimals.get(mint)

    def network_fee(self, pool):
        """Base + priority fee in SOL for one swap transaction on this pool, with a note."""
        cache = self.prio_cache.get(pool)
        if cache and self.clock() - cache[0] < 120:
            pr, note = cache[1], cache[2]
        else:
            pr, note = self.mk.priority_fee_sol(pool)
            if pr is None:
                pr, note = PRIORITY_FALLBACK_SOL, f"fallback {PRIORITY_FALLBACK_SOL} SOL ({note})"
            self.prio_cache[pool] = (self.clock(), pr, note)
        pr = min(PRIORITY_CAP_SOL, max(PRIORITY_FLOOR_SOL, pr))
        sol = BASE_FEE_LAMPORTS / 1e9 + pr
        self.state.setdefault("cost_live", {})["last_priority"] = {"time": iso(self.clock()), "sol": round(sol, 7), "note": note}
        return sol, note

    @staticmethod
    def _route(q):
        labels = []
        for r in (q or {}).get("routePlan") or []:
            lab = ((r or {}).get("swapInfo") or {}).get("label")
            if lab and lab not in labels:
                labels.append(lab)
        return " > ".join(labels) or "Jupiter route"

    def _venue(self, mint, q):
        """Cheapest of the two apps Manish named: pump.fun's app when the best route is pump.fun's own
        pool for a pump.fun coin, otherwise Phantom's in-app swap."""
        labels = set()
        for r in (q or {}).get("routePlan") or []:
            lab = ((r or {}).get("swapInfo") or {}).get("label")
            if lab:
                labels.add(lab)
        if mint.endswith("pump") and labels and labels <= PUMP_LABELS:
            return PUMPFUN_APP_FEE, "pump.fun app"
        return PHANTOM_FEE, "Phantom"

    def _land(self, kind):
        """Wait the execution delay, then decide whether the transaction landed at all."""
        delay = self.rng.uniform(*DELAY_RANGE)
        self.sleep(delay)
        dropped = self.rng.random() < DROP_RATE
        return delay, dropped

    def _failed_tx(self, kind, symbol, why, fee_usd):
        p = self.state["portfolio"]
        key = "dropped_tx" if fee_usd == 0 else "failed_tx"
        p[key] = p.get(key, 0) + 1
        if fee_usd:
            p["cash"] -= fee_usd
            p["fees_usd"] += fee_usd
            p["network_fees_usd"] = p.get("network_fees_usd", 0) + fee_usd
            p["failed_fee_usd"] = p.get("failed_fee_usd", 0) + fee_usd
        rec = {"time": iso(self.clock()), "side": kind, "symbol": symbol, "why": why, "fee_usd": round(fee_usd, 4)}
        self.state.setdefault("failed_txs", []).insert(0, rec)
        del self.state["failed_txs"][200:]
        self.alert("failed_tx", f"Simulated {kind} of {symbol} did not go through: {why}" + (f" (network fee ${fee_usd:.3f} still paid)" if fee_usd else ""), "warn")

    def sim_buy(self, cand, usd):
        """Simulate a Phantom swap SOL -> token. Returns fill dict, or None (with reason in self.last_fail)."""
        mint = cand["mint"]
        self.last_fail = None
        dec = self._decimals(mint)
        if not self.sol_price or dec is None:
            self.last_fail = "No SOL price or token decimals: a wallet couldn't route this swap"
            return None
        fee_sol, fee_note = self.network_fee(cand.get("pair"))
        fee_usd = fee_sol * self.sol_price
        lamports = usd / self.sol_price * 1e9
        q0 = self.mk.jup_quote(SOL_MINT, mint, lamports, slippage_bps=int(SLIP_BUY * 1e4))
        if not q0:
            self.last_fail = "No Jupiter route for this swap"
            return None
        rate, venue = self._venue(mint, q0)
        phantom_usd = usd * rate
        out0 = int(q0["outAmount"]) / (10 ** dec)
        delay, dropped = self._land("BUY")
        if dropped:
            self._failed_tx("BUY", cand["symbol"], f"transaction dropped after {delay:.1f}s (not landed, no fee)", 0.0)
            self.last_fail = "Transaction dropped"
            return None
        q1 = self.mk.jup_quote(SOL_MINT, mint, lamports, slippage_bps=int(SLIP_BUY * 1e4)) or q0
        out1 = int(q1["outAmount"]) / (10 ** dec)
        move = out1 / out0 - 1 if out0 else 0
        if out1 < out0 * (1 - SLIP_BUY):
            self._failed_tx("BUY", cand["symbol"], f"price moved {(-move)*100:.1f}% against us in {delay:.1f}s, past the {SLIP_BUY*100:.0f}% slippage limit", fee_usd)
            self.last_fail = "Slippage limit exceeded"
            return None
        qty = out1 * (1 - rate)   # the app fee comes off the amount swapped
        impact = abs(fnum(q1.get("priceImpactPct"), 0)) * 100
        new_ata = not any(x["mint"] == mint for x in self.state["positions"])
        rent_usd = ATA_RENT_SOL * self.sol_price if new_ata else 0.0
        mid_cost = qty * cand["price"] if cand.get("price") else usd
        return {"qty": qty, "price": usd / qty, "spend": usd + fee_usd, "fee": phantom_usd + fee_usd,
                "phantom_fee": phantom_usd, "network_fee": fee_usd, "fee_note": fee_note, "rent_usd": rent_usd,
                "impact_pct": round(impact, 3), "delay_s": round(delay, 1), "quote_move_pct": round(move * 100, 2),
                "slip_cost": max(0.0, (usd - phantom_usd) - mid_cost), "route": self._route(q1), "venue": venue,
                "method": f"{venue} swap via {self._route(q1)}: live quote after {delay:.1f}s delay"}

    def quote_sell(self, mint, qty, pool=None):
        """What selling qty now would return after Phantom + network fees (valuation, no delay)."""
        dec = self._decimals(mint)
        if not (self.sol_price and dec is not None and qty > 0):
            return None
        q = self.mk.jup_quote(mint, SOL_MINT, qty * (10 ** dec), slippage_bps=int(SLIP_SELL * 1e4))
        if not q:
            return None
        gross = int(q["outAmount"]) / 1e9 * self.sol_price
        fee_sol = (self.prio_cache.get(pool) or (0, PRIORITY_FALLBACK_SOL))[1] if pool else PRIORITY_FALLBACK_SOL
        rate, _ = self._venue(mint, q)
        net = gross * (1 - rate) - (BASE_FEE_LAMPORTS / 1e9 + max(PRIORITY_FLOOR_SOL, fee_sol)) * self.sol_price
        return {"usd": max(net, 0.0), "gross": gross, "impact_pct": round(abs(fnum(q.get("priceImpactPct"), 0)) * 100, 3), "q": q}

    def sim_sell(self, pos, qty, urgent):
        """Simulate a Phantom swap token -> SOL. Returns fill dict or None (position stays open, retried next check)."""
        mint, dec = pos["mint"], self._decimals(pos["mint"])
        if not (self.sol_price and dec is not None and qty > 0):
            return None
        tol = SLIP_STOP if urgent else SLIP_SELL
        fee_sol, fee_note = self.network_fee(pos.get("pair"))
        fee_usd = fee_sol * self.sol_price
        q0 = self.mk.jup_quote(mint, SOL_MINT, qty * (10 ** dec), slippage_bps=int(tol * 1e4))
        if not q0:
            return None
        delay, dropped = self._land("SELL")
        if dropped:
            self._failed_tx("SELL", pos["symbol"], f"transaction dropped after {delay:.1f}s (not landed, no fee); will retry", 0.0)
            return None
        q1 = self.mk.jup_quote(mint, SOL_MINT, qty * (10 ** dec), slippage_bps=int(tol * 1e4)) or q0
        o0, o1 = int(q0["outAmount"]), int(q1["outAmount"])
        move = o1 / o0 - 1 if o0 else 0
        if o1 < o0 * (1 - tol):
            self._failed_tx("SELL", pos["symbol"], f"price fell {(-move)*100:.1f}% in {delay:.1f}s, past the {tol*100:.0f}% slippage limit; will retry", fee_usd)
            return None
        gross = o1 / 1e9 * self.sol_price
        rate, venue = self._venue(mint, q1)
        phantom_usd = gross * rate
        usd = gross - phantom_usd - fee_usd
        return {"usd": max(usd, 0.0), "gross": gross, "price": max(usd, 0) / qty, "fee": phantom_usd + fee_usd,
                "phantom_fee": phantom_usd, "network_fee": fee_usd, "fee_note": fee_note,
                "impact_pct": round(abs(fnum(q1.get("priceImpactPct"), 0)) * 100, 3), "delay_s": round(delay, 1),
                "quote_move_pct": round(move * 100, 2), "route": self._route(q1), "venue": venue,
                "method": f"{venue} swap via {self._route(q1)}: live quote after {delay:.1f}s delay"}

    def record_trade(self, **kw):
        self.state["seq"] += 1
        kw.setdefault("time", iso(self.clock()))
        kw["id"] = self.state["seq"]
        kw["simulated"] = True
        self.state["trades"].insert(0, kw)
        del self.state["trades"][4000:]
        self.state["health"]["last_trade"] = kw["time"]
        return kw

    def open_position(self, cand, strat, score, size_usd, reason, version, rules, kind):
        p = self.state["portfolio"]
        # honeypot-ish check before committing: what would selling right after buying return?
        est_qty = None
        if cand.get("price"):
            est_qty = size_usd * (1 - PHANTOM_FEE) / cand["price"]
        back0 = self.quote_sell(cand["mint"], est_qty, cand.get("pair")) if est_qty else None
        floor = 0.90 if kind == "micro" else 0.80
        if back0 is None or back0["usd"] < size_usd * floor:
            self.reject(cand, [f"Round-trip check failed: an instant buy-then-sell would return {('$%.2f' % back0['usd']) if back0 else 'nothing'} of ${size_usd:.2f}"])
            return False
        max_imp = 2.0 if kind == "micro" else 3.0
        if back0["impact_pct"] > max_imp:
            self.reject(cand, [f"Price impact {back0['impact_pct']:.2f}% too high for ${size_usd:.0f}"])
            return False
        fill = self.sim_buy(cand, size_usd)
        if not fill:
            return False
        self.state["seq"] += 1
        pid = f"P{self.state['seq']}"
        pos = {
            "id": pid, "mint": cand["mint"], "symbol": cand["symbol"], "name": cand["name"], "url": cand["url"], "pair": cand.get("pair"),
            "strategy": strat, "version": version, "kind": kind, "score": score, "entry_time": iso(self.clock()), "entry_ts": self.clock(),
            "entry_price": fill["price"], "ref_price_at_entry": cand["price"], "qty": fill["qty"], "remaining_qty": fill["qty"],
            "cost_usd": fill["spend"], "remaining_cost": fill["spend"], "realized_usd": 0.0, "rent_usd": fill["rent_usd"],
            "fees_usd": fill["fee"], "peak_price": cand["price"], "stop_price": cand["price"] * (1 - rules["stop"]), "tp1_done": False, "tp2_done": False,
            "last_price": cand["price"], "entry_liq": cand["liq"], "last_liq": cand["liq"], "reason": reason,
            "exit_value": None, "exec": fill["method"], "entry_impact_pct": fill["impact_pct"], "entry_delay_s": fill["delay_s"], "miss": 0,
            "rules": rules,
        }
        p["cash"] -= fill["spend"] + fill["rent_usd"]
        p["rent_locked_usd"] = p.get("rent_locked_usd", 0) + fill["rent_usd"]
        p["fees_usd"] += fill["fee"]
        p["phantom_fees_usd"] = p.get("phantom_fees_usd", 0) + fill["phantom_fee"]
        p["network_fees_usd"] = p.get("network_fees_usd", 0) + fill["network_fee"]
        p["slippage_usd"] += fill["slip_cost"]
        self.state["positions"].append(pos)
        self.record_trade(side="BUY", position_id=pid, mint=cand["mint"], symbol=cand["symbol"], strategy=strat, version=version, kind=kind,
                          qty=round(fill["qty"], 6), price_usd=fill["price"], usd=round(fill["spend"], 4), fee_usd=round(fill["fee"], 4),
                          phantom_fee_usd=round(fill["phantom_fee"], 4), network_fee_usd=round(fill["network_fee"], 5),
                          impact_pct=fill["impact_pct"], delay_s=fill["delay_s"], quote_move_pct=fill["quote_move_pct"],
                          route=fill["route"], venue=fill["venue"], method=fill["method"], reason=reason, url=cand["url"])
        self.alert("buy", f"Simulated BUY {cand['symbol']} ${fill['spend']:.2f} via {version} (score {score}). {reason}", "trade", cand["url"])
        cand["status"] = "held"
        return True

    def sell(self, pos, frac, reason, kind):
        qty = pos["remaining_qty"] * frac if frac < 1 else pos["remaining_qty"]
        urgent = kind in ("stop_loss", "trailing_stop", "risk_exit")
        f = self.sim_sell(pos, qty, urgent)
        if f is None:
            pos["sell_fail"] = pos.get("sell_fail", 0) + 1
            if pos["sell_fail"] == 3:
                self.alert("risk", f"{pos['symbol']}: sell failed 3 times in a row (no route, dropped or slippage). Possible liquidity pull.", "warn", pos["url"])
            return False
        pos["sell_fail"] = 0
        cost_part = pos["remaining_cost"] * (qty / pos["remaining_qty"])
        pnl = f["usd"] - cost_part
        p = self.state["portfolio"]
        p["cash"] += f["usd"]
        p["realized_pnl"] += pnl
        p["fees_usd"] += f["fee"]
        p["phantom_fees_usd"] = p.get("phantom_fees_usd", 0) + f["phantom_fee"]
        p["network_fees_usd"] = p.get("network_fees_usd", 0) + f["network_fee"]
        mid = pos.get("last_price") or 0
        p["slippage_usd"] += max(0.0, qty * mid - f["gross"]) if mid else 0
        pos["remaining_qty"] -= qty
        pos["remaining_cost"] -= cost_part
        pos["realized_usd"] += f["usd"]
        pos["fees_usd"] = pos.get("fees_usd", 0) + f["fee"]
        self.record_trade(side="SELL", position_id=pos["id"], mint=pos["mint"], symbol=pos["symbol"], strategy=pos["strategy"],
                          version=pos.get("version"), kind=pos.get("kind"), qty=round(qty, 6), price_usd=f["price"], usd=round(f["usd"], 4),
                          fee_usd=round(f["fee"], 4), phantom_fee_usd=round(f["phantom_fee"], 4), network_fee_usd=round(f["network_fee"], 5),
                          impact_pct=f["impact_pct"], delay_s=f["delay_s"], quote_move_pct=f["quote_move_pct"], route=f["route"],
                          venue=f["venue"], method=f["method"], reason=reason, pnl_usd=round(pnl, 4), exit_kind=kind, url=pos["url"])
        self.alert(kind if kind in ("stop_loss", "take_profit") else "sell",
                   f"Simulated SELL {pos['symbol']} {int(frac*100) if frac < 1 else 100}% for ${f['usd']:.2f} (P&L ${pnl:+.2f}). {reason}", "trade", pos["url"])
        if pos["remaining_qty"] <= 1e-12 or frac >= 1:
            self.close_position(pos, reason, kind)
        return True

    def close_position(self, pos, reason, kind):
        self.state["positions"] = [x for x in self.state["positions"] if x["id"] != pos["id"]]
        p = self.state["portfolio"]
        if pos.get("rent_usd") and not any(x["mint"] == pos["mint"] for x in self.state["positions"]):
            p["cash"] += pos["rent_usd"]  # token account closed, rent returned
            p["rent_locked_usd"] = max(0.0, p.get("rent_locked_usd", 0) - pos["rent_usd"])
        total_pnl = pos["realized_usd"] - pos["cost_usd"]
        hold_min = (self.clock() - pos["entry_ts"]) / 60
        rec = {k: pos.get(k) for k in ("id", "mint", "symbol", "name", "url", "strategy", "version", "kind", "score", "entry_time", "entry_price", "qty", "cost_usd", "reason", "exec", "fees_usd")}
        rec.update({"exit_time": iso(self.clock()), "exit_reason": reason, "exit_kind": kind, "proceeds_usd": round(pos["realized_usd"], 4),
                    "pnl_usd": round(total_pnl, 4), "pnl_pct": round(total_pnl / pos["cost_usd"] * 100, 2) if pos["cost_usd"] else 0,
                    "hold_min": round(hold_min, 1), "peak_price": pos["peak_price"]})
        self.state["closed"].insert(0, rec)
        del self.state["closed"][3000:]
        cd_min = MICRO_COOLDOWN_MIN if pos.get("kind") == "micro" else RISK["cooldown_minutes"]
        self.state["cooldown"][pos["mint"]] = self.clock() + cd_min * 60
        if total_pnl < 0:
            p["loss_streak"] = p.get("loss_streak", 0) + 1
            if p["loss_streak"] >= RISK["loss_streak_pause"]:
                p["pause_until"] = self.clock() + RISK["pause_minutes"] * 60
                p["pause_reason"] = f"{p['loss_streak']} losses in a row"
                self.adjust(f"{p['loss_streak']} losing trades in a row: pausing new entries for {RISK['pause_minutes']} min.")
                p["loss_streak"] = 0
        else:
            p["loss_streak"] = 0
        self.record_version_trade(rec)

    # ---------------- position management ----------------
    def manage_positions(self, kind="swing", pairs=None):
        mine = [p for p in self.state["positions"] if p.get("kind", "swing") == kind]
        if not mine:
            return
        mints = [p["mint"] for p in mine]
        if pairs is None:
            pairs = self.mk.ds_pairs_for(mints)
        jp = self.mk.jup_prices(mints) if kind == "swing" else {}
        now = self.clock()
        for pos in mine:
            if pos not in self.state["positions"]:
                continue
            pair = pairs.get(pos["mint"])
            price = fnum((pair or {}).get("priceUsd"))
            jprice = fnum((jp.get(pos["mint"]) or {}).get("usdPrice"))
            if price is None and jprice is not None:
                price = jprice
            if pair:
                pos["last_liq"] = fnum((pair.get("liquidity") or {}).get("usd"), pos.get("last_liq"))
            if price is None:
                pos["miss"] = pos.get("miss", 0) + 1
                if pos["miss"] == 3:
                    self.alert("risk", f"{pos['symbol']}: no price for 3 checks in a row.", "warn", pos["url"])
                continue
            pos["miss"] = 0
            if jprice and price and abs(jprice - price) / price > 0.15:
                pos["price_note"] = f"DexScreener and Jupiter prices differ by {abs(jprice-price)/price*100:.0f}%"
            else:
                pos.pop("price_note", None)
            prev = pos.get("last_price") or price
            pos["last_price"] = price
            pos["last_update"] = iso(now)
            if abs(price - prev) / prev > 0.10:
                self.alert("move", f"{pos['symbol']} moved {(price/prev-1)*100:+.1f}% since last check.", "info", pos["url"])
            pos["peak_price"] = max(pos["peak_price"], price)
            if kind == "swing":
                q = self.quote_sell(pos["mint"], pos["remaining_qty"], pos.get("pair"))
                pos["exit_value"] = q["usd"] if q else None
            else:
                pos["exit_value"] = None  # valued at market minus modeled costs between quotes
            ex = pos["rules"]
            ref = pos["ref_price_at_entry"]
            gain = price / ref - 1
            held_h = (now - pos["entry_ts"]) / 3600
            # liquidity collapse
            if pos.get("last_liq") and pos.get("entry_liq") and pos["last_liq"] < pos["entry_liq"] * 0.65:
                self.sell(pos, 1, f"Liquidity fell {(1-pos['last_liq']/pos['entry_liq'])*100:.0f}% since entry (possible LP pull)", "risk_exit")
                continue
            if price <= pos["stop_price"]:
                kind = "stop_loss" if not pos["tp1_done"] else "trailing_stop"
                self.sell(pos, 1, f"Stop hit at {price:.8g} (stop {pos['stop_price']:.8g}, {gain*100:+.1f}% from entry)", kind)
                continue
            if not pos["tp1_done"] and gain >= ex["tp1"]:
                label = f"Take-profit at {gain*100:+.1f}%" if ex["tp1_frac"] >= 1 else f"Take-profit 1 at {gain*100:+.1f}%: selling {int(ex['tp1_frac']*100)}%"
                if self.sell(pos, ex["tp1_frac"], label, "take_profit"):
                    pos["tp1_done"] = True
                    pos["stop_price"] = max(pos["stop_price"], ref * 1.02)
                continue
            if pos["tp1_done"] and not pos["tp2_done"] and gain >= ex["tp2"]:
                if self.sell(pos, ex["tp2_frac"], f"Take-profit 2 at {gain*100:+.1f}%", "take_profit"):
                    pos["tp2_done"] = True
                continue
            if gain >= ex["trail_arm"] or pos["tp1_done"]:
                pos["stop_price"] = max(pos["stop_price"], pos["peak_price"] * (1 - ex["trail"]))
            if held_h >= ex["time_h"] and gain < ex["time_min_gain"] and not pos["tp1_done"]:
                held_txt = f"{held_h*60:.0f} min" if held_h < 1 else f"{held_h:.1f}h"
                self.sell(pos, 1, f"Time stop: {held_txt} held, {gain*100:+.1f}%", "time_exit")
                continue
            if held_h >= ex["max_h"]:
                self.sell(pos, 1, f"Max holding time {ex['max_h']}h reached", "time_exit")
                continue

    # ---------------- discovery & evaluation ----------------
    def discover(self):
        now = self.clock()
        sources = {}

        def add(mint, src):
            if mint and mint not in (SOL_MINT, USDC_MINT):
                sources.setdefault(mint, set()).add(src)

        attention = []
        for x in self.mk.ds_profiles():
            add(x.get("tokenAddress"), "DexScreener new profile")
            attention.append({"mint": x.get("tokenAddress"), "kind": "profile", "url": x.get("url"),
                              "desc": (x.get("description") or "")[:160], "links": [l.get("url") for l in (x.get("links") or []) if isinstance(l, dict)][:4]})
        for kind in ("latest", "top"):
            for x in self.mk.ds_boosts(kind):
                add(x.get("tokenAddress"), f"DexScreener boost ({kind})")
                attention.append({"mint": x.get("tokenAddress"), "kind": f"boost {kind}", "url": x.get("url"),
                                  "amount": x.get("totalAmount") or x.get("amount"), "desc": (x.get("description") or "")[:160],
                                  "links": [l.get("url") for l in (x.get("links") or []) if isinstance(l, dict)][:4]})
        att_mints = {a["mint"] for a in attention}
        for kind, pages in (("trending_pools", 5), ("new_pools", 2), ("top_volume", 5)):
            for pg in range(1, pages + 1):
                for g in self.mk.gt_pools(kind, pg):
                    add(g["mint"], g["source"])
                    self.gt_cache[g["mint"]] = g
        # keep watching recent tokens
        for w in self.state["watchlist"]:
            if now - w.get("first_seen_ts", now) < 6 * 3600:
                add(w["mint"], "watchlist")
        for pos in self.state["positions"]:
            add(pos["mint"], "held")

        mints = list(sources.keys())[:420]
        pairs = self.mk.ds_pairs_for(mints)
        self.ds_cache.update(pairs)
        self.state["health"]["last_discovery"] = iso(now)

        old = {w["mint"]: w for w in self.state["watchlist"]}
        cands = []
        for mint, pair in pairs.items():
            c = self.features(mint, pair, sources.get(mint, set()), mint in att_mints)
            c["first_seen_ts"] = old.get(mint, {}).get("first_seen_ts", now)
            cands.append(c)

        self.social_scan(cands)
        self.update_market_regime(cands)

        held = {p["mint"] for p in self.state["positions"]}
        for c in cands:
            if c["mint"] in held:
                c["status"] = "held"
                continue
            self.evaluate(c)

        # attention list with joined pair data
        att_out = []
        seen = set()
        for a in attention:
            if a["mint"] in seen:
                continue
            seen.add(a["mint"])
            p = pairs.get(a["mint"])
            a = dict(a)
            if p:
                a["symbol"] = (p.get("baseToken") or {}).get("symbol")
                a["liq"] = fnum((p.get("liquidity") or {}).get("usd"))
                a["chg_h1"] = fnum((p.get("priceChange") or {}).get("h1"))
            att_out.append(a)
        self.state["attention"] = att_out[:60]

        # hot list for micro trades: liquid, active coins that pass the micro filters
        hot = [c for c in cands if not self.micro_filters(c)]
        hot.sort(key=lambda c: c["vol_h1"] or 0, reverse=True)
        self.hot = {c["mint"]: c for c in hot[:40]}
        for c in hot[:40]:
            if c["price"]:
                self.ticks.setdefault(c["mint"], []).append((now, c["price"]))
        self.state["market"]["micro_hot"] = len(self.hot)

        cands.sort(key=lambda c: (c["status"] in ("held", "signal"), c.get("score") or 0, c["vol_h1"] or 0), reverse=True)
        self.state["watchlist"] = cands[:150]
        self.state["market"]["monitored"] = len(cands)

    def features(self, mint, p, srcs, attention):
        now = self.clock()
        pc = p.get("priceChange") or {}
        tx = p.get("txns") or {}
        vol = p.get("volume") or {}
        h1 = tx.get("h1") or {}
        m5 = tx.get("m5") or {}
        created = fnum(p.get("pairCreatedAt"))
        age_h = (now * 1000 - created) / 3.6e6 if created else None
        g = self.gt_cache.get(mint) or {}
        if g.get("pool") and g.get("pool") != p.get("pairAddress"):
            g = {}  # unique-buyer counts are per pool; only use them for the same pool
        socials = [s.get("url") for s in ((p.get("info") or {}).get("socials") or []) if isinstance(s, dict) and s.get("url")]
        sites = [s.get("url") for s in ((p.get("info") or {}).get("websites") or []) if isinstance(s, dict) and s.get("url")]
        return {
            "mint": mint, "symbol": (p.get("baseToken") or {}).get("symbol") or "?", "name": (p.get("baseToken") or {}).get("name") or "",
            "url": p.get("url") or f"https://dexscreener.com/solana/{mint}", "dex": p.get("dexId"), "pair": p.get("pairAddress"),
            "price": fnum(p.get("priceUsd")), "liq": fnum((p.get("liquidity") or {}).get("usd"), 0),
            "mcap": fnum(p.get("marketCap")) or fnum(p.get("fdv")), "vol_m5": fnum(vol.get("m5"), 0), "vol_h1": fnum(vol.get("h1"), 0), "vol_h6": fnum(vol.get("h6"), 0),
            "vol_h24": fnum(vol.get("h24"), 0), "chg_m5": fnum(pc.get("m5"), 0), "chg_h1": fnum(pc.get("h1"), 0),
            "chg_h6": fnum(pc.get("h6"), 0), "chg_h24": fnum(pc.get("h24"), 0),
            "buys_h1": fnum(h1.get("buys"), 0), "sells_h1": fnum(h1.get("sells"), 0),
            "buys_m5": fnum(m5.get("buys"), 0), "sells_m5": fnum(m5.get("sells"), 0),
            "buyers_h1": g.get("buyers_h1"), "sellers_h1": g.get("sellers_h1"),
            "age_h": round(age_h, 2) if age_h is not None else None, "sources": sorted(srcs), "attention": attention,
            "socials": socials[:3], "websites": sites[:2], "boost_active": fnum((p.get("boosts") or {}).get("active"), 0),
            "status": "watching", "reasons": [], "score": None, "strategy": None, "updated": iso(now),
        }

    def reject(self, c, reasons):
        c["status"] = "rejected"
        c["reasons"] = reasons
        key = tuple(r.split(":")[0][:40] for r in reasons[:2])
        seen = self.rej_seen.get(c["mint"])
        if seen and seen[0] == key and self.clock() - seen[1] < 1800:
            return
        self.rej_seen[c["mint"]] = (key, self.clock())
        self.state["rejections"].insert(0, {"time": iso(self.clock()), "mint": c["mint"], "symbol": c["symbol"], "url": c["url"], "reasons": reasons[:4]})
        del self.state["rejections"][200:]

    def hard_filters(self, c):
        r = []
        if self.not_meme(c):
            r.append("Stablecoin, wrapped or major token: not a memecoin")
        if c["price"] is None:
            r.append("No USD price")
        if c["age_h"] is None or c["age_h"] < 0.25:
            r.append("Pool younger than 15 min (too early to judge, rug risk highest)")
        if c["liq"] < 30000:
            r.append(f"Liquidity ${c['liq']:,.0f} below $30k minimum")
        if c["mcap"] and c["mcap"] > 75e6:
            r.append("Market cap above $75M (outside memecoin small-cap focus)")
        if c["mcap"] and c["mcap"] < 80e3:
            r.append("Market cap below $80k")
        if c["mcap"] and c["liq"] and c["liq"] / c["mcap"] < 0.03:
            r.append(f"Liquidity only {c['liq']/c['mcap']*100:.1f}% of market cap (thin, easy to dump)")
        txh1 = c["buys_h1"] + c["sells_h1"]
        if txh1 < 150:
            r.append(f"Only {int(txh1)} trades in the last hour")
        if c["chg_m5"] > 20:
            r.append(f"Up {c['chg_m5']:.0f}% in 5 min: not chasing a spike")
        if c["chg_h1"] > 90:
            r.append(f"Up {c['chg_h1']:.0f}% in 1h: already pumped")
        if c["buyers_h1"] and txh1 / max(c["buyers_h1"], 1) > 7:
            r.append(f"{txh1/c['buyers_h1']:.1f} trades per unique buyer in 1h: likely bot or wash trading")
        if c["liq"] and c["vol_h1"] / c["liq"] > 12:
            r.append(f"1h volume is {c['vol_h1']/c['liq']:.0f}x liquidity: wash-trading pattern")
        cd = self.state["cooldown"].get(c["mint"])
        if cd and cd > self.clock():
            r.append("Cooling down after a recent exit")
        return r

    def safety(self, c):
        """On-contract checks. Returns (ok, reasons, info). Cached 30 min."""
        cached = self.safety_cache.get(c["mint"])
        if cached and self.clock() - cached[0] < 1800:
            return cached[1]
        reasons, info = [], {}
        rc = self.mk.rugcheck(c["mint"])
        if rc is None:
            info["rugcheck"] = "unavailable"
        else:
            risks = rc.get("risks") or []
            info["rugcheck_score"] = rc.get("score_normalised", rc.get("score"))
            info["lp_locked_pct"] = rc.get("lpLockedPct")
            dangers = [x.get("name") for x in risks if (x.get("level") or "").lower() == "danger"]
            warns = [x.get("name") for x in risks if (x.get("level") or "").lower() == "warn"]
            info["risks"] = [x.get("name") for x in risks][:8]
            if dangers:
                reasons.append("RugCheck danger: " + "; ".join(str(d) for d in dangers[:3]))
            for w in warns:
                wl = str(w).lower()
                if "mint authority" in wl or "freeze authority" in wl:
                    reasons.append(f"RugCheck: {w}")
        jt = self.mk.jup_token_info(c["mint"])
        if jt:
            audit = jt.get("audit") or {}
            info["holders"] = jt.get("holderCount")
            info["organic_score"] = jt.get("organicScore")
            info["top_holders_pct"] = audit.get("topHoldersPercentage")
            info["dev_pct"] = audit.get("devBalancePercentage")
            if audit.get("mintAuthorityDisabled") is False:
                reasons.append("Mint authority still enabled (supply can be inflated)")
            if audit.get("freezeAuthorityDisabled") is False:
                reasons.append("Freeze authority still enabled (holders can be frozen = honeypot risk)")
            th = fnum(audit.get("topHoldersPercentage"))
            if th is not None and th > 35:
                reasons.append(f"Top holders own {th:.0f}% (concentrated)")
            dev = fnum(audit.get("devBalancePercentage"))
            if dev is not None and dev > 10:
                reasons.append(f"Developer still holds {dev:.0f}%")
            org = fnum(jt.get("organicScore"))
            if org is not None and org < 25:
                reasons.append(f"Jupiter organic score {org:.0f}/100: activity looks inorganic")
            hc = fnum(jt.get("holderCount"))
            if hc is not None and hc < 300:
                reasons.append(f"Only {int(hc)} holders")
        else:
            info["jupiter"] = "unavailable"
        if rc is None and jt is None:
            reasons.append("No contract safety data available (RugCheck and Jupiter both unreachable)")
        res = (not reasons, reasons, info)
        self.safety_cache[c["mint"]] = (self.clock(), res)
        return res

    def strategy_signals(self, c):
        """Return list of (strategy, score, reason) whose rules this snapshot meets."""
        out = []
        br_h1 = c["buys_h1"] / max(c["sells_h1"], 1)
        br_m5 = c["buys_m5"] / max(c["sells_m5"], 1)
        vol_accel = c["vol_h1"] / max(c["vol_h24"] / 24, 1) if c["vol_h24"] else 0
        age = c["age_h"] or 0
        buyers = c["buyers_h1"]

        def base_score():
            s = 40
            s += min(15, (br_h1 - 1) * 30)
            s += min(15, (vol_accel - 1) * 6)
            s += min(10, math.log10(max(c["liq"], 1)) * 2 - 8)
            if buyers:
                s += min(10, buyers / 30)
            if c.get("social_mentions"):
                s += min(5, c["social_mentions"])
            return int(max(0, min(100, s)))

        if age >= 2 and 8 <= c["chg_h1"] <= 60 and c["chg_h6"] > 0 and -3 <= c["chg_m5"] <= 8 and br_h1 >= 1.15 and vol_accel >= 1.5 and c["liq"] >= 50000:
            out.append(("MOMO", base_score(), f"Up {c['chg_h1']:.0f}% in 1h with volume {vol_accel:.1f}x its 24h pace and {br_h1:.2f} buys per sell; 5m {c['chg_m5']:+.1f}% (not spiking)."))
        if 0.25 <= age <= 8 and c["liq"] >= 30000 and (c["buys_h1"] + c["sells_h1"]) >= 300 and br_h1 >= 1.25 and 5 <= c["chg_h1"] <= 70 and -5 <= c["chg_m5"] <= 12 and (buyers is None or buyers >= 80):
            out.append(("EARLY", base_score() - 5, f"Pool {age:.1f}h old, ${c['liq']:,.0f} liquidity, {int(c['buys_h1']+c['sells_h1'])} trades in 1h" + (f" from {int(buyers)} unique buyers" if buyers else "") + f", {br_h1:.2f} buys per sell."))
        if age >= 6 and c["chg_h24"] > 30 and c["chg_h6"] > 10 and -15 <= c["chg_h1"] <= -4 and c["chg_m5"] > 0.5 and br_m5 >= 1.2 and c["liq"] >= 75000:
            out.append(("DIP", base_score(), f"Uptrend ({c['chg_h24']:+.0f}% 24h, {c['chg_h6']:+.0f}% 6h) dipped {c['chg_h1']:.0f}% in 1h; bouncing {c['chg_m5']:+.1f}% in 5m with {br_m5:.2f} buys per sell."))
        if c["attention"] and 3 <= c["chg_h1"] <= 50 and br_h1 >= 1.1 and vol_accel >= 1.3 and -4 <= c["chg_m5"] <= 8:
            out.append(("ATTN", base_score() - 5, f"Paid DexScreener promotion/profile AND real activity: {c['chg_h1']:+.0f}% 1h, volume {vol_accel:.1f}x pace, {br_h1:.2f} buys per sell."))
        return out

    def evaluate(self, c):
        hard = self.hard_filters(c)
        if hard:
            self.reject(c, hard)
            return
        sigs = [s for s in self.strategy_signals(c) if self.active_version(s[0])]
        if not sigs:
            c["status"] = "watching"
            c["reasons"] = ["Passes filters; no strategy setup yet"]
            return
        strat, score, why = max(sigs, key=lambda s: s[1])
        c["strategy"], c["score"] = strat, score
        ok, sreasons, info = self.safety(c)
        c["safety"] = info
        if not ok:
            self.reject(c, sreasons)
            return
        # require the setup on two consecutive scans (avoid one-snapshot noise)
        pend = self.state["pending"]
        now = self.clock()
        prev = pend.get(c["mint"])
        sig_rec = {"time": iso(now), "mint": c["mint"], "symbol": c["symbol"], "url": c["url"], "strategy": strat, "score": score,
                   "reason": why, "price": c["price"], "liq": c["liq"], "safety": info}
        if not prev or now - prev["ts"] > 15 * 60:
            pend[c["mint"]] = {"ts": now, "strategy": strat}
            c["status"] = "signal"
            c["reasons"] = ["Setup seen once; waiting for confirmation on next scan", why]
            sig_rec["decision"] = "waiting for confirmation"
            self.state["signals"].insert(0, sig_rec)
            del self.state["signals"][200:]
            self.alert("opportunity", f"Setup on {c['symbol']} ({strat}, score {score}): {why}", "info", c["url"])
            return
        pend.pop(c["mint"], None)
        decision = self.try_enter(c, strat, score, why)
        sig_rec["decision"] = decision
        self.state["signals"].insert(0, sig_rec)
        del self.state["signals"][200:]

    def try_enter(self, c, strat, score, why):
        p = self.state["portfolio"]
        now = self.clock()
        eq = self.equity()
        if p.get("halted"):
            c["reasons"] = ["Entries halted: " + str(p.get("halt_reason"))]
            return "skipped: entries halted"
        if p.get("pause_until") and now < p["pause_until"]:
            return "skipped: entries paused (" + str(p.get("pause_reason") or "losing streak") + ")"
        if self.state["market"].get("regime") == "risk-off":
            c["reasons"] = ["Market regime risk-off: no new entries"]
            return "skipped: market risk-off"
        if sum(1 for x in self.state["positions"] if x.get("kind", "swing") == "swing") >= RISK["max_open"]:
            return "skipped: max open positions"
        if any(x["mint"] == c["mint"] for x in self.state["positions"]):
            return "skipped: already held"
        ver = self.active_version(strat)
        if not ver:
            return "skipped: strategy retired"
        smult = 1.0
        regime_mult = 0.6 if self.state["market"].get("regime") == "cautious" else 1.0
        frac = RISK["base_frac"] * (score / 70) * smult * regime_mult
        frac = max(RISK["min_frac"] * smult * regime_mult, min(RISK["max_frac"], frac))
        size = eq * frac
        size = min(size, c["liq"] * RISK["max_liq_frac"])
        room = eq * RISK["max_invested_frac"] - p["invested"]
        size = min(size, room, p["cash"] - 1.0)
        if size < RISK["min_trade_usd"]:
            return "skipped: no room under exposure limits"
        ok = self.open_position(c, strat, score, round(size, 2), why, ver["id"], ver["exits"], "swing")
        if ok:
            return "entered"
        return "not filled: " + (self.last_fail or "rejected at execution check")

    # ---------------- phase 2: open-ended run, versions ----------------
    def migrate(self):
        s = self.state
        exp = s["experiment"]
        if exp.get("phase", 1) >= 2:
            p2 = exp.get("phase2_start_ts") or 0
            s["health"]["interruptions"] = [i for i in s["health"].get("interruptions", [])
                                            if not (i.get("minutes", 0) > 600 and i.get("from", "") < (exp.get("phase2_start") or "") <= i.get("to", ""))]
            self.ensure_versions()
            return
        if exp.get("status") != "finished" and s.get("trades"):
            return  # a phase-1 run still in progress: leave it alone
        t = self.clock()
        p = s["portfolio"]
        closed = s.get("closed", [])
        s["phase1"] = {"start": exp.get("start"), "end": exp.get("finished_at") or exp.get("end"),
                       "final_equity": p.get("equity"), "trades": len(closed),
                       "wins": sum(1 for c in closed if c["pnl_usd"] > 0), "pnl_usd": round(p.get("realized_pnl", 0), 4),
                       "cost_model": "flat: 1% latency haircut each side + $0.03 network fee, live Jupiter quote"}
        for c in closed:
            c.setdefault("version", f"{c['strategy']} v1")
            c.setdefault("kind", "swing")
        for tr in s.get("trades", []):
            tr.setdefault("version", f"{tr.get('strategy')} v1")
        exp.update({"phase": 2, "mode": "open-ended", "status": "running", "end_ts": None, "end": None,
                    "phase2_start": iso(t), "phase2_start_ts": t, "phase2_start_equity": p.get("equity")})
        p["loss_streak"] = 0
        p["pause_until"] = None
        s["health"]["status"] = "running"
        s["health"]["last_loop_ts"] = t  # the pause between phases is not a monitoring gap
        # phase-1 versions, closed
        for fam in ("MOMO", "EARLY", "DIP", "ATTN"):
            rets = [c["pnl_pct"] for c in reversed(closed) if c["strategy"] == fam]
            vid = f"{fam} v1"
            s["versions"][vid] = {"id": vid, "family": fam, "v": 1, "kind": "swing", "status": "retired",
                                  "started": exp.get("start"), "ended": iso(t), "note": "First 24 h, old flat cost model.",
                                  "verdict": "Closed when the cost model changed; too few trades to judge.",
                                  "rets": rets, "pnls": [c["pnl_usd"] for c in reversed(closed) if c["strategy"] == fam], "exits": None, "entry": None}
            self.version_stats(s["versions"][vid])
        self.ensure_versions()
        self.alert("system", "Phase 2 started: open-ended run with micro trades and realistic Phantom fills. Balance carried over from the first 24 h.", "warn")

    def ensure_versions(self):
        s = self.state
        for vid, v in s["versions"].items():
            spec = next((x for x in VERSIONS.get(v["family"], []) if x["v"] == v["v"]), None)
            if spec and v["status"] == "active" and not v.get("rets") and v["kind"] == "micro":
                v.update({"exits": spec["exits"], "entry": spec["entry"], "note": spec["note"]})
        if not s.get("swing_paused"):
            s["swing_paused"] = iso(self.clock())
            for fam in ("MOMO", "EARLY", "DIP", "ATTN"):
                for v in s["versions"].values():
                    if v["family"] == fam and v["status"] in ("active", "edge candidate"):
                        v["status"] = "retired"
                        v["ended"] = iso(self.clock())
                        v["verdict"] = SWING_PAUSE_NOTE
            self.alert("strategy", "Swing strategies paused: focusing on many small trades on liquid coins, with lower costs where pump.fun's app is cheaper than Phantom.")
        for fam, vers in VERSIONS.items():
            st = s["strategies"].setdefault(fam, {"enabled": True, "size_mult": 1.0})
            st["desc"] = STRATEGIES.get(fam) or MICRO_DESC.get(fam)
            st["kind"] = vers[0]["kind"]
            st["size_mult"] = 1.0
            fam_versions = [v for v in s["versions"].values() if v["family"] == fam and v["v"] >= vers[0]["v"]]
            if not fam_versions and not (fam in ("MOMO", "EARLY", "DIP", "ATTN") and s.get("swing_paused")):
                self.start_version(fam, vers[0])
            cur = [v for v in s["versions"].values() if v["family"] == fam and v["status"] in ("active", "edge candidate", "confirmed")]
            st["current"] = cur[0]["id"] if cur else None
            st["enabled"] = bool(cur)

    def start_version(self, fam, spec):
        vid = f"{fam} v{spec['v']}"
        self.state["versions"][vid] = {"id": vid, "family": fam, "v": spec["v"], "kind": spec["kind"], "status": "active",
                                       "started": iso(self.clock()), "ended": None, "note": spec["note"], "verdict": "Collecting trades",
                                       "rets": [], "pnls": [], "exits": spec["exits"], "entry": spec["entry"]}
        self.version_stats(self.state["versions"][vid])
        self.state["strategies"].setdefault(fam, {})["current"] = vid
        return self.state["versions"][vid]

    def active_version(self, fam):
        st = self.state["strategies"].get(fam) or {}
        v = self.state["versions"].get(st.get("current") or "")
        return v if v and v["status"] in ("active", "edge candidate", "confirmed") else None

    @staticmethod
    def version_stats(v):
        r = v.get("rets") or []
        n = len(r)
        st = {"n": n, "wins": sum(1 for x in r if x > 0), "pnl_usd": round(sum(v.get("pnls") or []), 4)}
        if n:
            m = sum(r) / n
            st["mean_pct"] = round(m, 3)
            st["median_pct"] = round(statistics.median(r), 3)
            st["win_rate"] = round(st["wins"] / n * 100, 1)
            pn = v.get("pnls") or []
            wu = [x for x in pn if x > 0]
            lu = [x for x in pn if x <= 0]
            st["avg_win_usd"] = round(sum(wu) / len(wu), 4) if wu else None
            st["avg_loss_usd"] = round(sum(lu) / len(lu), 4) if lu else None
            wp = [x for x in r if x > 0]
            lp = [x for x in r if x <= 0]
            st["avg_win_pct"] = round(sum(wp) / len(wp), 3) if wp else None
            st["avg_loss_pct"] = round(sum(lp) / len(lp), 3) if lp else None
            gw = sum(x for x in r if x > 0)
            gl = -sum(x for x in r if x < 0)
            st["profit_factor"] = round(gw / gl, 2) if gl > 0 else None
            if n >= 2:
                sd = statistics.stdev(r)
                half = 1.96 * sd / math.sqrt(n)
                st["ci_low"], st["ci_high"] = round(m - half, 3), round(m + half, 3)
        v["stats"] = st
        return st

    def record_version_trade(self, rec):
        v = self.state["versions"].get(rec.get("version") or "")
        if not v:
            return
        v["rets"].append(rec["pnl_pct"])
        v["pnls"].append(rec["pnl_usd"])
        st = self.version_stats(v)
        fam = self.state["strategies"].get(v["family"])
        if fam is not None:
            fam.update({"trades": st["n"], "wins": st["wins"], "pnl_usd": st["pnl_usd"]})
        if v["status"] in ("retired",):
            return
        n = st["n"]
        lo, hi, m = st.get("ci_low"), st.get("ci_high"), st.get("mean_pct", 0)
        if v["status"] == "edge candidate":
            fresh = v["rets"][v["confirm_from"]:]
            if len(fresh) >= JUDGE["confirm_trades"]:
                fm = sum(fresh) / len(fresh)
                if fm > 0:
                    v["status"] = "confirmed"
                    v["verdict"] = f"Confirmed on paper: profitable again over {len(fresh)} fresh trades ({fm:+.2f}% per trade after costs)."
                    self.adjust(f"{v['id']} confirmed an edge on paper over {n} trades. This is still paper trading; it is not proof it will work with real money.")
                    self.state["attention_needed"] = {"time": iso(self.clock()), "why": f"{v['id']} confirmed an edge on paper"}
                else:
                    self.retire(v, f"Failed confirmation: {fm:+.2f}% per trade over {len(fresh)} fresh trades.")
            return
        if n >= JUDGE["early_trades"] and hi is not None and hi < 0:
            self.retire(v, f"Losing clearly after {n} trades: {m:+.2f}% per trade, 95% range {lo:+.2f}% to {hi:+.2f}%.")
        elif n >= JUDGE["min_trades"] and m <= 0:
            self.retire(v, f"Losing after {n} trades: {m:+.2f}% per trade after costs.")
        elif n >= JUDGE["min_trades"] and lo is not None and lo > 0:
            v["status"] = "edge candidate"
            v["confirm_from"] = n
            v["verdict"] = f"Edge candidate after {n} trades ({m:+.2f}% per trade, 95% range {lo:+.2f}% to {hi:+.2f}%). Must stay profitable over 50 fresh trades."
            self.adjust(f"{v['id']} looks profitable after {n} trades. Checking it over 50 fresh trades before calling it an edge.")
            self.state["attention_needed"] = {"time": iso(self.clock()), "why": f"{v['id']} is an edge candidate"}
        elif n >= JUDGE["max_trades"]:
            self.retire(v, f"No edge shown after {n} trades: {m:+.2f}% per trade, 95% range {lo:+.2f}% to {hi:+.2f}%.")
        elif n >= JUDGE["min_trades"]:
            v["verdict"] = f"Inconclusive at {n} trades ({m:+.2f}% per trade, range {lo:+.2f}% to {hi:+.2f}%): running to {JUDGE['max_trades']}."
        else:
            v["verdict"] = f"Collecting trades: {n} of {JUDGE['min_trades']} needed for a verdict."

    def retire(self, v, why):
        v["status"] = "retired"
        v["ended"] = iso(self.clock())
        v["verdict"] = why
        fam = v["family"]
        nxt = [x for x in VERSIONS.get(fam, []) if x["v"] > v["v"]]
        if nxt:
            nv = self.start_version(fam, nxt[0])
            self.adjust(f"Retired {v['id']}: {why} Starting {nv['id']}: {nxt[0]['note']}")
        else:
            st = self.state["strategies"].get(fam, {})
            st["current"] = None
            st["enabled"] = False
            self.adjust(f"Retired {v['id']}: {why} No more pre-written versions of {fam}; it stays off.")
            left = [f for f in VERSIONS if self.active_version(f)]
            if not left:
                self.state["attention_needed"] = {"time": iso(self.clock()), "why": "Every pre-written strategy version has been retired"}

    def cost_model(self):
        sp = self.sol_price or 0
        last = (self.state.get("cost_live") or {}).get("last_priority") or {}
        items = [
            {"item": "App fee", "value": f"Phantom {PHANTOM_FEE*100:.2f}% per swap; pump.fun app {PUMPFUN_APP_FEE*100:.2f}% when the best route is pump.fun's own pool. The cheaper of the two is used", "source": "Phantom help centre; pump.fun fee change of Oct 17, 2026"},
            {"item": "Pool / bonding-curve fee", "value": "Inside the live Jupiter quote for the actual route (PumpSwap 0.30-1.25%, Raydium/Meteora pool fees, pump.fun curve 1.25%)", "source": "Pump.fun fee schedule; Jupiter quote API"},
            {"item": "Price impact", "value": "From the live Jupiter quote for the exact position size", "source": "Jupiter quote API"},
            {"item": "Solana base fee", "value": f"{BASE_FEE_LAMPORTS:,} lamports per swap (${BASE_FEE_LAMPORTS/1e9*sp:.4f})", "source": "Solana docs"},
            {"item": "Priority fee", "value": f"Recent fees on that pool (75th percentile of the lowest fee that got into each recent block) x {SWAP_CU_LIMIT:,} compute units, kept between {PRIORITY_FLOOR_SOL} and {PRIORITY_CAP_SOL} SOL (fallback {PRIORITY_FALLBACK_SOL} SOL)" + (f". Last: {last.get('sol')} SOL" if last else ""), "source": "Solana RPC getRecentPrioritizationFees"},
            {"item": "Execution delay", "value": f"{DELAY_RANGE[0]:.0f}-{DELAY_RANGE[1]:.0f} s between decision and landing; the fill uses a fresh quote taken after the delay", "source": "Model"},
            {"item": "Slippage limit", "value": f"Buy {SLIP_BUY*100:.0f}%, sell {SLIP_SELL*100:.0f}%, stop-loss {SLIP_STOP*100:.0f}%. If the price moves further during the delay, the transaction fails and the network fee is still paid", "source": "Model (typical wallet settings)"},
            {"item": "Dropped transactions", "value": f"{DROP_RATE*100:.0f}% never land (no fee). Buys are skipped, sells retry on the next check", "source": "Model"},
            {"item": "Token account rent", "value": f"{ATA_RENT_SOL} SOL locked on the first buy of a coin and returned when it is fully sold", "source": "Solana docs"},
            {"item": "Not modelled", "value": "Sandwich/MEV attacks, wallet or app downtime, referral discounts", "source": ""},
        ]
        self.state["judge_text"] = JUDGE_TEXT
        self.state["cost_model"] = {"route": "Each trade uses the cheaper of the two apps: pump.fun's app (0.45%) for pump.fun coins whose best route is pump.fun's own pool, otherwise Phantom's in-app swap (0.85%). Micro trades skip coins still on a launchpad curve and pools under $60k liquidity to keep costs down.",
                                    "items": items, "checked": "2026-12-19"}

    # ---------------- micro trades ----------------
    @staticmethod
    def not_meme(c):
        sym = (c.get("symbol") or "").upper().lstrip("$")
        if sym in NOT_MEME:
            return True
        pr = c.get("price") or 0
        return 0.97 <= pr <= 1.03 and abs(c.get("chg_h24") or 0) < 2  # looks like a stablecoin

    def micro_filters(self, c):
        r = []
        if self.not_meme(c):
            r.append("Stablecoin, wrapped or major token: not a memecoin")
        if c["price"] is None:
            r.append("No price")
        if c["age_h"] is None or c["age_h"] < 1:
            r.append("Pool younger than 1 h")
        if c["liq"] < MICRO["min_liq"]:
            r.append(f"Liquidity under ${MICRO['min_liq']/1000:.0f}k")
        if c["mcap"] and (c["mcap"] < 150e3 or c["mcap"] > 150e6):
            r.append("Market cap outside $150k-$150M")
        if (c.get("dex") or "").lower() in ("pumpfun", "pump.fun", "moonshot", "launchlab", "boop"):
            r.append("Still on a launchpad bonding curve (1.25% fee each way)")
        if c["mcap"] and c["liq"] and c["liq"] / c["mcap"] < 0.03:
            r.append("Thin liquidity vs market cap")
        txh1 = c["buys_h1"] + c["sells_h1"]
        if txh1 < 150:
            r.append("Under 150 trades in 1h")
        if c["buyers_h1"] and txh1 / max(c["buyers_h1"], 1) > 7:
            r.append("Likely bot or wash trading")
        if c["liq"] and c["vol_h1"] / c["liq"] > 12:
            r.append("Volume far above liquidity (wash pattern)")
        return r

    def _ret(self, mint, secs):
        tk = self.ticks.get(mint) or []
        if len(tk) < 2:
            return None
        now_t, now_p = tk[-1]
        old = [p for t, p in tk if now_t - t >= secs * 0.85]
        if not old:
            return None
        return now_p / old[-1] - 1

    def micro_signals(self, c):
        out = []
        mint = c["mint"]
        r1, r3 = self._ret(mint, 60), self._ret(mint, 180)
        tk = self.ticks.get(mint) or []
        if r1 is None or r3 is None:
            return out
        hi10 = max(p for t, p in tk if tk[-1][0] - t <= 600)
        dd = 1 - tk[-1][1] / hi10 if hi10 else 0
        bs = c["buys_m5"] / max(c["sells_m5"], 1)
        pace_h1 = c["vol_h1"] / 12 if c["vol_h1"] else 0
        pace_h6 = c["vol_h6"] / 72 if c["vol_h6"] else 0
        vm5 = c.get("vol_m5") or 0
        for fam in ("BURST", "PULLBACK", "VOLSPIKE", "TREND"):
            v = self.active_version(fam)
            if not v:
                continue
            e = v["entry"]
            if fam == "BURST":
                if e["r3"][0] <= r3 <= e["r3"][1] and r1 > e["r1"] and bs >= e["bs"] and pace_h1 and vm5 >= e["volx"] * pace_h1 and e["h1"][0] <= c["chg_h1"] <= e["h1"][1]:
                    out.append((v, f"3-min push {r3*100:+.1f}% and still rising ({r1*100:+.1f}% in 1 min); {bs:.2f} buys per sell; 5-min volume {vm5/pace_h1:.1f}x the hour's pace."))
            elif fam == "PULLBACK":
                if e["h1"][0] <= c["chg_h1"] <= e["h1"][1] and e["dd"][0] <= dd <= e["dd"][1] and r1 > e["r1"] and bs >= e["bs"]:
                    out.append((v, f"Up {c['chg_h1']:.0f}% this hour, pulled back {dd*100:.1f}% from its 10-min high and turning up ({r1*100:+.1f}% in 1 min); {bs:.2f} buys per sell."))
            elif fam == "TREND":
                if e["h1"][0] <= c["chg_h1"] <= e["h1"][1] and c["chg_h6"] > e["h6"] and e["r3"][0] <= r3 <= e["r3"][1] and r1 > e["r1"] and bs >= e["bs"]:
                    out.append((v, f"Steady climber: {c['chg_h1']:+.0f}% this hour, {c['chg_h6']:+.0f}% over 6 h, {r3*100:+.1f}% in 3 min; {bs:.2f} buys per sell."))
            elif fam == "VOLSPIKE":
                if pace_h6 and vm5 >= e["volx6"] * pace_h6 and abs(r3) < e["flat3"] and bs >= e["bs"]:
                    out.append((v, f"5-min volume {vm5/pace_h6:.1f}x its 6-hour pace while price moved only {r3*100:+.1f}% in 3 min; {bs:.2f} buys per sell."))
        return out

    def micro_tick(self):
        now = self.clock()
        held = [p for p in self.state["positions"] if p.get("kind") == "micro"]
        mints = list(dict.fromkeys(list(self.hot.keys()) + [p["mint"] for p in held]))
        if not mints:
            return
        pairs = self.mk.ds_pairs_for(mints)
        for mint, pair in pairs.items():
            price = fnum(pair.get("priceUsd"))
            if price:
                tk = self.ticks.setdefault(mint, [])
                tk.append((now, price))
                while tk and now - tk[0][0] > 900:
                    tk.pop(0)
        self.manage_positions("micro", pairs)
        p = self.state["portfolio"]
        if p.get("halted") or (p.get("pause_until") and now < p["pause_until"]) or self.state["market"].get("regime") == "risk-off":
            return
        held_mints = {x["mint"] for x in self.state["positions"]}
        n_micro = sum(1 for x in self.state["positions"] if x.get("kind") == "micro")
        for mint, base in list(self.hot.items()):
            pair = pairs.get(mint)
            if not pair or mint in held_mints:
                continue
            cd = self.state["cooldown"].get(mint)
            if cd and cd > now:
                continue
            c = self.features(mint, pair, set(base.get("sources") or []), base.get("attention"))
            if self.micro_filters(c):
                continue
            for v, why in self.micro_signals(c):
                key = (mint, v["id"])
                first = self.micro_pending.get(key)
                if not first or now - first > 3 * TICK_SEC:
                    self.micro_pending[key] = now
                    continue
                self.micro_pending.pop(key, None)
                if n_micro >= MICRO["max_open"]:
                    break
                ok, sreasons, info = self.safety(c)
                sig = {"time": iso(now), "mint": mint, "symbol": c["symbol"], "url": c["url"], "strategy": v["family"], "version": v["id"],
                       "score": None, "reason": why, "price": c["price"], "liq": c["liq"], "safety": info}
                if not ok:
                    sig["decision"] = "rejected: " + sreasons[0]
                else:
                    sig["decision"] = self.micro_enter(c, v, why)
                    if sig["decision"] == "entered":
                        n_micro += 1
                        held_mints.add(mint)
                self.state["signals"].insert(0, sig)
                del self.state["signals"][300:]
                break

    def micro_enter(self, c, v, why):
        p = self.state["portfolio"]
        eq = self.equity()
        size = min(MICRO["max_usd"], max(MICRO["min_usd"], eq * MICRO["frac"]), c["liq"] * MICRO["max_liq_frac"])
        room = eq * RISK["max_invested_frac"] - p["invested"]
        size = min(size, room, p["cash"] - 1.0)
        if size < MICRO["min_usd"]:
            return "skipped: no room under exposure limits"
        ok = self.open_position(c, v["family"], None, round(size, 2), why, v["id"], v["exits"], "micro")
        return "entered" if ok else "not filled: " + (self.last_fail or "rejected at execution check")

    # ---------------- social / narratives ----------------
    def social_scan(self, cands):
        posts = []
        rd = self.state["health"]["apis"].get("Reddit") or {}
        if rd.get("fails", 0) >= 3 and self.clock() - self.state.get("reddit_last_try", 0) < 1800:
            return
        self.state["reddit_last_try"] = self.clock()
        for sub in ("solana", "SolanaMemeCoins", "memecoins"):
            posts += self.mk.reddit_new(sub)
        if not posts:
            return
        by_symbol = {}
        for c in cands:
            by_symbol.setdefault((c["symbol"] or "").upper(), []).append(c)
        by_mint = {c["mint"]: c for c in cands}
        words = {}
        out = []
        for p in posts:
            text = p["title"] + " " + p["text"]
            tickers = sorted({t.upper() for t in TICKER_RE.findall(text)})
            mints = sorted({m for m in BASE58_RE.findall(text) if m in by_mint})
            for t in tickers:
                for c in by_symbol.get(t, []):
                    c["social_mentions"] = c.get("social_mentions", 0) + 1
            for m in mints:
                by_mint[m]["social_mentions"] = by_mint[m].get("social_mentions", 0) + 2
            for w in re.findall(r"[a-zA-Z]{4,}", p["title"].lower()):
                if w not in STOPWORDS:
                    words[w] = words.get(w, 0) + 1
            out.append({"source": p["source"], "title": p["title"], "url": p["url"], "created": p["created"],
                        "score": p["score"], "comments": p["comments"], "tickers": tickers[:6], "matched_mints": mints[:3]})
        out.sort(key=lambda x: x.get("created") or 0, reverse=True)
        self.state["social"] = out[:60]
        # narratives: recurring words across token names + post titles
        for c in cands:
            for w in re.findall(r"[a-zA-Z]{3,}", (c["name"] or "").lower()):
                if w not in STOPWORDS:
                    words[w] = words.get(w, 0) + 2
        self.state["narratives"] = sorted([{"term": k, "count": v} for k, v in words.items() if v >= 3], key=lambda x: -x["count"])[:25]

    def narratives_from_tokens(self, cands):
        words = {}
        for c in cands:
            for w in re.findall(r"[a-zA-Z]{3,}", ((c["name"] or "") + " " + (c["symbol"] or "")).lower()):
                if w not in STOPWORDS:
                    words[w] = words.get(w, 0) + 1
        return sorted([{"term": k, "count": v} for k, v in words.items() if v >= 2], key=lambda x: -x["count"])[:25]

    def refresh_sol(self):
        jp = self.mk.jup_prices([SOL_MINT]).get(SOL_MINT)
        sp = fnum((jp or {}).get("usdPrice"))
        if not sp:
            sol = self.mk.sol_price_ds()
            sp = fnum((sol or {}).get("priceUsd"))
        if sp:
            self.sol_price = sp
            self.state["market"]["sol_price"] = sp

    def update_market_regime(self, cands):
        m = self.state["market"]
        sol = self.mk.sol_price_ds()
        jp = self.mk.jup_prices([SOL_MINT]).get(SOL_MINT)
        sp = fnum((jp or {}).get("usdPrice")) or fnum((sol or {}).get("priceUsd"))
        if sp:
            self.sol_price = sp
        m["sol_price"] = self.sol_price
        m["sol_chg_h1"] = fnum(((sol or {}).get("priceChange") or {}).get("h1"))
        m["sol_chg_h24"] = fnum(((sol or {}).get("priceChange") or {}).get("h24"))
        if m["sol_chg_h24"] is None:
            m["sol_chg_h24"] = fnum((jp or {}).get("priceChange24h"))
        if sol and fnum(sol.get("priceUsd")):
            m["sol_price_dexscreener"] = fnum(sol.get("priceUsd"))
        liquid = [c for c in cands if c["liq"] >= 50000]
        med_h1 = statistics.median([c["chg_h1"] for c in liquid]) if liquid else None
        med_h24 = statistics.median([c["chg_h24"] for c in liquid]) if liquid else None
        m["median_token_chg_h1"] = med_h1
        m["median_token_chg_h24"] = med_h24
        regime = "neutral"
        notes = []
        if (m["sol_chg_h1"] is not None and m["sol_chg_h1"] < -2.5) or (med_h1 is not None and med_h1 < -10):
            regime = "risk-off"
            notes.append("SOL or the memecoin basket is falling fast")
        elif (m["sol_chg_h24"] is not None and m["sol_chg_h24"] < -6) or (med_h1 is not None and med_h1 < -4):
            regime = "cautious"
            notes.append("Weak tape: position sizes cut 40%")
        elif med_h1 is not None and med_h1 > 3:
            regime = "risk-on"
            notes.append("Broad memecoin strength")
        if m.get("regime") and m.get("regime") != regime:
            self.alert("market", f"Market regime changed: {m.get('regime')} -> {regime}. {' '.join(notes)}")
        m["regime"] = regime
        m["regime_note"] = " ".join(notes) or "Normal conditions"
        m["updated"] = iso(self.clock())
        if not self.state.get("narratives"):
            self.state["narratives"] = self.narratives_from_tokens(cands)

    def risk_checks(self):
        p = self.state["portfolio"]
        eq = self.equity()
        # daily loss brake: down 8% from the highest equity of the last 24 h
        cutoff = self.clock() - 86400
        recent = [v for t, v in self.state["equity_curve"] if t >= cutoff]
        hi = max(recent) if recent else eq
        if hi and eq < hi * (1 - RISK["day_loss_frac"]) and not (p.get("pause_until") and self.clock() < p["pause_until"]):
            p["pause_until"] = self.clock() + RISK["day_pause_minutes"] * 60
            p["pause_reason"] = f"down {(1-eq/hi)*100:.1f}% from the 24h high"
            self.adjust(f"Equity ${eq:.2f} is {(1-eq/hi)*100:.1f}% below its 24-hour high (${hi:.2f}): no new entries for {RISK['day_pause_minutes']//60} h.")
        if eq < INITIAL_CAPITAL * RISK["flatten_equity_frac"] and self.state["positions"]:
            self.adjust(f"Equity ${eq:.2f} fell below {RISK['flatten_equity_frac']*100:.0f}% of start: closing all positions and halting.")
            for pos in list(self.state["positions"]):
                self.sell(pos, 1, "Portfolio kill switch", "risk_exit")
            p["halted"] = True
            p["halt_reason"] = "Kill switch: equity below 65% of starting capital"
        elif eq < INITIAL_CAPITAL * RISK["halt_equity_frac"] and not p.get("halted"):
            p["halted"] = True
            p["halt_reason"] = f"Equity below {RISK['halt_equity_frac']*100:.0f}% of starting capital: no new entries, managing exits only"
            self.adjust(p["halt_reason"])

    # ---------------- main loop ----------------
    def record_equity(self):
        eq = self.equity()
        curve = self.state["equity_curve"]
        t = self.clock()
        if not curve or t - curve[-1][0] >= 55:
            curve.append([round(t), round(eq, 4)])
        if len(curve) > 3000:
            # keep first, then every other point of the older half
            half = len(curve) // 2
            self.state["equity_curve"] = curve[:1] + curve[1:half:2] + curve[half:]

    def finish(self):
        exp = self.state["experiment"]
        if exp["status"] == "finished":
            return
        for pos in list(self.state["positions"]):
            if not self.sell(pos, 1, "Experiment ended: closing at market for the final tally", "experiment_end"):
                pass
        exp["status"] = "finished"
        exp["finished_at"] = iso(self.clock())
        self.equity()
        self.state["health"]["status"] = "finished"
        self.alert("system", "24-hour experiment finished. Remaining positions were closed at simulated market prices.", "warn")

    def run(self, run_seconds, run_id=None):
        h = self.state["health"]
        start = self.clock()
        last_loop = h.get("last_loop_ts")
        if last_loop and start - last_loop > 180 and self.state["experiment"]["status"] == "running":
            gap = {"from": iso(last_loop), "to": iso(start), "minutes": round((start - last_loop) / 60, 1)}
            h["interruptions"].insert(0, gap)
            del h["interruptions"][100:]
            self.alert("system", f"Monitoring was down for {gap['minutes']} min ({gap['from']} to {gap['to']}). No trades or stops could run in that window.", "warn")
        h["runs"].insert(0, {"run_id": run_id, "started": iso(start)})
        del h["runs"][50:]
        h["status"] = "running"
        h["run_started"] = iso(start)
        last_disc = last_commit = last_slow = 0
        self.refresh_sol()
        self.cost_model()
        while True:
            t = self.clock()
            if t - start > run_seconds:
                break
            end_ts = self.state["experiment"].get("end_ts")
            if end_ts and t >= end_ts:
                self.finish()
                self.save()
                self.commit("experiment finished")
                return
            try:
                if t - last_slow >= PRICE_LOOP_SEC:
                    self.refresh_sol()
                    self.manage_positions("swing")
                    self.risk_checks()
                    self.record_equity()
                    last_slow = t
                if t - last_disc >= DISCOVERY_EVERY_SEC:
                    self.discover()
                    self.cost_model()
                    last_disc = t
                self.micro_tick()
                self.equity()
                h["last_loop"] = iso(t)
                h["last_loop_ts"] = t
                h["status"] = "running"
            except Exception as e:  # noqa
                self.error(f"Loop error: {e} | {traceback.format_exc()[-300:]}")
            if t - last_commit >= COMMIT_EVERY_SEC:
                self.save()
                self.commit(f"state {iso(t)}")
                last_commit = t
            sleep_for = TICK_SEC - (self.clock() - t)
            if sleep_for > 0:
                self.sleep(sleep_for)
        h["status"] = "handing off to next runner"
        self.save()
        self.commit(f"handoff {iso()}")


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--data-dir", default="data")
    ap.add_argument("--run-seconds", type=float, default=20700)
    ap.add_argument("--no-git", action="store_true")
    args = ap.parse_args()
    sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
    eng = Engine(args.data_dir, git=not args.no_git)
    eng.save()
    if eng.state["experiment"]["status"] == "finished":
        print("Experiment already finished; nothing to do.")
        return
    eng.run(args.run_seconds, os.environ.get("GITHUB_RUN_ID"))


if __name__ == "__main__":
    main()
