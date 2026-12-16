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
