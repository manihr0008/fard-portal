/* Easy Sewa — service worker
   Shell cache karda hai, API bilkul nahi. */

const VERSION = "es-v3";
const SHELL = `${VERSION}-shell`;
const ASSETS = `${VERSION}-assets`;

const SHELL_FILES = [
  "/",
  "/manifest.webmanifest",
  "/static/icon-192.png",
  "/static/icon-512.png",
  "/static/apple-icon.png"
];

/* Cache na karan wale path */
const SKIP = [
  "/api/", "/qr/", "/healthz", "/telegram/",
  "/static/EasySewa.apk"
];

const OFFLINE_HTML = `<!DOCTYPE html>
<html lang="pa"><head><meta charset="UTF-8">
<meta name="viewport" content="width=device-width,initial-scale=1">
<title>Offline — Easy Sewa</title>
<style>
*{box-sizing:border-box}
body{margin:0;min-height:100vh;display:grid;place-items:center;
font-family:-apple-system,BlinkMacSystemFont,"Segoe UI",Roboto,sans-serif;
background:linear-gradient(160deg,#f7fbff,#dcebff 55%,#eef6ff);color:#062a63;padding:24px}
.box{max-width:340px;text-align:center;background:#fff;border-radius:28px;
padding:34px 26px;box-shadow:0 20px 50px rgba(10,60,140,.16)}
.i{width:70px;height:70px;margin:0 auto 18px;border-radius:22px;display:grid;
place-items:center;background:linear-gradient(135deg,#0057d9,#4db2ff);color:#fff;
font-size:34px;box-shadow:0 10px 24px rgba(0,87,217,.32)}
h1{font-size:19px;margin:0 0 8px}
p{font-size:13.5px;color:#4a5d7e;line-height:1.6;margin:0 0 20px}
button{width:100%;padding:14px;border:0;border-radius:999px;font-size:15px;
font-weight:700;color:#fff;background:linear-gradient(#3da2ff,#006ae6);
box-shadow:0 8px 20px rgba(0,87,217,.3)}
</style></head>
<body><div class="box">
<div class="i">📡</div>
<h1>Internet ਬੰਦ ਹੈ</h1>
<p>Easy Sewa ਨੂੰ ਚੱਲਣ ਲਈ ਇੰਟਰਨੈੱਟ ਚਾਹੀਦਾ ਹੈ। ਕਨੈਕਸ਼ਨ ਚੈੱਕ ਕਰਕੇ ਦੁਬਾਰਾ ਕੋਸ਼ਿਸ਼ ਕਰੋ।</p>
<button onclick="location.reload()">ਦੁਬਾਰਾ ਕੋਸ਼ਿਸ਼ ਕਰੋ</button>
</div></body></html>`;

/* ---------- install ---------- */
self.addEventListener("install", e => {
  e.waitUntil((async () => {
    const c = await caches.open(SHELL);
    await Promise.allSettled(
      SHELL_FILES.map(f => c.add(new Request(f, { cache: "reload" })))
    );
    await self.skipWaiting();
  })());
});

/* ---------- activate ---------- */
self.addEventListener("activate", e => {
  e.waitUntil((async () => {
    const keys = await caches.keys();
    await Promise.all(
      keys.filter(k => !k.startsWith(VERSION)).map(k => caches.delete(k))
    );
    await self.clients.claim();
  })());
});

/* ---------- message ---------- */
self.addEventListener("message", e => {
  if (e.data === "SKIP_WAITING") self.skipWaiting();
  if (e.data === "CLEAR") {
    e.waitUntil(caches.keys().then(k => Promise.all(k.map(x => caches.delete(x)))));
  }
});

/* ---------- helpers ---------- */
function cacheable(res) {
  if (!res || !res.ok) return false;
  if (res.type === "opaque") return false;
  const cc = res.headers.get("Cache-Control") || "";
  return !/no-store|no-cache|private/i.test(cc);
}

async function put(cacheName, req, res) {
  if (!cacheable(res)) return;
  try {
    const c = await caches.open(cacheName);
    await c.put(req, res.clone());
  } catch (_) {}
}

async function offline() {
  return new Response(OFFLINE_HTML, {
    status: 200,
    headers: { "Content-Type": "text/html; charset=utf-8", "Cache-Control": "no-store" }
  });
}

/* ---------- fetch ---------- */
self.addEventListener("fetch", e => {
  const req = e.request;

  if (req.method !== "GET") return;

  const url = new URL(req.url);
  if (url.origin !== self.location.origin) return;
  if (SKIP.some(p => url.pathname.startsWith(p))) return;

  /* Page navigation — network first, cache fallback, offline page */
  if (req.mode === "navigate") {
    e.respondWith((async () => {
      try {
        const res = await fetch(req);
        await put(SHELL, "/", res);
        return res;
      } catch (_) {
        const cached = await caches.match("/");
        return cached || offline();
      }
    })());
    return;
  }

  /* Static assets — stale while revalidate */
  if (url.pathname.startsWith("/static/") || url.pathname === "/manifest.webmanifest") {
    e.respondWith((async () => {
      const cached = await caches.match(req);
      const net = fetch(req).then(res => { put(ASSETS, req, res); return res; })
        .catch(() => null);
      return cached || (await net) || new Response("", { status: 504 });
    })());
    return;
  }

  /* Baaki sab — network first, phir cache */
  e.respondWith((async () => {
    try {
      const res = await fetch(req);
      await put(ASSETS, req, res);
      return res;
    } catch (_) {
      const cached = await caches.match(req);
      return cached || new Response("", { status: 504 });
    }
  })());
});