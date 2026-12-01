import { FormEvent, useCallback, useEffect, useState } from 'react'
import { LightweightTradingViewChart } from './components/LightweightTradingViewChart'

const configuredApiBase = import.meta.env.VITE_API_BASE_URL?.trim()
const apiBase = configuredApiBase || ''

type Health = { status: string; database: string }
type Contract = { snapshot_id: string; instrument_identifier: string; underlying: string; option_type: string; strike_price: string; expiry: string; lot_size: number; reference_spot: string; is_atm: boolean; source: string }
type Selected = { contract: Contract; algo_locked: boolean; session_date: string }
type Candle = { timestamp: string; open: string; high: string; low: string; close: string; volume: number; instrument_id: string; timeframe_minutes: number; source: string }
type Position = { id: number; instrument_identifier: string; quantity: number; average_entry_price: string; stop_loss_price: string; target_price: string; opened_at: string }
type Order = { order_id: string; instrument_identifier: string; side: string; requested_quantity: number; filled_quantity: number; average_fill_price: string | null; reference_price: string; status: string; order_type?: string; trigger_price?: string | null; charges?: string; exit_reason?: string | null; created_at: string }
type Trade = { id: number; instrument_identifier: string; entry_quantity: number; exit_quantity: number; average_entry_price: string; average_exit_price: string | null; gross_realized_pnl: string; brokerage?: string; stt?: string; exchange_txn_charges?: string; gst?: string; stamp_duty?: string; sebi_charges?: string; transaction_costs: string; net_realized_pnl: string; exit_reason?: string | null; status: string; opened_at: string; closed_at: string | null }
type Portfolio = { total_capital: string | null; available_capital: string | null; used_capital: string; reserved_funds?: string; current_equity?: string; total_charges?: string; open_positions: Position[]; closed_positions: number; realized_gross_pnl: string; realized_pnl: string; unrealized_pnl: string | null; daily_realized_pnl: string; daily_unrealized_pnl: string | null; daily_pnl: string; winning_trades: number; losing_trades: number; break_even_trades: number; win_rate_pct: string | null; brokerage_and_cost_estimate: string; cost_estimate_configured: boolean; latest_mark_price: string | null; latest_mark_at: string | null }
type Risk = { capital_allocation_pct: string | null; daily_max_loss: string | null; square_off_time: string; emergency_stop: boolean; stop_loss_pct: number; profit_target_pct: number }
type LogEntry = { id: number; category: string; severity: 'INFO' | 'WARNING' | 'ERROR'; event: string; message: string; instrument_identifier: string | null; details: Record<string, unknown> | null; created_at: string }
type LiveProviderStatus = { connected: boolean; provider: string | null; status: 'connected' | 'disconnected'; message: string }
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

type AutomationStatus = {
  automation: string
  setup_state: string
  status_message?: string
  entry_mapping: string
  entry_mapping_approved: boolean
  strategy_name?: string
  three_candle_setup?: ThreeCandleSetupSummary
  volume_rule: { lookback_completed_candles: number; multiplier: string; comparison: string; approval: string }
  live_data_connected: boolean
  start_enabled: boolean
  reason: string
  execution_mode: string
  live_order_execution: boolean
}
type BrokerType = 'ANGEL_ONE' | 'ZERODHA' | 'MOTILAL_OSWAL'
type BrokerConnection = { broker: BrokerType; display_name: string; connected: boolean; account_id_masked: string | null; token_expiry: string | null; execution_mode: string; live_trading_enabled: boolean; is_selected_for_execution: boolean; available_funds: string | null; used_margin: string | null; positions_count: number; orders_count: number; blockers: string[]; message: string }
type MultiBrokerSummary = { selected_broker: BrokerType; execution_mode: string; live_trading_enabled: boolean; brokers: BrokerConnection[] }
type Page = 'overview' | 'chart' | 'contracts' | 'positions' | 'orders' | 'trades' | 'brokers' | 'risk' | 'strategy' | 'system' | 'daily_scanner'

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

async function request<T>(path: string, init?: RequestInit, timeoutMs = 25000): Promise<T> {
  const headers = new Headers(init?.headers)
  if (!headers.has('Content-Type')) headers.set('Content-Type', 'application/json')
  const csrf = document.cookie.split('; ').find((item) => item.startsWith('nifty_csrf='))?.split('=').slice(1).join('=')
  if (csrf && !['GET', 'HEAD', 'OPTIONS'].includes((init?.method ?? 'GET').toUpperCase())) headers.set('X-CSRF-Token', decodeURIComponent(csrf))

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
    const newCsrf = document.cookie.split('; ').find((item) => item.startsWith('nifty_csrf='))?.split('=').slice(1).join('=')
    if (newCsrf && !['GET', 'HEAD', 'OPTIONS'].includes((init?.method ?? 'GET').toUpperCase())) headers.set('X-CSRF-Token', decodeURIComponent(newCsrf))
    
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
    throw new ApiError(body?.detail ?? `Request failed (${response.status})`, response.status)
  }
  return response.json() as Promise<T>
}

type AppUser = { id: string; full_name: string; client_id: string; email: string; role: string }
let refreshPromise: Promise<void> | null = null
async function refreshSession(): Promise<void> {
  if (!refreshPromise) {
    const headers = new Headers({ 'Content-Type': 'application/json' })
    const csrf = document.cookie.split('; ').find((item) => item.startsWith('nifty_csrf='))?.split('=').slice(1).join('=')
    if (csrf) headers.set('X-CSRF-Token', decodeURIComponent(csrf))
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

const money = (value: string | null | undefined) => value == null ? '—' : `₹${Number(value).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
const dateTime = (value: string | null | undefined) => value ? new Date(value).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short' }) : '—'

export default function App() {
  type AuthState = { status: 'LOADING' | 'AUTHENTICATED' | 'UNAUTHENTICATED' | 'UNAVAILABLE'; user?: AppUser }
  const [auth, setAuth] = useState<AuthState>({ status: 'LOADING' })
  const [retryAuthCheck, setRetryAuthCheck] = useState(0)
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

  if (auth.status === 'LOADING') return <div className="auth-screen"><div className="auth-card"><span className="brand-mark">N</span><p>Checking your secure session…</p></div></div>
  if (auth.status === 'UNAVAILABLE') return <div className="auth-screen"><section className="auth-card"><div className="auth-brand"><span className="brand-mark">N</span><span>NIFTY <small>SYSTEM DESK</small></span></div><h1>Can’t verify your session</h1><p className="auth-copy">The server did not confirm your session. Your sign-in state has been kept; check the connection and try again.</p><button className="primary-button auth-submit" onClick={() => setRetryAuthCheck((value) => value + 1)}>Retry connection</button><button className="auth-back" onClick={() => setAuth({ status: 'UNAUTHENTICATED' })}>Go to sign in</button></section></div>
  if (auth.status === 'UNAUTHENTICATED') return <AuthScreen screen={screen} setScreen={setScreen} token={token} setToken={setToken} onSignedIn={(user) => setAuth({ status: 'AUTHENTICATED', user })} />
  return <DashboardApp user={auth.user!} onSignOut={() => setAuth({ status: 'UNAUTHENTICATED' })} />
}

function AuthScreen({ screen, setScreen, token, setToken, onSignedIn }: {
  screen: 'sign_in' | 'sign_up' | 'forgot' | 'reset' | 'verify'
  setScreen: (screen: 'sign_in' | 'sign_up' | 'forgot' | 'reset' | 'verify') => void
  token: string; setToken: (token: string) => void; onSignedIn: (user: AppUser) => void
}) {
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [resetUrl, setResetUrl] = useState('')
  const [busy, setBusy] = useState(false)
  const [showPassword, setShowPassword] = useState(false)
  const [fields, setFields] = useState({ full_name: '', client_id: '', email: '', password: '', confirm: '' })
  const title = screen === 'sign_up' ? 'Create your account' : screen === 'forgot' ? 'Reset your password' : screen === 'reset' ? 'Choose a new password' : screen === 'verify' ? 'Verify your email' : 'Welcome back'
  const submit = async (event: FormEvent) => {
    event.preventDefault(); setError(''); setNotice(''); setBusy(true)
    try {
      if (screen === 'sign_up') {
        if (fields.password !== fields.confirm) throw new Error('Passwords do not match')
        const result = await request<{ message: string; verification_required: boolean }>('/api/v1/auth/signup', { method: 'POST', body: JSON.stringify({ full_name: fields.full_name, client_id: fields.client_id, email: fields.email, password: fields.password }) })
        setNotice(result.verification_required ? 'Account created. Check your email to verify, then sign in.' : 'Account created. Sign in to continue.')
        setScreen('sign_in')
      } else if (screen === 'sign_in') {
        await request<{ user: AppUser }>('/api/v1/auth/login', { method: 'POST', body: JSON.stringify({ client_id: fields.client_id, password: fields.password }) })
        let session: { user: AppUser }
        try {
          session = await request<{ user: AppUser }>('/api/v1/auth/me')
        } catch (error) {
          if (!(error instanceof ApiError) || error.statusCode !== 401) throw error
          await refreshSession()
          session = await request<{ user: AppUser }>('/api/v1/auth/me')
        }
        onSignedIn(session.user)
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
    } catch (reason) { setError(reason instanceof Error ? reason.message : 'Request failed') }
    finally { setBusy(false) }
  }
  return <main className="auth-screen"><section className="auth-card">
    <div className="auth-brand"><span className="brand-mark">N</span><span>NIFTY <small>SYSTEM DESK</small></span></div>
    <p className="eyebrow">PAPER TRADING · INDIA</p><h1>{title}</h1>
    <p className="auth-copy">Secure access to your personal trading workspace.</p>
    <form onSubmit={(event) => void submit(event)}>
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
            style={{ width: '100%', padding: '0.75rem', fontWeight: 700, background: '#a3e635', color: '#0f172a' }}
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
    </form>
    <div className="auth-links">{screen === 'sign_in' && <><button onClick={() => { setScreen('forgot'); setError(''); setNotice(''); setResetUrl('') }}>Forgot password?</button><button onClick={() => { setScreen('sign_up'); setError(''); setNotice(''); setResetUrl('') }}>Create account</button></>}{screen !== 'sign_in' && <button onClick={() => { setScreen('sign_in'); setError(''); setNotice(''); setResetUrl('') }}>Back to sign in</button>}</div>
  </section></main>
}

function DashboardApp({ user, onSignOut }: { user: AppUser; onSignOut: () => void }) {
  const [page, setPage] = useState<Page>('overview')
  const [health, setHealth] = useState<Health | null>(null)
  const [liveProvider, setLiveProvider] = useState<LiveProviderStatus>({ connected: false, provider: null, status: 'disconnected', message: 'Live market data is not connected.' })
  const [automationStatus, setAutomationStatus] = useState<AutomationStatus | null>(null)
  const [multiBrokers, setMultiBrokers] = useState<MultiBrokerSummary | null>(null)
  const [connectingBroker, setConnectingBroker] = useState<BrokerType | null>(null)
  const [brokerCreds, setBrokerCreds] = useState({ api_key: '', client_code: '', password: '', totp: '', api_secret: '', request_token: '' })
  const [portfolio, setPortfolio] = useState<Portfolio | null>(null)
  const [risk, setRisk] = useState<Risk | null>(null)
  const [selected, setSelected] = useState<Selected | null>(null)
  const [contracts, setContracts] = useState<Contract[]>([])
  const [orders, setOrders] = useState<Order[]>([])
  const [trades, setTrades] = useState<Trade[]>([])
  const [logs, setLogs] = useState<LogEntry[]>([])
  const [error, setError] = useState('')
  const [notice, setNotice] = useState('')
  const [loading, setLoading] = useState(true)
  const [form, setForm] = useState({ spot: '', step: '', lot: '', expiry: '' })
  const [capitalForm, setCapitalForm] = useState({ total_capital: '', brokerage_per_order: '', transaction_cost_pct: '' })
  const [riskForm, setRiskForm] = useState({ capital_allocation_pct: '', daily_max_loss: '', square_off_time: '15:15', stop_loss_pct: '10', profit_target_pct: '20' })
  const [saving, setSaving] = useState(false)
  const [feedStatus, setFeedStatus] = useState<{ running: boolean; connected: boolean; total_ticks: number; nifty_ltp: string | null; option_ltp?: string | null; option_symbol?: string | null; last_error: string | null } | null>(null)
  const [feedStarting, setFeedStarting] = useState(false)
  const [selectedIndex, setSelectedIndex] = useState('NIFTY CE')
  const [selectedStrike, setSelectedStrike] = useState('25600')
  const [selectedLots, setSelectedLots] = useState(1)
  const [customRate, setCustomRate] = useState<string>('')
  const [overviewTab, setOverviewTab] = useState<'order' | 'position' | 'margin'>('order')
  const [expiries, setExpiries] = useState<ExpiryOption[]>(() => getClientMarketExpiries())
  const [selectedExpiry, setSelectedExpiry] = useState<string>('')

  // Dual Live TradingView Chart States (NIFTY 50 & Option)
  const [niftyCandles, setNiftyCandles] = useState<Candle[]>([])
  const [niftyCurrentBar, setNiftyCurrentBar] = useState<any>(null)
  const [niftyLtp, setNiftyLtp] = useState<string | null>(null)
  const [niftyVolume, setNiftyVolume] = useState<number>(0)
  const [niftyLastTick, setNiftyLastTick] = useState<string | null>(null)
  const [niftyCountdown, setNiftyCountdown] = useState<number>(300)
  const [niftyConnectionStatus, setNiftyConnectionStatus] = useState<'CONNECTING' | 'CONNECTED' | 'LIVE' | 'STALE' | 'DISCONNECTED' | 'ERROR'>('CONNECTED')

  const [optionCandles, setOptionCandles] = useState<Candle[]>([])
  const [optionCurrentBar, setOptionCurrentBar] = useState<any>(null)
  const [optionLtp, setOptionLtp] = useState<string | null>(null)
  const [optionBid, setOptionBid] = useState<string | null>(null)
  const [optionAsk, setOptionAsk] = useState<string | null>(null)
  const [optionVolume, setOptionVolume] = useState<number>(0)
  const [optionLastTick, setOptionLastTick] = useState<string | null>(null)
  const [optionConnectionStatus, setOptionConnectionStatus] = useState<'CONNECTING' | 'CONNECTED' | 'LIVE' | 'STALE' | 'DISCONNECTED' | 'ERROR'>('CONNECTED')

  // Daily Chart Pattern Scanner States
  const [scannerSummary, setScannerSummary] = useState<DailyScannerSummaryData | null>(null)
  const [scannerSignals, setScannerSignals] = useState<DailyScannerSignalItem[]>([])
  const [scannerInstruments, setScannerInstruments] = useState<DailyScannerInstrumentItem[]>([])
  const [scannerSearch, setScannerSearch] = useState('')
  const [scannerSegment, setScannerSegment] = useState<'ALL' | 'NSE_EQ' | 'NSE_FNO' | 'BOTH'>('ALL')
  const [scannerStatusFilter, setScannerStatusFilter] = useState<string>('ALL')
  const [scannerActiveTab, setScannerActiveTab] = useState<'signals' | 'universe'>('signals')
  const [isScanning, setIsScanning] = useState(false)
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
      const res = await request<{ scanned_stocks: number; setups_found: number; signals_generated: number }>('/api/v1/daily-scanner/scan', { method: 'POST' }, 90000)
      setNotice(`Scan completed: ${res.scanned_stocks} stocks scanned, ${res.setups_found} valid setups, ${res.signals_generated} signals generated.`)
      await refreshScanner()
    } catch (e) {
      setError(e instanceof Error ? e.message : 'Daily scan failed.')
    } finally {
      setIsScanning(false)
    }
  }

  const refresh = useCallback(async () => {
    setLoading(true)
    setError('')
    const [h, p, a, r, s, o, t, provider, automation, mb, feedSt, expRes] = await Promise.allSettled([
      request<Health>('/api/v1/health'), request<Portfolio>('/api/v1/portfolio/summary'), request<{ total_capital: string | null; brokerage_per_order: string | null; transaction_cost_pct: string | null }>('/api/v1/portfolio/account'), request<Risk>('/api/v1/risk/settings'),
      request<Selected>('/api/v1/options/session/contract'), request<Order[]>('/api/v1/paper/orders?limit=100'), request<Trade[]>('/api/v1/paper/trades?limit=100'),
      request<LiveProviderStatus>('/api/v1/market-data/provider/status'),
      request<AutomationStatus>('/api/v1/strategy/automation/status'),
      request<MultiBrokerSummary>('/api/v1/brokers/summary'),
      request<{ running: boolean; connected: boolean; total_ticks: number; nifty_ltp: string | null; option_ltp?: string | null; option_symbol?: string | null; last_error: string | null }>('/api/v1/market-data/angel-one/feed-status'),
      request<ExpiryOption[]>('/api/v1/options/expiries'),
    ])
    if (h.status === 'fulfilled') setHealth(h.value); else { setHealth(null); setError(h.reason instanceof Error ? h.reason.message : 'API unavailable') }
    setLiveProvider(provider.status === 'fulfilled' ? provider.value : { connected: false, provider: null, status: 'disconnected', message: 'Live market data is not connected.' })
    setAutomationStatus(automation.status === 'fulfilled' ? automation.value : null)
    if (mb.status === 'fulfilled') setMultiBrokers(mb.value)
    if (p.status === 'fulfilled') {
      setPortfolio(p.value)
      if (p.value?.open_positions && p.value.open_positions.length > 0) {
        setOverviewTab('position')
      }
    }
    if (a.status === 'fulfilled') {
      setCapitalForm({ total_capital: a.value.total_capital ?? '', brokerage_per_order: a.value.brokerage_per_order ?? '', transaction_cost_pct: a.value.transaction_cost_pct ?? '' })
    }
    if (r.status === 'fulfilled') {
      setRisk(r.value)
      setRiskForm({
        capital_allocation_pct: r.value.capital_allocation_pct ?? '',
        daily_max_loss: r.value.daily_max_loss ?? '',
        square_off_time: r.value.square_off_time.slice(0, 5),
        stop_loss_pct: String(r.value.stop_loss_pct ?? '10'),
        profit_target_pct: String(r.value.profit_target_pct ?? '20'),
      })
    }
    if (s.status === 'fulfilled' && s.value) {
      setSelected(s.value)
      if (s.value.contract.expiry) {
        setSelectedExpiry(s.value.contract.expiry)
      }
      if (s.value.contract.option_type === 'PE') {
        setSelectedIndex('NIFTY PE')
      } else {
        setSelectedIndex('NIFTY CE')
      }
    } else {
      setSelected(null)
    }
    if (expRes.status === 'fulfilled' && Array.isArray(expRes.value) && expRes.value.length > 0) {
      setExpiries(expRes.value)
    }
    if (o.status === 'fulfilled') setOrders(o.value)
    if (t.status === 'fulfilled') setTrades(t.value)
    if (feedSt.status === 'fulfilled') setFeedStatus(feedSt.value)
    setLoading(false)
  }, [])

  useEffect(() => { void refresh() }, [refresh])

  const selectedOptionIdentifier = selected?.contract.instrument_identifier ?? portfolio?.open_positions[0]?.instrument_identifier ?? 'NIFTY01DEC2625850CE'

  const fetchChartCandles = useCallback(async () => {
    try {
      const optId = selectedOptionIdentifier
      const [niftyRes, optionRes, niftyState, optState] = await Promise.allSettled([
        request<Candle[]>('/api/v1/market-data/candles?instrument_id=NIFTY%2050&timeframe_minutes=5&limit=200'),
        request<Candle[]>(`/api/v1/market-data/candles?instrument_id=${encodeURIComponent(optId)}&timeframe_minutes=5&limit=200`),
        request<{ ltp: string | null; countdown_seconds: number; current_bar: any; last_tick_at: string | null; is_stale: boolean }>('/api/v1/market-data/live-state?instrument_id=NIFTY%2050'),
        request<{ ltp: string | null; best_bid: string | null; best_ask: string | null; current_bar: any; last_tick_at: string | null; is_stale: boolean }>(`/api/v1/market-data/live-state?instrument_id=${encodeURIComponent(optId)}`),
      ])

      if (niftyRes.status === 'fulfilled' && Array.isArray(niftyRes.value) && niftyRes.value.length > 0) {
        setNiftyCandles(niftyRes.value)
      }
      if (optionRes.status === 'fulfilled' && Array.isArray(optionRes.value) && optionRes.value.length > 0) {
        setOptionCandles(optionRes.value)
      }
      if (niftyState.status === 'fulfilled') {
        if (niftyState.value.ltp) setNiftyLtp(niftyState.value.ltp)
        if (niftyState.value.countdown_seconds !== undefined) setNiftyCountdown(niftyState.value.countdown_seconds)
        if (niftyState.value.current_bar) setNiftyCurrentBar(niftyState.value.current_bar)
        if (niftyState.value.last_tick_at) setNiftyLastTick(niftyState.value.last_tick_at)
        setNiftyConnectionStatus(niftyState.value.is_stale ? 'STALE' : 'LIVE')
      }
      if (optState.status === 'fulfilled') {
        if (optState.value.ltp) setOptionLtp(optState.value.ltp)
        if (optState.value.best_bid) setOptionBid(optState.value.best_bid)
        if (optState.value.best_ask) setOptionAsk(optState.value.best_ask)
        if (optState.value.current_bar) setOptionCurrentBar(optState.value.current_bar)
        if (optState.value.last_tick_at) setOptionLastTick(optState.value.last_tick_at)
        setOptionConnectionStatus(optState.value.is_stale ? 'STALE' : 'LIVE')
      }
    } catch {}
  }, [selectedOptionIdentifier])

  useEffect(() => {
    const timer = setInterval(() => {
      setNiftyCountdown((prev) => (prev > 0 ? prev - 1 : 300))
    }, 1000)
    return () => clearInterval(timer)
  }, [])

  useEffect(() => {
    if (page !== 'chart') return
    void fetchChartCandles()
    const pollIv = setInterval(() => { void fetchChartCandles() }, 5000)

    const wsProto = window.location.protocol === 'https:' ? 'wss:' : 'ws:'
    const host = window.location.host
    const optId = selectedOptionIdentifier

    let wsNifty: WebSocket | null = null
    let wsOption: WebSocket | null = null

    try {
      wsNifty = new WebSocket(`${wsProto}//${host}/api/v1/market-data/stream/NIFTY%2050`)
      wsNifty.onopen = () => setNiftyConnectionStatus('LIVE')
      wsNifty.onmessage = (evt) => {
        try {
          const d = JSON.parse(evt.data)
          if (d.type === 'candle_update') {
            if (d.candle) setNiftyCurrentBar(d.candle)
            if (d.ltp) setNiftyLtp(d.ltp)
            if (d.countdown_seconds !== undefined) setNiftyCountdown(d.countdown_seconds)
            if (d.timestamp) setNiftyLastTick(d.timestamp)
            if (d.volume) setNiftyVolume(d.volume)
          } else if (d.type === 'candle_completed') {
            if (d.completed_candle) setNiftyCandles((prev) => [...prev, d.completed_candle])
            if (d.candle) setNiftyCurrentBar(d.candle)
            if (d.ltp) setNiftyLtp(d.ltp)
          } else if (d.type === 'connected' && d.state) {
            if (d.state.current_bar) setNiftyCurrentBar(d.state.current_bar)
            if (d.state.ltp) setNiftyLtp(d.state.ltp)
            if (d.state.countdown_seconds !== undefined) setNiftyCountdown(d.state.countdown_seconds)
          }
        } catch {}
      }
      wsNifty.onerror = () => setNiftyConnectionStatus('CONNECTED')
      wsNifty.onclose = () => setNiftyConnectionStatus('CONNECTED')
    } catch {}

    try {
      wsOption = new WebSocket(`${wsProto}//${host}/api/v1/market-data/stream/${encodeURIComponent(optId)}`)
      wsOption.onopen = () => setOptionConnectionStatus('LIVE')
      wsOption.onmessage = (evt) => {
        try {
          const d = JSON.parse(evt.data)
          if (d.type === 'candle_update') {
            if (d.candle) setOptionCurrentBar(d.candle)
            if (d.ltp) setOptionLtp(d.ltp)
            if (d.best_bid) setOptionBid(d.best_bid)
            if (d.best_ask) setOptionAsk(d.best_ask)
            if (d.volume) setOptionVolume(d.volume)
            if (d.timestamp) setOptionLastTick(d.timestamp)
          } else if (d.type === 'candle_completed') {
            if (d.completed_candle) setOptionCandles((prev) => [...prev, d.completed_candle])
            if (d.candle) setOptionCurrentBar(d.candle)
            if (d.ltp) setOptionLtp(d.ltp)
          } else if (d.type === 'connected' && d.state) {
            if (d.state.current_bar) setOptionCurrentBar(d.state.current_bar)
            if (d.state.ltp) setOptionLtp(d.state.ltp)
          }
        } catch {}
      }
      wsOption.onerror = () => setOptionConnectionStatus('CONNECTED')
      wsOption.onclose = () => setOptionConnectionStatus('CONNECTED')
    } catch {}

    return () => {
      clearInterval(pollIv)
      if (wsNifty) wsNifty.close()
      if (wsOption) wsOption.close()
    }
  }, [page, selectedOptionIdentifier, fetchChartCandles])

  useEffect(() => {
    if (page !== 'contracts' || !selected) return
    void request<Contract[]>(`/api/v1/options/contracts?snapshot_id=${selected.contract.snapshot_id}`).then(setContracts).catch(() => setContracts([]))
  }, [page, selected])

  useEffect(() => {
    if (page !== 'system') return
    void request<LogEntry[]>('/api/v1/system/logs?limit=200').then(setLogs).catch(() => setLogs([]))
  }, [page, notice])

  async function runAction(action: () => Promise<unknown>, success: string) {
    setSaving(true); setError(''); setNotice('')
    try { await action(); setNotice(success); await refresh() }
    catch (reason) { setError(reason instanceof Error ? reason.message : 'The request could not be completed') }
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
    if (selected?.contract.strike_price) {
      setSelectedStrike(String(Math.round(Number(selected.contract.strike_price))))
    }
    if (selected?.contract.lot_size) {
      setSelectedLots(Math.max(1, Math.round(selected.contract.lot_size / 65)))
    }
    if (selected?.contract.expiry) {
      setSelectedExpiry(selected.contract.expiry)
    }
  }, [selected])

  async function handleSelectContractOption(strikeStr: string, lotCount: number, expiryOverride?: string, optionTypeOverride?: 'CE' | 'PE') {
    setSaving(true)
    setError('')
    setNotice('')
    try {
      const activeExpiry = expiryOverride || selectedExpiry || (expiries[0]?.date) || (() => {
        const today = new Date()
        const day = today.getDay()
        const diff = (4 - day + 7) % 7
        const nextThu = new Date(today)
        nextThu.setDate(today.getDate() + (diff === 0 ? 7 : diff))
        return nextThu.toISOString().split('T')[0]
      })()
      const activeOptionType = optionTypeOverride || (selectedIndex.includes('PE') ? 'PE' : 'CE')

      const master = await request<{ snapshot_id: string; contracts: Contract[] }>('/api/v1/options/simulated-master', {
        method: 'POST',
        body: JSON.stringify({
          reference_spot: strikeStr,
          strike_step: '50',
          lot_size: lotCount * 65,
          expiry: activeExpiry,
          option_type: activeOptionType,
        })
      })
      const targetContract = master.contracts.find((c) => c.is_atm) || master.contracts[0]
      if (targetContract) {
        await request('/api/v1/options/session/contract', {
          method: 'POST',
          body: JSON.stringify({
            snapshot_id: targetContract.snapshot_id,
            instrument_identifier: targetContract.instrument_identifier,
          })
        })
        setNotice(`NIFTY ${strikeStr} ${activeOptionType} (${activeExpiry}) selected.`)
        await refresh()
      }
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to select contract')
    } finally {
      setSaving(false)
    }
  }

  async function saveCapital(event: FormEvent) {
    event.preventDefault()
    await runAction(async () => {
      const body = { total_capital: capitalForm.total_capital, brokerage_per_order: capitalForm.brokerage_per_order || null, transaction_cost_pct: capitalForm.transaction_cost_pct || null }
      await request('/api/v1/portfolio/account', { method: 'PUT', body: JSON.stringify(body) })
    }, 'Portfolio settings saved.')
  }

  async function saveRisk(event?: FormEvent) {
    if (event) event.preventDefault()
    await runAction(() => request('/api/v1/risk/settings', {
      method: 'PUT',
      body: JSON.stringify({
        capital_allocation_pct: riskForm.capital_allocation_pct || null,
        daily_max_loss: riskForm.daily_max_loss || null,
        square_off_time: riskForm.square_off_time,
        stop_loss_pct: Number(riskForm.stop_loss_pct) || 10,
        profit_target_pct: Number(riskForm.profit_target_pct) || 20,
      })
    }), 'Risk settings saved.')
  }

  async function handleConnectBroker(event: FormEvent) {
    event.preventDefault()
    if (!connectingBroker) return
    await runAction(async () => {
      await request(`/api/v1/brokers/${connectingBroker}/connect`, {
        method: 'POST',
        body: JSON.stringify(brokerCreds),
      })
      setConnectingBroker(null)
      setBrokerCreds({ api_key: '', client_code: '', password: '', totp: '', api_secret: '', request_token: '' })
    }, `Connected to ${connectingBroker.replace('_', ' ')} successfully.`)
  }

  async function handleDisconnectBroker(b: BrokerType) {
    await runAction(() => request(`/api/v1/brokers/${b}/disconnect`, { method: 'POST' }), `Disconnected ${b.replace('_', ' ')}.`)
  }

  async function handleTestBroker(b: BrokerType) {
    await runAction(() => request(`/api/v1/brokers/${b}/test-connection`, { method: 'POST' }), `Connection handshake verified for ${b.replace('_', ' ')}.`)
  }

  async function handleSetActiveBroker(b: BrokerType) {
    await runAction(() => request('/api/v1/brokers/active', { method: 'PUT', body: JSON.stringify({ broker: b }) }), `Active execution broker set to ${b.replace('_', ' ')}.`)
  }

  async function handleToggleLiveMode(enable: boolean) {
    if (enable) {
      const ok = window.confirm('CAUTION: Enabling LIVE mode allows the algorithm to place REAL orders using real funds on the selected broker. Proceed?')
      if (!ok) return
      await runAction(() => request('/api/v1/brokers/live/enable', { method: 'PUT', body: JSON.stringify({ confirmation: true }) }), 'Live trading enabled.')
    } else {
      await runAction(() => request('/api/v1/brokers/live/disable', { method: 'PUT' }), 'Reverted to safe PAPER mode.')
    }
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
        setTimeout(async () => {
          try {
            const st = await request<{ running: boolean; connected: boolean; total_ticks: number; nifty_ltp: string | null; last_error: string | null }>('/api/v1/market-data/angel-one/feed-status')
            setFeedStatus(st)
          } catch { /* ignore */ }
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
    try {
      await request('/api/v1/market-data/angel-one/stop-feed', { method: 'POST' })
      setFeedStatus(prev => prev ? { ...prev, running: false, connected: false } : null)
      setNotice('Live feed stopped.')
    } catch (err) {
      setError(err instanceof Error ? err.message : 'Failed to stop live feed')
    }
  }

  const nav: Array<[Page, string, string]> = [
    ['overview', 'Overview', '⌂'],
    ['chart', 'Live chart', '⌁'],
    ['daily_scanner', 'Daily Scanner', '🔍'],
    ['brokers', 'Multi-Broker', '⚡'],
    ['strategy', 'Strategy', '⌘'],
    ['system', 'System & logs', '⋯'],
  ]

  const pageTitle = (p: Page): string => {
    switch (p) {
      case 'overview': return 'Trading overview'
      case 'chart': return 'Live chart'
      case 'contracts': return 'ATM CE selection'
      case 'positions': return 'Positions'
      case 'orders': return 'Order history'
      case 'trades': return 'Trade history'
      case 'daily_scanner': return 'Daily Pattern Scanner'
      case 'brokers': return 'Multi-Broker'
      case 'strategy': return 'Strategy'
      case 'system': return 'System & logs'
      default: return 'Overview'
    }
  }

  return <div className="app-shell">
    <aside className="sidebar">
      <div className="brand"><span className="brand-mark">N</span><span>NIFTY<span className="brand-sub">SYSTEM DESK</span></span></div>
      <div className="session-label">MULTI-BROKER TRADING · INDIA</div>
      <nav aria-label="Dashboard pages">{nav.map(([key, label, icon]) => <button key={key} title={label} aria-label={label} aria-current={page === key ? 'page' : undefined} className={`nav-item ${page === key ? 'active' : ''}`} onClick={() => { setPage(key); setError(''); setNotice('') }}><span className="nav-icon" aria-hidden="true">{icon}</span>{label}</button>)}</nav>
      <div className="side-bottom">
        <div style={{ display: 'flex', alignItems: 'center', gap: '6px', marginBottom: '3px' }}>
          <span className={`tiny-dot ${health?.status === 'ok' ? 'on' : ''}`} />
          <span style={{ fontSize: '11px', fontWeight: 600 }}>API {health?.status === 'ok' ? 'CONNECTED' : 'CHECKING'}</span>
        </div>
        <div style={{ display: 'flex', alignItems: 'center', gap: '6px', color: feedStatus?.connected ? '#a3e635' : '#f59e0b', fontSize: '10px' }}>
          <span className={`tiny-dot ${feedStatus?.connected ? 'on' : ''}`} style={{ width: '6px', height: '6px' }} />
          <span>{feedStatus?.connected ? 'LIVE FEED ACTIVE' : feedStatus?.running ? 'CONNECTING…' : 'SMART FEED READY'}</span>
        </div>
        <small style={{ color: '#6b7280', display: 'block', marginTop: '3px' }}>{multiBrokers?.live_trading_enabled ? 'LIVE ORDERS ARMED' : 'Paper mode active'}</small>
      </div>
    </aside>
    <main className="main-area">
      <header className="topbar"><div><span className="crumb">WORKSPACE /</span> {pageTitle(page)}</div><div className="top-actions"><span className="account-label">{user.full_name} · {user.client_id}</span><div className={`mode-switch-control ${multiBrokers?.live_trading_enabled ? 'is-live' : 'is-paper'}`}><div className="mode-toggle-group"><button type="button" className={`mode-toggle-btn ${!multiBrokers?.live_trading_enabled ? 'active-paper' : ''}`} onClick={() => { if (multiBrokers?.live_trading_enabled) void handleToggleLiveMode(false) }} title="Switch to safe Paper Trading mode"><i className="mode-indicator" /> PAPER</button><div className="mode-toggle-track" onClick={() => void handleToggleLiveMode(!multiBrokers?.live_trading_enabled)} title={multiBrokers?.live_trading_enabled ? 'Click to switch to safe Paper Mode' : 'Click to switch to Live Mode'} role="switch" aria-checked={Boolean(multiBrokers?.live_trading_enabled)} tabIndex={0} onKeyDown={(e) => { if (e.key === 'Enter' || e.key === ' ') { e.preventDefault(); void handleToggleLiveMode(!multiBrokers?.live_trading_enabled) } }}><div className={`mode-toggle-thumb ${multiBrokers?.live_trading_enabled ? 'thumb-live' : 'thumb-paper'}`} /></div><button type="button" className={`mode-toggle-btn ${multiBrokers?.live_trading_enabled ? 'active-live' : ''}`} onClick={() => { if (!multiBrokers?.live_trading_enabled) void handleToggleLiveMode(true) }} title="Switch to Live Real Money Trading"><i className="mode-indicator" /> LIVE</button></div><span className="route-tag">ROUTE: {(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</span></div><button className="icon-button" onClick={() => void refresh()} aria-label="Refresh dashboard" title="Refresh">↻</button><button className="signout-button" onClick={() => { void request('/api/v1/auth/logout', { method: 'POST' }).catch(() => undefined).finally(() => { try { localStorage.clear(); sessionStorage.clear(); } catch {} document.cookie = 'nifty_csrf=; Path=/; Expires=Thu, 01 Jan 1970 00:00:01 GMT;'; document.cookie = 'nifty_logged_in=; Path=/; Expires=Thu, 01 Jan 1970 00:00:01 GMT;'; onSignOut() }) }}>Sign out</button><span className="date-label">{new Date().toLocaleDateString('en-IN', { weekday: 'short', day: '2-digit', month: 'short', year: 'numeric' })}</span></div></header>
      <section className="content">
        <div className="page-heading"><div><p className="eyebrow">NIFTY OPTIONS · INTRADAY</p><h1>{pageTitle(page)}</h1><p className="subheading">{page === 'overview' ? 'Your paper trading workspace at a glance.' : `Review ${pageTitle(page).toLowerCase()} from the connected system.`}</p></div><div className="algo-state"><span className={`state-indicator ${automationStatus?.automation === 'active' ? 'active' : ''}`} /><span style={{ fontWeight: 600, color: automationStatus?.automation === 'active' ? '#a3e635' : '#f59e0b' }}>{automationStatus?.automation === 'active' ? 'ALGO ACTIVE' : 'ALGO STOPPED'}</span>{automationStatus?.automation === 'active' ? (<button className="secondary-button" style={{ padding: '6px 14px', fontSize: '11px', borderRadius: '4px' }} disabled={saving} onClick={() => void runAction(() => request('/api/v1/strategy/automation/stop', { method: 'POST' }), 'Algo paused.')} title="Pause automated strategy execution">Pause Algo</button>) : (<div style={{ display: 'flex', gap: '8px' }}><button className="primary-button start-button" disabled={!automationStatus?.start_enabled || saving} onClick={() => void runAction(() => request('/api/v1/strategy/automation/start', { method: 'POST' }), 'Algo started with live data feed.')} title={automationStatus?.reason ?? 'Checking automation readiness'}>Start Algo</button><button type="button" className="secondary-button" style={{ padding: '6px 12px', fontSize: '11px', borderRadius: '4px', borderColor: '#3b82f6', color: '#60a5fa' }} disabled={saving} onClick={() => void runAction(async () => { await request('/api/v1/strategy/three-candle/simulate-entry', { method: 'POST' }); setOverviewTab('position'); await refresh(); }, '3-Candle strategy breakout confirmed! Virtual BUY order filled.')} title="Execute strategy buy entry according to 3-candle breakout">⚡ Test Breakout BUY</button></div>)}<small>{automationStatus?.reason ?? 'Checking automation readiness'}</small></div></div>
        {(error || notice) && <div className={`message ${error ? 'error' : 'success'}`} role="status">{error || notice}<button onClick={() => { setError(''); setNotice('') }} aria-label="Dismiss">×</button></div>}
        {page === 'overview' && <>
          <section className="metric-grid">
            <Metric label="DAILY P&L" value={money(portfolio?.daily_pnl ?? null)} detail={portfolio?.cost_estimate_configured ? 'Net of estimated costs' : 'Cost rates not configured'} positive={Number(portfolio?.daily_pnl ?? 0) >= 0} />
            <Metric label="AVAILABLE CAPITAL" value={money(portfolio?.available_capital ?? null)} detail={portfolio?.total_capital ? `₹${Number(portfolio.used_capital).toLocaleString('en-IN')} currently used` : 'Default ₹1,00,000'} />
            {(() => {
              const activeExpObj = expiries.find((e) => e.date === selectedExpiry) || expiries[0]
              return (
                <article className="metric-card expiry-metric-card" style={{ display: 'flex', flexDirection: 'column', justifyContent: 'space-between' }}>
                  <div className="metric-top">
                    <span>NIFTY EXPIRY</span>
                    <span className="tag lime" style={{ fontSize: '9px', padding: '1px 6px', textTransform: 'uppercase', letterSpacing: '0.04em' }}>
                      {activeExpObj?.type ?? 'LIVE'}
                    </span>
                  </div>
                  <div style={{ marginTop: '2px', marginBottom: '2px' }}>
                    <select
                      value={selectedExpiry || activeExpObj?.date || ''}
                      onChange={(e) => {
                        const val = e.target.value
                        setSelectedExpiry(val)
                        void handleSelectContractOption(selectedStrike, selectedLots, val)
                      }}
                      aria-label="Select NIFTY Expiry Date"
                      style={{
                        width: '100%',
                        background: '#121927',
                        border: '1px solid #2a374a',
                        borderRadius: '6px',
                        color: '#bed58b',
                        fontFamily: "'DM Sans', sans-serif",
                        fontSize: '15px',
                        fontWeight: 700,
                        padding: '6px 8px',
                        cursor: 'pointer',
                        outline: 'none',
                      }}
                    >
                      {expiries.map((exp) => (
                        <option key={exp.date} value={exp.date} style={{ background: '#0b0f17', color: '#e8edf4' }}>
                          {exp.display} {exp.is_current ? '★ (Next Expiry)' : ''} · {exp.type}
                        </option>
                      ))}
                    </select>
                  </div>
                  <small style={{ color: '#8899aa', fontSize: '11px', display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginTop: '2px' }}>
                    <span>{activeExpObj ? `${activeExpObj.days_to_expiry} days to expiry` : 'Live market expiry'}</span>
                    <strong style={{ color: '#38bdf8', fontWeight: 600 }}>NSE F&O</strong>
                  </small>
                </article>
              )
            })()}
            <Metric label="WIN RATE" value={portfolio?.win_rate_pct == null ? '—' : `${portfolio.win_rate_pct}%`} detail={`${portfolio?.winning_trades ?? 0} wins · ${portfolio?.losing_trades ?? 0} losses`} />
          </section>
          {(() => {
            const strikeOptions: number[] = []
            for (let s = 23500; s <= 26500; s += 50) {
              strikeOptions.push(s)
            }
            const currentSpot = feedStatus?.nifty_ltp ? Number(feedStatus.nifty_ltp) : (niftyLtp ? Number(niftyLtp) : null)
            const atmStrike = currentSpot ? Math.round(currentSpot / 50) * 50 : 25850
            const isPE = selectedIndex.includes('PE')
            const liveOptionRate = feedStatus?.option_ltp ? Number(feedStatus.option_ltp).toFixed(2) : (optionLtp ? Number(optionLtp).toFixed(2) : '')
            const activeRate = customRate !== '' ? customRate : liveOptionRate

            return (
              <section className="contract-control-grid">
                {/* 1. INDEX */}
                <article className="contract-control-card">
                  <div className="control-header">
                    <span className="eyebrow">INDEX</span>
                    <span className="tiny-dot on" title="Live Index" />
                  </div>
                  <div>
                    <select
                      value={selectedIndex}
                      onChange={(e) => {
                        const val = e.target.value
                        setSelectedIndex(val)
                        const opt = val.includes('PE') ? 'PE' : 'CE'
                        void handleSelectContractOption(selectedStrike, selectedLots, selectedExpiry, opt)
                      }}
                      aria-label="Select Index"
                    >
                      <option value="NIFTY CE">NIFTY CE</option>
                      <option value="NIFTY PE">NIFTY PE</option>
                    </select>
                  </div>
                  <div className="control-footer">
                    <span>Spot LTP:</span>
                    <strong>
                      {currentSpot != null
                        ? `₹${currentSpot.toLocaleString('en-IN', { minimumFractionDigits: 2 })}`
                        : 'Fetching Live Spot…'}
                    </strong>
                  </div>
                  <small style={{ color: '#586578', fontSize: '9px', marginTop: '4px', display: 'block' }}>
                    {isPE ? 'Put Option · PE' : 'Call Option · CE'}
                  </small>
                </article>

                {/* 2. STRIKE */}
                <article className="contract-control-card">
                  <div className="control-header">
                    <span className="eyebrow">STRIKE</span>
                    <span className="tag lime" style={{ fontSize: '8px', padding: '2px 5px' }}>
                      {selected?.contract.strike_price && Math.round(Number(selected.contract.strike_price)) === Number(selectedStrike)
                        ? 'ACTIVE'
                        : 'ATM'}
                    </span>
                  </div>
                  <div>
                    <select
                      value={selectedStrike}
                      onChange={(e) => {
                        const val = e.target.value
                        setSelectedStrike(val)
                        void handleSelectContractOption(val, selectedLots)
                      }}
                      aria-label="Select Strike"
                    >
                      {strikeOptions.map((st) => (
                        <option key={st} value={st}>
                          {st} {st === atmStrike ? '★ (ATM)' : ''}
                        </option>
                      ))}
                    </select>
                  </div>
                  <div className="control-footer">
                    <span>Interval: 50 pts</span>
                    <button
                      type="button"
                      className="text-action"
                      style={{ fontSize: '10px' }}
                      disabled={saving}
                      onClick={() => void handleSelectContractOption(selectedStrike, selectedLots)}
                    >
                      {saving ? 'Saving…' : 'Apply Strike ↻'}
                    </button>
                  </div>
                  <small style={{ color: '#586578', fontSize: '9px', marginTop: '4px', display: 'block', overflow: 'hidden', textOverflow: 'ellipsis', whiteSpace: 'nowrap' }}>
                    {selected?.contract.instrument_identifier ?? (expiries[0] ? `NIFTY${(selectedExpiry || expiries[0].date).replaceAll('-', '').slice(2)}${selectedStrike}${isPE ? 'PE' : 'CE'}` : `NIFTY ${selectedStrike} ${isPE ? 'PE' : 'CE'}`)}
                  </small>
                </article>

                {/* 3. RATE */}
                <article className="contract-control-card">
                  <div className="control-header">
                    <span className="eyebrow">RATE</span>
                    <span className="tag lime" style={{ fontSize: '8px', padding: '2px 5px' }}>
                      {feedStatus?.connected || (activeRate && activeRate !== '—') ? '● LIVE LTP' : 'EST. RATE'}
                    </span>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
                    <input
                      type="number"
                      step="0.05"
                      value={activeRate}
                      onChange={(e) => setCustomRate(e.target.value)}
                      placeholder="Live Rate"
                      style={{
                        flex: 1,
                        color: '#bed58b',
                        fontFamily: "'DM Mono', monospace",
                        fontSize: '15px',
                        fontWeight: 700,
                      }}
                      aria-label="Option Rate"
                    />
                    {customRate !== '' && (
                      <button
                        type="button"
                        className="icon-button"
                        title="Reset to market rate"
                        onClick={() => setCustomRate('')}
                        style={{ height: '38px', width: '38px', fontSize: '12px' }}
                      >
                        ↺
                      </button>
                    )}
                  </div>
                  <div className="control-footer">
                    <span>Order Value:</span>
                    <strong>
                      {activeRate && !isNaN(Number(activeRate))
                        ? `₹${(Number(activeRate) * selectedLots * 65).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
                        : '—'}
                    </strong>
                  </div>
                  <small style={{ color: '#586578', fontSize: '9px', marginTop: '4px', display: 'block' }}>
                    {isPE ? 'Live PE Market Premium · SmartAPI' : 'Live CE Market Premium · SmartAPI'}
                  </small>
                </article>

                {/* 4. LOT */}
                <article className="contract-control-card">
                  <div className="control-header">
                    <span className="eyebrow">LOT</span>
                    <span className="tag" style={{ fontSize: '8px', padding: '2px 5px' }}>SIZE: 65</span>
                  </div>
                  <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
                    <button
                      type="button"
                      className="icon-button"
                      title="Decrease 1 lot"
                      disabled={selectedLots <= 1}
                      onClick={() => {
                        const val = Math.max(1, selectedLots - 1)
                        setSelectedLots(val)
                        void handleSelectContractOption(selectedStrike, val)
                      }}
                      style={{ height: '38px', width: '38px', fontSize: '16px' }}
                    >
                      −
                    </button>
                    <input
                      type="number"
                      min="1"
                      step="1"
                      value={selectedLots}
                      onChange={(e) => {
                        const val = Math.max(1, parseInt(e.target.value) || 1)
                        setSelectedLots(val)
                      }}
                      onBlur={() => {
                        void handleSelectContractOption(selectedStrike, selectedLots)
                      }}
                      onKeyDown={(e) => {
                        if (e.key === 'Enter') {
                          e.preventDefault()
                          void handleSelectContractOption(selectedStrike, selectedLots)
                        }
                      }}
                      placeholder="Enter lots"
                      style={{
                        flex: 1,
                        color: '#bed58b',
                        fontFamily: "'DM Mono', monospace",
                        fontSize: '15px',
                        fontWeight: 700,
                        textAlign: 'center',
                      }}
                      aria-label="Manual Lot Count"
                    />
                    <button
                      type="button"
                      className="icon-button"
                      title="Increase 1 lot"
                      onClick={() => {
                        const val = selectedLots + 1
                        setSelectedLots(val)
                        void handleSelectContractOption(selectedStrike, val)
                      }}
                      style={{ height: '38px', width: '38px', fontSize: '16px' }}
                    >
                      +
                    </button>
                  </div>
                  <div className="control-footer">
                    <span>Total Qty:</span>
                    <strong style={{ color: '#e8edf4' }}>{selectedLots * 65} units</strong>
                  </div>
                  <small style={{ color: '#586578', fontSize: '9px', marginTop: '4px', display: 'block' }}>1 Lot = 65 units · Manually editable</small>
                </article>
              </section>
            )
          })()}
          {portfolio?.open_positions && portfolio.open_positions.length > 0 && (
            <div className="active-position-banner" style={{ marginBottom: '16px', padding: '14px 18px', background: 'rgba(163, 230, 53, 0.08)', border: '1px solid #a3e635', borderRadius: '8px', display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '10px' }}>
              <div style={{ display: 'flex', alignItems: 'center', gap: '12px', flexWrap: 'wrap' }}>
                <span className="tag lime" style={{ fontSize: '10px', padding: '3px 8px' }}>● LIVE POSITION ACTIVE</span>
                <strong style={{ fontSize: '15px', color: '#bed58b' }}>{portfolio.open_positions[0].instrument_identifier}</strong>
                <span style={{ color: '#9ca3af', fontSize: '12px' }}>Qty: <strong style={{ color: '#fff' }}>{portfolio.open_positions[0].quantity}</strong></span>
                <span style={{ color: '#9ca3af', fontSize: '12px' }}>Avg Entry: <strong style={{ color: '#fff' }}>{money(portfolio.open_positions[0].average_entry_price)}</strong></span>
                <span style={{ color: '#9ca3af', fontSize: '12px' }}>SL (C2 Low): <strong style={{ color: '#ef4444' }}>{money(portfolio.open_positions[0].stop_loss_price)}</strong></span>
                <span style={{ color: '#9ca3af', fontSize: '12px' }}>Target (+80%): <strong style={{ color: '#a3e635' }}>{money(portfolio.open_positions[0].target_price)}</strong></span>
                <span style={{ color: '#9ca3af', fontSize: '12px' }}>Unrealized P&amp;L: <strong className={Number(portfolio.unrealized_pnl ?? 0) >= 0 ? 'positive' : 'negative'} style={{ fontSize: '14px' }}>{money(portfolio.unrealized_pnl)}</strong></span>
              </div>
              <div style={{ display: 'flex', gap: '8px' }}>
                <button
                  type="button"
                  className="primary-button"
                  style={{ padding: '6px 12px', fontSize: '11px', borderRadius: '4px' }}
                  onClick={() => setOverviewTab('position')}
                >
                  View Position Tab
                </button>
                <button
                  type="button"
                  className="danger-button"
                  style={{ padding: '6px 12px', fontSize: '11px', borderRadius: '4px' }}
                  disabled={saving}
                  onClick={() => {
                    if (window.confirm('Are you sure you want to square off the active position at market price?')) {
                      void runAction(async () => {
                        await request('/api/v1/paper/positions/exit', { method: 'POST' })
                        await refresh()
                      }, 'Position squared off at market price.')
                    }
                  }}
                >
                  Square Off
                </button>
              </div>
            </div>
          )}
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
                      Order {orders.length > 0 && <span className="tab-pill">{orders.length}</span>}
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
                    if (overviewTab === 'order') setPage('orders')
                    else if (overviewTab === 'position') setPage('positions')
                    else setPage('brokers')
                  }}
                >
                  {overviewTab === 'order' ? 'View all orders →' : overviewTab === 'position' ? 'View positions →' : 'Broker accounts →'}
                </button>
              </div>

              {overviewTab === 'order' && <OrdersTable rows={orders.slice(0, 5)} />}

              {overviewTab === 'position' && (
                portfolio?.open_positions.length ? (
                  <div className="position-grid" style={{ marginTop: '6px' }}>
                    {portfolio.open_positions.map((p) => (
                      <div className="position-card" key={p.id}>
                        <div className="position-title" style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                          <div style={{ display: 'flex', alignItems: 'center', gap: '8px' }}>
                            <strong>{p.instrument_identifier}</strong>
                            <span className="tag lime">OPEN</span>
                            <span className="tag" style={{ fontSize: '9px', background: 'rgba(56, 189, 248, 0.1)', color: '#38bdf8' }}>VIRTUAL</span>
                          </div>
                          <button
                            type="button"
                            className="danger-button"
                            style={{ padding: '4px 10px', fontSize: '10px', borderRadius: '4px' }}
                            disabled={saving}
                            onClick={() => {
                              if (window.confirm(`Are you sure you want to close position ${p.instrument_identifier} at market price?`)) {
                                void runAction(async () => {
                                  await request('/api/v1/paper/positions/exit', { method: 'POST' })
                                  await refresh()
                                }, 'Paper position closed successfully at market price.')
                              }
                            }}
                          >
                            Square Off Position
                          </button>
                        </div>
                        <div className="position-stats" style={{ marginTop: '14px', gap: '14px' }}>
                          <span>Quantity<strong>{p.quantity}</strong></span>
                          <span>Avg. entry<strong>{money(p.average_entry_price)}</strong></span>
                          <span>Stop loss<strong>{money(p.stop_loss_price)}</strong></span>
                          <span>Target<strong>{money(p.target_price)}</strong></span>
                          <span>Latest mark<strong>{money(portfolio.latest_mark_price)}</strong></span>
                          <span>Unrealized P&L<strong className={Number(portfolio.unrealized_pnl ?? 0) >= 0 ? 'positive' : 'negative'}>{money(portfolio.unrealized_pnl)}</strong></span>
                        </div>
                        <p className="muted-text" style={{ marginTop: '10px' }}>Opened {dateTime(p.opened_at)} · Monitored by Strategy SL &amp; Target rules.</p>
                      </div>
                    ))}
                  </div>
                ) : (
                  <Empty title="No open position" detail="Positions appear here after an order is executed and filled." />
                )
              )}

              {overviewTab === 'margin' && (
                <div className="margin-desk-view" style={{ marginTop: '6px' }}>
                  <div style={{ display: 'grid', gridTemplateColumns: 'repeat(3, 1fr)', gap: '10px' }}>
                    <div className="metric-card" style={{ padding: '14px 16px', minHeight: 'auto' }}>
                      <span className="eyebrow">AVAILABLE MARGIN</span>
                      <strong style={{ fontSize: '18px', margin: '8px 0 4px', color: '#bed58b', fontFamily: "'DM Mono', monospace" }}>
                        {money(portfolio?.available_capital ?? '100000.00')}
                      </strong>
                      <small style={{ color: '#748196', fontSize: '9px' }}>Free trading cash</small>
                    </div>
                    <div className="metric-card" style={{ padding: '14px 16px', minHeight: 'auto' }}>
                      <span className="eyebrow">USED MARGIN</span>
                      <strong style={{ fontSize: '18px', margin: '8px 0 4px', color: Number(portfolio?.used_capital ?? 0) > 0 ? '#e2bd78' : '#d0d9e5', fontFamily: "'DM Mono', monospace" }}>
                        {money(portfolio?.used_capital ?? '0.00')}
                      </strong>
                      <small style={{ color: '#748196', fontSize: '9px' }}>Blocked in open position</small>
                    </div>
                    <div className="metric-card" style={{ padding: '14px 16px', minHeight: 'auto' }}>
                      <span className="eyebrow">CURRENT EQUITY</span>
                      <strong style={{ fontSize: '18px', margin: '8px 0 4px', color: '#38bdf8', fontFamily: "'DM Mono', monospace" }}>
                        {money(portfolio?.current_equity ?? portfolio?.total_capital ?? '100000.00')}
                      </strong>
                      <small style={{ color: '#748196', fontSize: '9px' }}>Balance + Net P&amp;L</small>
                    </div>
                    <div className="metric-card" style={{ padding: '14px 16px', minHeight: 'auto' }}>
                      <span className="eyebrow">STARTING CAPITAL</span>
                      <strong style={{ fontSize: '18px', margin: '8px 0 4px', color: '#e8edf4', fontFamily: "'DM Mono', monospace" }}>
                        {money(portfolio?.total_capital ?? '100000.00')}
                      </strong>
                      <small style={{ color: '#748196', fontSize: '9px' }}>Allocated virtual fund</small>
                    </div>
                    <div className="metric-card" style={{ padding: '14px 16px', minHeight: 'auto' }}>
                      <span className="eyebrow">TOTAL CHARGES</span>
                      <strong style={{ fontSize: '18px', margin: '8px 0 4px', color: '#e68a82', fontFamily: "'DM Mono', monospace" }}>
                        {money(portfolio?.total_charges ?? portfolio?.brokerage_and_cost_estimate ?? '0.00')}
                      </strong>
                      <small style={{ color: '#748196', fontSize: '9px' }}>Statutory F&amp;O taxes + fees</small>
                    </div>
                    <div className="metric-card" style={{ padding: '14px 16px', minHeight: 'auto' }}>
                      <span className="eyebrow">REALIZED P&amp;L</span>
                      <strong style={{ fontSize: '18px', margin: '8px 0 4px', color: Number(portfolio?.realized_pnl ?? 0) >= 0 ? '#bed58b' : '#e68a82', fontFamily: "'DM Mono', monospace" }}>
                        {money(portfolio?.realized_pnl ?? '0.00')}
                      </strong>
                      <small style={{ color: '#748196', fontSize: '9px' }}>Net of brokerage &amp; taxes</small>
                    </div>
                  </div>
                  <div style={{ marginTop: '12px', display: 'flex', justifyContent: 'space-between', alignItems: 'center', background: '#111720', border: '1px solid #242e3a', borderRadius: '5px', padding: '10px 14px', fontSize: '11px' }}>
                    <div style={{ display: 'flex', gap: '18px' }}>
                      <span>Mode: <strong style={{ color: '#38bdf8' }}>PAPER TRADING (Virtual Funds)</strong></span>
                      <span>Execution Route: <strong style={{ color: '#bed58b' }}>{(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</strong></span>
                      <span>Margin Utilization: <strong style={{ color: '#e8edf4' }}>{portfolio?.total_capital && Number(portfolio.total_capital) > 0 ? `${((Number(portfolio.used_capital) / Number(portfolio.total_capital)) * 100).toFixed(1)}%` : '0.0%'}</strong></span>
                      <span>Win Rate: <strong style={{ color: '#bed58b' }}>{portfolio?.win_rate_pct ? `${portfolio.win_rate_pct}%` : '—'}</strong></span>
                    </div>
                    <button
                      type="button"
                      className="secondary-button"
                      style={{ padding: '4px 10px', fontSize: '10px', borderRadius: '4px', border: '1px solid #475569' }}
                      disabled={saving}
                      onClick={() => {
                        if (window.confirm('Are you sure you want to reset paper trading capital to ₹1,00,000? All active paper positions and orders will be cleared.')) {
                          void runAction(async () => {
                            await request('/api/v1/portfolio/reset-virtual-capital', {
                              method: 'POST',
                              body: JSON.stringify({ confirm: true, starting_capital: 100000.00 }),
                            })
                            await refresh()
                          }, 'Paper trading virtual capital reset to ₹1,00,000.')
                        }
                      }}
                    >
                      Reset Capital (₹1,00,000)
                    </button>
                  </div>
                </div>
              )}
            </article>
            <article className="panel data-panel">
              <div className="panel-head">
                <div>
                  <span className="eyebrow">RISK & SAFETY CONTROLS</span>
                  <h2>Risk guardrails</h2>
                </div>
                <span className="tag lime">STRATEGY DYNAMIC</span>
              </div>
              <form onSubmit={saveRisk} style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '8px', marginTop: '10px' }}>
                <div className="field">
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                    <span>Stop loss</span>
                    <span style={{ fontSize: '10px', color: '#10b981', fontWeight: 600 }}>C2 LOW</span>
                  </div>
                  <input
                    value={
                      automationStatus?.three_candle_setup?.levels?.c2_low_sl
                        ? `₹${automationStatus.three_candle_setup.levels.c2_low_sl} (C2 Low)`
                        : 'C2 Low (Green Setup Candle Low)'
                    }
                    readOnly
                    disabled
                    style={{ background: 'rgba(255,255,255,0.03)', color: '#38bdf8', fontWeight: 600, cursor: 'default' }}
                  />
                </div>
                <div className="field">
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center' }}>
                    <span>Profit target</span>
                    <span style={{ fontSize: '10px', color: '#10b981', fontWeight: 600 }}>80% C2 RANGE</span>
                  </div>
                  <input
                    value={
                      automationStatus?.three_candle_setup?.levels?.target_level
                        ? `₹${automationStatus.three_candle_setup.levels.target_level} (+${automationStatus.three_candle_setup.levels.target_points} pts)`
                        : '(C2 High − C2 Low) × 80%'
                    }
                    readOnly
                    disabled
                    style={{ background: 'rgba(255,255,255,0.03)', color: '#10b981', fontWeight: 600, cursor: 'default' }}
                  />
                </div>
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
                <button className="primary-button" style={{ gridColumn: 'span 1', height: '36px', padding: '0 10px', fontSize: '12px' }} disabled={saving}>
                  {saving ? 'Saving…' : 'Save Risk Rules'}
                </button>
                <button
                  type="button"
                  className={risk?.emergency_stop ? 'secondary-button' : 'danger-button'}
                  style={{ gridColumn: 'span 1', height: '36px', padding: '0 10px', fontSize: '12px' }}
                  disabled={saving}
                  onClick={() => void runAction(() => request('/api/v1/risk/emergency-stop', { method: 'PUT', body: JSON.stringify({ active: !risk?.emergency_stop }) }), risk?.emergency_stop ? 'Emergency stop reset.' : 'Emergency stop activated.')}
                >
                  {risk?.emergency_stop ? 'Reset Emergency' : '⚠ Emergency Stop'}
                </button>
              </form>
              <div className="guardrail-list" style={{ marginTop: '12px' }}>
                <Guard
                  label="Active Stop loss"
                  value={
                    automationStatus?.three_candle_setup?.levels?.c2_low_sl
                      ? `₹${automationStatus.three_candle_setup.levels.c2_low_sl} (C2 Low · Setup Green Candle)`
                      : 'C2 Low (Dynamic · Green Setup Candle Low)'
                  }
                />
                <Guard
                  label="Active Target"
                  value={
                    automationStatus?.three_candle_setup?.levels?.target_level
                      ? `₹${automationStatus.three_candle_setup.levels.target_level} (+${automationStatus.three_candle_setup.levels.target_points} pts · 80% C2 Range)`
                      : '(C2 High − C2 Low) × 80% (Dynamic C2 Range)'
                  }
                />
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
        {page === 'chart' && (
          <div style={{ display: 'flex', flexDirection: 'column', gap: '16px' }}>
            {/* Top Control and Global Status Bar */}
            <div
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                padding: '12px 16px',
                background: '#0d131d',
                border: '1px solid #1e293b',
                borderRadius: '6px',
                flexWrap: 'wrap',
                gap: '12px',
              }}
            >
              <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
                <span className="eyebrow" style={{ color: '#10b981', fontWeight: 700 }}>
                  DUAL LIVE TRADINGVIEW CHARTS
                </span>
                <span style={{ fontSize: '12px', color: '#64748b' }}>|</span>
                <span style={{ fontSize: '11px', color: '#94a3b8' }}>
                  Angel One SmartAPI 5-Minute Strategy Streaming · Asia/Kolkata (IST)
                </span>
              </div>
              <div style={{ display: 'flex', alignItems: 'center', gap: '12px' }}>
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: '6px',
                    fontSize: '11px',
                    padding: '4px 10px',
                    borderRadius: '4px',
                    background: '#16202e',
                    border: '1px solid #28374d',
                    color: '#e2e8f0',
                  }}
                >
                  <span style={{ color: '#94a3b8' }}>Active Route:</span>
                  <strong style={{ color: '#10b981' }}>{(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</strong>
                </div>
                <div
                  style={{
                    display: 'flex',
                    alignItems: 'center',
                    gap: '6px',
                    fontSize: '11px',
                    padding: '4px 10px',
                    borderRadius: '4px',
                    background: '#16202e',
                    border: '1px solid #28374d',
                    color: '#e2e8f0',
                  }}
                >
                  <span style={{ color: '#94a3b8' }}>Selected ATM CE:</span>
                  <strong style={{ color: '#38bdf8' }}>
                    {selectedOptionIdentifier.includes(':') ? selectedOptionIdentifier.split(':').slice(-2).join(' ') : selectedOptionIdentifier}
                  </strong>
                </div>
                <button
                  type="button"
                  className="secondary-button"
                  style={{ padding: '5px 12px', fontSize: '11px', borderRadius: '4px' }}
                  onClick={() => {
                    void fetchChartCandles()
                    setNotice('Refreshed both charts from Angel One feed.')
                  }}
                >
                  ↻ Refresh Charts
                </button>
              </div>
            </div>

            {/* DUAL CHARTS GRID */}
            <div
              style={{
                display: 'grid',
                gridTemplateColumns: 'repeat(auto-fit, minmax(500px, 1fr))',
                gap: '16px',
              }}
            >
              {/* Chart A: NIFTY Underlying Live Chart */}
              <LightweightTradingViewChart
                chartId="nifty-underlying-chart"
                title="Chart A: NIFTY 50 Underlying Index"
                subtitle="NSE Spot Index · 5m Strategy Candles"
                instrumentId="NIFTY 50"
                candles={niftyCandles}
                currentBar={niftyCurrentBar}
                strategyLevels={automationStatus?.three_candle_setup?.levels}
                strategyStatus={{
                  state: automationStatus?.three_candle_setup?.state,
                  status_message: automationStatus?.three_candle_setup?.status_message,
                }}
                liveTick={{
                  ltp: niftyLtp,
                  timestamp: niftyLastTick,
                  volume: niftyVolume,
                }}
                connectionStatus={niftyConnectionStatus}
                countdownSeconds={niftyCountdown}
                height={430}
                isOption={false}
              />

              {/* Chart B: Selected ATM CE Live Premium Chart */}
              <LightweightTradingViewChart
                chartId="selected-atm-ce-chart"
                title={`Chart B: Selected ATM CE Option (${selectedOptionIdentifier.includes(':') ? selectedOptionIdentifier.split(':').slice(-2).join(' ') : selectedOptionIdentifier})`}
                subtitle={`Expiry: ${selected?.contract.expiry ?? (expiries[0]?.label ?? '01 Dec 2026')} · Strike: ₹${selected?.contract.strike_price ?? selectedStrike}`}
                instrumentId={selectedOptionIdentifier}
                candles={optionCandles}
                currentBar={optionCurrentBar}
                liveTick={{
                  ltp: optionLtp,
                  best_bid: optionBid,
                  best_ask: optionAsk,
                  volume: optionVolume,
                  timestamp: optionLastTick,
                }}
                connectionStatus={optionConnectionStatus}
                countdownSeconds={niftyCountdown}
                isLocked={Boolean(automationStatus?.automation === 'RUNNING')}
                height={430}
                isOption={true}
              />
            </div>

            {/* Strategy Reference Legend & Footnote */}
            <div
              style={{
                display: 'flex',
                justifyContent: 'space-between',
                alignItems: 'center',
                padding: '10px 16px',
                background: '#0d131d',
                border: '1px solid #1e293b',
                borderRadius: '6px',
                fontSize: '11px',
                color: '#64748b',
                flexWrap: 'wrap',
                gap: '10px',
              }}
            >
              <div style={{ display: 'flex', gap: '16px', alignItems: 'center' }}>
                <span style={{ color: '#94a3b8', fontWeight: 600 }}>Strategy Reference Lines:</span>
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: '5px' }}>
                  <span style={{ display: 'inline-block', width: '12px', height: '2px', background: '#10b981' }} />
                  <span style={{ color: '#10b981' }}>C2 High (Breakout Trigger)</span>
                </span>
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: '5px' }}>
                  <span style={{ display: 'inline-block', width: '12px', height: '2px', background: '#ef4444' }} />
                  <span style={{ color: '#ef4444' }}>C2 Low (Stop Loss)</span>
                </span>
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: '5px' }}>
                  <span style={{ display: 'inline-block', width: '12px', height: '2px', background: '#06b6d4' }} />
                  <span style={{ color: '#06b6d4' }}>Profit Target (80% C2 Range)</span>
                </span>
                <span style={{ display: 'inline-flex', alignItems: 'center', gap: '5px' }}>
                  <span style={{ display: 'inline-block', width: '12px', height: '2px', background: '#f59e0b' }} />
                  <span style={{ color: '#f59e0b' }}>C1 High (Invalidation Level)</span>
                </span>
              </div>
              <div style={{ fontFamily: "'DM Mono', monospace", color: '#475569' }}>
                Timezone: Asia/Kolkata (UTC+5:30) · Safe PAPER Mode Active
              </div>
            </div>
          </div>
        )}
        {page === 'contracts' && <>
          <section className="panel full-panel live-contract-panel">
            <div className="panel-head"><div><span className="eyebrow">LIVE CONTRACT MASTER</span><h2>Manual ATM CE selection</h2><p className="subheading">Expiry, spot and instrument details will come only from the configured live market data API.</p></div><span className="tag disconnected">LIVE DATA NOT CONNECTED</span></div>
            <div className="live-status-banner"><span className="state-indicator"/><div><strong>LIVE DATA NOT CONNECTED</strong><p>{liveProvider.message}</p></div></div>
            <div className="form-grid live-fields">
              <label className="field"><span>Live NIFTY spot</span><input value="Unavailable" disabled readOnly /></label>
              <label className="field"><span>Expiry date</span><select disabled defaultValue=""><option value="">Waiting for live API</option></select></label>
              <label className="field"><span>ATM CE contract</span><select disabled defaultValue=""><option value="">Waiting for expiry selection</option></select></label>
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
        {page === 'positions' && <section className="panel full-panel"><div className="panel-head"><div><span className="eyebrow">PAPER PORTFOLIO</span><h2>Active positions</h2></div><span className="tag">{portfolio?.open_positions.length ?? 0} / 1 OPEN</span></div>{portfolio?.open_positions.length ? <div className="position-grid">{portfolio.open_positions.map((p) => <div className="position-card" key={p.id}><div className="position-title"><strong>{p.instrument_identifier}</strong><span className="tag lime">OPEN</span></div><div className="position-stats"><span>Quantity<strong>{p.quantity}</strong></span><span>Avg. entry<strong>{money(p.average_entry_price)}</strong></span><span>Stop loss<strong>{money(p.stop_loss_price)}</strong></span><span>Target<strong>{money(p.target_price)}</strong></span><span>Latest mark<strong>{money(portfolio.latest_mark_price)}</strong></span><span>Unrealized P&L<strong className={Number(portfolio.unrealized_pnl ?? 0) >= 0 ? 'positive' : 'negative'}>{money(portfolio.unrealized_pnl)}</strong></span></div><p className="muted-text">Opened {dateTime(p.opened_at)} · exits are monitored by the paper execution service.</p></div>)}</div> : <Empty title="No open position" detail="Positions appear here after a paper order is explicitly filled." />}</section>}
        {page === 'orders' && <section className="panel full-panel"><div className="panel-head"><div><span className="eyebrow">ORDER EXECUTION ROUTE: {(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</span><h2>Order history</h2></div><span className="tag">{orders.length} RECORDS</span></div><OrdersTable rows={orders} broker={multiBrokers?.selected_broker} expanded /></section>}
        {page === 'trades' && <section className="panel full-panel"><div className="panel-head"><div><span className="eyebrow">RECONCILED TRADES · ROUTE: {(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</span><h2>Trade history</h2></div><span className="tag">{trades.length} RECORDS</span></div>{trades.length ? <div className="table-wrap"><table><thead><tr><th>Instrument</th><th>Broker</th><th>Status</th><th>Qty</th><th>Entry</th><th>Exit</th><th>Gross P&L</th><th>Costs</th><th>Net P&L</th><th>Opened</th></tr></thead><tbody>{trades.map((t) => <tr key={t.id}><td className="mono">{t.instrument_identifier}</td><td><span className="tag lime">{(multiBrokers?.selected_broker ?? 'ANGEL_ONE').replace('_', ' ')}</span></td><td><Status value={t.status} /></td><td>{t.exit_quantity}/{t.entry_quantity}</td><td>{money(t.average_entry_price)}</td><td>{money(t.average_exit_price)}</td><td>{money(t.gross_realized_pnl)}</td><td>{money(t.transaction_costs)}</td><td className={Number(t.net_realized_pnl) >= 0 ? 'positive' : 'negative'}>{money(t.net_realized_pnl)}</td><td>{dateTime(t.opened_at)}</td></tr>)}</tbody></table></div> : <Empty title="No trades recorded" detail="Filled positions will be listed here when they are closed." />}</section>}
        {page === 'daily_scanner' && (
          <div className="daily-scanner-page">
            {/* STRICT GUARDRAIL BANNER */}
            <div style={{
              background: '#131b14',
              border: '1px solid #2d4a22',
              borderRadius: '8px',
              padding: '16px 20px',
              marginBottom: '20px',
              display: 'flex',
              justifyContent: 'space-between',
              alignItems: 'center',
            }}>
              <div>
                <span className="eyebrow" style={{ color: '#a3e635' }}>INDEPENDENT SIGNAL GENERATION ENGINE · STRATEGY: {scannerSummary?.strategy_version ?? 'DAILY_THREE_CANDLE_BREAKOUT_V1'}</span>
                <h3 style={{ margin: '4px 0', fontSize: '15px', color: '#f3f4f6' }}>
                  NSE Equity & F&O Daily Chart Pattern Scanner
                </h3>
                <p className="subheading" style={{ margin: 0, fontSize: '11px', color: '#9ca3af' }}>
                  Identifies completed 1-Day bullish three-candle setups across eligible NSE stocks. This module is technically isolated from broker execution. <strong>NO TRADES OR BROKER ORDERS WILL EVER BE EXECUTED BY THIS MODULE.</strong>
                </p>
              </div>
              <div style={{ display: 'flex', gap: '10px' }}>
                <button
                  className="secondary-button"
                  style={{ padding: '8px 14px', fontSize: '12px' }}
                  disabled={isSyncingUniverse}
                  onClick={() => void handleSyncUniverse()}
                  title="Download and update universe from Angel One instrument master"
                >
                  {isSyncingUniverse ? 'Syncing…' : '↻ Sync Universe'}
                </button>
                <button
                  className="primary-button"
                  style={{ padding: '8px 16px', fontSize: '12px' }}
                  disabled={isScanning}
                  onClick={() => void handleRunDailyScan()}
                  title="Run 1-Day pattern scanner across all eligible stocks"
                >
                  {isScanning ? 'Scanning…' : '▶ Run Daily Scan'}
                </button>
              </div>
            </div>

            {/* METRICS ROW */}
            <div className="metric-grid" style={{ gridTemplateColumns: 'repeat(auto-fit, minmax(160px, 1fr))', marginBottom: '20px' }}>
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
                <span className="eyebrow">VALID SETUPS</span>
                <strong style={{ color: '#60a5fa' }}>{scannerSummary?.valid_setups_count ?? 0}</strong>
                <small>Day 2 Green Close Confirmed</small>
              </div>
              <div className="metric-card">
                <span className="eyebrow">BUY SIGNALS</span>
                <strong style={{ color: '#a3e635' }}>{scannerSummary?.buy_signals_count ?? 0}</strong>
                <small>Day 3 Breakout Generated</small>
              </div>
              <div className="metric-card">
                <span className="eyebrow">ACTIVE SIGNALS</span>
                <strong style={{ color: '#f59e0b' }}>{scannerSummary?.active_signals_count ?? 0}</strong>
                <small>Monitoring Day 3 / SL</small>
              </div>
              <div className="metric-card">
                <span className="eyebrow">SL TRIGGERED</span>
                <strong style={{ color: '#ef4444' }}>{scannerSummary?.sl_triggered_count ?? 0}</strong>
                <small>&lt; D2_LOW (Informational)</small>
              </div>
              <div className="metric-card">
                <span className="eyebrow">EXPIRED SETUPS</span>
                <strong style={{ color: '#6b7280' }}>{scannerSummary?.expired_setups_count ?? 0}</strong>
                <small>No Day 3 Breakout</small>
              </div>
            </div>

            {/* FILTER & SEARCH BAR */}
            <section className="panel full-panel">
              <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', flexWrap: 'wrap', gap: '12px', marginBottom: '16px' }}>
                <div style={{ display: 'flex', gap: '8px' }}>
                  <button
                    type="button"
                    className={`nav-item ${scannerActiveTab === 'signals' ? 'active' : ''}`}
                    style={{ padding: '6px 14px', borderRadius: '4px', fontSize: '12px' }}
                    onClick={() => setScannerActiveTab('signals')}
                  >
                    Signals & Setups ({scannerSignals.length})
                  </button>
                  <button
                    type="button"
                    className={`nav-item ${scannerActiveTab === 'universe' ? 'active' : ''}`}
                    style={{ padding: '6px 14px', borderRadius: '4px', fontSize: '12px' }}
                    onClick={() => setScannerActiveTab('universe')}
                  >
                    Eligible Stocks Universe ({scannerInstruments.length})
                  </button>
                </div>

                <div style={{ display: 'flex', gap: '10px', alignItems: 'center' }}>
                  {/* Search box */}
                  <input
                    type="text"
                    value={scannerSearch}
                    onChange={(e) => setScannerSearch(e.target.value)}
                    placeholder="Search stock symbol or name…"
                    style={{
                      height: '32px',
                      background: '#111820',
                      border: '1px solid #303a48',
                      borderRadius: '4px',
                      color: '#dce3ec',
                      padding: '0 10px',
                      fontSize: '12px',
                      minWidth: '220px',
                    }}
                  />
                  {/* Segment filter */}
                  <select
                    value={scannerSegment}
                    onChange={(e) => setScannerSegment(e.target.value as any)}
                    style={{
                      height: '32px',
                      background: '#111820',
                      border: '1px solid #303a48',
                      borderRadius: '4px',
                      color: '#dce3ec',
                      padding: '0 8px',
                      fontSize: '12px',
                    }}
                  >
                    <option value="ALL">All Segments</option>
                    <option value="NSE_EQ">NSE Equity</option>
                    <option value="NSE_FNO">NSE F&O Underlyings</option>
                    <option value="BOTH">Both (EQ + F&O)</option>
                  </select>

                  {/* Status filter (only for signals tab) */}
                  {scannerActiveTab === 'signals' && (
                    <select
                      value={scannerStatusFilter}
                      onChange={(e) => setScannerStatusFilter(e.target.value)}
                      style={{
                        height: '32px',
                        background: '#111820',
                        border: '1px solid #303a48',
                        borderRadius: '4px',
                        color: '#dce3ec',
                        padding: '0 8px',
                        fontSize: '12px',
                      }}
                    >
                      <option value="ALL">All Signal Statuses</option>
                      <option value="BUY_SIGNAL_GENERATED">BUY Signals</option>
                      <option value="SIGNAL_ACTIVE">Active</option>
                      <option value="STOP_LOSS_TRIGGERED">Stop Loss Triggered</option>
                      <option value="EXPIRED">Expired</option>
                      <option value="INVALIDATED">Invalidated</option>
                    </select>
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
                <div>
                  {scannerSignals.length > 0 ? (
                    <div className="table-wrap">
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
                                  <div style={{ fontSize: '10px', color: '#6b7280' }}>{sig.company_name}</div>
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
                                      background: isBuy ? 'rgba(163, 230, 53, 0.15)' : isSl ? 'rgba(239, 68, 68, 0.15)' : 'rgba(107, 114, 128, 0.15)',
                                      color: isBuy ? '#a3e635' : isSl ? '#ef4444' : '#9ca3af',
                                      border: `1px solid ${isBuy ? '#4d7c0f' : isSl ? '#991b1b' : '#374151'}`,
                                      fontWeight: 600,
                                    }}
                                  >
                                    {sig.status.replaceAll('_', ' ')}
                                  </span>
                                </td>
                                <td style={{ fontSize: '11px', color: '#9ca3af' }}>{dateTime(sig.signal_timestamp)}</td>
                                <td style={{ fontSize: '11px' }}>
                                  <span style={{ color: '#ef4444' }}>{sig.d1_date}</span>
                                  <div style={{ fontSize: '9px', color: '#6b7280' }}>H: {money(sig.d1_high)} · L: {money(sig.d1_low)}</div>
                                </td>
                                <td style={{ fontSize: '11px' }}>
                                  <span style={{ color: '#10b981' }}>{sig.d2_date}</span>
                                  <div style={{ fontSize: '9px', color: '#6b7280' }}>H: {money(sig.d2_high)} · L: {money(sig.d2_low)}</div>
                                </td>
                                <td>
                                  <strong style={{ color: '#10b981' }}>≥ {money(sig.entry_trigger_price)}</strong>
                                </td>
                                <td>
                                  <strong style={{ color: '#ef4444' }}>&lt; {money(sig.stop_loss_reference)}</strong>
                                </td>
                                <td>
                                  {sig.current_price ? money(sig.current_price) : '—'}
                                </td>
                                <td>
                                  {sig.distance_from_trigger_pct ? (
                                    <span style={{ color: Number(sig.distance_from_trigger_pct) >= 0 ? '#10b981' : '#f59e0b' }}>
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
                <div>
                  {scannerInstruments.length > 0 ? (
                    <div className="table-wrap">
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
                                <span className="tag" style={{ color: '#a3e635' }}>ELIGIBLE</span>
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
          <div className={`live-toggle-banner ${multiBrokers?.live_trading_enabled ? 'live-active' : ''}`}>
            <div>
              <h3>Execution Engine: <strong>{multiBrokers?.execution_mode ?? 'PAPER'} MODE</strong></h3>
              <p>{multiBrokers?.live_trading_enabled ? '⚠️ CAUTION: LIVE TRADING ARMED. Strategy signals will place real BUY/SELL orders using broker funds.' : '🛡️ SAFE PAPER TRADING ACTIVE. Signals execute in simulation mode. Live broker orders remain disabled.'}</p>
            </div>
            <div>
              {multiBrokers?.live_trading_enabled ? (
                <button className="secondary-button" onClick={() => void handleToggleLiveMode(false)}>Revert to Safe Paper Mode</button>
              ) : (
                <button className="danger-button" onClick={() => void handleToggleLiveMode(true)}>Enable Live Trading</button>
              )}
            </div>
          </div>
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
                      <div className="broker-meta-item"><span>Session Valid:</span><strong>{b.token_expiry ? dateTime(b.token_expiry) : 'No active token'}</strong></div>
                    </div>
                    <div className="notice-strip" style={{ fontSize: 10, marginTop: 8 }}>{b.message}</div>
                  </div>
                  <div className="broker-card-actions">
                    <div className="btn-row">
                      {b.connected ? (
                        <>
                          <button className="secondary-button" style={{ flex: 1 }} onClick={() => void handleTestBroker(b.broker)}>Test</button>
                          <button className="secondary-button" style={{ flex: 1 }} onClick={() => void handleDisconnectBroker(b.broker)}>Disconnect</button>
                        </>
                      ) : (
                        <button className="primary-button" style={{ width: '100%' }} onClick={() => { setConnectingBroker(b.broker); setBrokerCreds({ api_key: '', client_code: '', password: '', totp: '', api_secret: '', request_token: '' }) }}>Connect {b.display_name.split(' ')[0]}</button>
                      )}
                    </div>
                    {b.broker !== multiBrokers?.selected_broker ? (
                      <button className="secondary-button" style={{ width: '100%' }} onClick={() => void handleSetActiveBroker(b.broker)}>Route Signals to {b.display_name.split(' ')[0]}</button>
                    ) : (
                      <small style={{ textAlign: 'center', color: '#9bb37d', display: 'block', marginTop: 4 }}>✓ Signals route exclusively to this broker</small>
                    )}
                  </div>
                  {connectingBroker === b.broker && (
                    <form className="broker-connect-form" onSubmit={handleConnectBroker}>
                      <h4>Authenticate {b.display_name}</h4>
                      <Field label="API Key" value={brokerCreds.api_key} onChange={(v) => setBrokerCreds({ ...brokerCreds, api_key: v })} placeholder="Enter API Key" required type="text" />
                      <Field label={b.broker === 'ZERODHA' ? 'User ID' : 'Client Code / User ID'} value={brokerCreds.client_code} onChange={(v) => setBrokerCreds({ ...brokerCreds, client_code: v })} placeholder="e.g. AB1234" required type="text" />
                      {b.broker === 'ZERODHA' && <>
                        <Field label="API Secret" value={brokerCreds.api_secret} onChange={(v) => setBrokerCreds({ ...brokerCreds, api_secret: v })} placeholder="Enter API Secret" required type="password" />
                        <Field label="Request Token" value={brokerCreds.request_token} onChange={(v) => setBrokerCreds({ ...brokerCreds, request_token: v })} placeholder="From Kite Login Redirect" type="text" />
                        {brokerCreds.api_key && <div style={{ margin: '8px 0', fontSize: 10 }}><a href={`https://kite.zerodha.com/connect/login?v=3&api_key=${brokerCreds.api_key}`} target="_blank" rel="noreferrer" style={{ color: '#bed58b' }}>🔗 Open Kite Login Page to get Request Token</a></div>}
                      </>}
                      {b.broker !== 'ZERODHA' && <>
                        <Field label="Trading PIN (4-digit)" value={brokerCreds.password} onChange={(v) => setBrokerCreds({ ...brokerCreds, password: v })} placeholder="Enter 4-digit Angel One MPIN" required type="password" />
                        <Field label="TOTP (6-digit or Secret Key)" value={brokerCreds.totp} onChange={(v) => setBrokerCreds({ ...brokerCreds, totp: v })} placeholder="Enter 6-digit TOTP from Authenticator app" required type="text" />
                        <small style={{ color: '#9bb37d', display: 'block', fontSize: 11, margin: '-4px 0 10px' }}>
                          💡 Required by Angel One SmartAPI for Live Market Data feed & real-time NIFTY ticks.
                        </small>
                      </>}
                      <div className="form-actions">
                        <button className="primary-button" type="submit" disabled={saving}>{saving ? 'Connecting…' : 'Authenticate & Save'}</button>
                        <button className="secondary-button" type="button" onClick={() => setConnectingBroker(null)}>Cancel</button>
                      </div>
                    </form>
                  )}
                </div>
              ))}
            </div>

            {/* ── Angel One Live Feed Panel ── */}
            <div style={{ marginTop: 24, padding: '16px 20px', background: feedStatus?.connected ? 'rgba(155,179,125,0.08)' : 'rgba(255,255,255,0.03)', border: `1px solid ${feedStatus?.connected ? '#9bb37d' : '#3a3a3a'}`, borderRadius: 10 }}>
              <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between', marginBottom: 12 }}>
                <div>
                  <span className="eyebrow" style={{ color: feedStatus?.connected ? '#9bb37d' : '#888' }}>LIVE MARKET DATA</span>
                  <h3 style={{ margin: '4px 0 0', fontSize: 15 }}>Angel One WebSocket Feed</h3>
                </div>
                <span className={`status-badge ${feedStatus?.connected ? 'filled' : 'cancelled'}`}>
                  {feedStatus?.connected ? '● LIVE CONNECTED' : feedStatus?.running ? '◌ CONNECTING…' : 'FEED STOPPED'}
                </span>
              </div>
              <div className="broker-meta-list" style={{ marginBottom: 12 }}>
                <div className="broker-meta-item"><span>NIFTY LTP:</span><strong style={{ color: feedStatus?.nifty_ltp ? '#bed58b' : '#888', fontSize: 15 }}>{feedStatus?.nifty_ltp ? `₹ ${feedStatus.nifty_ltp}` : '—'}</strong></div>
                <div className="broker-meta-item"><span>Ticks Received:</span><strong>{feedStatus?.total_ticks ?? 0}</strong></div>
                <div className="broker-meta-item"><span>Last Error:</span><strong style={{ color: feedStatus?.last_error ? '#ff6b6b' : '#9bb37d' }}>{feedStatus?.last_error ?? 'None'}</strong></div>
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
                  <div style={{ flex: 1, fontSize: 11, color: '#9bb37d', display: 'flex', alignItems: 'center' }}>
                    {feedStatus.connected ? '✓ Receiving live NIFTY ticks — strategy engine active' : '⏳ Connecting to Angel One WebSocket…'}
                  </div>
                  <button className="secondary-button" style={{ flexShrink: 0 }} onClick={() => void handleStopLiveFeed()}>■ Stop Feed</button>
                </div>
              )}
              {!(multiBrokers?.brokers ?? []).some(b => b.broker === 'ANGEL_ONE' && b.connected) && (
                <small style={{ display: 'block', marginTop: 8, color: '#888' }}>⚠ Connect Angel One broker first, then start the live feed.</small>
              )}
              {(multiBrokers?.brokers ?? []).some(b => b.broker === 'ANGEL_ONE' && b.connected && b.execution_mode !== 'LIVE') && (
                <small style={{ display: 'block', marginTop: 8, color: '#f59e0b' }}>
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
                Stop loss and Profit target are strictly governed by the 3-candle strategy on the underlying NIFTY chart.
              </p>

              <div style={{ display: 'grid', gridTemplateColumns: '1fr 1fr', gap: '12px', margin: '14px 0', padding: '14px', background: 'rgba(255,255,255,0.02)', borderRadius: '8px', border: '1px solid #1f2937' }}>
                <div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '4px' }}>
                    <span style={{ fontSize: '11px', color: '#9ca3af', fontWeight: 600 }}>STOP LOSS (STRATEGY RULE)</span>
                    <span className="tag" style={{ color: '#ef4444', borderColor: '#ef4444' }}>C2 LOW</span>
                  </div>
                  <div style={{ fontSize: '15px', fontWeight: 700, color: '#f87171' }}>
                    {automationStatus?.three_candle_setup?.levels?.c2_low_sl
                      ? `₹${automationStatus.three_candle_setup.levels.c2_low_sl} (Active Setup C2 Low)`
                      : 'Candle 2 Low (Green setup candle low)'}
                  </div>
                  <small style={{ color: '#6b7280', fontSize: '10px' }}>Fail-closed exit: triggers immediately if tick &lt; C2_LOW</small>
                </div>
                <div>
                  <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '4px' }}>
                    <span style={{ fontSize: '11px', color: '#9ca3af', fontWeight: 600 }}>PROFIT TARGET (STRATEGY RULE)</span>
                    <span className="tag" style={{ color: '#10b981', borderColor: '#10b981' }}>80% C2 RANGE</span>
                  </div>
                  <div style={{ fontSize: '15px', fontWeight: 700, color: '#34d399' }}>
                    {automationStatus?.three_candle_setup?.levels?.target_level
                      ? `₹${automationStatus.three_candle_setup.levels.target_level} (+${automationStatus.three_candle_setup.levels.target_points} pts)`
                      : '(C2 High − C2 Low) × 80%'}
                  </div>
                  <small style={{ color: '#6b7280', fontSize: '10px' }}>Dynamic target: 80% of C2 range above entry breakout</small>
                </div>
              </div>

              <form className="form-grid" onSubmit={saveRisk}>
                <Field label="Capital allocation (%)" value={riskForm.capital_allocation_pct} onChange={(v) => setRiskForm({ ...riskForm, capital_allocation_pct: v })} type="number" />
                <Field label="Daily maximum loss (₹)" value={riskForm.daily_max_loss} onChange={(v) => setRiskForm({ ...riskForm, daily_max_loss: v })} type="number" />
                <Field label="Emergency broker fallback safeguard (% of fill)" value={riskForm.stop_loss_pct} onChange={(v) => setRiskForm({ ...riskForm, stop_loss_pct: v })} type="number" required />
                <label className="field"><span>Intraday square-off (IST)</span><input type="time" value={riskForm.square_off_time} onChange={(e) => setRiskForm({ ...riskForm, square_off_time: e.target.value })} required /></label>
                <button className="primary-button" disabled={saving}>{saving ? 'Saving…' : 'Save risk settings'}</button>
              </form>

              <div className="guardrail-list" style={{ marginTop: '16px' }}>
                <Guard label="Strategy Stop Loss" value="Strictly Candle 2 Low on underlying NIFTY chart (dynamic per setup)" />
                <Guard label="Strategy Profit Target" value="Strictly (C2 High − C2 Low) × 80% on underlying NIFTY chart" />
                <Guard label="Square off" value={`${(risk?.square_off_time ?? riskForm.square_off_time).slice(0, 5)} IST`} />
                <Guard label="Open positions" value="Maximum 1 · sequential trades allowed" />
                <Guard label="Emergency stop" value={risk?.emergency_stop ? 'ACTIVE (TRADING BLOCKED)' : 'Inactive'} />
              </div>
              <button className={risk?.emergency_stop ? 'secondary-button' : 'danger-button'} style={{ marginTop: '16px' }} disabled={saving} onClick={() => void runAction(() => request('/api/v1/risk/emergency-stop', { method: 'PUT', body: JSON.stringify({ active: !risk?.emergency_stop }) }), risk?.emergency_stop ? 'Emergency stop reset.' : 'Emergency stop activated.')}>{risk?.emergency_stop ? 'Reset emergency stop' : 'Activate emergency stop'}</button>
            </section>
          </div>
        )}
        {page === 'strategy' && (() => {
          const tc = automationStatus?.three_candle_setup
          return (
            <div className="settings-grid">
              <section className="panel full-panel">
                <div className="panel-head">
                  <div>
                    <span className="eyebrow">EXACT 3-CANDLE BREAKOUT STRATEGY · NO INDICATORS</span>
                    <h2>NIFTY 5-Minute Breakout & High Invalidation Engine</h2>
                  </div>
                  <div style={{ display: 'flex', gap: '8px', alignItems: 'center' }}>
                    <span className={`tag ${tc?.state === 'ENTRY_TRIGGERED' || tc?.state === 'POSITION_OPEN' ? 'lime' : tc?.state === 'INVALIDATED' ? 'red' : ''}`}>
                      {tc?.state ?? automationStatus?.setup_state ?? 'IDLE'}
                    </span>
                    <button
                      className="text-action"
                      style={{ fontSize: '13px' }}
                      onClick={() => void runAction(() => request('/api/v1/strategy/three-candle/reset', { method: 'POST' }), '3-Candle strategy reset to IDLE.')}
                    >
                      Reset Setup ↻
                    </button>
                  </div>
                </div>

                <div className="strategy-warning" style={{ background: tc?.state === 'INVALIDATED' ? 'rgba(239, 68, 68, 0.15)' : tc?.state === 'ENTRY_TRIGGERED' || tc?.state === 'POSITION_OPEN' ? 'rgba(163, 230, 53, 0.15)' : undefined, borderColor: tc?.state === 'INVALIDATED' ? '#ef4444' : tc?.state === 'ENTRY_TRIGGERED' || tc?.state === 'POSITION_OPEN' ? '#a3e635' : undefined }}>
                  <div style={{ display: 'flex', alignItems: 'center', justifyContent: 'space-between' }}>
                    <div>
                      <strong style={{ fontSize: '15px' }}>
                        {tc?.status_message ?? automationStatus?.status_message ?? 'Waiting for first red candle'}
                      </strong>
                      <p style={{ marginTop: '4px', fontSize: '13px' }}>
                        Deterministic 5-minute candle structure: C1 must be red, C2 must break C1 low, close green, and strictly never exceed C1 high at any point. Breakout occurs intrabar when Candle 3 crosses above C2 high. Stop loss is strictly C2 low.
                      </p>
                    </div>
                  </div>
                </div>

                <div className="cards-grid" style={{ display: 'grid', gridTemplateColumns: 'repeat(auto-fit, minmax(260px, 1fr))', gap: '16px', marginTop: '16px' }}>
                  {/* CARD 1: CANDLE 1 */}
                  <div className="metric-card" style={{ border: '1px solid #1f2937', padding: '16px', borderRadius: '8px', background: '#0b0f17' }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '8px' }}>
                      <span style={{ fontSize: '11px', fontWeight: 700, color: '#ef4444', letterSpacing: '0.05em' }}>CANDLE 1 · BEARISH</span>
                      <span className="tag" style={{ fontSize: '10px' }}>{tc?.candle_1 ? 'CONFIRMED' : 'WAITING'}</span>
                    </div>
                    <div style={{ fontSize: '20px', fontWeight: 700, marginBottom: '8px' }}>
                      {tc?.candle_1 ? `O: ${money(tc.candle_1.open)} · C: ${money(tc.candle_1.close)}` : 'Awaiting Red 5m'}
                    </div>
                    <div className="guardrail-list" style={{ fontSize: '12px' }}>
                      <Guard label="Reference High (C1_HIGH)" value={tc?.candle_1?.high ? money(tc.candle_1.high) : '—'} />
                      <Guard label="Reference Low (C1_LOW)" value={tc?.candle_1?.low ? money(tc.candle_1.low) : '—'} />
                      <Guard label="Volume" value={tc?.candle_1?.volume ? tc.candle_1.volume.toLocaleString('en-IN') : '—'} />
                      <Guard label="Timestamp" value={tc?.candle_1?.timestamp ? dateTime(tc.candle_1.timestamp) : '—'} />
                    </div>
                  </div>

                  {/* CARD 2: CANDLE 2 */}
                  <div className="metric-card" style={{ border: `1px solid ${tc?.candle_2?.c1_high_breached ? '#ef4444' : tc?.candle_2?.validation_result === 'VALID' ? '#a3e635' : '#1f2937'}`, padding: '16px', borderRadius: '8px', background: '#0b0f17' }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '8px' }}>
                      <span style={{ fontSize: '11px', fontWeight: 700, color: '#38bdf8', letterSpacing: '0.05em' }}>CANDLE 2 · SETUP GREEN</span>
                      <span className={`tag ${tc?.candle_2?.validation_result === 'VALID' ? 'lime' : tc?.candle_2?.c1_high_breached ? 'red' : ''}`} style={{ fontSize: '10px' }}>
                        {tc?.candle_2?.validation_result ?? 'MONITORING'}
                      </span>
                    </div>
                    <div style={{ fontSize: '20px', fontWeight: 700, marginBottom: '8px' }}>
                      {tc?.candle_2 ? `H: ${money(tc.candle_2.high)} · L: ${money(tc.candle_2.low)}` : 'Forming / Awaiting'}
                    </div>
                    <div className="guardrail-list" style={{ fontSize: '12px' }}>
                      <Guard label="Broke C1 Low?" value={tc?.candle_2?.c1_low_broken ? 'YES (Confirmed)' : 'NO'} />
                      <Guard label="Never Breached C1 High?" value={tc?.candle_2?.c1_high_breached ? 'BREACHED (INVALID)' : 'VERIFIED (Clean)'} />
                      <Guard label="Closed Green?" value={tc?.candle_2?.color === 'GREEN' ? 'YES (Green)' : tc?.candle_2 ? 'NO (Red/Doji)' : 'Pending'} />
                      <Guard label="Setup Green Result" value={tc?.candle_2?.validation_result ?? 'AWAITING'} />
                    </div>
                  </div>

                  {/* CARD 3: CANDLE 3 BREAKOUT */}
                  <div className="metric-card" style={{ border: `1px solid ${tc?.candle_3_entry?.breakout_status === 'TRIGGERED' ? '#a3e635' : '#1f2937'}`, padding: '16px', borderRadius: '8px', background: '#0b0f17' }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '8px' }}>
                      <span style={{ fontSize: '11px', fontWeight: 700, color: '#a3e635', letterSpacing: '0.05em' }}>CANDLE 3 · INTRABAR ENTRY</span>
                      <span className={`tag ${tc?.candle_3_entry?.breakout_status === 'TRIGGERED' ? 'lime' : ''}`} style={{ fontSize: '10px' }}>
                        {tc?.candle_3_entry?.breakout_status ?? 'NOT_READY'}
                      </span>
                    </div>
                    <div style={{ fontSize: '20px', fontWeight: 700, marginBottom: '8px', color: '#a3e635' }}>
                      {tc?.candle_3_entry?.c2_high_breakout_level ? `Trigger: > ${money(tc.candle_3_entry.c2_high_breakout_level)}` : 'Trigger: > C2_HIGH'}
                    </div>
                    <div className="guardrail-list" style={{ fontSize: '12px' }}>
                      <Guard label="Breakout Level (C2_HIGH)" value={tc?.candle_3_entry?.c2_high_breakout_level ? money(tc.candle_3_entry.c2_high_breakout_level) : 'Awaiting C2 High'} />
                      <Guard label="Current Live Price" value={tc?.candle_3_entry?.current_live_price ? money(tc.candle_3_entry.current_live_price) : 'Awaiting tick'} />
                      <Guard label="Trigger Condition" value="Live Tick strictly > C2_HIGH" />
                      <Guard label="Expiration Rule" value="Expires if 5m ends without breakout" />
                    </div>
                  </div>

                  {/* CARD 4: STOP LOSS, TARGET & EXECUTION */}
                  <div className="metric-card" style={{ border: '1px solid #1f2937', padding: '16px', borderRadius: '8px', background: '#0b0f17' }}>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'center', marginBottom: '8px' }}>
                      <span style={{ fontSize: '11px', fontWeight: 700, color: '#f59e0b', letterSpacing: '0.05em' }}>SL & PROFIT TARGET</span>
                      <span className="tag" style={{ fontSize: '10px' }}>{tc?.position?.exit_status ?? 'STANDBY'}</span>
                    </div>
                    <div style={{ display: 'flex', justifyContent: 'space-between', alignItems: 'baseline', marginBottom: '8px' }}>
                      <div style={{ fontSize: '16px', fontWeight: 700, color: '#ef4444' }}>
                        {tc?.levels?.c2_low_sl ?? tc?.stop_loss_level ? `SL: < ${money(tc?.levels?.c2_low_sl ?? tc?.stop_loss_level)}` : 'SL: < C2_LOW'}
                      </div>
                      <div style={{ fontSize: '16px', fontWeight: 700, color: '#10b981' }}>
                        {tc?.levels?.target_level ? `Target: ≥ ${money(tc.levels.target_level)}` : 'Target: +80% Range'}
                      </div>
                    </div>
                    <div className="guardrail-list" style={{ fontSize: '12px' }}>
                      <Guard label="Underlying SL (C2_LOW)" value={tc?.levels?.c2_low_sl ?? tc?.stop_loss_level ? money(tc?.levels?.c2_low_sl ?? tc?.stop_loss_level) : 'C2_LOW (Setup Green Low)'} />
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
                  <Guard label="Stop Loss Guardrail" value="Stop loss is strictly C2_LOW on the underlying index chart. No percentage SL, no indicators." />
                  <Guard label="Profit Target Guardrail" value="Profit target is strictly (C2_HIGH - C2_LOW) * 80% on the underlying index chart (dynamic for every setup)." />
                  <Guard label="Fail-Closed Architecture" value="Feed disconnects, missing candles or emergency stop immediately invalidate setup." />
                </div>
              </section>
            </div>
          )
        })()}
        {page === 'system' && <div className="settings-grid"><section className="panel full-panel"><span className="eyebrow">SYSTEM CONNECTIONS</span><h2>Service status</h2><div className="guardrail-list"><Guard label="API" value={health?.status === 'ok' ? 'Connected' : error ? 'Unavailable' : 'Checking'} /><Guard label="Database" value={health?.database ?? 'Checking'} /><Guard label="Execution mode" value={multiBrokers?.execution_mode ?? 'PAPER'} /><Guard label="Algorithm" value="Stopped" /><Guard label="Market data" value={liveProvider.connected ? 'Connected' : 'LIVE DATA NOT CONNECTED'} /></div><button className="secondary-button" onClick={() => void refresh()} disabled={loading}>{loading ? 'Checking…' : 'Refresh connections'}</button></section><section className="panel full-panel"><span className="eyebrow">ORDER SAFETY</span><h2>Live execution safeguards</h2><div className="guardrail-list"><Guard label="Mode" value="PAPER only" /><Guard label="Live broker requests" value="Disabled" /><Guard label="Emergency stop" value={risk?.emergency_stop ? 'Active' : 'Inactive'} /></div><button className={risk?.emergency_stop ? 'secondary-button' : 'danger-button'} disabled={saving} onClick={() => void runAction(() => request('/api/v1/risk/emergency-stop', { method: 'PUT', body: JSON.stringify({ active: !risk?.emergency_stop }) }), risk?.emergency_stop ? 'Emergency stop reset.' : 'Emergency stop activated.')}>{risk?.emergency_stop ? 'Reset emergency stop' : 'Emergency Stop'}</button></section><section className="panel full-panel log-panel"><div className="panel-head"><div><span className="eyebrow">PERSISTED AUDIT EVENTS</span><h2>System logs</h2></div><button className="text-action" onClick={() => void request<LogEntry[]>('/api/v1/system/logs?limit=200').then(setLogs).catch((reason) => setError(reason instanceof Error ? reason.message : 'Could not load system logs'))}>Refresh logs ↻</button></div>{logs.length ? <div className="log-list">{logs.map((log) => <article className="log-entry" key={log.id}><span className={`log-level ${log.severity.toLowerCase()}`}>{log.severity}</span><div className="log-copy"><div><strong>{log.event.replaceAll('_', ' ')}</strong><span>{log.category}</span></div><p>{log.message}</p>{log.instrument_identifier && <small>{log.instrument_identifier}</small>}</div><time>{dateTime(log.created_at)}</time></article>)}</div> : <Empty title="No audit events recorded" detail="User settings, market data imports, contract selection, and paper execution activity will appear here." />}</section></div>}
        <footer className="page-footer"><span>Paper environment · live order execution disabled</span><span>{loading ? 'Updating…' : `Updated ${new Date().toLocaleTimeString('en-IN', { hour: '2-digit', minute: '2-digit' })}`}</span></footer>
      </section>
    </main>
  </div>
}

function Metric({ label, value, detail, positive }: { label: string; value: string; detail: string; positive?: boolean }) { return <article className="metric-card"><div className="metric-top"><span>{label}</span><i className="metric-icon">↗</i></div><strong className={positive == null ? '' : positive ? 'positive' : 'negative'}>{value}</strong><small>{detail}</small></article> }
function Guard({ label, value }: { label: string; value: string }) { return <div className="guard-row"><span>{label}</span><strong>{value}</strong></div> }
function Field({ label, value, onChange, placeholder, type = 'number', required = false }: { label: string; value: string; onChange: (value: string) => void; placeholder?: string; type?: string; required?: boolean }) { return <label className="field"><span>{label}</span><input type={type} value={value} onChange={(e) => onChange(e.target.value)} placeholder={placeholder} required={required} min={type === 'number' ? '0' : undefined} step={type === 'number' ? 'any' : undefined} /></label> }
function Status({ value }: { value: string }) { return <span className={`status-badge ${value.toLowerCase()}`}>{value.replace('_', ' ')}</span> }
function OrdersTable({ rows, broker = 'ANGEL_ONE', expanded = false }: { rows: Order[]; broker?: string; expanded?: boolean }) {
  return rows.length ? (
    <div className="table-wrap">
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
              <td className="mono" style={{ fontSize: '10px', color: '#748196' }}>{r.order_id.length > 20 ? `${r.order_id.slice(0, 16)}...` : r.order_id}</td>
              <td className="mono" style={{ fontWeight: 600 }}>{r.instrument_identifier}</td>
              <td><span className="tag lime" style={{ fontSize: '9px' }}>{broker.replace('_', ' ')}</span></td>
              <td><span className="tag" style={{ fontSize: '9px' }}>{r.order_type ?? 'MARKET'}</span></td>
              <td><span className={`side ${r.side.toLowerCase()}`}>{r.side}</span></td>
              <td>{r.filled_quantity > 0 ? `${r.filled_quantity} / ${r.requested_quantity}` : r.requested_quantity}</td>
              <td style={{ fontWeight: 600, color: '#bed58b' }}>{money(r.average_fill_price ?? r.reference_price)}</td>
              <td><Status value={r.status} /></td>
              {expanded && <td>{r.trigger_price ? `₹${r.trigger_price}` : '—'}</td>}
              {expanded && <td>{money(r.charges ?? '0.00')}</td>}
              <td style={{ fontSize: '10px', color: '#748196' }}>{dateTime(r.created_at)}</td>
            </tr>
          ))}
        </tbody>
      </table>
    </div>
  ) : (
    <Empty title="No paper orders" detail="Orders are recorded after an explicit paper execution request." />
  )
}
function Empty({ title, detail }: { title: string; detail: string }) { return <div className="empty-state"><strong>{title}</strong><span>{detail}</span></div> }
