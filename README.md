# Solana memecoin paper trader (24-hour experiment)

**Paper trading only.** No wallet, no private keys, no on-chain transactions. Every "buy" and "sell"
is bookkeeping priced from public market data, with fees and slippage deducted.

- `engine/engine.py`: scanner, risk rules and simulated execution (Python standard library only).
- `engine/backtest.py`: small backtest on recent 5-minute candles, with its biases stated.
- `.github/workflows/engine.yml`: runs the engine on GitHub Actions in ~5h40m stretches, back to back.
- `docs/index.html`: the dashboard (GitHub Pages). It reads `state.json` from the `data` branch.
- `tests/test_offline.py`: offline test with synthetic data (`python3 tests/test_offline.py`).

## Data sources
DexScreener (pairs, boosts, profiles), GeckoTerminal (trending/new pools, unique buyers, candles),
Jupiter (prices, token audit and organic score, swap quotes used to price simulated fills),
RugCheck (contract risk flags), Reddit (best effort). X, Telegram and wallet tracking are not used:
they need paid keys or a signed-in account.

## Setup
1. Settings > Pages: deploy from branch `main`, folder `/docs`.
2. Actions tab: enable workflows, open "paper-trader", press "Run workflow".
3. Dashboard: `https://<user>.github.io/sol-paper-trader/`.
4. After 24 hours the engine closes all simulated positions and stops trading. Disable the workflow in the Actions tab.


## Phase 2 (from Dec 19, 2026): open-ended, micro trades, realistic fills

- The run no longer stops after 24 hours. The balance carries over from the first 24 h.
- Micro strategies (BURST, PULLBACK, VOLSPIKE) trade $10-15 at a time, up to 6 at once, holding 10-30 minutes.
- Fills are simulated like a Phantom wallet swap: live Jupiter quote for the exact size, Phantom's 0.85% fee,
  Solana base fee plus the priority fee others recently paid on that pool, a 2-6 s delay with a fresh quote,
  slippage limits (failed transactions still pay the network fee) and 5% dropped transactions.
- Every strategy change is a new version, judged only on its own trades (50+ before any verdict).
  See `VERSIONS` and `JUDGE_TEXT` in engine/engine.py.
- Still paper only: no wallet, no keys, nothing sent on-chain.
