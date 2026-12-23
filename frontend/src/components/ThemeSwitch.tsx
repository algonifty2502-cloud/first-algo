import { useEffect, useState } from 'react'

export const THEME_KEY = 'nifty.theme'
type Theme = 'light' | 'dark'

/** index.html puts the saved choice on <html> before the first paint; here it is read and changed. */
const currentTheme = (): Theme => (document.documentElement.getAttribute('data-theme') === 'dark' ? 'dark' : 'light')

function applyTheme(theme: Theme) {
  document.documentElement.setAttribute('data-theme', theme)
  const bar = document.querySelector('meta[name="theme-color"]')
  if (bar) bar.setAttribute('content', theme === 'dark' ? '#07090d' : '#eef4fb')
}

export function ThemeSwitch() {
  const [theme, setTheme] = useState<Theme>(currentTheme)

  // The same website open in another tab follows the choice.
  useEffect(() => {
    const follow = (event: StorageEvent) => {
      if (event.key !== THEME_KEY || !event.newValue) return
      const next: Theme = event.newValue === 'dark' ? 'dark' : 'light'
      applyTheme(next)
      setTheme(next)
    }
    window.addEventListener('storage', follow)
    return () => window.removeEventListener('storage', follow)
  }, [])

  const toggle = () => {
    const next: Theme = theme === 'dark' ? 'light' : 'dark'
    applyTheme(next)
    setTheme(next)
    try {
      localStorage.setItem(THEME_KEY, next)
    } catch {
      // Private browsing without storage: the choice lasts until the page is closed.
    }
  }

  return (
    <button type="button" className="theme-switch" role="switch" aria-checked={theme === 'dark'} onClick={toggle}>
      <svg viewBox="0 0 24 24" aria-hidden="true">
        {theme === 'dark'
          ? <path d="M20 14.5A8.5 8.5 0 0 1 9.5 4a8.5 8.5 0 1 0 10.5 10.5z" />
          : <path d="M12 8a4 4 0 1 0 0 8 4 4 0 0 0 0-8zM12 2.5v2M12 19.5v2M2.5 12h2M19.5 12h2M5.3 5.3l1.4 1.4M17.3 17.3l1.4 1.4M5.3 18.7l1.4-1.4M17.3 6.7l1.4-1.4" />}
      </svg>
      Dark mode
      <i aria-hidden="true" />
    </button>
  )
}
