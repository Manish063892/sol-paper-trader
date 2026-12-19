"""Offline test with synthetic API responses (no network). Run: python3 tests/test_offline.py"""
import json, os, random, sys, tempfile
sys.path.insert(0, os.path.join(os.path.dirname(__file__), "..", "engine"))
import engine as E  # noqa

T0 = 1_800_000_000.0
clock = {"t": T0}
MINT = "Gd" + "x" * 40
price = {"v": 0.01}
vm5 = {"v": 6000}
quote_hook = {"factor": 1.0, "calls": 0, "drop_after": None}


def pair(mint, sym, p, liq, h1=20, m5=2, h6=30, h24=50, age_h=10, buys=900, sells=600, vol_h1=60000, vol_h24=400000, vol_m5=15000):
    return {"chainId": "solana", "dexId": "raydium", "url": f"https://dexscreener.com/solana/{mint}", "pairAddress": "pool" + sym,
            "baseToken": {"address": mint, "symbol": sym, "name": sym + " coin"}, "quoteToken": {"address": E.SOL_MINT},
            "priceUsd": str(p), "liquidity": {"usd": liq}, "marketCap": liq * 8, "volume": {"m5": vol_m5, "h1": vol_h1, "h6": vol_h1 * 4, "h24": vol_h24},
            "priceChange": {"m5": m5, "h1": h1, "h6": h6, "h24": h24}, "txns": {"h1": {"buys": buys, "sells": sells}, "m5": {"buys": 60, "sells": 40}},
            "pairCreatedAt": (clock["t"] - age_h * 3600) * 1000}


def fetch(url, payload=None):
    if payload is not None:  # Solana RPC
        return {"result": [{"slot": i, "prioritizationFee": 0 if i % 3 else 200000} for i in range(150)]}
    if "token-profiles" in url or "token-boosts" in url:
        return []
    if "tokens/v1/solana/" in url:
        return [pair(MINT, "GOOD", price["v"], 120000, h1=5, vol_m5=vm5["v"])]  # h1=5 keeps swing MOMO quiet
    if "search?q=SOL" in url:
        return {"pairs": [{"chainId": "solana", "baseToken": {"address": E.SOL_MINT}, "quoteToken": {"address": E.USDC_MINT},
                           "priceUsd": "200", "liquidity": {"usd": 1e7}, "priceChange": {"h1": 0.2, "h24": 1}}]}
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
        quote_hook["calls"] += 1
        q = dict(x.split("=") for x in url.split("?")[1].split("&"))
        amt = int(q["amount"])
        f = quote_hook["factor"] if quote_hook["drop_after"] is not None and quote_hook["calls"] > quote_hook["drop_after"] else 1.0
        if q["inputMint"] == E.SOL_MINT:
            out = amt / 1e9 * 200 / (price["v"] / f) * 0.995 * 1e6
        else:
            out = amt / 1e6 * price["v"] * f * 0.995 / 200 * 1e9
        return {"outAmount": str(int(out)), "priceImpactPct": "0.002",
                "routePlan": [{"swapInfo": {"label": "Raydium CPMM"}}]}
    if "reddit" in url:
        return None
    return None


def tick(eng, dt=15):
    clock["t"] += dt
    eng.micro_tick()


def main():
    E.DROP_RATE = 0.0
    d = tempfile.mkdtemp()
    # a finished phase-1 state, as on the data branch
    st = E.new_state()
    st["experiment"]["status"] = "finished"
    st["closed"] = [{"strategy": "EARLY", "pnl_pct": -5.0, "pnl_usd": -1.0}]
    st["trades"] = [{"strategy": "EARLY", "side": "SELL"}]
    st["portfolio"]["cash"] = st["portfolio"]["equity"] = 286.28
    json.dump(st, open(os.path.join(d, "state.json"), "w"))
    eng = E.Engine(d, fetcher=fetch, clock=lambda: clock["t"], git=False)
    eng.rng = random.Random(1)
    exp = eng.state["experiment"]
    assert exp["phase"] == 2 and exp["status"] == "running" and exp["end_ts"] is None, exp
    assert eng.state["versions"]["EARLY v1"]["status"] == "retired"
    assert eng.active_version("BURST")["id"] == "BURST v1" and eng.active_version("MOMO") is None and eng.active_version("TREND")
    print("migrated:", sorted(eng.state["versions"]))

    eng.refresh_sol()
    eng.cost_model()
    eng.discover()
    assert MINT in eng.hot, eng.hot
    for _ in range(12):
        tick(eng)  # flat price, warm-up
    assert not eng.state["positions"]
    vm5["v"] = 12000
    for _ in range(3):
        price["v"] *= 1.012
        tick(eng)
    sigs = [s for s in eng.state["signals"] if s.get("version") == "BURST v1"]
    print("signals:", [(s["decision"], s["reason"][:60]) for s in sigs[:3]])
    assert eng.state["positions"], "micro entry expected"
    pos = eng.state["positions"][0]
    p = eng.state["portfolio"]
    buy = eng.state["trades"][0]
    print("entered", pos["version"], "cost", round(pos["cost_usd"], 3), "phantom fee", buy["phantom_fee_usd"], "network fee", buy["network_fee_usd"],
          "delay", buy["delay_s"], "route", buy["route"], "rent locked", round(p["rent_locked_usd"], 3))
    assert 12 <= pos["cost_usd"] <= 18.5 and buy["phantom_fee_usd"] > 0.08 and p["rent_locked_usd"] > 0

    # take profit
    price["v"] *= 1.09
    tick(eng)
    assert not eng.state["positions"], eng.state["positions"]
    c = eng.state["closed"][0]
    print("closed", c["version"], c["exit_reason"], "pnl", c["pnl_usd"], c["pnl_pct"], "%")
    eng.equity()
    assert abs(p["cash"] - p["equity"]) < 1e-3 and p["rent_locked_usd"] < 1e-9, (p["cash"], p["equity"], p["rent_locked_usd"])
    assert eng.state["versions"][pos["version"]]["stats"]["n"] == 1

    # failed buy: price jumps 6% during the delay (beyond the 3% limit) -> fee paid, no position
    before_fail = p.get("failed_tx", 0)
    eng.state["cooldown"].clear()
    cand = dict(eng.hot[MINT]); cand["price"] = price["v"]
    quote_hook.update(factor=0.94, calls=0, drop_after=2)  # calls 1-2 = round-trip check + pre-delay quote
    ok = eng.open_position(cand, "BURST", None, 12.0, "test", "BURST v1", E.VERSIONS["BURST"][0]["exits"], "micro")
    quote_hook.update(factor=1.0, drop_after=None)
    assert not ok and p["failed_tx"] == before_fail + 1 and eng.state["failed_txs"][0]["fee_usd"] > 0, eng.state["failed_txs"][:1]
    print("slippage failure:", eng.state["failed_txs"][0]["why"])

    # dropped buy
    E.DROP_RATE = 1.0
    ok = eng.open_position(cand, "BURST", None, 12.0, "test", "BURST v1", E.VERSIONS["BURST"][0]["exits"], "micro")
    E.DROP_RATE = 0.0
    assert not ok and p["dropped_tx"] == 1
    print("dropped:", eng.state["failed_txs"][0]["why"])

    # version judge: 20 clear losses retire BURST v1 early and start v2
    for i in range(20):
        eng.record_version_trade({"version": "BURST v1", "pnl_pct": -6.0 - (i % 3), "pnl_usd": -0.7})
    v1 = eng.state["versions"]["BURST v1"]
    assert v1["status"] == "retired", v1["verdict"]
    assert eng.active_version("BURST")["id"] == "BURST v2"
    print("judge:", v1["verdict"])
    # edge candidate path
    for i in range(50):
        eng.record_version_trade({"version": "PULLBACK v1", "pnl_pct": 3.0 + (i % 5), "pnl_usd": 0.4})
    assert eng.state["versions"]["PULLBACK v1"]["status"] == "edge candidate"
    for i in range(50):
        eng.record_version_trade({"version": "PULLBACK v1", "pnl_pct": -2.0, "pnl_usd": -0.3})
    assert eng.state["versions"]["PULLBACK v1"]["status"] == "retired" and eng.active_version("PULLBACK")["id"] == "PULLBACK v2"
    print("confirmation:", eng.state["versions"]["PULLBACK v1"]["verdict"])

    eng.save()
    assert os.path.exists(os.path.join(d, "trades.csv"))
    json.dumps(eng.state)
    print("cost model items:", len(eng.state["cost_model"]["items"]))
    print("OK")


if __name__ == "__main__":
    main()
