import { useCallback, useEffect, useRef, useState } from 'react'
import { AdminPanel, AdminTab, Api, Board, completeBoard } from './AdminPanel'
import { GlassConfirmModal, GlassConfirmOptions } from './GlassConfirmModal'
import { GlassToastViewport, ToastItem, ToastTone, getToastDurationMs } from './GlassToastViewport'
import { NavIcon } from './Icons'
import { PageGuard } from './PageGuard'
import { ThemeSwitch } from './ThemeSwitch'

const PAGES: { key: AdminTab; path: string; label: string; intro: string }[] = [
  { key: 'overview', path: '/admin', label: 'Overview', intro: 'All users together: who is active and what the trades brought.' },
  { key: 'requests', path: '/admin/requests', label: 'Requests', intro: 'New accounts wait here until you approve them.' },
  { key: 'users', path: '/admin/users', label: 'Users', intro: 'Every account, its algo and its broker.' },
  { key: 'activity', path: '/admin/activity', label: 'Activity', intro: 'What happened in every account, newest first.' },
]

const pageOf = (pathname: string) => PAGES.find((p) => p.path === pathname.replace(/\/+$/, '').toLowerCase()) ?? PAGES[0]

const READ_EVERY_MS = 15000
const STORE = 'nifty.adminBoard'

/** The last figures of this tab, so that a reload shows them at once. Gone with the sign-out and with the tab. */
function storedBoard(owner: string): Board | null {
  try {
    const kept = JSON.parse(sessionStorage.getItem(STORE) ?? 'null') as { owner: string; board: Partial<Board> } | null
    return kept?.owner === owner ? completeBoard(kept.board) : null
  } catch {
    return null
  }
}

/** The whole website of an admin account: only the admin pages, nothing to trade with. */
export function AdminApp({ user, api, onSignOut }: {
  user: { full_name: string; client_id: string }
  api: Api
  onSignOut: () => void
}) {
  const [page, setPage] = useState(() => pageOf(window.location.pathname))
  const [navOpen, setNavOpen] = useState(false)
  const [board, setBoard] = useState<Board | null>(() => storedBoard(user.client_id))
  const [failed, setFailed] = useState('')
  const [connected, setConnected] = useState<boolean | null>(null)
  const [reload, setReload] = useState(0)
  const changes = useRef(0)
  const [dialog, setDialog] = useState<GlassConfirmOptions | null>(null)
  const [toasts, setToasts] = useState<ToastItem[]>([])

  const go = (next: (typeof PAGES)[number]) => {
    setPage(next)
    setNavOpen(false)
    if (window.location.pathname !== next.path) {
      window.history.pushState({}, '', next.path)
      window.scrollTo(0, 0)
    }
  }

  useEffect(() => {
    // Any other address belongs to the trading pages, which an admin account does not have.
    const current = pageOf(window.location.pathname)
    if (window.location.pathname !== current.path) window.history.replaceState({}, '', current.path)
    const onPopState = () => setPage(pageOf(window.location.pathname))
    window.addEventListener('popstate', onPopState)
    return () => window.removeEventListener('popstate', onPopState)
  }, [])

  useEffect(() => {
    let here = true
    let again: number | undefined
    const read = () => {
      window.clearTimeout(again)
      const before = changes.current
      api<Partial<Board>>('/api/v1/admin/board').then((answer) => {
        // Sent before the admin approved or blocked someone: the answer to that is newer.
        if (!here || before !== changes.current) return
        const next = completeBoard(answer)
        setBoard(next)
        setFailed('')
        setConnected(true)
        // The server answers from memory and reads the database meanwhile: fetch that a moment later.
        if (next.age > 5) again = window.setTimeout(read, 2000)
      }).catch((reason) => {
        if (!here) return
        setConnected(false)
        setFailed(reason instanceof Error ? reason.message : 'The server did not answer.')
      })
    }
    const visible = () => { if (!document.hidden) read() }
    read()
    const iv = setInterval(visible, READ_EVERY_MS)
    document.addEventListener('visibilitychange', visible)
    return () => {
      here = false
      clearInterval(iv)
      window.clearTimeout(again)
      document.removeEventListener('visibilitychange', visible)
    }
  }, [api, reload])

  useEffect(() => {
    if (!board) return
    try { sessionStorage.setItem(STORE, JSON.stringify({ owner: user.client_id, board })) } catch { /* too large or not allowed */ }
    return () => { try { sessionStorage.removeItem(STORE) } catch { /* storage unavailable */ } }
  }, [board, user.client_id])

  useEffect(() => {
    if (!navOpen) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setNavOpen(false) }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [navOpen])

  const onBoard = (next: Board) => {
    changes.current += 1
    setBoard(next)
  }
  const pending = board?.requests.filter((r) => r.status === 'pending').length ?? 0

  const say = (message: string, tone: ToastTone) => setToasts((prev) => [
    ...prev.slice(-4), { id: `${Date.now()}-${Math.random().toString(36).slice(2, 8)}`, message, tone, durationMs: getToastDurationMs(message) },
  ])
  const dismiss = useCallback((id: string) => setToasts((prev) => prev.filter((t) => t.id !== id)), [])
  const closeDialog = useCallback(() => setDialog(null), [])

  return (
    <div className="app-shell mode-paper">
      <aside className={`sidebar ${navOpen ? 'nav-open' : ''}`}>
        <div className="brand"><img className="brand-mark brand-logo" src="/logo-192.png" alt="NIFTY System Desk logo" width={34} height={34} /><span>NIFTY<span className="brand-sub">ADMIN</span></span><button type="button" className="nav-close" aria-label="Close menu" onClick={() => setNavOpen(false)}>×</button></div>
        <nav aria-label="Admin pages">{PAGES.map((p) => (
          <button key={p.key} title={p.label} aria-current={page.key === p.key ? 'page' : undefined} className={`nav-item ${page.key === p.key ? 'active' : ''}`} onClick={() => go(p)}>
            <NavIcon name={p.key} />{p.label}
            {p.key === 'requests' && pending > 0 && <span className="nav-count" aria-label={`${pending} waiting`}>{pending}</span>}
          </button>
        ))}</nav>
        <ThemeSwitch />
        <div className="side-bottom">
          <div style={{ display: 'flex', alignItems: 'center', gap: '6px' }}>
            <span className={`tiny-dot ${connected ? 'on' : ''}`} />
            <span style={{ fontSize: '11px', fontWeight: 600 }}>SERVER {connected == null ? 'CHECKING' : connected ? 'CONNECTED' : 'NOT ANSWERING'}</span>
          </div>
        </div>
      </aside>
      {navOpen && <div className="nav-backdrop" role="presentation" onClick={() => setNavOpen(false)} />}
      <main className="main-area">
        <header className="topbar">
          <div className="topbar-title"><button type="button" className="nav-toggle" aria-label="Open menu" aria-expanded={navOpen} onClick={() => setNavOpen(true)}><span /><span /><span /></button><span className="crumb">ADMIN /</span> {page.label}</div>
          <div className="top-actions">
            <span className="account-label">{user.full_name} · {user.client_id}</span>
            <button className="icon-button" onClick={() => setReload((n) => n + 1)} aria-label="Refresh" title="Refresh">↻</button>
            <button className="signout-button" onClick={onSignOut}>Sign out</button>
            <span className="date-label">{new Date().toLocaleDateString('en-IN', { weekday: 'short', day: '2-digit', month: 'short', year: 'numeric' })}</span>
          </div>
        </header>
        <section className="content">
          <div className="page-heading"><div><h1>{page.label}</h1><p className="subheading">{page.intro}</p></div></div>
          <PageGuard resetKey={`${page.key}-${reload}`}><AdminPanel tab={page.key} board={board} failed={failed} onBoard={onBoard} api={api} confirm={setDialog} onNotice={(m) => say(m, 'success')} onError={(m) => say(m, 'error')} /></PageGuard>
        </section>
      </main>
      <GlassToastViewport toasts={toasts} onDismiss={dismiss} />
      <GlassConfirmModal dialog={dialog} onClose={closeDialog} />
    </div>
  )
}
