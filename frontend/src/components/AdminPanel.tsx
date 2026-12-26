import { Fragment, useCallback, useEffect, useRef, useState } from 'react'
import { GlassConfirmOptions } from './GlassConfirmModal'
import { GlassFormModal } from './GlassFormModal'
import { GlassSelect } from './GlassSelect'

export type Api = <T>(path: string, init?: RequestInit) => Promise<T>
type Mode = 'PAPER' | 'LIVE'
export type AdminTab = 'overview' | 'requests' | 'users' | 'activity'
type Result = { trades: number; wins: number; losses: number; gross: string; costs: string; net: string; win_rate: number | null }
type Overview = {
  users: { total: number; blocked: number; signed_in: number; algo_running: number; live: number; open_positions: number }
  pending_requests: number
  result: Result
  daily: (Result & { date: string })[]
  people: (Result & { id: string; full_name: string; client_id: string })[]
  choices: { id: string; full_name: string; client_id: string }[]
  /** The chosen user; null while all users are shown together. */
  user: AdminUser | null
  trades: (Trade & { date: string; user: string; gross: string; costs: string })[]
  trades_left_out: number
}
type AccountRequest = {
  id: string; full_name: string; client_id: string; email: string; status: 'pending' | 'approved' | 'rejected'
  created_at: string; decided_at: string | null; decided_by: string | null
}
type AdminUser = {
  id: string; full_name: string; client_id: string; email: string; role: string; is_active: boolean
  created_at: string; last_login_at: string | null; devices: number; algo_running: boolean; mode: Mode
  broker: 'connected' | 'expired' | null; broker_name: string | null; open_positions: number
}
type Trade = { id: number; instrument: string; quantity: number; entry_price: string; exit_price: string | null; net: string; exit_reason: string | null; opened_at: string | null; closed_at: string }
type Activity = { id: number; at: string; user: string | null; severity: 'INFO' | 'WARNING' | 'ERROR'; category: string; event: string; message: string; instrument: string | null }
type UserDetail = { user: AdminUser; results: Record<Mode, { total: Result; trades: Trade[] }>; activity: Activity[] }

const rupees = (value: string) => {
  const n = Number(value)
  return `${n < 0 ? '−' : ''}₹${Math.abs(n).toLocaleString('en-IN', { minimumFractionDigits: 2, maximumFractionDigits: 2 })}`
}
const tone = (value: string) => (Number(value) > 0 ? 'gain' : Number(value) < 0 ? 'loss' : '')
const when = (iso: string | null) => (iso ? new Date(iso).toLocaleString('en-IN', { dateStyle: 'medium', timeStyle: 'short', timeZone: 'Asia/Kolkata' }) : 'Never')
const dayName = (date: string) => new Date(`${date}T00:00:00Z`).toLocaleDateString('en-IN', { day: 'numeric', month: 'short', timeZone: 'UTC' })
const fullDay = (date: string) => new Date(`${date}T00:00:00Z`).toLocaleDateString('en-IN', { weekday: 'short', day: 'numeric', month: 'short', year: 'numeric', timeZone: 'UTC' })
const clock = (iso: string | null) => (iso ? new Date(iso).toLocaleTimeString('en-IN', { hour: 'numeric', minute: '2-digit', timeZone: 'Asia/Kolkata' }) : '—')
const text = (reason: unknown) => (reason instanceof Error ? reason.message : 'The server did not answer. Try again.')
const count = (trades: number) => `${trades} trade${trades === 1 ? '' : 's'}`
/** An answer in which something is missing (an older server) still gives a page, with what there is. */
const NOTHING: Result = { trades: 0, wins: 0, losses: 0, gross: '0', costs: '0', net: '0', win_rate: null }
const complete = (o: Partial<Overview>): Overview => ({
  users: { total: 0, blocked: 0, signed_in: 0, algo_running: 0, live: 0, open_positions: 0, ...o.users },
  pending_requests: o.pending_requests ?? 0,
  result: { ...NOTHING, ...o.result },
  daily: o.daily ?? [],
  people: o.people ?? [],
  choices: o.choices ?? (o.people ?? []).map(({ id, full_name, client_id }) => ({ id, full_name, client_id })),
  user: o.user ?? null,
  trades: o.trades ?? [],
  trades_left_out: o.trades_left_out ?? 0,
})
/** Figures together with the choices they belong to, so a heading never names other figures. */
type Shown = { key: string; mode: Mode; period: number | 'day'; day: string; data: Overview }
const PERIODS = [{ value: 1, label: 'Today' }, { value: 7, label: 'Last 7 days' }, { value: 30, label: 'Last 30 days' }, { value: 90, label: 'Last 90 days' }, { value: 0, label: 'All time' }, { value: 'day', label: 'One day…' }]
const MAX_BARS = 60
const istToday = () => new Date().toLocaleDateString('en-CA', { timeZone: 'Asia/Kolkata' })

function Tile({ label, value, detail, needsYou = false }: { label: string; value: string | number; detail: string; needsYou?: boolean }) {
  return <article className="metric-card"><span className="metric-top">{label}</span><strong style={needsYou ? { color: 'var(--warn-ink)' } : undefined}>{value}</strong><small>{detail}</small></article>
}

/** Net result per trading day: above the line a gain, below it a loss. */
function DayBars({ days }: { days: Overview['daily'] }) {
  const [picked, setPicked] = useState<number | null>(null)
  const shown = days.slice(-MAX_BARS)
  const nets = shown.map((d) => Number(d.net))
  const top = Math.max(0, ...nets), low = Math.min(0, ...nets)
  const span = top - low || 1
  const zero = (top / span) * 100
  const width = shown.length * 48  // few days: bars side by side at the left, with their dates right below
  const day = picked == null ? null : shown[picked]
  if (!shown.length) return <p className="day-read">No closed trades in this period.</p>
  return (
    <>
      <div className="day-bars" style={{ ['--zero' as string]: `${zero}%`, maxWidth: width }} onMouseLeave={() => setPicked(null)}>
        {shown.map((d, i) => {
          const height = Math.max(1, (Math.abs(nets[i]) / span) * 100)
          return (
            <button key={d.date} type="button" className={nets[i] < 0 ? 'is-loss' : 'is-gain'} aria-label={`${dayName(d.date)}: ${rupees(d.net)}, ${count(d.trades)}`}
              onMouseEnter={() => setPicked(i)} onFocus={() => setPicked(i)} onBlur={() => setPicked(null)} onClick={() => setPicked(i)}>
              <i style={nets[i] < 0 ? { top: `${zero}%`, height: `${height}%` } : { bottom: `${100 - zero}%`, height: `${height}%` }} />
            </button>
          )
        })}
      </div>
      <div className="day-axis" style={{ maxWidth: width }}><span>{dayName(shown[0].date)}</span>{shown.length > 1 && <span>{dayName(shown[shown.length - 1].date)}</span>}</div>
      <p className="day-read" aria-live="polite">
        {day
          ? <><strong>{dayName(day.date)}</strong> · <span className={tone(day.net)}>{rupees(day.net)}</span> net · {count(day.trades)} · {day.wins} won, {day.losses} lost</>
          : `Point at a day for its figures.${days.length > MAX_BARS ? ` The last ${MAX_BARS} trading days are drawn.` : ''}`}
      </p>
    </>
  )
}

function ActivityTable({ rows, withUser }: { rows: Activity[]; withUser: boolean }) {
  if (!rows.length) return <p className="day-read">Nothing to show.</p>
  return (
    <div className="table-wrap activity-table"><table>
      <thead><tr><th>Time</th>{withUser && <th>User</th>}<th>Level</th><th>What happened</th></tr></thead>
      <tbody>{rows.map((r) => (
        <tr key={r.id}>
          <td>{when(r.at)}</td>
          {withUser && <td>{r.user ?? 'System'}</td>}
          <td><span className={`status-badge ${r.severity === 'ERROR' ? 'rejected' : r.severity === 'WARNING' ? 'warning' : ''}`}>{r.severity}</span></td>
          <td className="activity-text">{r.message}<span className="admin-sub">{r.event.replaceAll('_', ' ')}{r.instrument ? ` · ${r.instrument}` : ''}</span></td>
        </tr>
      ))}</tbody>
    </table></div>
  )
}

/** One row per trading day, newest first; a day opens to show its trades. */
function DayTable({ overview, openFirst }: { overview: Overview; openFirst: boolean }) {
  const [opened, setOpened] = useState<string | null>(null)
  const days = overview.daily.slice().reverse()
  if (!days.length) return null
  const current = opened ?? (openFirst ? days[0].date : '')
  return (
    <section className="panel full-panel">
      <div className="panel-head"><div><h2>Day by day</h2><p className="subheading">Open a day to see its trades.</p></div></div>
      <div className="table-wrap"><table>
        <thead><tr><th>Day</th><th className="num">Trades</th><th className="num">Won</th><th className="num">Lost</th><th className="num">Gross</th><th className="num">Charges</th><th className="num">Net</th></tr></thead>
        <tbody>{days.map((d) => {
          const open = d.date === current
          return (
            <Fragment key={d.date}>
              <tr>
                <td><button type="button" className="text-action" aria-expanded={open} onClick={() => setOpened(open ? '' : d.date)}>{open ? '▾' : '▸'} {fullDay(d.date)}</button></td>
                <td className="num">{d.trades}</td><td className="num">{d.wins}</td><td className="num">{d.losses}</td>
                <td className="num">{rupees(d.gross)}</td><td className="num">{rupees(d.costs)}</td>
                <td className={`num ${tone(d.net)}`}><strong>{rupees(d.net)}</strong></td>
              </tr>
              {open && overview.trades.filter((t) => t.date === d.date).map((t) => (
                <tr key={`${t.user}-${t.id}`} className="day-trade">
                  <td colSpan={2}>{t.instrument}<span className="admin-sub">{overview.user ? '' : `${t.user} · `}{clock(t.opened_at)} to {clock(t.closed_at)}{t.exit_reason ? ` · ${t.exit_reason.replaceAll('_', ' ').toLowerCase()}` : ''}</span></td>
                  <td className="num" colSpan={2}>{t.quantity} qty<span className="admin-sub">{rupees(t.entry_price)} → {t.exit_price ? rupees(t.exit_price) : '—'}</span></td>
                  <td className="num">{rupees(t.gross)}</td><td className="num">{rupees(t.costs)}</td><td className={`num ${tone(t.net)}`}>{rupees(t.net)}</td>
                </tr>
              ))}
              {open && !overview.trades.some((t) => t.date === d.date) && <tr className="day-trade"><td colSpan={7}>The single trades of this day are not in this list. Choose “One day…” above to see them.</td></tr>}
            </Fragment>
          )
        })}</tbody>
      </table></div>
      {overview.trades_left_out > 0 && <p className="day-read">Single trades are listed for the newest {overview.trades.length}. Choose a shorter period or one day for older ones.</p>}
    </section>
  )
}

const brokerText = (u: AdminUser) => (u.broker === 'connected' ? 'Connected' : u.broker === 'expired' ? 'Login expired' : 'Not connected')

/** The content of one admin page. */
export function AdminPanel({ tab, reload, api, onPending, confirm, onNotice, onError }: {
  tab: AdminTab
  /** Changes when the admin asks for fresh figures. */
  reload: number
  api: Api
  onPending: (n: number) => void
  confirm: (dialog: GlassConfirmOptions | null) => void
  onNotice: (message: string) => void
  onError: (message: string) => void
}) {
  const [mode, setMode] = useState<Mode>('PAPER')
  const [period, setPeriod] = useState<number | 'day'>(30)
  const [day, setDay] = useState(istToday)
  const [who, setWho] = useState('')
  const [shown, setShown] = useState<Shown | null>(null)
  const [requests, setRequests] = useState<AccountRequest[] | null>(null)
  const [users, setUsers] = useState<AdminUser[] | null>(null)
  const [activity, setActivity] = useState<Activity[] | null>(null)
  const [activityUser, setActivityUser] = useState('')
  const [severity, setSeverity] = useState('')
  const [search, setSearch] = useState('')
  const [detail, setDetail] = useState<UserDetail | null>(null)
  const [opening, setOpening] = useState<{ id: string; name: string } | null>(null)
  const openingId = useRef('')
  const [detailMode, setDetailMode] = useState<Mode>('PAPER')
  const [error, setError] = useState('')
  const [busy, setBusy] = useState('')
  const latest = useRef(0)

  const wanted = [mode, period, period === 'day' ? day : '', who].join('|')

  const load = useCallback(async () => {
    const run = ++latest.current
    const mine = () => run === latest.current
    try {
      if (tab === 'overview') {
        const query = new URLSearchParams({ mode })
        if (period === 'day') query.set('day', day)
        else query.set('days', String(period))
        if (who) query.set('user_id', who)
        const o = complete(await api<Partial<Overview>>(`/api/v1/admin/overview?${query}`))
        if (mine()) { setShown({ key: wanted, mode, period, day, data: o }); onPending(o.pending_requests) }
      } else if (tab === 'requests') {
        const r = await api<AccountRequest[]>('/api/v1/admin/requests')
        if (mine()) { setRequests(r); onPending(r.filter((x) => x.status === 'pending').length) }
      } else if (tab === 'users') {
        const u = await api<AdminUser[]>('/api/v1/admin/users')
        if (mine()) setUsers(u)
      } else {
        const query = new URLSearchParams({ limit: '150' })
        if (activityUser) query.set('user_id', activityUser)
        if (severity) query.set('severity', severity)
        const [a, u] = await Promise.all([api<Activity[]>(`/api/v1/admin/activity?${query}`), api<AdminUser[]>('/api/v1/admin/users')])
        if (mine()) { setActivity(a); setUsers(u) }
      }
      if (mine()) setError('')
    } catch (reason) {
      if (mine()) setError(text(reason))
    }
  }, [api, tab, mode, period, day, who, wanted, activityUser, severity, onPending])

  useEffect(() => {
    setError('')
    void load()
    const iv = setInterval(() => void load(), 20000)
    return () => { clearInterval(iv); latest.current += 1 }
  }, [load, reload])

  async function act(key: string, path: string, done: string) {
    confirm(null)
    setBusy(key)
    try {
      await api(path, { method: 'POST' })
      onNotice(done)
    } catch (reason) {
      onError(text(reason))
    } finally {
      setBusy('')
      await load()
    }
  }

  const askReject = (r: AccountRequest) => confirm({
    eyebrow: 'ACCOUNT REQUEST', title: `Reject ${r.full_name}?`, confirmLabel: 'Reject request',
    message: `${r.client_id} (${r.email}) will not get an account. They can send a new request later.`,
    onConfirm: () => void act(r.id, `/api/v1/admin/requests/${r.id}/reject`, `Request of ${r.full_name} rejected.`),
  })
  const askBlock = (u: AdminUser) => confirm({
    eyebrow: 'USER', title: `Block ${u.full_name}?`, confirmLabel: 'Block user',
    message: `${u.full_name} is signed out on every device and cannot sign in again until you unblock. The algo takes no new trades.${u.open_positions ? ' The open position keeps its stop loss and target.' : ''}`,
    onConfirm: () => void act(u.id, `/api/v1/admin/users/${u.id}/block`, `${u.full_name} is blocked.`),
  })
  const askSignOut = (u: AdminUser) => confirm({
    eyebrow: 'USER', title: `Sign out ${u.full_name} everywhere?`, confirmLabel: 'Sign out', tone: 'warning',
    message: 'They can sign in again at once. A running algo keeps running.',
    onConfirm: () => void act(u.id, `/api/v1/admin/users/${u.id}/sign-out`, `${u.full_name} is signed out on every device.`),
  })

  async function open(id: string, name: string) {
    openingId.current = id
    setDetail(null)
    setOpening({ id, name })
    try {
      const d = await api<UserDetail>(`/api/v1/admin/users/${id}`)
      if (openingId.current !== id) return  // closed, or another user was opened meanwhile
      setDetailMode(d.user.mode)
      setDetail(d)
    } catch (reason) {
      if (openingId.current !== id) return
      closeUser()
      onError(text(reason))
    }
  }

  function closeUser() {
    openingId.current = ''
    setOpening(null)
    setDetail(null)
  }

  const modeTabs = (value: Mode, change: (m: Mode) => void) => (
    <div className="desk-tabs" role="group" aria-label="Paper or live trades">
      {(['PAPER', 'LIVE'] as Mode[]).map((m) => <button key={m} type="button" aria-pressed={value === m} className={`desk-tab-btn ${value === m ? 'active' : ''}`} onClick={() => change(m)}>{m === 'PAPER' ? 'Paper' : 'Live'}</button>)}
    </div>
  )
  const waiting = requests?.filter((r) => r.status === 'pending') ?? []
  const decided = requests?.filter((r) => r.status !== 'pending') ?? []
  const found = users?.filter((u) => `${u.full_name} ${u.client_id} ${u.email}`.toLowerCase().includes(search.trim().toLowerCase())) ?? []
  const loading = <p className="day-read">Loading…</p>
  const overview = shown?.data ?? null
  const outdated = !!shown && shown.key !== wanted

  return (
    <div className="admin-page">
      {tab !== 'requests' && <div className="admin-bar">
        {tab === 'overview' && (
          <div className="admin-actions">
            <GlassSelect value={who} onChange={setWho} ariaLabel="User" minMenuWidth={200} options={[{ value: '', label: 'All users' }, ...(overview?.choices ?? []).map((u) => ({ value: u.id, label: `${u.full_name} · ${u.client_id}` }))]} />
            {modeTabs(mode, setMode)}
            <GlassSelect value={period} onChange={(v) => setPeriod(v === 'day' ? 'day' : Number(v))} ariaLabel="Period" options={PERIODS} minMenuWidth={150} />
            {outdated && !error && <span className="admin-loading" role="status">Loading…</span>}
            {period === 'day' && <label className="field"><input type="date" aria-label="Day" value={day} max={istToday()} onChange={(e) => e.target.value && setDay(e.target.value)} /></label>}
          </div>
        )}
        {tab === 'users' && <label className="field"><input type="search" placeholder="Search name, client ID or email" aria-label="Search users" value={search} onChange={(e) => setSearch(e.target.value)} /></label>}
        {tab === 'activity' && (
          <div className="admin-actions">
            <GlassSelect value={activityUser} onChange={setActivityUser} ariaLabel="User" minMenuWidth={190} options={[{ value: '', label: 'All users' }, ...(users ?? []).map((u) => ({ value: u.id, label: u.full_name }))]} />
            <GlassSelect value={severity} onChange={setSeverity} ariaLabel="Level" minMenuWidth={150} options={[{ value: '', label: 'All levels' }, { value: 'ERROR', label: 'Errors' }, { value: 'WARNING', label: 'Warnings' }, { value: 'INFO', label: 'Info' }]} />
          </div>
        )}
      </div>}

      {error && <p className="auth-error" role="alert">{error}</p>}

      {tab === 'overview' && (shown && overview ? <div className={outdated ? 'admin-outdated' : undefined} aria-busy={outdated}>
        {overview.user ? (
          <section className="admin-tiles" aria-label={`${overview.user.full_name} right now`}>
            <Tile label="ALGO" value={overview.user.algo_running ? 'Running' : 'Stopped'} detail={overview.user.is_active ? 'right now' : 'account is blocked'} needsYou={!overview.user.is_active} />
            <Tile label="MODE" value={overview.user.mode === 'LIVE' ? 'Live' : 'Paper'} detail={overview.user.mode === 'LIVE' ? 'trading real money' : 'virtual money'} />
            <Tile label="BROKER" value={brokerText(overview.user)} detail={(overview.user.broker_name ?? 'No broker').replaceAll('_', ' ')} />
            <Tile label="OPEN POSITIONS" value={overview.user.open_positions} detail="held by the algo now" />
            <Tile label="SIGNED IN" value={overview.user.devices ? 'Yes' : 'No'} detail={overview.user.last_login_at ? `Last ${when(overview.user.last_login_at)}` : 'Never signed in'} />
          </section>
        ) : (
          <section className="admin-tiles" aria-label="Right now">
            <Tile label="WAITING REQUESTS" value={overview.pending_requests} detail={overview.pending_requests ? 'Approve or reject in Requests' : 'Nothing to decide'} needsYou={overview.pending_requests > 0} />
            <Tile label="USERS" value={overview.users.total} detail={`${overview.users.signed_in} signed in now${overview.users.blocked ? ` · ${overview.users.blocked} blocked` : ''}`} />
            <Tile label="ALGOS RUNNING" value={overview.users.algo_running} detail={`of ${overview.users.total} users`} />
            <Tile label="IN LIVE MODE" value={overview.users.live} detail="trading real money" />
            <Tile label="OPEN POSITIONS" value={overview.users.open_positions} detail="held by the algo now" />
          </section>
        )}
        <section className="panel full-panel">
          <div className="panel-head">
            <div><span className="eyebrow">{overview.user ? `${overview.user.full_name.toUpperCase()} · ` : ''}{shown.mode === 'LIVE' ? 'LIVE TRADES' : 'PAPER TRADES'} · {shown.period === 'day' ? dayName(shown.day).toUpperCase() : PERIODS.find((p) => p.value === shown.period)?.label.toUpperCase()}</span><h2>Net result <span className={tone(overview.result.net)}>{rupees(overview.result.net)}</span></h2></div>
            <span className="tag">{count(overview.result.trades).toUpperCase()}{overview.result.win_rate == null ? '' : ` · ${overview.result.win_rate}% WON`}</span>
          </div>
          <p className="subheading">Gross {rupees(overview.result.gross)}, charges {rupees(overview.result.costs)}{overview.user ? '' : ', all users together'}.</p>
          {shown.period !== 'day' ? <DayBars key={shown.key} days={overview.daily} /> : !overview.result.trades && <p className="day-read">No closed {shown.mode === 'LIVE' ? 'live' : 'paper'} trades on {fullDay(shown.day)}.</p>}
        </section>
        {!overview.user && <section className="panel full-panel">
          <div className="panel-head"><h2>Result per user</h2></div>
          <div className="table-wrap"><table>
            <thead><tr><th>User</th><th className="num">Trades</th><th className="num">Won</th><th className="num">Gross</th><th className="num">Charges</th><th className="num">Net</th></tr></thead>
            <tbody>{overview.people.map((p) => (
              <tr key={p.id}>
                <td><button type="button" className="text-action" onClick={() => setWho(p.id)}>{p.full_name}</button><span className="admin-sub">{p.client_id}</span></td>
                <td className="num">{p.trades}</td>
                <td className="num">{p.win_rate == null ? '—' : `${p.win_rate}%`}</td>
                <td className="num">{rupees(p.gross)}</td>
                <td className="num">{rupees(p.costs)}</td>
                <td className={`num ${tone(p.net)}`}><strong>{rupees(p.net)}</strong></td>
              </tr>
            ))}</tbody>
          </table></div>
        </section>}
        <DayTable key={`table-${shown.key}`} overview={overview} openFirst={shown.period === 'day'} />
      </div> : !error && loading)}

      {tab === 'requests' && (requests ? <>
        <section className="panel full-panel">
          <div className="panel-head"><div><h2>Waiting for you</h2></div><span className="tag">{waiting.length} PENDING</span></div>
          {waiting.length ? <div>{waiting.map((r) => (
            <div className="admin-request" key={r.id}>
              <div><strong>{r.full_name}</strong><small>Client ID {r.client_id} · {r.email}</small><small>Asked {when(r.created_at)}</small></div>
              <div className="admin-actions">
                <button type="button" className="primary-button" disabled={!!busy} onClick={() => void act(r.id, `/api/v1/admin/requests/${r.id}/approve`, `${r.full_name} can sign in now.`)}>{busy === r.id ? 'Saving…' : 'Approve'}</button>
                <button type="button" className="secondary-button" disabled={!!busy} onClick={() => askReject(r)}>Reject</button>
              </div>
            </div>
          ))}</div> : <p className="day-read">No one is waiting. New sign-ups appear here.</p>}
        </section>
        {decided.length > 0 && <section className="panel full-panel">
          <div className="panel-head"><h2>Decided</h2></div>
          <div className="table-wrap"><table>
            <thead><tr><th>Name</th><th>Email</th><th>Decision</th><th>When</th></tr></thead>
            <tbody>{decided.map((r) => (
              <tr key={r.id}><td>{r.full_name}<span className="admin-sub">{r.client_id}</span></td><td>{r.email}</td>
                <td><span className={`status-badge ${r.status === 'approved' ? 'filled' : 'rejected'}`}>{r.status.toUpperCase()}</span></td>
                <td>{when(r.decided_at)}{r.decided_by && <span className="admin-sub">by {r.decided_by}</span>}</td></tr>
            ))}</tbody>
          </table></div>
        </section>}
      </> : !error && loading)}

      {tab === 'users' && (users ? <section className="panel full-panel">
        <div className="panel-head"><h2>Users</h2><span className="tag">{found.length} OF {users.length}</span></div>
        {found.length ? <div className="table-wrap"><table>
          <thead><tr><th>User</th><th>Email</th><th>Account</th><th>Algo</th><th>Broker</th><th className="num">Open</th><th>Last sign-in</th><th>Actions</th></tr></thead>
          <tbody>{found.map((u) => (
            <tr key={u.id}>
              <td><button type="button" className="text-action" onClick={() => void open(u.id, u.full_name)}>{u.full_name}</button><span className="admin-sub">{u.client_id}</span></td>
              <td>{u.email}</td>
              <td><span className={`status-badge ${u.is_active ? 'filled' : 'rejected'}`}>{u.role === 'admin' ? 'ADMIN' : u.is_active ? 'ACTIVE' : 'BLOCKED'}</span></td>
              <td>{u.algo_running ? 'Running' : 'Stopped'}<span className="admin-sub">{u.mode === 'LIVE' ? 'Live money' : 'Paper'}</span></td>
              <td>{brokerText(u)}{u.broker_name && <span className="admin-sub">{u.broker_name.replaceAll('_', ' ')}</span>}</td>
              <td className="num">{u.open_positions}</td>
              <td>{when(u.last_login_at)}<span className="admin-sub">{u.devices ? `Signed in on ${u.devices} device${u.devices === 1 ? '' : 's'}` : 'Not signed in'}</span></td>
              <td>{u.role === 'admin' ? '—' : <div className="admin-actions">
                {u.is_active
                  ? <button type="button" className="danger-button" disabled={!!busy} onClick={() => askBlock(u)}>Block</button>
                  : <button type="button" className="primary-button" disabled={!!busy} onClick={() => void act(u.id, `/api/v1/admin/users/${u.id}/unblock`, `${u.full_name} can sign in again.`)}>Unblock</button>}
                {u.devices > 0 && <button type="button" className="secondary-button" disabled={!!busy} onClick={() => askSignOut(u)}>Sign out</button>}
              </div>}</td>
            </tr>
          ))}</tbody>
        </table></div> : <p className="day-read">No user matches “{search}”.</p>}
      </section> : !error && loading)}

      {tab === 'activity' && (activity ? <section className="panel full-panel">
        <div className="panel-head"><h2>Activity</h2><span className="tag">LAST {activity.length}</span></div>
        <ActivityTable rows={activity} withUser />
      </section> : !error && loading)}

      <GlassFormModal open={!!opening} eyebrow={detail ? `USER · ${detail.user.client_id}` : 'USER'} title={detail?.user.full_name ?? opening?.name ?? ''} onClose={closeUser} className="admin-user-modal">
        {!detail && loading}
        {detail && <>
          <div className="admin-facts">
            <span>Email<strong>{detail.user.email}</strong></span>
            <span>Joined<strong>{when(detail.user.created_at)}</strong></span>
            <span>Broker<strong>{brokerText(detail.user)}</strong></span>
            <span>Algo<strong>{detail.user.algo_running ? 'Running' : 'Stopped'} · {detail.user.mode === 'LIVE' ? 'Live' : 'Paper'}</strong></span>
          </div>
          {modeTabs(detailMode, setDetailMode)}
          {(() => {
            const r = detail.results[detailMode]
            return <>
              <div className="admin-facts">
                <span>Net, all time<strong className={tone(r.total.net)}>{rupees(r.total.net)}</strong></span>
                <span>Trades<strong>{r.total.trades}</strong></span>
                <span>Won<strong>{r.total.win_rate == null ? '—' : `${r.total.win_rate}%`}</strong></span>
                <span>Charges<strong>{rupees(r.total.costs)}</strong></span>
              </div>
              {r.trades.length ? <div className="table-wrap"><table>
                <thead><tr><th>Closed</th><th>Contract</th><th className="num">Qty</th><th className="num">Buy</th><th className="num">Sell</th><th className="num">Net</th></tr></thead>
                <tbody>{r.trades.map((t) => <tr key={t.id}><td>{when(t.closed_at)}</td><td>{t.instrument}<span className="admin-sub">{(t.exit_reason ?? '').replaceAll('_', ' ').toLowerCase()}</span></td><td className="num">{t.quantity}</td><td className="num">{rupees(t.entry_price)}</td><td className="num">{t.exit_price ? rupees(t.exit_price) : '—'}</td><td className={`num ${tone(t.net)}`}>{rupees(t.net)}</td></tr>)}</tbody>
              </table></div> : <p className="day-read">No {detailMode === 'LIVE' ? 'live' : 'paper'} trades yet.</p>}
            </>
          })()}
          <h3 style={{ marginTop: 18 }}>Recent activity</h3>
          <ActivityTable rows={detail.activity} withUser={false} />
        </>}
      </GlassFormModal>
    </div>
  )
}
