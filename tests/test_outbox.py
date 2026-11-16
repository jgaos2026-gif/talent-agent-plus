"""Offline outbox tests — Talent Agent Plus (v1.1).

Covers the queue-while-offline / sync-on-reconnect / no-double-apply
contract at both levels: the pure outbox module, and the real server
in a thread (fake sk_test_ values in test env only, mocked Stripe,
no network, no real charges).

What is asserted here — and what is NOT:
- Replaying an idempotency key returns the original result and
  applies nothing twice (booking offer, merch order,
  Stripe confirm with a mocked adapter).
- A queued booking / merch order syncs once; the same batch replayed
  syncs nothing new (idempotent_replay).
- Clearing money queued offline (booking.collect) is NEVER
  auto-applied: it goes to needs-review and no receipt is created.
- A Stripe checkout queued offline fails closed while Stripe is not
  connected (failed, kept in the queue — never claimed as paid).
- A payment attempt offline is classified pending-not-paid.
- The policy endpoint states the honest boundary.
- Stale marking carries a timestamp and never pretends to be fresh.
NOT covered here (browser-only, needs a live browser): the
localStorage queue in frontend/outbox.js, the service-worker cache,
and the on-screen PENDING list. Those are code-reviewed, not
pytest-proven — the report says so plainly. Double-confirm of one
paid session recording once is already proven in
tests/test_stripe_adapter.py (TestRecordStripePayment).
"""
import importlib.util
import json
import os
import sys
import threading
import unittest
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
import outbox as outbox_mod  # noqa: E402
from outbox import Outbox, classify, new_idempotency_key, stale_mark  # noqa: E402
from stripe_adapter import StripeAdapter, StripeError  # noqa: E402


def load_isolated_server():
    """Load server.py a second time under an isolated module name, so
    this file's owner setup cannot disturb tests/test_server.py
    (which asserts its own setup-owner succeeds on the shared
    module) — the same pattern tests/test_public_owner.py uses."""
    spec = importlib.util.spec_from_file_location(
        "tap_server_outbox", os.path.join(HERE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tap_server_outbox"] = mod
    spec.loader.exec_module(mod)
    return mod


def call(base, path, body=None, token=None, headers=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    if headers:
        h.update(headers)
    req = urllib.request.Request(base + path,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers=h,
                                 method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


class FakeStripe:
    """Stub Stripe API: canned sessions only, no network."""

    def __init__(self):
        self.posts = []
        self.sessions = {}

    def http_post(self, path, fields):
        self.posts.append((path, dict(fields)))
        if path == "/coupons":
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
        raise AssertionError("unexpected Stripe POST " + path)

    def http_get(self, path):
        sid = path.rsplit("/", 1)[-1]
        if sid in self.sessions:
            return dict(self.sessions[sid])
        raise StripeError("no such session")


def paid_session(sid, amount, metadata):
    return {"id": sid, "payment_status": "paid", "amount_total": amount,
            "metadata": dict(metadata)}


class TestOutboxModule(unittest.TestCase):
    def test_keys_are_unique(self):
        keys = {new_idempotency_key() for _ in range(50)}
        self.assertEqual(len(keys), 50)

    def test_classify_money_kinds_are_never_auto_retried(self):
        for kind in ("booking.collect", "merch.clear", "booking.pay-cut"):
            p = classify(kind)
            self.assertFalse(p["auto_retry"], kind)
            self.assertTrue(p["is_payment"], kind)
            self.assertIn("review_reason", p)

    def test_classify_payment_checkout_is_pending_not_paid(self):
        p = classify("stripe.checkout")
        self.assertTrue(p["is_payment"])
        self.assertIn("never paid", p["note"])

    def test_classify_safe_kinds_are_auto_retry(self):
        for kind in ("signup", "booking.offer",
                     "merch.order", "discover.connect", "task.add"):
            self.assertTrue(classify(kind)["auto_retry"], kind)

    def test_trial_claim_is_unknown_never_auto_applied(self):
        # The free trial was removed 2026-11-16: "trial.claim" is
        # no longer a known outbox kind — it goes to owner review,
        # never auto-applied.
        p = classify("trial.claim")
        self.assertFalse(p["auto_retry"])
        self.assertIn("Unknown action kind", p["review_reason"])

    def test_classify_unknown_kind_is_never_auto_applied(self):
        p = classify("something.made.up")
        self.assertFalse(p["auto_retry"])
        self.assertIn("owner must decide", p["review_reason"])

    def test_enqueue_dedups_by_key(self):
        box = Outbox()
        item, created = box.enqueue({"idempotency_key": "k1", "kind": "booking.offer",
                                     "path": "/api/bookings/offer", "body": {}})
        self.assertTrue(created)
        same, created2 = box.enqueue({"idempotency_key": "k1", "kind": "booking.offer",
                                      "path": "/api/bookings/offer", "body": {}})
        self.assertFalse(created2)
        self.assertIs(item, same)
        self.assertEqual(len(box.pending()), 1)

    def test_synced_items_leave_the_pending_queue(self):
        box = Outbox()
        box.enqueue({"idempotency_key": "k1", "kind": "booking.offer", "body": {}})
        box.enqueue({"idempotency_key": "k2", "kind": "booking.offer", "body": {}})
        box.mark_synced("k1", {"booking_id": "booking-0001"})
        self.assertEqual([i["idempotency_key"] for i in box.pending()], ["k2"])

    def test_needs_review_keeps_the_item_visible(self):
        box = Outbox()
        box.enqueue({"idempotency_key": "k9", "kind": "booking.collect", "body": {}})
        box.mark_needs_review("k9", "check the receipt first")
        item = box.get("k9")
        self.assertEqual(item["status"], "needs-review")
        self.assertEqual(len(box.pending()), 1)  # kept, not dropped

    def test_public_list_never_shows_bodies(self):
        box = Outbox()
        box.enqueue({"idempotency_key": "k1", "kind": "signup",
                     "body": {"password": "super-secret-123"}})
        listed = json.dumps(box.public_list())
        self.assertNotIn("super-secret-123", listed)

    def test_stale_mark_is_timestamped_and_flagged(self):
        marked = stale_mark({"tiers": 4}, cached_at="2026-11-16T08:00:00Z")
        self.assertTrue(marked["stale"])
        self.assertEqual(marked["cached_at"], "2026-11-16T08:00:00Z")


class TestOutboxServer(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_isolated_server()
        cls.srv = cls.mod.ThreadingHTTPServer(("127.0.0.1", 0), cls.mod.Handler)
        cls.port = cls.srv.server_address[1]
        cls.base = "http://127.0.0.1:%d" % cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        os.environ["TAP_OWNER_SETUP_TOKEN"] = "test-only-bootstrap-token"
        _, r = call(cls.base, "/api/setup-owner", {"password": "owner-pass-123",
                                                   "setup_token": "test-only-bootstrap-token"})
        assert r.get("ok")
        _, r = call(cls.base, "/api/login-owner", {"password": "owner-pass-123"})
        cls.owner = r["token"]
        # One artist + opportunity + product, shared by the sync tests.
        s, artist = call(cls.base, "/api/artists",
                         {"name": "Outbox Artist", "skills": ["music"],
                          "location": "Peoria", "tier": "pro"}, cls.owner)
        assert s == 200, artist
        cls.aid = artist["artist_id"]
        s, opp = call(cls.base, "/api/opportunities",
                      {"title": "Outbox Gig", "kind": "gig", "skills": ["music"],
                       "location": "Peoria", "date": "2026-11-20",
                       "pay_cents": 100000}, cls.owner)
        assert s == 200, opp
        cls.opp = opp["opp_id"]
        s, prod = call(cls.base, "/api/shop/products",
                       {"artist_id": cls.aid, "name": "Outbox Tee",
                        "kind": "shirt", "price_cents": 2500, "stock": 10},
                       cls.owner)
        assert s == 200, prod
        cls.product = prod["product_id"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_policy_states_the_honest_boundary(self):
        s, policy = call(self.base, "/api/outbox/policy")
        self.assertEqual(s, 200)
        self.assertIn("first-ever visit", policy["boundary"])
        self.assertIn("never claimed as", policy["boundary"])
        self.assertFalse(policy["kinds"]["booking.collect"]["auto_retry"])
        self.assertTrue(policy["kinds"]["stripe.checkout"]["is_payment"])
        self.assertTrue(policy["kinds"]["booking.offer"]["auto_retry"])

    def test_same_idempotency_key_offers_one_booking(self):
        key = new_idempotency_key()
        body = {"artist_id": self.aid, "opp_id": self.opp}
        s, b1 = call(self.base, "/api/bookings/offer", body, self.owner,
                     headers={"Idempotency-Key": key})
        self.assertEqual(s, 200, b1)
        s, b2 = call(self.base, "/api/bookings/offer", body, self.owner,
                     headers={"Idempotency-Key": key})
        self.assertEqual(s, 200, b2)
        self.assertEqual(b1["booking_id"], b2["booking_id"])
        self.assertTrue(b2.get("idempotent_replay"))

    def test_sync_replays_a_queued_booking_once(self):
        key = new_idempotency_key()
        items = [{"idempotency_key": key, "kind": "booking.offer",
                  "path": "/api/bookings/offer",
                  "body": {"artist_id": self.aid, "opp_id": self.opp}}]
        # A second opportunity is needed: the shared opp is already
        # booked by the previous test (double-booking is refused).
        s, opp = call(self.base, "/api/opportunities",
                      {"title": "Outbox Gig 2", "kind": "gig", "skills": ["music"],
                       "location": "Peoria", "date": "2026-11-21",
                       "pay_cents": 50000}, self.owner)
        self.assertEqual(s, 200, opp)
        items[0]["body"]["opp_id"] = opp["opp_id"]
        s, r1 = call(self.base, "/api/outbox/sync", {"items": items}, self.owner)
        self.assertEqual(s, 200, r1)
        self.assertEqual(r1["results"][0]["status"], "synced")
        bid = r1["results"][0]["result"]["booking_id"]
        s, r2 = call(self.base, "/api/outbox/sync", {"items": items}, self.owner)
        self.assertEqual(r2["results"][0]["status"], "synced")
        self.assertTrue(r2["results"][0]["idempotent_replay"])
        self.assertEqual(r2["results"][0]["result"]["booking_id"], bid)

    def test_sync_replays_a_queued_merch_order_once(self):
        key = new_idempotency_key()
        items = [{"idempotency_key": key, "kind": "merch.order",
                  "path": "/api/shop/order",
                  "body": {"artist_id": self.aid, "product_id": self.product,
                           "qty": 1}}]
        s, r1 = call(self.base, "/api/outbox/sync", {"items": items}, self.owner)
        self.assertEqual(s, 200, r1)
        self.assertEqual(r1["results"][0]["status"], "synced")
        oid = r1["results"][0]["result"]["order_id"]
        s, r2 = call(self.base, "/api/outbox/sync", {"items": items}, self.owner)
        self.assertTrue(r2["results"][0]["idempotent_replay"])
        self.assertEqual(r2["results"][0]["result"]["order_id"], oid)
        # Stock was decremented once, not per delivery.
        s, shop = call(self.base, "/api/shop/" + self.aid, None, self.owner)
        prod = [p for p in shop if p["product_id"] == self.product][0]
        self.assertEqual(prod["stock"], 9)

    def test_sync_trial_claim_goes_to_review_not_to_the_engine(self):
        # The free trial was removed 2026-11-16: a queued
        # "trial.claim" is an unknown kind now — needs-review, never
        # applied, and no trial exists to claim.
        key = new_idempotency_key()
        items = [{"idempotency_key": key, "kind": "trial.claim",
                  "path": "/api/public/trial/claim",
                  "body": {"email": "trial-outbox@example.com"}}]
        s, r1 = call(self.base, "/api/outbox/sync", {"items": items})
        self.assertEqual(s, 200, r1)
        self.assertEqual(r1["results"][0]["status"], "needs-review")

    def test_collect_queued_offline_is_never_auto_applied(self):
        # Book, approve, confirm, complete — then queue the collect.
        s, opp = call(self.base, "/api/opportunities",
                      {"title": "Outbox Gig 3", "kind": "gig", "skills": ["music"],
                       "location": "Peoria", "date": "2026-11-22",
                       "pay_cents": 100000}, self.owner)
        self.assertEqual(s, 200, opp)
        s, bk = call(self.base, "/api/bookings/offer",
                     {"artist_id": self.aid, "opp_id": opp["opp_id"]}, self.owner)
        bid = bk["booking_id"]
        call(self.base, "/api/artists/%s/password" % self.aid,
             {"password": "artist-pass-123"}, self.owner)
        s, art = call(self.base, "/api/login-artist",
                      {"artist_id": self.aid, "password": "artist-pass-123"})
        atok = art["token"]
        call(self.base, "/api/bookings/approve", {"booking_id": bid}, atok)
        call(self.base, "/api/bookings/confirm", {"booking_id": bid}, self.owner)
        call(self.base, "/api/bookings/complete", {"booking_id": bid}, self.owner)
        s, before = call(self.base, "/api/owner/overview", None, self.owner)
        s, r = call(self.base, "/api/outbox/sync", {"items": [
            {"idempotency_key": new_idempotency_key(), "kind": "booking.collect",
             "path": "/api/bookings/collect",
             "body": {"booking_id": bid, "cleared_cents": 100000,
                      "stage": "gig-pay-cleared"}}]}, self.owner)
        self.assertEqual(r["results"][0]["status"], "needs-review")
        s, after = call(self.base, "/api/owner/overview", None, self.owner)
        self.assertEqual(after["receipts"], before["receipts"])  # nothing collected

    def test_checkout_queued_offline_fails_closed_without_stripe(self):
        # No Stripe key in this server: creating a session must fail,
        # stay queued, and never be claimed as paid.
        s, r = call(self.base, "/api/outbox/sync", {"items": [
            {"idempotency_key": new_idempotency_key(), "kind": "stripe.checkout",
             "path": "/api/stripe/checkout",
             "body": {"checkout_kind": "subscription", "artist_id": self.aid,
                      "tier": "starter", "yearly": False}}]}, self.owner)
        self.assertEqual(s, 200, r)
        self.assertEqual(r["results"][0]["status"], "failed")
        self.assertIn("not connected", r["results"][0]["error"].lower())

    def test_stripe_confirm_replay_records_once_with_mocked_stripe(self):
        # Mocked Stripe only (fake sk_test_ key, no network). The
        # server's adapter is restored afterwards so other suites
        # see the untouched app.
        app = self.mod.APP
        old_adapter = app.stripe
        fake = FakeStripe()
        app.stripe = StripeAdapter(secret_key="sk_test_x",
                                   http_post=fake.http_post,
                                   http_get=fake.http_get)
        try:
            s, opp = call(self.base, "/api/opportunities",
                          {"title": "Outbox Gig 4", "kind": "gig",
                           "skills": ["music"], "location": "Peoria",
                           "date": "2026-11-23", "pay_cents": 100000},
                          self.owner)
            s, bk = call(self.base, "/api/bookings/offer",
                         {"artist_id": self.aid, "opp_id": opp["opp_id"]},
                         self.owner)
            bid = bk["booking_id"]
            # A booking can only be paid once COMPLETED.
            call(self.base, "/api/artists/%s/password" % self.aid,
                 {"password": "artist-pass-123"}, self.owner)
            s, art = call(self.base, "/api/login-artist",
                          {"artist_id": self.aid, "password": "artist-pass-123"})
            atok = art["token"]
            call(self.base, "/api/bookings/approve", {"booking_id": bid}, atok)
            call(self.base, "/api/bookings/confirm", {"booking_id": bid}, self.owner)
            call(self.base, "/api/bookings/complete", {"booking_id": bid}, self.owner)
            s, created = call(self.base, "/api/stripe/checkout",
                              {"kind": "booking", "booking_id": bid}, self.owner)
            self.assertEqual(s, 200, created)
            sid = created["session_id"]
            fake.sessions[sid] = paid_session(
                sid, 100000, {"kind": "booking", "booking_id": bid,
                              "artist_id": self.aid})
            key = new_idempotency_key()
            s, c1 = call(self.base, "/api/stripe/confirm",
                         {"session_id": sid}, self.owner,
                         headers={"Idempotency-Key": key})
            self.assertEqual(s, 200, c1)
            self.assertEqual(c1["kind"], "booking")
            # Same key again — direct or via sync — replays, records once.
            s, c2 = call(self.base, "/api/stripe/confirm",
                         {"session_id": sid}, self.owner,
                         headers={"Idempotency-Key": key})
            self.assertTrue(c2.get("idempotent_replay"))
            s, r = call(self.base, "/api/outbox/sync", {"items": [
                {"idempotency_key": key, "kind": "stripe.confirm",
                 "path": "/api/stripe/confirm",
                 "body": {"session_id": sid}}]}, self.owner)
            self.assertEqual(r["results"][0]["status"], "synced")
            self.assertTrue(r["results"][0]["idempotent_replay"])
            s, over = call(self.base, "/api/owner/overview", None, self.owner)
            self.assertEqual(over["stripe_payments_recorded"], 1)
        finally:
            app.stripe = old_adapter

    def test_sync_signup_without_a_session_syncs(self):
        key = new_idempotency_key()
        s, r = call(self.base, "/api/outbox/sync", {"items": [
            {"idempotency_key": key, "kind": "signup",
             "path": "/api/public/signup",
             "body": {"name": "Outbox Singer", "email": "singer-outbox@example.com",
                      "password": "singer-pass-123"}}]})
        self.assertEqual(s, 200, r)
        self.assertEqual(r["results"][0]["status"], "synced")
        self.assertTrue(r["results"][0]["result"]["artist_id"].startswith("artist-"))

    def test_sync_unknown_kind_goes_to_review_not_to_the_engine(self):
        s, r = call(self.base, "/api/outbox/sync", {"items": [
            {"idempotency_key": new_idempotency_key(), "kind": "do.anything",
             "path": "/api/bookings/offer", "body": {}}]}, self.owner)
        self.assertEqual(r["results"][0]["status"], "needs-review")


if __name__ == "__main__":
    unittest.main()
