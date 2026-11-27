# NIFTY LL-LH Trading System

Broker-independent foundation and market-data engine for an intraday trading system. The Motilal Oswal connection remains fail-closed pending the current OAuth requirements and account-specific UAT configuration.

## Components

- `backend/`: FastAPI application, configuration, database setup, logging, error handling, and API routes.
- `frontend/`: React, TypeScript, and Vite dashboard shell connected to the backend health endpoint.
- `docker-compose.yml`: local PostgreSQL and Redis services for development.

## Local setup

1. Copy `.env.example` to `.env` and set a strong `APP_SECRET_KEY` and database URL. Keep `.env` private; it is excluded from version control.
2. Start PostgreSQL and Redis with `docker compose up -d postgres redis`.
3. In `backend/`, create a virtual environment, install `requirements.txt`, and run `uvicorn app.main:app --reload`.
4. In `frontend/`, run `npm install` and `npm run dev`.

Apply database migrations from `backend/` with `alembic upgrade head` after setting `.env`.

The frontend expects the API at `http://localhost:8000` by default. Set `VITE_API_BASE_URL` to change it.
For a managed PostgreSQL provider, put its connection string in `DATABASE_URL`; standard `postgresql://` URLs are adapted to the installed psycopg driver.

## API

- `GET /api/v1/health`: application and database status.
- `GET /api/v1/`: service identity and paper-only development mode.
- `GET /docs`: interactive API documentation during development.

## Market data (Phase 2)

- Import timezone-aware OHLCV CSV rows with `POST /api/v1/market-data/candles/import?instrument_id=...&timeframe_minutes=1` and `Content-Type: text/csv`. Supported stored intervals are 1, 5, and 15 minutes; bar timestamps must align to the India market session's 09:15 IST opening boundary. Required headers: `timestamp,open,high,low,close,volume`.
- Read 1-, 5-, or 15-minute candles from `GET /api/v1/market-data/candles?instrument_id=...&timeframe_minutes=5`. The API prefers candles stored directly at the requested interval and otherwise aggregates stored 1-minute candles.
- Start a synthetic feed explicitly with `POST /api/v1/market-data/simulated/start` and JSON fields `instrument_id`, `initial_price`, and optional `interval_seconds` (1–60). Each synthetic 1-minute candle is visibly labelled `simulated`; the feed stays stopped by default.
- Stop it with `POST /api/v1/market-data/simulated/{instrument_id}/stop`.
- Subscribe to live updates over `ws://localhost:8000/api/v1/market-data/stream/{instrument_id}`. Send `ping` to receive a `pong` response.

The simulator generates synthetic prices for plumbing checks. They are not market data or trading/backtest evidence. Phase 2 does not scan patterns, create executable signals, or place orders.

Phase 10 requires actual NIFTY ATM CE 5-minute OHLCV candles. Imported or simulated fixtures used for software checks are never reported as historical performance results.

## LL-LH structure (Phase 3)

The strategy engine identifies confirmed swing highs and lows from OHLC bars using configurable left/right bar counts. A pivot is returned only after its right-side confirmation bars have closed. LL-LH structure events and disabled signal records are stored with stable IDs to prevent duplicates.

`GET /api/v1/strategy/patterns?instrument_id=...` reads stored structure history; it does not initiate scanning. Phase 3 tests use synthetic OHLC fixtures at the user's request; no historical performance is claimed.

## LL-LH BUY CE automation (Phase 9)

The user finalized the BUY CE mapping: confirmed first LL → confirmed LH → confirmed second LL strictly below the first → completed bullish 5-minute candle close strictly above the LH. Wick-only breaks and incomplete candles do not qualify. The breakout candle's volume must be strictly greater than the average of the previous five completed 5-minute candle volumes; the breakout bar is excluded, zero/missing/invalid volume is rejected, and the multiplier defaults to 1.0 and is configurable in the strategy engine.

`GET /api/v1/strategy/automation/status` exposes the approved rules and readiness gates. `POST /api/v1/strategy/automation/start` fails closed with HTTP 409 until an actual live market data provider is connected. Imported or simulated candles cannot trigger automation. The dashboard reports the approved entry sequence, volume requirement, setup state, and LIVE DATA NOT CONNECTED status. Paper execution is the only supported mode; Motilal Oswal and live order execution remain reserved for Phase 11.

The deterministic entry engine is covered with synthetic fixtures. Those fixtures validate code behavior only and do not represent market history or performance.

## Options contract selection (Phase 4)

Live ATM CE selection is currently disabled. `GET /api/v1/market-data/provider/status` reports `disconnected` until a supported live market-data adapter is configured. The dashboard displays LIVE DATA NOT CONNECTED and does not populate or guess live spot prices, expiries, strikes, lot sizes, symbols, or instrument tokens. The live expiry and contract controls remain disabled.

The live market-data provider's documentation, base URL, and authentication scheme are required before its adapter can be implemented. Do not send API secrets in chat; configure them locally once the adapter contract is agreed. Broker execution remains separate from market-data APIs.

The current candidate generator below is explicitly simulation-only:

- Create an explicitly simulated candidate snapshot with `POST /api/v1/options/simulated-master`, supplying `reference_spot`, `strike_step`, `lot_size`, and `expiry`. These values are user-supplied simulated metadata, not broker instrument-master facts.
- Review candidates with `GET /api/v1/options/contracts?snapshot_id=...`. The response marks the ATM candidate but does not select it.
- Manually select an ATM CE from that exact snapshot with `POST /api/v1/options/session/contract`, supplying `snapshot_id` and `instrument_identifier`.
- Read the current session selection with `GET /api/v1/options/session/contract`. It returns 404 until a user selects a contract.

The selected instrument and lock state persist by trading session. Once Phase 9 starts the algorithm, the session lock prevents switching until the algo is stopped. No automatic contract roll or broker lookup is present.

The configured intraday square-off time is 15:15 IST, as selected by the user.

## Risk controls (Phase 5)

- `GET /api/v1/risk/settings` reports the fixed 10% stop-loss, 20% target, 15:15 IST square-off, and current allocation/daily-loss settings.
- `PUT /api/v1/risk/settings` stores capital allocation percentage and optional daily maximum loss. Allocation is unset by default, so sizing rejects entries until configured.
- `PUT /api/v1/risk/emergency-stop` accepts `{"active":true}` or `{"active":false}`.

Risk calculations use the actual average fill for brackets. Position sizing includes whole lot size, available funds, configured allocation, and an injectable margin validator. These controls do not place orders or start the algorithm.

## Paper execution (Phase 6)

- `POST /api/v1/paper/orders` records an explicitly paper BUY or SELL order as pending. It requires the session-selected contract and a lot-sized BUY quantity.
- Record each simulated fill explicitly with `POST /api/v1/paper/orders/{order_id}/fills`; partial fills update the weighted average fill price.
- Pending orders can be cancelled or rejected. Client order and fill IDs prevent duplicate processing.
- `GET /api/v1/paper/positions/current` reads the single open paper position. `POST /api/v1/paper/positions/{instrument_identifier}/monitor` creates a pending exit order after a stop, target, emergency stop, or square-off trigger.
- Exit orders remain pending until separately filled. `GET /api/v1/paper/trades` returns closed trade records and realized gross P&L.

All routes are paper-only and do not communicate with a broker.

## Motilal Oswal broker readiness (Phase 11)

The current public MO API reference lists order placement, modify, cancel, order book, trade book, order detail, positions, holdings, margin reports, and a downloadable NSE FO scrip master. It states that order placement does not confirm the final status; order-book/detail and trade-book reconciliation are needed to establish fills. The official FAQ states that OAuth is required from 1 April 2026 and market orders are prohibited for API requests, while the API reference still documents a legacy direct-login/auth-token flow. The public materials do not specify the current OAuth flow/headers. See [MO API reference](https://invest.motilaloswal.com/moAPI/APIDocumentation/Introduction) and [MO API FAQ](https://invest.motilaloswal.com/moAPI/APIDocumentation/FAQ).

`GET /api/v1/broker/motilal/status` reports the broker as disconnected, PAPER mode, and live orders disabled. Connect, test-connection, and enable-live endpoints fail closed. No credentials or tokens are accepted or stored by this scaffold. The dashboard exposes broker readiness, connection/test controls, PAPER status, disabled live-mode controls, and an emergency stop. The exact OAuth flow, required account permissions, registered static source IP, current UAT access, and successful broker-side reconciliation tests must be resolved before implementing broker calls. Live mode must remain separately authorized after successful UAT.

## Portfolio (Phase 7)

- `GET /api/v1/portfolio/account` reads the capital and cost settings.
- `PUT /api/v1/portfolio/account` sets total capital and optional brokerage per order and percentage transaction costs. Cost estimates are labelled unconfigured until both rates are supplied; the system does not assume broker fees.
- `GET /api/v1/portfolio/summary` reports available and reserved capital, open/closed positions, realized gross/net P&L, unrealized P&L when a stored 1-minute mark exists, daily P&L, win rate, and estimated costs.

An absent market mark is returned as unavailable. Portfolio fixtures are local tests; the connected Neon database has no paper trading or portfolio sample rows.

## Dashboard (Phase 8)

The dashboard provides overview, candle chart with stored LL-LH annotations, manual simulated ATM CE selection, active positions, order and trade history, risk settings, strategy state, and broker readiness. Portfolio/risk settings and the emergency stop call the corresponding backend APIs. The chart only reads imported/stored candles and confirmed pattern history; it does not launch a scan. The System view includes persisted audit events from simulated feeds, imports, settings, contract selection, and paper execution.

The Start Algo control remains disabled until the supported live market data provider is available. The LL-LH-to-BUY-CE entry rule and its volume filter are finalized. Broker configuration and live actions are reserved for the final phase.

`GET /api/v1/system/logs?limit=200&category=paper_execution` reads recent persisted, non-sensitive audit events. The response is newest first; supported categories include `market_data`, `strategy`, `options`, `risk`, `portfolio`, `automation`, and `paper_execution`.

Database schema changes are managed with Alembic migrations in `backend/migrations/`.

## Safety state

The algorithm starts stopped. Market-data import, a simulated feed, and WebSocket streaming do not start strategy scanning or create live orders. No broker authentication session or live order execution is implemented; Phase 11 is fail-closed pending current official OAuth documentation and UAT prerequisites.
# Authentication setup

The dashboard requires an application account. The application Client ID and password are separate from Motilal Oswal account credentials. Authentication does not start the strategy or enable broker orders.

1. Set `AUTH_JWT_SECRET` to a random secret of at least 32 characters. Access tokens last 15 minutes; refresh tokens default to 7 days and rotate after each refresh. Production deployments must set `AUTH_COOKIE_SECURE=true` and serve the dashboard over HTTPS.
2. Configure `FRONTEND_URL` and the matching `FRONTEND_ORIGINS` values.
3. Configure `SMTP_HOST`, `SMTP_PORT`, `SMTP_FROM`, and, when required, `SMTP_USERNAME`/`SMTP_PASSWORD` to enable verification and password reset email. Reset tokens expire after 15 minutes and are single-use. Without SMTP, password reset email delivery is unavailable; the API still returns an enumeration-resistant generic response.
4. Apply database migrations with `cd backend; ..\.tools\python\python.exe -m alembic upgrade head` from the project root (or `..\.tools\python\python.exe -m alembic upgrade head` from `backend`). Existing rows are preserved under a disabled legacy identity and are not exposed to new accounts.
5. Create an account in the dashboard. To promote an existing account to administrator, run from `backend`: `..\.tools\python\python.exe -m app.auth.admin_cli CLIENT_ID`.

Passwords are stored with Argon2id hashes. Access/refresh tokens are HttpOnly cookies; refresh-token hashes are stored server-side. Unsafe cookie-authenticated requests require the matching CSRF cookie/header. Failed sign-in, sign-up and reset attempts are rate-limited in the database. App data is scoped to the signed-in account. Keep the app in PAPER mode and broker live execution disabled.
