import { FormEvent, Fragment, ReactNode, useCallback, useEffect, useRef, useState } from 'react'
import { AdminApp } from './components/AdminApp'
import { CandleStage } from './components/CandleStage'
import { GlassConfirmModal, GlassConfirmOptions } from './components/GlassConfirmModal'
import { GlassFormModal } from './components/GlassFormModal'
import { GlassSelect } from './components/GlassSelect'
import { StrategyLock } from './components/StrategyLock'
import { THEME_KEY, ThemeSwitch } from './components/ThemeSwitch'
import { NavIcon, SceneCandles } from './components/Icons'
import { GlassToastViewport, ToastItem, ToastTone, getToastDurationMs } from './components/GlassToastViewport'

const configuredApiBase = import.meta.env.VITE_API_BASE_URL?.trim()
const apiBase = configuredApiBase || ''

type Health = { status: string; database: string }
type Contract = { snapshot_id: string; instrument_identifier: string; underlying: string; option_type: string; strike_price: string; expiry: string; lot_size: number; reference_spot: string; is_atm: boolean; source: string }
type Selected = { contract: Contract; algo_locked: boolean; session_date: string }
type Position = { id: number; instrument_identifier: string; quantity: number; average_entry_price: string; stop_loss_price: string | null; target_price: string | null; opened_at: string; ltp?: string | null; unrealized_pnl?: string | null; source?: string; algo_position?: boolean }
type Order = { order_id: string; instrument_identifier: string; side: string; requested_quantity: number; filled_quantity: number; average_fill_price: string | null; reference_price: string; status: string; rejection_reason?: string | null; algo_order?: boolean; order_type?: string; trigger_price?: string | null; trigger_price_exact?: boolean; charges?: string; exit_reason?: string | null; created_at: string }
type Trade = { id: number; instrument_identifier: string; entry_quantity: number; exit_quantity: number; average_entry_price: string; average_exit_price: string | null; gross_realized_pnl: string; brokerage?: string; stt?: string; exchange_txn_charges?: string; gst?: string; stamp_duty?: string; sebi_charges?: string; transaction_costs: string; net_realized_pnl: string; exit_reason?: string | null; status: string; opened_at: string; closed_at: string | null }
type Portfolio = { total_capital: string | null; available_capital: string | null; used_capital: string | null; source?: string; funds_status?: 'LIVE' | 'STALE' | 'UNAVAILABLE'; funds_message?: string | null; funds_as_of?: string | null; reserved_funds?: string; current_equity?: string; total_charges?: string; open_positions: Position[]; closed_positions: number; realized_gross_pnl: string; realized_pnl: string; unrealized_pnl: string | null; daily_realized_pnl: string; daily_unrealized_pnl: string | null; daily_pnl: string; daily_gross_pnl?: string; winning_trades: number; losing_trades: number; break_even_trades: number; win_rate_pct: string | null; brokerage_and_cost_estimate: string; cost_estimate_configured: boolean; latest_mark_price: string | null; latest_mark_at: string | null }
type Risk = { capital_allocation_pct: string | null; daily_max_loss: string | null; square_off_time: string; emergency_stop: boolean; stop_loss_pct: number; profit_target_pct: number }
type LogEntry = { id: number; category: string; severity: 'INFO' | 'WARNING' | 'ERROR'; event: string; message: string; instrument_identifier: string | null; details: Record<string, unknown> | null; created_at: string }
type LiveProviderStatus = { connected: boolean; provider: string | null; status: 'connected' | 'disconnected'; message: string }
type FeedStatusData = {
  running: boolean
  connected: boolean
  total_ticks: number
  nifty_ltp: string | null
  option_ltp?: string | null
  option_symbol?: string | null
  ce_ltp?: string | null
  ce_symbol?: string | null
  pe_ltp?: string | null
  pe_symbol?: string | null
  ce_lot_size?: number | null
  pe_lot_size?: number | null
  last_error: string | null
}
type ThreeCandleSetupSummary = {
  setup_id: string
  instrument_id: string
  timeframe_minutes: number
  state: string
  status_message: string
  candle_1: {
    color: string
    open: string
    high: string
    low: string
    close: string
    timestamp: string
    volume: number
  } | null
  candle_2: {
    color: string
    open: string
    high: string
    low: string
    close: string
    timestamp: string
    volume: number
    c1_low_broken: boolean
    c1_high_breached: boolean
    validation_result: string
  } | null
  candle_3_entry?: {
    current_live_price: string | null
    c2_high_breakout_level: string | null
    breakout_status: string
    entry_trigger_status: string
  }
  candle_3?: {
    current_live_price: string | null
    c2_high_breakout_level: string | null
    breakout_status: string
    entry_trigger_status: string
  }
  stop_loss_level: string | null
  position: {
    selected_contract?: string | null
    selected_ce_contract?: string | null
    entry_fill_price?: string | null
    actual_entry_avg_fill?: string | null
    live_option_premium: string | null
    current_pnl: string | null
    exit_fill_price?: string | null
    exit_status: string
    strategy_stop_loss_level?: string | null
    strategy_target_level?: string | null
    strategy_target_points?: string | null
    target_formula?: string | null
  }
  levels?: {
    c1_high: string | null
    c1_low: string | null
    c2_high_trigger: string | null
    c2_low_sl: string | null
    c2_range?: string | null
    target_points?: string | null
    target_level?: string | null
    target_formula?: string | null
  }
}

type PnlTradeRow = { id: number; instrument: string; quantity: number; entry_price: string; exit_price: string | null; gross: string; costs: string; net: string; exit_reason: string | null; opened_at: string | null; closed_at: string }
type PnlDay = { date: string; trades: number; wins: number; losses: number; gross: string; costs: string; net: string; items: PnlTradeRow[] }
type PnlHistory = { days: PnlDay[]; totals: Omit<PnlDay, 'date' | 'items'>; today_reset: { date: string; baseline: string } | null }

type AutomationStatus = {
  automation: string
  /** The Strategy page is unlocked; without it the server leaves the strategy out of its answers. */
  strategy_open?: boolean
  order_messages?: string[]
  setup_state?: string
  status_message?: string
  entry_mapping?: string
  entry_mapping_approved?: boolean
  strategy_name?: string
  three_candle_setup?: ThreeCandleSetupSummary
  ce_setup?: ThreeCandleSetupSummary
  pe_setup?: ThreeCandleSetupSummary
  dual_bindings?: Record<'CE' | 'PE', { symbol?: string; token?: string | null; strike?: number; expiry_date?: string; lot_size?: number; lots?: number }>
  volume_rule: { lookback_completed_candles: number; multiplier: string; comparison: string; approval: string }
  live_data_connected: boolean
  start_enabled: boolean
  reason: string
  execution_mode: string
  live_order_execution: boolean
  risk_event?: SquareOffReport | null
  live_notices?: { id: string; message: string; tone: 'error' | 'info'; at: string }[]
  live_problems?: { kind: string; message: string; since: string }[]
  enabled_sides?: { CE: boolean; PE: boolean }
  auto_strike?: { CE: boolean; PE: boolean }
}
type SquareOffReport = {
  reason: 'EMERGENCY_STOP' | 'INTRADAY_SQUARE_OFF' | string
  triggered_at: string
  execution_mode: string
  algo_stopped: boolean
  closed: { instrument_identifier: string; quantity: number; exit_price: string; price_source: string; order_id?: string | null; realized_pnl?: string | null }[]
  failed: { instrument_identifier: string; quantity: number; error: string }[]
  cancelled_orders: string[]
  message: string
  event_id?: number | null
}
type EmergencyStopResult = Risk & { square_off?: SquareOffReport | null }
type BrokerType = 'ANGEL_ONE' | 'ZERODHA' | 'MOTILAL_OSWAL'
type SavedProxy = { configured: boolean; host: string | null; port: number | null; username: string | null; has_password: boolean }
type BrokerConnection = { broker: BrokerType; display_name: string; connected: boolean; account_id_masked: string | null; token_expiry: string | null; execution_mode: string; live_trading_enabled: boolean; is_selected_for_execution: boolean; available_funds: string | null; used_margin: string | null; positions_count: number; orders_count: number; blockers: string[]; message: string; outbound_proxy?: string | null }
type MultiBrokerSummary = { selected_broker: BrokerType; execution_mode: string; live_trading_enabled: boolean; brokers: BrokerConnection[] }
type Page = 'overview' | 'contracts' | 'positions' | 'orders' | 'margins' | 'trades' | 'brokers' | 'risk' | 'strategy' | 'system' | 'daily_scanner'

// Every page has its own URL, so the browser Back / Forward buttons move between pages.
const PAGE_PATHS: Record<Page, string> = {
  overview: '/',
  daily_scanner: '/dailyscanner',
  brokers: '/multibroker',
  strategy: '/strategy',
  system: '/systemlogs',
  orders: '/orders',
  positions: '/positions',
  margins: '/margins',
  trades: '/trades',
  contracts: '/contracts',
  risk: '/risk',
}

function pageFromPath(pathname: string): Page {
  const clean = (pathname.replace(/\/+$/, '') || '/').toLowerCase()
  const match = (Object.keys(PAGE_PATHS) as Page[]).find((key) => PAGE_PATHS[key] === clean)
  return match ?? 'overview'
}

type DailyScannerSignalItem = {
  id: number
  signal_id: string
  symbol: string
  trading_symbol: string
  company_name: string
  instrument_token: string
  segment_category: string
  strategy_version: string
  signal_timestamp: string
  d1_date: string
  d2_date: string
  d3_date: string
  d1_high: string
  d1_low: string
  d2_high: string
  d2_low: string
  entry_trigger_price: string
  stop_loss_reference: string
  current_price: string | null
  distance_from_trigger_pct: string | null
  status: string
  status_reason: string
  data_source: string
  last_verified_at: string
}

type DailyScannerSummaryData = {
  total_eligible_stocks: number
  total_equity_stocks: number
  total_fno_stocks: number
  scanned_stocks: number
  pending_stocks: number
  failed_stocks: number
  valid_setups_count: number
  buy_signals_count: number
  active_signals_count: number
  sl_triggered_count: number
  expired_setups_count: number
  last_completed_scan_time: string | null
  live_feed_connected: boolean
  strategy_version: string
  execution_capability: string
  scan_status?: string | null
  scan_error?: string | null
}

type DailyScannerScanJobItem = {
  job_id: string
  status: string
  total_eligible_stocks: number
  scanned_stocks: number
  pending_stocks: number
  failed_stocks: number
  setups_found: number
  signals_generated: number
  error_summary: string | null
  already_running?: boolean
}

type DailyScannerInstrumentItem = {
  id: number
  symbol: string
  trading_symbol: string
  company_name: string
  instrument_token: string
  exchange: string
  segment_category: string
  lot_size: number
  is_fno_eligible: boolean
  is_active: boolean
  last_synced_at: string
}

type ExpiryOption = {
  date: string
  display: string
  label: string
  type: 'WEEKLY' | 'MONTHLY'
  days_to_expiry: number
  is_current: boolean
  underlying: string
}

function getClientMarketExpiries(): ExpiryOption[] {
  return [
    { date: '2026-12-01', display: '01 Dec 2026', label: '01 Dec 2026 (Weekly)', type: 'WEEKLY', days_to_expiry: 1, is_current: true, underlying: 'NIFTY' },
    { date: '2026-12-08', display: '08 Dec 2026', label: '08 Dec 2026 (Weekly)', type: 'WEEKLY', days_to_expiry: 8, is_current: false, underlying: 'NIFTY' },
    { date: '2026-12-15', display: '15 Dec 2026', label: '15 Dec 2026 (Weekly)', type: 'WEEKLY', days_to_expiry: 15, is_current: false, underlying: 'NIFTY' },
    { date: '2026-12-22', display: '22 Dec 2026', label: '22 Dec 2026 (Weekly)', type: 'WEEKLY', days_to_expiry: 22, is_current: false, underlying: 'NIFTY' },
    { date: '2026-12-29', display: '29 Dec 2026', label: '29 Dec 2026 (Weekly)', type: 'WEEKLY', days_to_expiry: 29, is_current: false, underlying: 'NIFTY' },
    { date: '2027-01-25', display: '25 Jan 2027', label: '25 Jan 2027 (Monthly)', type: 'MONTHLY', days_to_expiry: 56, is_current: false, underlying: 'NIFTY' },
    { date: '2027-02-23', display: '23 Feb 2027', label: '23 Feb 2027 (Monthly)', type: 'MONTHLY', days_to_expiry: 85, is_current: false, underlying: 'NIFTY' },
    { date: '2027-03-30', display: '30 Mar 2027', label: '30 Mar 2027 (Monthly)', type: 'MONTHLY', days_to_expiry: 120, is_current: false, underlying: 'NIFTY' },
  ]
}

class ApiError extends Error {
  constructor(message: string, readonly statusCode: number) { super(message) }
}

class SessionExpiredError extends Error {
  constructor() { super('Your session has expired. Please sign in again.') }
}

function getCookie(name: string): string {
  if (!document.cookie) return ''
  for (const part of document.cookie.split(';')) {
    const trimmed = part.trim()
    if (trimmed.startsWith(`${name}=`)) {
      return decodeURIComponent(trimmed.slice(name.length + 1))
    }
  }
  return ''
}

async function request<T>(path: string, init?: RequestInit, timeoutMs = 25000): Promise<T> {
  const headers = new Headers(init?.headers)
  if (!headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  const csrf = getCookie('nifty_csrf')
  if (csrf && !['GET', 'HEAD', 'OPTIONS'].includes((init?.method ?? 'GET').toUpperCase())) headers.set('X-CSRF-Token', csrf)

  const controller = new AbortController()
  const timer = setTimeout(() => controller.abort(), timeoutMs)
  let response: Response
  try {
    response = await fetch(`${apiBase}${path}`, {
      ...init,
      headers,
      credentials: 'include',
      signal: init?.signal || controller.signal,
    })
  } catch (err: unknown) {
    if (err instanceof Error && err.name === 'AbortError') {
      throw new ApiError('Request timed out. Please check your connection.', 408)
    }
    throw err
  } finally {
    clearTimeout(timer)
  }

  if (response.status === 401 && !path.startsWith('/api/v1/auth/')) {
    try { await refreshSession() }
    catch (reason) {
      if (reason instanceof SessionExpiredError) window.dispatchEvent(new Event('nifty-auth-expired'))
      throw reason
    }
    const newCsrf = getCookie('nifty_csrf')
    if (newCsrf && !['GET', 'HEAD', 'OPTIONS'].includes((init?.method ?? 'GET').toUpperCase())) headers.set('X-CSRF-Token', newCsrf)

    const retryController = new AbortController()
    const retryTimer = setTimeout(() => retryController.abort(), 12000)
    try {
      response = await fetch(`${apiBase}${path}`, {
        ...init,
        headers,
        credentials: 'include',
        signal: init?.signal || retryController.signal,
      })
    } finally {
      clearTimeout(retryTimer)
    }
    if (response.status === 401) window.dispatchEvent(new Event('nifty-auth-expired'))
  }
  if (!response.ok) {
    const body = await response.json().catch(() => null) as { detail?: string } | null
    const fallbackMessage = response.status >= 502
      ? 'Backend API server is unreachable (127.0.0.1:8000). Please verify it is running.'
      : `Request failed (${response.status})`
    throw new ApiError(body?.detail ?? fallbackMessage, response.status)
  }
  return response.json() as Promise<T>
}

type AppUser = { id: string; full_name: string; client_id: string; email: string; role: string }
let refreshPromise: Promise<void> | null = null
async function refreshSession(): Promise<void> {
  if (!refreshPromise) {
    const headers = new Headers({ 'Content-Type': 'application/json' })
    const csrf = getCookie('nifty_csrf')
    if (csrf) headers.set('X-CSRF-Token', csrf)
    const ctrl = new AbortController()
    const t = setTimeout(() => ctrl.abort(), 8000)
    refreshPromise = fetch(`${apiBase}/api/v1/auth/refresh`, { method: 'POST', headers, credentials: 'include', signal: ctrl.signal })
      .then((response) => {
        if (response.status === 401) throw new SessionExpiredError()
        if (!response.ok) throw new ApiError(response.status === 403 ? 'Session check was blocked. Check CSRF and cookie settings.' : 'Could not verify your session right now.', response.status)
      })
      .finally(() => {
        clearTimeout(t)
        refreshPromise = null
      })
  }
  return refreshPromise
}

// PAPER mode reads the virtual paper ledger; LIVE mode reads the connected demat account (broker APIs).
const portfolioPath = (live: boolean) => (live ? '/api/v1/live/portfolio/summary' : '/api/v1/portfolio/summary')
const ordersPath = (live: boolean, query: string) => `${live ? '/api/v1/live/orders' : '/api/v1/paper/orders'}?${query}`
const tradesPath = (live: boolean, query: string) => `${live ? '/api/v1/live/trades' : '/api/v1/paper/trades'}?${query}`
const money = (value: string | null | undefined) => value == null ? '—' : `₹${Number(value).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
const dateTime = (value: string | null | undefined) => value ? new Date(value).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' }) : '—'
const getTodayDateString = (): string => new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' })
const toIstDateKey = (value: string | null | undefined): string => value ? new Date(value).toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' }) : ''
/** Auto-strike: the ATM when it is a full hundred, else the next full hundred out of the money. Same rule as the server. */
const autoStrikeFor = (side: 'CE' | 'PE', atm: number): number => (side === 'CE' ? Math.ceil(atm / 100) : Math.floor(atm / 100)) * 100
const STRATEGY_URL = '/api/v1/strategy/access'
const STRATEGY_IDLE_MS = 5 * 60 * 1000   // not touched for this long: the Strategy page locks itself
const STRATEGY_KEEP_MS = 4 * 60 * 1000   // in use: the server is told this often (it closes after 10 minutes)
const msUntilNextIstMidnight = (): number => {
  const istNowMs = Date.now() + 330 * 60 * 1000
  const msInDay = 24 * 60 * 60 * 1000
  return Math.max(250, msInDay - (istNowMs % msInDay) + 250)
}
const formatFilterDate = (dateStr: string): string => {
  if (!dateStr) return 'selected date'
  const parts = dateStr.split('-').map(Number)
  if (parts.length !== 3 || parts.some((n) => Number.isNaN(n))) return dateStr
  const [y, m, d] = parts
  return new Date(Date.UTC(y, m - 1, d)).toLocaleDateString('en-IN', { timeZone: 'UTC', day: 'numeric', month: 'short', year: 'numeric' })
}
const MONTH_SHORT = ['JAN', 'FEB', 'MAR', 'APR', 'MAY', 'JUN', 'JUL', 'AUG', 'SEP', 'OCT', 'NOV', 'DEC']
const formatNiftyOptionSymbol = (expiryDate: string, strike: string, side: 'CE' | 'PE'): string => {
  const parts = expiryDate.split('-')
  if (parts.length !== 3) return `NIFTY ${strike} ${side}`
  const yy = parts[0].slice(2)
  const mon = MONTH_SHORT[Math.max(0, Math.min(11, Number(parts[1]) - 1))] ?? 'DEC'
  const dd = parts[2].padStart(2, '0')
  return `NIFTY${dd}${mon}${yy}${strike}${side}`
}

export default function App() {
  type AuthState = { status: 'LOADING' | 'AUTHENTICATED' | 'UNAUTHENTICATED' | 'UNAVAILABLE'; user?: AppUser }
  const [auth, setAuth] = useState<AuthState>({ status: 'LOADING' })
  const [retryAuthCheck, setRetryAuthCheck] = useState(0)
  const [authNotice, setAuthNotice] = useState('')
  const [screen, setScreen] = useState<'sign_in' | 'sign_up' | 'forgot' | 'reset' | 'verify'>('sign_in')
  const [token, setToken] = useState('')

  useEffect(() => {
    let active = true
    const expired = () => setAuth({ status: 'UNAUTHENTICATED' })
    window.addEventListener('nifty-auth-expired', expired)
    const hash = window.location.hash
    if (hash.startsWith('#reset=')) { setToken(decodeURIComponent(hash.slice(7))); setScreen('reset') }
    if (hash.startsWith('#verify=')) { setToken(decodeURIComponent(hash.slice(8))); setScreen('verify') }

    // If opening a password reset or verification link, directly transition to unauthenticated without network calls
    if (hash.startsWith('#reset=') || hash.startsWith('#verify=')) {
      setAuth({ status: 'UNAUTHENTICATED' })
      return () => { active = false; window.removeEventListener('nifty-auth-expired', expired) }
    }

    // Check if session cookies exist before making network calls
    const cookies = document.cookie ? document.cookie.split('; ') : []
    const hasSession = cookies.some((item) => item.startsWith('nifty_csrf=') || item.startsWith('nifty_logged_in='))

    if (!hasSession) {
      setAuth({ status: 'UNAUTHENTICATED' })
      return () => { active = false; window.removeEventListener('nifty-auth-expired', expired) }
    }

    setAuth({ status: 'LOADING' })
    const init = async () => {
      try {
        const result = await request<{ user: AppUser }>('/api/v1/auth/me')
        if (active) setAuth({ status: 'AUTHENTICATED', user: result.user })
      } catch (error) {
        if (!active) return
        if (error instanceof ApiError && error.statusCode === 401) {
          try {
            await refreshSession()
            const result = await request<{ user: AppUser }>('/api/v1/auth/me')
            if (active) setAuth({ status: 'AUTHENTICATED', user: result.user })
          } catch {
            if (active) setAuth({ status: 'UNAUTHENTICATED' })
          }
        } else {
          // If server error or timeout, show retry screen with direct option to sign in
          if (active) setAuth({ status: 'UNAVAILABLE' })
        }
      }
    }
    void init()
    return () => { active = false; window.removeEventListener('nifty-auth-expired', expired) }
  }, [retryAuthCheck])

  if (auth.status === 'LOADING') return <div className="auth-screen"><div className="auth-card"><img className="brand-mark brand-logo" src="/logo-192.png" alt="NIFTY System Desk logo" width={34} height={34} /><p>Checking your secure session…</p></div></div>
  if (auth.status === 'UNAVAILABLE') return <div className="auth-screen"><section className="auth-card"><div className="auth-brand"><img className="brand-mark brand-logo" src="/logo-192.png" alt="NIFTY System Desk logo" width={34} height={34} /><span>NIFTY <small>SYSTEM DESK</small></span></div><h1>Can’t verify your session</h1><p className="auth-copy">The server did not confirm your session. Your sign-in state has been kept; check the connection and try again.</p><button className="primary-button auth-submit" onClick={() => setRetryAuthCheck((value) => value + 1)}>Retry connection</button><button className="auth-back" onClick={() => setAuth({ status: 'UNAUTHENTICATED' })}>Go to sign in</button></section></div>
  if (auth.status === 'UNAUTHENTICATED') return <AuthScreen screen={screen} setScreen={setScreen} token={token} setToken={setToken} externalNotice={authNotice} onSignedIn={(user) => { setAuthNotice(''); setAuth({ status: 'AUTHENTICATED', user }) }} />
  const signedOut = (reason?: string) => { setAuthNotice(reason || ''); setAuth({ status: 'UNAUTHENTICATED' }) }
  // An admin account manages the others; it has the admin pages instead of the trading pages.
  if (auth.user!.role === 'admin') return <AdminApp user={auth.user!} api={request} onSignOut={() => void endSession().then(() => signedOut())} />
  return <DashboardApp user={auth.user!} onSignOut={signedOut} />
}

function AuthScreen({ screen, setScreen, token, setToken, externalNotice, onSignedIn }: {
  screen: 'sign_in' | 'sign_up' | 'forgot' | 'reset' | 'verify'
  setScreen: (screen: 'sign_in' | 'sign_up' | 'forgot' | 'reset' | 'verify') => void
  token: string; setToken: (token: string) => void; externalNotice?: string; onSignedIn: (user: AppUser) => void
}) {
  const [error, setError] = useState('')
  const [notice, setNotice] = useState(externalNotice || '')
  useEffect(() => {
    if (externalNotice) setNotice(externalNotice)
  }, [externalNotice])
  const [resetUrl, setResetUrl] = useState('')
  const [busy, setBusy] = useState(false)
  const [showPassword, setShowPassword] = useState(false)
  const [fields, setFields] = useState({ full_name: '', client_id: '', email: '', password: '', confirm: '' })
  // What the admin was asked for; shown instead of the form until the visitor goes back to sign in.
  const [sent, setSent] = useState<{ title: string; detail: string } | null>(null)
  const title = sent ? sent.title : screen === 'sign_up' ? 'Create your account' : screen === 'forgot' ? 'Reset your password' : screen === 'reset' ? 'Choose a new password' : screen === 'verify' ? 'Verify your email' : 'Welcome back'
  const submit = async (event: FormEvent) => {
    event.preventDefault(); setError(''); setNotice(''); setBusy(true)
    try {
      if (screen === 'sign_up') {
        if (fields.password !== fields.confirm) throw new Error('Passwords do not match')
        const result = await request<{ message: string; verification_required: boolean; pending?: boolean }>('/api/v1/auth/signup', { method: 'POST', body: JSON.stringify({ full_name: fields.full_name, client_id: fields.client_id, email: fields.email, password: fields.password }) })
        if (result.pending) {
          setSent({ title: 'Request sent', detail: `The admin has to approve your account first. Once that is done, sign in with client ID ${fields.client_id.trim().toUpperCase()} and the password you just chose.` })
          setFields((f) => ({ ...f, password: '', confirm: '' }))
          return
        }
        setNotice(result.verification_required ? 'Account created. Check your email to verify, then sign in.' : 'Account created. Sign in to continue.')
        setScreen('sign_in')
      } else if (screen === 'sign_in') {
        const res = await request<{ user: AppUser }>('/api/v1/auth/login', { method: 'POST', body: JSON.stringify({ client_id: fields.client_id, password: fields.password }) })
        onSignedIn(res.user)
      } else if (screen === 'forgot') {
        const result = await request<{ message: string; reset_url?: string; email_sent?: boolean }>('/api/v1/auth/forgot-password', { method: 'POST', body: JSON.stringify({ email: fields.email }) })
        setNotice(result.message)
        if (result.reset_url) {
          setResetUrl(result.reset_url)
        } else {
          setResetUrl('')
        }
      } else if (screen === 'reset') {
        if (fields.password !== fields.confirm) throw new Error('Passwords do not match')
        const result = await request<{ message: string }>('/api/v1/auth/reset-password', { method: 'POST', body: JSON.stringify({ token, password: fields.password }) })
        setNotice(result.message); setToken(''); setResetUrl(''); window.history.replaceState(null, '', window.location.pathname); setScreen('sign_in')
      } else {
        const result = await request<{ message: string }>('/api/v1/auth/verify-email', { method: 'POST', body: JSON.stringify({ token }) })
        setNotice(result.message); setToken(''); setResetUrl(''); window.history.replaceState(null, '', window.location.pathname); setScreen('sign_in')
      }
    } catch (reason) {
      const message = reason instanceof Error ? reason.message : 'Request failed'
      if (screen === 'sign_up' && /already pending/.test(message)) setSent({ title: 'Request already pending', detail: `${message} You do not need to send it again.` })
      else setError(message)
    } finally { setBusy(false) }
  }
  return <main className="auth-screen">
    <section className="auth-scene">
      <img className="scene-logo" src="/logo-512.png" alt="" width={148} height={148} />
      <h2>Your NIFTY options desk, on watch every tick.</h2>
      <p>The algo trades CE and PE through your own Angel One account, with a stop loss and target on every position.</p>
      <SceneCandles />
    </section>
    <section className="auth-card">
    <div className="auth-brand"><img className="brand-mark brand-logo" src="/logo-192.png" alt="NIFTY System Desk logo" width={40} height={40} /><span>NIFTY <small>System Desk</small></span></div>
    <h1>{title}</h1>
    <p className="auth-copy">{sent ? sent.detail : screen === 'sign_in' ? 'Use your client ID and password.' : screen === 'sign_up' ? 'The admin approves new accounts. Your broker is connected later.' : screen === 'forgot' ? 'We will email you a link to set a new password.' : 'Your personal trading workspace.'}</p>
    {sent && <div className="auth-sent" role="status"><svg viewBox="0 0 24 24" aria-hidden="true"><path d="M12 3.5a8.5 8.5 0 1 0 0 17 8.5 8.5 0 0 0 0-17zM12 7.5V12l3 2" /></svg><span>Waiting for the admin's approval</span></div>}
    {sent && <button type="button" className="primary-button auth-submit" onClick={() => { setSent(null); setError(''); setNotice(''); setScreen('sign_in') }}>Back to sign in</button>}
    {!sent && <form onSubmit={(event) => void submit(event)}>
      {screen === 'sign_up' && <label className="auth-field">Full name<input required minLength={2} maxLength={120} autoComplete="name" value={fields.full_name} onChange={(e) => setFields({ ...fields, full_name: e.target.value })} /></label>}
      {(screen === 'sign_in' || screen === 'sign_up') && <label className="auth-field">Client ID<input required minLength={3} maxLength={30} autoComplete="username" value={fields.client_id} onChange={(e) => setFields({ ...fields, client_id: e.target.value })} /></label>}
      {(screen === 'sign_up' || screen === 'forgot') && <label className="auth-field">Email<input required type="email" autoComplete="email" value={fields.email} onChange={(e) => setFields({ ...fields, email: e.target.value })} /></label>}
      {(screen === 'sign_in' || screen === 'sign_up' || screen === 'reset') && <label className="auth-field">{screen === 'reset' ? 'New password' : 'Password'}<span className="password-row"><input required minLength={screen === 'sign_in' ? 1 : 12} maxLength={256} type={showPassword ? 'text' : 'password'} autoComplete={screen === 'sign_in' ? 'current-password' : 'new-password'} value={fields.password} onChange={(e) => setFields({ ...fields, password: e.target.value })} /><button type="button" onClick={() => setShowPassword(!showPassword)}>{showPassword ? 'Hide' : 'Show'}</button></span></label>}
      {(screen === 'sign_up' || screen === 'reset') && <label className="auth-field">Confirm password<input required minLength={12} maxLength={256} type={showPassword ? 'text' : 'password'} autoComplete="new-password" value={fields.confirm} onChange={(e) => setFields({ ...fields, confirm: e.target.value })} /></label>}
      {screen === 'verify' && <p className="auth-copy">Confirm your email address to finish setting up your account.</p>}
      {error && <p className="auth-error" role="alert">{error}</p>}
      {notice && <p className="auth-notice" role="status">{notice}</p>}
      {screen === 'forgot' && resetUrl && (
        <div style={{ marginTop: '0.75rem', marginBottom: '0.75rem', textAlign: 'center' }}>
          <button
            type="button"
            className="primary-button"
            style={{ width: '100%', padding: '0.75rem', fontWeight: 700 }}
            onClick={() => {
              const hash = resetUrl.split('#')[1] || ''
              if (hash.startsWith('reset=')) {
                setToken(decodeURIComponent(hash.slice(6)))
                setScreen('reset')
                setError('')
                setNotice('')
                setResetUrl('')
              }
            }}
          >
            Click here to set new password now →
          </button>
        </div>
      )}
      <button className="primary-button auth-submit" disabled={busy}>{busy ? 'Please wait…' : screen === 'sign_in' ? 'Sign in' : screen === 'sign_up' ? 'Create account' : screen === 'forgot' ? 'Send reset link' : screen === 'reset' ? 'Save new password' : 'Verify email'}</button>
    </form>}
    {!sent && <div className="auth-links">{screen === 'sign_in' && <><button onClick={() => { setScreen('forgot'); setError(''); setNotice(''); setResetUrl('') }}>Forgot password?</button><button onClick={() => { setScreen('sign_up'); setError(''); setNotice(''); setResetUrl('') }}>Create account</button></>}{screen !== 'sign_in' && <button onClick={() => { setScreen('sign_in'); setError(''); setNotice(''); setResetUrl('') }}>Back to sign in</button>}</div>}
  </section></main>
}

const OVERVIEW_SELECTION_PREFIX = 'nifty.overviewSelection.'
type OverviewSelection = { ceStrike: string; peStrike: string; ceLots: number; peLots: number }
function readOverviewSelection(key: string): OverviewSelection | null {
  try {
    const raw = JSON.parse(localStorage.getItem(key) ?? 'null')
    if (!raw || typeof raw !== 'object') return null
    const strike = (v: unknown) => (typeof v === 'string' && /^\d+$/.test(v) ? v : undefined)
    const lots = (v: unknown) => (typeof v === 'number' && Number.isInteger(v) && v >= 1 ? v : undefined)
    const ceStrike = strike(raw.ceStrike), peStrike = strike(raw.peStrike)
    if (!ceStrike || !peStrike) return null
    return { ceStrike, peStrike, ceLots: lots(raw.ceLots) ?? 1, peLots: lots(raw.peLots) ?? 1 }
  } catch {
    return null
  }
}
// Sign out wipes storage but keeps the saved CE/PE strike + lot choices and the theme (no secrets in them).
function clearStorageKeepingOverviewSelection() {
  const keep: [string, string][] = []
  for (let i = 0; i < localStorage.length; i++) {
    const k = localStorage.key(i)
    if (k && (k.startsWith(OVERVIEW_SELECTION_PREFIX) || k === THEME_KEY)) keep.push([k, localStorage.getItem(k) ?? ''])
  }
  localStorage.clear()
  keep.forEach(([k, v]) => localStorage.setItem(k, v))
}

/** Sign out: ends the session on the server and forgets it in this browser. */
async function endSession(): Promise<void> {
  try { await request('/api/v1/auth/logout', { method: 'POST' }) } catch { /* the browser forgets it anyway */ }
  try { clearStorageKeepingOverviewSelection(); sessionStorage.clear() } catch { /* storage unavailable */ }
  document.cookie = 'nifty_csrf=; Path=/; Expires=Thu, 01 Jan 1970 00:00:01 GMT;'
  document.cookie = 'nifty_logged_in=; Path=/; Expires=Thu, 01 Jan 1970 00:00:01 GMT;'
}

function DashboardApp({ user, onSignOut }: { user: AppUser; onSignOut: (reason?: string) => void }) {
  const [page, setPageState] = useState<Page>(() => pageFromPath(window.location.pathname))
  const setPage = useCallback((next: Page) => {
    setPageState(next)
    const path = PAGE_PATHS[next]
    if (window.location.pathname !== path) {
      window.history.pushState({ page: next }, '', path)
      window.scrollTo(0, 0)
    }
  }, [])
  useEffect(() => {
    // An unknown address shows the Overview under its real URL.
    const current = pageFromPath(window.location.pathname)
    if (window.location.pathname !== PAGE_PATHS[current]) window.history.replaceState({ page: current }, '', PAGE_PATHS[current])
    const onPopState = () => setPageState(pageFromPath(window.location.pathname))
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])
  const [health, setHealth] = useState<Health | null>(null)
  const [liveProvider, setLiveProvider] = useState<LiveProviderStatus>({ connected: false, provider: null, status: 'disconnected', message: 'Live market data is not connected.' })
  const [automationStatus, setAutomationStatus] = useState<AutomationStatus | null>(null)
  // Which legs the algo trades (CE / PE checkboxes on the INDEX cards).
  const [legsOn, setLegsOn] = useState<{ CE: boolean; PE: boolean }>({ CE: true, PE: true })
  const legsChangedAtRef = useRef(0)
  // Auto-strike per leg (switch on the STRIKE cards): the strike follows the ATM, in full hundreds.
  const [autoStrike, setAutoStrike] = useState<{ CE: boolean; PE: boolean }>({ CE: false, PE: false })
  const autoChangedAtRef = useRef(0)
  // Stored P&L history (opened from the arrow on the DAILY P&L card).
  const [pnlHistoryOpen, setPnlHistoryOpen] = useState(false)
  const [pnlHistory, setPnlHistory] = useState<PnlHistory | null>(null)
  const pnlHistoryLiveRef = useRef(false)
  const [pnlHistoryLoading, setPnlHistoryLoading] = useState(false)
  const [pnlHistoryError, setPnlHistoryError] = useState('')
  const [pnlOpenDay, setPnlOpenDay] = useState<string | null>(null)
  const [multiBrokers, setMultiBrokers] = useState<MultiBrokerSummary | null>(null)
  const [connectingBroker, setConnectingBroker] = useState<BrokerType | null>(null)
  // Phones / small tablets: the sidebar is a slide-in drawer opened from the topbar menu button.
  const [navOpen, setNavOpen] = useState(false)
  useEffect(() => {
    if (!navOpen) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setNavOpen(false) }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [navOpen])
  const [proxyTest, setProxyTest] = useState<{ ok: boolean; message: string } | null>(null)
  const [proxyTesting, setProxyTesting] = useState(false)
  const [savedProxy, setSavedProxy] = useState<SavedProxy | null>(null)
  const [proxyEditing, setProxyEditing] = useState(false)
  const [proxyForm, setProxyForm] = useState({ proxy_host: '', proxy_port: '', proxy_username: '', proxy_password: '' })
  const [brokerCreds, setBrokerCreds] = useState({ api_key: '', client_code: '', password: '', totp: '', api_secret: '', request_token: '', proxy_host: '', proxy_port: '', proxy_username: '', proxy_password: '' })
  const [portfolio, setPortfolio] = useState<Portfolio | null>(null)
  const liveModeRef = useRef(false)
  const [risk, setRisk] = useState<Risk | null>(null)
  const [selected, setSelected] = useState<Selected | null>(null)
  const [contracts, setContracts] = useState<Contract[]>([])
  const [orders, setOrders] = useState<Order[]>([])
  const sessionIstDateRef = useRef<string>(getTodayDateString())
  const [todayIstDate, setTodayIstDate] = useState<string>(() => getTodayDateString())
  const [orderHistoryDate, setOrderHistoryDate] = useState<string>(() => getTodayDateString())
  const [orderHistoryResult, setOrderHistoryResult] = useState<{ date: string; rows: Order[] } | null>(null)
  const [orderHistoryLoading, setOrderHistoryLoading] = useState(false)
  const [orderHistoryError, setOrderHistoryError] = useState('')
  const [marginHistoryDate, setMarginHistoryDate] = useState<string>(() => getTodayDateString())
  const [marginHistoryResult, setMarginHistoryResult] = useState<{ date: string; rows: Trade[] } | null>(null)
  const [marginHistoryLoading, setMarginHistoryLoading] = useState(false)
  const [marginHistoryError, setMarginHistoryError] = useState('')
  const [toasts, setToasts] = useState<ToastItem[]>([])
  const notifiedPositionIdsRef = useRef<Set<number>>(new Set())
  const seenRiskEventsRef = useRef<Set<string>>(new Set())
  const ordersHydratedRef = useRef(false)
  const notifiedOrderFailuresRef = useRef<Set<string>>(new Set())
  const notifiedEngineErrorsRef = useRef<Set<string>>(new Set())
  const [trades, setTrades] = useState<Trade[]>([])
  const [logs, setLogs] = useState<LogEntry[]>([])
  const [error, setErrorState] = useState('')
  const [notice, setNoticeState] = useState('')

  const dismissToast = useCallback((id: string) => {
    setToasts((prev) => prev.filter((item) => item.id !== id))
  }, [])

  const pushToast = useCallback((message: string, tone: ToastTone = 'info', dedupeKey?: string) => {
    const trimmed = message.trim()
    if (!trimmed) return
    const durationMs = getToastDurationMs(trimmed)
    const id = `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`
    setToasts((prev) => {
      if (dedupeKey && prev.some((item) => item.dedupeKey === dedupeKey)) {
        return prev
      }
      const last = prev[prev.length - 1]
      if (last && last.message === trimmed && last.tone === tone) {
        return prev
      }
      if (
        tone === 'error' &&
        prev.some(
          (item) =>
            item.tone === 'error' &&
            (item.message === trimmed ||
              (item.message.length > 18 && trimmed.includes(item.message)) ||
              (trimmed.length > 18 && item.message.includes(trimmed))),
        )
      ) {
        return prev
      }
      return [...prev.slice(-4), { id, message: trimmed, tone, durationMs, dedupeKey }]
    })
  }, [])

  const setError = useCallback((message: string) => {
    setErrorState(message)
    if (message.trim()) pushToast(message, 'error')
  }, [pushToast])

  const setNotice = useCallback((message: string) => {
    setNoticeState(message)
    if (message.trim()) pushToast(message, 'success')
  }, [pushToast])
  const [loading, setLoading] = useState(true)
  const [form, setForm] = useState({ spot: '', step: '', lot: '', expiry: '' })
  const [capitalForm, setCapitalForm] = useState({ total_capital: '', brokerage_per_order: '', transaction_cost_pct: '' })
  const [riskForm, setRiskForm] = useState({ capital_allocation_pct: '', daily_max_loss: '', square_off_time: '15:15', stop_loss_pct: '10', profit_target_pct: '20' })
  const [saving, setSaving] = useState(false)
  const [feedStatus, setFeedStatus] = useState<FeedStatusData | null>(null)
  const [feedStarting, setFeedStarting] = useState(false)
  const [activeOptionSide, setActiveOptionSide] = useState<'CE' | 'PE'>('CE')
  const [strategySideTab, setStrategySideTab] = useState<'CE' | 'PE'>('CE')
  // CE / PE strike + lots survive refresh, Start Algo and re-login (per user, this browser).
  const overviewSelectionKey = `${OVERVIEW_SELECTION_PREFIX}${user.client_id}`
  const [savedSelection] = useState(() => readOverviewSelection(overviewSelectionKey))
  const [ceStrike, setCeStrike] = useState(savedSelection?.ceStrike ?? '25600')
  const [peStrike, setPeStrike] = useState(savedSelection?.peStrike ?? '25600')
  const [ceLots, setCeLots] = useState(savedSelection?.ceLots ?? 1)
  const [peLots, setPeLots] = useState(savedSelection?.peLots ?? 1)
  useEffect(() => {
    try {
      localStorage.setItem(overviewSelectionKey, JSON.stringify({ ceStrike, peStrike, ceLots, peLots }))
    } catch { /* storage unavailable */ }
  }, [overviewSelectionKey, ceStrike, peStrike, ceLots, peLots])
  const [customCeRate, setCustomCeRate] = useState<string>('')
  const [customPeRate, setCustomPeRate] = useState<string>('')
  const [overviewTab, setOverviewTab] = useState<'order' | 'position' | 'margin'>('order')
  const [expiries, setExpiries] = useState<ExpiryOption[]>(() => getClientMarketExpiries())
  const [selectedExpiry, setSelectedExpiry] = useState<string>('')
  const [confirmDialog, setConfirmDialog] = useState<GlassConfirmOptions | null>(null)

  // Daily Chart Pattern Scanner States
  const [scannerSummary, setScannerSummary] = useState<DailyScannerSummaryData | null>(null)
  const [scannerSignals, setScannerSignals] = useState<DailyScannerSignalItem[]>([])
  const [scannerInstruments, setScannerInstruments] = useState<DailyScannerInstrumentItem[]>([])
  const [scannerSearch, setScannerSearch] = useState('')
  const [scannerSegment, setScannerSegment] = useState<'ALL' | 'NSE_EQ' | 'NSE_FNO' | 'BOTH'>('ALL')
  const [scannerStatusFilter, setScannerStatusFilter] = useState<string>('ALL')
  const [scannerActiveTab, setScannerActiveTab] = useState<'signals' | 'universe'>('signals')
  const [isScanning, setIsScanning] = useState(false)
  const [scanProgress, setScanProgress] = useState<DailyScannerScanJobItem | null>(null)
  const [isSyncingUniverse, setIsSyncingUniverse] = useState(false)

  const refreshScanner = useCallback(async () => {
    try {
      const [sumRes, sigRes, instRes] = await Promise.allSettled([
        request<DailyScannerSummaryData>('/api/v1/daily-scanner/summary'),
        request<DailyScannerSignalItem[]>(`/api/v1/daily-scanner/signals?status_filter=${scannerStatusFilter}&segment=${scannerSegment}&search=${encodeURIComponent(scannerSearch)}&limit=100`),
        request<DailyScannerInstrumentItem[]>(`/api/v1/daily-scanner/instruments?segment=${scannerSegment}&search=${encodeURIComponent(scannerSearch)}&limit=100`),
      ])
      if (sumRes.status === 'fulfilled') setScannerSummary(sumRes.value)
      if (sigRes.status === 'fulfilled') setScannerSignals(sigRes.value)
      if (instRes.status === 'fulfilled') setScannerInstruments(instRes.value)
    } catch {
      // Safe fallback
    }
  }, [scannerStatusFilter, scannerSegment, scannerSearch])

  useEffect(() => {
    if (page === 'daily_scanner') {
      void refreshScanner()
      const iv = setInterval(() => { void refreshScanner() }, 10000)
      return () => clearInterval(iv)
    }
  }, [page, refreshScanner])

  async function handleSyncUniverse() {
    setIsSyncingUniverse(true)
    setError('')
    try {
      const res = await request<{ total_unique_stocks: number; total_equity_stocks: number; total_fno_stocks: number }>('/api/v1/daily-scanner/sync-universe', { method: 'POST' }, 90000)
      setNotice(`Universe synchronized! ${res.total_unique_stocks} unique stocks discovered (EQ: ${res.total_equity_stocks}, F&O: ${res.total_fno_stocks}).`)
      await refreshScanner()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Failed to synchronize universe.')
    } finally {
      setIsSyncingUniverse(false)
    }
  }

  async function handleRunDailyScan() {
    setIsScanning(true)
    setError('')
    try {
      const started = await request<DailyScannerScanJobItem>('/api/v1/daily-scanner/scan', { method: 'POST' }, 90000)
      setScanProgress(started)
      setNotice(started.already_running
        ? 'A daily scan is already running. Showing its progress.'
        : `Daily scan started on ${started.total_eligible_stocks || 'all'} stocks using real Angel One daily candles.`)
      let current = started
      while (current.status === 'RUNNING') {
        await new Promise((resolve) => setTimeout(resolve, 3000))
        const latest = await request<DailyScannerScanJobItem | null>('/api/v1/daily-scanner/scan-status')
        if (!latest || latest.job_id !== started.job_id) break
        current = latest
        setScanProgress(latest)
        void refreshScanner()
      }
      if (current.status === 'FAILED') {
        setError(`Daily scan failed: ${current.error_summary ?? 'Angel One data could not be fetched.'}`)
      } else {
        setNotice(`Scan completed: ${current.scanned_stocks} stocks scanned, ${current.setups_found} valid setups, ${current.signals_generated} signals generated${current.failed_stocks ? `, ${current.failed_stocks} stocks failed to load` : ''}.`)
      }
      await refreshScanner()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Daily scan failed.')
    } finally {
      setIsScanning(false)
      setScanProgress(null)
    }
  }

  const applyPortfolio = useCallback((p: Portfolio | null) => {
    if (!p) return
    setPortfolio(p)
    if (p.open_positions && p.open_positions.length > 0) {
      setOverviewTab('position')
    }
  }, [])

  const applyRisk = useCallback((r: Risk | null) => {
    if (!r) return
    setRisk(r)
    setRiskForm({
      capital_allocation_pct: r.capital_allocation_pct ?? '',
      daily_max_loss: r.daily_max_loss ?? '',
      square_off_time: r.square_off_time.slice(0, 5),
      stop_loss_pct: String(r.stop_loss_pct ?? '10'),
      profit_target_pct: String(r.profit_target_pct ?? '20'),
    })
  }, [])

  const applySelected = useCallback((s: Selected | null) => {
    if (s) {
      setSelected(s)
      if (s.contract.expiry) setSelectedExpiry(s.contract.expiry)
      const side = s.contract.option_type === 'PE' ? 'PE' : 'CE'
      setActiveOptionSide(side)
      const strikeStr = s.contract.strike_price ? String(Math.round(Number(s.contract.strike_price))) : ''
      const lotsNum = s.contract.lot_size ? Math.max(1, Math.round(s.contract.lot_size / 65)) : 1
      if (algoActiveRef.current) return
      if (side === 'PE') {
        if (strikeStr) setPeStrike(strikeStr)
        setPeLots(lotsNum)
      } else {
        if (strikeStr) setCeStrike(strikeStr)
        setCeLots(lotsNum)
      }
    } else {
      setSelected(null)
    }
  }, [])

  // LIVE mode: real Angel One account data only. Never fall back to paper data on failure.
  const loadLiveAccountData = useCallback(async () => {
    const [p, o, t] = await Promise.allSettled([
      request<Portfolio>(portfolioPath(true)),
      request<Order[]>(ordersPath(true, 'limit=100')),
      request<Trade[]>(tradesPath(true, 'limit=100')),
    ])
    if (!liveModeRef.current) return
    if (p.status === 'fulfilled') applyPortfolio(p.value)
    else setPortfolio(null)
    setOrders(o.status === 'fulfilled' ? o.value : [])
    setTrades(t.status === 'fulfilled' ? t.value : [])
    const failed = [p, o, t].find((r) => r.status === 'rejected') as PromiseRejectedResult | undefined
    if (failed) {
      const msg = failed.reason instanceof Error ? failed.reason.message : 'Could not load live broker account data.'
      pushToast(`LIVE account: ${msg}`, 'error', 'live-account-error')
    }
  }, [applyPortfolio, pushToast])

  const refresh = useCallback(async () => {
    setLoading(true)
    setError('')
    try {
      type SnapshotResponse = {
        health: Health
        portfolio: Portfolio
        account: { total_capital: string | null; brokerage_per_order: string | null; transaction_cost_pct: string | null }
        risk: Risk
        selected: Selected | null
        orders: Order[]
        trades: Trade[]
        provider: LiveProviderStatus
        automation: AutomationStatus
        brokers: MultiBrokerSummary
        feed_status: FeedStatusData
        expiries: ExpiryOption[]
      }
      const snap = await request<SnapshotResponse>('/api/v1/dashboard/snapshot')
      setHealth(snap.health)
      setLiveProvider(snap.provider ?? { connected: false, provider: null, status: 'disconnected', message: 'Live market data is not connected.' })
      setAutomationStatus(snap.automation ?? null)
      if (snap.brokers) setMultiBrokers(snap.brokers)
      const isLive = !!snap.brokers?.live_trading_enabled
      liveModeRef.current = isLive
      if (!isLive) applyPortfolio(snap.portfolio)
      if (snap.account) {
        setCapitalForm({ total_capital: snap.account.total_capital ?? '', brokerage_per_order: snap.account.brokerage_per_order ?? '', transaction_cost_pct: snap.account.transaction_cost_pct ?? '' })
      }
      applyRisk(snap.risk)
      applySelected(snap.selected)
      if (Array.isArray(snap.expiries) && snap.expiries.length > 0) {
        setExpiries(snap.expiries)
      }
      if (!isLive) {
        if (Array.isArray(snap.orders)) setOrders(snap.orders)
        if (Array.isArray(snap.trades)) setTrades(snap.trades)
      } else {
        await loadLiveAccountData()
      }
      if (snap.feed_status) setFeedStatus(snap.feed_status)
    } catch (reason) {
      setHealth(null)
      setError(reason instanceof Error ? reason.message : 'API unavailable')
    } finally {
      setLoading(false)
    }
  }, [applyPortfolio, applyRisk, applySelected, loadLiveAccountData])

  const fetchFeedStatus = useCallback((ceS?: string, peS?: string, exp?: string, opts?: { ceLots?: number; peLots?: number; apply?: boolean }) => {
    const params = new URLSearchParams()
    const effCe = ceS ?? ceStrike
    const effPe = peS ?? peStrike
    const effExp = exp ?? (selectedExpiry || expiries[0]?.date || '')
    if (effCe) params.set('ce_strike', effCe)
    if (effPe) params.set('pe_strike', effPe)
    if (effExp) params.set('expiry', effExp)
    params.set('ce_lots', String(opts?.ceLots ?? ceLots))
    params.set('pe_lots', String(opts?.peLots ?? peLots))
    // An explicit user edit also moves a running algo to the new strike/lots; background polls never do.
    if (opts?.apply) params.set('apply_selection', 'true')
    return request<FeedStatusData>(`/api/v1/market-data/angel-one/feed-status?${params.toString()}`)
      .then((st) => {
        setFeedStatus(st)
        return st
      })
      .catch(() => undefined)
  }, [ceStrike, peStrike, selectedExpiry, expiries, ceLots, peLots])

  const syncAfterBrokerChange = useCallback(async () => {
    const [automation, feedSt, provider] = await Promise.allSettled([
      request<AutomationStatus>('/api/v1/strategy/automation/status'),
      fetchFeedStatus(),
      request<LiveProviderStatus>('/api/v1/market-data/provider/status'),
    ])
    if (automation.status === 'fulfilled') setAutomationStatus(automation.value)
    if (feedSt.status === 'fulfilled' && feedSt.value) setFeedStatus(feedSt.value)
    if (provider.status === 'fulfilled') setLiveProvider(provider.value)
  }, [fetchFeedStatus])

  const syncExecutionState = useCallback(async (includeTrades = false) => {
    const automation = request<AutomationStatus>('/api/v1/strategy/automation/status').then(setAutomationStatus)
    if (liveModeRef.current) {
      await Promise.allSettled([automation, loadLiveAccountData()])
      return
    }
    const calls: Promise<unknown>[] = [
      automation,
      request<Portfolio>(portfolioPath(false)).then((p) => { if (!liveModeRef.current) applyPortfolio(p) }),
      request<Order[]>(ordersPath(false, 'limit=100')).then((rows) => { if (!liveModeRef.current) setOrders(rows) }),
    ]
    if (includeTrades) {
      calls.push(request<Trade[]>(tradesPath(false, 'limit=100')).then((rows) => { if (!liveModeRef.current) setTrades(rows) }))
    }
    await Promise.allSettled(calls)
  }, [applyPortfolio, loadLiveAccountData])

  // Switching PAPER <-> LIVE swaps the whole data source: clear the other mode's data and reload.
  const liveTradingEnabled = !!multiBrokers?.live_trading_enabled
  useEffect(() => {
    if (liveModeRef.current === liveTradingEnabled) return
    liveModeRef.current = liveTradingEnabled
    setPortfolio(null)
    setOrders([])
    setTrades([])
    void syncExecutionState(true)
  }, [liveTradingEnabled, syncExecutionState])

  // LIVE account changes outside the algo too (manual broker orders): keep it fresh.
  useEffect(() => {
    if (loading || !liveTradingEnabled) return
    const iv = setInterval(() => { void syncExecutionState(true) }, 5000)
    return () => clearInterval(iv)
  }, [loading, liveTradingEnabled, syncExecutionState])

  const riskEventKey = (ev: SquareOffReport) => `${ev.reason}|${ev.triggered_at}`

  const markRiskEventSeen = useCallback((ev: SquareOffReport) => {
    const key = riskEventKey(ev)
    seenRiskEventsRef.current.add(key)
    try { localStorage.setItem('nifty.lastRiskEvent', key) } catch { /* storage unavailable */ }
  }, [])

  const announceSquareOff = useCallback((ev: SquareOffReport) => {
    markRiskEventSeen(ev)
    const title = ev.reason === 'EMERGENCY_STOP' ? '⚠ EMERGENCY STOP' : '⏰ INTRADAY SQUARE-OFF'
    const tone: ToastTone = ev.failed?.length ? 'error' : (ev.reason === 'EMERGENCY_STOP' ? 'error' : 'success')
    pushToast(`${title} — ${ev.message}`, tone, `risk-${riskEventKey(ev)}`)
  }, [markRiskEventSeen, pushToast])

  // Show the square-off notification produced by the server (emergency stop or square-off time)
  useEffect(() => {
    const ev = automationStatus?.risk_event
    if (!ev) return
    const key = riskEventKey(ev)
    if (seenRiskEventsRef.current.has(key)) return
    let lastSeen: string | null = null
    try { lastSeen = localStorage.getItem('nifty.lastRiskEvent') } catch { lastSeen = null }
    const ageMs = Date.now() - new Date(ev.triggered_at).getTime()
    if (lastSeen === key || ageMs > 30 * 60 * 1000) {
      seenRiskEventsRef.current.add(key)
      return
    }
    announceSquareOff(ev)
    void syncExecutionState(true)
    void request<Risk>('/api/v1/risk/settings').then(applyRisk).catch(() => undefined)
  }, [automationStatus?.risk_event, announceSquareOff, syncExecutionState, applyRisk])

  const toggleEmergencyStop = useCallback(async () => {
    const activating = !risk?.emergency_stop
    setSaving(true); setError(''); setNotice('')
    try {
      const updated = await request<EmergencyStopResult>('/api/v1/risk/emergency-stop', { method: 'PUT', body: JSON.stringify({ active: activating }) })
      applyRisk(updated)
      if (activating && updated.square_off) {
        announceSquareOff(updated.square_off)
      } else if (!activating) {
        setNotice('Emergency stop reset. Start the algo again manually when ready.')
      }
      await syncExecutionState(true)
    } catch (reason) {
      setError(reason instanceof Error ? reason.message : 'Emergency stop request failed')
    } finally {
      setSaving(false)
    }
  }, [risk?.emergency_stop, applyRisk, announceSquareOff, syncExecutionState, setError, setNotice])

  useEffect(() => { void refresh() }, [refresh])

  // CE / PE strike + lots + expiry follow the server: while the algo runs, any device adopts the running
  // selection whenever it changes (Start Algo, or an edit made on another device); otherwise a device with
  // no saved choice adopts it once. Strike and lots stay editable while the algo runs.
  const algoActive = automationStatus?.automation === 'active'
  const algoActiveRef = useRef(false)
  algoActiveRef.current = algoActive
  const adoptedServerSelectionRef = useRef(false)
  const adoptedBindingSigRef = useRef('')
  const selectSeqRef = useRef(0)
  const serverBindings = automationStatus?.dual_bindings
  useEffect(() => {
    const ce = serverBindings?.CE
    const pe = serverBindings?.PE
    if (!ce?.strike || !pe?.strike) return
    const exp = ce.expiry_date || pe.expiry_date
    const sig = `${ce.strike}|${pe.strike}|${ce.lots ?? ''}|${pe.lots ?? ''}|${exp ?? ''}`
    if (algoActive) {
      if (sig === adoptedBindingSigRef.current) return
    } else if (adoptedServerSelectionRef.current || savedSelection) {
      return
    }
    adoptedServerSelectionRef.current = true
    adoptedBindingSigRef.current = sig
    setCeStrike(String(Math.round(Number(ce.strike))))
    setPeStrike(String(Math.round(Number(pe.strike))))
    if (ce.lots) setCeLots(Math.max(1, Number(ce.lots)))
    if (pe.lots) setPeLots(Math.max(1, Number(pe.lots)))
    if (exp) setSelectedExpiry(exp)
  }, [algoActive, serverBindings, savedSelection])

  // While the algo runs, the strike shown is always the one the server trades: if a saved or
  // session selection left the page on another strike (or the server moved it, e.g. auto-strike),
  // follow the server. A strike the user just picked is kept while the server applies it.
  const strikeEditAtRef = useRef(0)
  useEffect(() => {
    if (!algoActive || Date.now() - strikeEditAtRef.current < 6000) return
    const ce = serverBindings?.CE?.strike
    const pe = serverBindings?.PE?.strike
    if (ce) {
      const s = String(Math.round(Number(ce)))
      if (s !== ceStrike) setCeStrike(s)
    }
    if (pe) {
      const s = String(Math.round(Number(pe)))
      if (s !== peStrike) setPeStrike(s)
    }
  }, [algoActive, serverBindings, ceStrike, peStrike])

  // Auto-strike while the algo is paused: the server moves a running algo's strikes itself (and this
  // page adopts them above); a paused algo's strike is this page's selection, so it is moved here.
  const selectContractRef = useRef(handleSelectContractOption)
  selectContractRef.current = handleSelectContractOption
  const spotNow = feedStatus?.nifty_ltp ? Number(feedStatus.nifty_ltp) : null
  const atmNow = spotNow ? Math.round(spotNow / 50) * 50 : null
  useEffect(() => {
    if (algoActive || atmNow == null || !portfolio) return
    for (const side of ['CE', 'PE'] as const) {
      if (!autoStrike[side]) continue
      const cur = Number(side === 'CE' ? ceStrike : peStrike)
      if (!cur) continue
      const target = autoStrikeFor(side, atmNow)
      if (target === cur) continue
      // An open position of the algo keeps its strike.
      if (portfolio.open_positions.some((p) => p.instrument_identifier.endsWith(side) && (!liveTradingEnabled || p.algo_position))) continue
      const next = String(target)
      if (side === 'CE') setCeStrike(next)
      else setPeStrike(next)
      void selectContractRef.current(next, side === 'CE' ? ceLots : peLots, undefined, side)
      setNotice(`Auto-strike: NIFTY ${side} ${cur} moved to ${target} (ATM ${atmNow}).`)
    }
  }, [algoActive, atmNow, ceStrike, peStrike, autoStrike.CE, autoStrike.PE, portfolio, liveTradingEnabled])

  // Sync simultaneous CE & PE live premiums when strikes/expiry change or feed runs
  useEffect(() => {
    if (page !== 'overview' || loading) return
    void fetchFeedStatus()
  }, [page, loading, ceStrike, peStrike, ceLots, peLots, selectedExpiry, fetchFeedStatus])

  // Keep Overview Spot LTP & Option Rates updated when live feed is running
  useEffect(() => {
    if (page !== 'overview' || !feedStatus?.running) return
    const iv = setInterval(() => {
      void fetchFeedStatus()
    }, 3000)
    return () => clearInterval(iv)
  }, [page, feedStatus?.running, fetchFeedStatus])

  // Keep live execution state (CE/PE orders, open positions, SL square-offs) synced when Algo is active
  useEffect(() => {
    if (loading || automationStatus?.automation !== 'active') return
    const iv = setInterval(() => {
      void syncExecutionState(true)
    }, 2000)
    return () => clearInterval(iv)
  }, [loading, automationStatus?.automation, syncExecutionState])

  useEffect(() => {
    if (page !== 'contracts' || !selected) return
    void request<Contract[]>(`/api/v1/options/contracts?snapshot_id=${selected.contract.snapshot_id}`).then(setContracts).catch(() => setContracts([]))
  }, [page, selected])

  useEffect(() => {
    if (page !== 'system') return
    void request<LogEntry[]>('/api/v1/system/logs?limit=200').then(setLogs).catch(() => setLogs([]))
  }, [page, notice])

  useEffect(() => {
    const syncToday = () => {
      const next = getTodayDateString()
      setTodayIstDate((prev) => (prev === next ? prev : next))
      if (next !== sessionIstDateRef.current) {
        void request('/api/v1/auth/logout', { method: 'POST' }).catch(() => undefined)
        onSignOut('Daily session expired at 12:00 AM IST. Please sign in again.')
      }
    }
    const timer = setTimeout(syncToday, msUntilNextIstMidnight())
    const interval = setInterval(syncToday, 30000)
    return () => {
      clearTimeout(timer)
      clearInterval(interval)
    }
  }, [todayIstDate, onSignOut])

  useEffect(() => {
    if (page !== 'orders') return
    let active = true
    setOrderHistoryLoading(true)
    setOrderHistoryError('')
    void request<Order[]>(ordersPath(liveTradingEnabled, `order_date=${encodeURIComponent(orderHistoryDate)}&limit=1000`))
      .then((rows) => {
        if (!active) return
        setOrderHistoryResult({
          date: orderHistoryDate,
          rows: rows.filter((row) => toIstDateKey(row.created_at) === orderHistoryDate),
        })
      })
      .catch((err) => {
        if (!active) return
        setOrderHistoryError(err instanceof Error ? err.message : 'Unable to load orders for this date.')
      })
      .finally(() => {
        if (active) setOrderHistoryLoading(false)
      })
    return () => { active = false }
  }, [page, orderHistoryDate, orders, liveTradingEnabled])

  useEffect(() => {
    if (page !== 'margins') return
    let active = true
    setMarginHistoryLoading(true)
    setMarginHistoryError('')
    void request<Trade[]>(tradesPath(liveTradingEnabled, `trade_date=${encodeURIComponent(marginHistoryDate)}&limit=1000`))
      .then((rows) => {
        if (!active) return
        setMarginHistoryResult({
          date: marginHistoryDate,
          rows: rows.filter(
            (row) =>
              toIstDateKey(row.opened_at) === marginHistoryDate ||
              (row.closed_at ? toIstDateKey(row.closed_at) === marginHistoryDate : false),
          ),
        })
      })
      .catch((err) => {
        if (!active) return
        setMarginHistoryError(err instanceof Error ? err.message : 'Unable to load margin records for this date.')
      })
      .finally(() => {
        if (active) setMarginHistoryLoading(false)
      })
    return () => { active = false }
  }, [page, marginHistoryDate, trades, orders, liveTradingEnabled])

  // The action's own result is shown as soon as the server answers; the follow-up data reload runs
  // in the background so buttons and notices never wait on it.
  useEffect(() => {
    const sides = automationStatus?.enabled_sides
    if (!sides || Date.now() - legsChangedAtRef.current < 4000) return
    setLegsOn((prev) => (prev.CE === sides.CE && prev.PE === sides.PE ? prev : { CE: sides.CE, PE: sides.PE }))
  }, [automationStatus?.enabled_sides?.CE, automationStatus?.enabled_sides?.PE])

  useEffect(() => {
    const auto = automationStatus?.auto_strike
    if (!auto || Date.now() - autoChangedAtRef.current < 4000) return
    setAutoStrike((prev) => (prev.CE === auto.CE && prev.PE === auto.PE ? prev : { CE: auto.CE, PE: auto.PE }))
  }, [automationStatus?.auto_strike?.CE, automationStatus?.auto_strike?.PE])

  async function openPnlHistory() {
    setPnlHistoryOpen(true)
    setPnlHistoryLoading(true)
    setPnlHistoryError('')
    if (pnlHistoryLiveRef.current !== liveTradingEnabled) {
      setPnlHistory(null)
      setPnlOpenDay(null)
      pnlHistoryLiveRef.current = liveTradingEnabled
    }
    try {
      const res = await request<PnlHistory>(liveTradingEnabled ? '/api/v1/live/pnl-history' : '/api/v1/portfolio/pnl-history')
      setPnlHistory(res)
      setPnlOpenDay((cur) => cur ?? res.days[0]?.date ?? null)
    } catch (reason) {
      setPnlHistoryError(reason instanceof Error ? reason.message : 'Could not load P&L history')
    } finally {
      setPnlHistoryLoading(false)
    }
  }

  function toggleAutoStrike(side: 'CE' | 'PE') {
    const next = { ...autoStrike, [side]: !autoStrike[side] }
    const prev = autoStrike
    autoChangedAtRef.current = Date.now()
    setAutoStrike(next)
    setError('')
    void request<{ auto_strike: { CE: boolean; PE: boolean }; message: string }>('/api/v1/strategy/automation/auto-strike', {
      method: 'PUT',
      body: JSON.stringify({ ce_auto_strike: next.CE, pe_auto_strike: next.PE }),
    })
      .then((res) => {
        autoChangedAtRef.current = Date.now()
        setAutoStrike(res.auto_strike)
        setNotice(res.message)
      })
      .catch((reason) => {
        autoChangedAtRef.current = 0
        setAutoStrike(prev)
        setError(reason instanceof Error ? reason.message : 'Could not change auto-strike')
      })
  }

  function toggleLeg(side: 'CE' | 'PE') {
    const next = { ...legsOn, [side]: !legsOn[side] }
    if (!next.CE && !next.PE) {
      setNotice('')
      setError('Select at least one of CE or PE.')
      return
    }
    const prev = legsOn
    legsChangedAtRef.current = Date.now()
    setLegsOn(next)
    setError('')
    void request<{ enabled_sides: { CE: boolean; PE: boolean }; message: string }>('/api/v1/strategy/automation/sides', {
      method: 'PUT',
      body: JSON.stringify({ ce_enabled: next.CE, pe_enabled: next.PE }),
    })
      .then((res) => {
        legsChangedAtRef.current = Date.now()
        setLegsOn(res.enabled_sides)
        setNotice(res.message)
      })
      .catch((reason) => {
        legsChangedAtRef.current = 0
        setLegsOn(prev)
        setError(reason instanceof Error ? reason.message : 'Could not change CE / PE selection')
      })
  }

  async function runAction(action: () => Promise<unknown>, success: string | (() => string), after?: () => Promise<unknown> | void) {
    setSaving(true); setError(''); setNotice('')
    const reload = () => { void Promise.resolve(after ? after() : refresh()).catch(() => undefined) }
    try {
      await action()
      setNotice(typeof success === 'function' ? success() : success)
      reload()
    }
    catch (reason) {
      setError(reason instanceof Error ? reason.message : 'The request could not be completed')
      if (after) reload()
    }
    finally { setSaving(false) }
  }

  async function createMaster(event: FormEvent) {
    event.preventDefault()
    setSaving(true); setError(''); setNotice('')
    try {
      const result = await request<{ snapshot_id: string; contracts: Contract[] }>('/api/v1/options/simulated-master', { method: 'POST', body: JSON.stringify({ reference_spot: form.spot, strike_step: form.step, lot_size: Number(form.lot), expiry: form.expiry }) })
      setContracts(result.contracts); setNotice('Simulated candidates are ready. Review and manually select one.');
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Could not create candidate list') }
    finally { setSaving(false) }
  }

  async function chooseContract(contract: Contract) {
    await runAction(() => request('/api/v1/options/session/contract', { method: 'POST', body: JSON.stringify({ snapshot_id: contract.snapshot_id, instrument_identifier: contract.instrument_identifier }) }), 'ATM CE selected for this session.')
  }

  useEffect(() => {
    if (!selected) return
    const side = selected.contract.option_type === 'PE' ? 'PE' : 'CE'
    setActiveOptionSide(side)
    const strikeStr = selected.contract.strike_price ? String(Math.round(Number(selected.contract.strike_price))) : ''
    const lotsNum = selected.contract.lot_size ? Math.max(1, Math.round(selected.contract.lot_size / 65)) : 1
    if (algoActiveRef.current) return
    if (side === 'PE') {
      if (strikeStr) setPeStrike(strikeStr)
      setPeLots(lotsNum)
    } else {
      if (strikeStr) setCeStrike(strikeStr)
      setCeLots(lotsNum)
    }
    if (selected.contract.expiry) {
      setSelectedExpiry(selected.contract.expiry)
    }
  }, [selected])

  // Strike / lot / expiry edits show at once; the selection save and the engine re-bind run in
  // parallel in the background, and only the latest edit's answer is applied.
  async function handleSelectContractOption(strikeStr: string, lotCount: number, expiryOverride?: string, optionTypeOverride?: 'CE' | 'PE') {
    const seq = ++selectSeqRef.current
    setError('')
    const activeExpiry = expiryOverride || selectedExpiry || (expiries[0]?.date) || new Date().toISOString().split('T')[0]
    const activeOptionType = optionTypeOverride || activeOptionSide
    setNotice(`NIFTY ${strikeStr} ${activeOptionType} (${activeExpiry}) selected.`)
    void fetchFeedStatus(
      activeOptionType === 'CE' ? strikeStr : ceStrike,
      activeOptionType === 'PE' ? strikeStr : peStrike,
      activeExpiry,
      {
        ceLots: activeOptionType === 'CE' ? lotCount : ceLots,
        peLots: activeOptionType === 'PE' ? lotCount : peLots,
        apply: true,
      },
    )
    try {
      const chosen = await request<Selected>('/api/v1/options/session/select-quick', {
        method: 'POST',
        body: JSON.stringify({
          reference_spot: strikeStr,
          strike_step: '50',
          lot_size: lotCount * 65,
          expiry: activeExpiry,
          option_type: activeOptionType,
        }),
      })
      if (seq === selectSeqRef.current) applySelected(chosen)
    } catch (err) {
      if (seq === selectSeqRef.current) {
        setNotice('')
        setError(err instanceof Error ? err.message : 'Failed to select contract')
      }
    }
  }

  async function saveCapital(event: FormEvent) {
    event.preventDefault()
    await runAction(async () => {
      const body = { total_capital: capitalForm.total_capital, brokerage_per_order: capitalForm.brokerage_per_order || null, transaction_cost_pct: capitalForm.transaction_cost_pct || null }
      const saved = await request<{ total_capital: string | null; brokerage_per_order: string | null; transaction_cost_pct: string | null }>('/api/v1/portfolio/account', { method: 'PUT', body: JSON.stringify(body) })
      setCapitalForm({ total_capital: saved.total_capital ?? '', brokerage_per_order: saved.brokerage_per_order ?? '', transaction_cost_pct: saved.transaction_cost_pct ?? '' })
    }, 'Portfolio settings saved.', () => syncExecutionState(false))
  }

  async function saveRisk(event?: FormEvent) {
    if (event) event.preventDefault()
    await runAction(async () => {
      const updated = await request<Risk>('/api/v1/risk/settings', {
        method: 'PUT',
        body: JSON.stringify({
          capital_allocation_pct: riskForm.capital_allocation_pct || null,
          daily_max_loss: riskForm.daily_max_loss || null,
          square_off_time: riskForm.square_off_time,
          stop_loss_pct: Number(riskForm.stop_loss_pct) || 10,
          profit_target_pct: Number(riskForm.profit_target_pct) || 20,
        })
      })
      applyRisk(updated)
    }, 'Risk settings saved.', () => undefined)
  }

  async function handleConnectBroker(event: FormEvent) {
    event.preventDefault()
    if (!connectingBroker) return
    await runAction(async () => {
      const res = await request<{ summary?: MultiBrokerSummary }>(`/api/v1/brokers/${connectingBroker}/connect`, {
        method: 'POST',
        body: JSON.stringify(brokerCreds),
      })
      if (res.summary) setMultiBrokers(res.summary)
      setConnectingBroker(null)
      setBrokerCreds({ api_key: '', client_code: '', password: '', totp: '', api_secret: '', request_token: '', proxy_host: '', proxy_port: '', proxy_username: '', proxy_password: '' })
    }, `Connected to ${connectingBroker.replace('_', ' ')} successfully.`, () => {
      void syncAfterBrokerChange()
    })
  }

  const loadSavedProxy = useCallback(async () => {
    try {
      setSavedProxy(await request<SavedProxy>('/api/v1/brokers/proxy'))
    } catch {
      // keep the last known value; the section shows a retry through Edit
    }
  }, [])

  useEffect(() => {
    if (page === 'brokers') void loadSavedProxy()
  }, [page, loadSavedProxy])

  function startProxyEdit() {
    setProxyTest(null)
    setProxyForm({
      proxy_host: savedProxy?.host ?? '',
      proxy_port: savedProxy?.port != null ? String(savedProxy.port) : '',
      proxy_username: savedProxy?.username ?? '',
      proxy_password: '',
    })
    setProxyEditing(true)
  }

  async function handleSaveProxy(event: FormEvent) {
    event.preventDefault()
    await runAction(async () => {
      const res = await request<SavedProxy>('/api/v1/brokers/proxy', { method: 'PUT', body: JSON.stringify(proxyForm) }, 15000)
      setSavedProxy(res)
      setProxyEditing(false)
    }, 'Static IP Proxy saved.', () => {
      void syncAfterBrokerChange()
    })
  }

  async function handleRemoveProxy() {
    if (!window.confirm('Remove the saved Static IP Proxy? Broker calls will go direct (live orders need the registered IP).')) return
    await runAction(async () => {
      const res = await request<SavedProxy>('/api/v1/brokers/proxy', { method: 'DELETE' })
      setSavedProxy(res)
      setProxyEditing(false)
      setProxyTest(null)
    }, 'Static IP Proxy removed.', () => {
      void syncAfterBrokerChange()
    })
  }

  async function handleTestProxy(useSaved = false) {
    setProxyTesting(true)
    setProxyTest(null)
    try {
      const res = await request<{ ok: boolean; message: string }>('/api/v1/brokers/angel_one/proxy-test', {
        method: 'POST',
        body: JSON.stringify(useSaved ? {} : proxyForm),
      }, 15000)
      setProxyTest({ ok: res.ok, message: res.message })
    } catch (err) {
      setProxyTest({ ok: false, message: err instanceof Error ? err.message : 'Proxy test failed.' })
    } finally {
      setProxyTesting(false)
    }
  }

  // The server refuses to leave LIVE (409) while the algo holds a real position. Show that reason and
  // let the user go ahead only after a second, explicit yes.
  function confirmLeavingLive(reason: string, confirmLabel: string, onConfirm: () => void) {
    setConfirmDialog({
      eyebrow: 'REAL POSITION OPEN',
      title: 'Position will have NO stop loss',
      message: `${reason} If you continue anyway, you must close the position yourself in the Angel One app.`,
      confirmLabel,
      tone: 'danger',
      onConfirm,
    })
  }

  async function disconnectBroker(b: BrokerType, force = false) {
    let refused = ''
    await runAction(async () => {
      try {
        const res = await request<{ summary?: MultiBrokerSummary }>(`/api/v1/brokers/${b}/disconnect${force ? '?force=true' : ''}`, { method: 'POST' })
        if (res.summary) setMultiBrokers(res.summary)
      } catch (err) {
        if (!force && err instanceof ApiError && err.statusCode === 409) refused = err.message
        throw err
      }
    }, `Disconnected ${b.replace('_', ' ')}.`, () => {
      void syncAfterBrokerChange()
    })
    if (refused) confirmLeavingLive(refused, 'Disconnect anyway', () => { void disconnectBroker(b, true) })
  }

  function handleDisconnectBroker(b: BrokerType) {
    if (!liveTradingEnabled || b !== multiBrokers?.selected_broker) {
      void disconnectBroker(b)
      return
    }
    setConfirmDialog({
      eyebrow: 'LIVE MODE IS ON',
      title: 'Disconnect the live broker?',
      message: 'Live trading stops and switches back to PAPER. Orders waiting at the exchange are cancelled.',
      confirmLabel: 'Disconnect',
      tone: 'danger',
      onConfirm: () => { void disconnectBroker(b) },
    })
  }

  async function handleTestBroker(b: BrokerType) {
    await runAction(async () => {
      const res = await request<{ status: string; message?: string }>(`/api/v1/brokers/${b}/test-connection`, { method: 'POST' })
      if (res.status !== 'OK') throw new Error(res.message ?? 'The broker connection does not work.')
    }, `Connection handshake verified for ${b.replace('_', ' ')}.`, () => undefined)
  }

  async function handleSetActiveBroker(b: BrokerType) {
    await runAction(async () => {
      const res = await request<{ summary?: MultiBrokerSummary }>('/api/v1/brokers/active', { method: 'PUT', body: JSON.stringify({ broker: b }) })
      if (res.summary) setMultiBrokers(res.summary)
    }, `Active execution broker set to ${b.replace('_', ' ')}.`, () => undefined)
  }

  async function handleToggleLiveMode(enable: boolean) {
    if (enable) {
      setConfirmDialog({
        eyebrow: 'LIVE TRADING EXECUTION',
        title: 'Enable Real-Money Live Trading?',
        message: 'CAUTION: Enabling LIVE mode allows the algorithm to place REAL orders using real funds on the selected broker. Proceed?',
        confirmLabel: 'Enable Live Mode',
        tone: 'danger',
        onConfirm: () => {
          void runAction(async () => {
            const res = await request<{ summary?: MultiBrokerSummary }>('/api/v1/brokers/live/enable', { method: 'PUT', body: JSON.stringify({ confirmation: true }) })
            if (res.summary) setMultiBrokers(res.summary)
          }, 'Live trading enabled.', () => syncAfterBrokerChange())
        },
      })
    } else {
      setConfirmDialog({
        eyebrow: 'LIVE MODE IS ON',
        title: 'Switch to PAPER?',
        message: 'The algo stops sending real orders. Orders waiting at the exchange are cancelled.',
        confirmLabel: 'Switch to PAPER',
        tone: 'danger',
        onConfirm: () => { void switchToPaper() },
      })
    }
  }

  async function switchToPaper(force = false) {
    let refused = ''
    await runAction(async () => {
      try {
        const res = await request<{ summary?: MultiBrokerSummary }>(`/api/v1/brokers/live/disable?include_summary=true${force ? '&force=true' : ''}`, { method: 'PUT' })
        if (res.summary) setMultiBrokers(res.summary)
      } catch (err) {
        if (!force && err instanceof ApiError && err.statusCode === 409) refused = err.message
        throw err
      }
    }, 'Reverted to safe PAPER mode.', () => syncAfterBrokerChange())
    if (refused) confirmLeavingLive(refused, 'Switch to PAPER anyway', () => { void switchToPaper(true) })
  }

  function renderLiveExit(symbol: string, quantity: number) {
    return (
      <button
        type="button"
        className="danger-button"
        style={{ padding: '4px 10px', fontSize: '11px', borderRadius: '4px', marginLeft: 'auto' }}
        disabled={saving}
        onClick={() => setConfirmDialog({
          eyebrow: 'REAL POSITION',
          title: 'Sell now at market price?',
          message: `${quantity} qty of ${symbol} will be sold with a real order. The algo keeps running.`,
          confirmLabel: 'Square Off Position',
          tone: 'danger',
          onConfirm: () => {
            let done = ''
            void runAction(async () => {
              const res = await request<{ message: string }>(`/api/v1/live/positions/exit?instrument_identifier=${encodeURIComponent(symbol)}`, { method: 'POST' })
              done = res.message
            }, () => done, () => syncExecutionState(true))
          },
        })}
      >
        Square Off Position
      </button>
    )
  }

  function runTestBuy() {
    const send = (confirmLive: boolean) => runAction(async () => {
      await request('/api/v1/strategy/three-candle/simulate-entry', { method: 'POST', body: JSON.stringify({ side: 'CE', ce_strike: Number(ceStrike) || undefined, pe_strike: Number(peStrike) || undefined, expiry: selectedExpiry || expiries[0]?.date || undefined, ...(confirmLive ? { confirm_live: true } : {}) }) })
      setOverviewTab('position')
    }, confirmLive ? 'REAL BUY order sent to Angel One. Check the Order tab for its result.' : 'Test BUY filled with virtual money.', () => syncExecutionState(false))
    if (!liveTradingEnabled) {
      void send(false)
      return
    }
    setConfirmDialog({
      eyebrow: 'LIVE MODE IS ON',
      title: 'Send a REAL buy order?',
      message: `TEST BUY buys ${ceLots} lot(s) of NIFTY ${ceStrike} CE with real money in your demat account.`,
      confirmLabel: 'Buy with real money',
      tone: 'danger',
      onConfirm: () => { void send(true) },
    })
  }

  async function handleStartLiveFeed() {
    setFeedStarting(true)
    setError('')
    try {
      const res = await request<{ success: boolean; already_running?: boolean; message?: string; error?: string }>(
        '/api/v1/market-data/angel-one/start-feed', { method: 'POST' }
      )
      if (res.success) {
        setNotice(res.message ?? 'Angel One live feed started. Receiving NIFTY ticks.')
        // Poll feed status after a moment to update LTP
        setTimeout(() => {
          void fetchFeedStatus()
        }, 3000)
      } else {
        setError(res.error ?? 'Failed to start Angel One feed.')
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to start live feed')
    } finally {
      setFeedStarting(false)
    }
  }

  async function handleStopLiveFeed() {
    setError('')
    try {
      await request('/api/v1/market-data/angel-one/stop-feed', { method: 'POST' })
      setFeedStatus(prev => prev ? { ...prev, running: false, connected: false } : null)
      setNotice('Live feed stopped.')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to stop live feed')
    }
  }

  const todayOverviewOrders = orders.filter((row) => toIstDateKey(row.created_at) === todayIstDate)

  useEffect(() => {
    const openList = portfolio?.open_positions ?? []
    const currentIds = new Set(openList.map((pos) => pos.id))
    for (const prevId of Array.from(notifiedPositionIdsRef.current)) {
      if (!currentIds.has(prevId)) {
        notifiedPositionIdsRef.current.delete(prevId)
      }
    }
    for (const pos of openList) {
      if (notifiedPositionIdsRef.current.has(pos.id)) continue
      notifiedPositionIdsRef.current.add(pos.id)
      pushToast(
        `Square off position available (${pos.instrument_identifier}) — check Position tab to view it.`,
        'info',
        `open-position-${pos.id}`,
      )
    }
  }, [portfolio?.open_positions, pushToast])

  useEffect(() => {
    if (loading) return
    if (!ordersHydratedRef.current) {
      ordersHydratedRef.current = true
      for (const ord of orders) {
        if (ord.status === 'REJECTED' || ord.status === 'CANCELLED') {
          notifiedOrderFailuresRef.current.add(`${ord.order_id}:${ord.status}`)
        }
      }
      return
    }

    for (const ord of orders) {
      if (ord.status !== 'REJECTED' && ord.status !== 'CANCELLED') continue
      const key = `${ord.order_id}:${ord.status}`
      if (notifiedOrderFailuresRef.current.has(key)) continue
      notifiedOrderFailuresRef.current.add(key)

      const reason = ord.rejection_reason?.trim()
      if (ord.algo_order) {
        // The algo cancels its own waiting orders all the time (target before a stop loss, expired
        // setup); a BUY it missed is reported by the strategy message below.
        if (ord.status === 'CANCELLED') continue
        // The strategy message already told this very reason.
        if (reason && Array.from(notifiedEngineErrorsRef.current).some((m) => m.includes(reason))) continue
      }
      if (ord.status === 'CANCELLED') {
        pushToast(
          `Order cancelled (${ord.side} ${ord.instrument_identifier})${reason ? ` — ${reason}` : '.'}`,
          'error',
          `ord-fail-${key}`,
        )
      } else if (reason && /insufficient|capital|funds|exceeds available/i.test(reason)) {
        pushToast(
          `Order invalid (Insufficient available capital) — ${ord.side} ${ord.instrument_identifier}: ${reason}`,
          'error',
          `ord-fail-${key}`,
        )
      } else {
        pushToast(
          `Order rejected — ${ord.side} ${ord.instrument_identifier}: ${reason || 'Rejected by execution / risk rules.'}`,
          'error',
          `ord-fail-${key}`,
        )
      }
    }
  }, [orders, loading, pushToast])

  useEffect(() => {
    const candidates = [
      automationStatus?.ce_setup?.status_message,
      automationStatus?.pe_setup?.status_message,
      automationStatus?.three_candle_setup?.status_message,
      ...(automationStatus?.order_messages ?? []),
    ]
    for (const rawMsg of candidates) {
      if (!rawMsg) continue
      const msg = rawMsg.trim()
      if (!/(rejected|blocked|not filled at|LIVE orders are handled|invalid\s*\(|live order failed|live .* unavailable|insufficient available capital)/i.test(msg)) {
        continue
      }
      if (notifiedEngineErrorsRef.current.has(msg)) continue
      notifiedEngineErrorsRef.current.add(msg)
      // One refused order, one message: the order list already reported this reason.
      if (liveModeRef.current && orders.some((o) => o.algo_order && o.status === 'REJECTED' && o.rejection_reason?.trim()
        && msg.includes(o.rejection_reason.trim()) && notifiedOrderFailuresRef.current.has(`${o.order_id}:${o.status}`))) continue
      pushToast(msg, 'error', `engine-err-${msg}`)
    }
  }, [automationStatus, orders, pushToast])

  const strategyOpen = !!automationStatus?.strategy_open
  const unlockStrategy = async (pin: string) => {
    await request(STRATEGY_URL, { method: 'POST', body: JSON.stringify({ pin }) })
    await syncExecutionState(false)
  }
  const lockStrategy = useCallback(async () => {
    setAutomationStatus((prev) => prev && {
      ...prev, strategy_open: false, ce_setup: undefined, pe_setup: undefined, three_candle_setup: undefined, setup_state: undefined, status_message: undefined,
    })
    try { await request(STRATEGY_URL, { method: 'DELETE' }) } catch { /* the server closes it by itself */ }
    await syncExecutionState(false)
  }, [syncExecutionState])
  useEffect(() => {
    if (!strategyOpen) return
    let touched = Date.now()
    let kept = Date.now()
    const touch = () => { touched = Date.now() }
    const events = ['pointerdown', 'pointermove', 'keydown', 'scroll', 'touchstart'] as const
    events.forEach((name) => window.addEventListener(name, touch, { passive: true, capture: true }))
    const iv = setInterval(() => {
      if (Date.now() - touched > STRATEGY_IDLE_MS) { void lockStrategy(); return }
      if (Date.now() - kept < STRATEGY_KEEP_MS) return
      kept = Date.now()
      request<{ open: boolean }>(`${STRATEGY_URL}/keep`, { method: 'POST' })
        .then((res) => { if (!res.open) void lockStrategy() })
        .catch(() => undefined)
    }, 5000)
    return () => {
      clearInterval(iv)
      events.forEach((name) => window.removeEventListener(name, touch, { capture: true }))
    }
  }, [strategyOpen, lockStrategy])

  // LIVE notices of the server (target not placed, position closed in the Angel One app, ...), once each.
  const seenLiveNoticesRef = useRef(new Set<string>())
  useEffect(() => {
    for (const n of automationStatus?.live_notices ?? []) {
      if (seenLiveNoticesRef.current.has(n.id)) continue
      seenLiveNoticesRef.current.add(n.id)
      if (Date.now() - new Date(n.at).getTime() > 5 * 60 * 1000) continue
      pushToast(n.message, n.tone, `live-notice-${n.id}`)
    }
  }, [automationStatus?.live_notices, pushToast])

  const nav: Array<[Page, string]> = [
    ['overview', 'Overview'],
    ['daily_scanner', 'Daily Scanner'],
    ['brokers', 'Multi-Broker'],
    ['strategy', 'Strategy'],
    ['system', 'System & logs'],
  ]

  const pageIntro = (p: Page): string => {
    switch (p) {
      case 'overview': return liveTradingEnabled ? 'Real money: orders go to your Angel One account.' : 'Practice mode: virtual money, live prices.'
      case 'daily_scanner': return 'Daily three-candle setups across NSE stocks. Signals only, no orders.'
      case 'brokers': return 'Connect a broker and choose where orders go.'
      case 'strategy': return 'What the algo sees on each leg right now.'
      case 'system': return 'Connections, safeguards and everything the system did.'
      case 'orders': return 'Every order of the chosen day.'
      case 'margins': return 'Margin used and released by each trade.'
      case 'trades': return 'Completed trades with charges and net result.'
      case 'positions': return liveTradingEnabled ? 'What is open in your demat account.' : 'What is open in your practice account.'
      default: return liveTradingEnabled ? 'Your live trading workspace.' : 'Your practice trading workspace.'
    }
  }

  const pageTitle = (p: Page): string => {
    switch (p) {
      case 'overview': return 'Trading overview'
      case 'contracts': return 'ATM CE selection'
      case 'positions': return 'Positions'
      case 'orders': return 'Order history'
      case 'margins': return 'Margin history'
      case 'trades': return 'Trade history'
      case 'daily_scanner': return 'Daily Pattern Scanner'
      case 'brokers': return 'Multi-Broker'
      case 'strategy': return 'Strategy'
      case 'system': return 'System & logs'
      default: return 'Overview'
    }
  }

  return <div className={`app-shell ${liveTradingEnabled ? 'mode-live' : 'mode-paper'}`}>
    <aside className={`sidebar ${navOpen ? 'nav-open' : ''}`}>
      <div className="brand"><img className="brand-mark brand-logo" src="/logo-192.png" alt="NIFTY System Desk logo" width={34} height={34} /><span>NIFTY<span className="brand-sub">SYSTEM DESK</span></span><button type="button" className="nav-close" aria-label="Close menu" onClick={() => setNavOpen(false)}>×</button></div>
      <div className="session-label">MULTI-BROKER TRADING · INDIA</div>
      <nav aria-label="Dashboard pages">{nav.map(([key, label]) => <button key={key} title={label} aria-label={key === 'strategy' && !strategyOpen ? `${label} (locked)` : label} aria-current={page === key ? 'page' : undefined} className={`nav-item ${page === key ? 'active' : ''}`} onClick={() => { setPage(key); setError(''); setNotice(''); setNavOpen(false) }}><NavIcon name={key} />{label}{key === 'strategy' && !strategyOpen && <svg className="nav-lock" viewBox="0 0 24 24" aria-hidden="true"><path d="M6 10.5h12v9H6zM8.5 10.5V8a3.5 3.5 0 0 1 7 0v2.5" /></svg>}</button>)}</nav>
      <ThemeSwitch />
      <div className="side-bottom">
        <div style={{ display: 'flex', alignItems: 'center', gap: '6px', marginBottom: '3px' }}>
          <span className={`tiny-dot ${health?.status === 'ok' ? 'on' : ''}`} />
          <span style={{ fontSize: '11px', fontWeight: 600 }}>API {health?.status === 'ok' ? 'CONNECTED' : 'CHECKING'}</span>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: '6px', color: feedStatus?.connected ? 'var(--up-ink)' : 'var(--warn-ink)', fontSize: '11px' }}>
          <span className={`tiny-dot ${feedStatus?.connected ? 'on' : ''}`} style={{ width: '6px', height: '6px' }} />
          <span>{feedStatus?.connected ? 'LIVE FEED ACTIVE' : feedStatus?.running ? 'CONNECTING…' : 'SMART FEED READY'}</span>
        </div>
        <small style={{ color: 'var(--text-muted)', display: 'block', marginTop: '3px' }}>{multiBrokers?.live_trading_enabled ? 'LIVE ORDERS ARMED' : 'Paper mode active'}</small>
      </div>
    </aside>
    {navOpen && <div className="nav-backdrop" role="presentation" onClick={() => setNavOpen(false)} />}
    <main className="main-area">
      <header className="topbar"><div className="topbar-title"><button type="button" className="nav-toggle" aria-label="Open menu" aria-expanded={navOpen} onClick={() => setNavOpen(true)}><span /><span /><span /></button><span className="crumb">WORKSPACE /</span> {pageTitle(page)}</div><div className="top-actions"><span className="account-label">{user.full_name} · {user.client_id}</span><div className={`mode-switch-control ${multiBrokers?.live_trading_enabled ? 'is-live' : 'is-paper'}`}><div className="mode-toggle-group"><button type="button" className={`mode-toggle-btn ${!multiBrokers?.live_trading_enabled ? 'active-paper' : ''}`} onClick={() => { if (multiBrokers?.live_trading_enabled) void handleToggleLiveMode(false) }} title="Switch to safe Paper Trading mode"><i className="mode-indicator" /> PAPER</button><div className="mode-toggle-track" onClick={() => void handleToggleLiveMode(!multiBrokers?.live_trading_enabled)} title={multiBrokers?.live_trading_enabled ? 'Click to switch to safe Paper Mode' : 'Click to switch to Live Mode'} role="switch" aria-checked={Boolean(multiBrokers?.live_trading_enabled)} tabIndex={0} onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); void handleToggleLiveMode(!multiBrokers?.live_trading_enabled) } }}><div className={`mode-toggle-thumb ${multiBrokers?.live_trading_enabled ? 'thumb-live' : 'thumb-paper'}`} /></div><button type="button" className={`mode-toggle-btn ${multiBrokers?.live_trading_enabled ? 'active-live' : ''}`} onClick={() => { if (!multiBrokers?.live_trading_enabled) void handleToggleLiveMode(true) }} title="Switch to Live Real Money Trading"><i className="mode-indicator" /> LIVE</button></div><span className="route-tag">ROUTE: {(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</span></div><button className="icon-button" onClick={() => void refresh()} aria-label="Refresh dashboard" title="Refresh">↻</button><button className="signout-button" onClick={() => void endSession().then(() => onSignOut())}>Sign out</button><span className="date-label">{new Date().toLocaleDateString('en-IN', { weekday: 'short', day: '2-digit', month: 'short', year: 'numeric' })}</span></div></header>
      <section className="content">
        {liveTradingEnabled && (automationStatus?.live_problems ?? []).map((p) => (
          <div key={p.kind} role="alert" className="notice-strip" style={{ borderLeftColor: 'var(--down-ink)', color: 'var(--down-ink)', marginBottom: '12px' }}>
            <strong>STOP LOSS AT RISK</strong> since {dateTime(p.since)}: {p.message}
          </div>
        ))}
        <div className="page-heading"><div><h1>{pageTitle(page)}</h1><p className="subheading">{pageIntro(page)}</p></div><div className="algo-state"><span className={`state-indicator ${automationStatus?.automation === 'active' ? 'active' : ''}`} /><span style={{ fontWeight: 600, color: automationStatus?.automation === 'active' ? 'var(--up-ink)' : 'var(--warn-ink)' }}>{automationStatus?.automation === 'active' ? 'ALGO ACTIVE' : 'ALGO STOPPED'}</span>{automationStatus?.automation === 'active' ? (<div style={{ display: 'flex', gap: '12px', alignItems: 'center' }}><button type="button" className="pause-algo-round" aria-label="Pause Algo" disabled={saving} onClick={() => { setAutomationStatus((prev) => (prev ? { ...prev, automation: 'stopped' } : prev)); void runAction(() => request('/api/v1/strategy/automation/stop', { method: 'POST' }), 'Algo paused.', () => syncExecutionState(false)) }} title="Pause Algo · Pause automated strategy execution"><span className="pause-algo-face"><svg className="pause-algo-icon" viewBox="0 0 24 24" aria-hidden="true"><path d="M8.5 5v14" /><path d="M15.5 5v14" /></svg><span>PAUSE</span></span></button><button type="button" className={`emergency-stop-round ${risk?.emergency_stop ? 'is-active' : ''}`} disabled={saving} onClick={() => void toggleEmergencyStop()} title={risk?.emergency_stop ? 'Reset Emergency' : 'Emergency Stop'} aria-label={risk?.emergency_stop ? 'Reset Emergency' : 'Emergency Stop'}><span>{risk?.emergency_stop ? 'RESET' : 'STOP'}</span></button></div>) : (<div style={{ display: 'flex', gap: '12px', alignItems: 'center' }}><button className="start-algo-round" aria-label="Start Algo" disabled={!automationStatus?.start_enabled || saving} onClick={() => { setAutomationStatus((prev) => (prev ? { ...prev, automation: 'active' } : prev)); void runAction(async () => { await request('/api/v1/strategy/automation/start', { method: 'POST', body: JSON.stringify({ ce_strike: Number(ceStrike) || undefined, pe_strike: Number(peStrike) || undefined, expiry: selectedExpiry || expiries[0]?.date || undefined, ce_lots: ceLots, pe_lots: peLots, ce_enabled: legsOn.CE, pe_enabled: legsOn.PE }) }); setAutomationStatus((prev) => (prev ? { ...prev, automation: 'active' } : prev)) }, legsOn.CE && legsOn.PE ? 'Dual Algo started! Monitoring NIFTY CE & PE live ticks.' : `Algo started! Monitoring only NIFTY ${legsOn.CE ? 'CE' : 'PE'} live ticks.`, () => syncExecutionState(false)) }} title={automationStatus?.reason ?? 'Checking automation readiness'}><span className="start-algo-face"><svg className="start-algo-power" viewBox="0 0 24 24" aria-hidden="true"><path d="M7.05 6.4a7.5 7.5 0 1 0 9.9 0" /><path d="M12 2.8v8.4" /></svg><span>START</span></span></button><button type="button" className="test-buy-round" aria-label="Test Breakout BUY" disabled={saving} onClick={runTestBuy} title="Test Breakout BUY · Execute strategy buy entry on selected strike price"><span className="test-buy-face"><svg className="test-buy-bolt" viewBox="0 0 24 24" aria-hidden="true"><path d="M13.2 2 4.8 13.4h6l-1.4 8.6 9.8-12.6h-6.2L13.2 2Z" /></svg><span>TEST BUY</span></span></button><button type="button" className={`emergency-stop-round ${risk?.emergency_stop ? 'is-active' : ''}`} disabled={saving} onClick={() => void toggleEmergencyStop()} title={risk?.emergency_stop ? 'Reset Emergency' : 'Emergency Stop'} aria-label={risk?.emergency_stop ? 'Reset Emergency' : 'Emergency Stop'}><span>{risk?.emergency_stop ? 'RESET' : 'STOP'}</span></button></div>)}<small>{automationStatus?.reason ?? 'Checking automation readiness'}</small></div></div>
        {page === 'overview' && <>
          <GlassFormModal
            open={pnlHistoryOpen}
            eyebrow={liveTradingEnabled ? 'LIVE P&L HISTORY · CHARGES ESTIMATED' : 'PAPER P&L HISTORY'}
            title="All stored P&L"
            onClose={() => setPnlHistoryOpen(false)}
            className="pnl-history-modal"
          >
            {pnlHistoryLoading && !pnlHistory ? (
              <p className="pnl-history-note">Loading P&amp;L history…</p>
            ) : pnlHistoryError ? (
              <p className="pnl-history-note is-error">{pnlHistoryError}</p>
            ) : !pnlHistory || pnlHistory.days.length === 0 ? (
              <p className="pnl-history-note">No closed trades yet. P&amp;L is stored here after a position is closed.</p>
            ) : (
              <div className="pnl-history">
                <div className="pnl-history-summary">
                  <div><span>Total net P&amp;L</span><strong className={Number(pnlHistory.totals.net) >= 0 ? 'positive' : 'negative'}>{money(pnlHistory.totals.net)}</strong></div>
                  <div><span>Gross</span><strong>{money(pnlHistory.totals.gross)}</strong></div>
                  <div><span>Costs</span><strong>{money(pnlHistory.totals.costs)}</strong></div>
                  <div><span>Trades</span><strong>{pnlHistory.totals.trades}</strong></div>
                  <div><span>Wins · Losses</span><strong>{pnlHistory.totals.wins} · {pnlHistory.totals.losses}</strong></div>
                  <div><span>Days</span><strong>{pnlHistory.days.length}</strong></div>
                </div>
                {liveTradingEnabled && <p className="pnl-history-note">These are your real demat trades. Charges are estimated; the exact amount is in the Angel One contract note. Trades from before this history was added are not listed.</p>}
                {pnlHistory.today_reset && <p className="pnl-history-note">Today’s Overview Daily P&amp;L was reset (baseline {money(pnlHistory.today_reset.baseline)}); the stored trade figures below are unchanged.</p>}
                <div className="pnl-history-table-wrap">
                  <table className="pnl-history-table">
                    <thead>
                      <tr><th>Date</th><th>Trades</th><th>W · L</th><th>Gross</th><th>Costs</th><th>Net P&amp;L</th></tr>
                    </thead>
                    <tbody>
                      {pnlHistory.days.map((d) => {
                        const isOpen = pnlOpenDay === d.date
                        return (
                          <Fragment key={d.date}>
                            <tr className={`pnl-day-row ${isOpen ? 'is-open' : ''}`} onClick={() => setPnlOpenDay(isOpen ? null : d.date)}>
                              <td><span className="pnl-caret">{isOpen ? '▾' : '▸'}</span>{new Date(`${d.date}T00:00:00`).toLocaleDateString('en-IN', { weekday: 'short', day: '2-digit', month: 'short', year: 'numeric' })}</td>
                              <td>{d.trades}</td>
                              <td>{d.wins} · {d.losses}</td>
                              <td>{money(d.gross)}</td>
                              <td>{money(d.costs)}</td>
                              <td className={Number(d.net) >= 0 ? 'positive' : 'negative'}>{money(d.net)}</td>
                            </tr>
                            {isOpen && d.items.map((t) => (
                              <tr className="pnl-trade-row" key={t.id}>
                                <td colSpan={2}>
                                  <span className="mono">{t.instrument}</span>
                                  <small>{t.opened_at ? new Date(t.opened_at).toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit' }) : '—'} → {new Date(t.closed_at).toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit' })}{t.exit_reason ? ` · ${t.exit_reason.replace(/_/g, ' ')}` : ''}</small>
                                </td>
                                <td>{t.quantity} qty</td>
                                <td>{money(t.entry_price)} → {money(t.exit_price)}</td>
                                <td>{money(t.costs)}</td>
                                <td className={Number(t.net) >= 0 ? 'positive' : 'negative'}>{money(t.net)}</td>
                              </tr>
                            ))}
                          </Fragment>
                        )
                      })}
                    </tbody>
                  </table>
                </div>
              </div>
            )}
          </GlassFormModal>
          <section className="metric-grid overview-bento">
            <Metric label="DAILY P&L" extra={liveTradingEnabled ? <PnlSplit gross={portfolio?.daily_gross_pnl} net={portfolio?.daily_pnl} /> : undefined} onOpen={() => void openPnlHistory()} openLabel="Show all stored P&L" value={money(portfolio?.daily_pnl ?? null)} detail={liveTradingEnabled ? (portfolio ? `Net · gross ${money(portfolio.daily_gross_pnl ?? null)} − charges ${money(portfolio.total_charges ?? null)}` : 'Demat data unavailable') : portfolio?.cost_estimate_configured ? 'Net of estimated costs' : 'Cost rates not configured'} positive={Number(portfolio?.daily_pnl ?? 0) === 0 ? undefined : Number(portfolio?.daily_pnl) > 0} />
            <Metric label="AVAILABLE CAPITAL" value={money(portfolio?.available_capital ?? null)} detail={liveTradingEnabled ? (portfolio?.funds_status === 'UNAVAILABLE' || !portfolio ? 'Demat funds unavailable' : `${portfolio.funds_status === 'STALE' ? 'Last known · ' : 'Demat · '}${money(portfolio.used_capital)} used`) : portfolio?.total_capital ? `₹${Number(portfolio.used_capital ?? 0).toLocaleString('en-IN')} currently used` : 'Default ₹1,00,000'} />
            {(() => {
              const activeExpObj = expiries.find((e) => e.date === selectedExpiry) || expiries[0]
              return (
                <article className="metric-card expiry-metric-card" style={{ display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}>
                  <div className="metric-top">
                    <span>NIFTY EXPIRY</span>
                    <span className="tag lime" style={{ fontSize: '11px', padding: '1px 6px', textTransform: 'uppercase', letterSpacing: '0.04em' }}>
                      {activeExpObj?.type ?? 'LIVE'}
                    </span>
                  </div>
                  <div style={{ marginTop: '2px', marginBottom: '2px' }}>
                    <GlassSelect
                      size="md"
                      value={selectedExpiry || activeExpObj?.date || ''}
                      onChange={(val) => {
                        setSelectedExpiry(val)
                        const activeS = activeOptionSide === 'PE' ? peStrike : ceStrike
                        const activeL = activeOptionSide === 'PE' ? peLots : ceLots
                        void handleSelectContractOption(activeS, activeL, val, activeOptionSide)
                      }}
                      ariaLabel="Select NIFTY Expiry Date"
                      placeholder="Loading expiries…"
                      triggerStyle={{ fontSize: '13px', fontWeight: 700 }}
                      options={expiries.map((exp) => ({
                        value: exp.date,
                        label: `${exp.display}${exp.is_current ? ' ★ (Next)' : ''}`,
                        badge: exp.type,
                      }))}
                    />
                  </div>
                  <small style={{ color: 'var(--text-secondary)', fontSize: '11px', display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginTop: '2px' }}>
                    <span>{activeExpObj ? `${activeExpObj.days_to_expiry} days to expiry` : 'Live market expiry'}</span>
                    <strong style={{ color: 'var(--accent-ink)', fontWeight: 600 }}>NSE F&O</strong>
                  </small>
                </article>
              )
            })()}
            <Metric label="WIN RATE" value={portfolio?.win_rate_pct == null ? '—' : `${portfolio.win_rate_pct}%`} detail={`${liveTradingEnabled ? 'Demat · ' : ''}${portfolio?.winning_trades ?? 0} wins · ${portfolio?.losing_trades ?? 0} losses`} />
          </section>
          {(() => {
            const strikeOptions: number[] = []
            for (let s = 23500; s <= 26500; s += 50) {
              strikeOptions.push(s)
            }
            const currentSpot = feedStatus?.nifty_ltp ? Number(feedStatus.nifty_ltp) : null
            const atmStrike = currentSpot ? Math.round(currentSpot / 50) * 50 : 25850
            const activeExpStr = selectedExpiry || expiries[0]?.date || ''

            const renderOptionControlRow = (side: 'CE' | 'PE') => {
              const isPE = side === 'PE'
              const strike = isPE ? peStrike : ceStrike
              const setStrike = isPE ? setPeStrike : setCeStrike
              const lots = isPE ? peLots : ceLots
              // LIVE: exchange lot size from Angel One scrip master; PAPER keeps the fixed 65.
              const unitLotSize = liveTradingEnabled ? ((isPE ? feedStatus?.pe_lot_size : feedStatus?.ce_lot_size) || 65) : 65
              // LIVE: NSE takes at most 1755 NIFTY quantity (27 lots) in one order.
              const maxLots = liveTradingEnabled ? Math.floor(1755 / unitLotSize) : Infinity
              const setLots = isPE ? setPeLots : setCeLots
              const updateLots = (value: number) => setLots(Math.min(value, maxLots))
              const customRateVal = isPE ? customPeRate : customCeRate
              const setCustomRateVal = isPE ? setCustomPeRate : setCustomCeRate

              const matchingSelectedSymbol = selected?.contract.option_type === side ? selected.contract.instrument_identifier : null
              const backendSideLtp = isPE ? feedStatus?.pe_ltp : feedStatus?.ce_ltp
              const legacySelectedLtp =
                feedStatus?.option_symbol && feedStatus.option_symbol.endsWith(side) ? feedStatus.option_ltp : null
              const resolvedLiveLtp = backendSideLtp ?? legacySelectedLtp
              const liveRateStr = resolvedLiveLtp ? Number(resolvedLiveLtp).toFixed(2) : ''
              const activeRate = customRateVal !== '' ? customRateVal : liveRateStr

              const displaySymbol =
                (isPE ? feedStatus?.pe_symbol : feedStatus?.ce_symbol) ||
                matchingSelectedSymbol ||
                formatNiftyOptionSymbol(activeExpStr, strike, side)

              const isStrikeActive =
                selected?.contract.option_type === side &&
                Math.round(Number(selected.contract.strike_price)) === Number(strike)

              const orderValueText =
                activeRate && !isNaN(Number(activeRate))
                  ? `₹${(Number(activeRate) * lots * unitLotSize).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
                  : '—'

              return (
                <section className={`contract-control-grid ${isPE ? 'is-pe-row' : 'is-ce-row'}`} key={side}>
                  {/* 1. INDEX */}
                  <article className="contract-control-card">
                    <div className="control-header">
                      <span className="eyebrow">INDEX</span>
                      <label className={`leg-toggle ${legsOn[side] ? 'on' : 'off'}`} title={legsOn[side] ? `Algo trades NIFTY ${side}. Click to switch ${side} OFF.` : `Algo skips NIFTY ${side}. Click to switch ${side} ON.`}>
                        <input type="checkbox" checked={legsOn[side]} onChange={() => toggleLeg(side)} aria-label={`Trade NIFTY ${side}`} />
                        <span>{legsOn[side] ? 'ON' : 'OFF'}</span>
                      </label>
                    </div>
                    <div className="option-index-display">
                      <span>{isPE ? 'NIFTY PE' : 'NIFTY CE'}</span>
                      <span className={`option-leg-pill ${isPE ? 'pe' : 'ce'}`}>
                        {isPE ? 'PUT' : 'CALL'}
                      </span>
                    </div>
                    <div className="control-footer">
                      <span>Spot LTP:</span>
                      <strong>
                        {currentSpot != null
                          ? `₹${currentSpot.toLocaleString('en-IN', { minimumFractionDigits: 2 })}`
                          : 'Fetching Live Spot…'}
                      </strong>
                    </div>
                    <small style={{ color: 'var(--text-muted)', fontSize: '11px', marginTop: '4px', display: 'block' }}>
                      {isPE ? 'Put Option · PE' : 'Call Option · CE'}
                    </small>
                  </article>

                  {/* 2. STRIKE */}
                  <article className="contract-control-card">
                    <div className="control-header">
                      <span className="eyebrow">STRIKE</span>
                      <span style={{ display: 'inline-flex', alignItems: 'center', gap: '6px' }}>
                        <label className={`leg-toggle ${autoStrike[side] ? 'on' : 'off'}`} title={autoStrike[side] ? `Auto-strike ON: this ${side} strike follows the ATM in full hundreds (ATM 25450: ${side === 'CE' ? '25500' : '25400'}). It stays while a setup waits for its breakout or a position is open. Click to switch OFF.` : `Auto-strike OFF. Click to let this ${side} strike follow the ATM.`}>
                          <input type="checkbox" checked={autoStrike[side]} onChange={() => toggleAutoStrike(side)} aria-label={`Auto-change NIFTY ${side} strike`} />
                          <span>AUTO</span>
                        </label>
                        <span className="tag lime" style={{ fontSize: '11px', padding: '2px 5px' }}>
                          {isStrikeActive ? 'ACTIVE' : 'ATM'}
                        </span>
                      </span>
                    </div>
                    <div>
                      <GlassSelect
                        size="lg"
                        value={strike}
                        onChange={(val) => {
                          strikeEditAtRef.current = Date.now()
                          setStrike(val)
                          void handleSelectContractOption(val, lots, undefined, side)
                        }}
                        ariaLabel={`Select NIFTY ${side} Strike`}
                        options={strikeOptions.map((st) => ({
                          value: st,
                          label: st === atmStrike ? `${st} ★` : String(st),
                          badge: st === atmStrike ? 'ATM' : undefined,
                        }))}
                      />
                    </div>
                    <div className="control-footer">
                      <span>Interval: 50 pts</span>
                      <button
                        type="button"
                        className="text-action"
                        style={{ fontSize: '11px' }}
                        disabled={saving}
                        onClick={() => { strikeEditAtRef.current = Date.now(); void handleSelectContractOption(strike, lots, undefined, side) }}
                      >
                        {saving && activeOptionSide === side ? 'Saving…' : 'Apply Strike ↻'}
                      </button>
                    </div>
                    <small style={{ color: 'var(--text-muted)', fontSize: '11px', marginTop: '4px', display: 'block', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                      {displaySymbol}
                    </small>
                  </article>

                  {/* 3. RATE */}
                  <article className="contract-control-card">
                    <div className="control-header">
                      <span className="eyebrow">RATE</span>
                      <span className="tag lime" style={{ fontSize: '11px', padding: '2px 6px' }}>
                        {resolvedLiveLtp || (activeRate && activeRate !== '—') ? '● LIVE LTP' : 'EST. RATE'}
                      </span>
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
                      <input
                        type="number"
                        step="0.05"
                        value={activeRate}
                        onChange={(e) => setCustomRateVal(e.target.value)}
                        placeholder="Live Rate"
                        style={{
                          flex: 1,
                          color: 'var(--text-primary)',
                          fontFamily: "'IBM Plex Mono', monospace",
                          fontSize: '15px',
                          fontWeight: 700,
                        }}
                        aria-label={`${side} Option Rate`}
                      />
                      {customRateVal !== '' && (
                        <button
                          type="button"
                          className="icon-button"
                          title="Reset to market rate"
                          onClick={() => setCustomRateVal('')}
                          style={{ height: '38px', width: '38px', fontSize: '12px' }}
                        >
                          ↺
                        </button>
                      )}
                    </div>
                    <div className="control-footer">
                      <span>Order Value:</span>
                      <strong>{orderValueText}</strong>
                    </div>
                    <small style={{ color: 'var(--text-muted)', fontSize: '11px', marginTop: '4px', display: 'block' }}>
                      {isPE ? 'Live PE Market Premium · SmartAPI' : 'Live CE Market Premium · SmartAPI'}
                    </small>
                  </article>

                  {/* 4. LOT */}
                  <article className="contract-control-card">
                    <div className="control-header">
                      <span className="eyebrow">LOT</span>
                      <span className="tag" style={{ fontSize: '11px', padding: '2px 5px' }}>SIZE: {unitLotSize}</span>
                    </div>
                    <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
                      <button
                        type="button"
                        className="icon-button"
                        title="Decrease 1 lot"
                        disabled={lots <= 1}
                        onClick={() => {
                          const val = Math.min(Math.max(1, lots - 1), maxLots)
                          updateLots(val)
                          void handleSelectContractOption(strike, val, undefined, side)
                        }}
                        style={{ height: '38px', width: '38px', fontSize: '16px' }}
                      >
                        −
                      </button>
                      <input
                        type="number"
                        min="1"
                        step="1"
                        value={lots}
                        onChange={(e) => {
                          const val = Math.max(1, parseInt(e.target.value) || 1)
                          updateLots(val)
                        }}
                        onBlur={() => {
                          void handleSelectContractOption(strike, lots, undefined, side)
                        }}
                        onKeyDown={(e) => {
                          if (e.key === 'Enter') {
                            e.preventDefault()
                            void handleSelectContractOption(strike, lots, undefined, side)
                          }
                        }}
                        placeholder="Enter lots"
                        style={{
                          flex: 1,
                          color: 'var(--text-primary)',
                          fontFamily: "'IBM Plex Mono', monospace",
                          fontSize: '15px',
                          fontWeight: 700,
                          textAlign: 'center',
                        }}
                        aria-label={`Manual ${side} Lot Count`}
                      />
                      <button
                        type="button"
                        className="icon-button"
                        title="Increase 1 lot"
                        onClick={() => {
                          const val = Math.min(lots + 1, maxLots)
                          updateLots(val)
                          void handleSelectContractOption(strike, val, undefined, side)
                        }}
                        style={{ height: '38px', width: '38px', fontSize: '16px' }}
                      >
                        +
                      </button>
                    </div>
                    <div className="control-footer">
                      <span>Total Qty:</span>
                      <strong style={{ color: 'var(--text-primary)' }}>{lots * unitLotSize} units</strong>
                    </div>
                    <small style={{ color: 'var(--text-muted)', fontSize: '11px', marginTop: '4px', display: 'block' }}>{liveTradingEnabled ? `1 Lot = ${unitLotSize} units · Angel One scrip master` : '1 Lot = 65 units · Manually editable'}</small>
                  </article>
                </section>
              )
            }

            return (
              <>
                {renderOptionControlRow('CE')}
                {renderOptionControlRow('PE')}
              </>
            )
          })()}
          <section className="bottom-grid">
            <article className="panel data-panel">
              <div className="panel-head" style={{ alignItems: 'center', marginBottom: '12px' }}>
                <div>
                  <span className="eyebrow">ACTIVITY DESK</span>
                  <div className="desk-tabs" style={{ marginTop: '8px' }}>
                    <button
                      type="button"
                      className={`desk-tab-btn ${overviewTab === 'order' ? 'active' : ''}`}
                      onClick={() => setOverviewTab('order')}
                    >
                      Order {todayOverviewOrders.length > 0 && <span className="tab-pill">{todayOverviewOrders.length}</span>}
                    </button>
                    <button
                      type="button"
                      className={`desk-tab-btn ${overviewTab === 'position' ? 'active' : ''}`}
                      onClick={() => setOverviewTab('position')}
                    >
                      Position {(portfolio?.open_positions.length ?? 0) > 0 && <span className="tab-pill lime">{portfolio?.open_positions.length}</span>}
                    </button>
                    <button
                      type="button"
                      className={`desk-tab-btn ${overviewTab === 'margin' ? 'active' : ''}`}
                      onClick={() => setOverviewTab('margin')}
                    >
                      Margin
                    </button>
                  </div>
                </div>
                <button
                  className="text-action"
                  onClick={() => {
                    if (overviewTab === 'order') {
                      setOrderHistoryDate(getTodayDateString())
                      setPage('orders')
                    } else if (overviewTab === 'position') {
                      setPage('positions')
                    } else {
                      setMarginHistoryDate(getTodayDateString())
                      setPage('margins')
                    }
                  }}
                >
                  {overviewTab === 'order' ? 'View all orders →' : overviewTab === 'position' ? 'View positions →' : 'View all margins →'}
                </button>
              </div>

              {overviewTab === 'order' && (
                <OrdersTable
                  rows={todayOverviewOrders.slice(0, 5)}
                  emptyTitle="No orders today"
                  emptyDetail="Today’s orders appear here and reset daily at 12:00 AM. Use View all orders → to check earlier dates."
                />
              )}

              {overviewTab === 'position' && (
                portfolio?.open_positions.length ? (
                  <div className="position-grid" style={{ marginTop: '6px' }}>
                    {portfolio.open_positions.map((p) => (
                      <div className="position-card" key={p.id}>
                        <div className="position-title" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                          <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                            <strong>{p.instrument_identifier}</strong>
                            <span className="tag lime">OPEN</span>
                            <span className="tag" style={{ fontSize: '11px', background: 'rgba(var(--brand-rgb), 0.1)', borderColor: 'rgba(var(--brand-rgb), 0.28)', color: 'var(--accent-ink)' }}>{liveTradingEnabled ? 'LIVE · BROKER' : 'VIRTUAL'}</span>
                          </div>
                          {liveTradingEnabled && p.algo_position && renderLiveExit(p.instrument_identifier, p.quantity)}
                          {!liveTradingEnabled && (<button
                            type="button"
                            className="danger-button"
                            style={{ padding: '4px 10px', fontSize: '11px', borderRadius: '4px' }}
                            disabled={saving}
                            onClick={() => {
                              setConfirmDialog({
                                eyebrow: 'CLOSE PAPER POSITION',
                                title: 'Close Position at Market?',
                                message: `Are you sure you want to close position ${p.instrument_identifier} at market price?`,
                                confirmLabel: 'Square Off Position',
                                tone: 'danger',
                                onConfirm: () => {
                                  void runAction(() => request(`/api/v1/paper/positions/exit?instrument_identifier=${encodeURIComponent(p.instrument_identifier)}`, { method: 'POST' }), `Square off executed for ${p.instrument_identifier}.`, () => syncExecutionState(true))
                                },
                              })
                            }}
                          >
                            Square Off Position
                          </button>)}
                        </div>
                        <div className="position-stats" style={{ marginTop: '14px', gap: '14px' }}>
                          <span>Quantity<strong>{p.quantity}</strong></span>
                          <span>Avg. entry<strong>{money(p.average_entry_price)}</strong></span>
                          <span>Stop loss<strong>{money(p.stop_loss_price)}</strong></span>
                          <span>Target<strong>{money(p.target_price)}</strong></span>
                          <span>Latest mark<strong>{money(p.ltp ?? portfolio.latest_mark_price)}</strong></span>
                          <span>Unrealized P&L<strong className={Number(p.unrealized_pnl ?? portfolio.unrealized_pnl ?? 0) >= 0 ? 'positive' : 'negative'}>{money(p.unrealized_pnl ?? portfolio.unrealized_pnl)}</strong></span>
                        </div>
                        <p className="muted-text" style={{ marginTop: '10px' }}>Opened {dateTime(p.opened_at)} · {liveTradingEnabled && !p.algo_position ? 'Not opened by the algo: stop loss and target are your pending Angel One orders.' : 'Monitored by Strategy SL & Target rules.'}</p>
                      </div>
                    ))}
                  </div>
                ) : (
                  <Empty title="No open position" detail="Positions appear here after an order is executed and filled." />
                )
              )}

              {overviewTab === 'margin' && (
                <div className="margin-desk-view" style={{ marginTop: '6px' }}>
                  <div className="margin-desk-grid">
                    <div className="metric-card" style={{ padding: '14px 16px', minHeight: 'auto' }}>
                      <span className="eyebrow">AVAILABLE MARGIN</span>
                      <strong style={{ fontSize: '18px', margin: '8px 0 4px', color: 'var(--text-primary)', fontFamily: "'IBM Plex Mono', monospace" }}>
                        {money(liveTradingEnabled ? portfolio?.available_capital : (portfolio?.available_capital ?? '100000.00'))}
                      </strong>
                      <small style={{ color: 'var(--text-muted)', fontSize: '11px' }}>{liveTradingEnabled ? 'Available cash in demat' : 'Free trading cash'}</small>
                    </div>
                    <div className="metric-card" style={{ padding: '14px 16px', minHeight: 'auto' }}>
                      <span className="eyebrow">USED MARGIN</span>
                      <strong style={{ fontSize: '18px', margin: '8px 0 4px', color: Number(portfolio?.used_capital ?? 0) > 0 ? 'var(--warn-ink)' : 'var(--text-primary)', fontFamily: "'IBM Plex Mono', monospace" }}>
                        {money(liveTradingEnabled ? portfolio?.used_capital : (portfolio?.used_capital ?? '0.00'))}
                      </strong>
                      <small style={{ color: 'var(--text-muted)', fontSize: '11px' }}>{liveTradingEnabled ? 'Utilised debits (broker)' : 'Blocked in open position'}</small>
                    </div>
                    <div className="metric-card" style={{ padding: '14px 16px', minHeight: 'auto' }}>
                      <span className="eyebrow">CURRENT EQUITY</span>
                      <strong style={{ fontSize: '18px', margin: '8px 0 4px', color: 'var(--accent-ink)', fontFamily: "'IBM Plex Mono', monospace" }}>
                        {money(liveTradingEnabled ? (portfolio?.current_equity ?? portfolio?.total_capital) : (portfolio?.current_equity ?? portfolio?.total_capital ?? '100000.00'))}
                      </strong>
                      <small style={{ color: 'var(--text-muted)', fontSize: '11px' }}>{liveTradingEnabled ? 'Trading balance + used' : 'Balance + Net P&L'}</small>
                    </div>
                    <div className="metric-card" style={{ padding: '14px 16px', minHeight: 'auto' }}>
                      <span className="eyebrow">{liveTradingEnabled ? 'TOTAL FUNDS' : 'STARTING CAPITAL'}</span>
                      <strong style={{ fontSize: '18px', margin: '8px 0 4px', color: 'var(--text-primary)', fontFamily: "'IBM Plex Mono', monospace" }}>
                        {money(liveTradingEnabled ? portfolio?.total_capital : (portfolio?.total_capital ?? '100000.00'))}
                      </strong>
                      <small style={{ color: 'var(--text-muted)', fontSize: '11px' }}>{liveTradingEnabled ? 'Connected demat account' : 'Allocated virtual fund'}</small>
                    </div>
                    <div className="metric-card" style={{ padding: '14px 16px', minHeight: 'auto' }}>
                      <span className="eyebrow">TOTAL CHARGES</span>
                      <strong style={{ fontSize: '18px', margin: '8px 0 4px', color: 'var(--down-ink)', fontFamily: "'IBM Plex Mono', monospace" }}>
                        {money(portfolio?.total_charges ?? portfolio?.brokerage_and_cost_estimate ?? '0.00')}
                      </strong>
                      <small style={{ color: 'var(--text-muted)', fontSize: '11px' }}>Statutory F&amp;O taxes + fees</small>
                    </div>
                    <div className="metric-card" style={{ padding: '14px 16px', minHeight: 'auto' }}>
                      <span className="eyebrow">REALIZED P&amp;L</span>
                      <strong style={{ fontSize: '18px', margin: '8px 0 4px', color: Number(portfolio?.realized_pnl ?? 0) >= 0 ? 'var(--up-ink)' : 'var(--down-ink)', fontFamily: "'IBM Plex Mono', monospace" }}>
                        {money(liveTradingEnabled ? portfolio?.realized_pnl : (portfolio?.realized_pnl ?? '0.00'))}
                      </strong>
                      <small style={{ color: 'var(--text-muted)', fontSize: '11px' }}>Net of brokerage &amp; taxes</small>
                    </div>
                  </div>
                  <div className="margin-footer-strip">
                    <div style={{ display: 'flex', gap: '18px', flexWrap: 'wrap' }}>
                      <span>Mode: {liveTradingEnabled ? <strong style={{ color: 'var(--down-ink)' }}>LIVE TRADING (Demat Funds{portfolio?.funds_status === 'STALE' ? ' · last known' : ''})</strong> : <strong style={{ color: 'var(--accent-ink)' }}>PAPER TRADING (Virtual Funds)</strong>}</span>
                      <span>Execution Route: <strong style={{ color: 'var(--text-primary)' }}>{(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</strong></span>
                      <span>Margin Utilization: <strong style={{ color: 'var(--text-primary)' }}>{portfolio?.total_capital && Number(portfolio.total_capital) > 0 ? `${((Number(portfolio.used_capital ?? 0) / Number(portfolio.total_capital)) * 100).toFixed(1)}%` : liveTradingEnabled ? '—' : '0.0%'}</strong></span>
                      <span>Win Rate: <strong style={{ color: 'var(--text-primary)' }}>{portfolio?.win_rate_pct ? `${portfolio.win_rate_pct}%` : '—'}</strong></span>
                    </div>
                    {liveTradingEnabled ? (portfolio?.funds_message ? <small style={{ color: 'var(--warn-ink)', fontSize: '11px' }}>{portfolio.funds_message}</small> : null) : (<div style={{ display: 'flex', gap: '8px', flexWrap: 'wrap' }}><button
                      type="button"
                      className="secondary-button"
                      style={{ padding: '5px 11px', fontSize: '11px', marginTop: 0 }}
                      disabled={saving}
                      onClick={() => {
                        setConfirmDialog({
                          eyebrow: 'PAPER CAPITAL RESET',
                          title: 'Reset Virtual Capital to ₹1,00,000?',
                          message: 'All active paper positions and open orders will be cleared and your virtual trading fund will be reset to ₹1,00,000.',
                          confirmLabel: 'Reset Capital',
                          tone: 'warning',
                          onConfirm: () => {
                            void runAction(async () => {
                              const updatedPortfolio = await request<Portfolio>('/api/v1/portfolio/reset-virtual-capital', {
                                method: 'POST',
                                body: JSON.stringify({ confirm: true, starting_capital: 100000.00 }),
                              })
                              if (!liveModeRef.current) applyPortfolio(updatedPortfolio)
                            }, 'Paper trading virtual capital reset to ₹1,00,000.', () => syncExecutionState(true))
                          },
                        })
                      }}
                    >
                      Reset Capital (₹1,00,000)
                    </button>
                    <button
                      type="button"
                      className="secondary-button"
                      style={{ padding: '5px 11px', fontSize: '11px', marginTop: 0 }}
                      disabled={saving}
                      onClick={() => {
                        setConfirmDialog({
                          eyebrow: 'PAPER DAILY P&L RESET',
                          title: 'Reset Daily P&L to ₹0.00?',
                          message: 'Today’s paper Daily P&L will start again from ₹0.00. Trades, orders, positions and virtual capital are not changed. The daily max-loss check also counts from now.',
                          confirmLabel: 'Reset Daily P&L',
                          tone: 'warning',
                          onConfirm: () => {
                            void runAction(async () => {
                              const updatedPortfolio = await request<Portfolio>('/api/v1/portfolio/reset-daily-pnl', {
                                method: 'POST',
                                body: JSON.stringify({ confirm: true }),
                              })
                              if (!liveModeRef.current) applyPortfolio(updatedPortfolio)
                            }, 'Paper Daily P&L reset to ₹0.00.', () => syncExecutionState(false))
                          },
                        })
                      }}
                    >
                      Reset Daily P&amp;L
                    </button></div>)}
                  </div>
                </div>
              )}
            </article>
            <article className="panel data-panel risk-guard-panel">
              <div className="panel-head">
                <div>
                  <span className="eyebrow">RISK & SAFETY CONTROLS</span>
                  <h2>Risk guardrails</h2>
                </div>
                <span className="tag lime">STRATEGY DYNAMIC</span>
              </div>

              {(() => {
                // The stop loss and target of what is open. The strategy behind them is on its own page.
                const held = (portfolio?.open_positions ?? []).filter((p) => /(CE|PE)$/.test(p.instrument_identifier))
                const heldPrices = (price: (p: Position) => string | null) => held.length
                  ? held.map((p) => `${p.instrument_identifier.slice(-2)} ${price(p) ? money(price(p)) : 'Not set'}`).join(' · ')
                  : 'Set by the strategy'
                const source = !held.length ? 'AUTOMATIC' : liveTradingEnabled && held.some((p) => !p.algo_position) ? 'ANGEL ONE ORDER' : 'OPEN POSITION'
                const slDisplay = heldPrices((p) => p.stop_loss_price)
                const tgtDisplay = heldPrices((p) => p.target_price)
                return (
                  <div className="risk-snapshot-grid">
                    <div className="risk-snapshot-tile is-sl">
                      <div className="risk-snapshot-head">
                        <span>Stop loss</span>
                        <span className="risk-snapshot-tag" style={{ color: 'var(--down-ink)' }}>{source}</span>
                      </div>
                      <div
                        className="risk-snapshot-value"
                        style={{ color: 'var(--down-value)', fontSize: held.length > 1 ? '12.5px' : undefined }}
                        title={slDisplay}
                      >
                        {slDisplay}
                      </div>
                    </div>
                    <div className="risk-snapshot-tile is-target">
                      <div className="risk-snapshot-head">
                        <span>Profit target</span>
                        <span className="risk-snapshot-tag" style={{ color: 'var(--up-ink)' }}>{source}</span>
                      </div>
                      <div
                        className="risk-snapshot-value"
                        style={{ color: 'var(--up-value)', fontSize: held.length > 1 ? '12.5px' : undefined }}
                        title={tgtDisplay}
                      >
                        {tgtDisplay}
                      </div>
                    </div>
                  </div>
                )
              })()}

              <form onSubmit={saveRisk} className="risk-form-grid">
                <Field
                  label="Daily max loss (₹)"
                  value={riskForm.daily_max_loss}
                  onChange={(v) => setRiskForm({ ...riskForm, daily_max_loss: v })}
                  type="number"
                  placeholder="e.g. 5000"
                />
                <label className="field">
                  <span>Intraday square-off (IST)</span>
                  <input
                    type="time"
                    value={riskForm.square_off_time}
                    onChange={(e) => setRiskForm({ ...riskForm, square_off_time: e.target.value })}
                    required
                  />
                </label>
                <div className="risk-action-row" style={{ display: 'flex' }}>
                  <button className="primary-button" style={{ width: '100%' }} disabled={saving}>
                    {saving ? 'Saving…' : 'Save Risk Rules'}
                  </button>
                </div>
              </form>

              <div className="guardrail-list">
                <Guard
                  label="Daily max loss"
                  value={risk?.daily_max_loss ? money(risk.daily_max_loss) : (riskForm.daily_max_loss ? `₹${riskForm.daily_max_loss}` : 'Not set')}
                />
                <Guard
                  label="Square off"
                  value={`${(risk?.square_off_time ?? riskForm.square_off_time).slice(0, 5)} IST`}
                />
                <Guard
                  label="Emergency stop"
                  value={risk?.emergency_stop ? 'ACTIVE (TRADING HALTED)' : 'Inactive'}
                />
              </div>
            </article>
          </section>
        </>}
        {page === 'contracts' && <>
          <section className="panel full-panel live-contract-panel">
            <div className="panel-head"><div><span className="eyebrow">LIVE CONTRACT MASTER</span><h2>Manual ATM CE selection</h2><p className="subheading">Expiry, spot and instrument details will come only from the configured live market data API.</p></div><span className="tag disconnected">LIVE DATA NOT CONNECTED</span></div>
            <div className="live-status-banner"><span className="state-indicator" /><div><strong>LIVE DATA NOT CONNECTED</strong><p>{liveProvider.message}</p></div></div>
            <div className="form-grid live-fields">
              <label className="field"><span>Live NIFTY spot</span><input value="Unavailable" disabled readOnly /></label>
              <label className="field"><span>Expiry date</span><GlassSelect size="md" disabled value="" onChange={() => undefined} placeholder="Waiting for live API" options={[]} ariaLabel="Expiry date" /></label>
              <label className="field"><span>ATM CE contract</span><GlassSelect size="md" disabled value="" onChange={() => undefined} placeholder="Waiting for expiry selection" options={[]} ariaLabel="ATM CE contract" /></label>
              <label className="field"><span>Strike step · lot size · token</span><input value="Unavailable" disabled readOnly /></label>
            </div>
            <div className="notice-strip">Live selection is disabled because no supported live market data API adapter is configured. No expiry date, strike, symbol, or token is being guessed or simulated here.</div>
            {selected && <div className="notice-strip">Session currently has a {selected.contract.source} selection: <span className="mono">{selected.contract.instrument_identifier}</span>. This is not a live API selection.</div>}
          </section>
          <details className="panel full-panel simulation-details"><summary><span><span className="eyebrow">SIMULATION ONLY</span><strong>Open simulated contract tools</strong></span><span className="tag">NOT LIVE</span></summary>
            <div className="simulated-contract-content"><div className="panel-head"><div><h2>Manual simulated ATM CE selection</h2><p className="subheading">For local plumbing checks only. These user-entered values must not be used as live market data.</p></div>{selected && <span className="tag">SESSION {selected.session_date}</span>}</div>
              <form className="form-grid" onSubmit={createMaster}><Field label="Reference NIFTY spot" value={form.spot} onChange={(v) => setForm({ ...form, spot: v })} placeholder="e.g. 24000" required /><Field label="Strike step" value={form.step} onChange={(v) => setForm({ ...form, step: v })} placeholder="e.g. 50" required /><Field label="Lot size" value={form.lot} onChange={(v) => setForm({ ...form, lot: v })} placeholder="Enter lot size" required /><Field label="Expiry date" value={form.expiry} onChange={(v) => setForm({ ...form, expiry: v })} type="date" required /><button className="primary-button" disabled={saving}>{saving ? 'Generating…' : 'Generate simulated candidates'}</button></form>
              {contracts.length > 0 && <div className="table-wrap"><table><thead><tr><th>Instrument</th><th>Strike</th><th>Expiry</th><th>Lot size</th><th>ATM</th><th>Selection</th></tr></thead><tbody>{contracts.map((c) => <tr key={c.instrument_identifier}><td className="mono">{c.instrument_identifier}</td><td>{money(c.strike_price)}</td><td>{c.expiry}</td><td>{c.lot_size}</td><td>{c.is_atm ? <span className="tag lime">ATM</span> : '—'}</td><td><button className="small-button" disabled={saving || !c.is_atm} onClick={() => void chooseContract(c)}>{selected?.contract.instrument_identifier === c.instrument_identifier ? 'Selected' : 'Select simulated ATM CE'}</button></td></tr>)}</tbody></table></div>}
            </div>
          </details>
        </>}
        {page === 'positions' && <section className="panel full-panel"><div className="panel-head"><div><span className="eyebrow">{liveTradingEnabled ? 'LIVE DEMAT ACCOUNT · BROKER' : 'PAPER PORTFOLIO'}</span><h2>Active positions</h2></div><span className="tag">{portfolio?.open_positions.length ?? 0} / 2 OPEN</span></div>{portfolio?.open_positions.length ? <div className="position-grid">{portfolio.open_positions.map((p) => <div className="position-card" key={p.id}><div className="position-title"><strong>{p.instrument_identifier}</strong><span className="tag lime">OPEN</span>{liveTradingEnabled && p.algo_position && renderLiveExit(p.instrument_identifier, p.quantity)}</div><div className="position-stats"><span>Quantity<strong>{p.quantity}</strong></span><span>Avg. entry<strong>{money(p.average_entry_price)}</strong></span><span>Stop loss<strong>{money(p.stop_loss_price)}</strong></span><span>Target<strong>{money(p.target_price)}</strong></span><span>Latest mark<strong>{money(p.ltp ?? portfolio.latest_mark_price)}</strong></span><span>Unrealized P&L<strong className={Number(p.unrealized_pnl ?? portfolio.unrealized_pnl ?? 0) >= 0 ? 'positive' : 'negative'}>{money(p.unrealized_pnl ?? portfolio.unrealized_pnl)}</strong></span></div><p className="muted-text">Opened {dateTime(p.opened_at)} · {!liveTradingEnabled ? 'exits are monitored by the paper execution service.' : p.algo_position ? 'the algo watches its stop loss and target.' : 'not opened by the algo: close it in the Angel One app.'}</p></div>)}</div> : <Empty title="No open position" detail="Positions appear here after a paper order is explicitly filled." />}</section>}
        {page === 'orders' && (() => {
          const todayDateStr = todayIstDate
          const baseOrders = orderHistoryResult?.date === orderHistoryDate ? orderHistoryResult.rows : orders
          const filteredOrders = baseOrders.filter((row) => toIstDateKey(row.created_at) === orderHistoryDate)
          const formattedDate = formatFilterDate(orderHistoryDate)
          return (
            <section className="panel full-panel">
              <div className="panel-head order-history-head">
                <div>
                  <span className="eyebrow">ORDER EXECUTION ROUTE: {(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</span>
                  <h2>Order history</h2>
                </div>
                <HistoryDateFilterBar
                  date={orderHistoryDate}
                  todayDate={todayDateStr}
                  recordCount={filteredOrders.length}
                  ariaLabel="Filter order history by date"
                  onChange={setOrderHistoryDate}
                  onResetToday={() => setOrderHistoryDate(getTodayDateString())}
                />
              </div>
              {orderHistoryError && <div className="notice-strip" style={{ borderLeftColor: 'var(--down-ink)', color: 'var(--alert-ink)', marginBottom: '12px' }}>{orderHistoryError}</div>}
              <OrdersTable
                rows={filteredOrders}
                broker={multiBrokers?.selected_broker}
                expanded
                emptyTitle={orderHistoryLoading ? 'Loading order history…' : `No orders found for ${formattedDate}`}
                emptyDetail={
                  orderHistoryLoading
                    ? `Fetching recorded orders for ${formattedDate}…`
                    : `No paper or strategy orders were placed on ${formattedDate}. Choose another date above to view earlier order history.`
                }
              />
            </section>
          )
        })()}
        {page === 'margins' && (() => {
          const todayDateStr = todayIstDate
          const baseMargins = marginHistoryResult?.date === marginHistoryDate ? marginHistoryResult.rows : trades
          const filteredMargins = baseMargins.filter(
            (row) =>
              toIstDateKey(row.opened_at) === marginHistoryDate ||
              (row.closed_at ? toIstDateKey(row.closed_at) === marginHistoryDate : false),
          )
          const formattedDate = formatFilterDate(marginHistoryDate)
          return (
            <section className="panel full-panel">
              <div className="panel-head order-history-head">
                <div>
                  <span className="eyebrow">MARGIN LEDGER · ROUTE: {(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</span>
                  <h2>Margin history</h2>
                </div>
                <HistoryDateFilterBar
                  date={marginHistoryDate}
                  todayDate={todayDateStr}
                  recordCount={filteredMargins.length}
                  ariaLabel="Filter margin history by date"
                  onChange={setMarginHistoryDate}
                  onResetToday={() => setMarginHistoryDate(getTodayDateString())}
                />
              </div>
              {marginHistoryError && <div className="notice-strip" style={{ borderLeftColor: 'var(--down-ink)', color: 'var(--alert-ink)', marginBottom: '12px' }}>{marginHistoryError}</div>}
              <MarginsTable
                rows={filteredMargins}
                broker={multiBrokers?.selected_broker}
                emptyTitle={marginHistoryLoading ? 'Loading margin history…' : `No margin records found for ${formattedDate}`}
                emptyDetail={
                  marginHistoryLoading
                    ? `Fetching margin allocations for ${formattedDate}…`
                    : `No margin allocations or releases were recorded on ${formattedDate}. Choose another date above to view earlier margin history.`
                }
              />
            </section>
          )
        })()}
        {page === 'trades' && <section className="panel full-panel"><div className="panel-head"><div><span className="eyebrow">RECONCILED TRADES · ROUTE: {(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</span><h2>Trade history</h2></div><span className="tag">{trades.length} RECORDS</span></div>{trades.length ? <div className="table-wrap"><table><thead><tr><th>Instrument</th><th>Broker</th><th>Status</th><th>Qty</th><th>Entry</th><th>Exit</th><th>Gross P&L</th><th>Costs</th><th>Net P&L</th><th>Opened</th></tr></thead><tbody>{trades.map((t) => <tr key={t.id}><td className="mono">{t.instrument_identifier}</td><td><span className="tag lime">{(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</span></td><td><Status value={t.status} /></td><td>{t.exit_quantity}/{t.entry_quantity}</td><td>{money(t.average_entry_price)}</td><td>{money(t.average_exit_price)}</td><td>{money(t.gross_realized_pnl)}</td><td>{money(t.transaction_costs)}</td><td className={Number(t.net_realized_pnl) >= 0 ? 'positive' : 'negative'}>{money(t.net_realized_pnl)}</td><td>{dateTime(t.opened_at)}</td></tr>)}</tbody></table></div> : <Empty title="No trades recorded" detail="Filled positions will be listed here when they are closed." />}</section>}
        {page === 'daily_scanner' && (
          <div className="daily-scanner-page">
            {/* STRICT GUARDRAIL BANNER */}
            <div className="scanner-banner">
              <div>
                <span className="eyebrow" style={{ color: 'var(--accent-primary)' }}>INDEPENDENT SIGNAL GENERATION ENGINE · STRATEGY: {scannerSummary?.strategy_version ?? 'DAILY_THREE_CANDLE_BREAKOUT_V1'}</span>
                <h3 style={{ margin: '4px 0', fontSize: '16px', color: 'var(--text-primary)' }}>
                  NSE Equity & F&O Daily Chart Pattern Scanner
                </h3>
                <p className="subheading" style={{ margin: 0, fontSize: '11.5px', color: 'var(--text-secondary)' }}>
                  Identifies completed 1-Day bullish three-candle setups across eligible NSE stocks. This module is technically isolated from broker execution. <strong>NO TRADES OR BROKER ORDERS WILL EVER BE EXECUTED BY THIS MODULE.</strong>
                </p>
              </div>
              <div style={{ display: 'flex', gap: '10px', flexWrap: 'wrap' }}>
                <button
                  className="secondary-button"
                  style={{ padding: '8px 14px', fontSize: '12px', marginTop: 0 }}
                  disabled={isSyncingUniverse}
                  onClick={() => void handleSyncUniverse()}
                  title="Download and update universe from Angel One instrument master"
                >
                  {isSyncingUniverse ? 'Syncing…' : '↻ Sync Universe'}
                </button>
                <button
                  className="primary-button"
                  style={{ padding: '8px 16px', fontSize: '12px' }}
                  disabled={isScanning || scannerSummary?.scan_status === 'RUNNING'}
                  onClick={() => void handleRunDailyScan()}
                  title="Run 1-Day pattern scanner across all eligible stocks using real Angel One daily candles"
                >
                  {isScanning || scannerSummary?.scan_status === 'RUNNING'
                    ? `Scanning…${scanProgress && scanProgress.total_eligible_stocks ? ` ${scanProgress.scanned_stocks + scanProgress.failed_stocks}/${scanProgress.total_eligible_stocks}` : ''}`
                    : '▶ Run Daily Scan'}
                </button>
              </div>
            </div>

            {/* METRICS: Universe, Scanned, today's BUY signals */}
            <div className="metric-grid scanner-metrics-bottom">
              <div className="metric-card">
                <span className="eyebrow">UNIVERSE</span>
                <strong>{scannerSummary?.total_eligible_stocks ?? 0}</strong>
                <small>EQ: {scannerSummary?.total_equity_stocks ?? 0} · F&O: {scannerSummary?.total_fno_stocks ?? 0}</small>
              </div>
              <div className="metric-card">
                <span className="eyebrow">SCANNED</span>
                <strong>{scannerSummary?.scanned_stocks ?? 0}</strong>
                <small>Coverage {scannerSummary?.total_eligible_stocks ? Math.round(((scannerSummary.scanned_stocks) / scannerSummary.total_eligible_stocks) * 100) : 0}%</small>
              </div>
              <div className="metric-card">
                <span className="eyebrow">BUY SIGNALS</span>
                <strong style={{ color: 'var(--up-ink)' }}>{scannerSummary?.buy_signals_count ?? 0}</strong>
                <small>Day 3 Breakout · Latest Session</small>
              </div>
            </div>

            {/* FILTER & SEARCH BAR */}
            <section className="panel full-panel scanner-data-panel">
              <div className="scanner-toolbar">
                <div style={{ display: 'flex', gap: '8px' }}>
                  <button
                    type="button"
                    className={`desk-tab-btn ${scannerActiveTab === 'signals' ? 'active' : ''}`}
                    style={{ padding: '7px 14px', fontSize: '12px' }}
                    onClick={() => setScannerActiveTab('signals')}
                  >
                    Signals & Setups ({scannerSignals.length})
                  </button>
                  <button
                    type="button"
                    className={`desk-tab-btn ${scannerActiveTab === 'universe' ? 'active' : ''}`}
                    style={{ padding: '7px 14px', fontSize: '12px' }}
                    onClick={() => setScannerActiveTab('universe')}
                  >
                    Eligible Stocks Universe ({scannerInstruments.length})
                  </button>
                </div>

                <div style={{ display: 'flex', gap: '10px', alignItems: 'center', flexWrap: 'wrap' }}>
                  {/* Search box */}
                  <input
                    type="text"
                    className="glass-input"
                    value={scannerSearch}
                    onChange={(e) => setScannerSearch(e.target.value)}
                    placeholder="Search stock symbol or name…"
                    style={{
                      height: '34px',
                      fontSize: '12px',
                      minWidth: '220px',
                    }}
                  />
                  {/* Segment filter */}
                  <GlassSelect
                    size="sm"
                    value={scannerSegment}
                    onChange={(val) => setScannerSegment(val as 'ALL' | 'NSE_EQ' | 'NSE_FNO' | 'BOTH')}
                    ariaLabel="Filter by segment"
                    minMenuWidth={185}
                    options={[
                      { value: 'ALL', label: 'All Segments' },
                      { value: 'NSE_EQ', label: 'NSE Equity' },
                      { value: 'NSE_FNO', label: 'NSE F&O Underlyings' },
                      { value: 'BOTH', label: 'Both (EQ + F&O)' },
                    ]}
                  />

                  {/* Status filter (only for signals tab) */}
                  {scannerActiveTab === 'signals' && (
                    <GlassSelect
                      size="sm"
                      value={scannerStatusFilter}
                      onChange={(val) => setScannerStatusFilter(val)}
                      ariaLabel="Filter by signal status"
                      minMenuWidth={195}
                      options={[
                        { value: 'ALL', label: 'All Signal Statuses' },
                        { value: 'BUY_SIGNAL_GENERATED', label: 'BUY Signals' },
                        { value: 'SIGNAL_ACTIVE', label: 'Active' },
                        { value: 'STOP_LOSS_TRIGGERED', label: 'Stop Loss Triggered' },
                        { value: 'EXPIRED', label: 'Expired' },
                        { value: 'INVALIDATED', label: 'Invalidated' },
                      ]}
                    />
                  )}

                  <button
                    className="icon-button"
                    onClick={() => void refreshScanner()}
                    title="Refresh scanner data"
                    style={{ width: '32px', height: '32px' }}
                  >
                    ↻
                  </button>
                </div>
              </div>

              {/* TAB 1: SIGNALS LIST */}
              {scannerActiveTab === 'signals' && (
                <div className="scanner-table-shell">
                  {scannerSignals.length > 0 ? (
                    <div className="table-wrap scanner-table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>Stock / Symbol</th>
                            <th>Segment</th>
                            <th>Signal Status</th>
                            <th>Signal Time</th>
                            <th>D1 Date (Red)</th>
                            <th>D2 Date (Green)</th>
                            <th>Entry Trigger (D2 High)</th>
                            <th>Stop Loss (D2 Low)</th>
                            <th>Live Price</th>
                            <th>Trigger Dist %</th>
                          </tr>
                        </thead>
                        <tbody>
                          {scannerSignals.map((sig) => {
                            const isBuy = sig.status === 'BUY_SIGNAL_GENERATED' || sig.status === 'SIGNAL_ACTIVE'
                            const isSl = sig.status === 'STOP_LOSS_TRIGGERED'
                            return (
                              <tr key={sig.id}>
                                <td>
                                  <strong>{sig.symbol}</strong>
                                  <div style={{ fontSize: '11px', color: 'var(--text-muted)' }}>{sig.company_name}</div>
                                </td>
                                <td>
                                  <span className={`tag ${sig.segment_category === 'BOTH' ? 'lime' : ''}`}>
                                    {sig.segment_category.replace('_', ' ')}
                                  </span>
                                </td>
                                <td>
                                  <span
                                    className="tag"
                                    style={{
                                      background: isBuy ? 'rgba(var(--up-rgb), 0.12)' : isSl ? 'rgba(var(--down-rgb), 0.12)' : 'rgba(var(--shade-rgb), 0.05)',
                                      color: isBuy ? 'var(--up-ink)' : isSl ? 'var(--down-ink)' : 'var(--text-secondary)',
                                      border: `1px solid ${isBuy ? 'rgba(var(--up-rgb), 0.34)' : isSl ? 'rgba(var(--down-rgb), 0.34)' : 'rgba(var(--shade-rgb), 0.12)'}`,
                                      fontWeight: 600,
                                    }}
                                  >
                                    {sig.status.replaceAll('_', ' ')}
                                  </span>
                                </td>
                                <td style={{ fontSize: '11px', color: 'var(--text-secondary)' }}>{dateTime(sig.signal_timestamp)}</td>
                                <td style={{ fontSize: '11px' }}>
                                  <span style={{ color: 'var(--down-ink)' }}>{sig.d1_date}</span>
                                  <div style={{ fontSize: '11px', color: 'var(--text-muted)' }}>H: {money(sig.d1_high)} · L: {money(sig.d1_low)}</div>
                                </td>
                                <td style={{ fontSize: '11px' }}>
                                  <span style={{ color: 'var(--up-ink)' }}>{sig.d2_date}</span>
                                  <div style={{ fontSize: '11px', color: 'var(--text-muted)' }}>H: {money(sig.d2_high)} · L: {money(sig.d2_low)}</div>
                                </td>
                                <td>
                                  <strong style={{ color: 'var(--up-ink)' }}>≥ {money(sig.entry_trigger_price)}</strong>
                                </td>
                                <td>
                                  <strong style={{ color: 'var(--down-ink)' }}>&lt; {money(sig.stop_loss_reference)}</strong>
                                </td>
                                <td>
                                  {sig.current_price ? money(sig.current_price) : '—'}
                                </td>
                                <td>
                                  {sig.distance_from_trigger_pct ? (
                                    <span style={{ color: Number(sig.distance_from_trigger_pct) >= 0 ? 'var(--up-ink)' : 'var(--warn-ink)' }}>
                                      {sig.distance_from_trigger_pct}%
                                    </span>
                                  ) : '—'}
                                </td>
                              </tr>
                            )
                          })}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <Empty
                      title="No Daily Pattern Signals found"
                      detail="Click 'Run Daily Scan' or 'Sync Universe' to scan for stocks completing the approved 3-candle daily breakout setup."
                    />
                  )}
                </div>
              )}

              {/* TAB 2: UNIVERSE STOCKS */}
              {scannerActiveTab === 'universe' && (
                <div className="scanner-table-shell">
                  {scannerInstruments.length > 0 ? (
                    <div className="table-wrap scanner-table-wrap">
                      <table>
                        <thead>
                          <tr>
                            <th>Symbol</th>
                            <th>Trading Symbol</th>
                            <th>Company Name</th>
                            <th>Segment</th>
                            <th>Exchange Token</th>
                            <th>Lot Size</th>
                            <th>Status</th>
                          </tr>
                        </thead>
                        <tbody>
                          {scannerInstruments.map((inst) => (
                            <tr key={inst.id}>
                              <td><strong>{inst.symbol}</strong></td>
                              <td className="mono">{inst.trading_symbol}</td>
                              <td>{inst.company_name}</td>
                              <td>
                                <span className={`tag ${inst.segment_category === 'BOTH' ? 'lime' : ''}`}>
                                  {inst.segment_category.replace('_', ' ')}
                                </span>
                              </td>
                              <td className="mono">{inst.instrument_token}</td>
                              <td>{inst.lot_size}</td>
                              <td>
                                <span className="tag lime">ELIGIBLE</span>
                              </td>
                            </tr>
                          ))}
                        </tbody>
                      </table>
                    </div>
                  ) : (
                    <Empty
                      title="Stock universe not synchronized"
                      detail="Click 'Sync Universe' above to retrieve eligible NSE Equity and F&O underlying stocks from Angel One SmartAPI."
                    />
                  )}
                </div>
              )}
            </section>
          </div>
        )}

        {page === 'brokers' && <div>
          <section className="panel full-panel">
            <div className="panel-head">
              <div>
                <span className="eyebrow">MULTI-BROKER ARCHITECTURE</span>
                <h2>Broker Accounts & Signal Routing</h2>
                <p className="subheading">Connect brokers independently. All confirmed NIFTY LL-LH strategy signals route exclusively to the active selected broker.</p>
              </div>
              <span className="tag lime">ACTIVE ROUTE: {(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</span>
            </div>
            <div className="multi-broker-grid">
              {(multiBrokers?.brokers ?? [
                { broker: 'ANGEL_ONE', display_name: 'Angel One SmartAPI', connected: false, account_id_masked: null, token_expiry: null, execution_mode: 'PAPER', live_trading_enabled: false, is_selected_for_execution: true, available_funds: null, used_margin: null, positions_count: 0, orders_count: 0, blockers: [], message: 'NOT CONNECTED' },
                { broker: 'ZERODHA', display_name: 'Zerodha Kite Connect', connected: false, account_id_masked: null, token_expiry: null, execution_mode: 'PAPER', live_trading_enabled: false, is_selected_for_execution: false, available_funds: null, used_margin: null, positions_count: 0, orders_count: 0, blockers: [], message: 'NOT CONNECTED' },
                { broker: 'MOTILAL_OSWAL', display_name: 'Motilal Oswal Open API', connected: false, account_id_masked: null, token_expiry: null, execution_mode: 'PAPER', live_trading_enabled: false, is_selected_for_execution: false, available_funds: null, used_margin: null, positions_count: 0, orders_count: 0, blockers: [], message: 'NOT CONNECTED' }
              ]).map((b) => (
                <div key={b.broker} className={`broker-card ${b.broker === multiBrokers?.selected_broker ? 'active-route' : ''}`}>
                  <div>
                    <div className="broker-card-header">
                      <div className="broker-logo-title">
                        <span className="eyebrow">{b.broker.replace('_', ' ')}</span>
                        <h3>{b.display_name}</h3>
                      </div>
                      <span className={`status-badge ${b.connected ? (b.execution_mode === 'LIVE' ? 'filled' : 'warning') : 'cancelled'}`}>
                        {b.connected ? (b.execution_mode === 'LIVE' ? '● LIVE CONNECTED' : '○ PAPER READY') : 'DISCONNECTED'}
                      </span>
                    </div>
                    {b.broker === multiBrokers?.selected_broker && <div style={{ marginBottom: 10 }}><span className="active-route-pill">✓ ACTIVE EXECUTION ROUTE</span></div>}
                    <div className="broker-meta-list">
                      <div className="broker-meta-item"><span>Account / User:</span><strong>{b.account_id_masked ?? 'Not linked'}</strong></div>
                      <div className="broker-meta-item"><span>Available Cash:</span><strong>{money(b.available_funds)}</strong></div>
                      <div className="broker-meta-item"><span>Used Margin:</span><strong>{money(b.used_margin)}</strong></div>
                      <div className="broker-meta-item"><span>Open Positions:</span><strong>{b.positions_count}</strong></div>
                      <div className="broker-meta-item"><span>Orders Today:</span><strong>{b.orders_count}</strong></div>
                      {b.outbound_proxy && <div className="broker-meta-item"><span>Static IP Proxy:</span><strong>{b.outbound_proxy}</strong></div>}
                      <div className="broker-meta-item"><span>Session Valid:</span><strong>{b.connected && b.broker !== 'ANGEL_ONE' ? 'Persistent (Until Disconnected)' : b.token_expiry && new Date(b.token_expiry).getTime() < Date.now() ? <span style={{ color: 'var(--down-ink)' }}>Expired · connect again</span> : b.connected && b.token_expiry && new Date(b.token_expiry).getTime() - Date.now() > 172800000 ? 'Persistent (Until Disconnected)' : b.token_expiry ? dateTime(b.token_expiry) : 'No active token'}</strong></div>
                    </div>
                    <div className="notice-strip" style={{ fontSize: 10, marginTop: 8 }}>{b.message}</div>
                  </div>
                  <div className="broker-card-actions">
                    <div className="btn-row">
                      {b.connected ? (
                        <>
                          <button className="secondary-button" style={{ flex: 1 }} onClick={() => void handleTestBroker(b.broker)}>Test</button>
                          <button className="secondary-button" style={{ flex: 1 }} onClick={() => handleDisconnectBroker(b.broker)}>Disconnect</button>
                        </>
                      ) : (
                        <button className="primary-button" style={{ width: '100%' }} onClick={() => { setConnectingBroker(b.broker); setBrokerCreds({ api_key: '', client_code: '', password: '', totp: '', api_secret: '', request_token: '', proxy_host: '', proxy_port: '', proxy_username: '', proxy_password: '' }) }}>Connect {b.display_name.split(' ')[0]}</button>
                      )}
                    </div>
                    {b.broker !== multiBrokers?.selected_broker ? (
                      <button className="secondary-button" style={{ width: '100%' }} onClick={() => void handleSetActiveBroker(b.broker)}>Route Signals to {b.display_name.split(' ')[0]}</button>
                    ) : (
                      <small style={{ textAlign: 'center', color: 'var(--accent-ink)', display: 'block', marginTop: 4 }}>✓ Signals route exclusively to this broker</small>
                    )}
                  </div>
                  <GlassFormModal
                    open={connectingBroker === b.broker}
                    eyebrow={`CONNECT ${b.display_name.split(' ')[0].toUpperCase()}`}
                    title={`Authenticate ${b.display_name}`}
                    busy={saving}
                    onClose={() => setConnectingBroker(null)}
                  >
                    <form className="broker-connect-form in-modal" onSubmit={handleConnectBroker}>
                      <Field label="API Key" value={brokerCreds.api_key} onChange={(v) => setBrokerCreds({ ...brokerCreds, api_key: v })} placeholder="Enter API Key" required type="text" />
                      <Field label={b.broker === 'ZERODHA' ? 'User ID' : 'Client Code / User ID'} value={brokerCreds.client_code} onChange={(v) => setBrokerCreds({ ...brokerCreds, client_code: v })} placeholder="e.g. AB1234" required type="text" />
                      {b.broker === 'ZERODHA' && <>
                        <Field label="API Secret" value={brokerCreds.api_secret} onChange={(v) => setBrokerCreds({ ...brokerCreds, api_secret: v })} placeholder="Enter API Secret" required type="password" />
                        <Field label="Request Token" value={brokerCreds.request_token} onChange={(v) => setBrokerCreds({ ...brokerCreds, request_token: v })} placeholder="From Kite Login Redirect" type="text" />
                        {brokerCreds.api_key && <div style={{ margin: '8px 0', fontSize: 10 }}><a href={`https://kite.zerodha.com/connect/login?v=3&api_key=${brokerCreds.api_key}`} target="_blank" rel="noreferrer" style={{ color: 'var(--accent-ink)' }}>🔗 Open Kite Login Page to get Request Token</a></div>}
                      </>}
                      {b.broker !== 'ZERODHA' && <>
                        <Field label="Trading PIN (4-digit)" value={brokerCreds.password} onChange={(v) => setBrokerCreds({ ...brokerCreds, password: v })} placeholder="Enter 4-digit Angel One MPIN" required type="password" />
                        <Field label="TOTP (6-digit or Secret Key)" value={brokerCreds.totp} onChange={(v) => setBrokerCreds({ ...brokerCreds, totp: v })} placeholder="Enter 6-digit TOTP from Authenticator app" required type="text" />
                        <small style={{ color: 'var(--text-secondary)', display: 'block', fontSize: 11, margin: '-4px 0 10px' }}>
                          💡 Required by Angel One SmartAPI for Live Market Data feed & real-time NIFTY ticks.
                        </small>
                      </>}
                      {b.broker === 'ANGEL_ONE' && (
                        <div className={`proxy-connect-note ${savedProxy?.configured ? 'ok' : ''}`}>
                          {savedProxy?.configured
                            ? <>Static IP Proxy <strong>{savedProxy.host}:{savedProxy.port}</strong> is used for this connection.</>
                            : <>No Static IP Proxy saved: connects directly. For live orders, save your VPS proxy in the Static IP Proxy section first.</>}
                        </div>
                      )}
                      <div className="form-actions">
                        <button className="primary-button" type="submit" disabled={saving}>{saving ? 'Connecting…' : 'Authenticate & Save'}</button>
                        <button className="secondary-button" type="button" disabled={saving} onClick={() => setConnectingBroker(null)}>Cancel</button>
                      </div>
                    </form>
                  </GlassFormModal>
                </div>
              ))}
            </div>

            {/* ── Static IP Proxy: saved once, used by every broker connect, kept on Disconnect ── */}
            <div className="proxy-glass-panel">
              <div className="proxy-panel-head">
                <div>
                  <span className="eyebrow" style={{ color: savedProxy?.configured ? 'var(--up-ink)' : 'var(--text-secondary)' }}>STATIC IP PROXY</span>
                  <h3>VPS Static IP for Broker API</h3>
                  <p>Save it once. Every broker connect uses it, and Disconnect keeps it.</p>
                </div>
                <span className={`status-badge ${savedProxy?.configured ? 'filled' : 'cancelled'}`}>
                  {savedProxy?.configured ? '● SAVED' : 'NOT SET'}
                </span>
              </div>
              {!proxyEditing ? (
                <>
                  {savedProxy?.configured && (
                    <div className="broker-meta-list">
                      <div className="broker-meta-item"><span>Proxy IP : Port</span><strong>{savedProxy.host}:{savedProxy.port}</strong></div>
                      <div className="broker-meta-item"><span>Username</span><strong>{savedProxy.username || '—'}</strong></div>
                      <div className="broker-meta-item"><span>Password</span><strong>{savedProxy.has_password ? 'Saved (hidden)' : '—'}</strong></div>
                    </div>
                  )}
                  <div className="btn-row proxy-panel-actions">
                    {savedProxy?.configured ? (
                      <>
                        <button className="secondary-button" type="button" disabled={proxyTesting || saving} onClick={() => void handleTestProxy(true)}>{proxyTesting ? 'Testing…' : 'Test Proxy'}</button>
                        <button className="secondary-button" type="button" disabled={saving} onClick={startProxyEdit}>Edit</button>
                        <button className="secondary-button danger-text" type="button" disabled={saving} onClick={() => void handleRemoveProxy()}>Remove</button>
                      </>
                    ) : (
                      <button className="primary-button" type="button" disabled={saving} onClick={startProxyEdit}>Add Static IP Proxy</button>
                    )}
                  </div>
                </>
              ) : (
                <form className="proxy-panel-form" onSubmit={handleSaveProxy}>
                  <Field label="Proxy IP (VPS Static IP)" value={proxyForm.proxy_host} onChange={(v) => { setProxyTest(null); setProxyForm({ ...proxyForm, proxy_host: v }) }} placeholder="Your VPS static IP" required type="text" />
                  <Field label="Proxy Port" value={proxyForm.proxy_port} onChange={(v) => { setProxyTest(null); setProxyForm({ ...proxyForm, proxy_port: v }) }} placeholder="e.g. 8888" required type="text" />
                  <Field label="Proxy Username" value={proxyForm.proxy_username} onChange={(v) => { setProxyTest(null); setProxyForm({ ...proxyForm, proxy_username: v }) }} placeholder="Proxy username" type="text" />
                  <Field label="Proxy Password" value={proxyForm.proxy_password} onChange={(v) => { setProxyTest(null); setProxyForm({ ...proxyForm, proxy_password: v }) }} placeholder={savedProxy?.has_password ? 'Leave empty to keep the saved password' : 'Proxy password'} type="password" />
                  <div className="btn-row proxy-panel-actions">
                    <button className="secondary-button" type="button" disabled={saving || proxyTesting || !proxyForm.proxy_host || !proxyForm.proxy_port} onClick={() => void handleTestProxy()}>{proxyTesting ? 'Testing…' : 'Test Proxy'}</button>
                    <button className="primary-button" type="submit" disabled={saving}>{saving ? 'Saving…' : 'Save Proxy'}</button>
                    <button className="secondary-button" type="button" disabled={saving} onClick={() => { setProxyEditing(false); setProxyTest(null) }}>Cancel</button>
                  </div>
                </form>
              )}
              {proxyTest && <div className={`proxy-test-result ${proxyTest.ok ? 'ok' : 'fail'}`}>{proxyTest.message}</div>}
            </div>

            {/* ── Angel One Live Feed Panel ── */}
            <div className={`feed-glass-panel ${feedStatus?.connected ? 'is-connected' : ''}`}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12 }}>
                <div>
                  <span className="eyebrow" style={{ color: feedStatus?.connected ? 'var(--up-ink)' : 'var(--text-secondary)' }}>LIVE MARKET DATA</span>
                  <h3 style={{ margin: '4px 0 0', fontSize: 15, color: 'var(--text-primary)' }}>Angel One WebSocket Feed</h3>
                </div>
                <span className={`status-badge ${feedStatus?.connected ? 'filled' : 'cancelled'}`}>
                  {feedStatus?.connected ? '● LIVE CONNECTED' : feedStatus?.running ? '◌ CONNECTING…' : 'FEED STOPPED'}
                </span>
              </div>
              <div className="broker-meta-list" style={{ marginBottom: 12 }}>
                <div className="broker-meta-item"><span>NIFTY LTP:</span><strong style={{ color: feedStatus?.nifty_ltp ? 'var(--text-primary)' : 'var(--text-muted)', fontSize: 15 }}>{feedStatus?.nifty_ltp ? `₹ ${feedStatus.nifty_ltp}` : '—'}</strong></div>
                <div className="broker-meta-item"><span>Ticks Received:</span><strong>{feedStatus?.total_ticks ?? 0}</strong></div>
                <div className="broker-meta-item"><span>Last Error:</span><strong style={{ color: feedStatus?.last_error ? 'var(--down-ink)' : 'var(--up-ink)' }}>{feedStatus?.last_error ?? 'None'}</strong></div>
              </div>
              {!feedStatus?.running ? (
                <button
                  className="primary-button"
                  style={{ width: '100%' }}
                  disabled={feedStarting || !(multiBrokers?.brokers ?? []).some(b => b.broker === 'ANGEL_ONE' && b.connected)}
                  onClick={() => void handleStartLiveFeed()}
                  title={(multiBrokers?.brokers ?? []).some(b => b.broker === 'ANGEL_ONE' && b.connected) ? 'Start NIFTY live data stream' : 'Connect Angel One broker first'}
                >
                  {feedStarting ? '⏳ Starting Feed…' : '▶ Start Live Feed (Angel One)'}
                </button>
              ) : (
                <div style={{ display: 'flex', gap: 8 }}>
                  <div style={{ flex: 1, fontSize: 11, color: 'var(--up-ink)', display: 'flex', alignItems: 'center' }}>
                    {feedStatus.connected ? '✓ Receiving live NIFTY ticks — strategy engine active' : '⏳ Connecting to Angel One WebSocket…'}
                  </div>
                  <button className="secondary-button" style={{ flexShrink: 0, marginTop: 0 }} onClick={() => void handleStopLiveFeed()}>■ Stop Feed</button>
                </div>
              )}
              {!(multiBrokers?.brokers ?? []).some(b => b.broker === 'ANGEL_ONE' && b.connected) && (
                <small style={{ display: 'block', marginTop: 8, color: 'var(--text-muted)' }}>⚠ Connect Angel One broker first, then start the live feed.</small>
              )}
              {(multiBrokers?.brokers ?? []).some(b => b.broker === 'ANGEL_ONE' && b.connected && b.execution_mode !== 'LIVE') && (
                <small style={{ display: 'block', marginTop: 8, color: 'var(--warn-ink)' }}>
                  ℹ Angel One is in Paper mode. Live market data requires real Angel One authentication: click Disconnect above, then enter your 4-digit Trading PIN &amp; 6-digit TOTP.
                </small>
              )}
            </div>
          </section>
        </div>}
        {page === 'risk' && (
          <div className="settings-grid">
            <section className="panel full-panel">
              <span className="eyebrow">CAPITAL & COST ASSUMPTIONS</span>
              <h2>Portfolio settings</h2>
              <p className="subheading">Values are user supplied. No broker fee assumptions are prefilled.</p>
              <form className="form-grid" onSubmit={saveCapital}>
                <Field label="Total capital (₹)" value={capitalForm.total_capital} onChange={(v) => setCapitalForm({ ...capitalForm, total_capital: v })} type="number" required />
                <Field label="Brokerage per order (₹)" value={capitalForm.brokerage_per_order} onChange={(v) => setCapitalForm({ ...capitalForm, brokerage_per_order: v })} type="number" />
                <Field label="Transaction cost (%)" value={capitalForm.transaction_cost_pct} onChange={(v) => setCapitalForm({ ...capitalForm, transaction_cost_pct: v })} type="number" />
                <button className="primary-button" disabled={saving}>{saving ? 'Saving…' : 'Save portfolio settings'}</button>
              </form>
              <div className="notice-strip">Current capital: {money(portfolio?.total_capital ?? null)} · Cost estimates {portfolio?.cost_estimate_configured ? 'configured' : 'not configured'}.</div>
            </section>

            <section className="panel full-panel">
              <span className="eyebrow">ENTRY GUARDRAILS & STRATEGY RISK CONTROLS</span>
              <h2>Risk management & Strategy Exit Rules</h2>
              <p className="subheading">
                Stop loss and profit target are set by the strategy for every trade.
              </p>

              <form className="form-grid" onSubmit={saveRisk}>
                <Field label="Capital allocation (%)" value={riskForm.capital_allocation_pct} onChange={(v) => setRiskForm({ ...riskForm, capital_allocation_pct: v })} type="number" />
                <Field label="Daily maximum loss (₹)" value={riskForm.daily_max_loss} onChange={(v) => setRiskForm({ ...riskForm, daily_max_loss: v })} type="number" />
                <Field label="Emergency broker fallback safeguard (% of fill)" value={riskForm.stop_loss_pct} onChange={(v) => setRiskForm({ ...riskForm, stop_loss_pct: v })} type="number" required />
                <label className="field"><span>Intraday square-off (IST)</span><input type="time" value={riskForm.square_off_time} onChange={(e) => setRiskForm({ ...riskForm, square_off_time: e.target.value })} required /></label>
                <button className="primary-button" disabled={saving}>{saving ? 'Saving…' : 'Save risk settings'}</button>
              </form>

              <div className="guardrail-list" style={{ marginTop: '16px' }}>
                <Guard label="Stop loss and target" value="Set by the strategy for every trade" />
                <Guard label="Square off" value={`${(risk?.square_off_time ?? riskForm.square_off_time).slice(0, 5)} IST`} />
                <Guard label="Open positions" value="Concurrent CE + PE (max 1 CE + 1 PE)" />
                <Guard label="Emergency stop" value={risk?.emergency_stop ? 'ACTIVE (TRADING BLOCKED)' : 'Inactive'} />
              </div>
              <button className={risk?.emergency_stop ? 'secondary-button' : 'danger-button'} style={{ marginTop: '16px' }} disabled={saving} onClick={() => void toggleEmergencyStop()}>{risk?.emergency_stop ? 'Reset emergency stop' : 'Activate emergency stop'}</button>
            </section>
          </div>
        )}
        {page === 'strategy' && !strategyOpen && (automationStatus
          ? <StrategyLock onUnlock={unlockStrategy} />
          : <section className="panel full-panel"><Empty title={loading ? 'Loading…' : 'Strategy unavailable'} detail="The server has not answered yet." /></section>)}
        {page === 'strategy' && strategyOpen && (() => {
          const tc = (strategySideTab === 'CE' ? automationStatus?.ce_setup : automationStatus?.pe_setup) ?? automationStatus?.three_candle_setup
          const sideContractLabel = tc?.position?.selected_contract ?? tc?.position?.selected_ce_contract ?? tc?.instrument_id ?? `NIFTY ${strategySideTab}`
          return (<>
            <CandleStage
              ce={automationStatus?.ce_setup}
              pe={automationStatus?.pe_setup}
              ceName={`${ceStrike} CE`}
              peName={`${peStrike} PE`}
              legsOn={legsOn}
            />
            <section className="panel full-panel">
              <div className="panel-head order-history-head">
                <div>
                  <span className="eyebrow">EXACT 3-CANDLE BREAKOUT STRATEGY · SELECTED STRIKE: {sideContractLabel}</span>
                  <h2>NIFTY CE &amp; PE 5-Minute Breakout Engine</h2>
                </div>
                <div style={{ display: 'flex', gap: '8px', alignItems: 'center', flexWrap: 'wrap' }}>
                  <div className="desk-tabs">
                    <button
                      type="button"
                      className={`desk-tab-btn ${strategySideTab === 'CE' ? 'active' : ''}`}
                      onClick={() => setStrategySideTab('CE')}
                    >
                      NIFTY CE ({ceStrike})
                    </button>
                    <button
                      type="button"
                      className={`desk-tab-btn ${strategySideTab === 'PE' ? 'active' : ''}`}
                      onClick={() => setStrategySideTab('PE')}
                    >
                      NIFTY PE ({peStrike})
                    </button>
                  </div>
                  <span className={`tag ${tc?.state === 'ENTRY_TRIGGERED' || tc?.state === 'POSITION_OPEN' ? 'lime' : tc?.state === 'INVALIDATED' ? 'red' : ''}`}>
                    {tc?.state ?? automationStatus?.setup_state ?? 'IDLE'}
                  </span>
                  <button
                    className="text-action"
                    style={{ fontSize: '13px' }}
                    onClick={() => void runAction(() => request('/api/v1/strategy/three-candle/reset', { method: 'POST' }), '3-Candle strategy reset to IDLE.', () => syncExecutionState(false))}
                  >
                    Reset Setup ↻
                  </button>
                  <button type="button" className="secondary-button" onClick={() => void lockStrategy()}>Lock</button>
                </div>
              </div>

              <div className="strategy-warning" style={{ background: tc?.state === 'INVALIDATED' ? 'rgba(var(--down-rgb), 0.12)' : tc?.state === 'ENTRY_TRIGGERED' || tc?.state === 'POSITION_OPEN' ? 'rgba(var(--up-rgb), 0.12)' : undefined, borderColor: tc?.state === 'INVALIDATED' ? 'rgba(var(--down-rgb), 0.42)' : tc?.state === 'ENTRY_TRIGGERED' || tc?.state === 'POSITION_OPEN' ? 'rgba(var(--up-rgb), 0.42)' : undefined }}>
                <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                  <div>
                    <strong style={{ fontSize: '15px' }}>
                      {tc?.status_message ?? automationStatus?.status_message ?? 'Waiting for first red candle'}
                    </strong>
                    <p style={{ marginTop: '4px', fontSize: '13px' }}>
                      Deterministic 5-minute candle structure on {sideContractLabel}: C1 must be red, C2 must break C1 low, close green, and strictly never exceed C1 high at any point. Breakout occurs intrabar when Candle 3 crosses above C2 high. Stop loss is C2 low − 0.50.
                    </p>
                  </div>
                </div>
              </div>

              {(automationStatus?.ce_setup || automationStatus?.pe_setup) && (
                <div className="strategy-cards-grid" style={{ marginBottom: '16px' }}>
                  {(['CE', 'PE'] as const).map((side) => {
                    const sideSetup = side === 'CE' ? automationStatus?.ce_setup : automationStatus?.pe_setup
                    if (!sideSetup) return null
                    const isLivePos = sideSetup.state === 'POSITION_OPEN' || sideSetup.state === 'ENTRY_TRIGGERED'
                    const isFocused = strategySideTab === side
                    return (
                      <div
                        key={side}
                        role="button"
                        tabIndex={0}
                        onClick={() => setStrategySideTab(side)}
                        onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') setStrategySideTab(side) }}
                        className="glass-subcard strategy-candle-card"
                        style={{
                          cursor: 'pointer',
                          borderColor: isLivePos ? 'rgba(var(--up-rgb), 0.48)' : isFocused ? 'rgba(var(--brand-rgb), 0.48)' : undefined,
                        }}
                      >
                        <div className="strategy-card-top">
                          <span className="strategy-card-label" style={{ color: side === 'CE' ? 'var(--ce-ink)' : 'var(--pe-ink)' }}>
                            NIFTY {side} · {sideSetup.position?.selected_contract ?? sideSetup.position?.selected_ce_contract ?? sideSetup.instrument_id}
                          </span>
                          <span className={`tag ${isLivePos ? 'lime' : sideSetup.state === 'INVALIDATED' ? 'red' : ''}`} style={{ fontSize: '11px' }}>
                            {sideSetup.state}
                          </span>
                        </div>
                        <div className="strategy-card-headline" style={{ fontSize: '13px' }}>
                          {sideSetup.status_message}
                        </div>
                        <div className="guardrail-list">
                          <Guard label="Live Premium" value={sideSetup.position?.live_option_premium ? money(sideSetup.position.live_option_premium) : '—'} />
                          <Guard label="Breakout Trigger (C2 High)" value={sideSetup.levels?.c2_high_trigger ? money(sideSetup.levels.c2_high_trigger) : '—'} />
                          <Guard label="Stop Loss (C2 Low − 0.50)" value={sideSetup.levels?.c2_low_sl ? money(sideSetup.levels.c2_low_sl) : '—'} />
                          <Guard label="Target (+80% Range)" value={sideSetup.levels?.target_level ? money(sideSetup.levels.target_level) : '—'} />
                        </div>
                      </div>
                    )
                  })}
                </div>
              )}

              <div className="strategy-cards-grid">
                {/* CARD 1: CANDLE 1 */}
                <div className="glass-subcard strategy-candle-card">
                  <div className="strategy-card-top">
                    <span className="strategy-card-label" style={{ color: 'var(--down-ink)' }}>CANDLE 1 · BEARISH</span>
                    <span className="tag" style={{ fontSize: '11px' }}>{tc?.candle_1 ? 'CONFIRMED' : 'WAITING'}</span>
                  </div>
                  <div className="strategy-card-headline">
                    {tc?.candle_1 ? `O: ${money(tc.candle_1.open)} · C: ${money(tc.candle_1.close)}` : 'Awaiting Red 5m'}
                  </div>
                  <div className="guardrail-list">
                    <Guard label="Reference High (C1_HIGH)" value={tc?.candle_1?.high ? money(tc.candle_1.high) : '—'} />
                    <Guard label="Reference Low (C1_LOW)" value={tc?.candle_1?.low ? money(tc.candle_1.low) : '—'} />
                    <Guard label="Volume" value={tc?.candle_1?.volume ? tc.candle_1.volume.toLocaleString('en-IN') : '—'} />
                    <Guard label="Timestamp" value={tc?.candle_1?.timestamp ? dateTime(tc.candle_1.timestamp) : '—'} />
                  </div>
                </div>

                {/* CARD 2: CANDLE 2 */}
                <div className="glass-subcard strategy-candle-card" style={{ borderColor: tc?.candle_2?.c1_high_breached ? 'rgba(var(--down-rgb), 0.42)' : tc?.candle_2?.validation_result === 'VALID' ? 'rgba(var(--up-rgb), 0.42)' : undefined }}>
                  <div className="strategy-card-top">
                    <span className="strategy-card-label" style={{ color: 'var(--accent-ink)' }}>CANDLE 2 · SETUP GREEN</span>
                    <span className={`tag ${tc?.candle_2?.validation_result === 'VALID' ? 'lime' : tc?.candle_2?.c1_high_breached ? 'red' : ''}`} style={{ fontSize: '11px' }}>
                      {tc?.candle_2?.validation_result ?? 'MONITORING'}
                    </span>
                  </div>
                  <div className="strategy-card-headline">
                    {tc?.candle_2 ? `H: ${money(tc.candle_2.high)} · L: ${money(tc.candle_2.low)}` : 'Forming / Awaiting'}
                  </div>
                  <div className="guardrail-list">
                    <Guard label="Broke C1 Low?" value={tc?.candle_2?.c1_low_broken ? 'YES (Confirmed)' : 'NO'} />
                    <Guard label="Never Breached C1 High?" value={tc?.candle_2?.c1_high_breached ? 'BREACHED (INVALID)' : 'VERIFIED (Clean)'} />
                    <Guard label="Closed Green?" value={tc?.candle_2?.color === 'GREEN' ? 'YES (Green)' : tc?.candle_2 ? 'NO (Red/Doji)' : 'Pending'} />
                    <Guard label="Setup Green Result" value={tc?.candle_2?.validation_result ?? 'AWAITING'} />
                  </div>
                </div>

                {/* CARD 3: CANDLE 3 BREAKOUT */}
                <div className="glass-subcard strategy-candle-card" style={{ borderColor: tc?.candle_3_entry?.breakout_status === 'TRIGGERED' ? 'rgba(var(--up-rgb), 0.42)' : undefined }}>
                  <div className="strategy-card-top">
                    <span className="strategy-card-label" style={{ color: 'var(--accent-primary)' }}>CANDLE 3 · INTRABAR ENTRY</span>
                    <span className={`tag ${tc?.candle_3_entry?.breakout_status === 'TRIGGERED' ? 'lime' : ''}`} style={{ fontSize: '11px' }}>
                      {tc?.candle_3_entry?.breakout_status ?? 'NOT_READY'}
                    </span>
                  </div>
                  <div className="strategy-card-headline">
                    {tc?.candle_3_entry?.c2_high_breakout_level ? `Trigger: > ${money(tc.candle_3_entry.c2_high_breakout_level)}` : 'Trigger: > C2_HIGH'}
                  </div>
                  <div className="guardrail-list">
                    <Guard label="Breakout Level (C2_HIGH)" value={tc?.candle_3_entry?.c2_high_breakout_level ? money(tc.candle_3_entry.c2_high_breakout_level) : 'Awaiting C2 High'} />
                    <Guard label="Current Live Price" value={tc?.candle_3_entry?.current_live_price ? money(tc.candle_3_entry.current_live_price) : 'Awaiting tick'} />
                    <Guard label="Trigger Condition" value="Live Tick strictly > C2_HIGH" />
                    <Guard label="Expiration Rule" value="Expires if 5m ends without breakout" />
                  </div>
                </div>

                {/* CARD 4: STOP LOSS, TARGET & EXECUTION */}
                <div className="glass-subcard strategy-candle-card">
                  <div className="strategy-card-top">
                    <span className="strategy-card-label" style={{ color: 'var(--text-secondary)' }}>SL & PROFIT TARGET</span>
                    <span className="tag" style={{ fontSize: '11px' }}>{tc?.position?.exit_status ?? 'STANDBY'}</span>
                  </div>
                  <div className="strategy-sl-target-row">
                    <span style={{ color: 'var(--down-ink)' }}>
                      {tc?.levels?.c2_low_sl ?? tc?.stop_loss_level ? `SL: ≤ ${money(tc?.levels?.c2_low_sl ?? tc?.stop_loss_level)}` : 'SL: ≤ C2 low − 0.50'}
                    </span>
                    <span style={{ color: 'var(--up-ink)' }}>
                      {tc?.levels?.target_level ? `Target: ≥ ${money(tc.levels.target_level)}` : 'Target: +80% Range'}
                    </span>
                  </div>
                  <div className="guardrail-list">
                    <Guard label="Stop loss (C2 low − 0.50)" value={tc?.levels?.c2_low_sl ?? tc?.stop_loss_level ? money(tc?.levels?.c2_low_sl ?? tc?.stop_loss_level) : 'C2 low − 0.50'} />
                    <Guard label="Profit Target (80% Range)" value={tc?.levels?.target_level ? `${money(tc.levels.target_level)} (+${tc?.levels?.target_points ?? '—'} pts)` : '(C2_High − C2_Low) × 80%'} />
                    <Guard label="Selected Option" value={tc?.position?.selected_ce_contract ?? tc?.position?.selected_contract ?? selected?.contract?.instrument_identifier ?? 'None selected'} />
                    <Guard label="Option Fill / Premium" value={tc?.position?.actual_entry_avg_fill ?? tc?.position?.entry_fill_price ? `${money(tc?.position?.actual_entry_avg_fill ?? tc?.position?.entry_fill_price)} / ${tc?.position?.live_option_premium ? money(tc.position.live_option_premium) : '—'}` : 'No active trade'} />
                  </div>
                </div>
              </div>

              <div className="guardrail-list" style={{ marginTop: '20px' }}>
                <Guard label="Timeframe" value="5-minute candles exclusively (IST exchange-aligned 09:15 - 15:30)" />
                <Guard label="Data Source" value="Angel One SmartAPI live feeds & live ticks" />
                <Guard label="High Invalidation Guardrail" value="If live tick exceeds C1_HIGH at any point during Candle 2 formation, setup is permanently invalidated" />
                <Guard label="Stop Loss Guardrail" value="Stop loss is C2 low − 0.50 on the selected strike's own chart. No percentage SL, no indicators." />
                <Guard label="Profit Target Guardrail" value="Profit target is strictly (C2_HIGH - C2_LOW) * 80% on the underlying index chart (dynamic for every setup)." />
                <Guard label="Fail-Closed Architecture" value="Feed disconnects, missing candles or emergency stop immediately invalidate setup." />
              </div>
            </section>
          </>)
        })()}
        {page === 'system' && <div className="settings-grid"><section className="panel full-panel"><span className="eyebrow">SYSTEM CONNECTIONS</span><h2>Service status</h2><div className="guardrail-list"><Guard label="API" value={health?.status === 'ok' ? 'Connected' : error ? 'Unavailable' : 'Checking'} /><Guard label="Database" value={health?.database ?? 'Checking'} /><Guard label="Execution mode" value={multiBrokers?.execution_mode ?? 'PAPER'} /><Guard label="Algorithm" value="Stopped" /><Guard label="Market data" value={liveProvider.connected ? 'Connected' : 'LIVE DATA NOT CONNECTED'} /></div><button className="secondary-button" onClick={() => void refresh()} disabled={loading}>{loading ? 'Checking…' : 'Refresh connections'}</button></section><section className="panel full-panel"><span className="eyebrow">ORDER SAFETY</span><h2>Live execution safeguards</h2><div className="guardrail-list"><Guard label="Mode" value={multiBrokers?.live_trading_enabled ? 'LIVE (real broker orders)' : 'PAPER only'} /><Guard label="Live broker requests" value={multiBrokers?.live_trading_enabled ? `Enabled · ${(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}` : 'Disabled'} /><Guard label="Order route" value={`${(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')} · ${(multiBrokers?.brokers ?? []).some((b) => b.broker === (multiBrokers?.selected_broker ?? 'ANGEL_ONE') && b.connected) ? 'Connected' : 'Not connected'}`} /><Guard label="Emergency stop" value={risk?.emergency_stop ? 'Active' : 'Inactive'} /></div><button className={risk?.emergency_stop ? 'secondary-button' : 'danger-button'} disabled={saving} onClick={() => void toggleEmergencyStop()}>{risk?.emergency_stop ? 'Reset emergency stop' : 'Emergency Stop'}</button></section><section className="panel full-panel log-panel"><div className="panel-head"><div><span className="eyebrow">PERSISTED AUDIT EVENTS</span><h2>System logs</h2></div><button className="text-action" onClick={() => void request<LogEntry[]>('/api/v1/system/logs?limit=200').then(setLogs).catch((reason) => setError(reason instanceof Error ? reason.message : 'Could not load system logs'))}>Refresh logs ↻</button></div>{logs.length ? <div className="log-list">{logs.map((log) => <article className="log-entry" key={log.id}><span className={`log-level ${log.severity.toLowerCase()}`}>{log.severity}</span><div className="log-copy"><div><strong>{log.event.replaceAll('_', ' ')}</strong><span>{log.category}</span></div><p>{log.message}</p>{log.instrument_identifier && <small>{log.instrument_identifier}</small>}</div><time>{dateTime(log.created_at)}</time></article>)}</div> : <Empty title="No audit events recorded" detail="User settings, market data imports, contract selection, and paper execution activity will appear here." />}</section></div>}
        <footer className="page-footer"><span>{liveTradingEnabled ? 'Live environment · real orders via connected demat account' : 'Paper environment · live order execution disabled'}</span><span>{loading ? 'Updating…' : `Updated ${new Date().toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit' })}`}</span></footer>
      </section>
    </main>
    <GlassToastViewport toasts={toasts} onDismiss={dismissToast} />
    <GlassConfirmModal dialog={confirmDialog} busy={saving} onClose={() => setConfirmDialog(null)} />
  </div>
}

/** How much of today's gross profit the charges took. Only drawn when there is a profit to split. */
function PnlSplit({ gross, net }: { gross?: string; net?: string }) {
  const g = Number(gross ?? 0), n = Number(net ?? 0)
  if (!(g > 0) || n > g) return null
  const kept = Math.max(0, Math.min(100, (n / g) * 100))
  return <div className="pnl-split" role="img" aria-label={`${kept.toFixed(0)}% of the gross profit is left after charges`}><i style={{ width: `${kept}%` }} /><span>{kept.toFixed(0)}% of gross kept after charges</span></div>
}
function Metric({ label, value, detail, positive, onOpen, openLabel, extra }: { label: string; value: string; detail: string; positive?: boolean; onOpen?: () => void; openLabel?: string; extra?: ReactNode }) { return <article className={`metric-card ${positive == null ? '' : positive ? 'is-gain' : 'is-loss'}`}><div className="metric-top"><span>{label}</span>{onOpen ? <button type="button" className="metric-icon metric-icon-button" onClick={onOpen} aria-label={openLabel ?? `Open ${label}`} title={openLabel ?? `Open ${label}`}>↗</button> : null}</div><strong className={positive == null ? '' : positive ? 'positive' : 'negative'}>{value}</strong><small>{detail}</small>{extra}</article> }
function Guard({ label, value }: { label: string; value: string }) { return <div className="guard-row"><span>{label}</span><strong>{value}</strong></div> }
function Field({ label, value, onChange, placeholder, type = 'number', required = false }: { label: string; value: string; onChange: (value: string) => void; placeholder?: string; type?: string; required?: boolean }) { return <label className="field"><span>{label}</span><input type={type} value={value} onChange={(e) => onChange(e.target.value)} placeholder={placeholder} required={required} min={type === 'number' ? '0' : undefined} step={type === 'number' ? 'any' : undefined} /></label> }
function Status({ value, title }: { value: string; title?: string }) { return <span className={`status-badge ${value.toLowerCase()}`} title={title}>{value.replace('_', ' ')}</span> }
function OrdersTable({
  rows,
  broker = 'ANGEL_ONE',
  expanded = false,
  emptyTitle = 'No paper orders',
  emptyDetail = 'Orders are recorded after an explicit paper execution request.',
}: {
  rows: Order[]
  broker?: string
  expanded?: boolean
  emptyTitle?: string
  emptyDetail?: string
}) {
  return rows.length ? (
    <div className={`table-wrap ${expanded ? '' : 'orders-compact'}`}>
      <table>
        <thead>
          <tr>
            <th>Order ID</th>
            <th>Instrument</th>
            <th>Route</th>
            <th>Type</th>
            <th>Side</th>
            <th>Qty</th>
            <th>Fill Price</th>
            <th>Status</th>
            {expanded && <th>Trigger NIFTY</th>}
            {expanded && <th>Charges</th>}
            <th>Created</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((r) => (
            <tr key={r.order_id}>
              <td className="mono" style={{ fontSize: '11px', color: 'var(--text-muted)' }}>{r.order_id.length > 20 ? `${r.order_id.slice(0, 16)}...` : r.order_id}</td>
              <td className="mono" style={{ fontWeight: 600 }}>{r.instrument_identifier}</td>
              <td><span className="tag lime" style={{ fontSize: '11px' }}>{broker.replace('_', ' ')}</span></td>
              <td><span className="tag" style={{ fontSize: '11px' }}>{r.order_type ?? 'MARKET'}</span></td>
              <td><span className={`side ${r.side.toLowerCase()}`}>{r.side}</span></td>
              <td>{r.filled_quantity > 0 ? `${r.filled_quantity} / ${r.requested_quantity}` : r.requested_quantity}</td>
              <td style={{ fontWeight: 600, color: 'var(--text-primary)' }}>{money(r.average_fill_price ?? r.reference_price)}</td>
              <td><Status value={r.status} title={r.rejection_reason ?? undefined} /></td>
              {expanded && <td title={r.trigger_price_exact === false && r.trigger_price ? 'Approximate: read from the NIFTY candle of that minute' : undefined}>{r.trigger_price ? `${r.trigger_price_exact === false ? '≈ ' : ''}₹${r.trigger_price}` : '—'}</td>}
              {expanded && <td>{money(r.charges ?? '0.00')}</td>}
              <td style={{ fontSize: '11px', color: 'var(--text-muted)' }}>{dateTime(r.created_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  ) : (
    <Empty title={emptyTitle} detail={emptyDetail} />
  )
}
function HistoryDateFilterBar({
  date,
  todayDate,
  recordCount,
  ariaLabel,
  onChange,
  onResetToday,
}: {
  date: string
  todayDate: string
  recordCount: number
  ariaLabel: string
  onChange: (value: string) => void
  onResetToday: () => void
}) {
  return (
    <div className="order-filter-bar">
      <label className="order-date-control">
        <span className="eyebrow">FILTER DATE</span>
        <input
          type="date"
          className="glass-input order-date-input"
          aria-label={ariaLabel}
          value={date}
          max={todayDate}
          onChange={(e) => onChange(e.target.value || getTodayDateString())}
        />
      </label>
      <button
        type="button"
        className="small-button order-today-btn"
        disabled={date === todayDate}
        onClick={onResetToday}
      >
        Today
      </button>
      <span className="tag">
        {recordCount} {recordCount === 1 ? 'RECORD' : 'RECORDS'}
      </span>
    </div>
  )
}
function MarginsTable({
  rows,
  broker = 'ANGEL_ONE',
  emptyTitle = 'No margin records',
  emptyDetail = 'Margin utilization appears when positions are opened or closed.',
}: {
  rows: Trade[]
  broker?: string
  emptyTitle?: string
  emptyDetail?: string
}) {
  return rows.length ? (
    <div className="table-wrap">
      <table>
        <thead>
          <tr>
            <th>Ref ID</th>
            <th>Instrument</th>
            <th>Route</th>
            <th>Qty</th>
            <th>Entry Price</th>
            <th>Margin Used</th>
            <th>Released Value</th>
            <th>Charges</th>
            <th>Net P&amp;L</th>
            <th>Margin Status</th>
            <th>Timestamp</th>
          </tr>
        </thead>
        <tbody>
          {rows.map((t) => {
            const marginUsed = (Number(t.average_entry_price) * t.entry_quantity).toFixed(2)
            const releasedValue = t.average_exit_price != null && t.exit_quantity > 0
              ? (Number(t.average_exit_price) * t.exit_quantity).toFixed(2)
              : null
            const marginStatus = t.status === 'OPEN' ? 'BLOCKED' : 'RELEASED'
            return (
              <tr key={t.id}>
                <td className="mono" style={{ fontSize: '11px', color: 'var(--text-muted)' }}>MRG-{String(t.id).padStart(4, '0')}</td>
                <td className="mono" style={{ fontWeight: 600 }}>{t.instrument_identifier}</td>
                <td><span className="tag lime" style={{ fontSize: '11px' }}>{broker.replace('_', ' ')}</span></td>
                <td>{t.status === 'CLOSED' ? `${t.exit_quantity}/${t.entry_quantity}` : t.entry_quantity}</td>
                <td>{money(t.average_entry_price)}</td>
                <td style={{ fontWeight: 600, color: t.status === 'OPEN' ? 'var(--warn-ink)' : 'var(--text-primary)' }}>{money(marginUsed)}</td>
                <td>{releasedValue != null ? money(releasedValue) : '—'}</td>
                <td>{money(t.transaction_costs)}</td>
                <td className={t.status === 'CLOSED' ? (Number(t.net_realized_pnl) >= 0 ? 'positive' : 'negative') : ''}>
                  {t.status === 'CLOSED' ? money(t.net_realized_pnl) : '—'}
                </td>
                <td><Status value={marginStatus} /></td>
                <td style={{ fontSize: '11px', color: 'var(--text-muted)' }}>{dateTime(t.closed_at ?? t.opened_at)}</td>
              </tr>
            )
          })}
        </tbody>
      </table>
    </div>
  ) : (
    <Empty title={emptyTitle} detail={emptyDetail} />
  )
}
function Empty({ title, detail }: { title: string; detail: string }) { return <div className="empty-state"><span className="empty-glyph" aria-hidden="true"><i /><i /><i /></span><strong>{title}</strong><span>{detail}</span></div> }
