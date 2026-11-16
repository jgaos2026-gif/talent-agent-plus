"""AVA problem-reporting path — Talent Agent Plus (v1.3).

What is asserted here — and what is NOT:
- Authority level (fake SMS opener, fake env creds): a problem is
  recorded as a Decision Record (kind "problem.report") AND appears
  in the owner problems list; a repeat of an open problem is
  counted, not re-listed; a blocking problem (payment/webhook)
  texts John at once, a minor one (action) rides the digest; a
  problem cannot be marked resolved without verification (no
  verified flag, no note, or verified=false all refused, problem
  stays open); verified + a note resolves it; a customer message
  is only QUEUED (pending-human Decision Record) — never sent —
  and the owner can approve it; an immune quarantine surfaces as
  a problem automatically.
- Server level (real server in a thread, no keys, no network): a
  Stripe webhook failure lands in the owner problems list; a
  non-owner cannot see it (artist token and no token both
  refused); the resolve endpoint refuses an unverified resolve
  and accepts a verified one; an outbox sync failure is listed;
  the digest endpoint reports held texts as queued while Twilio
  is unconfigured.
NOT covered here: a live Twilio send (Twilio is blocked on John's
step — Cloudflare checkbox + paid upgrade; sends are covered by
test_ava_sms.py with a fake urlopen); the live shared-chain
mirror (migration 002 unapplied, no key here).
"""
import importlib.util
import json
import os
import sys
import threading
import unittest
import urllib.request
import urllib.error
from unittest import mock

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from ava_authority import AvaAuthority, ALLOWED  # noqa: E402
from ava_braid import GateRefused  # noqa: E402
from ava_sms import AvaSms  # noqa: E402

FAKE_ENV = {"TWILIO_ACCOUNT_SID": "ACtest",
            "TWILIO_AUTH_TOKEN": "tokentest",
            "TWILIO_FROM_NUMBER": "+15550001111"}


class FakeResp:
    def __init__(self, payload):
        self._payload = payload

    def read(self):
        return json.dumps(self._payload).encode()

    def __enter__(self):
        return self

    def __exit__(self, *a):
        return False


class FakeOpener:
    def __init__(self):
        self.calls = []

    def __call__(self, req, timeout=None):
        self.calls.append(req)
        return FakeResp({"sid": "SM123"})


class FakeImmuneBraid:
    """A braid whose every write is refused by the immune layer."""
    local_head = "GENESIS"

    def write(self, entry):
        raise GateRefused("immune", "tampered entry")


class TestProblemReportingAuthority(unittest.TestCase):
    def _authority(self, opener=None):
        env = dict(os.environ)
        env.update(FAKE_ENV)
        patcher = mock.patch.dict(os.environ, FAKE_ENV)
        patcher.start()
        self.addCleanup(patcher.stop)
        sms = AvaSms(owner_number="+17793813167",
                     _urlopen=opener if opener is not None else FakeOpener())
        auth = AvaAuthority(braid=None, sms=sms)
        auth._sms_opener = sms._urlopen
        return auth, sms

    def test_problem_is_decision_record_and_listed(self):
        auth, sms = self._authority()
        p = auth.report_problem("payment", "session-1",
                                "A Stripe payment could not be confirmed",
                                detail="session cs_test_x not found")
        self.assertEqual(p["status"], "open")
        self.assertEqual(p["category"], "payment")
        self.assertTrue(p["problem_id"])
        self.assertTrue(p["decision_id"])
        recs = [d for d in auth.decisions()
                if d["kind"] == "problem.report"]
        self.assertEqual(len(recs), 1)
        self.assertEqual(recs[0]["change_id"], p["decision_id"])
        self.assertEqual(recs[0]["status"], "open")
        self.assertEqual(len(auth.problems()), 1)
        self.assertEqual(auth.problems()[0]["summary"],
                         "A Stripe payment could not be confirmed")

    def test_blocking_problem_texts_at_once_minor_rides_digest(self):
        opener = FakeOpener()
        auth, sms = self._authority(opener)
        p = auth.report_problem("payment", "s1", "Payment did not record")
        self.assertEqual(p["sms_status"], "sent")
        self.assertEqual(len(opener.calls), 1)
        p2 = auth.report_problem("action", "task.add", "AVA change failed")
        self.assertEqual(p2["sms_status"], "queued")
        self.assertEqual(len(opener.calls), 1)  # routine: held, not sent
        self.assertEqual(len(sms.list_pending()), 1)

    def test_repeat_of_open_problem_counted_not_relisted(self):
        auth, _ = self._authority()
        p1 = auth.report_problem("outbox", "task.add",
                                 "An offline task could not be sent")
        p2 = auth.report_problem("outbox", "task.add",
                                 "An offline task could not be sent")
        self.assertEqual(p1["problem_id"], p2["problem_id"])
        self.assertEqual(p2["occurrences"], 2)
        self.assertEqual(len(auth.problems()), 1)
        self.assertEqual(len([d for d in auth.decisions()
                              if d["kind"] == "problem.report"]), 1)

    def test_resolve_requires_verification(self):
        auth, _ = self._authority()
        p = auth.report_problem("payment", "s1", "Payment did not record")
        pid = p["problem_id"]
        for verified, note in [(False, "checked Stripe"),
                               (True, ""),
                               (True, None),
                               (False, None)]:
            rec = auth.resolve_problem(pid, verified, note)
            self.assertEqual(rec["status"], "refused", (verified, note))
            self.assertEqual(auth.problems()[0]["status"], "open")
        rec = auth.resolve_problem(pid, True,
                                   "Checked Stripe Dashboard: session paid, tier set")
        self.assertEqual(rec["status"], "applied")
        prob = auth.problems()[0]
        self.assertEqual(prob["status"], "resolved")
        self.assertEqual(prob["verification"],
                         "Checked Stripe Dashboard: session paid, tier set")
        self.assertTrue(prob["verified_at"])
        # Already resolved: refused as failed, not re-resolved.
        rec2 = auth.resolve_problem(pid, True, "checked again")
        self.assertEqual(rec2["status"], "failed")

    def test_resolve_unknown_problem_fails(self):
        auth, _ = self._authority()
        rec = auth.resolve_problem("no-such-id", True, "checked")
        self.assertEqual(rec["status"], "failed")

    def test_customer_message_queued_never_sent(self):
        opener = FakeOpener()
        auth, sms = self._authority(opener)
        p = auth.report_problem("payment", "s1", "Payment did not record")
        rec = auth.request_change(
            "problem.message", p["problem_id"],
            {"message": "Your payment did not go through — we are on it."})
        self.assertEqual(rec["status"], "pending-human")
        self.assertEqual(rec["kind"], "problem.message")
        prob = auth.problems()[0]
        self.assertEqual(prob["customer_message_status"], "queued")
        self.assertEqual(prob["customer_message"],
                         "Your payment did not go through — we are on it.")
        # No text went to any customer: the only sends are John's
        # urgent problem text (1 call, to the owner number).
        self.assertEqual(len(opener.calls), 1)
        # Owner approves: recorded, still never sent by the app.
        ok = auth.approve_customer_message(p["problem_id"])
        self.assertEqual(ok["status"], "applied")
        self.assertIn("never sends customer messages", ok["reason"])
        self.assertEqual(len(opener.calls), 1)
        self.assertEqual(auth.problems()[0]["customer_message_status"],
                         "approved")

    def test_problem_report_via_governed_endpoint(self):
        auth, _ = self._authority()
        rec = auth.request_change(
            "problem.report", "webhook-1",
            {"category": "webhook",
             "summary": "Webhook signature did not verify"})
        self.assertEqual(rec["kind"], "problem.report")
        self.assertEqual(rec["status"], "open")
        self.assertEqual(len(auth.problems()), 1)
        self.assertIn("problem.report", ALLOWED)
        self.assertIn("problem.message", ALLOWED)

    def test_immune_quarantine_surfaces_as_problem(self):
        opener = FakeOpener()
        sms = AvaSms(owner_number="+17793813167", _urlopen=opener)
        with mock.patch.dict(os.environ, FAKE_ENV):
            auth = AvaAuthority(braid=FakeImmuneBraid(), sms=sms)
            rec = auth.request_change("memory.write", "t1",
                                      {"text": "a note"})
        self.assertEqual(rec["status"], "failed")
        probs = [p for p in auth.problems() if p["category"] == "immune"]
        self.assertEqual(len(probs), 1)
        self.assertIn("quarantined", probs[0]["summary"])
        self.assertEqual(probs[0]["status"], "open")


# -- live server -----------------------------------------------------------

def load_isolated_server():
    spec = importlib.util.spec_from_file_location(
        "tap_server_problems", os.path.join(HERE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tap_server_problems"] = mod
    spec.loader.exec_module(mod)
    return mod


def call(base, path, body=None, token=None, raw=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    data = raw if raw is not None else (
        json.dumps(body).encode() if body is not None else None)
    req = urllib.request.Request(base + path, data=data, headers=h,
                                 method="POST" if body is not None or raw is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


class TestProblemsServer(unittest.TestCase):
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
        _, artist = call(cls.base, "/api/public/signup",
                         {"name": "Prob Artist", "email": "prob@example.com",
                          "password": "artist-pass-123"})
        cls.artist_id = artist["artist_id"]
        _, login = call(cls.base, "/api/login-artist",
                        {"artist_id": cls.artist_id,
                         "password": "artist-pass-123"})
        cls.artist_token = login["token"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def test_webhook_failure_listed_owner_only(self):
        # No webhook secret configured: the webhook is refused AND
        # the failure lands in the owner problems list.
        s, r = call(self.base, "/api/stripe/webhook", None, raw=b'{"type":"checkout.session.completed"}')
        self.assertEqual(s, 400, r)
        s, probs = call(self.base, "/api/owner/problems", token=self.owner)
        self.assertEqual(s, 200, probs)
        web = [p for p in probs["problems"] if p["category"] == "webhook"]
        self.assertTrue(web, probs)
        self.assertEqual(web[0]["status"], "open")
        # Twilio is not configured in tests: the text is queued,
        # never lost, and the view says so.
        self.assertEqual(web[0]["sms_status"], "queued")
        self.assertEqual(web[0]["sms_reason"], "twilio-not-configured")
        self.assertFalse(probs["twilio_configured"])
        # A non-owner cannot see problems: artist token and no token.
        s, _ = call(self.base, "/api/owner/problems", token=self.artist_token)
        self.assertEqual(s, 400)
        s, _ = call(self.base, "/api/owner/problems")
        self.assertEqual(s, 400)

    def test_resolve_endpoint_requires_verification(self):
        s, probs = call(self.base, "/api/owner/problems", token=self.owner)
        self.assertEqual(s, 200)
        open_probs = [p for p in probs["problems"] if p["status"] == "open"]
        self.assertTrue(open_probs)
        pid = open_probs[0]["problem_id"]
        # Unverified: refused, problem stays open.
        s, r = call(self.base, "/api/owner/problems/%s/resolve" % pid,
                    {"verified": False, "verification": "I tried"},
                    token=self.owner)
        self.assertEqual(s, 400, r)
        s, probs = call(self.base, "/api/owner/problems", token=self.owner)
        mine = [p for p in probs["problems"] if p["problem_id"] == pid][0]
        self.assertEqual(mine["status"], "open")
        # Verified with a note: resolved.
        s, r = call(self.base, "/api/owner/problems/%s/resolve" % pid,
                    {"verified": True,
                     "verification": "Checked the Stripe Dashboard: no secret set; set it and re-sent the event"},
                    token=self.owner)
        self.assertEqual(s, 200, r)
        s, probs = call(self.base, "/api/owner/problems", token=self.owner)
        mine = [p for p in probs["problems"] if p["problem_id"] == pid][0]
        self.assertEqual(mine["status"], "resolved")
        self.assertIn("Stripe Dashboard", mine["verification"])

    def test_outbox_sync_failure_listed(self):
        s, r = call(self.base, "/api/outbox/sync",
                    {"items": [{"idempotency_key": "k-prob-1",
                                "kind": "task.add",
                                "body": {"artist_id": "ghost-artist",
                                         "kind": "call",
                                         "title": "will fail"}}]},
                    token=self.owner)
        self.assertEqual(s, 200, r)
        self.assertEqual(r["results"][0]["status"], "failed")
        s, probs = call(self.base, "/api/owner/problems", token=self.owner)
        out = [p for p in probs["problems"] if p["category"] == "outbox"]
        self.assertTrue(out, probs)

    def test_digest_reports_held_texts_while_twilio_unconfigured(self):
        s, r = call(self.base, "/api/owner/digest/send", {},
                    token=self.owner)
        self.assertEqual(s, 200, r)
        # The routine outbox problem above is held for the digest.
        self.assertIn(r["status"], ("queued", "nothing-pending"))
        if r["status"] == "queued":
            self.assertEqual(r["reason"], "twilio-not-configured")
            self.assertGreaterEqual(r["items_held"], 1)


if __name__ == "__main__":
    unittest.main()
