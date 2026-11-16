/* Talent Agent Plus service worker — public pages only (v1.1).
   Cache-first for the public shell (/, index, styles, public script,
   outbox script, manifest, icon) so the sales site loads when the
   network/data is down. Stale-while-revalidate for public read APIs
   (tiers, Discover).
   NEVER cached: the owner app, any /api/owner/* or /api/stripe/* call,
   any POST, any auth response. Owner pages always go to the network
   and degrade gracefully in the page (see app.js) instead of serving
   stale private data.
   Limits, stated plainly: the cache only helps AFTER a first visit
   (install precaches on first load); a first-ever visit offline shows
   the browser's own offline page; cached tiers/Discover can be stale
   until the next online visit; payments never work offline — a
   payment attempt offline queues as PENDING in the outbox, never
   as paid. */
var CACHE = "tap-public-v2";
var SHELL = ["/", "/frontend/index.html", "/frontend/style.css",
             "/frontend/public.js", "/frontend/outbox.js", "/frontend/manifest.json",
             "/frontend/icon.svg"];
var PUBLIC_API = ["/api/public/tiers", "/api/discover/artists",
                  "/api/discover/samples"];

self.addEventListener("install", function(e){
  e.waitUntil(caches.open(CACHE).then(function(c){ return c.addAll(SHELL); })
    .catch(function(){ /* precache is best-effort; fetch handlers still work */ }));
  self.skipWaiting();
});
self.addEventListener("activate", function(e){
  e.waitUntil(caches.keys().then(function(keys){
    return Promise.all(keys.filter(function(k){ return k !== CACHE; })
      .map(function(k){ return caches.delete(k); }));
  }));
  self.clients.claim();
});
function isOwnerOrPrivate(url){
  return url.pathname.indexOf("owner") !== -1
    || url.pathname.indexOf("/api/owner/") === 0
    || url.pathname.indexOf("/api/stripe/") === 0
    || url.pathname.indexOf("/api/app-entry") === 0;
}
self.addEventListener("fetch", function(e){
  var url = new URL(e.request.url);
  if(e.request.method !== "GET" || url.origin !== self.location.origin) return;
  if(isOwnerOrPrivate(url)) return; /* network only, never cached */
  if(PUBLIC_API.indexOf(url.pathname) !== -1){
    /* stale-while-revalidate: serve cache now, refresh in background */
    e.respondWith(caches.match(e.request).then(function(hit){
      var net = fetch(e.request).then(function(res){
        if(res && res.ok){
          var copy = res.clone();
          caches.open(CACHE).then(function(c){ c.put(e.request, copy); });
        }
        return res;
      }).catch(function(){ return hit; });
      return hit || net;
    }));
    return;
  }
  if(url.pathname === "/" || SHELL.indexOf(url.pathname) !== -1){
    /* cache-first for the public shell; fall back to network, then cache */
    e.respondWith(caches.match(e.request).then(function(hit){
      return hit || fetch(e.request).then(function(res){
        if(res && res.ok){
          var copy = res.clone();
          caches.open(CACHE).then(function(c){ c.put(e.request, copy); });
        }
        return res;
      }).catch(function(){
        if(url.pathname === "/") return caches.match("/frontend/index.html");
        return new Response("Talent Agent Plus is offline right now. Your saved copy could not be loaded — please reconnect and try again.",
          {status: 503, headers: {"Content-Type": "text/plain"}});
      });
    }));
  }
});
