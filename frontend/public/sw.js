/*
 * Service worker of the installed app (PWA).
 * It keeps NO page, script or trading data: prices, orders, login and every /api call go straight to
 * the network exactly as on the website. Its only job is to show offline.html when a page is opened
 * without internet. Raise the number in CACHE when offline.html changes.
 */
const CACHE = 'nifty-offline-1'
const OFFLINE_URL = '/offline.html'

self.addEventListener('install', (event) => {
  event.waitUntil(
    caches.open(CACHE)
      .then((cache) => cache.add(new Request(OFFLINE_URL, { cache: 'reload' })))
      .then(() => self.skipWaiting()),
  )
})

self.addEventListener('activate', (event) => {
  event.waitUntil(
    caches.keys()
      .then((keys) => Promise.all(keys.filter((key) => key !== CACHE).map((key) => caches.delete(key))))
      .then(() => self.clients.claim()),
  )
})

self.addEventListener('fetch', (event) => {
  // Only opening a page is handled; everything else is left to the browser.
  if (event.request.mode !== 'navigate' || event.request.method !== 'GET') return
  event.respondWith(
    fetch(event.request).catch(() => caches.match(OFFLINE_URL).then((page) => page || Response.error())),
  )
})
