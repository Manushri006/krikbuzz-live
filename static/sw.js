const CACHE_NAME = "krikbuzz-live-v4";
const APP_SHELL = [
  "/",
  "/static/styles.css?v=4",
  "/static/app.js?v=4",
  "/icon.svg",
  "/icon-192.png",
  "/icon-512.png",
  "/manifest.webmanifest"
];

self.addEventListener("install", (event) => {
  event.waitUntil(
    caches.open(CACHE_NAME).then((cache) => cache.addAll(APP_SHELL)).then(() => self.skipWaiting())
  );
});

self.addEventListener("activate", (event) => {
  event.waitUntil(
    caches.keys().then((keys) =>
      Promise.all(keys.filter((k) => k !== CACHE_NAME).map((k) => caches.delete(k)))
    ).then(() => self.clients.claim())
  );
});

self.addEventListener("fetch", (event) => {
  const { request } = event;
  if (request.method !== "GET") return;

  const url = new URL(request.url);
  if (url.origin !== self.location.origin) return;

  // Network-first ONLY for public, non-user-specific match reads.
  // Never cache authenticated endpoints (/predictions, /chat, /ask, /auth, /simulate)
  // or requests carrying an Authorization header.
  const isPublicMatchRead =
    url.pathname === "/api/matches" ||
    /^\/api\/matches\/[^/]+(?:\/(?:scorecard|balls|leaderboard|summaries))?$/.test(url.pathname);
  if (isPublicMatchRead) {
    event.respondWith(
      fetch(request)
        .then((res) => {
          if (res.ok && res.headers.get("Cache-Control") !== "no-store") {
            const clone = res.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(request, clone));
          }
          return res;
        })
        .catch(() => caches.match(request))
    );
    return;
  }

  if (url.pathname.startsWith("/api/") || url.pathname === "/ws") return;

  // Network-first for HTML/JS/CSS/manifest so deployed fixes take effect immediately,
  // falling back to CacheStorage only when offline.
  const isAppShellCode =
    url.pathname === "/" ||
    url.pathname === "/manifest.webmanifest" ||
    url.pathname.endsWith(".js") ||
    url.pathname.endsWith(".css");
  if (isAppShellCode) {
    event.respondWith(
      fetch(request, { cache: "no-cache" })
        .then((res) => {
          if (res.ok) {
            const clone = res.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(request, clone));
          }
          return res;
        })
        .catch(() => caches.match(request))
    );
    return;
  }

  // Cache-first with background refresh for static binary icons
  event.respondWith(
    caches.match(request).then((cached) => {
      const fetchPromise = fetch(request)
        .then((res) => {
          if (res.ok) {
            const clone = res.clone();
            caches.open(CACHE_NAME).then((cache) => cache.put(request, clone));
          }
          return res;
        })
        .catch(() => cached);
      return cached || fetchPromise;
    })
  );
});

// Handle notification click to focus/open the live match tab
self.addEventListener("notificationclick", (event) => {
  event.notification.close();
  event.waitUntil(
    self.clients.matchAll({ type: "window", includeUncontrolled: true }).then((clients) => {
      if (clients.length > 0) return clients[0].focus();
      return self.clients.openWindow("/");
    })
  );
});
