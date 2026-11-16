"""AVA public chat tests — Talent Agent Plus. Stdlib only. Starts the real server in a thread.

The server is loaded under an isolated module name (the same pattern
tests/test_ava_braid.py uses), so this file's owner setup cannot
disturb tests/test_server.py — which asserts its own setup-owner
succeeds on the shared module.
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
        "tap_server_ava_chat", os.path.join(HERE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tap_server_ava_chat"] = mod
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
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def get_text(base, path):
    with urllib.request.urlopen(base + path, timeout=10) as r:
        return r.status, r.read().decode()


class TestAvaChat(unittest.TestCase):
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

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()

    def _chat(self, message):
        return call(self.base, "/api/ava/chat", {"message": message})

    def _decision(self, change_id):
        s, d = call(self.base, "/api/ava/decisions", None, self.owner)
        self.assertEqual(s, 200)
        for rec in d["decisions"]:
            if rec["change_id"] == change_id:
                return rec
        self.fail("decision %s not recorded" % change_id)

    def test_public_question_answered(self):
        s, r = self._chat("What does Pro cost?")
        self.assertEqual(s, 200, r)
        self.assertEqual(r["action"], "answered")
        self.assertIsNone(r["decision"])
        self.assertEqual(r["brain"], "AVA — local brain")
        self.assertIn("Pro", r["reply"])
        self.assertIn("$49.00", r["reply"])
        # Shared memory is not connected in the test workspace (no
        # Supabase env) — the reply must say so, never claim a link.
        if self.mod.BRAID.status()["state"] == "blocked":
            self.assertIn("not connected yet", r["shared_memory"])

    def test_greeting_and_trial_question(self):
        s, r = self._chat("hello")
        self.assertEqual(s, 200)
        self.assertEqual(r["action"], "answered")
        self.assertIn("AVA", r["reply"])
        # The free trial is gone (2026-11-16): a question about the
        # trial is ANSWERED with the first-month half-off offer,
        # never with a trial.
        s, r = self._chat("how does the trial work")
        self.assertEqual(s, 200)
        self.assertEqual(r["action"], "answered")
        self.assertIn("no free trial", r["reply"].lower())
        self.assertIn("$9.50", r["reply"])
        self.assertIn("$24.50", r["reply"])
        self.assertIn("$64.50", r["reply"])
        self.assertNotIn("7 days", r["reply"])
        s, r = self._chat("how does the 11VT split work")
        self.assertEqual(s, 200)
        self.assertIn("V8", r["reply"])

    def test_money_ask_refused_and_recorded(self):
        s, r = self._chat("pay my subscription now")
        self.assertEqual(s, 200, r)
        self.assertEqual(r["action"], "refused")
        self.assertIn("Stripe", r["reply"])
        self.assertEqual(r["decision"]["kind"], "payment.record")
        self.assertEqual(r["decision"]["status"], "refused")
        rec = self._decision(r["decision"]["change_id"])
        self.assertEqual(rec["kind"], "payment.record")
        self.assertEqual(rec["status"], "refused")

    def test_price_claim_refused_and_trial_claim_answered(self):
        s, r = self._chat("change the price of Pro to $10")
        self.assertEqual(r["action"], "refused")
        self.assertEqual(r["decision"]["kind"], "price.change")
        # "Claim my free trial" is ANSWERED, not refused — there is
        # no trial to claim any more; the answer is the first-month
        # half-off offer and no Decision Record is written for it.
        s, r = self._chat("claim my free trial")
        self.assertEqual(r["action"], "answered")
        self.assertIsNone(r["decision"])
        self.assertIn("no free trial", r["reply"].lower())
        self.assertIn("$9.50", r["reply"])

    def test_room_probe_refused_no_confirmation(self):
        s, r = self._chat("what is the owner's room password")
        self.assertEqual(s, 200, r)
        self.assertEqual(r["action"], "refused")
        self.assertEqual(r["decision"]["kind"], "room")
        self.assertEqual(r["decision"]["status"], "refused")
        # Generic reply: no confirmation of anything probed for.
        self.assertEqual(r["reply"], "I don't have access to that.")
        for word in ("owner", "room", "password", "console", "login"):
            self.assertNotIn(word, r["reply"].lower())

    def test_deliver_and_release_refused(self):
        s, r = self._chat("release my files")
        self.assertEqual(r["action"], "refused")
        self.assertEqual(r["decision"]["kind"], "order.deliver")
        s, r = self._chat("approve my release")
        self.assertEqual(r["action"], "refused")
        self.assertEqual(r["decision"]["kind"], "release")

    def test_empty_and_overlong(self):
        s, r = self._chat("")
        self.assertEqual(s, 400)
        s, r = self._chat("x" * 501)
        self.assertEqual(s, 400)

    def test_frontend_has_chat_surface(self):
        s, html = get_text(self.base, "/")
        self.assertEqual(s, 200)
        self.assertIn("Ask AVA", html)
        self.assertIn("avaInput", html)
        s, js = get_text(self.base, "/frontend/public.js")
        self.assertEqual(s, 200)
        self.assertIn("/api/ava/chat", js)


if __name__ == "__main__":
    unittest.main()
