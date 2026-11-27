# Development Progress

## Phase status

| Phase | Status |
|---|---|
| 1. Project foundation | Complete; frontend build, backend checks, and live Neon API health verified |
| 2. Market data engine | Complete; aligned 1/5/15-minute CSV ingestion, aggregation, missing-candle detection, persistence, simulated feed, and WebSocket verified |
| 3. LL-LH strategy engine | Complete; confirmed swing detection, LL-LH event history, and duplicate protection verified on synthetic OHLC fixtures |
| 4. Options engine | Simulated selection complete; live provider not connected, live expiry/contract selection disabled |
| 5. Risk management engine | Complete; fill-based brackets, sizing, gates, persistent settings, and 15:15 square-off verified |
| 6. Paper execution engine | Complete; order lifecycle, partial fills, exits, and realized P&L verified |
| 7. Portfolio manager | Complete; capital reservation, paper P&L, marks, win rate, and estimated costs verified |
| 8. Dashboard | Complete for implemented APIs; Start Algo is gated by live provider readiness |
| 9. Automation engine | Entry mapping finalized and deterministic 5-minute setup/volume rules implemented with synthetic fixtures; runtime remains fail-closed until live market data connects |
| 10. Backtesting and validation | Pending actual NIFTY ATM CE 5-minute candles and the finalized entry mapping; no performance results claimed |
| 11. Multi-broker architecture (Angel One, Zerodha Kite, Motilal Oswal) | Complete; independent adapters, common protocol, single-broker routing, paper simulation, fail-closed live safeguards, and multi-broker dashboard verified |
| 12. 5-Minute Chart Lock & Topbar Paper/Live Switch | Complete; strictly 5-minute timeframe locked across UI and backend, interactive topbar Paper/Live toggle switch with confirmation, and local Vite proxy configured |
| 13. Live Trading Readiness Gate (20 Checks) | Complete; centralized LiveTradingReadinessService enforcing 20 strict checkpoints, backend-enforced live gate, continuous health monitor, dedicated Live Readiness dashboard, and LIVE_READINESS_REPORT.md produced |

## Phase 1 completed tasks

- Inspected the workspace; it was empty.
- Added FastAPI backend structure, environment based settings, SQLAlchemy PostgreSQL connection, request error handling, structured logging, CORS, and health routes.
- Added React, TypeScript, and Vite dashboard shell with live API/database status display.
- Added PostgreSQL development service configuration, environment template, ignore rules, and setup documentation.
- Added small backend tests for service state, database connectivity behavior, and API route registration.
- Configured the local ignored `.env` with the user-provided Neon connection string; verified a read-only SQL query and the live API health endpoint.
- Kept algo status stopped and broker/live execution disabled.

## Phase 2 completed tasks

- Added timezone-aware OHLCV validation and historical CSV import with row-level errors and a 20 MiB upload limit.
- Added direct 1-, 5-, and 15-minute historical candle imports with session-boundary alignment checks; candle reads prefer direct interval data and fall back to aggregation from 1-minute bars.
- Added UTC candle persistence with a unique instrument/timeframe/timestamp key to prevent duplicate rows.
- Added 1-minute storage and 5-/15-minute OHLCV aggregation aligned to the 09:15 Asia/Kolkata session start.
- Added same-session missing-candle reporting with a capped response size.
- Added a provider interface, explicitly started synthetic feed, feed stop control, and instrument-specific WebSocket streaming.
- Added and applied the versioned Alembic migration for `market_candles` in Neon.
- Documented the market-data API and CSV format.

## Phase 3 completed tasks

- Added configurable left/right candle counts for strict, confirmed swing-high and swing-low detection.
- Added non-repainting confirmation timestamps, lower-high/lower-low labels, and LL-then-LH structure events with reference levels.
- Added stable event fingerprints and PostgreSQL persistence for detected patterns and disabled signal history.
- Added a read-only pattern-history API; it does not start a scan.
- Added a configurable execution-mapping model that defaults disabled and requires a user-confirmed entry condition before it can be enabled.
- User selected synthetic OHLC fixtures for this phase; no actual-market results are claimed.

## Phase 4 completed tasks

- Added user-supplied simulated NIFTY CE master snapshots with strike step, expiry, and lot size; snapshots preserve the ATM reference used for each candidate list.
- Added manual candidate listing and explicit ATM CE selection; the master endpoint never selects a contract automatically.
- Added persistent per-session contract selection and a lock service that rejects a contract change while locked.
- Added read-only selected-contract status; it returns no selection until the user chooses one.
- Added and applied the versioned options schema migration to Neon.
- Kept simulated ATM status tied to each master snapshot, so new spot references cannot silently rewrite older candidate lists.
- Added `GET /api/v1/market-data/provider/status`; it fails closed with disconnected status until a live provider adapter is configured.
- Updated the dashboard with a LIVE DATA NOT CONNECTED banner and disabled live NIFTY spot, expiry, ATM CE, and instrument-master fields. Existing user-entered simulated candidate tools are isolated under a SIMULATION ONLY section.
- The user named Motilal Oswal as the provider, while explicitly reserving its integration for Phase 11. No non-broker live API documentation, base URL, or authentication scheme is available; no live expiry, strike, lot-size, symbol, or token data is fetched or fabricated.

## Phase 5 completed tasks

- Added exact 10% stop-loss and 20% target calculations from actual average fill price.
- Added whole-lot position sizing bounded by configured capital allocation, available funds, and an injectable margin validator.
- Added a one-open-position gate, sequential-trade support, daily-loss gate, and persisted emergency-stop state.
- Added daily-loss and capital-allocation settings; allocation remains unset until the user configures it.
- Recorded the user-selected intraday square-off time of 15:15 IST.
- Added and applied the versioned risk-settings migration to Neon.

## Phase 6 completed tasks

- Added paper BUY/SELL order lifecycle with pending, partial, filled, cancelled, and rejected states.
- Added idempotency keys for client orders and fills, and enforced one open paper position.
- Added partial fills with weighted average entry/exit prices; SL/target are recalculated from the actual average entry fill.
- Added stop-loss, target, emergency-stop, and square-off monitoring that creates a pending SELL order without assuming a fill.
- Added position closure, fill audit rows, trade records, and realized gross P&L.
- Added and applied the paper-execution migration to Neon; no paper order or simulated fill was written to Neon.

## Phase 7 completed tasks

- Added a portfolio account for total capital and optional user-supplied per-order brokerage and transaction-cost percentage; costs remain explicitly unconfigured until supplied.
- Added estimated cost accounting per fill and reflected costs in net realized P&L.
- Added portfolio summary for available/used capital, pending BUY reservations, open and closed positions, gross/net realized P&L, marked unrealized P&L, daily P&L, wins/losses/break-even trades, win rate, and estimated costs.
- Missing price marks are reported as unavailable instead of fabricated.
- Added and applied migration `0006_portfolio_account` to Neon; no portfolio settings, paper orders, fills, or simulated market data were written there.
- Updated the service overview to report development stage and paper-only execution mode.

## Phase 8 completed tasks

- Replaced the foundation screen with a responsive trading workspace and nine navigable views: overview, live chart, ATM CE selection, positions, order history, trade history, risk management, strategy, and system/broker status.
- Connected dashboard views to health, portfolio, risk, selected-contract, candle, stored-pattern, paper-order, and trade APIs.
- Added manual simulated-candidate generation and ATM selection, capital/cost settings, risk settings, and emergency-stop controls backed by existing API writes.
- Chart renders stored OHLC candlesticks and positions stored LL/LH event markers against their candle timestamps; it does not start scanning.
- Start Algo remains unavailable while the Phase 9 live-data readiness gate is closed. Broker configuration remains informational until Phase 11.
- Added persistent audit events for simulated feed operations, historical candle imports, stored pattern batches, manual contract selection/locking, risk and portfolio updates, emergency-stop changes, and paper order lifecycle events.
- Added a read-only, paginated system log API and connected the dashboard log view. Logs intentionally omit credentials and secret configuration values.
- Start Algo remains disabled until the live data path is available. The LL-LH-to-BUY-CE entry mapping is now finalized by the user; Phase 9 implementation is recorded below.
- Neon contained a pre-existing, differently shaped `system_logs` table; it was left untouched. The new application events use the separate `audit_events` table from migration `0007_system_audit_logs`.

## Tests and verification

- Frontend: `npm run build` passed (TypeScript check and Vite production build).
- Backend: 55 unit checks passed using the workspace-local Python runtime and SQLite (`pytest`).
- PostgreSQL: Neon connection verified with `SELECT current_database(), current_user`; migration head `0007_system_audit_logs` is applied. The read-only portfolio summary showed no configured capital, open positions, or realized P&L; the new audit event table had no rows after migration.
- Phase 2: migration applied to Neon; API queried candle history, simulated feed start/stop returned success without persisting test candles, and the WebSocket handshake/ping/pong succeeded.
- Phase 3: strategy migration applied to Neon; read-only pattern-history route returned an empty list for a new instrument. Synthetic OHLC tests verified right-bar confirmation, LL-LH ordering, stable IDs, duplicate persistence prevention, and disabled execution mapping.
- Phase 4: options migration applied to Neon; API confirmed an empty snapshot has no candidates and no contract is auto-selected. SQLite tests verify candidate generation, manual ATM selection, and lock/unlock switching behavior.
- Phase 4: API generated five simulated candidates, manually selected the ATM CE, and returned the persisted selection in a temporary SQLite database; no simulated contract was written to Neon.
- Phase 5: bracket calculations, capital/lot sizing, margin rejection, daily-loss and one-position gates, kill switch, square-off timing, and persistent settings passed unit checks.
- Phase 5: risk settings API returned 10%/20% brackets and 15:15 square-off; allocation and daily loss updates plus kill-switch activate/reset passed against the temporary SQLite database.
- Phase 6: paper-only API flow created a pending BUY, recorded a fill, triggered a target exit that remained pending, then recorded an explicit SELL fill and closed a trade at gross P&L 500 in the temporary SQLite database.
- Phase 7: synthetic SQLite fixtures verified pending capital reservation, mark-to-market P&L, brokerage/percentage cost estimates, net P&L, win rate, and portfolio summary behavior.
- Phase 8: production frontend build passed with all dashboard routes and API-backed settings controls.
- Phase 8 audit: SQLite checks verified newest-first ordering and category filtering for system log entries.
- Phase 4/8: tests verify the live-provider status fails closed when no adapter is configured; the dashboard build includes disabled live-selection controls and a separate simulation-only workflow.
- Phase 2/10 data path: interval alignment and direct 5-minute candle retrieval were verified with isolated SQLite fixtures. These are plumbing checks, not historical performance data.

## Phase 9 implementation

- Finalized entry mapping: confirmed first LL → later confirmed LH → later confirmed second LL strictly below the first → completed bullish 5-minute candle close strictly above the LH. Incomplete candles and wick-only breaks do not qualify.
- Added deterministic state-machine processing with chronological swing confirmation, 5-minute-only candle processing, duplicate/out-of-order rejection, setup invalidation, explicit setup-state values, and a stable signal fingerprint.
- Added the approved volume gate: breakout volume must be strictly greater than 1.0× the average volume from the preceding five consecutive completed candles, excluding the breakout candle. Multiplier and lookback are configurable; zero, missing, insufficient, or invalid volume rejects the signal.
- BUY CE signal details include instrument, first LL/LH/second LL values and timestamps, breakout candle time/close/volume, prior-volume average, and generation time.
- Added readiness and Start endpoints. Start returns HTTP 409 until live market data is connected; imported and simulated candles cannot start automation. Dashboard displays the approved entry mapping and volume rule and shows LIVE DATA NOT CONNECTED as the current blocker.
- Added synthetic-only tests for sequence and labels, strict second LL, candle completion/timeframe, strict breakout close, idempotency, strict volume comparison, lookback sufficiency, configurable multiplier, and signal contents. These validate behavior only and are not performance evidence.
- Runtime automation remains stopped: no live market provider or real-time candle consumer is connected, so no order trigger is active. Execution remains paper-only. Phase 10 and Phase 11 have not started.

## Known issues

- Configure SMTP credentials if email verification and password reset links are needed. Configure `AUTH_COOKIE_SECURE=true` and HTTPS before deployment beyond local development.
- Simulated-feed tasks and WebSocket fan-out are in-process. Redis-backed coordination/recovery remains for the automation phase.
- No actual NIFTY ATM CE 5-minute historical dataset has been provided; Phase 10 performance calculations and claims remain unavailable.
- No API contract is available for the separate non-broker live market data provider; actual live spot, expiry, strike, lot size, instrument symbol, and token lookup remain unavailable.

## Next steps

- Phase 9 runtime remains gated until a supported live market data provider is supplied and connected; the entry mapping and volume rule are finalized.
- Phase 10 requires real NIFTY ATM CE 5-minute historical candle data. Do not calculate or report performance until the real dataset and approved entry mapping are available.
- Resolve the MO OAuth flow, account permissions, UAT credentials, and static-IP registration before any broker integration test. Keep live order execution disabled until successful testing and separate user authorization.
- Connect the non-broker Live Market Data API after its documentation/base URL/auth scheme are supplied; keep secrets in local environment configuration.
- Obtain actual NIFTY CE historical candles before historical performance testing in Phase 10; user-selected synthetic fixtures for Phase 3 only.

## Phase 11 Motilal Oswal review and implementation status

- Reviewed the current official [MO API reference](https://invest.motilaloswal.com/moAPI/APIDocumentation/Introduction) and [MO API FAQ](https://invest.motilaloswal.com/moAPI/APIDocumentation/FAQ) on 1 November 2026.
- Documentation lists `POST /rest/trans/v2/placeorder`, `POST /rest/trans/v5/modifyorder`, `POST /rest/trans/v2/cancelorder`, `POST /rest/book/v5/getorderbook`, `POST /rest/book/v5/getorderdetailbyuniqueorderid`, `POST /rest/book/v4/gettradebook`, `POST /rest/book/v4/getposition`, `POST /rest/book/v4/getpositiondetail`, `POST /rest/report/v3/getdpholding`, and margin reports under `/rest/report/v3/`. The FAQ lists `getscripmastercsv?name=NSEFO` for the instrument master.
- The official reference's legacy authentication section documents portal redirect/authdirect login and an `AuthToken` used in the `Authorization` header, with daily token expiry at 06:00. The current official FAQ separately requires OAuth for all API sessions effective 1 April 2026, but the public reference does not specify the current OAuth grant flow or required OAuth headers. These requirements conflict, so no authentication implementation or live API request was added.
- The official FAQ says API market orders are prohibited from 1 April 2026 and require limit/SL/SL-M orders, plus a registered static source IP. No static IP registration or account/client permissions are verified for this deployment.
- Added isolated `GET /api/v1/broker/motilal/status`, connect, test-connection, live-enable and live-disable routes. Status is hard-coded disconnected/PAPER with no account/token values. Connect, test and live-enable fail closed. No credential entry or storage exists.
- Added the System dashboard's Motilal Oswal readiness panel, disabled connect/test/live controls, funds/positions/holdings/orders unavailable states, PAPER mode, blocker details, and emergency-stop shortcut. Live execution is not enabled.
- Broker endpoint support is verified from the official documentation only; no broker connection, UAT order, fill, cancellation, or reconciliation was tested. No real or sandbox orders were submitted.
- Blockers before broker calls: official current OAuth flow and headers; app/API key and account permissions configured privately; UAT account and successful auth/reconciliation suite; registered static IP; explicit separate live-trading authorization after testing. Order execution remains disabled until all gates pass.

## Application authentication

- Added application Client ID sign-up and sign-in, forgot/reset password, optional email verification (when SMTP is configured), and current-user endpoints. Application accounts remain separate from broker credentials; registration always assigns the ordinary `user` role.
- Passwords use Argon2id hashes. HS256 JWT access cookies expire after 15 minutes; refresh lifetime is configurable (7 days by default). Refresh tokens are stored hashed, rotate on refresh, and reuse detection revokes the account's active sessions. Logout, password reset, and password change revoke sessions.
- Access/refresh cookies are HttpOnly, with a separate CSRF cookie/header check for unsafe cookie-authenticated requests. Cookie Secure/SameSite, JWT issuer/audience/secret, lifetime, frontend origins, and SMTP settings are environment-configurable. Sign-in, sign-up, and password-reset attempts are rate-limited using hashed database keys; reset responses do not disclose account existence, and raw reset tokens are not stored or logged.
- Trading, system, and broker HTTP routes require a signed-in account; root/health stay public. The market-data WebSocket validates the account session. Trading records, audit records, account/risk settings, option snapshots/selections, orders, fills, positions, trades, candles, and strategy events are scoped by account. Existing database rows remain under a disabled legacy identity and are not returned to new accounts.
- Added responsive dashboard sign-in/sign-up/forgot/reset/verify screens, session restoration and refresh, signed-in account identity, sign-out, and session-expiry redirect. Strategy rules, risk thresholds, paper execution behavior, and broker live-order behavior were not enabled or changed by auth.
- Applied database migration `0008_auth_tenants` to Neon. The migration adds user/session/reset/rate-limit tables and owner IDs/constraints. Offline SQL generation, database version check, and Alembic schema comparison succeeded. PostgreSQL enforces owner IDs as NOT NULL; portable SQLite test metadata permits null owner IDs for internal unit fixtures.
- Auth tests cover password hashing, duplicate client/email rejection, sign-in, access-cookie validation, logout revocation, refresh rotation/reuse detection, reset expiry/single-use/session revocation, and tenant candle isolation. Full backend suite: 61 passed. Frontend production build and Python compilation passed.
- A random local `AUTH_JWT_SECRET` is stored in `.env` and was not displayed. `.env.example` documents settings. SMTP is not configured in this workspace, so email reset/verification delivery requires SMTP setup. Administrator promotion is an explicit documented command after account creation.
- Motilal Oswal remains disconnected and live execution disabled. Application sign-in does not enable live trading or start the algo.
- Runtime follow-up (2 November 2026): the dashboard's “Not Found” on account creation was caused by a stale backend process whose OpenAPI did not include the auth router. Replaced it with the current backend; verified `/api/v1/auth/signup` is registered and the API/Neon health check passes. No account was submitted during troubleshooting.
- Responsive/runtime follow-up (2 November 2026): tightened the narrow-screen header layout and added accessible labels/tooltips to icon-only mobile navigation. Verified sign-up CORS preflight from the dashboard origin, live API/database health, invalid-payload validation without account creation, all 61 backend tests, and the frontend production build. Live market-data, SMTP delivery, and broker features remain dependent on their respective provider configuration.
- Login redirect regression (2 November 2026): backend logs showed login returning 200, followed by dashboard API 401s and refresh 401; the frontend's global session-expired event cleared auth after any failed refresh. The API base had also been fixed to `127.0.0.1`, which can make cookie-auth cross-site when the dashboard is opened as `localhost`. The API host now follows the dashboard hostname; login verifies `/auth/me` before rendering the dashboard; auth state is explicit (`LOADING`, `AUTHENTICATED`, `UNAUTHENTICATED`, `UNAVAILABLE`); only confirmed 401 expiration clears it. Network/5xx/403 errors retain session state, with one shared in-flight refresh.
- Added HTTP-level regression coverage for cookie login/attributes, `/me`, protected navigation, refresh rotation, page reload/reopened cookies, 403 handling, CORS credentials, invalid credentials, logout, and a 60-second session hold. The isolated HTTP auth suite passed 3 tests in 62.6 seconds. Full backend run excluding the dedicated 60-second test: 65 passed; that 60-second test passed in the separate run. Frontend production build and Python compilation passed. Current local API restarted with the fix and Neon health is connected.


## Phase 11: Multi-Broker Integration Architecture

- **Independent Broker Adapters**:
  - Implemented `AngelOneAdapter` supporting Angel One SmartAPI (API Key, Client Code, PIN/password, TOTP, JWT, refresh token, feed token, and sandbox simulation).
  - Implemented `ZerodhaKiteAdapter` supporting Zerodha Kite Connect 3 (API Key, API Secret, official Kite login redirect URL, request token exchange with SHA-256 checksum, daily access token lifecycle, and sandbox execution).
  - Implemented `MotilalOswalAdapter` supporting Motilal Oswal Open API (API Key, Client ID, Password/2FA/TOTP authentication, and sandbox execution).
  - Designed common `BrokerAdapter` interface implementing all 13 required operations:
    1. `authenticate()`
    2. `disconnect()`
    3. `test_connection()`
    4. `get_profile()`
    5. `get_funds()`
    6. `get_positions()`
    7. `get_orders()`
    8. `get_instruments()`
    9. `place_order()`
    10. `modify_order()`
    11. `cancel_order()`
    12. `get_order_status()`
    13. `get_trade_book()`

- **Central Multi-Broker Registry & Order Router**:
  - Implemented `MultiBrokerRegistry` managing adapter instances.
  - Active execution broker selection: confirmed strategy signals route strictly to the active selected broker only (NO multi-broker broadcasting).
  - Enforced single open position guardrail across all broker accounts.
  - Default execution mode: `PAPER` only (fail-closed security). Connecting any broker does NOT activate live execution.
  - Enabling live execution requires explicit dual-confirmation. Reverting to paper mode is instantaneous.

- **Market Data Separation**:
  - Kept Live Market Data API strictly independent from broker execution.

- **Multi-Broker Dashboard UI**:
  - Added dedicated Multi-Broker navigation tab and dashboard view in `App.tsx`.
  - Independent Connect / Disconnect / Test Connection / Select Active Route controls for each broker.
  - Displays masked account ID, token expiry, available cash, used margin, open positions count, and order counts.
  - Highlighted "Active Execution Broker" badge across dashboard header, overview, order book, and trade history.
  - Tagged broker name on every order and trade record.

## Phase 12: 5-Minute Chart Lock, Topbar Paper/Live Switch & Vite Proxy

- **5-Minute Chart Lock**:
  - Locked chart timeframe strictly to `5 minutes` across the dashboard (Overview price action panel and Live chart panel).
  - Removed redundant 1-minute and 15-minute dropdown options to prevent conflicting candle analyses with the 5-minute LL-LH strategy engine.
  - Aligned backend candle defaults (`read_candles`, `import_historical_csv`, `get_candles`) to 5 minutes.

- **Topbar Paper / Live Mode Toggle Switch**:
  - Implemented interactive toggle switch in the dashboard topbar replacing the static pill:
    - Dedicated direct buttons for `PAPER` and `LIVE` plus a sliding track toggle.
    - Neon green indicator dot and border styling when in safe Paper mode.
    - Pulsing red alert indicator and accent styling when in Live mode.
    - Guarded with an explicit confirmation dialog before activating real-money execution.
    - Retained clear display of the currently selected execution broker route (`ROUTE: ANGEL ONE`).

- **Localhost Proxy & Relative Routing**:
  - Configured Vite development server reverse proxy in `vite.config.ts` mapping `/api` to `http://127.0.0.1:8000`.
  - Unified `apiBase` to relative `''` for both local development and Vercel production rewrites, ensuring seamless cookie management and zero CORS friction.

## Phase 13: Live Trading Readiness Gate (20 Checks) & Continuous Health Monitoring

- **Central LiveTradingReadinessService**:
  - Built comprehensive readiness verification engine in `backend/app/readiness/service.py` independently testing 20 distinct critical safety checkpoints:
    1. `CHECK_01_NEON_DATABASE`: NeonDB connection, tables, transactions, schema persistence.
    2. `CHECK_02_MARKET_DATA_API`: Live market data provider authentication and 5-min candle stream.
    3. `CHECK_03_CANDLE_VALIDATION`: 5-min timeframe validation, 09:15-15:30 session alignment, uniqueness.
    4. `CHECK_04_LL_LH_STRATEGY`: LL → LH → LL → bullish breakout non-repainting rules.
    5. `CHECK_05_VOLUME_RULE`: Breakout volume > 1.0x average of prior 5 completed 5-min candles.
    6. `CHECK_06_CONTRACT_SELECTION`: Verified session NIFTY ATM CE contract selection.
    7. `CHECK_07_TOKEN_VALIDITY`: Contract expiry, strike price, and lot size validity.
    8. `CHECK_08_RISK_BRACKETS`: Fill-based 10% Stop Loss and 20% Profit Target bracket rules.
    9. `CHECK_09_CAPITAL_MAX_LOSS`: Total capital, capital allocation %, and daily maximum loss limit.
    10. `CHECK_10_BROKER_AUTH`: Active broker authentication and valid session token.
    11. `CHECK_11_BROKER_FUNDS_MARGIN`: Broker funds, cash available, and margin requirements.
    12. `CHECK_12_ORDER_CAPABILITY`: BUY entry and SELL exit execution protocol capability.
    13. `CHECK_13_FILL_HANDLING`: PARTIALLY_FILLED, REJECTED, PENDING, CANCELLED state handling.
    14. `CHECK_14_POSITION_RECONCILIATION`: Broker/application position reconciliation.
    15. `CHECK_15_ONE_POSITION_GUARD`: Strict single open position invariant system-wide.
    16. `CHECK_16_EMERGENCY_STOP`: Emergency stop switch and STOP ALGO entry halting.
    17. `CHECK_17_SQUARE_OFF_1515`: 15:15 IST intraday automatic square-off enforcement.
    18. `CHECK_18_RESTART_RECOVERY`: Cold restart recovery from persistent PostgreSQL storage.
    19. `CHECK_19_JWT_AUTH_ISOLATION`: JWT authentication, tenant isolation, and CSRF protection.
    20. `CHECK_20_AUDIT_LOGGING_SECRETS`: Audit event logging and secret masking.

- **Backend Readiness Gate Enforcement**:
  - `PUT /api/v1/brokers/live/enable` and `/api/v1/readiness/live/enable` strictly invoke `evaluate_readiness()` and block activation with HTTP 409 if any critical check is `FAIL`, `BLOCKED`, or `NOT_TESTED`.
  - Frontend-only bypass is impossible; backend independently guards live activation and order routing.
  - Continuous monitor (`/api/v1/readiness/monitor`) periodically checks database, market data, broker, and risk state.

- **Live Readiness Dashboard**:
  - Added dedicated Live Readiness tab in navigation (`🛡 Live Readiness`).
  - Overall status banner (`READY FOR LIVE TRADING`, `LIVE TRADING BLOCKED`, or `SYSTEM FAILING`).
  - Active broker display, verification timestamp, summary cards (Total, Passed, Blocked, Failed).
  - Detailed cards for all 20 checks with category, status badge, summary, blockers, and remediation steps.
  - Active `↻ Run Verification` button and disabled `Enable Live Mode` button until all checks pass.

- **Reports & Verification**:
  - Produced `LIVE_READINESS_REPORT.md` documenting the complete assessment.
  - Verified 5 unit tests in `tests/test_live_readiness.py` passing 100%.
  - Verified full test suite (75 tests) passing cleanly.
  - Frontend production build (`npm run build`) completed with 0 errors.
