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

PRICE_LOOP_SEC = 60          # refresh open positions + quick checks
DISCOVERY_EVERY_SEC = 180    # full scan for new opportunities
COMMIT_EVERY_SEC = 300       # push state for the dashboard

NETWORK_FEE_USD = 0.03       # base + priority fee per simulated swap (estimate)
LATENCY_SLIP = 0.010         # extra 1% adverse move between signal and fill
FALLBACK_COST = 0.0125       # AMM fee + slippage when no Jupiter quote is available

RISK = {
    "max_open": 5,
    "max_invested_frac": 0.70,     # keep >= 30% cash
    "base_frac": 0.08,             # 8% of equity per position at score 70
    "min_frac": 0.05,
    "max_frac": 0.12,
    "max_liq_frac": 0.015,         # never more than 1.5% of pool liquidity
    "halt_equity_frac": 0.85,      # stop new entries below 85% of start
    "flatten_equity_frac": 0.75,   # close everything below 75% of start
    "loss_streak_pause": 3,
    "pause_minutes": 60,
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
    }
    API_NAMES = {
        "api.dexscreener.com": "DexScreener",
        "api.geckoterminal.com": "GeckoTerminal",
        "api.rugcheck.xyz": "RugCheck",
        "lite-api.jup.ag": "Jupiter",
        "www.reddit.com": "Reddit",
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
        "seq": 0,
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

    def save(self):
        os.makedirs(self.data_dir, exist_ok=True)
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
        eq = p["cash"] + val
        p["equity"] = round(eq, 4)
        p["invested"] = round(cost, 4)
        p["market_value"] = round(val, 4)
        p["unrealized_pnl"] = round(val - cost, 4)
        p["peak_equity"] = max(p["peak_equity"], eq)
        dd = (p["peak_equity"] - eq) / p["peak_equity"] * 100 if p["peak_equity"] else 0
        p["max_drawdown_pct"] = round(max(p["max_drawdown_pct"], dd), 3)
        p["drawdown_pct"] = round(dd, 3)
        return eq

    # ---------------- simulated execution ----------------
    def _decimals(self, mint):
        if mint in self.mk.decimals:
            return self.mk.decimals[mint]
        self.mk.jup_prices([mint])
        if mint not in self.mk.decimals:
            self.mk.jup_token_info(mint)
        return self.mk.decimals.get(mint)

    def sim_buy(self, mint, usd, ref_price, liq):
        """Returns dict(qty, price, fee, impact_pct, method, slip_cost) or None."""
        dec = self._decimals(mint)
        if self.sol_price and dec is not None:
            lamports = usd / self.sol_price * 1e9
            q = self.mk.jup_quote(SOL_MINT, mint, lamports)
            if q:
                out = int(q["outAmount"]) / (10 ** dec)
                impact = abs(fnum(q.get("priceImpactPct"), 0)) * 100
                qty = out * (1 - LATENCY_SLIP)
                spend = usd + NETWORK_FEE_USD
                price = usd / qty
                slip_cost = max(0.0, usd - qty * ref_price) if ref_price else 0.0
                return {"qty": qty, "price": price, "fee": NETWORK_FEE_USD, "impact_pct": round(impact, 3),
                        "method": "Jupiter quote (simulated fill, 1% latency haircut)", "spend": spend, "slip_cost": slip_cost}
        if not ref_price:
            return None
        impact = min(0.15, 2 * usd / max(liq or 1, 1))
        price = ref_price * (1 + FALLBACK_COST + impact + LATENCY_SLIP)
        qty = usd / price
        return {"qty": qty, "price": price, "fee": NETWORK_FEE_USD, "impact_pct": round(impact * 100, 3),
                "method": "DexScreener price + modeled cost (no Jupiter quote)", "spend": usd + NETWORK_FEE_USD,
                "slip_cost": usd - qty * ref_price}

    def quote_sell(self, mint, qty, ref_price, liq):
        """Value of selling qty now. Returns dict(usd, price, impact_pct, method) or None."""
        dec = self._decimals(mint)
        if self.sol_price and dec is not None and qty > 0:
            q = self.mk.jup_quote(mint, SOL_MINT, qty * (10 ** dec))
            if q:
                sol_out = int(q["outAmount"]) / 1e9
                usd = sol_out * self.sol_price * (1 - LATENCY_SLIP) - NETWORK_FEE_USD
                impact = abs(fnum(q.get("priceImpactPct"), 0)) * 100
                return {"usd": max(usd, 0.0), "price": max(usd, 0) / qty, "impact_pct": round(impact, 3),
                        "method": "Jupiter quote (simulated fill, 1% latency haircut)", "fee": NETWORK_FEE_USD}
        if not ref_price:
            return None
        gross = qty * ref_price
        impact = min(0.3, 2 * gross / max(liq or 1, 1))
        usd = gross * (1 - FALLBACK_COST - impact - LATENCY_SLIP) - NETWORK_FEE_USD
        return {"usd": max(usd, 0.0), "price": max(usd, 0) / qty if qty else 0, "impact_pct": round(impact * 100, 3),
                "method": "DexScreener price + modeled cost (no Jupiter quote)", "fee": NETWORK_FEE_USD}

    def record_trade(self, **kw):
        self.state["seq"] += 1
        kw.setdefault("time", iso(self.clock()))
        kw["id"] = self.state["seq"]
        kw["simulated"] = True
        self.state["trades"].insert(0, kw)
        self.state["health"]["last_trade"] = kw["time"]
        return kw

    def open_position(self, cand, strat, score, size_usd, reason):
        p = self.state["portfolio"]
        fill = self.sim_buy(cand["mint"], size_usd, cand["price"], cand["liq"])
        if not fill:
            self.reject(cand, ["Could not price a simulated buy (no quote and no price)"])
            return
        # honeypot-ish check: can we get a sell quote back for what we'd hold?
        back = self.quote_sell(cand["mint"], fill["qty"], cand["price"], cand["liq"])
        if back is None or back["usd"] < size_usd * 0.80:
            self.reject(cand, [f"Round-trip check failed: selling right after buying would return {('$%.2f' % back['usd']) if back else 'nothing'} of ${size_usd:.2f}"])
            return
        if fill["impact_pct"] > 3.0:
            self.reject(cand, [f"Price impact {fill['impact_pct']:.2f}% too high for ${size_usd:.0f}"])
            return
        self.state["seq"] += 1
        pid = f"P{self.state['seq']}"
        ex = EXITS.get(strat, EXITS["default"])
        pos = {
            "id": pid, "mint": cand["mint"], "symbol": cand["symbol"], "name": cand["name"], "url": cand["url"],
            "strategy": strat, "score": score, "entry_time": iso(self.clock()), "entry_ts": self.clock(),
            "entry_price": fill["price"], "ref_price_at_entry": cand["price"], "qty": fill["qty"], "remaining_qty": fill["qty"],
            "cost_usd": fill["spend"], "remaining_cost": fill["spend"], "realized_usd": 0.0,
            "peak_price": cand["price"], "stop_price": cand["price"] * (1 - ex["stop"]), "tp1_done": False, "tp2_done": False,
            "last_price": cand["price"], "entry_liq": cand["liq"], "last_liq": cand["liq"], "reason": reason,
            "exit_value": back["usd"], "exec": fill["method"], "entry_impact_pct": fill["impact_pct"], "miss": 0,
            "rules": ex,
        }
        p["cash"] -= fill["spend"]
        p["fees_usd"] += fill["fee"]
        p["slippage_usd"] += fill["slip_cost"]
        self.state["positions"].append(pos)
        self.record_trade(side="BUY", position_id=pid, mint=cand["mint"], symbol=cand["symbol"], strategy=strat,
                          qty=round(fill["qty"], 6), price_usd=fill["price"], usd=round(fill["spend"], 4), fee_usd=fill["fee"],
                          impact_pct=fill["impact_pct"], method=fill["method"], reason=reason, url=cand["url"])
        self.alert("buy", f"Simulated BUY {cand['symbol']} ${fill['spend']:.2f} via {strat} (score {score}). {reason}", "trade", cand["url"])
        cand["status"] = "held"

    def sell(self, pos, frac, reason, kind):
        qty = pos["remaining_qty"] * frac if frac < 1 else pos["remaining_qty"]
        q = self.quote_sell(pos["mint"], qty, pos.get("last_price"), pos.get("last_liq"))
        if q is None:
            self.error(f"Could not price simulated sell of {pos['symbol']}; will retry")
            pos["sell_fail"] = pos.get("sell_fail", 0) + 1
            if pos["sell_fail"] == 3:
                self.alert("risk", f"{pos['symbol']}: no sell quote 3 times in a row. Possible liquidity pull or honeypot.", "warn", pos["url"])
            return False
        cost_part = pos["remaining_cost"] * (qty / pos["remaining_qty"])
        pnl = q["usd"] - cost_part
        p = self.state["portfolio"]
        p["cash"] += q["usd"]
        p["realized_pnl"] += pnl
        p["fees_usd"] += q["fee"]
        mid = pos.get("last_price") or 0
        p["slippage_usd"] += max(0.0, qty * mid - (q["usd"] + q["fee"])) if mid else 0
        pos["remaining_qty"] -= qty
        pos["remaining_cost"] -= cost_part
        pos["realized_usd"] += q["usd"]
        self.record_trade(side="SELL", position_id=pos["id"], mint=pos["mint"], symbol=pos["symbol"], strategy=pos["strategy"],
                          qty=round(qty, 6), price_usd=q["price"], usd=round(q["usd"], 4), fee_usd=q["fee"], impact_pct=q["impact_pct"],
                          method=q["method"], reason=reason, pnl_usd=round(pnl, 4), exit_kind=kind, url=pos["url"])
        level = "trade"
        self.alert(kind if kind in ("stop_loss", "take_profit") else "sell",
                   f"Simulated SELL {pos['symbol']} {int(frac*100) if frac < 1 else 100}% for ${q['usd']:.2f} (P&L ${pnl:+.2f}). {reason}", level, pos["url"])
        if pos["remaining_qty"] <= 1e-12 or frac >= 1:
            self.close_position(pos, reason, kind)
        return True

    def close_position(self, pos, reason, kind):
        self.state["positions"] = [x for x in self.state["positions"] if x["id"] != pos["id"]]
        total_pnl = pos["realized_usd"] - pos["cost_usd"]
        hold_min = (self.clock() - pos["entry_ts"]) / 60
        rec = {k: pos[k] for k in ("id", "mint", "symbol", "name", "url", "strategy", "score", "entry_time", "entry_price", "qty", "cost_usd", "reason", "exec")}
        rec.update({"exit_time": iso(self.clock()), "exit_reason": reason, "exit_kind": kind, "proceeds_usd": round(pos["realized_usd"], 4),
                    "pnl_usd": round(total_pnl, 4), "pnl_pct": round(total_pnl / pos["cost_usd"] * 100, 2) if pos["cost_usd"] else 0,
                    "hold_min": round(hold_min, 1), "peak_price": pos["peak_price"]})
        self.state["closed"].insert(0, rec)
        self.state["cooldown"][pos["mint"]] = self.clock() + RISK["cooldown_minutes"] * 60
        port = self.state["portfolio"]
        if total_pnl < 0:
            port["loss_streak"] = port.get("loss_streak", 0) + 1
            if port["loss_streak"] >= RISK["loss_streak_pause"]:
                port["pause_until"] = self.clock() + RISK["pause_minutes"] * 60
                self.adjust(f"{port['loss_streak']} losing trades in a row: pausing new entries for {RISK['pause_minutes']} min.")
                port["loss_streak"] = 0
        else:
            port["loss_streak"] = 0
        self.review_strategies()

    # ---------------- position management ----------------
    def manage_positions(self):
        if not self.state["positions"]:
            return
        mints = [p["mint"] for p in self.state["positions"]]
        pairs = self.mk.ds_pairs_for(mints)
        jp = self.mk.jup_prices(mints)
        now = self.clock()
        for pos in list(self.state["positions"]):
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
            q = self.quote_sell(pos["mint"], pos["remaining_qty"], price, pos.get("last_liq"))
            pos["exit_value"] = q["usd"] if q else None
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
                if self.sell(pos, ex["tp1_frac"], f"Take-profit 1 at {gain*100:+.1f}%: selling {int(ex['tp1_frac']*100)}%", "take_profit"):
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
                self.sell(pos, 1, f"Time stop: {held_h:.1f}h held with only {gain*100:+.1f}%", "time_exit")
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
        for kind, pages in (("trending_pools", 2), ("new_pools", 2)):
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

        mints = list(sources.keys())[:240]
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
            "mcap": fnum(p.get("marketCap")) or fnum(p.get("fdv")), "vol_h1": fnum(vol.get("h1"), 0), "vol_h6": fnum(vol.get("h6"), 0),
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
        sigs = [s for s in self.strategy_signals(c) if self.state["strategies"].get(s[0], {}).get("enabled", True)]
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
            return "skipped: paused after losing streak"
        if self.state["market"].get("regime") == "risk-off":
            c["reasons"] = ["Market regime risk-off: no new entries"]
            return "skipped: market risk-off"
        if len(self.state["positions"]) >= RISK["max_open"]:
            return "skipped: max open positions"
        if any(x["mint"] == c["mint"] for x in self.state["positions"]):
            return "skipped: already held"
        smult = self.state["strategies"][strat]["size_mult"]
        regime_mult = 0.6 if self.state["market"].get("regime") == "cautious" else 1.0
        frac = RISK["base_frac"] * (score / 70) * smult * regime_mult
        frac = max(RISK["min_frac"] * smult * regime_mult, min(RISK["max_frac"], frac))
        size = eq * frac
        size = min(size, c["liq"] * RISK["max_liq_frac"])
        room = eq * RISK["max_invested_frac"] - p["invested"]
        size = min(size, room, p["cash"] - NETWORK_FEE_USD)
        if size < RISK["min_trade_usd"]:
            return "skipped: no room under exposure limits"
        n_before = len(self.state["positions"])
        self.open_position(c, strat, score, round(size, 2), why)
        return "entered" if len(self.state["positions"]) > n_before else "rejected at execution check"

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

    # ---------------- strategy review (adaptation) ----------------
    def review_strategies(self):
        for name, st in self.state["strategies"].items():
            closed = [c for c in self.state["closed"] if c["strategy"] == name]
            n = len(closed)
            pnl = sum(c["pnl_usd"] for c in closed)
            wins = sum(1 for c in closed if c["pnl_usd"] > 0)
            st.update({"trades": n, "wins": wins, "pnl_usd": round(pnl, 4)})
            if not st["enabled"]:
                continue
            if n >= 6 and pnl < 0 and wins / n < 0.35:
                st["enabled"] = False
                self.adjust(f"Disabled {name}: {n} trades, {wins} wins, ${pnl:+.2f}. Small sample, but losses are consistent.")
            elif n >= 4 and pnl < 0 and wins / n < 0.30 and st["size_mult"] > 0.5:
                st["size_mult"] = 0.5
                self.adjust(f"Halved size for {name}: {n} trades, {wins} wins, ${pnl:+.2f}.")
            elif n >= 4 and pnl > 0 and wins / n >= 0.5 and st["size_mult"] < 1.25:
                st["size_mult"] = 1.25
                self.adjust(f"Raised size 25% for {name}: {n} trades, {wins} wins, ${pnl:+.2f}.")

    def risk_checks(self):
        p = self.state["portfolio"]
        eq = self.equity()
        if eq < INITIAL_CAPITAL * RISK["flatten_equity_frac"] and self.state["positions"]:
            self.adjust(f"Equity ${eq:.2f} fell below {RISK['flatten_equity_frac']*100:.0f}% of start: closing all positions and halting.")
            for pos in list(self.state["positions"]):
                self.sell(pos, 1, "Portfolio kill switch", "risk_exit")
            p["halted"] = True
            p["halt_reason"] = "Kill switch: equity below 75% of starting capital"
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
            self.alert("system", f"Monitoring was down for {gap['minutes']} min ({gap['from']} to {gap['to']}). No trades or stops could run in that window.", "warn")
        h["runs"].insert(0, {"run_id": run_id, "started": iso(start)})
        del h["runs"][50:]
        h["status"] = "running"
        h["run_started"] = iso(start)
        last_disc = 0
        last_commit = 0
        if self.state.get("backtest") is None:
            try:
                from backtest import run_backtest
                self.state["backtest"] = run_backtest(self.mk, self.clock)
                self.alert("system", "Backtest on recent 5-minute candles finished (see Strategy tab).")
            except Exception as e:  # noqa
                self.state["backtest"] = {"error": str(e)[:300]}
                self.error(f"Backtest failed: {e}")
        while True:
            t = self.clock()
            if t - start > run_seconds:
                break
            if t >= self.state["experiment"]["end_ts"]:
                self.finish()
                self.save()
                self.commit("experiment finished")
                return
            try:
                self.refresh_sol()
                self.manage_positions()
                self.risk_checks()
                if t - last_disc >= DISCOVERY_EVERY_SEC:
                    self.discover()
                    last_disc = t
                self.record_equity()
                h["last_loop"] = iso(t)
                h["last_loop_ts"] = t
                h["status"] = "running"
                h["last_refresh"] = iso(self.clock())
            except Exception as e:  # noqa
                self.error(f"Loop error: {e} | {traceback.format_exc()[-300:]}")
            self.save()
            if t - last_commit >= COMMIT_EVERY_SEC:
                self.commit(f"state {iso(t)}")
                last_commit = t
            sleep_for = PRICE_LOOP_SEC - (self.clock() - t)
            if sleep_for > 0:
                time.sleep(sleep_for)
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
    if eng.state["experiment"]["status"] == "finished":
        print("Experiment already finished; nothing to do.")
        return
    eng.run(args.run_seconds, os.environ.get("GITHUB_RUN_ID"))


if __name__ == "__main__":
    main()
