# Production deployment — ONE application

This is the current deployment contract for AutoTrade. **Do not deploy a
second engine, create a second dashboard service or bring back Render configs.**

## Hosting settings (Nhân Hòa Vibe / Docker)

| Setting | Value |
| --- | --- |
| GitHub | `trungtn87/autoTrade` |
| Branch | `main` |
| Root / Docker context | `/` (or `.` for context path) |
| Builder | `Dockerfile` |
| Dockerfile path | `Dockerfile` |
| Container port | `8000` |
| Workers / instances | `1` / `1` |
| Start | Docker CMD runs `uvicorn unified_app:app` |
| Dashboard | `/`, `/mobile` |
| Status | `/health` (Dashboard), `/engine/health` (V2), `/engine/status` (V2) |

Railpack is supported by the **root** `railpack.json`, but Dockerfile is the
recommended default. No manual command override. Configure the host HTTPS
certificate or an upstream TLS terminator correctly; a Certificate Provider
value of `None` alone does not establish that TLS is valid.

## Required Environment — complete functional setup

Set these **six entries** on the **single** hosting application before live
cutover. Use existing values from prior hosting where available. Never place
real values in source, GitHub issues or build arguments.

| Variable | Purpose / obtain from |
| --- | --- |
| `DATABASE_URL` | Existing **Supabase PostgreSQL** connection string from Connect (TLS) |
| `BINGX_API_KEY` | Existing trade-enabled BingX API key for the V2 engine |
| `BINGX_API_SECRET` | Corresponding BingX trade API secret |
| `DISCORD_WEBHOOK_BTC` | Existing Discord BTC channel → Integrations → Webhooks |
| `DISCORD_WEBHOOK_ETH` | Existing Discord ETH channel → Integrations → Webhooks |
| `DISCORD_WEBHOOK_ERROR` | Existing Discord error channel → Integrations → Webhooks |

The unified application's BingX archive uses the existing `BINGX_API_KEY` and
`BINGX_API_SECRET` for GET-only history requests if no read-only pair is configured.
A dedicated `BINGX_READ_API_KEY` + `BINGX_READ_API_SECRET` pair remains an
optional isolation improvement; set **both** together, never just one. Archive
requests are paced and yield to execution, but sharing one key/IP still has
rate-limit risk. The Dashboard itself reads PostgreSQL only.

The following are **only conditional** on an already-used feature:
- `DISCORD_RELAY_URL` and `DISCORD_RELAY_TOKEN`: **keep both** if the
  previous hosting sends Discord through a relay.
- `DASHBOARD_START_AT`: keep if you intentionally lock an existing historical
  reporting cutoff.
- `COLLECTOR_TOKEN`: only if an external Combo-link webhook receiver is in use.
- Email/SMTP variables: only when email alerting is in use (Discord is the
  primary configured notification path).
- `EXIT_CLEANUP_ENABLED=false`: **emergency opt-out only**; safe orphan cleanup
  is now **enabled by default**. If an old host still carries the value
  `false`, remove it after confirming the cleanup mechanism is approved.
  No extra variable is needed on a clean install.

**Do not add** `EXECUTION_ENABLED`, `DRY_RUN`, `WEBSOCKET_ENABLED`,
`POSITION_LIFECYCLE_ENABLED`, `TP_TRAILING_SPLIT_ENABLED`, `DB_SCHEMA`,
`DASHBOARD_PASSWORD`, `APP_SESSION_SECRET`, `DASHBOARD_PUBLIC_READONLY`,
`BINGX_REQUEST_DELAY` or `BINGX_SYMBOLS` for the normal deployment.
The unified process provides the desired defaults:
- Live execution only with complete Supabase + trade credentials, plus BingX
  private preflight and candle readiness. **No live/dry-run switch.**
- WebSocket BTC-USDT/ETH-USDT on closed 15m candles, 3400-candle validation.
- Full native SL, fixed TP on 50% and exchange-native trailing on 50%;
  trailing activation **+0.5%**, callback **0.5%**.
- Legacy post-entry SL cancel/replace lifecycle stays **disabled**.
- **Conservative 60s cleanup ON**: only known owned orphan orders after an
  exchange-confirmed flat position; no SL resizing or guessed cancellation.
- Dashboard opens directly without login, with public read-only redacted data.
  Archive checks run in-app hourly; no Render or extra hosted collector needed.

## V3 production migration gate (mandatory)

The new image checks the approved V3 schema automatically before its Engine
lifespan starts. It requires the actual Engine PostgreSQL role to have access
to all seven tables, required column types and unique keys, identity sequences
and the existing private RLS contract. It fails startup on incompatible schema,
without sending exchange requests or changing any table. No-credential offline
smoke remains supported.

For **pre-replacement** protection, configure the hosting deployment pipeline
to run the following command inside the candidate image, with the same private
`DATABASE_URL` as the Engine, before stopping the current writer:

```sh
python -m autotrade_v3.live.schema_gate
```

A nonzero result must abort the rollout while leaving the previous healthy
instance running. The command is read-only and does not start Uvicorn or any
exchange writer. If it reports a missing migration, apply the reviewed
additive SQL through the Supabase migration operator, verify migration history
and rerun the gate before promoting the image. Do not run arbitrary SQL from
startup and do not grant public access or disable RLS to bypass the check.
Extend the schema contract and isolated PostgreSQL regression in the same PR
whenever a future V3 migration changes the required schema.

The repository's startup gate is a second line of defense, **not** evidence that
Nhân Hòa Vibe runs a pre-replacement hook or preserves the old container. That
host configuration and the exact deployed SHA must be verified by the operator.
Never overlap two exchange writers. Keep exchange-native protection in place
and reconcile existing positions and pending Guard orders before any cutover
or rollback.

## Required cutover checks

### D6 entry veto waits for a late peer candle (2026-12-25)

A strategy with the D6 veto (BTC C14, ETH TV07, TV08, TV09, TV22, TV30) whose other
coin has not delivered the signal candle yet now waits for it on its own thread, at
most 90 seconds after the candle closed. No other strategy waits. When the candle
arrives the rule applies; after the limit the entry goes through unfiltered as before.
A restart during the wait drops that signal. Rollback: revert the change.

### PLUS63: two more strategies (2026-12-24)

`V3_LIVE_63_PLUS63_OPT_V1` is the production default: `V3_LIVE_61_PLUS61_OPT_V1`
unchanged, plus O2 ETH H4 and O8 BTC H6 (lab `research/v3_plus61_orthogonal_lab`),
guard M0, TP/SL set once at entry.

O2 ETH reads BTC candles too. It is evaluated when the second of the two coins closes
the same M15 candle, so no other strategy waits for it. Its order can therefore go out
as late as the slower feed; if that candle only arrives after the next M15 close, the
signal is dropped. An error there is logged as `cross_calculate` and retried after a minute.

Rollback: `V3_STRATEGY_REGISTRY=V3_LIVE_61_PLUS61_OPT_V1` and restart. Open positions
keep their TP/SL.

### PLUS61 complete: 61 strategies (2026-12-24)

`V3_LIVE_61_PLUS61_OPT_V1` was the production default. On top of
`V3_LIVE_58_PLUS61_STEP2_V1` it moves the last 14 combos to the local TP/SL (TV07
guard M1 to M0, ICT07 stop capped at 4%) and adds N3 BTC, N3 ETH and N5 ETH.

The local backtest's breakeven and time-stop are left out on purpose: the owner does
not want the bot to edit open orders on BingX. Compare live with variant B in
`research/v3_plus61_no_order_edit` (branch `v3_lab`), not with the original PLUS61
ledger. The log-only observer (`V3_EXIT_PLAN_MODE`) was removed.

Rollback: `V3_STRATEGY_REGISTRY=V3_LIVE_58_PLUS61_STEP2_V1` and restart. Open
positions keep their TP/SL.

### PLUS61 step 2: nine new strategies (2026-12-24)

`V3_LIVE_58_PLUS61_STEP2_V1` was the production default: `V3_LIVE_49_PLUS61_STEP1_V1`
unchanged, plus N2 ETH H2, N4 BTC H1, N5 BTC H6, N6 ETH H2/H6, N7 BTC H6, N7 ETH
H2/H4 and N8 BTC H6 (`l2_plus61_new.py`). TP and SL are sized per signal and set
once at entry; no open order is edited. The registry `tp_pct`/`sl_pct` of these
nine are only the widest allowed values. The guard uses the H1 rule for H2 and the
H4 rule for H6, as the lab does.

Not included in step 2: N3 BTC, N3 ETH and N5 ETH.

Rollback: `V3_STRATEGY_REGISTRY=V3_LIVE_49_PLUS61_STEP1_V1` and restart. Open
positions keep their TP/SL.

### PLUS61 step 1 cutover (2026-12-24)

`V3_LIVE_49_PLUS61_STEP1_V1` was the production default: `V3_LIVE_49_PLUS49_GUARD17_V2`
plus the overrides listed in its JSON. ETH C7 gets the lab TP/SL and the
`NO_H4_ATR_Q90` entry filter; five ICT combos get the lab stop buffer, stop
limits and RR. Guard modes do not change. Rollback:
`V3_STRATEGY_REGISTRY=V3_LIVE_49_PLUS49_GUARD17_V2` and restart.

### PLUS49_GUARD17_V2 cutover (PLUS61 part 2a, 2026-12-24, superseded default)

`V3_LIVE_49_PLUS49_GUARD17_V2` was the production default. Same 49 strategies as
V1; Guard counts are M0=31, M1=4, M2=5, M3=9 (BTC C2 and ETH C6 M0 to M3, TV17
M2 to M0) with lab TP/SL for those three. The registry JSON is the single source
of TP/SL and timeframe for PRUNE23 and TV combos; the only exception is the
per-signal ATR SL of ETH C14. TV17 no longer has the D6 entry veto.

`V3_STRATEGY_REGISTRY=V3_LIVE_49_PLUS49_GUARD17_V1` rolls back guard modes and
TP/SL of those three combos only. It keeps the TP/SL of PR #210 and does not
restore the TV17 veto; reverting the merge commit does both.

### PLUS49_GUARD17 cutover (2026-11-30, superseded default)

`V3_LIVE_49_PLUS49_GUARD17_V1` was the production default. It composes the
unchanged 43-strategy `V3_LIVE_44_PLUS43_GUARD17_V1` registry with six frozen
direct-M15 ICT strategies (`49001..49006`). The resulting registry must report
49 strategies (BTC 21 / ETH 28) and Guard counts M0=32, M1=4, M2=6, M3=7.
All six additions are M0 and use a structure SL that already contains the
single 0.25 ATR buffer; L3 preserves that absolute SL and computes TP at RR 2
from the real fill. The rollback value is
`V3_STRATEGY_REGISTRY=V3_LIVE_44_PLUS43_GUARD17_V1`.

This release requires no database migration. Before promotion, record the
current deployed SHA, health/status payload, existing positions, protective
orders, and pending Guard M2/M3 orders. A deployment must not cancel, recreate,
or reinterpret any of them. Deploy only the reviewed `main` merge SHA, with one
writer and no synthetic trade. After promotion verify the exact SHA, 49-strategy
registry/hash, both independent candle streams, L1/L2/L3 health, Guard pending
orders, public dashboard, and unchanged existing position/protection evidence.
If any check fails, restore the previous image/SHA (and, if needed, the rollback
registry variable) without deleting runtime rows or exchange-native protection.

1. **Before starting this new writer:** stop and disable every older BingX
   trading writer (including suspended Render services that might restart).
   Take care with host rolling deployments: two overlapping engine processes
   on the same account can place duplicate trades. No distributed fencing
   exists in this version.
2. Deploy one instance/worker and check exact deployed `main` SHA. `/health`
   should return `autotrade-dashboard`, `/mobile` should load without login.
3. `/engine/health`: confirm `ok=true`, both symbols have 3400 valid candles,
   `websocket_enabled=true`, `ws.connected=true`, `ws.data_healthy=true`,
   `execution_enabled=true`, `execution_credentials_verified=true`,
   `dry_run=false`, `exit_cleanup_enabled=true`,
   `position_lifecycle_enabled=false`, `tp_trailing_split_enabled=true` and
   `bingx_trade_guard.blocked=false`. A stale-candle 503 is distinct from a
   crashed server.
4. Confirm all three `layer4.discord_*_configured` flags are true AND that
   actual BTC/ETH/error **test notifications arrive**. Configured is not
   equivalent to delivered; Discord cannot block exchange order protection.
5. Confirm the Dashboard archive has recent `sync_runs` and actual BingX
   history/Combo attribution. Validate TP, SL and trailing from a **real**
   exchange order before declaring end-to-end execution accepted.
6. Verify no orphan protections remain after verified closed positions.
   Lack of evidence must fail closed (do not cancel another position's order).
7. Keep secrets private; rotate the old webhook that had been committed in
   the removed legacy Flask file, if it remains usable. Removing the file
   does not erase historical commits.

**Existing runtime data is not deleted or migrated by this repository
cleanup.** The owner is responsible for removing Render services after safe
writer cutover. CI never sends real orders, and green CI does not certify a
completed trade or live Discord delivery.

## V2 analytics architecture draft — rollout blocked

The draft moves the existing archive into `autotrade_v2.analytics`; retain exactly
one root Docker process, one HTTP port and one trading instance. The manual
recovery command is now `python -m autotrade_v2.analytics.collect --days N` from
the repository root. Do not run it against production without Owner approval.
When available, dedicated read-only archive credentials remain separate from execution credentials; otherwise the unified app reuses the existing trading pair for GET-only archive requests.

Do not deploy this draft until all gates in
[analytics-v2-phase-a.md](analytics-v2-phase-a.md) are closed, including provider quota
qualification, approved schema migration, money verification, real-host restart acceptance and
historical Dashboard coverage. No migration is run automatically by this branch.
Check credential presence/format and read permissions privately on the host;
never dump environment values. Stop the previous container before starting the
replacement; never overlap execution instances. Collect redacted :07 and 10:07 VN
runtime evidence after an approved deployment.

Owner confirmed GitHub deployment without SSH/runtime logs. Use only main for
production; branch/PR pushes are development review. After approval, validate
`/engine/status` redacted `trade_collector` state and persisted sync_runs timestamps,
counts and coverage. Code/DB observations cannot prove the old runtime trigger.
The additive draft migration is in `supabase/migrations`; never apply it merely
by starting the app. Local-only verification: `python scripts/check-analytics-postgres.py`.
Preserve new tables on rollback; revert the application image, not historical data.
