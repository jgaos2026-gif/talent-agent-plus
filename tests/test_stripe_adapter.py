"""Stripe adapter + recording tests — mocked Stripe only.

No network, no real keys: fake sk_test_/sk_live_ values live in test env
only, and every Stripe call goes through an injected http_post/http_get
stub. Nothing here charges anyone.
"""
import hashlib
import hmac
import os
import sys
import time
import unittest

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

from talent_agent_plus import AgentError  # noqa: E402
from combined import TalentAgentPlusComplete  # noqa: E402
from stripe_adapter import StripeAdapter, StripeError, detect_mode, tier_price_cents  # noqa: E402


class FakeStripe:
    """A stub Stripe API: records calls, returns canned sessions."""

    def __init__(self):
        self.posts = []
        self.gets = []
        self.sessions = {}

    def http_post(self, path, fields):
        self.posts.append((path, dict(fields)))
        if path == "/coupons":
            if getattr(self, "coupon_exists", False):
                raise StripeError("Stripe request failed (HTTP 400): "
                                  "resource_already_exists")
            self.coupon_exists = True
            return {"id": fields["id"], "percent_off": int(fields["percent_off"]),
                    "duration": fields["duration"]}
        if path == "/checkout/sessions":
            sid = "cs_test_%04d" % (len(self.posts))
            session = {"id": sid, "url": "https://checkout.stripe.test/pay/" + sid,
                       "payment_status": "unpaid",
                       "amount_total": int(fields["line_items[0][price_data][unit_amount]"]),
                       "metadata": {k[9:-1]: v for k, v in fields.items()
                                    if k.startswith("metadata[")}}
            if fields.get("discounts[0][coupon]"):
                session["discounts"] = [{"coupon": fields["discounts[0][coupon]"]}]
            self.sessions[sid] = session
            return dict(session)
        if path == "/payment_intents":
            return {"id": "pi_test_0001", "status": "requires_payment_method",
                    "amount": int(fields["amount"]), "client_secret": "pi_test_secret"}
        raise AssertionError("unexpected Stripe POST " + path)

    def http_get(self, path):
        self.gets.append(path)
        if path.startswith("/coupons/"):
            return {"id": path.rsplit("/", 1)[-1], "percent_off": 50,
                    "duration": "once"}
        sid = path.rsplit("/", 1)[-1]
        if sid in self.sessions:
            return dict(self.sessions[sid])
        raise StripeError("no such session")


def paid_session(sid, amount, metadata):
    return {"id": sid, "payment_status": "paid", "amount_total": amount,
            "metadata": dict(metadata)}


class TestModeDetection(unittest.TestCase):
    def test_modes(self):
        self.assertEqual(detect_mode(None), "not_connected")
        self.assertEqual(detect_mode(""), "not_connected")
        self.assertEqual(detect_mode("sk_live_abc"), "live")
        self.assertEqual(detect_mode("sk_test_abc"), "test")
        self.assertEqual(detect_mode("rk_live_abc"), "live")
        self.assertEqual(detect_mode("rk_test_abc"), "test")
        self.assertEqual(detect_mode("sk_something_else"), "not_connected")
        self.assertEqual(StripeAdapter().mode, "not_connected")
        self.assertEqual(StripeAdapter(secret_key="sk_live_x").mode, "live")
        self.assertEqual(StripeAdapter(secret_key="sk_test_x").mode, "test")
        self.assertEqual(StripeAdapter(secret_key="rk_live_x").mode, "live")
        self.assertEqual(StripeAdapter(secret_key="rk_test_x").mode, "test")

    def test_from_env(self):
        ad = StripeAdapter.from_env({"STRIPE_SECRET_KEY": "sk_live_x",
                                     "STRIPE_PUBLISHABLE_KEY": "pk_live_x"})
        self.assertEqual(ad.mode, "live")
        self.assertTrue(ad.status()["publishable_key_configured"])
        self.assertFalse(StripeAdapter.from_env({}).configured)

    def test_status_never_leaks_keys(self):
        ad = StripeAdapter(secret_key="sk_live_SUPERSECRET",
                           publishable_key="pk_live_ALSOSECRET")
        body = str(ad.status())
        self.assertNotIn("SUPERSECRET", body)
        self.assertNotIn("ALSOSECRET", body)
        self.assertEqual(ad.status()["stripe"], "live")

    def test_tier_prices_come_from_core_table(self):
        self.assertEqual(tier_price_cents("starter"), 1900)
        self.assertEqual(tier_price_cents("starter", yearly=True), 19000)
        self.assertEqual(tier_price_cents("pro"), 4900)
        self.assertEqual(tier_price_cents("full_label", yearly=True), 129000)
        self.assertEqual(tier_price_cents("try"), 0)


class TestNoKeyFallback(unittest.TestCase):
    def test_charges_refused_gracefully_without_a_key(self):
        ad = StripeAdapter()
        self.assertFalse(ad.configured)
        for fn in (lambda: ad.create_checkout_session(amount_cents=1900),
                   lambda: ad.create_payment_intent(amount_cents=1900),
                   lambda: ad.retrieve_checkout_session("cs_test_1")):
            with self.assertRaises(AgentError) as ctx:
                fn()
            self.assertIn("not connected", str(ctx.exception).lower())

    def test_amount_validation(self):
        fake = FakeStripe()
        ad = StripeAdapter(secret_key="sk_test_x", http_post=fake.http_post)
        for bad in (0, -5, "1900", 19.5):
            with self.assertRaises(AgentError):
                ad.create_checkout_session(amount_cents=bad)
        with self.assertRaises(AgentError):
            ad.create_checkout_session(amount_cents=1900, subscription=True,
                                       interval="weekly")


class TestCheckoutWithMockedStripe(unittest.TestCase):
    def setUp(self):
        self.fake = FakeStripe()
        self.ad = StripeAdapter(secret_key="sk_test_x",
                                publishable_key="pk_test_x",
                                http_post=self.fake.http_post,
                                http_get=self.fake.http_get)

    def test_one_off_checkout_session(self):
        s = self.ad.create_checkout_session(
            amount_cents=100000, description="booking booking-0001",
            metadata={"kind": "booking", "booking_id": "booking-0001"})
        self.assertTrue(s["id"].startswith("cs_test_"))
        self.assertIn("checkout.stripe.test", s["url"])
        path, fields = self.fake.posts[-1]
        self.assertEqual(path, "/checkout/sessions")
        self.assertEqual(fields["mode"], "payment")
        self.assertEqual(fields["line_items[0][price_data][unit_amount]"], "100000")
        self.assertEqual(fields["metadata[kind]"], "booking")

    def test_subscription_checkout_session_is_recurring(self):
        s = self.ad.create_checkout_session(
            amount_cents=1900, subscription=True, interval="month",
            metadata={"kind": "subscription", "tier": "starter"})
        path, fields = self.fake.posts[-1]
        self.assertEqual(fields["mode"], "subscription")
        self.assertEqual(fields["line_items[0][price_data][recurring][interval]"], "month")
        self.assertEqual(s["amount_total"], 1900)

    def test_create_coupon_posts_once_50_percent(self):
        c = self.ad.create_coupon()
        self.assertEqual(c["id"], "first_month_half_off")
        self.assertEqual(c["percent_off"], 50)
        self.assertEqual(c["duration"], "once")
        path, fields = self.fake.posts[-1]
        self.assertEqual(path, "/coupons")
        self.assertEqual(fields["percent_off"], "50")
        self.assertEqual(fields["duration"], "once")

    def test_create_coupon_reuses_existing_coupon(self):
        self.ad.create_coupon()
        # Stripe says the id already exists: the same id is reused,
        # no second coupon is created.
        self.fake.coupon_exists = True
        c = self.ad.create_coupon()
        self.assertEqual(c["id"], "first_month_half_off")
        self.assertEqual(c["percent_off"], 50)

    def test_checkout_session_with_coupon_carries_discount(self):
        s = self.ad.create_checkout_session(
            amount_cents=950, subscription=True, interval="month",
            coupon_id="first_month_half_off",
            metadata={"kind": "subscription", "tier": "starter"})
        self.assertEqual(s["discounts"], [{"coupon": "first_month_half_off"}])
        path, fields = self.fake.posts[-1]
        self.assertEqual(fields["discounts[0][coupon]"], "first_month_half_off")

    def test_checkout_session_without_coupon_has_no_discount(self):
        s = self.ad.create_checkout_session(
            amount_cents=1900, subscription=True, interval="month",
            metadata={"kind": "subscription", "tier": "starter"})
        self.assertNotIn("discounts", s)

    def test_payment_intent(self):
        pi = self.ad.create_payment_intent(amount_cents=5000, description="merch")
        self.assertEqual(pi["amount"], 5000)
        self.assertEqual(pi["status"], "requires_payment_method")

    def test_retrieve_and_paid_check(self):
        s = self.ad.create_checkout_session(amount_cents=2500)
        got = self.ad.retrieve_checkout_session(s["id"])
        self.assertEqual(got["id"], s["id"])
        self.assertFalse(StripeAdapter.session_paid(got))
        self.assertTrue(StripeAdapter.session_paid(
            {"payment_status": "paid"}))
        self.assertTrue(StripeAdapter.payment_intent_succeeded(
            {"status": "succeeded"}))
        self.assertFalse(StripeAdapter.payment_intent_succeeded(
            {"status": "requires_payment_method"}))

    def test_webhook_signature(self):
        secret = "whsec_testsecret"
        ad = StripeAdapter(secret_key="sk_test_x", webhook_secret=secret)
        payload = b'{"type":"checkout.session.completed"}'
        ts = int(time.time())
        sig = hmac.new(secret.encode(), b"%d.%s" % (ts, payload),
                       hashlib.sha256).hexdigest()
        header = "t=%d,v1=%s" % (ts, sig)
        self.assertTrue(ad.verify_webhook_signature(payload, header))
        self.assertFalse(ad.verify_webhook_signature(payload, "t=%d,v1=deadbeef" % ts))
        self.assertFalse(ad.verify_webhook_signature(b'{"type":"tampered"}', header))
        self.assertFalse(ad.verify_webhook_signature(payload, header, secret="whsec_wrong"))
        self.assertFalse(ad.verify_webhook_signature(payload, None))
        old = "t=%d,v1=%s" % (ts - 3600, hmac.new(
            secret.encode(), b"%d.%s" % (ts - 3600, payload),
            hashlib.sha256).hexdigest())
        self.assertFalse(ad.verify_webhook_signature(payload, old))


def _completed_booking_app():
    """An app with one pro artist and one COMPLETED $1,000 booking."""
    app = TalentAgentPlusComplete()
    app.create_owner("owner-pass-123")
    owner = app.login_owner("owner-pass-123")
    artist = app.add_artist(owner, "Test Artist", skills=["music"],
                            location="Peoria", tier="pro")
    aid = artist.artist_id
    app.register_artist_password(owner, aid, "artist-pass-123")
    opp = app.add_opportunity(owner, "Peoria Gig", "gig", ["music"],
                              "Peoria", "2026-11-20", 100000)
    bk = app.offer_booking(owner, aid, opp.opp_id)
    atok = app.login_artist(aid, "artist-pass-123")
    app.approve_booking(atok, bk.booking_id)
    app.confirm_booking(owner, bk.booking_id)
    app.complete_booking(owner, bk.booking_id)
    return app, owner, atok, aid, bk.booking_id


class TestRecordStripePayment(unittest.TestCase):
    """A Stripe-cleared payment must land in the SAME 11VT ledger, with
    the same sealed split, as a recorded receipt."""

    def test_booking_payment_flows_through_collect_and_11vt(self):
        app, owner, atok, aid, bid = _completed_booking_app()
        fake = FakeStripe()
        app.stripe = StripeAdapter(secret_key="sk_test_x",
                                   http_post=fake.http_post,
                                   http_get=fake.http_get)
        created = app.create_stripe_checkout(
            owner, kind="booking", booking_id=bid)
        self.assertEqual(created["amount_cents"], 100000)
        self.assertEqual(created["mode"], "test")
        session = paid_session(created["session_id"], 100000,
                               {"kind": "booking", "booking_id": bid,
                                "artist_id": aid})
        fake.sessions[created["session_id"]] = session
        out = app.record_stripe_payment(owner, created["session_id"])
        self.assertEqual(out["kind"], "booking")
        self.assertEqual(out["receipt"]["cleared_cents"], 100000)
        self.assertEqual(out["receipt"]["split"]["V8"], 20000)
        self.assertEqual(out["receipt"]["split"]["V7"], 12000)
        self.assertEqual(sum(out["receipt"]["split"].values()), 100000)
        # The receipt is IN the core ledger, exactly like collect().
        self.assertEqual(len(app.core.receipts), 1)
        self.assertEqual(app.core.receipts[0]["receipt_hash"],
                         out["receipt"]["receipt_hash"])
        # Idempotent: confirming the same paid session twice records once.
        again = app.record_stripe_payment(owner, created["session_id"])
        self.assertEqual(again["receipt"]["receipt_hash"],
                         out["receipt"]["receipt_hash"])
        self.assertEqual(len(app.core.receipts), 1)

    def test_unpaid_session_is_refused_and_records_nothing(self):
        app, owner, atok, aid, bid = _completed_booking_app()
        fake = FakeStripe()
        app.stripe = StripeAdapter(secret_key="sk_test_x",
                                   http_post=fake.http_post,
                                   http_get=fake.http_get)
        created = app.create_stripe_checkout(owner, kind="booking", booking_id=bid)
        fake.sessions[created["session_id"]] = {
            "id": created["session_id"], "payment_status": "unpaid",
            "amount_total": 100000,
            "metadata": {"kind": "booking", "booking_id": bid}}
        with self.assertRaises(AgentError):
            app.record_stripe_payment(owner, created["session_id"])
        self.assertEqual(app.core.receipts, [])

    def test_wrong_amount_is_refused(self):
        app, owner, atok, aid, bid = _completed_booking_app()
        fake = FakeStripe()
        app.stripe = StripeAdapter(secret_key="sk_test_x",
                                   http_post=fake.http_post,
                                   http_get=fake.http_get)
        created = app.create_stripe_checkout(owner, kind="booking", booking_id=bid)
        fake.sessions[created["session_id"]] = paid_session(
            created["session_id"], 99999,
            {"kind": "booking", "booking_id": bid, "artist_id": aid})
        with self.assertRaises(AgentError):
            app.record_stripe_payment(owner, created["session_id"])
        self.assertEqual(app.core.receipts, [])

    def test_merch_payment_flows_through_clear_order_and_11vt(self):
        app = TalentAgentPlusComplete()
        app.create_owner("owner-pass-123")
        owner = app.login_owner("owner-pass-123")
        artist = app.add_artist(owner, "Test Artist", skills=["music"],
                                location="Peoria", tier="pro")
        aid = artist.artist_id
        prod = app.add_product(owner, aid, "Test Tee", "shirt", 2500, 10)
        order = app.order_merch(owner, aid, prod.product_id, 2)
        app.confirm_merch_order(owner, order.order_id)
        fake = FakeStripe()
        app.stripe = StripeAdapter(secret_key="sk_test_x",
                                   http_post=fake.http_post,
                                   http_get=fake.http_get)
        created = app.create_stripe_checkout(owner, kind="merch",
                                             order_id=order.order_id)
        self.assertEqual(created["amount_cents"], 5000)
        fake.sessions[created["session_id"]] = paid_session(
            created["session_id"], 5000,
            {"kind": "merch", "order_id": order.order_id, "artist_id": aid})
        out = app.record_stripe_payment(owner, created["session_id"])
        self.assertEqual(out["kind"], "merch")
        self.assertEqual(out["receipt"]["split"]["V8"], 1000)
        self.assertEqual(len(app.store.receipts), 1)
        self.assertEqual(app.store.orders[order.order_id].state, "CLEARED")

    def test_subscription_sets_tier_and_records_payment_not_11vt(self):
        app = TalentAgentPlusComplete()
        app.create_owner("owner-pass-123")
        owner = app.login_owner("owner-pass-123")
        artist = app.add_artist(owner, "Test Artist", skills=["music"],
                                location="Peoria", tier="try")
        aid = artist.artist_id
        fake = FakeStripe()
        app.stripe = StripeAdapter(secret_key="sk_test_x",
                                   http_post=fake.http_post,
                                   http_get=fake.http_get)
        created = app.create_stripe_checkout(owner, kind="subscription",
                                             artist_id=aid, tier="starter")
        self.assertEqual(created["amount_cents"], 1900)
        fake.sessions[created["session_id"]] = paid_session(
            created["session_id"], 1900,
            {"kind": "subscription", "artist_id": aid, "tier": "starter",
             "yearly": "false"})
        out = app.record_stripe_payment(owner, created["session_id"])
        self.assertEqual(out["kind"], "subscription")
        self.assertIsNone(out["receipt"])
        self.assertEqual(app.core.artists[aid].tier, "starter")
        # Subscription revenue is platform revenue, not artist cleared
        # money: no 11VT receipt is created for it.
        self.assertEqual(app.core.receipts, [])
        self.assertEqual(len(app.stripe_payments), 1)

    def test_checkout_refused_without_a_key(self):
        app, owner, atok, aid, bid = _completed_booking_app()
        app.stripe = StripeAdapter()  # no key
        self.assertEqual(app.stripe.mode, "not_connected")
        with self.assertRaises(AgentError) as ctx:
            app.create_stripe_checkout(owner, kind="booking", booking_id=bid)
        self.assertIn("not connected", str(ctx.exception).lower())
        self.assertEqual(app.core.receipts, [])

    def test_webhook_path_records_without_a_token(self):
        app, owner, atok, aid, bid = _completed_booking_app()
        session = paid_session("cs_test_webhook1", 100000,
                               {"kind": "booking", "booking_id": bid,
                                "artist_id": aid})
        out = app.record_stripe_webhook(session)
        self.assertEqual(out["kind"], "booking")
        self.assertEqual(len(app.core.receipts), 1)


if __name__ == "__main__":
    unittest.main()
