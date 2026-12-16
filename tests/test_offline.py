"""Offline test with synthetic API responses (no network). Run: python3 tests/test_offline.py"""
import json, os, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
import engine as E  # noqa

T0 = 1_800_000_000.0
clock = {"t": T0}
MINT = "Gd" + "x" * 40
BAD = "Bd" + "y" * 40
price = {"v": 0.01}


def pair(mint, sym, p, liq, h1=20, m5=2, h6=30, h24=50, age_h=10, buys=900, sells=600, vol_h1=60000, vol_h24=400000):
    return {"chainId": "solana", "dexId": "raydium", "url": f"https://dexscreener.com/solana/{mint}", "pairAddress": "pool" + sym,
            "baseToken": {"address": mint, "symbol": sym, "name": sym + " coin"}, "quoteToken": {"address": E.SOL_MINT},
            "priceUsd": str(p), "liquidity": {"usd": liq}, "marketCap": liq * 8, "volume": {"h1": vol_h1, "h6": vol_h1 * 4, "h24": vol_h24},
            "priceChange": {"m5": m5, "h1": h1, "h6": h6, "h24": h24}, "txns": {"h1": {"buys": buys, "sells": sells}, "m5": {"buys": 60, "sells": 40}},
            "pairCreatedAt": (clock["t"] - age_h * 3600) * 1000}


def fetch(url):
    if "token-profiles" in url:
        return [{"chainId": "solana", "tokenAddress": BAD, "url": "u", "description": "x", "links": []}]
    if "token-boosts" in url:
        return []
    if "tokens/v1/solana/" in url:
        return [pair(MINT, "GOOD", price["v"], 120000), pair(BAD, "BAD", 0.5, 8000)]
    if "search?q=SOL" in url:
        return {"pairs": [{"chainId": "solana", "baseToken": {"address": E.SOL_MINT}, "quoteToken": {"address": E.USDC_MINT},
                           "priceUsd": "200", "liquidity": {"usd": 1e7}, "priceChange": {"h1": 0.2, "h24": 1}}]}
    if "geckoterminal" in url and "ohlcv" in url:
        cs = []
        p = 1.0
        for i in range(120):
            o = p
            p *= 1.012 if i % 20 < 14 else 0.985
            cs.append([T0 + i * 300, o, max(o, p) * 1.01, min(o, p) * 0.99, p, 1000 + i * 50])
        return {"data": {"attributes": {"ohlcv_list": cs}}}
    if "geckoterminal" in url:
        return {"data": [{"attributes": {"address": "poolGOOD", "name": "GOOD / SOL", "reserve_in_usd": "120000",
                                          "transactions": {"h1": {"buyers": 300, "sellers": 200}}},
                          "relationships": {"base_token": {"data": {"id": "solana_" + MINT}}}}]}
    if "rugcheck" in url:
        return {"score_normalised": 3, "risks": []}
    if "tokens/v2/search" in url:
        return [{"id": MINT, "decimals": 6, "holderCount": 4000, "organicScore": 70,
                 "audit": {"mintAuthorityDisabled": True, "freezeAuthorityDisabled": True, "topHoldersPercentage": 18}}]
    if "price/v3" in url:
        return {E.SOL_MINT: {"usdPrice": 200, "decimals": 9}, MINT: {"usdPrice": price["v"], "decimals": 6}}
    if "swap/v1/quote" in url:
        q = dict(x.split("=") for x in url.split("?")[1].split("&"))
        amt = int(q["amount"])
        if q["inputMint"] == E.SOL_MINT:  # buy
            usd = amt / 1e9 * 200
            out = usd / price["v"] * 0.99 * 1e6
        else:
            usd = amt / 1e6 * price["v"] * 0.99
            out = usd / 200 * 1e9
        return {"outAmount": str(int(out)), "priceImpactPct": "0.004"}
    if "reddit" in url:
        return {"data": {"children": [{"data": {"title": "Anyone in $GOOD ? looks strong", "selftext": "", "permalink": "/r/x/1", "created_utc": T0}}]}}
    return None


def main():
    d = tempfile.mkdtemp()
    eng = E.Engine(d, fetcher=fetch, clock=lambda: clock["t"], git=False)
    import backtest
    eng.state["backtest"] = backtest.run_backtest(eng.mk, eng.clock)
    print("backtest:", json.dumps(eng.state["backtest"]["results"]["MOMO stop15"]))
    eng.refresh_sol()
    eng.discover()  # first sighting -> pending
    wl = {w["symbol"]: w for w in eng.state["watchlist"]}
    print("after scan 1:", {k: (v["status"], v["reasons"][:1]) for k, v in wl.items()})
    assert wl["BAD"]["status"] == "rejected"
    clock["t"] += 180
    eng.discover()  # confirmation -> entry
    assert len(eng.state["positions"]) == 1, eng.state["signals"][:2]
    pos = eng.state["positions"][0]
    print("entered", pos["symbol"], "cost", round(pos["cost_usd"], 2), "qty", round(pos["qty"]), "entry", pos["entry_price"])
    # rally to TP1
    for step in range(12):
        clock["t"] += 600
        price["v"] *= 1.04
        eng.manage_positions(); eng.record_equity()
    print("after rally: positions", len(eng.state["positions"]), "trades", len(eng.state["trades"]))
    # crash to trailing stop
    for step in range(6):
        clock["t"] += 300
        price["v"] *= 0.93
        eng.manage_positions(); eng.risk_checks(); eng.record_equity()
    p = eng.state["portfolio"]
    eng.equity()
    print("positions", len(eng.state["positions"]), "cash", round(p["cash"], 2), "realized", round(p["realized_pnl"], 2),
          "fees", round(p["fees_usd"], 2), "slip", round(p["slippage_usd"], 2), "equity", p["equity"], "maxdd", p["max_drawdown_pct"])
    for t in eng.state["trades"]:
        print(" ", t["side"], t["symbol"], t["usd"], t.get("pnl_usd"), t["reason"][:70])
    assert eng.state["closed"], "position should be closed"
    assert abs(p["cash"] - p["equity"]) < 1e-3
    # finish
    clock["t"] = eng.state["experiment"]["end_ts"] + 1
    eng.finish()
    eng.save()
    assert os.path.exists(os.path.join(d, "trades.csv"))
    print("social:", eng.state["social"][:1])
    print("OK")


if __name__ == "__main__":
    main()
