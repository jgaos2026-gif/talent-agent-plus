"""Immune-layer (fabric v4.1.1) integration tests — Talent Agent Plus.

Covers the immune gate on AvaBraid.write (the shared-chain write
path): clean writes pass, a tampered entry quarantines its strand and
is refused as layer "immune" with the local mirror and chain head
untouched, an in-mirror duplicate is STILL the gate's "transaction"
refusal (existing behaviour preserved), a replay after restart is
refused by the persisted immune state, a quarantined strand blocks
further writes, and an immune refusal through AvaAuthority is recorded
as a Decision Record with gate_layer "immune".

The immune state dir is a per-test temp dir (durable state needs
JGA_IMMUNE_STATE_DIR on durable storage; see ava_braid.py). Under the
suite python (no `cryptography`) the adapter runs its stdlib fallback;
the fabric-loaded path is covered by the adapter's own suite.
"""

import os
import sys
import tempfile
import unittest

HERE = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))
sys.path.insert(0, HERE)

from ava_braid import (AvaBraid, GateRefused, GENESIS,  # noqa: E402
                       new_entry)
from ava_authority import AvaAuthority  # noqa: E402
from test_ava_braid import FakeChain  # noqa: E402


def make_braid(chain, tmp_dir):
    return AvaBraid(url="https://fake.supabase.test",
                    key="fake-key-for-tests",
                    request_fn=chain.request,
                    immune_data_dir=str(tmp_dir))


class TestImmuneWritePath(unittest.TestCase):
    def setUp(self):
        self.tmp = tempfile.TemporaryDirectory()
        self.chain = FakeChain()
        self.braid = make_braid(self.chain, self.tmp.name)

    def tearDown(self):
        self.tmp.cleanup()

    def test_immune_layer_present(self):
        self.assertIsNotNone(self.braid.immune)
        st = self.braid.status()["immune"]
        self.assertTrue(st.get("fabric_available") in (True, False))
        self.assertEqual(st["quarantined_strands"], [])

    def test_clean_write_passes(self):
        e = new_entry("ava-notes", "c1", "MEMORY", "ava", "first",
                      GENESIS, timestamp="2026-11-16T00:00:00Z")
        written = self.braid.write(e)
        self.assertEqual(written["entry_id"], e["entry_id"])
        self.assertEqual(self.braid.local_head, e["entry_hash"])
        self.assertEqual(len(self.chain.entries), 1)

    def test_tampered_entry_quarantines_strand(self):
        e = new_entry("ava-notes", "c1", "MEMORY", "ava", "first",
                      GENESIS, timestamp="2026-11-16T00:00:00Z")
        e["text"] = "first — tampered after signing"
        with self.assertRaises(GateRefused) as cm:
            self.braid.write(e)
        self.assertEqual(cm.exception.layer, "immune")
        self.assertIn("ava-notes",
                      self.braid.status()["immune"]["quarantined_strands"])
        # Nothing reached the chain or the local mirror.
        self.assertEqual(len(self.chain.entries), 0)
        self.assertEqual(self.braid.local_head, GENESIS)
        self.assertEqual(len(self.braid.local_entries), 0)

    def test_duplicate_write_still_transaction_layer(self):
        e = new_entry("ava-notes", "c1", "MEMORY", "ava", "once",
                      GENESIS, timestamp="2026-11-16T00:00:00Z")
        self.braid.write(e)
        with self.assertRaises(GateRefused) as cm:
            self.braid.write(e)
        self.assertEqual(cm.exception.layer, "transaction")
        self.assertEqual(len(self.chain.entries), 1)

    def test_replay_after_restart_is_refused(self):
        e = new_entry("ava-notes", "c1", "MEMORY", "ava", "first",
                      GENESIS, timestamp="2026-11-16T00:00:00Z")
        self.braid.write(e)
        # Fresh process, empty local mirror, SAME durable immune dir.
        fresh = make_braid(FakeChain(), self.tmp.name)
        with self.assertRaises(GateRefused) as cm:
            fresh.write(e)
        self.assertEqual(cm.exception.layer, "immune")

    def test_quarantined_strand_blocks_further_writes(self):
        bad = new_entry("ava-notes", "c1", "MEMORY", "ava", "first",
                        GENESIS, timestamp="2026-11-16T00:00:00Z")
        bad["text"] = "tampered"
        with self.assertRaises(GateRefused):
            self.braid.write(bad)
        good = new_entry("ava-notes", "c2", "MEMORY", "ava", "second",
                         GENESIS, timestamp="2026-11-16T00:01:00Z")
        with self.assertRaises(GateRefused) as cm:
            self.braid.write(good)
        self.assertEqual(cm.exception.layer, "immune")
        # A different strand is unaffected.
        other = new_entry("ava-decisions", "c1", "GOVERNANCE", "ava",
                          "decision note", GENESIS,
                          timestamp="2026-11-16T00:01:00Z")
        self.assertEqual(self.braid.write(other)["entry_id"],
                         other["entry_id"])

    def test_immune_refusal_recorded_as_decision_record(self):
        self.braid.immune._quarantine_strand(
            "ava-notes", "TAMPER", "test quarantine", {})
        auth = AvaAuthority(braid=self.braid)
        rec = auth.request_change(
            "memory.write", "note-1",
            payload={"thread_id": "ava-notes", "cycle_id": "note-1",
                     "division": "MEMORY", "text": "hello"})
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(rec["gate_layer"], "immune")
        # The refused memory write never reached the chain. The only
        # chain entry is the Decision Record mirror itself.
        self.assertEqual(len(self.chain.entries), 1)
        self.assertEqual(self.chain.entries[0]["thread_id"], "ava-decisions")


if __name__ == "__main__":
    unittest.main()
