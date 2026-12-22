# Accuracy at the open: extra US prices and a longer training window (2026-12-22)

**Adopted.** `uv run python -m backtest.open_drivers` (all free Yahoo data, about three years).

The live model knew the overnight move of the S&P 500, AUD/USD, copper, gold and oil. It now also
gets, in AUD terms: EWA (the US-listed fund of Australian shares), US funds that match each
stock's sector, and the US listings of Rio Tinto plc and Woodside (`config/universe.py`
`us_extras`). It trains on up to 500 days instead of 250.

## Method

Rolling ridge as live, fitted only on earlier days; a US bar counts once it has closed. The 360
scored sessions were split in time. The choice (`all_w500`, out of 20 variants) was made on the
older half and then checked on the newer half.

Top 50 plus the index, MAE / RMSE in bps, direction hit rate; t is for the paired daily MAE change:

| | Before | Now | Hit rate | t | Previous close |
|---|---|---|---|---|---|
| Older half, 08:00 | 79.7 / 132.9 | 77.1 / 129.2 | 64.6% -> 66.2% | -4.0 | 90.8 / 150.6 |
| **Newer half, 07:00** | 76.9 / 121.4 | 74.7 / 119.1 | 63.2% -> 65.5% | -3.7 | 88.5 / 140.1 |
| **Newer half, 08:00** | 76.9 / 121.3 | 74.9 / 119.2 | 63.1% -> 65.5% | -3.3 | 88.5 / 140.1 |
| **Newer half, 09:59** | 76.7 / 121.0 | 74.5 / 118.6 | 62.7% -> 65.0% | -3.7 | 88.5 / 140.1 |
| Newer half, 08:00 after a weekend or holiday | 73.8 / 113.9 | 73.6 / 113.9 | 59.9% -> 60.8% | -0.1 | 77.3 / 127.4 |
| Newer half, 08:00, ASX 200 | 32.5 / 39.8 | 30.7 / 37.2 | 70.9% -> 75.8% | -1.3 | 41.6 / 53.3 |

## Read with care

- Mondays: a clear gain in the older half, none in the newer half. Treat it as unproven.
- The newer half was scored twice. The first run had the six health stocks without their fund,
  because of a sector-name mismatch; the choice did not change (first-run MAE at 08:00: 75.0).
- The backtest's "before" uses Yahoo futures. Live, the xyz perps stand in for four of them
  (`reports/accuracy_xyz.md`); the two changes were not tested together.
- Also tried and not adopted: averaging each stock's model with its sector's, which was worse.
- The size of the prize: on the newer half the model's average error is 15% below simply assuming
  the previous close (13% before). Most of the move at the open is company news and local flow that
  no free overnight price shows, so show the likely range, not just the indicated open.
