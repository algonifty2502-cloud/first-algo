/** Makes the website installable as an app; public/sw.js explains what the service worker does. */
export function startPwa(): void {
  // Not on the dev server, where a service worker would only get in the way.
  if (!import.meta.env.PROD || !('serviceWorker' in navigator)) return
  window.addEventListener('load', () => {
    // Without it (private browsing, old browser) the website works as before.
    navigator.serviceWorker.register('/sw.js', { updateViaCache: 'none' }).catch(() => undefined)
  })
}
