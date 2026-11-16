"""Talent Agent Plus Complete — agent + merchant store + promoter + producer + secretary.

One system, one artist at a time, under the same rules:
  * Official v2 core (FIND / BOOK / COLLECT / COMMUNICATE, 11VT,
    receipt-only, no bank movement) — untouched.
  * v2.1 secure layer — every call needs a session token; artists
    cannot act for each other; mutating calls are locked.
  * Merchant store — merch products, stock, orders, merch-cleared
    11VT receipts in the store's own ledger (never fused with
    booking receipts).
  * Promoter / Producer / Secretary — job-lists with the same
    gates: campaigns capped, posts drafted not posted, production
    advances but only the artist approves a release, secretary
    drafts but does not send.

This is a local, stdlib-only engine. It is NOT a Play Store app,
NOT a live checkout, NOT a distributor, NOT a licensed talent
agency, and NOT a social platform. The phone app, when it comes,
must call THIS class with a token — never the core directly.
"""
from __future__ import annotations

import threading

from talent_agent_plus import TalentAgent, AgentError, reflex_probe
import bct_verify  # noqa: E402
from secure_agent import SecureAgent, AuthError, OWNER
from merchant_store import MerchantStore
from roles import Promoter, Producer, Secretary
from tiers import tier_info, all_tiers
from branding import BRAND, PRODUCT, COLORS, STYLE, header_text
from calls import CallLog
from payment_connections import PaymentConnections
from showcase import Showcase
from stripe_adapter import StripeAdapter, tier_price_cents


class TalentAgentPlusComplete:
    BRANDING = {"brand": "JGA Enterprise", "product": "Talent Agent Plus Complete",
                "colors": "black and gold", "style": "classical serif, luxury weight"}

    def __init__(self, agent: TalentAgent | None = None):
        self.secure = SecureAgent(agent or TalentAgent())
        self.core = self.secure.core
        self.store = MerchantStore()
        self.promoter = Promoter(self.core)
        self.producer = Producer(self.core)
        self.secretary = Secretary(self.core, store=self.store, promoter=self.promoter)
        self.calls = CallLog()
        self.payments = PaymentConnections()
        self.showcase = Showcase(self.core)
        # Stripe adapter (env keys; "not_connected" when unset — the app
        # keeps working receipt-only, exactly as before).
        self.stripe = StripeAdapter.from_env()
        # Completed Stripe payments, keyed by session id (idempotency:
        # confirming the same paid session twice records it once).
        self.stripe_payments: list[dict] = []
        self._recorded_stripe_sessions: dict[str, dict] = {}
        # Checkout sessions created here, awaiting confirmation.
        self._pending_checkouts: dict[str, dict] = {}
        self._lock = threading.RLock()

    # -- auth passthrough (owner sets up, artists log in) ---------------
    def create_owner(self, password: str):
        return self.secure.create_owner(password)

    def login_owner(self, password: str) -> str:
        return self.secure.login_owner(password)

    def login_artist(self, artist_id: str, password: str) -> str:
        return self.secure.login_artist(artist_id, password)

    def logout(self, token: str):
        return self.secure.logout(token)

    def _artist_only(self, token: str, artist_id: str) -> str:
        principal = self.secure._require(token)
        if principal != OWNER and principal != artist_id:
            raise AuthError(f"artist {principal} may not act for {artist_id}")
        return principal

    # -- agent (delegates to the secure layer, token required) ----------
    def add_artist(self, token, *a, **k):
        return self.secure.add_artist(token, *a, **k)

    def add_opportunity(self, token, *a, **k):
        return self.secure.add_opportunity(token, *a, **k)

    def find_opportunities(self, token, *a, **k):
        return self.secure.find_opportunities(token, *a, **k)

    def offer_booking(self, token, *a, **k):
        return self.secure.offer_booking(token, *a, **k)

    def approve_booking(self, token, *a, **k):
        return self.secure.approve_booking(token, *a, **k)

    def confirm_booking(self, token, *a, **k):
        return self.secure.confirm_booking(token, *a, **k)

    def complete_booking(self, token, *a, **k):
        return self.secure.complete_booking(token, *a, **k)

    def collect(self, token, *a, **k):
        return self.secure.collect(token, *a, **k)

    def pay_cut(self, token, *a, **k):
        return self.secure.pay_cut(token, *a, **k)

    def send_message(self, token, *a, **k):
        return self.secure.send_message(token, *a, **k)

    def add_release(self, token, *a, **k):
        return self.secure.add_release(token, *a, **k)

    def approve_release(self, token, *a, **k):
        return self.secure.approve_release(token, *a, **k)

    def export_release(self, token, *a, **k):
        return self.secure.export_release(token, *a, **k)

    def register_artist_password(self, token, *a, **k):
        return self.secure.register_artist_password(token, *a, **k)

    # -- merchant store (token + artist isolation + lock) ---------------
    def add_product(self, token, artist_id, *a, **k):
        self._artist_only(token, artist_id)
        with self._lock:
            return self.store.add_product(artist_id, *a, **k)

    def storefront(self, token, artist_id):
        self._artist_only(token, artist_id)
        with self._lock:
            return self.store.storefront(artist_id)

    def order_merch(self, token, artist_id, product_id, qty):
        self._artist_only(token, artist_id)
        with self._lock:
            return self.store.order(artist_id, product_id, qty)

    def confirm_merch_order(self, token, order_id):
        o = self.store.orders.get(order_id)
        if o is None:
            raise AgentError(f"unknown order {order_id!r}")
        self._artist_only(token, o.artist_id)
        with self._lock:
            return self.store.confirm_order(order_id)

    def clear_merch_order(self, token, order_id, cleared_cents):
        o = self.store.orders.get(order_id)
        if o is None:
            raise AgentError(f"unknown order {order_id!r}")
        self._artist_only(token, o.artist_id)
        with self._lock:
            return self.store.clear_order(order_id, cleared_cents, key=self.core._key)

    def fulfill_merch_order(self, token, order_id, shipping_note=""):
        o = self.store.orders.get(order_id)
        if o is None:
            raise AgentError(f"unknown order {order_id!r}")
        self._artist_only(token, o.artist_id)
        with self._lock:
            return self.store.fulfill_order(order_id, shipping_note)

    def cancel_merch_order(self, token, order_id):
        o = self.store.orders.get(order_id)
        if o is None:
            raise AgentError(f"unknown order {order_id!r}")
        self._artist_only(token, o.artist_id)
        with self._lock:
            return self.store.cancel_order(order_id)

    # -- promoter / producer / secretary (token + isolation + lock) -----
    def create_campaign(self, token, artist_id, *a, **k):
        self._artist_only(token, artist_id)
        with self._lock:
            return self.promoter.create_campaign(artist_id, *a, **k)

    def campaign_spend(self, token, campaign_id, *a, **k):
        c = self.promoter.campaigns.get(campaign_id)
        if c is None:
            raise AgentError(f"unknown campaign {campaign_id!r}")
        self._artist_only(token, c.artist_id)
        with self._lock:
            return self.promoter.spend(campaign_id, *a, **k)

    def draft_post(self, token, campaign_id, *a, **k):
        c = self.promoter.campaigns.get(campaign_id)
        if c is None:
            raise AgentError(f"unknown campaign {campaign_id!r}")
        self._artist_only(token, c.artist_id)
        with self._lock:
            return self.promoter.draft_post(campaign_id, *a, **k)

    def approve_post(self, token, campaign_id, index):
        c = self.promoter.campaigns.get(campaign_id)
        if c is None:
            raise AgentError(f"unknown campaign {campaign_id!r}")
        principal = self._artist_only(token, c.artist_id)
        with self._lock:
            return self.promoter.approve_post(campaign_id, index, c.artist_id)

    def start_production(self, token, artist_id, *a, **k):
        self._artist_only(token, artist_id)
        with self._lock:
            return self.producer.start_production(artist_id, *a, **k)

    def advance_production(self, token, production_id, *a, **k):
        p = self.producer.productions.get(production_id)
        if p is None:
            raise AgentError(f"unknown production {production_id!r}")
        self._artist_only(token, p.artist_id)
        with self._lock:
            return self.producer.advance(production_id, *a, **k)

    def add_task(self, token, artist_id, *a, **k):
        self._artist_only(token, artist_id)
        with self._lock:
            return self.secretary.add_task(artist_id, *a, **k)

    def complete_task(self, token, task_id):
        t = self.secretary.tasks.get(task_id)
        if t is None:
            raise AgentError(f"unknown task {task_id!r}")
        self._artist_only(token, t.artist_id)
        with self._lock:
            return self.secretary.complete_task(task_id)

    def daily_brief(self, token, artist_id):
        self._artist_only(token, artist_id)
        with self._lock:
            return self.secretary.daily_brief(artist_id)

    # -- piece by piece: the missing agent methods ----------------------
    def set_tier(self, token, *a, **k):
        return self.secure.set_tier(token, *a, **k)

    def reject_booking(self, token, *a, **k):
        return self.secure.reject_booking(token, *a, **k)

    def cancel_booking(self, token, *a, **k):
        return self.secure.cancel_booking(token, *a, **k)

    def add_expense(self, token, *a, **k):
        return self.secure.add_expense(token, *a, **k)

    def agenda(self, token, artist_id):
        return self.secure.agenda(token, artist_id)

    def booking_calendar(self, token, artist_id):
        """Bookings sorted by date — the calendar view, no invented events."""
        self._artist_only(token, artist_id)
        with self._lock:
            return [{"booking_id": b.booking_id, "title": b.title, "date": b.date,
                     "state": b.state, "pay_cents": b.pay_cents}
                    for b in self.core.agenda(artist_id)]

    # -- tiers and prices ------------------------------------------------
    def tier_info(self, token, tier):
        self.secure._require(token)
        return tier_info(tier)

    def all_tiers(self, token):
        self.secure._require(token)
        return all_tiers()

    def branding(self, token):
        self.secure._require(token)
        return {"brand": BRAND, "product": PRODUCT, "colors": COLORS,
                "style": STYLE, "header": header_text()}

    # -- shop: restock, search, summary ----------------------------------
    def restock_product(self, token, product_id, qty):
        p = self.store.products.get(product_id)
        if p is None:
            raise AgentError(f"unknown product {product_id!r}")
        self._artist_only(token, p.artist_id)
        if not isinstance(qty, int) or qty <= 0:
            raise AgentError("restock quantity must be a positive integer")
        with self._lock:
            p.stock += qty
            return p

    def search_products(self, token, artist_id, text=""):
        self._artist_only(token, artist_id)
        with self._lock:
            out = self.store.storefront(artist_id)
            if text:
                out = [p for p in out if text.lower() in p.name.lower() or text.lower() in p.kind.lower()]
            return out

    def shop_summary(self, token, artist_id):
        self._artist_only(token, artist_id)
        with self._lock:
            products = self.store.storefront(artist_id)
            orders = [o for o in self.store.orders.values() if o.artist_id == artist_id]
            return {"products": len(products), "low_stock": [p.name for p in self.store.low_stock(artist_id)],
                    "orders": len(orders),
                    "orders_by_state": {st: sum(1 for o in orders if o.state == st) for st in
                                        ("PENDING", "CONFIRMED", "CLEARED", "FULFILLED", "CANCELLED")},
                    "cleared_cents_total": sum(r["cleared_cents"] for r in self.store.receipts if r["artist_id"] == artist_id)}

    # -- producer / promoter lists ---------------------------------------
    def list_productions(self, token, artist_id):
        self._artist_only(token, artist_id)
        return [p for p in self.producer.productions.values() if p.artist_id == artist_id]

    def production_note(self, token, production_id, text):
        p = self.producer.productions.get(production_id)
        if p is None:
            raise AgentError(f"unknown production {production_id!r}")
        self._artist_only(token, p.artist_id)
        with self._lock:
            return self.producer.note(production_id, text)

    def list_campaigns(self, token, artist_id):
        self._artist_only(token, artist_id)
        return [c for c in self.promoter.campaigns.values() if c.artist_id == artist_id]

    # -- secretary: drafts and open tasks --------------------------------
    def draft_message(self, token, artist_id, *a, **k):
        self._artist_only(token, artist_id)
        with self._lock:
            return self.secretary.draft_message(artist_id, *a, **k)

    def open_tasks(self, token, artist_id):
        self._artist_only(token, artist_id)
        return self.secretary.open_tasks(artist_id)

    # -- calls ------------------------------------------------------------
    def schedule_call(self, token, artist_id, *a, **k):
        self._artist_only(token, artist_id)
        with self._lock:
            return self.calls.schedule_call(artist_id, *a, **k)

    def draft_call_script(self, token, call_id, *a, **k):
        c = self.calls.calls.get(call_id)
        if c is None:
            raise AgentError(f"unknown call {call_id!r}")
        self._artist_only(token, c.artist_id)
        with self._lock:
            return self.calls.draft_script(call_id, *a, **k)

    def log_call(self, token, call_id, *a, **k):
        c = self.calls.calls.get(call_id)
        if c is None:
            raise AgentError(f"unknown call {call_id!r}")
        self._artist_only(token, c.artist_id)
        with self._lock:
            return self.calls.log_outcome(call_id, *a, **k)

    def list_calls(self, token, artist_id):
        self._artist_only(token, artist_id)
        return self.calls.list_calls(artist_id)

    # -- payment connections (registry + live Stripe adapter) ----------
    def payment_status(self, token):
        self.secure._require(token)
        st = self.payments.status()
        # The registry now reflects the live adapter: a configured key
        # means Stripe is connected (live or test); unset stays
        # NOT_CONNECTED, exactly as before.
        mode = self.stripe.mode
        st["connections"]["stripe"]["status"] = {
            "live": "CONNECTED_LIVE", "test": "CONNECTED_TEST",
            "not_connected": "NOT_CONNECTED"}[mode]
        st["connections"]["stripe"]["note"] = (
            "Stripe Checkout via the adapter (env keys); charges are "
            "recorded through collect()/clear_merch_order() once Stripe "
            "reports them paid." if self.stripe.configured else
            "No Stripe key configured — receipt-only.")
        st["stripe_adapter"] = self.stripe.status()
        return st

    def register_payment_name(self, token, name):
        if self.secure._require(token) != OWNER:
            raise AuthError("only the owner can register a payment processor name")
        return self.payments.register_name(name)

    # -- public signup (no token: the sales site's create-account) -----
    def public_signup(self, name: str, email: str, password: str) -> dict:
        """Create an artist account from the public site. The artist
        starts on the Try tier (free); a paid tier is set only after a
        Stripe checkout for that tier is confirmed paid. A second
        account for the same email is refused. Returns the artist
        record (no password material, ever)."""
        if not isinstance(name, str) or not name.strip():
            raise AgentError("an account needs a name")
        email = (email or "").strip().lower()
        if not email or "@" not in email:
            raise AgentError("a real email is required to create an account")
        if len(password or "") < 8:
            raise AgentError("password must be at least 8 characters")
        with self._lock:
            if any(a.email == email for a in self.core.artists.values()):
                raise AgentError("an account already exists for %s" % email)
            artist = self.core.add_artist(name.strip(), skills=[], location="",
                                          tier="try", email=email)
            self.secure.set_artist_password(artist.artist_id, password)
            return artist

    # -- Stripe checkout + recording ------------------------------------
    def create_stripe_checkout(self, token, *, kind: str, artist_id: str | None = None,
                               tier: str | None = None, yearly: bool = False,
                               booking_id: str | None = None,
                               order_id: str | None = None,
                               success_url: str = "", cancel_url: str = "") -> dict:
        """Create a Stripe Checkout Session (signed-in flow). kind is one
        of 'subscription' (tier upgrade), 'booking' (pay a completed
        booking), or 'merch' (pay a confirmed merch order). Amounts come
        from the engine (tier table / booking pay / order total) — never
        from the caller — so a checkout can never be created for a
        different amount than the thing it pays for. Raises AgentError
        when Stripe is not connected (graceful: no crash, no charge)."""
        principal = self.secure._require(token)
        if kind not in ("subscription", "booking", "merch"):
            raise AgentError("unknown checkout kind %r" % kind)
        metadata: dict[str, str] = {"kind": kind}
        if kind == "subscription":
            if artist_id not in self.core.artists:
                raise AgentError("unknown artist %r" % artist_id)
            if principal != OWNER and principal != artist_id:
                raise AuthError("may not buy a subscription for another artist")
            if not tier:
                raise AgentError("a tier is required for a subscription checkout")
            amount = tier_price_cents(tier, yearly=bool(yearly))
            if amount <= 0:
                raise AgentError("the Try tier is free — no checkout is needed")
            from talent_agent_plus import normalize_tier as _nt
            metadata.update({"artist_id": artist_id, "tier": _nt(tier),
                             "yearly": "true" if yearly else "false"})
            description = "Talent Agent Plus — %s tier (%s)" % (
                _nt(tier), "yearly" if yearly else "monthly")
            session = self.stripe.create_checkout_session(
                amount_cents=amount, description=description,
                success_url=success_url, cancel_url=cancel_url,
                metadata=metadata, subscription=True,
                interval="year" if yearly else "month")
        elif kind == "booking":
            booking = self.core.bookings.get(booking_id or "")
            if booking is None:
                raise AgentError("unknown booking %r" % booking_id)
            if principal != OWNER and principal != booking.artist_id:
                raise AuthError("may not pay another artist's booking")
            if booking.state != "COMPLETED":
                raise AgentError("only a COMPLETED booking can be paid (now %s)" % booking.state)
            amount = booking.pay_cents
            metadata.update({"artist_id": booking.artist_id, "booking_id": booking.booking_id})
            session = self.stripe.create_checkout_session(
                amount_cents=amount,
                description="Talent Agent Plus — booking %s" % booking.booking_id,
                success_url=success_url, cancel_url=cancel_url, metadata=metadata)
        else:  # merch
            order = self.store.orders.get(order_id or "")
            if order is None:
                raise AgentError("unknown order %r" % order_id)
            if principal != OWNER and principal != order.artist_id:
                raise AuthError("may not pay another artist's order")
            if order.state != "CONFIRMED":
                raise AgentError("only a CONFIRMED merch order can be paid (now %s)" % order.state)
            amount = order.total_cents
            metadata.update({"artist_id": order.artist_id, "order_id": order.order_id})
            session = self.stripe.create_checkout_session(
                amount_cents=amount,
                description="Talent Agent Plus — merch order %s" % order.order_id,
                success_url=success_url, cancel_url=cancel_url, metadata=metadata)
        record = {"session_id": session.get("id"), "kind": kind,
                  "amount_cents": amount, "mode": self.stripe.mode,
                  "metadata": dict(metadata)}
        with self._lock:
            self._pending_checkouts[session.get("id")] = record
        return {"checkout_url": session.get("url"), "session_id": session.get("id"),
                "kind": kind, "amount_cents": amount, "mode": self.stripe.mode}

    def create_public_subscription_checkout(self, *, artist_id: str, tier: str,
                                          yearly: bool = False,
                                          success_url: str = "",
                                          cancel_url: str = "") -> dict:
        """The public sales site's checkout (no sign-in needed to start
        paying — the artist account already exists from signup). Same
        engine-priced amounts as the signed-in flow."""
        if artist_id not in self.core.artists:
            raise AgentError("unknown artist %r" % artist_id)
        amount = tier_price_cents(tier, yearly=bool(yearly))
        if amount <= 0:
            raise AgentError("the Try tier is free — no checkout is needed")
        from talent_agent_plus import normalize_tier as _nt
        metadata = {"kind": "subscription", "artist_id": artist_id,
                    "tier": _nt(tier), "yearly": "true" if yearly else "false"}
        session = self.stripe.create_checkout_session(
            amount_cents=amount,
            description="Talent Agent Plus — %s tier (%s)" % (
                _nt(tier), "yearly" if yearly else "monthly"),
            success_url=success_url, cancel_url=cancel_url,
            metadata=metadata, subscription=True,
            interval="year" if yearly else "month")
        record = {"session_id": session.get("id"), "kind": "subscription",
                  "amount_cents": amount, "mode": self.stripe.mode,
                  "metadata": dict(metadata)}
        with self._lock:
            self._pending_checkouts[session.get("id")] = record
        return {"checkout_url": session.get("url"), "session_id": session.get("id"),
                "kind": "subscription", "amount_cents": amount, "mode": self.stripe.mode}

    def _record_paid_session(self, session: dict, actor: str) -> dict:
        """Record a Stripe-paid Checkout Session. Booking and merch
        payments go through the EXISTING receipt paths — collect() /
        clear_merch_order() — so they land in the same 11VT ledger, with
        the same sealed split, as any recorded receipt. A subscription
        payment is different on purpose: tiers are a flat software
        subscription, NOT a commission (tiers.py), so the subscription
        fee is platform revenue, not artist cleared money, and is NOT
        run through the artist 11VT split; it is recorded as a Stripe
        payment record and the artist's tier is set. Idempotent on the
        Stripe session id: confirming twice records once."""
        if not self.stripe.session_paid(session):
            raise AgentError("Stripe session %s is not paid; nothing is recorded"
                             % session.get("id"))
        session_id = session.get("id")
        with self._lock:
            if session_id in self._recorded_stripe_sessions:
                return dict(self._recorded_stripe_sessions[session_id])
        metadata = session.get("metadata") or {}
        pending = self._pending_checkouts.get(session_id) or {}
        kind = metadata.get("kind") or pending.get("metadata", {}).get("kind")
        amount = session.get("amount_total")
        if amount is None:
            amount = pending.get("amount_cents")
        if not isinstance(amount, int) or amount <= 0:
            raise AgentError("Stripe session %s has no usable paid amount" % session_id)
        if kind == "booking":
            booking_id = metadata.get("booking_id") or pending.get("metadata", {}).get("booking_id")
            booking = self.core.bookings.get(booking_id or "")
            if booking is None:
                raise AgentError("paid session names an unknown booking %r" % booking_id)
            if amount != booking.pay_cents:
                raise AgentError("Stripe paid %s but booking %s pays %s; refused"
                                 % (amount, booking_id, booking.pay_cents))
            receipt = self.core.collect(booking_id, amount, "gig-pay-cleared")
            out = {"ok": True, "kind": "booking", "stripe_session_id": session_id,
                   "mode": self.stripe.mode, "receipt": receipt,
                   "artist_id": booking.artist_id, "booking_id": booking_id,
                   "amount_cents": amount, "stage": "gig-pay-cleared"}
        elif kind == "merch":
            order_id = metadata.get("order_id") or pending.get("metadata", {}).get("order_id")
            order = self.store.orders.get(order_id or "")
            if order is None:
                raise AgentError("paid session names an unknown order %r" % order_id)
            if amount != order.total_cents:
                raise AgentError("Stripe paid %s but order %s totals %s; refused"
                                 % (amount, order_id, order.total_cents))
            receipt = self.store.clear_order(order_id, amount, key=self.core._key)
            out = {"ok": True, "kind": "merch", "stripe_session_id": session_id,
                   "mode": self.stripe.mode, "receipt": receipt,
                   "artist_id": order.artist_id, "order_id": order_id,
                   "amount_cents": amount, "stage": "merch-cleared"}
        elif kind == "subscription":
            artist_id = metadata.get("artist_id") or pending.get("metadata", {}).get("artist_id")
            tier = metadata.get("tier") or pending.get("metadata", {}).get("tier")
            if artist_id not in self.core.artists:
                raise AgentError("paid session names an unknown artist %r" % artist_id)
            expected = tier_price_cents(tier, yearly=(metadata.get("yearly") == "true"))
            if amount != expected:
                raise AgentError("Stripe paid %s but the %s tier costs %s; refused"
                                 % (amount, tier, expected))
            self.core.set_tier(artist_id, tier)
            out = {"ok": True, "kind": "subscription", "stripe_session_id": session_id,
                   "mode": self.stripe.mode, "receipt": None,
                   "artist_id": artist_id, "tier": tier,
                   "amount_cents": amount, "stage": "subscription",
                   "note": "Flat software subscription, not a commission — "
                           "no 11VT split (tiers.py). Tier set to %s." % tier}
        else:
            raise AgentError("paid Stripe session %s has no known kind %r"
                             % (session_id, kind))
        with self._lock:
            self._recorded_stripe_sessions[session_id] = dict(out)
            self.stripe_payments.append(dict(out))
        return out

    def record_stripe_payment(self, token, session_id: str) -> dict:
        """Confirm a paid Checkout Session (signed-in flow). The caller
        must be the owner or the artist the payment belongs to; the
        session is re-fetched from Stripe, so a client claim alone never
        records a payment."""
        principal = self.secure._require(token)
        session = self.stripe.retrieve_checkout_session(session_id)
        metadata = session.get("metadata") or {}
        pending = self._pending_checkouts.get(session_id) or {}
        artist_id = (metadata.get("artist_id")
                     or pending.get("metadata", {}).get("artist_id"))
        if principal != OWNER and artist_id and principal != artist_id:
            raise AuthError("may not confirm another artist's payment")
        return self._record_paid_session(session, principal)

    def record_stripe_webhook(self, session: dict) -> dict:
        """Confirm a paid Checkout Session from a verified Stripe webhook
        (server-to-server; the webhook signature is the authentication).
        The session dict comes from the webhook event itself."""
        return self._record_paid_session(session, OWNER)

    # -- owner-only overview / BCT proof --------------------------------
    def owner_overview(self, token) -> dict:
        if self.secure._require(token) != OWNER:
            raise AuthError("owner only")
        return {"product": "Talent Agent Plus", "stripe": self.stripe.status(),
                "artists": len(self.core.artists),
                "bookings": len(self.core.bookings),
                "receipts": len(self.core.receipts),
                "cleared_cents_total": sum(r["cleared_cents"] for r in self.core.receipts),
                "merch_receipts": len(self.store.receipts),
                "merch_cleared_cents_total": sum(r["cleared_cents"] for r in self.store.receipts),
                "trial_claims": len(self.core.trial_claims),
                "stripe_payments_recorded": len(self.stripe_payments),
                "pending_checkouts": len(self._pending_checkouts),
                "bct_chain_heads": len(self.core._bct_chain_head),
                "bct_rejections": len(self.core._bct_rejections),
                "reflex_events": len(self.core.reflex_events),
                "banking_execution": "NONE_LEDGER_RECEIPT_ONLY"}

    def bct_proof(self, token) -> dict:
        """Owner-only proof panel: the BCT transition gate state for this
        app (chain heads, rejections) plus the deterministic reflex probe.
        The Supabase evidence-chain check is merged by the server when a
        durable store is live. Simulation-only reflex content is labelled
        as such; nothing here certifies anything.

        v1.1: every booking is verified individually — the recorded
        chain head must equal the hash of the booking's CURRENT state,
        exactly like Jay's Graphic Arts' per-order panel. A booking
        with no chain yet (no transition since it was offered — its
        first transition certifies it) reports verified False with
        has_chain False, never as a failure. ``all_verified`` is True
        only when every chained booking verifies and there are no
        rejections."""
        if self.secure._require(token) != OWNER:
            raise AuthError("owner only")
        bookings = []
        for bid, b in self.core.bookings.items():
            expected = bct_verify.state_hash({"booking_id": bid, "state": b.state})
            head = self.core._bct_chain_head.get(bid)
            bookings.append({
                "booking_id": bid,
                "state": b.state,
                "chain_head": head,
                "expected_state_hash": expected,
                "verified": head == expected,
                "has_chain": head is not None,
            })
        rejections = list(self.core._bct_rejections)
        return {"simulation_only": True,
                "bookings": bookings,
                "all_verified": (all(item["verified"] for item in bookings
                                     if item["has_chain"])
                                 and not rejections),
                "bct_chain_heads": dict(self.core._bct_chain_head),
                "bct_rejections": rejections,
                "reflex_probe": reflex_probe(),
                "reflex_events": list(self.core.reflex_events)}

    def functions(self, token):
        """Every public function in this app, piece by piece, with what it does."""
        self.secure._require(token)
        return {
            "tiers": ["tier_info", "all_tiers", "set_tier"],
            "branding": ["branding"],
            "agent": ["add_artist", "add_opportunity", "find_opportunities", "offer_booking",
                      "approve_booking", "confirm_booking", "reject_booking", "cancel_booking",
                      "complete_booking", "collect", "pay_cut", "send_message", "add_expense",
                      "agenda", "booking_calendar"],
            "secretary": ["add_task", "complete_task", "open_tasks", "draft_message", "daily_brief"],
            "shop": ["add_product", "storefront", "search_products", "restock_product",
                     "order_merch", "confirm_merch_order", "clear_merch_order",
                     "fulfill_merch_order", "cancel_merch_order", "shop_summary"],
            "producer": ["add_release", "approve_release", "export_release", "start_production",
                         "advance_production", "production_note", "list_productions"],
            "promoter": ["create_campaign", "campaign_spend", "draft_post", "approve_post", "list_campaigns"],
            "calls": ["schedule_call", "draft_call_script", "log_call", "list_calls"],
            "bookings": ["offer_booking", "approve_booking", "confirm_booking", "reject_booking",
                         "cancel_booking", "complete_booking", "booking_calendar", "agenda"],
            "payments": ["payment_status", "register_payment_name",
                         "create_stripe_checkout", "record_stripe_payment",
                         "create_public_subscription_checkout"],
            "discover": ["publish_profile", "unpublish_profile", "add_sample",
                         "browse_artists", "browse_samples", "request_connection",
                         "artist_connect_requests", "decide_connect_request"],
            "owner": ["owner_overview", "bct_proof", "public_signup"],
            "payment_note": "Stripe Checkout via the adapter when a key is configured (live/test by key prefix); unset stays receipt-only. Cleared money is recorded and split with 11VT only after Stripe reports it paid.",
        }

    # -- discover: public showcase (no token for browsing) ---------------
    def publish_profile(self, token, artist_id, *a, **k):
        self._artist_only(token, artist_id)
        with self._lock:
            return self.showcase.publish_profile(artist_id, *a, **k)

    def unpublish_profile(self, token, artist_id):
        self._artist_only(token, artist_id)
        with self._lock:
            return self.showcase.unpublish_profile(artist_id)

    def add_sample(self, token, artist_id, *a, **k):
        self._artist_only(token, artist_id)
        with self._lock:
            return self.showcase.add_sample(artist_id, *a, **k)

    def browse_artists(self, **kwargs):
        """Public. Published profiles and their samples only — no private data."""
        return self.showcase.browse_artists(**kwargs)

    def browse_samples(self, **kwargs):
        return self.showcase.browse_samples(**kwargs)

    def request_connection(self, artist_id, seeker_name, seeker_contact, message):
        """Public. A pending request for the artist, not a sent message or booking."""
        with self._lock:
            return self.showcase.request_connection(artist_id, seeker_name, seeker_contact, message)

    def artist_connect_requests(self, token, artist_id):
        self._artist_only(token, artist_id)
        return self.showcase.artist_requests(artist_id)

    def decide_connect_request(self, token, request_id, accept: bool):
        # resolve the artist from the request, then enforce isolation
        r = self.showcase.requests.get(request_id)
        if r is None:
            raise AgentError(f"unknown connect request {request_id!r}")
        self._artist_only(token, r.artist_id)
        with self._lock:
            return self.showcase.decide_request(request_id, r.artist_id, accept)

    def summary(self, token, artist_id):
        self._artist_only(token, artist_id)
        return {"branding": self.BRANDING,
                "agent": self.secure.status(token),
                "store": self.store.status(),
                "campaigns": len([c for c in self.promoter.campaigns.values() if c.artist_id == artist_id]),
                "productions": len([p for p in self.producer.productions.values() if p.artist_id == artist_id]),
                "open_tasks": len(self.secretary.open_tasks(artist_id)),
                "calls": len(self.calls.list_calls(artist_id)),
                "payments": self.payments.status()["connections"],
                "banking_execution": "NONE_LEDGER_RECEIPT_ONLY"}
