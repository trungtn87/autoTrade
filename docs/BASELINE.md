# AutoTrade production functional baseline — 2026-11-30

## Official V3 strategy baseline — PLUS49_GUARD17_V1

Owner approved `PLUS49_GUARD17_V1` as the official V3 strategy baseline,
superseding `PLUS43_GUARD17_V1`. Historical PLUS43 artifacts remain immutable
and available for comparison; this decision does not delete or rewrite old
ledgers, backtests or trades.

- Portfolio policy: `ALL_SIGNALS_PORTFOLIO`, `allow_multiple_per_combo=true`.
- Registry: 49 unique symbol/combo identities — BTC 21, ETH 28.
- Execution Guard: M0 32, M1 4, M2 6, M3 7. The 43 prior assignments are
  unchanged; all six added ICT strategies use M0.
- New ICT input: direct closed M15 only, with H1/H4/D1 derived from M15.
- New ICT exit: structure SL with the frozen 0.25 ATR buffer applied once and
  fixed TP at RR 1:2. M2/M3 are not used for these six strategies.
- Initial equity: 1000 USD; notional: 100 USD per trade.

Full-precision three-year reference (`2023-11-01` to `2026-11-01`, end
exclusive):

| Profile | Trades | Net PnL (USD) | Profit Factor | M2M DD (USD) | Peak legs | Peak margin (USD) |
| --- | ---: | ---: | ---: | ---: | ---: | ---: |
| IDEAL | 7405 | 2396.277089266359 | 1.4770559478263172 | 165.04469999999992 | 38 | 66.0 |
| BASE | 7405 | 2148.9208267332733 | 1.4178301837341416 | 177.01170000000002 | 38 | 64.0 |
| STRESS | 7405 | 1649.173582777045 | 1.3070465559773208 | 202.13189999999986 | 37 | 66.0 |

Canonical files are under `research/v3_plus49_official/`: `REGISTRY_49.csv`,
`FROZEN_CONFIG.json`, `BACKTEST_REFERENCE.json`, the dashboard ledgers and the
hash-locked `RUN_MANIFEST.json`. `historical_PLUS43_REFERENCE.json` points to
the retained prior baseline. Runtime/deployment status must still be proven by
the checks in [DEPLOYMENT.md](DEPLOYMENT.md); an approved baseline alone is not
evidence that a host is running it.

## Scope

Single-service `main` (one Docker container/one port) is the supported
deployment. This baseline replaces historical Render, Flask, Streamlit, and
two-service launch arrangements. Removing unused files does not change the
locked trading algorithm or database schema.

**Last user-provided running-state evidence**, obtained before this cleanup:
- `/engine/health` returned `ok=true`, both BTC-USDT and ETH-USDT had 3400
  current 15m candles, WebSocket connected/data healthy.
- BingX credentials verified; `execution_enabled=true`, `dry_run=false`,
  request guard not blocked.
- Native 50/50 TP/trailing on, callback rate 0.005.
- BTC, ETH and error Discord webhook configuration present.
- `position_lifecycle_enabled=false` by deliberate design.
- `exit_cleanup_enabled=false` was a configuration defect: the baseline
  changes the **default to true** and preserves an explicit emergency opt-out.
- The mobile Dashboard rendered without login and displayed strategy/Combo
  analytics. The displayed 30-day theoretical ROI is not account PnL.

The snapshot above does **not** prove real orders, live TP/SL, trailing
execution, orphan cleanup completion, or Discord delivery. Those need
post-deployment evidence. Do not label them PASS from CI alone.

## Frozen functional responsibilities

1. **Engine V2:** closed-candle 15m data → Supabase → locked FINAL14 20FINAL
   strategy → event-deduplicated BingX order handling and recovery.
2. **Exchange protection:** entry fill → full native SL + 50% hard TP +
   50% native trailing (activation 0.5%, callback 0.5%); persisted protection
   journal; read-only preflight; rate-limit/backoff.
3. **Closed-position cleanup:** 60s conservative poll for owned, proven flat
   position only. Never resize a live SL; never cancel peer Combo orders.
4. **Notifications:** separate Discord BTC, ETH and error webhooks;
   relay retained if configured. Delivery failures do not change trading.
5. **Dashboard:** mobile-first public read-only redacted Live Terminal;
   Supabase analytics, theoretical and actual BingX history/Combo matching,
   hourly backend GET-only archive and optional manual GitHub backfill.
6. **Hosting:** one repository branch, one process, one instance, one port,
   no automatic distributed single-writer lease. Render migration and old
   server shutdown are operational tasks, not GitHub code cleanup.

## Tests required on EVERY release

- V2 and Dashboard offline unit/regression suites, including entry dedupe,
  recovery, SL/TP/trailing, rate guard, 60s orphan safety and Discord.
- Unified process startup and route tests, Docker image startup, no-network
  smoke tests and Railpack dependency smoke test.
- Mobile Chromium/PWA with a root-scope `/sw.js` worker, bounded registration
  checks, and JavaScript syntax validation.
- Locked FULL-HISTORY strategy parity workflow (preserve dataset provenance).
- A real-host runtime checklist per [DEPLOYMENT.md](DEPLOYMENT.md).

**Source-only changes never authorize a deploy or live trade.**
The repository's existing Git history remains available for auditing and
historical backtests. Unmerged experimental branches are not production.

## 2026-11-03 architecture draft (NOT a new production baseline)

See [analytics-v2-phase-a.md](analytics-v2-phase-a.md) for direct DB evidence,
V2-owned archive implementation and outstanding acceptance gates. Quantity-based
normalized results are a draft; monetary attribution and production scheduler
verification are incomplete. This branch does not authorize a deployment.
