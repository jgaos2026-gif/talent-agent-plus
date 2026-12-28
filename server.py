"""Talent Agent Plus — actual app, v1.

A real, runnable phone app (not a mockup, not a demo dashboard):
a stdlib-only Python HTTP server wrapping the verified
TalentAgentPlusComplete engine, plus a phone-first PWA frontend
in frontend/. Open http://127.0.0.1:8080/ after starting it.

    python3 server.py [--port 8080] [--host 127.0.0.1]

Auth: owner setup once, then owner/artist login with passwords
(PBKDF2 hashes in the engine, session tokens, 24h TTL). Every
mutating call needs a Bearer token. Artists can act only for
themselves; the owner can act for any artist.

Money rules, unchanged from the engine:
- Bookings and merch are split ONLY when cleared, with the real
  11VT (V1 15, V2 7.5, V3 3.5, V4 5, V5 2, V6 15, V7 residual,
  V8 20, V9 10, V10 8, V11 2). Collaborator cuts come out of V8 only.
- Stripe Checkout (stripe_adapter.py) creates Checkout Sessions /
  PaymentIntents when STRIPE_SECRET_KEY is set — live for sk_live_,
  test for sk_test_. A payment becomes a receipt here ONLY after
  Stripe reports the session paid, recorded through the existing
  collect()/clear_merch_order() paths (same 11VT ledger, same split).
  With no key set, Stripe is NOT_CONNECTED and payments stay
  receipt-only, exactly as before. The app itself moves no bank
  funds directly; Stripe processes the charge. No live distributor,
  no live social post. Posts are drafts, releases export locally.
- Cleared status is NEVER toggled by a click. Clearing requires
  the cleared amount, and it must equal the order/booking amount
  the engine checks.

Public / owner split:
- "/" is the public sales site: hero, prices, create account,
  first-month half-off offer, Discover. It has NO owner login and
  NO link to the owner portal.
- The working app (owner + artist dashboard, BCT proof, 11VT, AVA
  notes) lives ONLY at the hidden owner-portal route below — no link
  from any public page points to it. The route is obscurity, not
  security: the owner password is still the gate. An authenticated
  artist can learn the route from GET /api/app-entry (token required);
  unauthenticated visitors cannot.
- Owner pages degrade gracefully offline (cached public data, clear
  offline state, never a hard crash); the service worker caches
  public pages/assets only, never owner pages or auth responses.

Limits, stated so they cannot drift:
- v1 is SINGLE-PROCESS and IN-MEMORY by default. Restarting the server
  clears all artists, bookings, shop, campaigns, and sessions. That is the
  engine's own in-memory token/store design, not a bug to hide.
  A public multi-user Play Store release needs a real database
  with transactions before it can serve many phones at once.
- Supabase mode: when SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY are set
  in the environment, the server uses the Supabase project as its durable
  store (supabase_store.py, stdlib PostgREST, service-role key held by
  the server only). Money/state changes go through the
  security-definer functions. (The free trial was removed 2026-11-16;
  migration 003_remove_trial.sql drops the trial objects — it is
  added, not applied; applying it is a Supabase-dashboard step.)
  If Supabase is unset or unreachable
  at startup, the server runs in-memory exactly as before and says so
  on /api/health ("store": "in-memory"). The runtime engine still holds
  live state in memory in v1 — the adapter is the durable-store client,
  not a full engine-to-Postgres migration (that is verified against the
  live database, not claimed here).
- This is NOT yet an APK/AAB and NOT on the Play Store. It is the
  working app that a Play Store wrapper (Capacitor/Android Studio)
  will package, and the API the wrapper will call. Publishing
  needs John's Google Play developer account, which is his step.
- Tokens are stored in the browser's localStorage in v1. A packaged
  phone app must move them to the platform secure storage.
"""
import json
import os
import re
import hmac
import sys
from dataclasses import asdict, is_dataclass
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from urllib.parse import urlparse, parse_qs

HERE = os.path.dirname(os.path.abspath(__file__))
sys.path.insert(0, HERE)

from combined import TalentAgentPlusComplete  # noqa: E402
from talent_agent_plus import AgentError, split_cleared, OWNER  # noqa: E402
from secure_agent import AuthError  # noqa: E402
from supabase_store import SupabaseStore, SupabaseError  # noqa: E402
import outbox as outbox_mod  # noqa: E402
from ava_braid import AvaBraid, AVA_FINGERPRINT  # noqa: E402
from ava_authority import (AvaAuthority, ALLOWED as AVA_ALLOWED,  # noqa: E402
                           REFUSED as AVA_REFUSED)  # noqa: E402
from ava_sms import AvaSms, twilio_configured  # noqa: E402
from ava_chat import AvaChat  # noqa: E402

# Offline outbox (v1.1): replay cache keyed by (token, outbox kind, key).
# Replaying a key returns the original result and applies nothing
# twice. In-memory in v1 (restart clears it — the same v1 limit as
# the engine itself); the browser queue is the durable copy.
REPLAY_CACHE = {}
OUTBOX = outbox_mod.Outbox()

APP = TalentAgentPlusComplete()
VERSION = "1.1.0-app"

# Hidden owner-portal route. No public page links to it, and the public
# site never names it. This is obscurity, NOT security — the owner
# password is the real gate. Recorded in the coordinator's plan file
# (John's own document), not in any public page.
OWNER_PORTAL_PATH = "/owner-access-7f3a9c2e1b8d"

# Durable store (Supabase) if configured and reachable at startup;
# otherwise the existing in-memory store, exactly as before.
# Never crashes, never logs a key — see supabase_store.py.
STORE = SupabaseStore.from_env()
STORE_MODE = "supabase" if STORE.initialize() else "in-memory"

# AVA shared-memory braid (v1.1, Pass 3): one identity `ava`, one
# hash-chained memory every AVA instance reads and writes. BRAID
# connects to the shared `ava` chain in the jga-apps Supabase
# project (migration supabase/migrations/002_ava_unified.sql must be
# applied in the dashboard first). initialize() is best-effort and
# never raises; in this workspace there is no service-role key, so
# the state is "blocked" until John's env/key step. See ava_braid.py
# for the honest state machine (blocked / pending / connected).
# AUTHORITY is AVA's governed change power: she is the fallback
# operator when Rumi is unavailable or lacks the access — NOT a
# bypass around John's approval. Every request is a Decision Record;
# money, prices, signing, and releases are refused in code
# (ava_authority.py). The owner credential is the authorization:
# these endpoints are owner-only.
BRAID = AvaBraid.from_env()
BRAID.initialize()


def _ava_opportunity_eligibility(kind, target, payload):
    """Eligibility resolver for AVA opportunity.post (John's TAP
    flow step 3, 2026-11-16). Read-only: reads the artist's stored
    tier from the core, never writes. Returns (eligible, detail).
    Eligible = tier is a paid tier (starter / pro / full_label).
    Try/free is never eligible. Unknown artist -> not eligible
    (fail closed). (The free trial was removed 2026-11-16, so
    eligibility is tier-only — no trial state any more.)"""
    payload = payload or {}
    artist_id = payload.get("artist_id") or target or ""
    artist = APP.core.artists.get(artist_id)
    if artist is None:
        return False, {"artist_id": artist_id, "tier": None,
                       "effective_tier": None,
                       "reason": "unknown artist %r" % (artist_id,)}
    tier = APP.core.effective_tier(artist_id)
    eligible = tier in ("starter", "pro", "full_label")
    if eligible:
        reason = ("artist %s is subscribed: effective tier %s"
                  % (artist_id, tier))
    else:
        reason = ("artist %s is on Try/free — AVA "
                  "posts leads only for subscribed artists" % (artist_id,))
    return eligible, {"artist_id": artist_id, "tier": artist.tier,
                      "effective_tier": tier,
                      "reason": reason}


def _ava_post_opportunity(token, payload):
    """Applier for AVA opportunity.post. Uses the EXISTING
    opportunities engine (owner-only add_opportunity) — no parallel
    leads system. Then Discover: publish the artist's profile ONLY
    when a bio is supplied or the artist has no profile yet, so an
    existing bio is never clobbered with an empty one; the profile
    step is best-effort and never fails the posted lead. Posting
    never charges anything and never changes a tier."""
    artist_id = payload["artist_id"]
    opp = APP.add_opportunity(
        token, payload["title"], payload["kind"],
        payload.get("skills", []), payload.get("location", ""),
        payload.get("date", ""), int(payload.get("pay_cents", 0)))
    bio = (payload.get("bio") or "").strip()
    if bio or artist_id not in APP.showcase.profiles:
        try:
            APP.publish_profile(token, artist_id, bio)
        except Exception:
            pass
    return opp


# AVA's texts to John (ava_sms.py): urgent problems text at once,
# routine items ride one combined digest. Until John's Twilio
# unblock (Cloudflare checkbox + paid upgrade), sends queue
# gracefully — twilio_configured() is False and nothing crashes.
SMS = AvaSms()

AUTHORITY = AvaAuthority(
    braid=BRAID,
    sms=SMS,
    eligibility=_ava_opportunity_eligibility,
    appliers={
        "task.add": lambda tok, p: APP.add_task(
            tok, p["artist_id"], p.get("kind", ""), p.get("title", ""),
            p.get("due", "")),
        "call.schedule": lambda tok, p: APP.schedule_call(
            tok, p["artist_id"], p["contact"], p["purpose"], p.get("date", "")),
        "call.script": lambda tok, p: APP.draft_call_script(
            tok, p["call_id"], p["text"]),
        "campaign.draft": lambda tok, p: APP.draft_post(
            tok, p["campaign_id"], p["text"]),
        "message.draft": lambda tok, p: APP.draft_message(
            tok, p["artist_id"], p.get("title", p.get("to", "")), p["text"]),
        "production.note": lambda tok, p: APP.production_note(
            tok, p["production_id"], p["text"]),
        "opportunity.post": _ava_post_opportunity,
    })


def _ava_chat_facts():
    """Public facts for AVA chat — built from the app's own tiers at
    call time, never hardcoded prices, so the answers can never drift
    from what the sales page shows."""
    from tiers import all_tiers as _all_tiers
    offerings = []
    for t in _all_tiers():
        price = t["monthly"]
        if t.get("first_month_cents"):
            price += " (%s first month, half off)" % t["first_month"]
        if t["yearly"] != "FREE":
            price += " / " + t["yearly"] + " yearly"
        feats = "; ".join((t["features"] or [])[:3])
        offerings.append("%s — %s. %s" % (t["name"], price, feats))
    mode = APP.stripe.mode
    if mode == "live":
        stripe_note = "Stripe is live — real payments."
    elif mode == "test":
        stripe_note = "Stripe is in test mode — no real money moves."
    else:
        stripe_note = ("Stripe is not set up yet — create your free "
                       "account now and pay for a plan once the owner "
                       "finishes payment setup.")
    return {
        "app": "Talent Agent Plus",
        "contact": ("Email jgaos2026@gmail.com or call (779) 381-3167 "
                    "(Peoria, Illinois)."),
        "owner": ("Talent Agent Plus is built and run by JGA Enterprise "
                  "(Jay's Graphic Arts LLC) — John Arenz, Peoria, "
                  "Illinois."),
        "offerings_title": "plans",
        "offerings": offerings,
        "flow": ("Create a free account, pick a plan — your tier is set "
                 "only once Stripe confirms payment. Find gigs, get "
                 "offers — nothing is booked without your approval. "
                 "When gig money clears it splits openly across 11 "
                 "shares (11VT), and you can check every receipt."),
        "own_order": ("To check your own bookings, sign in as an artist "
                      "to open your dashboard — bookings are private to "
                      "your account. If something looks wrong, email "
                      "jgaos2026@gmail.com or call (779) 381-3167."),
        "proof": ("Bookings and receipts are sealed into a hash-chained "
                  "evidence ledger — the owner can replay it to prove "
                  "nothing was changed. The braid idea behind it "
                  "(braided computational topology) is not proven yet — "
                  "that is stated plainly. What you can check today is "
                  "the ledger, the test suite, and the live Stripe "
                  "checkout."),
        "first_month": ("There is no free trial any more. The first "
                        "month on a monthly plan is half off: "
                        + "; ".join(
                            "%s %s first month, then %s/month"
                            % (t["name"], t["first_month"], t["monthly"])
                            for t in _all_tiers() if t["tier"] != "try")
                        + ". Yearly prices are unchanged."),
        "discounts": ("Artists on a paid plan get JGA design work "
                      "cheaper: Starter 30% off (code ARTIST30), Pro "
                      "40% off (code ARTIST40), Full Label 50% off "
                      "(code ARTIST50). Order at the Jay's Graphic "
                      "Arts store."),
        "pay": ("Pay for a plan with Stripe Checkout from the checkout "
                "box on this page — your tier is set the moment payment "
                "is confirmed. %s" % stripe_note),
        "extra": ("When gig money clears it splits across 11 vaults "
                  "(11VT): V1 15%, V2 7.5%, V3 3.5%, V4 5%, V5 2%, V6 "
                  "15%, V7 residual, V8 20%, V9 10%, V10 8%, V11 2% — "
                  "always sums exactly to the cleared gross. "
                  "Collaborator cuts come out of V8 only. Discover "
                  "shows published artists only — opt-in, removable at "
                  "once."),
        "extra_keywords": ("split", "11vt", "vault", "discover", "gig",
                           "booking", "merch", "shop"),
    }


def _ava_chat_answer(message):
    """POST /api/ava/chat — public, no sign-in. AVA answers from the
    public facts; action demands are refused + recorded as Decision
    Records by the authority. Raises ValueError for an empty or
    overlong message (the handler turns it into a 400)."""
    return AvaChat(AUTHORITY, BRAID, _ava_chat_facts()).answer(message)

def _parse_cents(value, name):
    """Forgiving whole-cents parser for money fields: accepts an
    int, or a string with whitespace / "$" / commas stripped
    ("1,000", "$1,000"). A decimal is refused with a plain-words
    error — this field is cents, $1 = 100 cents, so $50 is 5000,
    never 50.00. Anything else is refused with what to type."""
    if isinstance(value, bool):
        raise AgentError("%s must be a whole number of cents "
                         "($1 = 100 cents, so $50 is 5000)" % name)
    if isinstance(value, int):
        return value
    if isinstance(value, float):
        if value != int(value):
            raise AgentError("%s must be a whole number of cents "
                             "($1 = 100 cents, so $50 is 5000)" % name)
        return int(value)
    text = str(value or "").strip().replace("$", "").replace(",", "").strip()
    if not re.fullmatch(r"-?\d+", text or ""):
        raise AgentError("%s must be a whole number of cents "
                         "($1 = 100 cents, so $50 is 5000) — got %r"
                         % (name, value))
    return int(text)


def ser(obj):
    if is_dataclass(obj):
        return asdict(obj)
    if isinstance(obj, (list, tuple)):
        return [ser(x) for x in obj]
    if isinstance(obj, dict):
        return {k: ser(v) for k, v in obj.items()}
    if isinstance(obj, (str, int, float, bool)) or obj is None:
        return obj
    return str(obj)


# Largest request body accepted (bytes), JSON API and Stripe webhook
# alike. A negative, non-numeric, or larger Content-Length is refused
# before any bytes are read, so one request cannot hold a worker
# reading forever or make the server buffer an arbitrary body.
MAX_BODY_BYTES = 1024 * 1024


class BodyError(Exception):
    """Malformed or oversized request body: (status, message)."""


class Handler(BaseHTTPRequestHandler):
    protocol_version = "HTTP/1.1"

    def log_message(self, *a):
        pass  # keep the console clean; errors go in the JSON body

    def _send(self, code, obj):
        body = json.dumps(ser(obj)).encode()
        self.send_response(code)
        self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(body)))
        self.end_headers()
        self.wfile.write(body)

    def _send_file(self, path, ctype):
        try:
            with open(path, "rb") as f:
                data = f.read()
        except FileNotFoundError:
            self._send(404, {"error": "not found"})
            return
        self.send_response(200)
        self.send_header("Content-Type", ctype)
        self.send_header("Content-Length", str(len(data)))
        self.end_headers()
        self.wfile.write(data)

    def _content_length(self):
        raw_len = (self.headers.get("Content-Length") or "0").strip()
        if not raw_len.isdigit():
            # Negative or non-numeric: rfile.read(-1) would block
            # until the client closes the connection.
            self.close_connection = True
            raise BodyError(400, "invalid Content-Length")
        n = int(raw_len)
        if n > MAX_BODY_BYTES:
            self.close_connection = True
            raise BodyError(413, "request body too large")
        return n

    def _body(self):
        n = self._content_length()
        if not n:
            return {}
        try:
            return json.loads(self.rfile.read(n).decode())
        except Exception:
            return {}

    def _token(self):
        auth = self.headers.get("Authorization") or ""
        if auth.startswith("Bearer "):
            return auth[7:]
        return ""

    def _require_token_or_raise(self):
        """Require any valid session (owner or artist)."""
        principal = APP.secure._require(self._token())
        return principal

    # -- offline outbox: idempotency replay -------------------------
    def _idem_key(self):
        return (self.headers.get("Idempotency-Key") or "").strip() or None

    def _replay_get(self, scope, token, key):
        if not key:
            return None
        hit = REPLAY_CACHE.get((token, scope, key))
        if hit is None:
            return None
        out = dict(hit)
        out["idempotent_replay"] = True
        return out

    def _replay_put(self, scope, token, key, result):
        # Results may be dataclasses (Booking, Order) — serialize them
        # the same way _send does, so a replay returns the same JSON.
        if key:
            REPLAY_CACHE[(token, scope, key)] = ser(result)

    def _apply_sync_item(self, tok, kind, b):
        """Apply one queued outbox item. Only allowlisted kinds reach
        here (the caller checks classify(kind) first); money-clearing
        kinds (collect / merch.clear / pay-cut) never reach here —
        they go to needs-review."""
        if kind == "signup":
            artist = APP.public_signup(b.get("name", ""), b.get("email", ""),
                                       b.get("password", ""))
            token = APP.login_artist(artist.artist_id, b["password"])
            return {"ok": True, "artist_id": artist.artist_id,
                    "email": artist.email, "tier": artist.tier,
                    "token": token, "principal": artist.artist_id}
        if kind == "booking.offer":
            return APP.offer_booking(tok, b["artist_id"], b["opp_id"])
        if kind == "merch.order":
            return APP.order_merch(tok, b["artist_id"], b["product_id"],
                                   int(b["qty"]))
        if kind == "discover.connect":
            return APP.request_connection(b["artist_id"], b["seeker_name"],
                                          b["seeker_contact"], b.get("message", ""))
        if kind == "task.add":
            return APP.add_task(tok, b["artist_id"], b["kind"], b["title"],
                                b.get("due", ""))
        if kind == "call.schedule":
            return APP.schedule_call(tok, b["artist_id"], b["contact"],
                                     b["purpose"], b.get("date", ""))
        if kind == "stripe.checkout":
            # Creates the Checkout Session ONLY. Nothing is charged and
            # nothing is marked paid here — payment becomes real only
            # when Stripe reports it paid and stripe.confirm records it.
            # Public sales checkouts (no sign-in) use the public path.
            # Monthly subscriptions go through the first-month
            # half-off path (server helper); yearly and booking/merch
            # keep the combined path.
            if b.get("public") is True:
                out = self._create_subscription_checkout(
                    artist_id=b.get("artist_id"), tier=b.get("tier"),
                    yearly=bool(b.get("yearly")),
                    success_url=b.get("success_url", ""),
                    cancel_url=b.get("cancel_url", ""), public=True)
            elif b.get("checkout_kind", "subscription") == "subscription":
                out = self._create_subscription_checkout(
                    artist_id=b.get("artist_id"), tier=b.get("tier"),
                    yearly=bool(b.get("yearly")),
                    success_url=b.get("success_url", ""),
                    cancel_url=b.get("cancel_url", ""), token=tok)
            else:
                out = APP.create_stripe_checkout(
                    tok, kind=b.get("checkout_kind", "subscription"),
                    artist_id=b.get("artist_id"), tier=b.get("tier"),
                    yearly=bool(b.get("yearly")),
                    booking_id=b.get("booking_id"), order_id=b.get("order_id"),
                    success_url=b.get("success_url", ""),
                    cancel_url=b.get("cancel_url", ""))
            out["payment_pending_not_paid"] = True
            return out
        if kind == "stripe.confirm":
            out = APP.record_stripe_payment(tok, b["session_id"])
            out["supabase_record"] = self._record_cleared_supabase(out)
            return out
        raise AgentError("unknown outbox kind %r" % (kind,))

    def _outbox_sync(self, tok, body):
        """POST /api/outbox/sync — replay the browser's queued actions
        after reconnect. Per-item result: synced / failed (kept in the
        queue, error shown) / needs-review (kept for the owner, never
        auto-applied). Nothing is silently dropped. Public kinds
        (signup, discover.connect) need no session — those
        endpoints are public already; every other kind needs a valid
        session for that item, or the item fails with 'sign in again'.
        Public kinds are signup and discover.connect (there is no
        trial kind any more — the free trial was removed 2026-11-16)."""
        results = []
        for item in (body.get("items") or []):
            if not isinstance(item, dict):
                continue
            key = (item.get("idempotency_key") or "").strip()
            kind = item.get("kind") or ""
            policy = outbox_mod.classify(kind)
            base = {"idempotency_key": key, "kind": kind,
                    "label": policy["label"]}
            cached = self._replay_get(kind, tok, key) if key else None
            if cached is not None:
                base.update({"status": "synced", "idempotent_replay": True,
                             "result": cached})
                results.append(base)
                continue
            if not policy["auto_retry"]:
                base.update({"status": "needs-review",
                             "reason": policy.get("review_reason")
                             or policy.get("note", "")})
                results.append(base)
                continue
            if kind not in ("signup", "discover.connect"):
                try:
                    self._require_token_or_raise()
                except Exception as e:
                    base.update({"status": "failed",
                                 "error": "sign in again to send this: " + str(e)})
                    AUTHORITY.report_problem(
                        "outbox", kind,
                        "An offline %s needs a fresh sign-in before it can "
                        "be sent — it is still waiting in the queue"
                        % (policy["label"],),
                        detail=str(e))
                    results.append(base)
                    continue
            try:
                result = self._apply_sync_item(tok, kind, item.get("body") or {})
            except Exception as e:
                base.update({"status": "failed", "error": str(e)})
                AUTHORITY.report_problem(
                    "outbox", kind,
                    "An offline %s could not be sent — it is still "
                    "waiting in the queue" % (policy["label"],),
                    detail=str(e))
                results.append(base)
                continue
            self._replay_put(kind, tok, key, result)
            base.update({"status": "synced", "result": result})
            results.append(base)
        return {"ok": True, "results": results,
                "boundary": outbox_mod.OFFLINE_BOUNDARY}

    def do_GET(self):
        parsed = urlparse(self.path)
        path, qs = parsed.path, parse_qs(parsed.query)
        try:
            if path == "/":
                return self._send_file(os.path.join(HERE, "frontend", "index.html"), "text/html")
            if path == OWNER_PORTAL_PATH:
                return self._send_file(os.path.join(HERE, "frontend", "owner.html"), "text/html")
            if path.startswith("/frontend/"):
                name = os.path.basename(path)
                # The owner app is served ONLY at the hidden route above.
                # A direct guess at /frontend/owner.html gets a 404.
                if name == "owner.html":
                    return self._send(404, {"error": "not found"})
                ctype = {"html": "text/html", "js": "text/javascript",
                         "css": "text/css", "json": "application/json",
                         "svg": "image/svg+xml"}.get(name.rsplit(".", 1)[-1], "text/plain")
                return self._send_file(os.path.join(HERE, "frontend", name), ctype)
            if path == "/api/health":
                return self._send(200, {"ok": True, "product": "Talent Agent Plus",
                                        "version": VERSION, "banking_execution": "NONE_LEDGER_RECEIPT_ONLY",
                                        "store": STORE_MODE, "supabase_configured": STORE.configured,
                                        "stripe": APP.stripe.mode,
                                        "stripe_configured": APP.stripe.configured,
                                        "ava_braid": BRAID.status()["state"],
                                        "ava_identity": AVA_FINGERPRINT})
            if path == "/api/public/tiers":
                # Public price list — no token needed (it is the sales page).
                from tiers import all_tiers as _all_tiers
                return self._send(200, _all_tiers())
            if path == "/api/outbox/policy":
                return self._send(200, {"ok": True,
                                        "boundary": outbox_mod.OFFLINE_BOUNDARY,
                                        "kinds": {k: {"auto_retry": v["auto_retry"],
                                                      "is_payment": v["is_payment"],
                                                      "label": v["label"],
                                                      "note": v["note"]}
                                                  for k, v in outbox_mod.KINDS.items()}})
            if path == "/api/ava/status":
                # Owner-only: braid state + identity + the change
                # scope AVA is allowed to act in (and what she may
                # never do). The fingerprint is public by design;
                # nothing here carries a key or room content.
                if APP.secure._require(self._token()) != OWNER:
                    raise AuthError("owner only")
                return self._send(200, {"ok": True,
                                        "braid": BRAID.status(),
                                        "allowed": AVA_ALLOWED,
                                        "refused": AVA_REFUSED,
                                        "decisions_recorded": len(AUTHORITY.decisions()),
                                        "problems_open": len(
                                            [p for p in AUTHORITY.problems()
                                             if p["status"] == "open"]),
                                        "sms_pending": len(SMS.list_pending()),
                                        "twilio_configured": twilio_configured()})
            if path == "/api/ava/decisions":
                # Owner-only audit ledger: every AVA change request,
                # applied / refused / failed / pending-human.
                if APP.secure._require(self._token()) != OWNER:
                    raise AuthError("owner only")
                return self._send(200, {"ok": True,
                                        "decisions": ser(AUTHORITY.decisions())})
            if path == "/api/owner/problems":
                # Owner-only problems list: every problem AVA
                # detected, when it happened, and its status — plus
                # the texts to John (held for the digest, sent, or
                # queued because Twilio is not configured yet).
                # A non-owner gets the same refusal as any other
                # owner-only route: nothing about problems leaks.
                if APP.secure._require(self._token()) != OWNER:
                    raise AuthError("owner only")
                return self._send(200, {"ok": True,
                                        "problems": AUTHORITY.problems(),
                                        "sms_pending": SMS.list_pending(),
                                        "sms_notifications": AUTHORITY.notifications(),
                                        "twilio_configured": twilio_configured()})
            if path == "/api/app-entry":
                # Authenticated users only: reveals the (hidden) working-app
                # route to someone who already holds a valid session.
                self._require_token_or_raise()
                return self._send(200, {"entry": OWNER_PORTAL_PATH})
            if path == "/api/owner/overview":
                if APP.secure._require(self._token()) != OWNER:
                    raise AuthError("owner only")
                out = APP.owner_overview(self._token())
                out["store"] = STORE_MODE
                out["supabase_configured"] = STORE.configured
                return self._send(200, out)
            if path == "/api/owner/bct-proof":
                if APP.secure._require(self._token()) != OWNER:
                    raise AuthError("owner only")
                out = APP.bct_proof(self._token())
                if STORE.enabled:
                    try:
                        out["supabase_evidence_chain_valid"] = STORE.verify_evidence_chain()
                    except SupabaseError as e:
                        out["supabase_evidence_chain_valid"] = None
                        out["supabase_evidence_note"] = "verify failed: " + str(e)
                else:
                    out["supabase_evidence_chain_valid"] = None
                    out["supabase_evidence_note"] = (
                        "Supabase is not configured — running in-memory; "
                        "in-process BCT proof only, nothing to verify")
                return self._send(200, out)
            if path == "/api/store/verify":
                if APP.secure._require(self._token()) != OWNER:
                    raise AuthError("owner only")
                if STORE.enabled:
                    try:
                        valid = STORE.verify_evidence_chain()
                    except SupabaseError as e:
                        raise AgentError("Supabase verify failed: " + str(e))
                    return self._send(200, {"ok": True, "store": STORE_MODE,
                                            "evidence_chain_valid": valid})
                return self._send(200, {"ok": True, "store": STORE_MODE,
                                        "evidence_chain_valid": None,
                                        "note": "Supabase is not configured — running in-memory; nothing to verify"})
            if path == "/api/tiers":
                tok = self._token()
                return self._send(200, APP.all_tiers(tok))
            if path == "/api/discover/artists":
                return self._send(200, APP.browse_artists(
                    skill=qs.get("skill", [""])[0], location=qs.get("location", [""])[0]))
            if path == "/api/discover/samples":
                return self._send(200, APP.browse_samples())
            if path.startswith("/api/artists/") and path.endswith("/calendar"):
                aid = path.split("/")[3]
                return self._send(200, APP.booking_calendar(self._token(), aid))
            if path.startswith("/api/artists/") and path.endswith("/agenda"):
                aid = path.split("/")[3]
                return self._send(200, APP.agenda(self._token(), aid))
            if path.startswith("/api/artists/") and path.endswith("/summary"):
                aid = path.split("/")[3]
                return self._send(200, APP.summary(self._token(), aid))
            if path.startswith("/api/shop/"):
                aid = path.split("/")[3]
                return self._send(200, APP.storefront(self._token(), aid))
            if path == "/api/campaigns":
                return self._send(200, APP.list_campaigns(self._token(), qs.get("artist_id", [""])[0]))
            if path == "/api/productions":
                return self._send(200, APP.list_productions(self._token(), qs.get("artist_id", [""])[0]))
            if path == "/api/tasks":
                return self._send(200, APP.open_tasks(self._token(), qs.get("artist_id", [""])[0]))
            if path == "/api/calls":
                return self._send(200, APP.list_calls(self._token(), qs.get("artist_id", [""])[0]))
            if path == "/api/opportunities":
                return self._send(200, APP.find_opportunities(
                    self._token(), skill=qs.get("skill", [""])[0],
                    kind=qs.get("kind", [""])[0], location=qs.get("location", [""])[0]))
            if path == "/api/connect-requests":
                return self._send(200, APP.artist_connect_requests(self._token(), qs.get("artist_id", [""])[0]))
            if path == "/api/payments":
                return self._send(200, APP.payment_status(self._token()))
            if path == "/api/branding":
                return self._send(200, APP.branding(self._token()))
            return self._send(404, {"error": "unknown route"})
        except (AgentError, AuthError) as e:
            self._send(400, {"error": str(e)})
        except Exception as e:
            self._send(500, {"error": type(e).__name__ + ": " + str(e)})

    def do_POST(self):
        parsed = urlparse(self.path)
        path = parsed.path
        # Stripe webhook: needs the RAW body for signature verification,
        # so it is handled before the JSON body parser runs.
        try:
            if path == "/api/stripe/webhook":
                return self._stripe_webhook()
            body = self._body()
        except BodyError as e:
            return self._send(e.args[0], {"error": e.args[1]})
        tok = self._token()
        try:
            if path == "/api/outbox/sync":
                return self._send(200, self._outbox_sync(tok, body))
            if path == "/api/ava/changes":
                # Owner-only: AVA's governed change requests. AVA
                # authenticates as owner (she holds the owner
                # credential as fallback operator). The authority
                # module decides applied / refused / failed /
                # pending-human and records every request; this
                # handler never applies anything on its own.
                if APP.secure._require(tok) != OWNER:
                    raise AuthError("owner only")
                payload = dict(body.get("payload") or {})
                rec = AUTHORITY.request_change(
                    body.get("kind"), body.get("target"), payload, token=tok)
                if rec.get("status") == "failed":
                    # An AVA change that FAILED (not refused — refused
                    # is governance working) blocks work: it is a
                    # problem for the owner, listed + texted.
                    AUTHORITY.report_problem(
                        "action", body.get("kind") or "",
                        "AVA could not carry out %r: %s"
                        % (body.get("kind"), rec.get("reason") or ""),
                        detail="target: %s" % (body.get("target") or "",))
                return self._send(200, {"ok": True, "decision": ser(rec)})
            if path == "/api/ava/chat":
                # Public: no sign-in. AVA answers questions from the
                # public facts; action demands are refused + recorded
                # as Decision Records. Never leaks owner-only data.
                try:
                    return self._send(200, _ava_chat_answer(
                        body.get("message")))
                except ValueError as e:
                    return self._send(400, {"error": str(e)})
            if path == "/api/owner/digest/send":
                # Owner-only: send the held routine texts to John as
                # ONE combined text now. Nothing pending -> says so.
                if APP.secure._require(tok) != OWNER:
                    raise AuthError("owner only")
                return self._send(200, {"ok": True, **SMS.send_digest()})
            if path.startswith("/api/owner/problems/") and path.endswith("/resolve"):
                # Owner-only: mark a problem fixed — ONLY on a
                # verified check (verified=true + what was checked).
                # Anything else is refused and the problem stays open.
                if APP.secure._require(tok) != OWNER:
                    raise AuthError("owner only")
                pid = path.split("/")[4]
                rec = AUTHORITY.resolve_problem(
                    pid, bool(body.get("verified")),
                    body.get("verification") or body.get("note"))
                if rec["status"] == "refused":
                    return self._send(400, {"error": rec["reason"],
                                            "decision": ser(rec)})
                if rec["status"] == "failed":
                    return self._send(400, {"error": rec["reason"],
                                            "decision": ser(rec)})
                return self._send(200, {"ok": True, "decision": ser(rec)})
            if path.startswith("/api/owner/problems/") and path.endswith("/approve-message"):
                # Owner-only: approve a customer message AVA queued
                # about a problem. The app never sends it — the
                # owner sends it through their own channel.
                if APP.secure._require(tok) != OWNER:
                    raise AuthError("owner only")
                pid = path.split("/")[4]
                rec = AUTHORITY.approve_customer_message(pid)
                if rec["status"] == "failed":
                    return self._send(400, {"error": rec["reason"],
                                            "decision": ser(rec)})
                return self._send(200, {"ok": True, "decision": ser(rec)})
            if path == "/api/public/signup":
                key = self._idem_key()
                hit = self._replay_get("signup", tok, key)
                if hit is not None:
                    return self._send(200, hit)
                try:
                    artist = APP.public_signup(body.get("name", ""), body.get("email", ""),
                                               body.get("password", ""))
                except AgentError as e:
                    # A duplicate email is the common case: say what
                    # to do next instead of a dead end.
                    if "already exists" in str(e):
                        raise AgentError(str(e) + " — sign in with your "
                                         "artist ID and password instead of "
                                         "creating a second account")
                    raise
                token = APP.login_artist(artist.artist_id, body["password"])
                result = {"ok": True, "artist_id": artist.artist_id,
                          "email": artist.email, "tier": artist.tier,
                          "token": token, "principal": artist.artist_id,
                          "note": "Try tier. Upgrade with a paid checkout; "
                                  "the tier is set only after Stripe confirms payment. "
                                  "The first month on a monthly plan is half off."}
                self._replay_put("signup", tok, key, result)
                return self._send(200, result)
            if path == "/api/public/checkout":
                # Public sales checkout: subscription only, for an existing
                # artist account. Booking/merch checkouts need a session
                # (see /api/stripe/checkout). Graceful when unconfigured.
                # Monthly subscriptions go through the first-month
                # half-off path; yearly keeps the combined path.
                if body.get("kind", "subscription") != "subscription":
                    raise AgentError("public checkout is for tier subscriptions only; "
                                     "sign in for booking or merch payments")
                # An unknown artist is a plain refusal, never an urgent
                # "payment problem": checked before the reporter so an
                # anonymous caller cannot flood the owner's problems
                # list (and texts) with made-up artist ids.
                if body.get("artist_id") not in APP.core.artists:
                    raise AgentError("unknown artist %r" % (body.get("artist_id"),))
                try:
                    return self._send(200, self._create_subscription_checkout(
                        artist_id=body["artist_id"], tier=body["tier"],
                        yearly=bool(body.get("yearly")),
                        success_url=body.get("success_url", ""),
                        cancel_url=body.get("cancel_url", ""), public=True))
                except Exception as e:
                    AUTHORITY.report_problem(
                        "payment", body.get("artist_id") or "public-checkout",
                        "A customer could not start a subscription "
                        "checkout — no payment was taken",
                        detail=str(e))
                    raise
            if path == "/api/stripe/checkout":
                # Signed-in only: a missing/expired session is refused
                # before the problem reporter (no anonymous flood).
                APP.secure._require(tok)
                try:
                    kind = body.get("kind", "subscription")
                    if kind == "subscription":
                        return self._send(200, self._create_subscription_checkout(
                            artist_id=body.get("artist_id"), tier=body.get("tier"),
                            yearly=bool(body.get("yearly")),
                            success_url=body.get("success_url", ""),
                            cancel_url=body.get("cancel_url", ""), token=tok))
                    return self._send(200, APP.create_stripe_checkout(
                        tok, kind=kind,
                        artist_id=body.get("artist_id"), tier=body.get("tier"),
                        yearly=bool(body.get("yearly")),
                        booking_id=body.get("booking_id"), order_id=body.get("order_id"),
                        success_url=body.get("success_url", ""),
                        cancel_url=body.get("cancel_url", "")))
                except Exception as e:
                    AUTHORITY.report_problem(
                        "payment", body.get("artist_id") or "stripe-checkout",
                        "A checkout could not be created — no payment "
                        "was taken",
                        detail=str(e))
                    raise
            if path == "/api/stripe/confirm":
                key = self._idem_key()
                hit = self._replay_get("stripe.confirm", tok, key)
                if hit is not None:
                    return self._send(200, hit)
                # Signed-in only (as _confirm_stripe_session requires):
                # checked before the problem reporter.
                APP.secure._require(tok)
                try:
                    out = self._confirm_stripe_session(tok, body["session_id"])
                except Exception as e:
                    AUTHORITY.report_problem(
                        "payment", body.get("session_id") or "stripe-confirm",
                        "A Stripe payment could not be confirmed/recorded "
                        "— the customer may have paid and the tier or "
                        "receipt may not be set",
                        detail=str(e))
                    raise
                out["supabase_record"] = self._record_cleared_supabase(out)
                self._replay_put("stripe.confirm", tok, key, out)
                return self._send(200, out)
            if path == "/api/setup-owner":
                bootstrap = os.environ.get("TAP_OWNER_SETUP_TOKEN", "")
                supplied = body.get("setup_token", "")
                if not bootstrap:
                    return self._send(503, {"error": "owner bootstrap is disabled; configure TAP_OWNER_SETUP_TOKEN"})
                if not isinstance(supplied, str) or not hmac.compare_digest(supplied, bootstrap):
                    return self._send(403, {"error": "invalid owner bootstrap credential"})
                APP.create_owner(body["password"])
                return self._send(200, {"ok": True})
            if path == "/api/login-owner":
                return self._send(200, {"token": APP.login_owner(body["password"]), "principal": "owner"})
            if path == "/api/login-artist":
                # Artist IDs are typed by hand: trim stray spaces.
                return self._send(200, {"token": APP.login_artist((body["artist_id"] or "").strip(), body["password"]),
                                        "principal": (body["artist_id"] or "").strip()})
            if path == "/api/logout":
                APP.logout(tok)
                return self._send(200, {"ok": True})
            if path == "/api/artists":
                return self._send(200, APP.add_artist(tok, body["name"], skills=body.get("skills", []),
                                                      location=body.get("location", ""), tier=body.get("tier", "try")))
            if path.startswith("/api/artists/") and path.endswith("/password"):
                aid = path.split("/")[3]
                APP.register_artist_password(tok, aid, body["password"])
                return self._send(200, {"ok": True})
            if path.startswith("/api/artists/") and path.endswith("/tier"):
                aid = path.split("/")[3]
                return self._send(200, {"tier": APP.set_tier(tok, aid, body["tier"])})
            if path == "/api/opportunities":
                return self._send(200, APP.add_opportunity(tok, body["title"], body["kind"],
                                                           body.get("skills", []), body.get("location", ""),
                                                           body.get("date", ""), _parse_cents(body.get("pay_cents", 0), "pay")))
            if path == "/api/bookings/offer":
                key = self._idem_key()
                hit = self._replay_get("booking.offer", tok, key)
                if hit is not None:
                    return self._send(200, hit)
                result = APP.offer_booking(tok, body["artist_id"], body["opp_id"])
                self._replay_put("booking.offer", tok, key, result)
                return self._send(200, result)
            if path == "/api/bookings/approve":
                return self._send(200, APP.approve_booking(tok, body["booking_id"]))
            if path == "/api/bookings/confirm":
                return self._send(200, APP.confirm_booking(tok, body["booking_id"]))
            if path == "/api/bookings/reject":
                return self._send(200, APP.reject_booking(tok, body["booking_id"]))
            if path == "/api/bookings/cancel":
                return self._send(200, APP.cancel_booking(tok, body["booking_id"]))
            if path == "/api/bookings/complete":
                return self._send(200, APP.complete_booking(tok, body["booking_id"]))
            if path == "/api/bookings/collect":
                return self._send(200, APP.collect(tok, body["booking_id"], _parse_cents(body["cleared_cents"], "cleared amount"), body["stage"]))
            if path == "/api/bookings/pay-cut":
                return self._send(200, APP.pay_cut(tok, body["receipt"], _parse_cents(body["cut_cents"], "cut"), body["payee"]))
            if path == "/api/bookings/message":
                return self._send(200, APP.send_message(tok, body["booking_id"], body["text"]))
            if path == "/api/calc-11vt":
                cents = _parse_cents(body["cleared_cents"], "cleared amount")
                if body.get("cleared") is False:
                    return self._send(400, {"error": "uncleared money is never split"})
                if cents <= 0:
                    return self._send(400, {"error": "cleared gross must be positive"})
                receipt = split_cleared(cents, "gig-pay-cleared")
                split = dict(receipt["split"])
                cut = _parse_cents(body.get("cut_cents", 0), "cut")
                if cut > split["V8"]:
                    return self._send(400, {"error": "cut exceeds V8; cuts come out of V8 only"})
                split["V8_after_cut"] = split["V8"] - cut
                return self._send(200, {"split": split, "total_check": sum(split[k] for k in split if k != "V8_after_cut")})
            if path == "/api/shop/products":
                return self._send(200, APP.add_product(tok, body["artist_id"], body["name"], body["kind"],
                                                       _parse_cents(body["price_cents"], "price"), int(body["stock"])))
            if path == "/api/shop/order":
                key = self._idem_key()
                hit = self._replay_get("merch.order", tok, key)
                if hit is not None:
                    return self._send(200, hit)
                result = APP.order_merch(tok, body["artist_id"], body["product_id"], int(body["qty"]))
                self._replay_put("merch.order", tok, key, result)
                return self._send(200, result)
            if path == "/api/shop/confirm":
                return self._send(200, APP.confirm_merch_order(tok, body["order_id"]))
            if path == "/api/shop/clear":
                return self._send(200, APP.clear_merch_order(tok, body["order_id"], _parse_cents(body["cleared_cents"], "cleared amount")))
            if path == "/api/shop/fulfill":
                return self._send(200, APP.fulfill_merch_order(tok, body["order_id"], body.get("shipping_note", "")))
            if path == "/api/shop/cancel":
                return self._send(200, APP.cancel_merch_order(tok, body["order_id"]))
            if path == "/api/shop/restock":
                return self._send(200, APP.restock_product(tok, body["product_id"], int(body["qty"])))
            if path == "/api/campaigns":
                return self._send(200, APP.create_campaign(tok, body["artist_id"], body["title"],
                                                           body.get("channels", []), _parse_cents(body["budget_cap_cents"], "budget cap")))
            if path == "/api/campaigns/spend":
                return self._send(200, APP.campaign_spend(tok, body["campaign_id"], _parse_cents(body["amount_cents"], "spend"), body.get("note", "")))
            if path == "/api/campaigns/draft":
                return self._send(200, APP.draft_post(tok, body["campaign_id"], body["text"]))
            if path == "/api/campaigns/approve":
                return self._send(200, APP.approve_post(tok, body["campaign_id"], int(body["index"])))
            if path == "/api/releases":
                return self._send(200, APP.add_release(tok, body["artist_id"], body["title"]))
            if path == "/api/releases/approve":
                return self._send(200, APP.approve_release(tok, body["release_id"]))
            if path == "/api/releases/export":
                return self._send(200, APP.export_release(tok, body["release_id"]))
            if path == "/api/productions":
                return self._send(200, APP.start_production(tok, body["artist_id"], body["release_id"]))
            if path == "/api/productions/advance":
                return self._send(200, APP.advance_production(tok, body["production_id"], body.get("note", "")))
            if path == "/api/productions/note":
                return self._send(200, APP.production_note(tok, body["production_id"], body["text"]))
            if path == "/api/tasks":
                return self._send(200, APP.add_task(tok, body["artist_id"], body["kind"], body["title"], body.get("due", "")))
            if path == "/api/tasks/complete":
                return self._send(200, APP.complete_task(tok, body["task_id"]))
            if path == "/api/brief":
                return self._send(200, APP.daily_brief(tok, body["artist_id"]))
            if path == "/api/messages/draft":
                return self._send(200, APP.draft_message(tok, body["artist_id"], body.get("title", body.get("to", "")), body["text"]))
            if path == "/api/calls":
                return self._send(200, APP.schedule_call(tok, body["artist_id"], body["contact"], body["purpose"], body.get("date", "")))
            if path == "/api/calls/log":
                return self._send(200, APP.log_call(tok, body["call_id"], body["outcome"], body.get("notes", "")))
            if path == "/api/calls/script":
                return self._send(200, APP.draft_call_script(tok, body["call_id"], body["text"]))
            if path == "/api/discover/publish":
                return self._send(200, APP.publish_profile(tok, body["artist_id"], body["bio"]))
            if path == "/api/discover/unpublish":
                return self._send(200, APP.unpublish_profile(tok, body["artist_id"]))
            if path == "/api/discover/sample":
                return self._send(200, APP.add_sample(tok, body["artist_id"], body["title"], body["kind"], body.get("notes", "")))
            if path == "/api/discover/connect":
                return self._send(200, APP.request_connection(body["artist_id"], body["seeker_name"],
                                                              body["seeker_contact"], body.get("message", "")))
            if path == "/api/discover/decide":
                return self._send(200, APP.decide_connect_request(tok, body["request_id"], bool(body["accept"])))
            if path == "/api/expenses":
                return self._send(200, APP.add_expense(tok, body["artist_id"], body.get("category", ""),
                                                       _parse_cents(body.get("amount_cents", 0), "expense"), body.get("note", "")))
            return self._send(404, {"error": "unknown route"})
        except (AgentError, AuthError, KeyError, ValueError, TypeError) as e:
            self._send(400, {"error": str(e)})
        except Exception as e:
            self._send(500, {"error": type(e).__name__ + ": " + str(e)})

    # -- Stripe webhook / payment recording -------------------------------
    def _stripe_webhook(self):
        """POST /api/stripe/webhook — Stripe server-to-server events.
        Fail closed: no webhook secret configured, or a bad signature,
        is a 400 and nothing is recorded. Only checkout.session.completed
        (paid) is acted on; every other event type is acknowledged and
        ignored."""
        n = self._content_length()
        raw = self.rfile.read(n) if n else b""
        try:
            if not APP.stripe._webhook_secret:
                AUTHORITY.report_problem(
                    "webhook", "stripe-webhook",
                    "Stripe webhook secret is not configured — paid "
                    "checkouts cannot be confirmed automatically",
                    detail="Set STRIPE_WEBHOOK_SECRET, then re-send the "
                           "event from the Stripe Dashboard.")
                return self._send(400, {"error": "webhook secret is not configured"})
            if not APP.stripe.verify_webhook_signature(
                    raw, self.headers.get("Stripe-Signature") or ""):
                AUTHORITY.report_problem(
                    "webhook", "stripe-webhook",
                    "A Stripe webhook arrived with a signature that did "
                    "not verify — the event was refused, nothing was "
                    "recorded",
                    detail="Check STRIPE_WEBHOOK_SECRET matches the "
                           "endpoint secret in the Stripe Dashboard.")
                return self._send(400, {"error": "invalid webhook signature"})
            event = json.loads(raw.decode())
            if event.get("type") == "checkout.session.completed":
                session = event.get("data", {}).get("object", {})
                if (session.get("metadata") or {}).get("first_month") == "true":
                    # First-month half-off session: combined.py's
                    # _record_paid_session refuses a half payment (it
                    # expects the full tier price), so record it here
                    # through the first-month bridge (see below).
                    if not APP.stripe.session_paid(session):
                        raise AgentError("Stripe session %s is not paid; "
                                         "nothing is recorded" % session.get("id"))
                    out = self._record_first_month_paid(session, OWNER)
                else:
                    out = APP.record_stripe_webhook(session)
                out["supabase_record"] = self._record_cleared_supabase(out)
                return self._send(200, {"ok": True, "received": True, **out})
            return self._send(200, {"ok": True, "received": True,
                                    "ignored_type": event.get("type")})
        except (AgentError, AuthError) as e:
            AUTHORITY.report_problem(
                "payment", "stripe-webhook",
                "Stripe reported a paid checkout but recording it "
                "failed — the customer may have paid and the tier or "
                "receipt may not be set",
                detail=str(e))
            return self._send(400, {"error": str(e)})
        except Exception as e:
            AUTHORITY.report_problem(
                "webhook", "stripe-webhook",
                "A Stripe webhook could not be processed",
                detail=type(e).__name__ + ": " + str(e))
            return self._send(500, {"error": type(e).__name__ + ": " + str(e)})

    # -- first month half off (2026-11-16, John's rule) --------------
    # A monthly subscription's first month costs half the monthly
    # price (Starter $9.50, Pro $24.50, Full Label $64.50), charged
    # through a Stripe coupon ("first_month_half_off", 50% off,
    # once) so the customer actually pays half and the subscription
    # still recurs at full price. Yearly checkouts are unchanged
    # (full price, through the existing combined path).
    #
    # These helpers live in server.py ONLY because combined.py is
    # HELD (an in-flight push owns it — do not edit it): its
    # create_stripe_checkout / create_public_subscription_checkout
    # always charge the full tier price, and its _record_paid_session
    # refuses a half payment. Until combined.py gains first-month
    # support, this server-side path + bridge is the whole mechanism.

    def _first_month_checkout(self, artist_id, tier, success_url="", cancel_url=""):
        """Create a monthly subscription Checkout Session at the
        first-month half-off price, with the coupon applied, directly
        via APP.stripe. Records the pending checkout with
        amount_cents = the first-month amount (the amount Stripe
        will actually charge). Raises AgentError when Stripe is not
        connected, the artist is unknown, or the tier is free."""
        from talent_agent_plus import normalize_tier as _nt
        from talent_agent_plus import first_month_price_cents as _fm
        from stripe_adapter import FIRST_MONTH_COUPON_ID
        if artist_id not in APP.core.artists:
            raise AgentError("unknown artist %r" % artist_id)
        tier = _nt(tier)
        amount = _fm(tier)
        if amount <= 0:
            raise AgentError("the Try tier is free — no checkout is needed")
        coupon = APP.stripe.create_coupon()
        coupon_id = (coupon or {}).get("id") or FIRST_MONTH_COUPON_ID
        metadata = {"kind": "subscription", "artist_id": artist_id,
                    "tier": tier, "yearly": "false",
                    "first_month": "true",
                    "first_month_cents": str(amount)}
        session = APP.stripe.create_checkout_session(
            amount_cents=amount,
            description="Talent Agent Plus — %s tier (monthly, first month half off)" % tier,
            success_url=success_url, cancel_url=cancel_url,
            metadata=metadata, subscription=True, interval="month",
            coupon_id=coupon_id)
        record = {"session_id": session.get("id"), "kind": "subscription",
                  "amount_cents": amount, "mode": APP.stripe.mode,
                  "metadata": dict(metadata)}
        with APP._lock:
            APP._pending_checkouts[session.get("id")] = record
        return {"checkout_url": session.get("url"), "session_id": session.get("id"),
                "kind": "subscription", "amount_cents": amount,
                "mode": APP.stripe.mode,
                "first_month": True, "first_month_cents": amount,
                "coupon_id": coupon_id}

    def _create_subscription_checkout(self, *, artist_id, tier, yearly,
                                      success_url="", cancel_url="",
                                      token=None, public=False):
        """One subscription-checkout entry point for the server's own
        handlers (public, signed-in, and outbox sync). Yearly goes
        through the existing combined path at full price; monthly
        goes through the first-month half-off path above. Signed-in
        callers must be the owner or the artist themselves (the
        same rule combined.create_stripe_checkout enforces)."""
        if not public:
            principal = APP.secure._require(token)
            if artist_id not in APP.core.artists:
                raise AgentError("unknown artist %r" % artist_id)
            if principal != OWNER and principal != artist_id:
                raise AuthError("may not buy a subscription for another artist")
        if yearly:
            if public:
                return APP.create_public_subscription_checkout(
                    artist_id=artist_id, tier=tier, yearly=True,
                    success_url=success_url, cancel_url=cancel_url)
            return APP.create_stripe_checkout(
                token, kind="subscription", artist_id=artist_id, tier=tier,
                yearly=True, success_url=success_url, cancel_url=cancel_url)
        return self._first_month_checkout(artist_id, tier, success_url, cancel_url)

    def _record_first_month_paid(self, session, actor):
        """BRIDGE until combined.py gains first-month support
        (combined.py is HELD — do not edit it): record a PAID
        first-month-half-off Checkout Session. Same record shape
        combined.py's subscription branch produces (stripe_session_id,
        mode, artist_id, tier, amount_cents = first-month amount,
        stage "subscription", note stating "first month half off"),
        plus first_month / first_month_cents. Idempotent on the
        session id via APP._recorded_stripe_sessions. The caller
        must already have verified the session is paid and that the
        actor may confirm it."""
        from talent_agent_plus import first_month_price_cents as _fm
        session_id = session.get("id")
        with APP._lock:
            if session_id in APP._recorded_stripe_sessions:
                return dict(APP._recorded_stripe_sessions[session_id])
        metadata = session.get("metadata") or {}
        pending = APP._pending_checkouts.get(session_id) or {}
        pmeta = pending.get("metadata") or {}
        artist_id = metadata.get("artist_id") or pmeta.get("artist_id")
        tier = metadata.get("tier") or pmeta.get("tier")
        amount = session.get("amount_total")
        if amount is None:
            amount = pending.get("amount_cents")
        if not isinstance(amount, int) or amount <= 0:
            raise AgentError("Stripe session %s has no usable paid amount" % session_id)
        if artist_id not in APP.core.artists:
            raise AgentError("paid session names an unknown artist %r" % artist_id)
        expected = _fm(tier)
        if amount != expected:
            raise AgentError("Stripe paid %s but the first month of the %s tier costs %s; refused"
                             % (amount, tier, expected))
        with APP._lock:
            APP.core.set_tier(artist_id, tier)
            out = {"ok": True, "kind": "subscription",
                   "stripe_session_id": session_id,
                   "mode": APP.stripe.mode, "receipt": None,
                   "artist_id": artist_id, "tier": tier,
                   "amount_cents": amount, "stage": "subscription",
                   "first_month": True, "first_month_cents": amount,
                   "note": "First month half off — first month %s, then "
                           "the full monthly price. Flat software "
                           "subscription, not a commission — no 11VT split "
                           "(tiers.py). Tier set to %s." % (amount, tier)}
            APP._recorded_stripe_sessions[session_id] = dict(out)
            APP.stripe_payments.append(dict(out))
        return out

    def _confirm_stripe_session(self, token, session_id):
        """Confirm a paid Checkout Session (signed-in flow). Same
        auth rule as combined.record_stripe_payment: the caller must
        be the owner or the artist the payment belongs to; the
        session is re-fetched from Stripe, so a client claim alone
        never records a payment. First-month sessions go through
        the bridge above; everything else delegates to combined.py
        untouched."""
        principal = APP.secure._require(token)
        session = APP.stripe.retrieve_checkout_session(session_id)
        metadata = session.get("metadata") or {}
        pending = APP._pending_checkouts.get(session_id) or {}
        artist_id = (metadata.get("artist_id")
                     or pending.get("metadata", {}).get("artist_id"))
        if principal != OWNER and artist_id and principal != artist_id:
            raise AuthError("may not confirm another artist's payment")
        if metadata.get("first_month") == "true":
            if not APP.stripe.session_paid(session):
                raise AgentError("Stripe session %s is not paid; nothing is recorded"
                                 % session.get("id"))
            return self._record_first_month_paid(session, principal)
        return APP.record_stripe_payment(token, session_id)

    def _record_cleared_supabase(self, recorded: dict) -> dict:
        """Best-effort durable recording of a Stripe-cleared payment in
        Supabase (tap_record_cleared_payment — idempotent on the Stripe
        object id, splits 11VT in the database). The in-memory receipt
        is already recorded by the caller; a Supabase failure is reported
        as a note, never a crash and never a double record here."""
        if not STORE.enabled or not isinstance(recorded, dict):
            return {"ok": None, "note": "Supabase is not configured — in-memory receipt only"}
        if recorded.get("kind") not in ("booking", "merch"):
            return {"ok": None, "note": "subscription revenue is not artist cleared money; no ledger entry"}
        try:
            STORE.record_cleared_payment(
                artist_id=recorded["artist_id"],
                stripe_object_id=recorded["stripe_session_id"],
                stage=recorded["stage"], amount_cents=recorded["amount_cents"],
                actor="owner",
                booking_id=recorded.get("booking_id"),
                design_order_id=None)
            return {"ok": True, "store": STORE_MODE}
        except SupabaseError as e:
            AUTHORITY.report_problem(
                "payment", recorded.get("artist_id") or "stripe",
                "A cleared payment was recorded in the app but saving "
                "it to the durable store failed — the in-app receipt "
                "stands, the durable copy does not",
                detail=str(e))
            return {"ok": False, "store": STORE_MODE, "note": "Supabase record failed: " + str(e)}


def main():
    import argparse
    p = argparse.ArgumentParser()
    p.add_argument("--host", default="127.0.0.1")
    p.add_argument("--port", type=int, default=8080)
    a = p.parse_args()
    srv = ThreadingHTTPServer((a.host, a.port), Handler)
    print(f"Talent Agent Plus v{VERSION} running at http://{a.host}:{a.port}/  (Ctrl-C stops it)")
    try:
        srv.serve_forever()
    except KeyboardInterrupt:
        pass


if __name__ == "__main__":
    main()
