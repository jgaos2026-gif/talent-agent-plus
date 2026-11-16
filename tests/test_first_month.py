"""First-month half-off + no-free-trial tests — Talent Agent Plus.

John's rule (2026-11-16): "No more free trial 1st month half off."
The free trial is gone entirely; the first month on a monthly paid
tier is half off (Starter $9.50, Pro $24.50, Full Label $64.50,
then the full monthly price), charged through a Stripe coupon
("first_month_half_off", 50% off, once). Yearly prices are
unchanged. Fake Stripe only — no network, no real keys, no charges.
"""
import hashlib
import hmac
import importlib.util
import json
import os
import sys
import threading
import time
import unittest
import urllib.request
import urllib.error

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from talent_agent_plus import TalentAgent, first_month_price_cents  # noqa: E402
from tiers import tier_info, all_tiers  # noqa: E402
from stripe_adapter import StripeAdapter, StripeError  # noqa: E402


def load_isolated_server():
    spec = importlib.util.spec_from_file_location(
        "tap_server_first_month", os.path.join(HERE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tap_server_first_month"] = mod
    spec.loader.exec_module(mod)
    return mod


def call(base, path, body=None, token=None, headers=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    if headers:
        h.update(headers)
    req = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers=h, method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


class FakeStripe:
    """Stub Stripe API: coupons + canned sessions, no network."""

    def __init__(self):
        self.posts = []
        self.sessions = {}
        self.coupons = {}

    def http_post(self, path, fields):
        self.posts.append((path, dict(fields)))
        if path == "/coupons":
            if fields["id"] in self.coupons:
                # Stripe's real answer when the id already exists:
                # the adapter reuses the coupon via GET.
                raise StripeError("Stripe request failed (HTTP 400): "
                                  "resource_already_exists")
            coupon = {"id": fields["id"],
                      "percent_off": int(fields["percent_off"]),
                      "duration": fields["duration"]}
            self.coupons[fields["id"]] = coupon
            return dict(coupon)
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
        if path.startswith("/coupons/"):
            return dict(self.coupons[path.rsplit("/", 1)[-1]])
        sid = path.rsplit("/", 1)[-1]
        if sid in self.sessions:
            return dict(self.sessions[sid])
        raise AssertionError("no such session " + sid)


class TestFirstMonthPrices(unittest.TestCase):
    def test_first_month_prices_are_half_the_monthly_price(self):
        self.assertEqual(first_month_price_cents("try"), 0)
        self.assertEqual(first_month_price_cents("starter"), 950)
        self.assertEqual(first_month_price_cents("pro"), 2450)
        self.assertEqual(first_month_price_cents("full_label"), 6450)

    def test_tier_info_exposes_first_month(self):
        self.assertEqual(tier_info("starter")["first_month"], "$9.50")
        self.assertEqual(tier_info("starter")["first_month_cents"], 950)
        self.assertEqual(tier_info("pro")["first_month"], "$24.50")
        self.assertEqual(tier_info("full_label")["first_month"], "$64.50")
        self.assertEqual(tier_info("full_label")["first_month_cents"], 6450)
        self.assertEqual(tier_info("try")["first_month"], "FREE")
        # Yearly prices are unchanged.
        self.assertEqual(tier_info("starter")["yearly_cents"], 19000)
        self.assertEqual(tier_info("pro")["yearly_cents"], 49000)
        self.assertEqual(tier_info("full_label")["yearly_cents"], 129000)

    def test_core_has_no_trial_path_and_legacy_attribute_stays_empty(self):
        agent = TalentAgent()
        self.assertFalse(hasattr(agent, "claim_trial"))
        self.assertFalse(hasattr(agent, "trial_active"))
        self.assertFalse(hasattr(agent, "trial_status"))
        # LEGACY: combined.py (held) reads len(core.trial_claims);
        # it exists, is always empty, and is never written.
        self.assertEqual(agent.trial_claims, {})
        self.assertEqual(agent.effective_tier(
            agent.add_artist("Solo", tier="try").artist_id), "try")


class TestFirstMonthServer(unittest.TestCase):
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
        assert r.get("ok"), r
        _, r = call(cls.base, "/api/login-owner", {"password": "owner-pass-123"})
        cls.owner = r["token"]
        _, r = call(cls.base, "/api/public/signup",
                    {"name": "First Month", "email": "first-month@example.com",
                     "password": "artist-pass-123"})
        assert r.get("artist_id"), r
        cls.artist_id = r["artist_id"]
        cls.artist_token = r["token"]
        # Mocked Stripe (fake sk_test_ key, no network).
        cls.fake = FakeStripe()
        cls.mod.APP.stripe = StripeAdapter(
            secret_key="sk_test_x", http_post=cls.fake.http_post,
            http_get=cls.fake.http_get)

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_facts_have_first_month_and_no_trial(self):
        facts = self.mod._ava_chat_facts()
        self.assertIn("first_month", facts)
        self.assertNotIn("trial", facts)
        text = facts["first_month"]
        self.assertIn("no free trial", text.lower())
        for price in ("$9.50", "$19.00", "$24.50", "$49.00",
                      "$64.50", "$129.00"):
            self.assertIn(price, text)
        self.assertIn("Yearly prices are unchanged", text)
        self.assertNotIn("7 days", text)

    def test_trial_endpoints_are_404(self):
        for path in ("/api/public/trial/claim", "/api/trial/claim"):
            s, r = call(self.base, path, {"email": "x@example.com"})
            self.assertEqual(s, 404, (path, r))

    def test_outbox_trial_claim_is_unknown(self):
        import outbox as outbox_mod
        p = outbox_mod.classify("trial.claim")
        self.assertFalse(p["auto_retry"])
        self.assertNotIn("trial.claim", outbox_mod.KINDS)

    def test_monthly_checkout_carries_coupon_and_first_month_amount(self):
        s, created = call(self.base, "/api/public/checkout",
                          {"kind": "subscription", "artist_id": self.artist_id,
                           "tier": "starter"})
        self.assertEqual(s, 200, created)
        self.assertEqual(created["amount_cents"], 950)
        self.assertTrue(created["first_month"])
        self.assertEqual(created["first_month_cents"], 950)
        self.assertEqual(created["coupon_id"], "first_month_half_off")
        sess = self.fake.sessions[created["session_id"]]
        self.assertEqual(sess["discounts"], [{"coupon": "first_month_half_off"}])
        self.assertEqual(sess["metadata"]["first_month"], "true")
        self.assertEqual(sess["metadata"]["first_month_cents"], "950")
        self.assertEqual(sess["metadata"]["yearly"], "false")
        self.assertEqual(sess["amount_total"], 950)
        # The pending checkout records the amount Stripe will charge.
        pending = self.mod.APP._pending_checkouts[created["session_id"]]
        self.assertEqual(pending["amount_cents"], 950)
        # Only one coupon was created for the whole suite run so far.
        self.assertEqual(len(self.fake.coupons), 1)

    def test_signed_in_monthly_checkout_same_first_month_path(self):
        s, created = call(self.base, "/api/stripe/checkout",
                          {"kind": "subscription", "artist_id": self.artist_id,
                           "tier": "full_label"}, self.artist_token)
        self.assertEqual(s, 200, created)
        self.assertEqual(created["amount_cents"], 6450)
        self.assertTrue(created["first_month"])
        self.assertEqual(created["coupon_id"], "first_month_half_off")

    def test_yearly_checkout_has_no_coupon(self):
        s, created = call(self.base, "/api/public/checkout",
                          {"kind": "subscription", "artist_id": self.artist_id,
                           "tier": "starter", "yearly": True})
        self.assertEqual(s, 200, created)
        self.assertEqual(created["amount_cents"], 19000)
        self.assertNotIn("first_month", created)
        sess = self.fake.sessions[created["session_id"]]
        self.assertNotIn("discounts", sess)
        self.assertNotIn("first_month", sess["metadata"])

    def test_confirm_bridge_records_half_first_payment_and_sets_tier(self):
        s, created = call(self.base, "/api/public/checkout",
                          {"kind": "subscription", "artist_id": self.artist_id,
                           "tier": "pro"})
        self.assertEqual(s, 200, created)
        sid = created["session_id"]
        self.fake.sessions[sid]["payment_status"] = "paid"
        before = len(self.mod.APP.stripe_payments)
        s, out = call(self.base, "/api/stripe/confirm",
                      {"session_id": sid}, self.artist_token)
        self.assertEqual(s, 200, out)
        self.assertEqual(out["kind"], "subscription")
        self.assertEqual(out["tier"], "pro")
        self.assertEqual(out["amount_cents"], 2450)
        self.assertTrue(out["first_month"])
        self.assertEqual(out["stage"], "subscription")
        self.assertIn("first month half off", out["note"].lower())
        self.assertEqual(self.mod.APP.core.artists[self.artist_id].tier, "pro")
        self.assertEqual(len(self.mod.APP.stripe_payments), before + 1)
        # Confirming again records once (bridge idempotency).
        s, again = call(self.base, "/api/stripe/confirm",
                        {"session_id": sid}, self.artist_token)
        self.assertEqual(s, 200, again)
        self.assertEqual(len(self.mod.APP.stripe_payments), before + 1)

    def test_webhook_bridge_records_half_first_payment(self):
        s, created = call(self.base, "/api/public/checkout",
                          {"kind": "subscription", "artist_id": self.artist_id,
                           "tier": "starter"})
        self.assertEqual(s, 200, created)
        sid = created["session_id"]
        session = dict(self.fake.sessions[sid])
        session["payment_status"] = "paid"
        # Sign the webhook the way Stripe does (HMAC, shared secret).
        secret = "whsec_test_first_month"
        self.mod.APP.stripe._webhook_secret = secret
        event = {"type": "checkout.session.completed",
                 "data": {"object": session}}
        raw = json.dumps(event).encode()
        ts = int(time.time())
        sig = hmac.new(secret.encode(), b"%d.%s" % (ts, raw),
                       hashlib.sha256).hexdigest()
        req = urllib.request.Request(
            self.base + "/api/stripe/webhook", data=raw, method="POST",
            headers={"Content-Type": "application/json",
                     "Stripe-Signature": "t=%d,v1=%s" % (ts, sig)})
        try:
            with urllib.request.urlopen(req, timeout=10) as r:
                status, out = r.status, json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            status, out = e.code, json.loads(e.read().decode())
        self.assertEqual(status, 200, out)
        self.assertEqual(out["kind"], "subscription")
        self.assertEqual(out["amount_cents"], 950)
        self.assertTrue(out["first_month"])
        self.assertEqual(self.mod.APP.core.artists[self.artist_id].tier,
                         "starter")

    def test_unpaid_first_month_session_is_not_recorded(self):
        s, created = call(self.base, "/api/public/checkout",
                          {"kind": "subscription", "artist_id": self.artist_id,
                           "tier": "starter"})
        self.assertEqual(s, 200, created)
        s, err = call(self.base, "/api/stripe/confirm",
                      {"session_id": created["session_id"]}, self.artist_token)
        self.assertEqual(s, 400)
        self.assertIn("not paid", err["error"].lower())

    def test_migration_003_drops_the_trial_objects(self):
        path = os.path.join(HERE, "supabase", "migrations",
                            "003_remove_trial.sql")
        sql = open(path).read()
        self.assertIn("drop table if exists tap.trials", sql)
        self.assertIn("drop function if exists tap.claim_trial(text, uuid)", sql)
        self.assertIn("drop function if exists public.tap_claim_trial(text, uuid)", sql)
        self.assertIn("not applied", sql.lower())


if __name__ == "__main__":
    unittest.main()
