"""Upgrade-pass tests — Talent Agent Plus (v1.1).

Verifies the canonical numbers (tiers, 11VT), the version bump, the
Stripe adapter's call-time env refresh + webhook verification, the
Supabase unconfigured fallback, the per-booking BCT proof, the
no-free-trial rule, and that the public sales page carries
prices but no owner route and no BCT content. Fake keys only,
mocked Stripe, no network.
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
from supabase_store import SupabaseStore  # noqa: E402
from stripe_adapter import StripeAdapter, tier_price_cents  # noqa: E402
from talent_agent_plus import split_cleared  # noqa: E402


def load_isolated_server():
    spec = importlib.util.spec_from_file_location(
        "tap_server_upgrade", os.path.join(HERE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tap_server_upgrade"] = mod
    spec.loader.exec_module(mod)
    return mod


def call(base, path, body=None, token=None):
    req = urllib.request.Request(base + path,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers={"Content-Type": "application/json",
                                          **({"Authorization": "Bearer " + token} if token else {})},
                                 method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            data = r.read()
            try:
                return r.status, json.loads(data.decode())
            except ValueError:
                return r.status, data.decode()
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


class TestUpgrade(unittest.TestCase):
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

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_version_bumped_and_consistent(self):
        s, h = call(self.base, "/api/health")
        self.assertEqual(h["version"], "1.1.0-app")
        with open(os.path.join(HERE, "app.json")) as f:
            app_json = json.load(f)
        self.assertEqual(app_json["version"], "1.1.0-app")

    def test_canonical_tier_prices(self):
        # From the core table, never re-typed: Try FREE, Starter
        # $19/$190, Pro $49/$490, Full Label $129/$1,290.
        self.assertEqual(tier_price_cents("try"), 0)
        self.assertEqual((tier_price_cents("starter"),
                          tier_price_cents("starter", yearly=True)),
                         (1900, 19000))
        self.assertEqual((tier_price_cents("pro"),
                          tier_price_cents("pro", yearly=True)),
                         (4900, 49000))
        self.assertEqual((tier_price_cents("full_label"),
                          tier_price_cents("full_label", yearly=True)),
                         (12900, 129000))
        s, tiers = call(self.base, "/api/public/tiers")
        self.assertEqual(s, 200)
        by_id = {t["tier"]: t for t in tiers}
        self.assertEqual(by_id["starter"]["monthly"], "$19.00")
        self.assertEqual(by_id["starter"]["yearly"], "$190.00")
        self.assertEqual(by_id["pro"]["monthly"], "$49.00")
        self.assertEqual(by_id["full_label"]["yearly"], "$1,290.00")

    def test_11vt_rates_and_exact_sums(self):
        receipt = split_cleared(100000, "gig-pay-cleared")
        split = receipt["split"]
        self.assertEqual((split["V1"], split["V2"], split["V3"], split["V4"],
                          split["V5"], split["V6"], split["V8"], split["V9"],
                          split["V10"], split["V11"]),
                         (15000, 7500, 3500, 5000, 2000, 15000, 20000,
                          10000, 8000, 2000))
        self.assertEqual(sum(split.values()), 100000)
        calc = split_cleared(500000, "gig-pay-cleared")["split"]
        self.assertEqual(sum(calc.values()), 500000)
        self.assertEqual(calc["V7"], 60000)

    def test_stripe_adapter_follows_env_without_rebuild(self):
        env = {"STRIPE_SECRET_KEY": "sk_test_x"}
        ad = StripeAdapter.from_env(env)
        self.assertEqual(ad.mode, "test")
        env["STRIPE_SECRET_KEY"] = "sk_live_y"
        self.assertEqual(ad.mode, "live")
        self.assertTrue(ad.status()["configured"])
        env["STRIPE_SECRET_KEY"] = ""
        self.assertEqual(ad.mode, "not_connected")
        self.assertFalse(ad.configured)
        # An adapter built with explicit keys never re-reads the env.
        fixed = StripeAdapter(secret_key="sk_test_z")
        os.environ["STRIPE_SECRET_KEY"] = "sk_live_should_not_apply"
        try:
            self.assertEqual(fixed.mode, "test")
        finally:
            os.environ.pop("STRIPE_SECRET_KEY", None)

    def test_webhook_signature_verification(self):
        secret = "whsec_test_secret"
        payload = b'{"type":"checkout.session.completed"}'
        ts = int(time.time())
        sig = hmac.new(secret.encode(), b"%d.%s" % (ts, payload),
                       hashlib.sha256).hexdigest()
        ad = StripeAdapter(secret_key="sk_test_x", webhook_secret=secret)
        self.assertTrue(ad.verify_webhook_signature(
            payload, "t=%d,v1=%s" % (ts, sig)))
        # Wrong secret, stale timestamp, and garbage all fail closed.
        self.assertFalse(ad.verify_webhook_signature(
            payload, "t=%d,v1=%s" % (ts, sig), secret="whsec_wrong"))
        self.assertFalse(ad.verify_webhook_signature(
            payload, "t=%d,v1=%s" % (ts - 3600, sig)))
        self.assertFalse(ad.verify_webhook_signature(payload, "nonsense"))
        self.assertFalse(ad.verify_webhook_signature(payload, None))
        # Rotation case: two v1 values, the second one valid.
        bad = "0" * 64
        self.assertTrue(ad.verify_webhook_signature(
            payload, "t=%d,v1=%s,v1=%s" % (ts, bad, sig)))

    def test_supabase_unconfigured_falls_back_cleanly(self):
        saved_url = os.environ.pop("SUPABASE_URL", None)
        saved_key = os.environ.pop("SUPABASE_SERVICE_ROLE_KEY", None)
        try:
            store = SupabaseStore.from_env()
            self.assertFalse(store.configured)
            self.assertFalse(store.initialize())
        finally:
            if saved_url is not None:
                os.environ["SUPABASE_URL"] = saved_url
            if saved_key is not None:
                os.environ["SUPABASE_SERVICE_ROLE_KEY"] = saved_key

    def test_bct_proof_verifies_each_booking_and_catches_tampering(self):
        s, artist = call(self.base, "/api/artists",
                         {"name": "Upgrade Artist", "skills": ["music"],
                          "location": "Peoria", "tier": "pro"}, self.owner)
        aid = artist["artist_id"]
        s, opp = call(self.base, "/api/opportunities",
                      {"title": "Upgrade Gig", "kind": "gig", "skills": ["music"],
                       "location": "Peoria", "date": "2026-11-24",
                       "pay_cents": 100000}, self.owner)
        s, bk = call(self.base, "/api/bookings/offer",
                     {"artist_id": aid, "opp_id": opp["opp_id"]}, self.owner)
        bid = bk["booking_id"]
        s, proof = call(self.base, "/api/owner/bct-proof", None, self.owner)
        self.assertEqual(s, 200, proof)
        self.assertTrue(proof["all_verified"])
        entry = [b for b in proof["bookings"] if b["booking_id"] == bid][0]
        self.assertTrue(entry["verified"])
        self.assertTrue(entry["has_chain"])
        # A tampered head is caught by the recompute.
        self.mod.APP.core._bct_chain_head[bid] = "sha256:" + "0" * 64
        s, proof = call(self.base, "/api/owner/bct-proof", None, self.owner)
        self.assertFalse(proof["all_verified"])
        entry = [b for b in proof["bookings"] if b["booking_id"] == bid][0]
        self.assertFalse(entry["verified"])
        # Owner-only: the public cannot ask for proof.
        s, _ = call(self.base, "/api/owner/bct-proof")
        self.assertEqual(s, 400)

    def test_trial_endpoints_are_gone(self):
        # The free trial was removed 2026-11-16: both trial routes
        # are unknown routes (404), not disabled endpoints.
        for path in ("/api/public/trial/claim", "/api/trial/claim"):
            s, r = call(self.base, path,
                        {"email": "once-upgrade@example.com"})
            self.assertEqual(s, 404, (path, r))

    def test_public_sales_page_has_prices_but_no_owner_or_bct(self):
        s, body = call(self.base, "/")
        self.assertEqual(s, 200)
        for text in ("$19", "$190", "$49", "$490", "$129", "$1,290",
                     "First month half off", "$9.50", "$24.50", "$64.50"):
            self.assertIn(text, body)
        self.assertNotIn("owner-access-7f3a9c2e1b8d", body)
        self.assertNotIn("chain_head", body)
        self.assertNotIn("/api/owner/bct-proof", body)

    def test_outbox_policy_still_served_after_upgrade(self):
        s, policy = call(self.base, "/api/outbox/policy")
        self.assertEqual(s, 200)
        self.assertIn("first-ever visit", policy["boundary"])


class TestOwnerBootstrapGate(unittest.TestCase):
    """Live bootstrap gate (merged from main): /api/setup-owner requires
    the TAP_OWNER_SETUP_TOKEN one-time secret — 503 when unset, 403 on
    a wrong token. The gate runs before create_owner, so it holds even
    with no owner set yet."""

    @classmethod
    def setUpClass(cls):
        os.environ["TAP_OWNER_SETUP_TOKEN"] = "test-only-bootstrap-token"
        cls.mod = load_isolated_server()
        cls.srv = cls.mod.ThreadingHTTPServer(("127.0.0.1", 0), cls.mod.Handler)
        cls.port = cls.srv.server_address[1]
        cls.base = "http://127.0.0.1:%d" % cls.port
        threading.Thread(target=cls.srv.serve_forever, daemon=True).start()

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_wrong_setup_token_is_403(self):
        s, r = call(self.base, "/api/setup-owner",
                    {"password": "owner-pass-123", "setup_token": "wrong-token"})
        self.assertEqual(s, 403, r)
        self.assertIn("invalid owner bootstrap credential", r["error"])

    def test_missing_setup_token_is_403(self):
        s, r = call(self.base, "/api/setup-owner",
                    {"password": "owner-pass-123"})
        self.assertEqual(s, 403, r)

    def test_bootstrap_disabled_without_env_var_is_503(self):
        saved = os.environ.pop("TAP_OWNER_SETUP_TOKEN", None)
        try:
            s, r = call(self.base, "/api/setup-owner",
                        {"password": "owner-pass-123",
                         "setup_token": "test-only-bootstrap-token"})
            self.assertEqual(s, 503, r)
            self.assertIn("owner bootstrap is disabled", r["error"])
        finally:
            if saved is not None:
                os.environ["TAP_OWNER_SETUP_TOKEN"] = saved


if __name__ == "__main__":
    unittest.main()
