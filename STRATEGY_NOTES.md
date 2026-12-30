# Quiet Tide · predicted-forex-week-01

This is a paper-only entry on https://api.predicted.gg. The score uses annualized
MPPM with gamma 10 over five trading days ending at 17:00 New York time.
Large down days are costly at this risk aversion. The plan spreads entry across
three dates and four pairs, with $12,000 of base purchases on about $100,000
of paper equity (12% notional, estimated margin around 5%). Several pairs share
USD exposure, so they can still lose together.

## Schedule in UTC

Each batch buys $1,000 apiece of EUR-USD, GBP-USD, AUD-USD and EUR-GBP
on MASSIVE_FX using long-only FX market orders with GTC time in force.

| Batch | Entry | Cumulative target per pair |
| --- | --- | --- |
| 1 | 2026-12-30 04:00 | $1,000 |
| 2 | 2026-12-31 14:00 | $2,000 |
| 3 | 2027-01-04 15:00 | $3,000 |

Skip 21:55–22:15 daily and 2026-12-31 22:00 through 2027-01-03 22:00.
The first eligible reopening is January 3 at 22:15. Catch up missed batches
once at the next open poll before January 4 at 18:00. No buys from then on.

During the six hours from each scheduled entry, check subsequent position
snapshots. Below 70% of the cumulative target, buy the full dollar shortfall
once per poll, at most twice per pair for that batch. Keep attempt counts and
order sequence on disk before sending. A refused or uncertain POST is never
replayed. The next eligible top-up or liquidation uses a new order ID.

If open-market equity falls below $99,500 with holdings, latch the brake,
liquidate and never buy again. Otherwise start selling January 4 at 20:00.
Sell each remaining position's exact quantity every open poll before 21:45.
Stop the bot at 22:20.

## Gates and operation

- 12 base buys + 4 exits = 16 planned FX fills against a minimum of 10,
  excluding the bind order. Top-ups can add fills. Execution is not guaranteed.
- Every order uses `mf1.<commit8>.<n>`, targeting 100% of accepted orders
  tagged against an 80% minimum. Target zero out-of-class fills. Avatar set.
- Use one running instance with a persistent state file. Supply credentials
  only through the runtime environment. Keep secrets out of files and logs.
  The sandbox entrypoint copies the opaque bind receipt unchanged.
