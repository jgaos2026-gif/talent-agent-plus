"""Offline action outbox — Talent Agent Plus (v1.1).

The rule John set 2026-11-16: EVERYTHING must still work when he has
no more mobile data — not just the public pages. This module is the
server-side half of that promise, and the browser half lives in
frontend/outbox.js (same rules, same kind names, same boundary).

How it works
------------
* The browser queues an action it could not send (localStorage) with a
  client-generated idempotency key, shows it as PENDING, and replays
  the queue to POST /api/outbox/sync when connectivity returns
  (``online`` event + next load). Nothing is ever silently dropped:
  a sync result is ``synced``, ``failed`` (kept in the queue, error
  shown, retryable) or ``needs-review`` (kept in the queue for the
  owner to decide — never auto-retried).
* The server keeps a replay cache keyed by (token, idempotency key).
  Replaying a key returns the original result with
  ``idempotent_replay: true`` and applies NOTHING twice. The same
  protection covers direct POSTs that carry an ``Idempotency-Key``
  header (signup, booking offer, merch order, Stripe confirm).
* Money is special. A payment attempt made offline is queued as
  PENDING — never claimed as paid. Creating a Checkout Session from
  the queue only ever creates the session; the tier / booking / merch
  payment becomes real ONLY when Stripe reports it paid and
  /api/stripe/confirm records it. Clearing money (``booking.collect``,
  ``merch.clear``, ``booking.pay-cut``) is NEVER auto-retried: those
  kinds always go to ``needs-review`` so the owner checks the ledger
  first, because cleared money can never be un-split (11VT) and a
  double collect is refused by the engine. The 7-day trial stays one
  time per email ever — a queued trial claim replays to the same
  claim, never a second trial.

Honest boundary — what genuinely cannot work offline
-----------------------------------------------------
* A hosted web app cannot load at all on a FIRST-EVER visit with zero
  network. The outbox only helps after a first visit populated the
  cache (service worker) and the queue (localStorage).
* Payments / Stripe can never complete offline. A payment attempt
  offline is queued as pending, never paid, and only becomes real
  when Stripe confirms it after reconnect.
* Anything needing live Supabase / Stripe confirmation is queued,
  not completed. Sign-in itself needs a connection the first time
  (there is no cached session to trust blindly).
* Queued data lives in this browser's localStorage (v1). Clearing
  browser data, or switching phones, loses the queue — the server
  never sees an action that was never synced. A packaged phone app
  must move tokens AND the queue to platform secure storage.

Standing rules preserved: 11VT rates (V1 15, V2 7.5, V3 3.5, V4 5,
V5 2, V6 15, V7 residual, V8 20, V9 10, V10 8, V11 2), cuts out of
V8 only, cleared money only, 7-day trial one time per email ever,
JGA discounts (Starter 30% / Pro 40% / Full Label 50%), hidden owner
route unchanged, owner's-room secrecy (no owner data on the public
side — the outbox list never shows another artist's actions).
"""

import time
import uuid

# The boundary, in one place, so the policy endpoint, the frontend
# and the README all say the same thing.
OFFLINE_BOUNDARY = (
    "A hosted web app cannot load at all on a first-ever visit with "
    "zero network. Payments/Stripe can never complete offline: a "
    "payment attempt offline is queued as pending, never claimed as "
    "paid. Anything needing live Supabase/Stripe confirmation is "
    "queued, not completed. A queued action is only real once the "
    "server confirms it after reconnect."
)

# kind -> {auto_retry, is_payment, label, review_reason}
# auto_retry True means the server may safely apply the action from
# the sync endpoint (the replay cache makes a second delivery a
# no-op). False means the sync endpoint flags it needs-review instead
# of applying it blindly.
KINDS = {
    "signup": {
        "auto_retry": True, "is_payment": False,
        "label": "Create artist account",
        "note": "Replay-protected by idempotency key. The queued item holds the chosen password until it syncs, then it is dropped from the queue."},
    "trial.claim": {
        "auto_retry": True, "is_payment": False,
        "label": "Claim 7-day free trial",
        "note": "One time per email, ever — a replay returns the original claim, never a second trial."},
    "booking.offer": {
        "auto_retry": True, "is_payment": False,
        "label": "Offer booking",
        "note": "Replay-protected by idempotency key; a second delivery returns the original booking."},
    "merch.order": {
        "auto_retry": True, "is_payment": False,
        "label": "Order merch",
        "note": "Replay-protected by idempotency key; stock is decremented once, not per delivery."},
    "discover.connect": {
        "auto_retry": True, "is_payment": False,
        "label": "Request connection (Discover)",
        "note": "Replay-protected by idempotency key."},
    "task.add": {
        "auto_retry": True, "is_payment": False,
        "label": "Add task",
        "note": "Replay-protected by idempotency key."},
    "call.schedule": {
        "auto_retry": True, "is_payment": False,
        "label": "Schedule call (log only)",
        "note": "Calls are schedule/log/script only, never live telephony. Replay-protected by idempotency key."},
    "stripe.checkout": {
        "auto_retry": True, "is_payment": True,
        "label": "Create Stripe Checkout Session",
        "note": "PENDING — never paid. Creating the session charges nothing; the payment only becomes real when Stripe reports it paid and the session is confirmed after reconnect."},
    "stripe.confirm": {
        "auto_retry": True, "is_payment": True,
        "label": "Confirm a paid Stripe session",
        "note": "PENDING — never paid until Stripe confirms it. Idempotent on the Stripe session id: confirming the same paid session twice records it once."},
    "booking.collect": {
        "auto_retry": False, "is_payment": True,
        "label": "Collect cleared booking money",
        "note": "PENDING — never cleared by the queue. Never auto-retried: cleared money is split by 11VT and cannot be un-split.",
        "review_reason": "Clearing money must never be auto-retried. Check the booking and the 11VT receipt first — this money may already be collected."},
    "merch.clear": {
        "auto_retry": False, "is_payment": True,
        "label": "Clear merch order money",
        "note": "PENDING — never cleared by the queue. Never auto-retried: cleared money is split by 11VT and cannot be un-split.",
        "review_reason": "Clearing money must never be auto-retried. Check the order and the merch receipt first — this money may already be cleared."},
    "booking.pay-cut": {
        "auto_retry": False, "is_payment": True,
        "label": "Pay collaborator cut (from V8)",
        "note": "PENDING — never paid by the queue. Never auto-retried: a cut out of V8 cannot be taken back.",
        "review_reason": "Paying a cut must never be auto-retried. Check the receipt first — this cut may already be paid."},
}


def new_idempotency_key():
    """A fresh client-generated key (uuid4 hex). One key per action."""
    return uuid.uuid4().hex


def classify(kind):
    """Sync policy for a kind. Unknown kinds are never auto-retried."""
    k = KINDS.get(kind)
    if k is None:
        return {"auto_retry": False, "is_payment": False,
                "label": kind or "unknown action",
                "note": "Unknown action kind — flagged for owner review, never auto-applied.",
                "review_reason": "Unknown action kind %r — the owner must decide what it is before it is applied." % (kind,)}
    return dict(k)


def is_payment_kind(kind):
    return bool(classify(kind).get("is_payment"))


def stale_mark(data, cached_at=None):
    """Wrap last-known data so no UI can show it as fresh.

    Returns {"stale": True, "cached_at": <ISO timestamp>, "data": ...}.
    Callers must render the STALE label and the timestamp."""
    return {"stale": True,
            "cached_at": cached_at or time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "data": data}


class Outbox:
    """Server-side mirror of the browser queue (in-memory, v1).

    The browser owns the durable queue (localStorage); this class is
    what the sync endpoint uses to decide, per item, whether to
    apply, replay, fail, or flag for review — and what the tests
    exercise. One entry per idempotency key: enqueueing the same key
    twice returns the original entry and creates nothing new."""

    def __init__(self):
        self._items = {}

    def enqueue(self, item):
        key = (item or {}).get("idempotency_key") or new_idempotency_key()
        if key in self._items:
            return self._items[key], False
        entry = {"idempotency_key": key,
                 "kind": (item or {}).get("kind", ""),
                 "path": (item or {}).get("path", ""),
                 "body": (item or {}).get("body") or {},
                 "status": "pending",
                 "attempts": 0,
                 "created_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
                 "last_error": None,
                 "result": None}
        self._items[key] = entry
        return entry, True

    def pending(self):
        # Outstanding = still owed an outcome: pending, failed, and
        # needs-review items are all kept visible, never dropped.
        return [i for i in self._items.values()
                if i["status"] in ("pending", "failed", "needs-review")]

    def get(self, key):
        return self._items.get(key)

    def mark_synced(self, key, result=None):
        item = self._items.get(key)
        if item is None:
            return None
        item["status"] = "synced"
        item["result"] = result
        return item

    def mark_failed(self, key, error):
        item = self._items.get(key)
        if item is None:
            return None
        item["status"] = "failed"
        item["attempts"] += 1
        item["last_error"] = str(error)
        return item

    def mark_needs_review(self, key, reason):
        item = self._items.get(key)
        if item is None:
            return None
        item["status"] = "needs-review"
        item["attempts"] += 1
        item["last_error"] = str(reason)
        return item

    def public_list(self):
        """Queue as the UI shows it: status and labels only. Bodies
        are never listed (a signup body holds a password) — the UI
        shows kind + status + error, never the payload."""
        return [{"idempotency_key": i["idempotency_key"][:12] + "…",
                 "kind": i["kind"],
                 "label": classify(i["kind"])["label"],
                 "status": i["status"],
                 "created_at": i["created_at"],
                 "last_error": i["last_error"]}
                for i in self._items.values()]
