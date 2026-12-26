import { Fragment, useCallback, useEffect, useMemo, useRef, useState } from 'react'
import { GlassConfirmOptions } from './GlassConfirmModal'
import { GlassFormModal } from './GlassFormModal'
import { GlassSelect } from './GlassSelect'

export type Api = <T>(path: string, init?: RequestInit) => Promise<T>
type Mode = 'PAPER' | 'LIVE'
export type AdminTab = 'overview' | 'requests' | 'users' | 'activity'
type Result = { trades: number; wins: number; losses: number; gross: string; costs: string; net: string; win_rate: number | null }
type Overview = {
  users: { total: number; blocked: number; signed_in: number; algo_running: number; live: number; open_positions: number }
  result: Result
  daily: (Result & { date: string })[]
  people: (Result & { id: string; full_name: string; client_id: string })[]
  choices: { id: string; full_name: string; client_id: string }[]
  /** The chosen user; null while all users are shown together. */
  user: AdminUser | null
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
type Trade = { id: number; user_id: string; mode: Mode; date: string; gross: string; costs: string; instrument: string; quantity: number; entry_price: string; exit_price: string | null; net: string; exit_reason: string | null; opened_at: string | null; closed_at: string }
type Activity = { id: number; at: string; user: string | null; severity: 'INFO' | 'WARNING' | 'ERROR'; category: string; event: string; message: string; instrument: string | null }
type UserDetail = { trades: Record<Mode, Trade[]>; activity: Activity[] }
type DayRow = { user_id: string; mode: Mode; date: string; trades: number; wins: number; losses: number; gross: string; costs: string; net: string }
/** Everything the admin pages show, in one answer. Every choice of user, mode and period is worked out here. */
export type Board = { users: AdminUser[]; requests: AccountRequest[]; days: DayRow[]; trades: Trade[]; age: number }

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
export const completeBoard = (b: Partial<Board>): Board => ({
  users: b.users ?? [], requests: b.requests ?? [], days: b.days ?? [], trades: b.trades ?? [], age: b.age ?? 0,
})

/** Sums in paise, so many small amounts add up exactly. */
const paise = (value: string) => Math.round(Number(value) * 100)
function sum(rows: DayRow[]): Result {
  const t = { trades: 0, wins: 0, losses: 0, gross: 0, costs: 0, net: 0 }
  for (const r of rows) {
    t.trades += r.trades; t.wins += r.wins; t.losses += r.losses
    t.gross += paise(r.gross); t.costs += paise(r.costs); t.net += paise(r.net)
  }
  const decided = t.wins + t.losses
  return {
    ...t, gross: (t.gross / 100).toFixed(2), costs: (t.costs / 100).toFixed(2), net: (t.net / 100).toFixed(2),
    win_rate: decided ? Math.round((t.wins * 10000) / decided) / 100 : null,
  }
}

function workOut(board: Board, mode: Mode, period: number | 'day', day: string, who: string): Overview {
  const first = period === 'day' || period === 0 ? '' : new Date(Date.parse(`${istToday()}T00:00:00Z`) - (period - 1) * 86400000).toISOString().slice(0, 10)
  const rows = board.days.filter((d) => d.mode === mode && (!who || d.user_id === who) && (period === 'day' ? d.date === day : d.date >= first))
  const members = board.users.filter((u) => u.role !== 'admin')  // an admin account does not trade
  const dates = Array.from(new Set(rows.map((r) => r.date))).sort()
  return {
    users: {
      total: members.length, blocked: members.filter((u) => !u.is_active).length, signed_in: members.filter((u) => u.devices > 0).length,
      algo_running: members.filter((u) => u.algo_running).length, live: members.filter((u) => u.mode === 'LIVE').length,
      open_positions: members.reduce((n, u) => n + u.open_positions, 0),
    },
    result: sum(rows),
    daily: dates.map((date) => ({ date, ...sum(rows.filter((r) => r.date === date)) })),
    people: board.users
      .map((u) => ({ id: u.id, full_name: u.full_name, client_id: u.client_id, role: u.role, ...sum(rows.filter((r) => r.user_id === u.id)) }))
      .filter((p) => p.role !== 'admin' || p.trades > 0)
      .sort((a, b) => Number(a.trades === 0) - Number(b.trades === 0) || Number(b.net) - Number(a.net)),
    choices: members,
    user: board.users.find((u) => u.id === who) ?? null,
  }
}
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
function DayTable({ overview, openFirst, names, trades, older }: {
  overview: Overview
  openFirst: boolean
  names: Record<string, string>
  /** The trades at hand (the newest of all users). */
  trades: Trade[]
  /** Asks the server for all trades of a day. */
  older: (date: string) => Promise<Trade[]>
}) {
  const [opened, setOpened] = useState<string | null>(null)
  const [asked, setAsked] = useState<Record<string, Trade[] | 'failed'>>({})
  const days = overview.daily.slice().reverse()
  const current = opened ?? (openFirst && days.length ? days[0].date : '')
  const day = days.find((d) => d.date === current)
  const missing = !!day && trades.filter((t) => t.date === current).length < day.trades && !asked[current]
  useEffect(() => {
    if (!missing) return
    let here = true
    older(current).then((rows) => { if (here) setAsked((a) => ({ ...a, [current]: rows })) })
      .catch(() => { if (here) setAsked((a) => ({ ...a, [current]: 'failed' })) })
    return () => { here = false }
  }, [missing, current, older])
  if (!days.length) return null
  return (
    <section className="panel full-panel">
      <div className="panel-head"><div><h2>Day by day</h2><p className="subheading">Open a day to see its trades.</p></div></div>
      <div className="table-wrap"><table>
        <thead><tr><th>Day</th><th className="num">Trades</th><th className="num">Won</th><th className="num">Lost</th><th className="num">Gross</th><th className="num">Charges</th><th className="num">Net</th></tr></thead>
        <tbody>{days.map((d) => {
          const open = d.date === current
          const answer = asked[d.date]
          const list = open ? (Array.isArray(answer) ? answer : trades.filter((t) => t.date === d.date)) : []
          return (
            <Fragment key={d.date}>
              <tr>
                <td><button type="button" className="text-action" aria-expanded={open} onClick={() => setOpened(open ? '' : d.date)}>{open ? '▾' : '▸'} {fullDay(d.date)}</button></td>
                <td className="num">{d.trades}</td><td className="num">{d.wins}</td><td className="num">{d.losses}</td>
                <td className="num">{rupees(d.gross)}</td><td className="num">{rupees(d.costs)}</td>
                <td className={`num ${tone(d.net)}`}><strong>{rupees(d.net)}</strong></td>
              </tr>
              {list.map((t) => (
                <tr key={`${t.user_id}-${t.id}`} className="day-trade">
                  <td colSpan={2}>{t.instrument}<span className="admin-sub">{overview.user ? '' : `${names[t.user_id] ?? 'Unknown user'} · `}{clock(t.opened_at)} to {clock(t.closed_at)}{t.exit_reason ? ` · ${t.exit_reason.replaceAll('_', ' ').toLowerCase()}` : ''}</span></td>
                  <td className="num" colSpan={2}>{t.quantity} qty<span className="admin-sub">{rupees(t.entry_price)} → {t.exit_price ? rupees(t.exit_price) : '—'}</span></td>
                  <td className="num">{rupees(t.gross)}</td><td className="num">{rupees(t.costs)}</td><td className={`num ${tone(t.net)}`}>{rupees(t.net)}</td>
                </tr>
              ))}
              {open && list.length < d.trades && <tr className="day-trade"><td colSpan={7}>{answer === 'failed' ? 'The trades of this day could not be read. Close and open the day to try again.' : 'Loading trades…'}</td></tr>}
            </Fragment>
          )
        })}</tbody>
      </table></div>
    </section>
  )
}

const brokerText = (u: AdminUser) => (u.broker === 'connected' ? 'Connected' : u.broker === 'expired' ? 'Login expired' : 'Not connected')

/** Activity already read, per choice of user and level: shown at once while it is read again. */
type ActivityStore = Record<string, Activity[]>

/** The content of one admin page. */
export function AdminPanel({ tab, board, failed, onBoard, api, confirm, onNotice, onError }: {
  tab: AdminTab
  board: Board | null
  /** Why the board could not be read, else empty. */
  failed: string
  onBoard: (board: Board) => void
  api: Api
  confirm: (dialog: GlassConfirmOptions | null) => void
  onNotice: (message: string) => void
  onError: (message: string) => void
}) {
  const [mode, setMode] = useState<Mode>('PAPER')
  const [period, setPeriod] = useState<number | 'day'>(30)
  const [day, setDay] = useState(istToday)
  const [who, setWho] = useState('')
  const [events, setEvents] = useState<ActivityStore>({})
  const [eventsFailed, setEventsFailed] = useState('')
  const [activityUser, setActivityUser] = useState('')
  const [severity, setSeverity] = useState('')
  const [search, setSearch] = useState('')
  const [detail, setDetail] = useState<UserDetail | null>(null)
  const [openUser, setOpenUser] = useState('')
  const openingId = useRef('')
  const [detailMode, setDetailMode] = useState<Mode>('PAPER')
  const [busy, setBusy] = useState('')

  const overview = useMemo(() => (board ? workOut(board, mode, period, day, who) : null), [board, mode, period, day, who])
  const names = useMemo(() => Object.fromEntries((board?.users ?? []).map((u) => [u.id, u.full_name])), [board])
  const listed = useMemo(() => (board?.trades ?? []).filter((t) => t.mode === mode && (!who || t.user_id === who)), [board, mode, who])
  const older = useCallback((date: string) => {
    const query = new URLSearchParams({ mode, day: date })
    if (who) query.set('user_id', who)
    return api<Trade[]>(`/api/v1/admin/trades?${query}`)
  }, [api, mode, who])

  const eventsKey = `${activityUser}|${severity}`
  const known = !!board
  useEffect(() => {
    if (!known) return  // the board first; then the activity, so that its page opens without waiting
    let here = true
    const read = () => {
      if (document.hidden) return
      const query = new URLSearchParams({ limit: '150' })
      if (activityUser) query.set('user_id', activityUser)
      if (severity) query.set('severity', severity)
      api<Activity[]>(`/api/v1/admin/activity?${query}`)
        .then((rows) => { if (here) { setEvents((e) => ({ ...e, [eventsKey]: rows })); setEventsFailed('') } })
        .catch((reason) => { if (here) setEventsFailed(text(reason)) })
    }
    read()
    const iv = tab === 'activity' ? setInterval(read, 15000) : undefined
    return () => { here = false; clearInterval(iv) }
  }, [api, known, tab === 'activity', activityUser, severity, eventsKey])

  async function act(key: string, path: string, done: string) {
    confirm(null)
    setBusy(key)
    try {
      onBoard(completeBoard(await api<Partial<Board>>(path, { method: 'POST' })))
      onNotice(done)
    } catch (reason) {
      onError(text(reason))
    } finally {
      setBusy('')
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

  async function open(u: AdminUser) {
    openingId.current = u.id
    setDetail(null)
    setDetailMode(u.mode)
    setOpenUser(u.id)
    try {
      const d = await api<UserDetail>(`/api/v1/admin/users/${u.id}`)
      if (openingId.current === u.id) setDetail(d)  // else closed, or another user was opened meanwhile
    } catch (reason) {
      if (openingId.current === u.id) onError(text(reason))
    }
  }

  function closeUser() {
    openingId.current = ''
    setOpenUser('')
    setDetail(null)
  }

  const modeTabs = (value: Mode, change: (m: Mode) => void) => (
    <div className="desk-tabs" role="group" aria-label="Paper or live trades">
      {(['PAPER', 'LIVE'] as Mode[]).map((m) => <button key={m} type="button" aria-pressed={value === m} className={`desk-tab-btn ${value === m ? 'active' : ''}`} onClick={() => change(m)}>{m === 'PAPER' ? 'Paper' : 'Live'}</button>)}
    </div>
  )
  const waiting = board?.requests.filter((r) => r.status === 'pending') ?? []
  const decided = board?.requests.filter((r) => r.status !== 'pending') ?? []
  const found = board?.users.filter((u) => `${u.full_name} ${u.client_id} ${u.email}`.toLowerCase().includes(search.trim().toLowerCase())) ?? []
  const activity = events[eventsKey]
  const person = board?.users.find((u) => u.id === openUser) ?? null
  const error = tab === 'activity' ? eventsFailed || (board ? '' : failed) : failed
  const loading = <p className="day-read">Loading…</p>

  return (
    <div className="admin-page">
      {tab !== 'requests' && <div className="admin-bar">
        {tab === 'overview' && (
          <div className="admin-actions">
            <GlassSelect value={who} onChange={setWho} ariaLabel="User" minMenuWidth={200} options={[{ value: '', label: 'All users' }, ...(overview?.choices ?? []).map((u) => ({ value: u.id, label: `${u.full_name} · ${u.client_id}` }))]} />
            {modeTabs(mode, setMode)}
            <GlassSelect value={period} onChange={(v) => setPeriod(v === 'day' ? 'day' : Number(v))} ariaLabel="Period" options={PERIODS} minMenuWidth={150} />
            {period === 'day' && <label className="field"><input type="date" aria-label="Day" value={day} max={istToday()} onChange={(e) => e.target.value && setDay(e.target.value)} /></label>}
          </div>
        )}
        {tab === 'users' && <label className="field"><input type="search" placeholder="Search name, client ID or email" aria-label="Search users" value={search} onChange={(e) => setSearch(e.target.value)} /></label>}
        {tab === 'activity' && (
          <div className="admin-actions">
            <GlassSelect value={activityUser} onChange={setActivityUser} ariaLabel="User" minMenuWidth={190} options={[{ value: '', label: 'All users' }, ...(board?.users ?? []).map((u) => ({ value: u.id, label: u.full_name }))]} />
            <GlassSelect value={severity} onChange={setSeverity} ariaLabel="Level" minMenuWidth={150} options={[{ value: '', label: 'All levels' }, { value: 'ERROR', label: 'Errors' }, { value: 'WARNING', label: 'Warnings' }, { value: 'INFO', label: 'Info' }]} />
          </div>
        )}
      </div>}

      {error && <p className="auth-error" role="alert">{error}</p>}

      {tab === 'overview' && (overview ? <>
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
            <Tile label="WAITING REQUESTS" value={waiting.length} detail={waiting.length ? 'Approve or reject in Requests' : 'Nothing to decide'} needsYou={waiting.length > 0} />
            <Tile label="USERS" value={overview.users.total} detail={`${overview.users.signed_in} signed in now${overview.users.blocked ? ` · ${overview.users.blocked} blocked` : ''}`} />
            <Tile label="ALGOS RUNNING" value={overview.users.algo_running} detail={`of ${overview.users.total} users`} />
            <Tile label="IN LIVE MODE" value={overview.users.live} detail="trading real money" />
            <Tile label="OPEN POSITIONS" value={overview.users.open_positions} detail="held by the algo now" />
          </section>
        )}
        <section className="panel full-panel">
          <div className="panel-head">
            <div><span className="eyebrow">{overview.user ? `${overview.user.full_name.toUpperCase()} · ` : ''}{mode === 'LIVE' ? 'LIVE TRADES' : 'PAPER TRADES'} · {period === 'day' ? dayName(day).toUpperCase() : PERIODS.find((p) => p.value === period)?.label.toUpperCase()}</span><h2>Net result <span className={tone(overview.result.net)}>{rupees(overview.result.net)}</span></h2></div>
            <span className="tag">{count(overview.result.trades).toUpperCase()}{overview.result.win_rate == null ? '' : ` · ${overview.result.win_rate}% WON`}</span>
          </div>
          <p className="subheading">Gross {rupees(overview.result.gross)}, charges {rupees(overview.result.costs)}{overview.user ? '' : ', all users together'}.</p>
          {period !== 'day' ? <DayBars key={`${mode}|${period}|${who}`} days={overview.daily} /> : !overview.result.trades && <p className="day-read">No closed {mode === 'LIVE' ? 'live' : 'paper'} trades on {fullDay(day)}.</p>}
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
        <DayTable key={`${mode}|${period}|${day}|${who}`} overview={overview} openFirst={period === 'day'} names={names} trades={listed} older={older} />
      </> : !error && loading)}

      {tab === 'requests' && (board ? <>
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

      {tab === 'users' && (board ? <section className="panel full-panel">
        <div className="panel-head"><h2>Users</h2><span className="tag">{found.length} OF {board.users.length}</span></div>
        {found.length ? <div className="table-wrap"><table>
          <thead><tr><th>User</th><th>Email</th><th>Account</th><th>Algo</th><th>Broker</th><th className="num">Open</th><th>Last sign-in</th><th>Actions</th></tr></thead>
          <tbody>{found.map((u) => (
            <tr key={u.id}>
              <td><button type="button" className="text-action" onClick={() => void open(u)}>{u.full_name}</button><span className="admin-sub">{u.client_id}</span></td>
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

      <GlassFormModal open={!!person} eyebrow={person ? `USER · ${person.client_id}` : ''} title={person?.full_name ?? ''} onClose={closeUser} className="admin-user-modal">
        {person && board && <>
          <div className="admin-facts">
            <span>Email<strong>{person.email}</strong></span>
            <span>Joined<strong>{when(person.created_at)}</strong></span>
            <span>Broker<strong>{brokerText(person)}</strong></span>
            <span>Algo<strong>{person.algo_running ? 'Running' : 'Stopped'} · {person.mode === 'LIVE' ? 'Live' : 'Paper'}</strong></span>
          </div>
          {modeTabs(detailMode, setDetailMode)}
          {(() => {
            const total = sum(board.days.filter((d) => d.user_id === person.id && d.mode === detailMode))
            const trades = detail?.trades?.[detailMode] ?? board.trades.filter((t) => t.user_id === person.id && t.mode === detailMode).slice(0, 20)
            return <>
              <div className="admin-facts">
                <span>Net, all time<strong className={tone(total.net)}>{rupees(total.net)}</strong></span>
                <span>Trades<strong>{total.trades}</strong></span>
                <span>Won<strong>{total.win_rate == null ? '—' : `${total.win_rate}%`}</strong></span>
                <span>Charges<strong>{rupees(total.costs)}</strong></span>
              </div>
              {trades.length ? <div className="table-wrap"><table>
                <thead><tr><th>Closed</th><th>Contract</th><th className="num">Qty</th><th className="num">Buy</th><th className="num">Sell</th><th className="num">Net</th></tr></thead>
                <tbody>{trades.map((t) => <tr key={t.id}><td>{when(t.closed_at)}</td><td>{t.instrument}<span className="admin-sub">{(t.exit_reason ?? '').replaceAll('_', ' ').toLowerCase()}</span></td><td className="num">{t.quantity}</td><td className="num">{rupees(t.entry_price)}</td><td className="num">{t.exit_price ? rupees(t.exit_price) : '—'}</td><td className={`num ${tone(t.net)}`}>{rupees(t.net)}</td></tr>)}</tbody>
              </table></div> : total.trades ? loading : <p className="day-read">No {detailMode === 'LIVE' ? 'live' : 'paper'} trades yet.</p>}
            </>
          })()}
          <h3 style={{ marginTop: 18 }}>Recent activity</h3>
          {detail ? <ActivityTable rows={detail.activity ?? []} withUser={false} /> : loading}
        </>}
      </GlassFormModal>
    </div>
  )
}
