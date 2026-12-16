"""
Small, honest backtest on recent GeckoTerminal 5-minute candles.

Limits (reported with the results):
- Candles only: no buy/sell counts, unique buyers or contract checks exist in history,
  so only the price/volume part of MOMO and DIP can be tested. EARLY and ATTN cannot.
- Survivorship bias: the pools sampled are the ones trending or new NOW, so tokens
  that already died are under-represented. Real results would likely be worse.
- Fills at the next candle's open, with a flat 2.5% round-trip cost (AMM fee,
  slippage, network fee). Stops are checked on candle lows, take-profits on highs;
  when both hit in one candle the stop is assumed first (pessimistic).
- Parameters were set before looking at these results and are not tuned on them.
"""
import statistics

ROUND_TRIP_COST = 0.025


def _sim(candles, entry_rule, stop=0.15, tp1=0.35, trail=0.18, trail_arm=0.20, max_bars=48):
    trades = []
    i = 13
    n = len(candles)
    while i < n - 1:
        if not entry_rule(candles, i):
            i += 1
            continue
        entry = candles[i + 1][1]  # next open
        if not entry or entry <= 0:
            i += 1
            continue
        stop_p = entry * (1 - stop)
        peak = entry
        half_done = False
        realized = 0.0
        size_left = 1.0
        exit_bar = None
        for j in range(i + 1, min(n, i + 1 + max_bars)):
            o, h, l, c = candles[j][1:5]
            if l <= stop_p:
                realized += size_left * (stop_p / entry - 1)
                size_left = 0
                exit_bar = j
                break
            if not half_done and h >= entry * (1 + tp1):
                realized += 0.5 * tp1
                size_left = 0.5
                half_done = True
                stop_p = max(stop_p, entry * 1.02)
            peak = max(peak, h)
            if half_done or peak >= entry * (1 + trail_arm):
                stop_p = max(stop_p, peak * (1 - trail))
            exit_bar = j
        if size_left > 0 and exit_bar is not None:
            realized += size_left * (candles[exit_bar][4] / entry - 1)
        trades.append({"ret": realized - ROUND_TRIP_COST, "bars": (exit_bar or i) - i})
        i = (exit_bar or i) + 1
    return trades


def momo_rule(cs, i):
    c_now = cs[i][4]
    c_1h = cs[i - 12][4]
    if not c_1h:
        return False
    r1h = c_now / c_1h - 1
    r5 = c_now / cs[i][1] - 1 if cs[i][1] else 0
    v_recent = sum(x[5] for x in cs[i - 11:i + 1])
    v_prev = sum(x[5] for x in cs[max(0, i - 23):i - 11]) or 1e-9
    return 0.08 <= r1h <= 0.60 and -0.03 <= r5 <= 0.08 and v_recent >= 1.5 * v_prev


def dip_rule(cs, i):
    if i < 72:
        return False
    c_now = cs[i][4]
    r6h = c_now / cs[i - 72][4] - 1 if cs[i - 72][4] else 0
    r1h = c_now / cs[i - 12][4] - 1 if cs[i - 12][4] else 0
    r5 = c_now / cs[i][1] - 1 if cs[i][1] else 0
    return r6h > 0.10 and -0.15 <= r1h <= -0.04 and r5 > 0.005


def summarize(trades):
    if not trades:
        return {"trades": 0}
    rets = [t["ret"] for t in trades]
    wins = [r for r in rets if r > 0]
    losses = [r for r in rets if r <= 0]
    eq, peak, mdd = 1.0, 1.0, 0.0
    for r in rets:
        eq *= 1 + 0.08 * r  # 8% position sizing, sequential
        peak = max(peak, eq)
        mdd = max(mdd, (peak - eq) / peak)
    return {
        "trades": len(rets), "win_rate": round(len(wins) / len(rets) * 100, 1),
        "avg_ret_pct": round(statistics.mean(rets) * 100, 2),
        "median_ret_pct": round(statistics.median(rets) * 100, 2),
        "avg_win_pct": round(statistics.mean(wins) * 100, 2) if wins else None,
        "avg_loss_pct": round(statistics.mean(losses) * 100, 2) if losses else None,
        "profit_factor": round(sum(wins) / abs(sum(losses)), 2) if losses and sum(losses) != 0 else None,
        "portfolio_ret_pct_at_8pct_size": round((eq - 1) * 100, 2), "max_dd_pct": round(mdd * 100, 2),
        "avg_hold_min": round(statistics.mean(t["bars"] for t in trades) * 5, 1),
    }


def run_backtest(mk, clock, max_pools=24):
    pools = []
    for kind in ("trending_pools", "new_pools"):
        for pg in (1, 2):
            pools += [p for p in mk.gt_pools(kind, pg) if (p.get("reserve") or 0) >= 30000]
    seen, uniq = set(), []
    for p in pools:
        if p["pool"] and p["pool"] not in seen:
            seen.add(p["pool"])
            uniq.append(p)
    uniq = uniq[:max_pools]
    variants = {
        "MOMO stop15": (momo_rule, {"stop": 0.15}),
        "MOMO stop10": (momo_rule, {"stop": 0.10}),
        "MOMO stop20": (momo_rule, {"stop": 0.20}),
        "DIP stop15": (dip_rule, {"stop": 0.15}),
    }
    res = {k: [] for k in variants}
    hold = []
    used = 0
    skipped = 0
    for p in uniq:
        cs = [r for r in mk.gt_ohlcv(p["pool"], 5, 300) if all((x or 0) > 0 for x in r[1:5])]
        if len(cs) < 40:
            continue
        lo, hi = min(r[3] for r in cs), max(r[2] for r in cs)
        if hi / lo > 1000:
            skipped += 1  # broken or launch-phase data (price moved >1000x): unusable
            continue
        used += 1
        # buy-and-hold baseline over the same window (entry at first open)
        if cs[0][1]:
            hold.append({"ret": cs[-1][4] / cs[0][1] - 1 - ROUND_TRIP_COST, "bars": len(cs)})
        for k, (rule, kw) in variants.items():
            res[k] += _sim(cs, rule, **kw)
    out = {k: summarize(v) for k, v in res.items()}
    out["Buy and hold (baseline)"] = summarize(hold)
    return {
        "ran_at": __import__("datetime").datetime.fromtimestamp(clock(), __import__("datetime").timezone.utc).isoformat(timespec="seconds"),
        "pools_tested": used, "pools_skipped_bad_data": skipped, "candle": "5 min, up to 300 candles (~25h) per pool",
        "results": out,
        "caveats": [
            "Survivorship bias: sampled pools are trending or new right now, so dead tokens are missing. Expect real results to be worse.",
            "Candles only: buy/sell counts, unique buyers and contract checks are not in the history, so EARLY and ATTN are untested and MOMO/DIP are simplified.",
            "Flat 2.5% round-trip cost; fills at next candle open; stop assumed to hit before take-profit inside a candle.",
            "Buy-and-hold baseline is dominated by a few huge winners, so compare medians, not averages.",
            "Parameters were fixed before the test and not tuned on it. A few dozen trades is not statistically meaningful.",
        ],
    }
