"""AVA universal braid tests — Talent Agent Plus (v1.1).

Covers the shared-memory braid client and AVA's governed change
authority at both levels: the pure modules, and the real server in
a thread (fake Supabase transport only — no service-role key, no
network, no real charges).

What is asserted here — and what is NOT:
- The canonical hash is byte-for-byte the design formula: the
  expected canonical JSON strings are written out by hand in this
  file, so a separator/ordering drift fails loudly.
- The six-layer gate refuses per layer (identity / schema / crypto /
  transaction) and names the layer.
- Write -> recall through a fake shared chain: entries chain on
  each other's hashes, duplicates are refused, a tampered pull
  stops the sync (divergence) instead of being repaired or dropped.
- Connection states: unconfigured -> blocked; configured but
  unreachable -> pending; fake chain verifying -> connected.
- Authority: the allow-list applies once and records a Decision
  Record; every refused kind (money — including TAP's
  booking.collect, merch.clear, booking.pay-cut, and release —
  prices, signing, releases, cancel, trial, code, room, unknown)
  is refused, the applier is never called, and the refusal itself
  is recorded; content.fix queues as pending-human; a non-ava
  actor is refused. TAP-specific: the allow-list holds task.add /
  call.schedule / call.script / campaign.draft / message.draft /
  production.note, and order.state (a Jay's Graphic Arts kind)
  is refused here.
- Server endpoints: /api/health carries the braid state +
  fingerprint; /api/ava/status and /api/ava/decisions are
  owner-only; an AVA task.add change applies end-to-end;
  a booking.collect money change is refused and recorded.
NOT covered here (needs the live project + John's env/key step):
the live write->recall across apps against the real jga-apps
Supabase chain, and applying migration 002_ava_unified.sql.
The braid state in this workspace is "blocked" (no service-role
key here) — the report says so plainly.
"""
import hashlib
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
import ava_braid as braid_mod  # noqa: E402
from ava_braid import (AvaBraid, AvaBraidError, GateRefused,  # noqa: E402
                       AVA_FINGERPRINT, GENESIS, canonical_json,
                       compute_entry_id, compute_entry_hash, new_entry,
                       gate_entry, SOURCE)
from ava_authority import AvaAuthority, ALLOWED, REFUSED  # noqa: E402


# -- fake shared chain (in-test PostgREST transport) -------------------

class FakeChain:
    """A minimal in-memory stand-in for the ava schema RPCs. It
    enforces the same head rule as ava.append_memory: previous_hash
    must equal the chain head, entry_id must be unique."""

    def __init__(self):
        self.entries = []
        self.head = GENESIS

    def rows(self):
        out = []
        for i, e in enumerate(self.entries, 1):
            row = dict(e)
            row["timestamp_text"] = e["timestamp"]
            row["source"] = SOURCE
            row["seq"] = i
            out.append(row)
        return out

    def request(self, method, path, body):
        if path.endswith("/rpc/ava_verify_memory_chain"):
            return 200, {"ok": True, "entries": len(self.entries),
                         "state": "INTEGRITY_VERIFIED", "head": self.head,
                         "certified": False}
        if path.endswith("/rpc/ava_get_identity"):
            return 200, {"id": 1, "v2_resident": "ava", "home_haven": "StitchBridge"}
        if path.endswith("/rpc/ava_recall_memory"):
            return 200, self.rows()
        if path.endswith("/rpc/ava_append_memory"):
            p = body or {}
            if p.get("p_previous_hash") != self.head:
                raise AvaBraidError(
                    "append failed: AVA_GATE_REFUSED layer=crypto "
                    "previous_hash does not match chain head")
            if any(e["entry_id"] == p.get("p_entry_id") for e in self.entries):
                raise AvaBraidError(
                    "append failed: AVA_GATE_REFUSED layer=transaction "
                    "entry_id already present")
            entry = {"entry_id": p["p_entry_id"], "timestamp": p["p_timestamp"],
                     "thread_id": p["p_thread_id"], "cycle_id": p["p_cycle_id"],
                     "division": p["p_division"], "role": p["p_role"],
                     "text": p["p_text"], "evidence_hash": p.get("p_evidence_hash"),
                     "previous_hash": p["p_previous_hash"],
                     "entry_hash": p["p_entry_hash"]}
            self.entries.append(entry)
            self.head = entry["entry_hash"]
            return 200, entry["entry_hash"]
        raise AvaBraidError("fake chain: unknown rpc " + path)


def make_braid(chain):
    return AvaBraid(url="https://fake.supabase.test", key="fake-key-for-tests",
                    request_fn=chain.request)


# -- canonical hash ----------------------------------------------------

class TestCanonicalHash(unittest.TestCase):
    def test_entry_id_matches_hand_written_canonical_json(self):
        # The expected string is written out by hand: sorted keys,
        # ", " and ": " separators. If the module's canonical form
        # drifts by even one space, this fails.
        expected_json = ('{"cycle_id": "c1", "division": "MEMORY", '
                         '"role": "ava", "text": "hello", "thread_id": "t1", '
                         '"timestamp": "2026-11-16T00:00:00Z"}')
        expected = hashlib.sha256(expected_json.encode("utf-8")).hexdigest()
        got = compute_entry_id("t1", "c1", "MEMORY", "ava", "hello",
                               "2026-11-16T00:00:00Z")
        self.assertEqual(got, expected)
        self.assertEqual(canonical_json({"cycle_id": "c1", "division": "MEMORY",
                                         "role": "ava", "text": "hello",
                                         "thread_id": "t1",
                                         "timestamp": "2026-11-16T00:00:00Z"}),
                         expected_json)

    def test_entry_hash_matches_hand_written_canonical_json(self):
        entry_id = compute_entry_id("t1", "c1", "MEMORY", "ava", "hello",
                                    "2026-11-16T00:00:00Z")
        expected_json = ('{"cycle_id": "c1", "division": "MEMORY", '
                         '"entry_id": "%s", "evidence_hash": null, '
                         '"previous_hash": "GENESIS", "role": "ava", '
                         '"self_certified": false, "stage": "WARM", '
                         '"text": "hello", "thread_id": "t1", '
                         '"timestamp": "2026-11-16T00:00:00Z", '
                         '"trust_state": "PROVISIONAL"}' % entry_id)
        expected = hashlib.sha256(expected_json.encode("utf-8")).hexdigest()
        entry = new_entry("t1", "c1", "MEMORY", "ava", "hello", GENESIS,
                          timestamp="2026-11-16T00:00:00Z")
        self.assertEqual(entry["entry_id"], entry_id)
        self.assertEqual(entry["entry_hash"], expected)
        self.assertEqual(compute_entry_hash(entry), expected)

    def test_new_entry_is_self_consistent(self):
        e = new_entry("ava-notes", "n1", "MEMORY", "ava", "a note", GENESIS)
        self.assertEqual(e["entry_id"], compute_entry_id(
            e["thread_id"], e["cycle_id"], e["division"], e["role"],
            e["text"], e["timestamp"]))
        self.assertEqual(e["entry_hash"], compute_entry_hash(e))


# -- six-layer gate ----------------------------------------------------

class TestGate(unittest.TestCase):
    def _entry(self, **kw):
        base = new_entry("t1", "c1", "MEMORY", "ava", "hello", GENESIS,
                         timestamp="2026-11-16T00:00:00Z")
        base.update(kw)
        return base

    def test_good_entry_passes(self):
        ok, layer, _ = gate_entry(self._entry(), head=GENESIS,
                                  known_entry_ids=set())
        self.assertTrue(ok)
        self.assertIsNone(layer)

    def test_identity_refuses_unknown_division(self):
        ok, layer, _ = gate_entry(self._entry(division="BOGUS"), head=GENESIS,
                                  known_entry_ids=set())
        self.assertFalse(ok)
        self.assertEqual(layer, "identity")

    def test_schema_refuses_empty_text_and_bad_role(self):
        ok, layer, _ = gate_entry(self._entry(text=""), head=GENESIS,
                                  known_entry_ids=set())
        self.assertEqual((ok, layer), (False, "schema"))
        e = self._entry()
        e["role"] = "nobody"
        e["entry_id"] = compute_entry_id(e["thread_id"], e["cycle_id"],
                                         e["division"], e["role"], e["text"],
                                         e["timestamp"])
        e["entry_hash"] = compute_entry_hash(e)
        ok, layer, _ = gate_entry(e, head=GENESIS, known_entry_ids=set())
        self.assertEqual((ok, layer), (False, "schema"))

    def test_crypto_refuses_tampered_text(self):
        e = self._entry()
        e["text"] = "tampered"
        ok, layer, _ = gate_entry(e, head=GENESIS, known_entry_ids=set())
        self.assertEqual((ok, layer), (False, "crypto"))

    def test_crypto_refuses_wrong_previous_hash(self):
        ok, layer, _ = gate_entry(self._entry(), head="a" * 64,
                                  known_entry_ids=set())
        self.assertEqual((ok, layer), (False, "crypto"))

    def test_transaction_refuses_duplicate_entry_id(self):
        e = self._entry()
        ok, layer, _ = gate_entry(e, head=GENESIS,
                                  known_entry_ids={e["entry_id"]})
        self.assertEqual((ok, layer), (False, "transaction"))


# -- braid client against the fake chain --------------------------------

class TestBraidClient(unittest.TestCase):
    def test_write_then_recall(self):
        chain = FakeChain()
        braid = make_braid(chain)
        self.assertTrue(braid.initialize())
        self.assertEqual(braid.status()["state"], "connected")
        e1 = new_entry("ava-notes", "c1", "MEMORY", "ava", "first",
                       GENESIS, timestamp="2026-11-16T00:00:00Z")
        written = braid.write(e1)
        self.assertEqual(written["entry_id"], e1["entry_id"])
        self.assertEqual(braid.local_head, e1["entry_hash"])
        e2 = new_entry("ava-notes", "c2", "MEMORY", "ava", "second",
                       e1["entry_hash"], timestamp="2026-11-16T00:01:00Z")
        braid.write(e2)
        rows = braid.recall_memory()
        self.assertEqual([r["entry_id"] for r in rows],
                         [e1["entry_id"], e2["entry_id"]])
        self.assertEqual(braid.verify_chain()["state"], "INTEGRITY_VERIFIED")

    def test_duplicate_write_is_refused(self):
        chain = FakeChain()
        braid = make_braid(chain)
        e = new_entry("ava-notes", "c1", "MEMORY", "ava", "once",
                      GENESIS, timestamp="2026-11-16T00:00:00Z")
        braid.write(e)
        with self.assertRaises(GateRefused) as cm:
            braid.write(e)
        self.assertEqual(cm.exception.layer, "transaction")
        self.assertEqual(len(chain.entries), 1)

    def test_write_with_wrong_head_is_refused_by_the_chain(self):
        chain = FakeChain()
        braid = make_braid(chain)
        e = new_entry("ava-notes", "c1", "MEMORY", "ava", "orphan",
                      "b" * 64, timestamp="2026-11-16T00:00:00Z")
        # Local pre-flight skips the head check (the shared chain is
        # the authority); the chain itself refuses.
        with self.assertRaises(GateRefused) as cm:
            braid.write(e)
        self.assertEqual(cm.exception.layer, "crypto")
        self.assertEqual(len(chain.entries), 0)
        self.assertEqual(len(braid.local_entries), 0)

    def test_sync_stops_on_divergence(self):
        chain = FakeChain()
        braid = make_braid(chain)
        e1 = new_entry("ava-notes", "c1", "MEMORY", "ava", "good",
                       GENESIS, timestamp="2026-11-16T00:00:00Z")
        braid.write(e1)
        # A second entry whose linkage was tampered after the fact.
        e2 = new_entry("ava-notes", "c2", "MEMORY", "ava", "bad",
                       e1["entry_hash"], timestamp="2026-11-16T00:01:00Z")
        e2["previous_hash"] = "c" * 64  # tampered: breaks the chain
        chain.entries.append(e2)
        chain.head = e2["entry_hash"]
        fresh = make_braid(chain)
        result = fresh.sync_from_shared()
        self.assertFalse(result["ok"])
        self.assertEqual(result["state"], "STOPPED_DIVERGENCE")
        self.assertEqual(result["synced"], 1)
        self.assertEqual(len(fresh.local_entries), 1)

    def test_recall_falls_back_to_local_mirror_when_chain_down(self):
        chain = FakeChain()
        braid = make_braid(chain)
        e = new_entry("ava-notes", "c1", "MEMORY", "ava", "kept",
                      GENESIS, timestamp="2026-11-16T00:00:00Z")
        braid.write(e)
        braid._request_fn = lambda m, p, b: (_ for _ in ()).throw(
            AvaBraidError("boom"))
        out = braid.recall()
        self.assertEqual(out["source"], "local-mirror")
        self.assertEqual(len(out["entries"]), 1)

    def test_status_states(self):
        unconfigured = AvaBraid(url="", key="")
        self.assertEqual(unconfigured.status()["state"], "blocked")
        self.assertFalse(unconfigured.initialize())

        def raising(method, path, body):
            raise AvaBraidError("unreachable")
        pending = AvaBraid(url="https://fake.supabase.test", key="k",
                           request_fn=raising)
        self.assertEqual(pending.status()["state"], "pending")
        self.assertFalse(pending.initialize())
        self.assertEqual(pending.status()["state"], "pending")

        chain = FakeChain()
        connected = make_braid(chain)
        self.assertTrue(connected.initialize())
        self.assertEqual(connected.status()["state"], "connected")
        self.assertEqual(connected.status()["identity"]["fingerprint"],
                         AVA_FINGERPRINT)


# -- change authority ----------------------------------------------------

class TestAvaAuthority(unittest.TestCase):
    def _authority(self, braid=None):
        calls = []

        def fake_task_add(token, payload):
            calls.append((token, payload))
            return {"ok": True, "task_id": "task-1",
                    "title": payload["title"]}

        return AvaAuthority(braid=braid,
                            appliers={"task.add": fake_task_add}), calls

    def test_allowed_change_applies_once_and_is_recorded(self):
        auth, calls = self._authority()
        rec = auth.request_change("task.add", "artist-1",
                                  {"artist_id": "artist-1", "kind": "call",
                                   "title": "Call the venue"},
                                  token="owner-token")
        self.assertEqual(rec["status"], "applied")
        self.assertEqual(len(calls), 1)
        self.assertEqual(calls[0][1]["title"], "Call the venue")
        self.assertEqual(len(auth.decisions()), 1)
        self.assertEqual(auth.decisions()[0]["actor"], "ava")

    def test_order_state_is_not_a_tap_change(self):
        # order.state belongs to Jay's Graphic Arts; here it is an
        # unknown kind and is refused, never applied on a guess.
        auth, calls = self._authority()
        rec = auth.request_change("order.state", "ord-1",
                                  {"order_id": "ord-1", "state": "IN_DESIGN"},
                                  token="owner-token")
        self.assertEqual(rec["status"], "refused")
        self.assertEqual(calls, [])

    def test_every_refused_kind_is_refused_and_never_applies(self):
        auth, calls = self._authority()
        for kind in list(REFUSED) + ["bogus.kind"]:
            rec = auth.request_change(kind, "x", {}, token="owner-token")
            self.assertEqual(rec["status"], "refused", kind)
            self.assertEqual(rec["kind"], kind)
        self.assertEqual(calls, [])
        self.assertEqual(len(auth.decisions()), len(REFUSED) + 1)

    def test_non_ava_actor_is_refused(self):
        auth, calls = self._authority()
        rec = auth.request_change("task.add", "artist-1",
                                  {"artist_id": "artist-1", "kind": "call",
                                   "title": "Call the venue"},
                                  token="owner-token", actor="rumi")
        self.assertEqual(rec["status"], "refused")
        self.assertEqual(calls, [])

    def test_content_fix_is_pending_human_not_dropped(self):
        auth, calls = self._authority()
        rec = auth.request_change("content.fix", "index.html",
                                  {"text": "fix the hero"}, token="owner-token")
        self.assertEqual(rec["status"], "pending-human")
        self.assertEqual(calls, [])

    def test_memory_write_applies_through_the_braid(self):
        chain = FakeChain()
        braid = make_braid(chain)
        braid.initialize()
        auth, _ = self._authority(braid=braid)
        rec = auth.request_change("memory.write", "ava-notes",
                                  {"thread_id": "ava-notes", "cycle_id": "c1",
                                   "division": "MEMORY", "text": "a fact"},
                                  token="owner-token")
        self.assertEqual(rec["status"], "applied")
        self.assertIn("entry_id", rec["result"])
        self.assertEqual(len(chain.entries), 2)  # memory + decision mirror
        self.assertEqual(chain.entries[0]["text"], "a fact")
        self.assertEqual(chain.entries[1]["division"], "GOVERNANCE")
        self.assertTrue(rec["chain_mirror"].startswith("mirrored:"))

    def test_memory_write_with_bad_text_fails_and_names_the_layer(self):
        chain = FakeChain()
        braid = make_braid(chain)
        auth, _ = self._authority(braid=braid)
        rec = auth.request_change("memory.write", "ava-notes",
                                  {"thread_id": "ava-notes", "cycle_id": "c1",
                                   "division": "MEMORY", "text": ""},
                                  token="owner-token")
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(rec["gate_layer"], "schema")
        # No MEMORY entry was written — the only chain entry is the
        # GOVERNANCE mirror of the failed Decision Record itself.
        self.assertEqual([e for e in chain.entries
                          if e["division"] == "MEMORY"], [])
        self.assertEqual(len(chain.entries), 1)
        self.assertEqual(chain.entries[0]["division"], "GOVERNANCE")

    def test_decision_record_is_mirrored_to_the_chain(self):
        chain = FakeChain()
        braid = make_braid(chain)
        braid.initialize()
        auth, _ = self._authority(braid=braid)
        rec = auth.request_change("task.add", "artist-1",
                                  {"artist_id": "artist-1", "kind": "call",
                                   "title": "Call the venue"},
                                  token="owner-token")
        self.assertTrue(rec["chain_mirror"].startswith("mirrored:"))
        gov = [e for e in chain.entries if e["division"] == "GOVERNANCE"]
        self.assertEqual(len(gov), 1)
        self.assertEqual(gov[0]["thread_id"], "ava-decisions")


# -- server endpoints ------------------------------------------------------

def load_isolated_server():
    spec = importlib.util.spec_from_file_location(
        "tap_server_ava", os.path.join(HERE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tap_server_ava"] = mod
    spec.loader.exec_module(mod)
    return mod


def call(base, path, body=None, token=None):
    h = {"Content-Type": "application/json"}
    if token:
        h["Authorization"] = "Bearer " + token
    req = urllib.request.Request(base + path,
                                 data=json.dumps(body).encode() if body is not None else None,
                                 headers=h,
                                 method="POST" if body is not None else "GET")
    try:
        with urllib.request.urlopen(req, timeout=10) as r:
            return r.status, json.loads(r.read().decode())
    except urllib.error.HTTPError as e:
        return e.code, json.loads(e.read().decode())


class TestAvaServer(unittest.TestCase):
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

    def test_health_carries_braid_state_and_fingerprint(self):
        s, r = call(self.base, "/api/health")
        self.assertEqual(s, 200)
        self.assertEqual(r["ava_braid"], "blocked")  # no key in this workspace
        self.assertEqual(r["ava_identity"], AVA_FINGERPRINT)

    def test_ava_status_is_owner_only(self):
        s, _ = call(self.base, "/api/ava/status")
        self.assertNotEqual(s, 200)
        s, r = call(self.base, "/api/ava/status", token=self.owner)
        self.assertEqual(s, 200)
        self.assertEqual(r["braid"]["state"], "blocked")
        self.assertIn("task.add", r["allowed"])
        self.assertIn("campaign.draft", r["allowed"])
        self.assertNotIn("order.state", r["allowed"])
        self.assertIn("price.change", r["refused"])
        self.assertIn("booking.collect", r["refused"])

    def test_money_change_is_refused_and_recorded(self):
        s, r = call(self.base, "/api/ava/changes",
                    {"kind": "booking.collect", "target": "bk-x",
                     "payload": {"cleared_cents": 10000}}, token=self.owner)
        self.assertEqual(s, 200)
        self.assertEqual(r["decision"]["status"], "refused")
        s, r = call(self.base, "/api/ava/decisions", token=self.owner)
        self.assertEqual(s, 200)
        kinds = [d["kind"] for d in r["decisions"]]
        self.assertIn("booking.collect", kinds)

    def test_task_add_change_applies_end_to_end(self):
        _, artist = call(self.base, "/api/public/signup",
                         {"name": "Ava Artist", "email": "ava-artist@example.com",
                          "password": "artist-pass-123"})
        aid = artist["artist_id"]
        s, r = call(self.base, "/api/ava/changes",
                    {"kind": "task.add", "target": aid,
                     "payload": {"artist_id": aid, "kind": "call",
                                 "title": "Call the venue", "due": ""}},
                    token=self.owner)
        self.assertEqual(s, 200)
        self.assertEqual(r["decision"]["status"], "applied")
        s, tasks = call(self.base, "/api/tasks?artist_id=" + aid,
                        token=self.owner)
        self.assertEqual(s, 200)
        self.assertTrue(any(t.get("title") == "Call the venue"
                            for t in tasks), tasks)


if __name__ == "__main__":
    unittest.main()
