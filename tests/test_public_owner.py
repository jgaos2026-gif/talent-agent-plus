"""Public / owner-split server tests — stdlib only.

Loads server.py a second time under an isolated module name so this
file's owner setup cannot disturb tests/test_server.py (which asserts
its own setup-owner succeeds on the shared module). Starts the real
server in a thread on an ephemeral port. Stripe is mocked with a fake
adapter injected into the isolated app; no network, no real keys.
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


def load_isolated_server():
    spec = importlib.util.spec_from_file_location(
        "tap_server_isolated", os.path.join(HERE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tap_server_isolated"] = mod
    spec.loader.exec_module(mod)
    return mod


def call(base, path, body=None, token=None, raw_headers=None):
    headers = {"Content-Type": "application/json"}
    if token:
        headers["Authorization"] = "Bearer " + token
    if raw_headers:
        headers.update(raw_headers)
    req = urllib.request.Request(
        base + path,
        data=json.dumps(body).encode() if body is not None else None,
        headers=headers, method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = r.read()
            try:
                return r.status, json.loads(data.decode())
            except ValueError:
                return r.status, data.decode()
    except urllib.error.HTTPError as e:
        data = e.read()
        try:
            return e.code, json.loads(data.decode())
        except ValueError:
            return e.code, data.decode()


class FakeStripeAdapter:
    """Stand-in for StripeAdapter: no key, or paid sessions on demand."""

    # Session ids must never repeat within one process: the app records
    # paid sessions idempotently on the session id, so a fresh fake
    # re-issuing cs_test_0001 would replay an earlier test's record.
    _next_sid = [0]

    def __init__(self, mode="not_connected"):
        self.mode = mode
        self.configured = mode != "not_connected"
        self.sessions = {}
        self._webhook_secret = None

    def status(self):
        return {"stripe": self.mode, "configured": self.configured,
                "publishable_key_configured": False,
                "webhook_configured": False}

    def create_coupon(self, coupon_id="first_month_half_off", percent_off=50):
        from talent_agent_plus import AgentError
        if not self.configured:
            raise AgentError("Stripe is not connected — set STRIPE_SECRET_KEY")
        self.coupons = getattr(self, "coupons", {})
        if coupon_id in self.coupons:
            return dict(self.coupons[coupon_id])
        coupon = {"id": coupon_id, "percent_off": percent_off, "duration": "once"}
        self.coupons[coupon_id] = coupon
        return dict(coupon)

    def create_checkout_session(self, **kw):
        from talent_agent_plus import AgentError
        if not self.configured:
            raise AgentError("Stripe is not connected — set STRIPE_SECRET_KEY")
        FakeStripeAdapter._next_sid[0] += 1
        sid = "cs_test_%04d" % FakeStripeAdapter._next_sid[0]
        session = {"id": sid, "url": "https://checkout.stripe.test/pay/" + sid,
                   "payment_status": "unpaid",
                   "amount_total": kw["amount_cents"],
                   "metadata": dict(kw.get("metadata") or {})}
        if kw.get("coupon_id"):
            session["discounts"] = [{"coupon": kw["coupon_id"]}]
        self.sessions[sid] = session
        return dict(session)

    def retrieve_checkout_session(self, session_id):
        return dict(self.sessions[session_id])

    @staticmethod
    def session_paid(session):
        return isinstance(session, dict) and session.get("payment_status") == "paid"


class TestPublicOwnerSplit(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        cls.mod = load_isolated_server()
        cls.srv = cls.mod.ThreadingHTTPServer(("127.0.0.1", 0), cls.mod.Handler)
        cls.port = cls.srv.server_address[1]
        cls.base = "http://127.0.0.1:%d" % cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()
        os.environ["TAP_OWNER_SETUP_TOKEN"] = "test-only-bootstrap-token"
        _, r = call(cls.base, "/api/setup-owner", {"password": "owner-test-pass-123",
                                                   "setup_token": "test-only-bootstrap-token"})
        assert r.get("ok"), r
        _, r = call(cls.base, "/api/login-owner", {"password": "owner-test-pass-123"})
        cls.owner = r["token"]
        # One artist, signed up through the public flow.
        _, r = call(cls.base, "/api/public/signup",
                    {"name": "Public Artist", "email": "public@example.com",
                     "password": "artist-pass-123"})
        assert r.get("artist_id"), r
        cls.artist_id = r["artist_id"]
        cls.artist_token = r["token"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_public_home_is_a_sales_page_with_no_owner_login(self):
        s, body = call(self.base, "/")
        self.assertEqual(s, 200)
        self.assertIn("Your talent. Your bookings. Your money", body)
        for price in ("$19", "$190", "$49", "$490", "$129", "$1,290"):
            self.assertIn(price, body)
        self.assertIn("First month half off", body)
        self.assertIn("$9.50", body)
        self.assertNotIn("7-day", body)
        self.assertIn("30% off", body)
        self.assertIn("Create your account", body)
        # No owner login anywhere on the public page…
        self.assertNotIn("Sign in as owner", body)
        self.assertNotIn("owner password", body.lower())
        self.assertNotIn("Set owner password", body)
        # …and no link to the hidden owner route.
        self.assertNotIn(self.mod.OWNER_PORTAL_PATH, body)
        self.assertNotIn("owner-access", body)
        self.assertNotIn("owner.html", body)

    def test_hidden_owner_route_serves_the_working_app(self):
        s, body = call(self.base, self.mod.OWNER_PORTAL_PATH)
        self.assertEqual(s, 200)
        self.assertIn("Sign in as owner", body)
        self.assertIn("Proof of BCT", body)
        self.assertIn("Stripe checkout", body)

    def test_direct_owner_html_guess_is_404(self):
        s, _ = call(self.base, "/frontend/owner.html")
        self.assertEqual(s, 404)

    def test_health_reports_stripe_status_and_no_key_material(self):
        s, health = call(self.base, "/api/health")
        self.assertEqual(s, 200)
        self.assertEqual(health["stripe"], "not_connected")
        self.assertFalse(health["stripe_configured"])
        self.assertNotIn("sk_", json.dumps(health))

    def test_public_tiers_need_no_token_and_carry_real_prices(self):
        s, tiers = call(self.base, "/api/public/tiers")
        self.assertEqual(s, 200)
        by_name = {t["name"]: t for t in tiers}
        self.assertEqual(by_name["Try"]["monthly"], "FREE")
        self.assertEqual(by_name["Starter"]["monthly"], "$19.00")
        self.assertEqual(by_name["Starter"]["yearly"], "$190.00")
        self.assertEqual(by_name["Pro"]["monthly"], "$49.00")
        self.assertEqual(by_name["Full Label"]["monthly"], "$129.00")
        self.assertEqual(by_name["Full Label"]["yearly"], "$1,290.00")

    def test_public_signup_rules(self):
        # Duplicate email refused.
        s, err = call(self.base, "/api/public/signup",
                      {"name": "Again", "email": "public@example.com",
                       "password": "artist-pass-123"})
        self.assertEqual(s, 400)
        # Bad email / short password refused.
        s, _ = call(self.base, "/api/public/signup",
                    {"name": "X", "email": "not-an-email",
                     "password": "artist-pass-123"})
        self.assertEqual(s, 400)
        s, _ = call(self.base, "/api/public/signup",
                    {"name": "X", "email": "new@example.com",
                     "password": "short"})
        self.assertEqual(s, 400)

    def test_trial_endpoints_are_gone(self):
        # The free trial was removed 2026-11-16: both trial routes
        # are unknown routes (404), not disabled endpoints.
        for path in ("/api/public/trial/claim", "/api/trial/claim"):
            s, r = call(self.base, path, {"email": "trialer@example.com"})
            self.assertEqual(s, 404, (path, r))

    def test_public_tiers_carry_first_month_prices(self):
        s, tiers = call(self.base, "/api/public/tiers")
        self.assertEqual(s, 200)
        by_name = {t["name"]: t for t in tiers}
        self.assertEqual(by_name["Starter"]["first_month"], "$9.50")
        self.assertEqual(by_name["Starter"]["first_month_cents"], 950)
        self.assertEqual(by_name["Pro"]["first_month"], "$24.50")
        self.assertEqual(by_name["Pro"]["first_month_cents"], 2450)
        self.assertEqual(by_name["Full Label"]["first_month"], "$64.50")
        self.assertEqual(by_name["Full Label"]["first_month_cents"], 6450)
        self.assertEqual(by_name["Try"]["first_month"], "FREE")

    def test_stripe_endpoints_fail_gracefully_with_no_key(self):
        s, err = call(self.base, "/api/public/checkout",
                      {"kind": "subscription", "artist_id": self.artist_id,
                       "tier": "starter"})
        self.assertEqual(s, 400)
        self.assertIn("not connected", err["error"].lower())
        s, err = call(self.base, "/api/stripe/checkout",
                      {"kind": "subscription", "artist_id": self.artist_id,
                       "tier": "starter"}, self.owner)
        self.assertEqual(s, 400)
        self.assertIn("not connected", err["error"].lower())

    def test_webhook_refused_without_a_secret(self):
        s, err = call(self.base, "/api/stripe/webhook",
                      {"type": "checkout.session.completed"})
        self.assertEqual(s, 400)
        self.assertIn("webhook secret", err["error"].lower())

    def test_owner_endpoints_require_the_owner(self):
        s, _ = call(self.base, "/api/owner/overview")
        self.assertEqual(s, 400)
        s, _ = call(self.base, "/api/owner/overview", token=self.artist_token)
        self.assertEqual(s, 400)
        s, out = call(self.base, "/api/owner/overview", token=self.owner)
        self.assertEqual(s, 200)
        self.assertEqual(out["stripe"]["stripe"], "not_connected")
        self.assertIn("artists", out)
        s, _ = call(self.base, "/api/owner/bct-proof", token=self.artist_token)
        self.assertEqual(s, 400)
        s, proof = call(self.base, "/api/owner/bct-proof", token=self.owner)
        self.assertEqual(s, 200)
        self.assertIn("reflex_probe", proof)

    def test_app_entry_needs_a_session(self):
        s, _ = call(self.base, "/api/app-entry")
        self.assertEqual(s, 400)
        s, entry = call(self.base, "/api/app-entry", token=self.artist_token)
        self.assertEqual(s, 200)
        self.assertEqual(entry["entry"], self.mod.OWNER_PORTAL_PATH)

    def test_public_subscription_checkout_and_confirm_with_mocked_stripe(self):
        app = self.mod.APP
        fake = FakeStripeAdapter(mode="test")
        app.stripe = fake
        try:
            s, created = call(self.base, "/api/public/checkout",
                              {"kind": "subscription",
                               "artist_id": self.artist_id, "tier": "pro"})
            self.assertEqual(s, 200, created)
            # Monthly = first month half off: $24.50, coupon applied.
            self.assertEqual(created["amount_cents"], 2450)
            self.assertTrue(created["first_month"])
            self.assertEqual(created["first_month_cents"], 2450)
            self.assertEqual(created["coupon_id"], "first_month_half_off")
            self.assertEqual(created["mode"], "test")
            self.assertIn("checkout.stripe.test", created["checkout_url"])
            sess = fake.sessions[created["session_id"]]
            self.assertEqual(sess["metadata"]["first_month"], "true")
            self.assertEqual(sess["metadata"]["first_month_cents"], "2450")
            self.assertEqual(sess["discounts"], [{"coupon": "first_month_half_off"}])
            # Mark it paid in the fake, then confirm as the artist.
            sid = created["session_id"]
            fake.sessions[sid]["payment_status"] = "paid"
            s, out = call(self.base, "/api/stripe/confirm",
                          {"session_id": sid}, self.artist_token)
            self.assertEqual(s, 200, out)
            self.assertEqual(out["kind"], "subscription")
            self.assertEqual(out["tier"], "pro")
            self.assertEqual(out["amount_cents"], 2450)
            self.assertTrue(out["first_month"])
            self.assertIn("first month half off", out["note"].lower())
            # The artist's tier actually changed.
            self.assertEqual(app.core.artists[self.artist_id].tier, "pro")
            # Health now reports test mode.
            s, health = call(self.base, "/api/health")
            self.assertEqual(health["stripe"], "test")
            # Confirming the same session again records it once.
            s, again = call(self.base, "/api/stripe/confirm",
                            {"session_id": sid}, self.artist_token)
            self.assertEqual(s, 200)
            self.assertEqual(len(app.stripe_payments), 1)
        finally:
            from stripe_adapter import StripeAdapter
            app.stripe = StripeAdapter.from_env()


    def test_yearly_checkout_is_full_price_with_no_coupon(self):
        app = self.mod.APP
        fake = FakeStripeAdapter(mode="test")
        app.stripe = fake
        try:
            s, created = call(self.base, "/api/public/checkout",
                              {"kind": "subscription",
                               "artist_id": self.artist_id, "tier": "pro",
                               "yearly": True})
            self.assertEqual(s, 200, created)
            self.assertEqual(created["amount_cents"], 49000)
            self.assertNotIn("first_month", created)
            sess = fake.sessions[created["session_id"]]
            self.assertEqual(sess["metadata"].get("first_month"), None)
            self.assertNotIn("discounts", sess)
            fake.sessions[created["session_id"]]["payment_status"] = "paid"
            s, out = call(self.base, "/api/stripe/confirm",
                          {"session_id": created["session_id"]},
                          self.artist_token)
            self.assertEqual(s, 200, out)
            self.assertEqual(out["amount_cents"], 49000)
        finally:
            from stripe_adapter import StripeAdapter
            app.stripe = StripeAdapter.from_env()


if __name__ == "__main__":
    unittest.main()
