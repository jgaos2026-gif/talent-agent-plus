/* Talent Agent Plus — offline action outbox (v1.1).
   Browser half of the outbox (server half: outbox.py + POST
   /api/outbox/sync). When an action cannot reach the server, it is
   queued in localStorage with an idempotency key, shown as PENDING,
   and replayed automatically when connectivity returns (online event
   + next load). Nothing is silently dropped: a sync result is
   synced / failed (stays queued, error shown) / needs-review
   (stays queued for the owner — never auto-applied).

   HONEST BOUNDARY — do not soften this in the UI:
   - A first-ever visit with zero network cannot load at all. The
     outbox only helps after a first visit populated the cache.
   - A payment attempt offline is queued as PENDING — never paid.
     Creating a Checkout Session charges nothing; the payment only
     becomes real when Stripe reports it paid and the session is
     confirmed after reconnect.
   - Clearing money (collect / merch clear / pay-cut) is NEVER
     auto-applied from the queue: it always goes to owner review,
     because cleared money is split by 11VT and cannot be un-split.
   - Anything needing live Supabase/Stripe confirmation is queued,
     not completed. Sign-in needs a connection the first time.
   - The queue lives in this browser's localStorage. Clearing
     browser data or switching phones loses it.

   Kinds (must match outbox.py KINDS): signup, trial.claim,
   booking.offer, merch.order, discover.connect, task.add,
   call.schedule, stripe.checkout, stripe.confirm,
   booking.collect / merch.clear / booking.pay-cut (money — always
   needs-review on sync). A queued signup holds the chosen password
   until it syncs, then the item is dropped from the queue. */
var TapOutbox = (function () {
  var KEY = "tap_outbox_v1";
  var KINDS = {
    "signup": {label: "Create artist account", payment: false},
    "trial.claim": {label: "Claim 7-day free trial", payment: false},
    "booking.offer": {label: "Offer booking", payment: false},
    "merch.order": {label: "Order merch", payment: false},
    "discover.connect": {label: "Request connection (Discover)", payment: false},
    "task.add": {label: "Add task", payment: false},
    "call.schedule": {label: "Schedule call (log only)", payment: false},
    "stripe.checkout": {label: "Create Stripe Checkout Session", payment: true},
    "stripe.confirm": {label: "Confirm a paid Stripe session", payment: true},
    "booking.collect": {label: "Collect cleared booking money", payment: true},
    "merch.clear": {label: "Clear merch order money", payment: true},
    "booking.pay-cut": {label: "Pay collaborator cut (from V8)", payment: true}
  };
  var lastResults = null;
  function load() {
    try { return JSON.parse(localStorage.getItem(KEY) || "[]"); }
    catch (e) { return []; }
  }
  function save(items) {
    try { localStorage.setItem(KEY, JSON.stringify(items)); } catch (e) {}
  }
  function newKey() {
    if (window.crypto && crypto.randomUUID) return crypto.randomUUID().replace(/-/g, "");
    return "k" + Date.now().toString(36) + Math.random().toString(36).slice(2, 10);
  }
  function esc(s) {
    return String(s == null ? "" : s).replace(/[&<>"']/g, function (c) {
      return {"&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;"}[c];
    });
  }
  function enqueue(kind, path, body) {
    var items = load();
    var item = {idempotency_key: newKey(), kind: kind, path: path, body: body || {},
      status: "pending", attempts: 0, created_at: new Date().toISOString(), last_error: null};
    items.push(item);
    save(items);
    render();
    return item;
  }
  function pending() { return load().filter(function (i) { return i.status === "pending" || i.status === "failed" || i.status === "needs-review"; }); }
  function pendingCount() { return pending().length; }
  function label(kind) { return (KINDS[kind] || {label: kind}).label; }
  function isPayment(kind) { return !!(KINDS[kind] || {}).payment; }
  /* Send now if online, else queue it. Resolves with the server
     result; rejects with an Error whose .queued flag is set when the
     action was saved offline instead of sent. */
  async function sendOrQueue(kind, path, body, token) {
    var key = newKey();
    var headers = {"Content-Type": "application/json", "Idempotency-Key": key};
    if (token) headers["Authorization"] = "Bearer " + token;
    try {
      var r = await fetch(path, {method: "POST", headers: headers,
        body: JSON.stringify(body || {})});
      var data;
      try { data = await r.json(); } catch (e) { data = {}; }
      if (!r.ok) throw new Error(data.error || ("request failed: " + r.status));
      return data;
    } catch (e) {
      if (!navigator.onLine || e instanceof TypeError) {
        var items = load();
        items.push({idempotency_key: key, kind: kind, path: path, body: body || {},
          status: "pending", attempts: 0, created_at: new Date().toISOString(), last_error: null});
        save(items);
        render();
        var q = new Error(isPayment(kind)
          ? "Saved offline — PENDING, not paid. It will be checked when you are back online; it is never claimed as paid before Stripe confirms it."
          : "Saved offline — PENDING. It will send automatically when you are back online.");
        q.queued = true;
        throw q;
      }
      throw e;
    }
  }
  /* Replay every outstanding item to /api/outbox/sync. Synced items
     are dropped from the queue; failed / needs-review items stay,
     visible, with their error/reason. Returns the summary. */
  async function sync(token) {
    var items = pending();
    if (!items.length) { render(); return {synced: 0, failed: 0, needsReview: 0}; }
    if (!navigator.onLine) return {synced: 0, failed: 0, needsReview: 0, offline: true};
    var headers = {"Content-Type": "application/json"};
    if (token) headers["Authorization"] = "Bearer " + token;
    var r = await fetch("/api/outbox/sync", {method: "POST", headers: headers,
      body: JSON.stringify({items: items})});
    var data;
    try { data = await r.json(); } catch (e) { data = {}; }
    if (!r.ok) throw new Error(data.error || ("sync failed: " + r.status));
    lastResults = data.results || [];
    var byKey = {};
    (data.results || []).forEach(function (res) { byKey[res.idempotency_key] = res; });
    var kept = [], summary = {synced: 0, failed: 0, needsReview: 0};
    load().forEach(function (item) {
      var res = byKey[item.idempotency_key];
      if (!res) { kept.push(item); return; }
      if (res.status === "synced") { summary.synced++; return; } // drop it
      item.status = res.status === "needs-review" ? "needs-review" : "failed";
      item.last_error = res.reason || res.error || "sync failed";
      item.attempts = (item.attempts || 0) + 1;
      if (item.status === "needs-review") summary.needsReview++; else summary.failed++;
      kept.push(item);
    });
    save(kept);
    render();
    return summary;
  }
  function render() {
    var el = document.getElementById("outbox-panel");
    if (!el) return;
    var items = pending();
    if (!items.length) { el.innerHTML = ""; return; }
    var h = '<div class="card"><h2>Saved offline — waiting to send (' + items.length + ')</h2>'
      + '<p class="muted">These actions are saved on this phone only. They send automatically when you are back online. Nothing here is complete until the server confirms it — a payment below is PENDING, never paid, and cleared money is never applied by the queue: it waits for owner review.</p>';
    items.forEach(function (item) {
      var tag = item.status === "needs-review" ? "NEEDS OWNER REVIEW"
        : item.status === "failed" ? "FAILED — will retry" : "PENDING";
      h += '<p><b>' + esc(label(item.kind)) + '</b> — <b>' + tag + '</b>'
        + (isPayment(item.kind) ? ' — <b>not paid</b>' : '')
        + ' <span class="muted">saved ' + esc(item.created_at) + '</span>'
        + (item.last_error ? '<br><span style="color:#e06c5a">' + esc(item.last_error) + '</span>' : '')
        + '</p>';
    });
    h += '</div>';
    el.innerHTML = h;
  }
  return {enqueue: enqueue, pending: pending, pendingCount: pendingCount,
    sendOrQueue: sendOrQueue, sync: sync, render: render,
    label: label, isPayment: isPayment,
    lastResults: function () { return lastResults; }};
})();
