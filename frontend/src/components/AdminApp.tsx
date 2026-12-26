import { useCallback, useEffect, useState } from 'react'
import { AdminPanel, AdminTab, Api } from './AdminPanel'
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

/** The whole website of an admin account: only the admin pages, nothing to trade with. */
export function AdminApp({ user, api, onSignOut }: {
  user: { full_name: string; client_id: string }
  api: Api
  onSignOut: () => void
}) {
  const [page, setPage] = useState(() => pageOf(window.location.pathname))
  const [navOpen, setNavOpen] = useState(false)
  const [pending, setPending] = useState(0)
  const [connected, setConnected] = useState<boolean | null>(null)
  const [reload, setReload] = useState(0)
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
    const read = () => api<{ pending: number }>('/api/v1/admin/pending')
      .then((r) => { setPending(r.pending); setConnected(true) })
      .catch(() => setConnected(false))
    void read()
    const iv = setInterval(() => void read(), 30000)
    return () => clearInterval(iv)
  }, [api])

  useEffect(() => {
    if (!navOpen) return
    const onKey = (e: KeyboardEvent) => { if (e.key === 'Escape') setNavOpen(false) }
    document.addEventListener('keydown', onKey)
    return () => document.removeEventListener('keydown', onKey)
  }, [navOpen])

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
          <PageGuard resetKey={`${page.key}-${reload}`}><AdminPanel tab={page.key} reload={reload} api={api} onPending={setPending} confirm={setDialog} onNotice={(m) => say(m, 'success')} onError={(m) => say(m, 'error')} /></PageGuard>
        </section>
      </main>
      <GlassToastViewport toasts={toasts} onDismiss={dismiss} />
      <GlassConfirmModal dialog={dialog} onClose={closeDialog} />
    </div>
  )
}
