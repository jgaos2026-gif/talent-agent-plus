"""Regression tests for defects reproduced on 2026-12-17 (hark/harden-2026-12-17).

1. Anonymous problem flood: POST /api/public/checkout (made-up
   artist_id), /api/stripe/checkout and /api/stripe/confirm (no
   session) each created a NEW urgent "payment" problem per distinct
   id (texts John at once, kept forever). Now refused before the
   problem reporter.
2. Request body: a negative / non-numeric Content-Length blocked a
   worker or dropped the connection, and an oversized body (JSON API
   or Stripe webhook) was read in full. Now 400 / 413 before reading.
"""
import importlib.util
import json
import os
import socket
import sys
import threading
import unittest
import urllib.error
import urllib.request

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)
OPENER = urllib.request.build_opener(urllib.request.ProxyHandler({}))


def load_isolated_server():
    spec = importlib.util.spec_from_file_location(
        "tap_server_hardening", os.path.join(HERE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tap_server_hardening"] = mod
    spec.loader.exec_module(mod)
    return mod


def call(base, path, body=None, token=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(
        base + path, data=None if body is None else json.dumps(body).encode(),
        headers=h, method="GET" if body is None else "POST")
    try:
        with OPENER.open(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


def raw_status(port, request, timeout=3):
    s = socket.create_connection(("127.0.0.1", port))
    s.settimeout(timeout)
    try:
        s.sendall(request)
        return s.recv(4096).split(b"\r\n")[0].decode()
    except socket.timeout:
        return "TIMEOUT"
    finally:
        s.close()


class TestHardening(unittest.TestCase):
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
        cls.owner = call(cls.base, "/api/login-owner", {"password": "owner-pass-123"})[1]["token"]

    @classmethod
    def tearDownClass(cls):
        cls.srv.shutdown()
        cls.srv.server_close()

    def _problem_count(self):
        s, d = call(self.base, "/api/owner/problems", token=self.owner)
        self.assertEqual(s, 200, d)
        return len(d["problems"])

    def test_anonymous_payment_endpoints_create_no_problems(self):
        before = self._problem_count()
        for i in range(10):
            s, r = call(self.base, "/api/public/checkout", {"artist_id": "nobody-%d" % i, "tier": "pro"})
            self.assertEqual(s, 400, r)
            self.assertIn("unknown artist", r["error"])
            s, r = call(self.base, "/api/stripe/checkout", {"artist_id": "nobody-%d" % i, "tier": "pro"})
            self.assertEqual(s, 400, r)
            s, r = call(self.base, "/api/stripe/confirm", {"session_id": "cs_test_%d" % i})
            self.assertEqual(s, 400, r)
        self.assertEqual(before, self._problem_count())

    def test_bad_content_length_is_refused_before_reading(self):
        for path in (b"/api/login-owner", b"/api/stripe/webhook"):
            self.assertIn(" 400 ", raw_status(self.port,
                b"POST " + path + b" HTTP/1.1\r\nHost: x\r\nContent-Length: -1\r\n\r\n{}"))
            self.assertIn(" 400 ", raw_status(self.port,
                b"POST " + path + b" HTTP/1.1\r\nHost: x\r\nContent-Length: abc\r\n\r\n{}"))
            big = self.mod.MAX_BODY_BYTES + 1
            self.assertIn(" 413 ", raw_status(self.port,
                b"POST " + path + b" HTTP/1.1\r\nHost: x\r\nContent-Length: %d\r\n\r\n" % big))
        s, _ = call(self.base, "/api/login-owner", {"password": "owner-pass-123"})
        self.assertEqual(s, 200)


if __name__ == "__main__":
    unittest.main()
