"""Immune-system adapter for the Universal Integrity Fabric v4.1.1.

Attack-detection + quarantine layer that sits ON TOP of the spine. It
reads a chain head, verifies a proposed write against it, and returns a
verdict — it NEVER writes to, forks, or mutates any chain. Detections are
reported to the caller (via `decision_hook`) so the APP can record them as
Decision Records through its own existing gate; the adapter itself holds
no chain and writes no ledger. Its only durable state is an audit file
(`immune_state.json`: quarantined strands, seen nonces, quarantine log) —
evidence, not a ledger.

Checks, in order:
  1. strand already quarantined -> refused
  2. entry-hash recompute (app-provided callable) -> tamper -> quarantined
  3. signature (app-provided verifier) -> forgery -> quarantined
  4. previous-hash linkage vs the chain head (skipped when the caller
     passes no head: the shared chain's own gate stays authoritative)
  5. replay (nonce / sequence, persisted across restart) -> refused
     (strand quarantined: a replay is an attack, not a retry)
  6. policy tripwires (fabric PolicyEngine when available; otherwise the
     verdict reports tripwire=degraded, never silently skipped)

Fabric use is explicit: the adapter loads the v4.1.1 module for
verify_sig / structural_check / sha256 / PolicyEngine tripwires / OMEGA /
Quarantine. If `cryptography` is absent the fabric refuses to import, and
the adapter falls back to stdlib-only checks (hash / linkage / replay /
quarantine) and reports `fabric_available: false`. The fallback is NOT a
weaker signature scheme — signatures are always verified by the app's own
verifier, never by the adapter.

`verify_envelope()` is the full fabric-envelope path (for callers that
carry real fabric IntegrityEnvelopes): structural check, signature against
a registered source authority, data-hash, head linkage, replay, policy,
OMEGA. Requires the fabric; refuses closed when it is unavailable.

Status: HARDENED PROTOTYPE. A green check here is detection, not a proof
of production security. See ../LAYERING.md for the limits
carried verbatim from the fabric's header.
"""

import argparse
import hashlib
import importlib.util
import json
import os
import sys
import tempfile
import threading
import time
import uuid
from dataclasses import dataclass, field

FABRIC_FILENAME = "jga_universal_integrity_fabric_v4_1_1__11_zj45.py"
FABRIC_VERSION_PIN = "4.1.1 (file) / VERSION=\"4.1\" (inside — mismatch noted)"

_MAX_SEEN_NONCES = 5000
_MAX_QUARANTINE_LOG = 1000


def _canonical(obj):
    return json.dumps(obj, sort_keys=True, separators=(",", ":"),
                      ensure_ascii=False, allow_nan=False)


def _sha256_hex(data):
    if isinstance(data, str):
        data = data.encode("utf-8")
    return hashlib.sha256(data).hexdigest()


def _find_fabric(explicit=None):
    """Locate the v4.1.1 module. An explicit path (or JGA_FABRIC_PATH)
    is exclusive: if it does not exist, the fabric is unavailable
    rather than silently falling back to another copy."""
    if explicit:
        return os.path.abspath(explicit) if os.path.isfile(explicit) else None
    env = os.environ.get("JGA_FABRIC_PATH")
    if env:
        return os.path.abspath(env) if os.path.isfile(env) else None
    here = os.path.dirname(os.path.abspath(__file__))
    candidates = [os.path.join(here, "..", FABRIC_FILENAME),
                  os.path.join(here, FABRIC_FILENAME),
                  os.path.expanduser(
                      "~/workspace/bct/integrity-fabric-v4/" + FABRIC_FILENAME)]
    for c in candidates:
        if c and os.path.isfile(c):
            return os.path.abspath(c)
    return None


def _load_fabric(path):
    """Import the fabric module by path. Returns None when unavailable
    (missing file, or no `cryptography` — the fabric fails closed)."""
    if not path or not os.path.isfile(path):
        return None
    try:
        spec = importlib.util.spec_from_file_location(
            "jga_integrity_fabric_v4", path)
        mod = importlib.util.module_from_spec(spec)
        # Register before exec: the fabric's @dataclass fields resolve
        # types via sys.modules[__module__]; without this, import fails.
        sys.modules["jga_integrity_fabric_v4"] = mod
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        sys.modules.pop("jga_integrity_fabric_v4", None)
        return None


@dataclass
class Verdict:
    verdict: str  # "clean" | "quarantined" | "refused"
    classification: str  # CLEAN | TAMPER | FORGED | REPLAY | MALICIOUS_PATTERN | SEMANTIC_HOLD | UNAVAILABLE
    reason: str
    strand: str
    quarantined: bool = False
    checks: dict = field(default_factory=dict)

    def to_dict(self):
        return {"verdict": self.verdict, "classification": self.classification,
                "reason": self.reason, "strand": self.strand,
                "quarantined": self.quarantined, "checks": self.checks}

    @property
    def ok(self):
        return self.verdict == "clean"


class ImmuneLayer:
    """Detection + quarantine for one app. One instance per app process.

    `sources` maps source_id -> {"public_hex": str, "purposes": [...],
    "sovereigns": [...]} for the fabric-envelope path. `decision_hook`
    receives a dict for every non-clean verdict (and every release) so the
    app can record a Decision Record through its own gate.
    """

    def __init__(self, data_dir, source_id="app", sources=None,
                 fabric_path=None, decision_hook=None):
        self.data_dir = os.path.abspath(data_dir)
        os.makedirs(self.data_dir, exist_ok=True)
        self.state_path = os.path.join(self.data_dir, "immune_state.json")
        self.source_id = source_id
        self.sources = sources or {}
        self.decision_hook = decision_hook
        self._lock = threading.RLock()
        self.fabric_path = _find_fabric(fabric_path)
        self.fabric = _load_fabric(self.fabric_path)
        self.fabric_available = self.fabric is not None
        self._quarantine = self.fabric.Quarantine() if self.fabric_available else None
        self._policy = None
        if self.fabric_available:
            try:
                self._policy = self.fabric.PolicyEngine("generic")
            except Exception:
                self._policy = None
        self._state = self._load_state()

    # -- persisted audit state (evidence file, NOT a chain) ------------
    def _load_state(self):
        state = {"quarantined": {}, "seen_nonces": {}, "sequences": {},
                 "quarantine_log": []}
        try:
            with open(self.state_path, encoding="utf-8") as f:
                raw = json.load(f)
            if isinstance(raw, dict):
                for k in state:
                    if isinstance(raw.get(k), dict if k != "quarantine_log" else list):
                        state[k] = raw[k]
        except Exception:
            pass
        return state

    def _save_state(self):
        tmp_fd, tmp = tempfile.mkstemp(prefix="immune_state.",
                                       dir=self.data_dir)
        try:
            with os.fdopen(tmp_fd, "w", encoding="utf-8") as f:
                json.dump(self._state, f, sort_keys=True)
                f.flush()
                os.fsync(f.fileno())
            os.chmod(tmp, 0o600)
            os.replace(tmp, self.state_path)
        except Exception:
            try:
                os.unlink(tmp)
            except OSError:
                pass

    # -- quarantine -----------------------------------------------------
    def is_quarantined(self, strand):
        return strand in self._state["quarantined"]

    def quarantined_strands(self):
        return sorted(self._state["quarantined"])

    def quarantine_items(self):
        items = []
        if self._quarantine is not None:
            items = self._quarantine.items()
        if not items:
            items = list(self._state["quarantine_log"])
        return items

    def _quarantine_strand(self, strand, classification, reason, event):
        now = int(time.time())
        rec = {"strand": strand, "classification": classification,
               "reason": reason[:200], "ts": now,
               "entry_id": (event or {}).get("entry_id"),
               "source_id": (event or {}).get("source_id", self.source_id)}
        self._state["quarantined"][strand] = rec
        log = self._state["quarantine_log"]
        log.append(rec)
        del log[:max(0, len(log) - _MAX_QUARANTINE_LOG)]
        if self._quarantine is not None:
            try:
                self._quarantine.add(dict(rec))
            except Exception:
                pass
        self._save_state()
        return rec

    def release_strand(self, strand, reason="owner review"):
        """Owner-only recovery path. Records the release in the audit
        file; never deletes history, never auto-releases."""
        with self._lock:
            if strand not in self._state["quarantined"]:
                return False
            rec = self._state["quarantined"].pop(strand)
            release = {"strand": strand, "classification": "RELEASED",
                       "reason": ("released after owner review: %s "
                                  "(was: %s)" % (reason, rec.get("reason", "")))[:200],
                       "ts": int(time.time())}
            self._state["quarantine_log"].append(release)
            self._save_state()
            if self.decision_hook is not None:
                try:
                    self.decision_hook({"verdict": "released",
                                        "classification": "RELEASED",
                                        "reason": release["reason"],
                                        "strand": strand})
                except Exception:
                    pass
            return True

    # -- main entry point ------------------------------------------------
    def detect_and_quarantine(self, chain_head, event, *,
                              verify_signature=None, recompute_hash=None):
        """Check a proposed write. `chain_head` is a READ-ONLY string
        (pass None to skip the linkage check). `event` is a dict with
        strand, entry_id, entry_hash, previous_hash, data, and optional
        nonce / sequence / signature / source_id. Returns a Verdict.
        Never mutates any chain."""
        with self._lock:
            event = dict(event or {})
            strand = str(event.get("strand") or "default")
            source = str(event.get("source_id") or self.source_id)
            checks = {"fabric_available": self.fabric_available,
                      "linkage": "checked" if chain_head else "skipped"}
            now = int(time.time())

            if self.is_quarantined(strand):
                v = Verdict("refused", "QUARANTINED_STRAND",
                            "strand %r is quarantined; owner review required"
                            % strand, strand, quarantined=True, checks=checks)
                self._emit(v, event)
                return v

            # 2. entry-hash recompute (tamper / forgery of the payload).
            if recompute_hash is not None and event.get("entry_hash"):
                try:
                    if recompute_hash(event) != event["entry_hash"]:
                        rec = self._quarantine_strand(
                            strand, "TAMPER",
                            "entry_hash mismatch: stored hash does not match "
                            "recomputed hash", event)
                        checks["entry_hash"] = "mismatch"
                        v = Verdict("quarantined", "TAMPER", rec["reason"],
                                    strand, quarantined=True, checks=checks)
                        self._emit(v, event)
                        return v
                    checks["entry_hash"] = "ok"
                except Exception as e:
                    checks["entry_hash"] = "error: %s" % type(e).__name__

            # 3. signature (app's own verifier; adapter never holds keys).
            if verify_signature is not None and event.get("signature"):
                try:
                    payload = _canonical(event.get("data", "")).encode("utf-8")
                    if not verify_signature(payload, event["signature"]):
                        rec = self._quarantine_strand(
                            strand, "FORGED",
                            "signature verification failed for source %r"
                            % source, event)
                        checks["signature"] = "mismatch"
                        v = Verdict("quarantined", "FORGED", rec["reason"],
                                    strand, quarantined=True, checks=checks)
                        self._emit(v, event)
                        return v
                    checks["signature"] = "ok"
                except Exception as e:
                    checks["signature"] = "error: %s" % type(e).__name__

            # 4. chain-head linkage.
            if chain_head:
                prev = event.get("previous_hash")
                if prev is not None and prev != chain_head:
                    rec = self._quarantine_strand(
                        strand, "TAMPER",
                        "previous_hash does not match chain head", event)
                    checks["linkage"] = "mismatch"
                    v = Verdict("quarantined", "TAMPER", rec["reason"],
                                strand, quarantined=True, checks=checks)
                    self._emit(v, event)
                    return v
                checks["linkage"] = "ok"

            # 5. replay: nonce seen, or sequence not advancing.
            nonce = event.get("nonce") or event.get("entry_id")
            seq = event.get("sequence")
            if seq is None:
                seq = self._state["sequences"].get(strand, 0) + 1
            seen = self._state["seen_nonces"]
            last_seq = self._state["sequences"].get(strand, 0)
            if nonce and nonce in seen:
                rec = self._quarantine_strand(
                    strand, "REPLAY",
                    "replay: nonce already seen", event)
                checks["replay"] = "nonce already seen"
                v = Verdict("refused", "REPLAY", rec["reason"],
                            strand, quarantined=True, checks=checks)
                self._emit(v, event)
                return v
            if seq <= last_seq:
                rec = self._quarantine_strand(
                    strand, "REPLAY",
                    "replay: sequence %r not after last %r" % (seq, last_seq),
                    event)
                checks["replay"] = "stale sequence"
                v = Verdict("refused", "REPLAY", rec["reason"],
                            strand, quarantined=True, checks=checks)
                self._emit(v, event)
                return v

            # 6. policy tripwires (fabric) — defence-in-depth only.
            if self._policy is not None:
                try:
                    hit = self._policy._scan(event.get("data", ""), [0])
                    if hit == "hard":
                        rec = self._quarantine_strand(
                            strand, "MALICIOUS_PATTERN",
                            "malicious pattern detected in payload", event)
                        checks["tripwire"] = "hard"
                        v = Verdict("quarantined", "MALICIOUS_PATTERN",
                                    rec["reason"], strand, quarantined=True,
                                    checks=checks)
                        self._emit(v, event)
                        return v
                    if hit == "semantic":
                        checks["tripwire"] = "semantic"
                        v = Verdict("refused", "SEMANTIC_HOLD",
                                    "semantic tripwire hold: owner review "
                                    "required", strand, checks=checks)
                        self._emit(v, event)
                        return v
                    checks["tripwire"] = "ok"
                except Exception as e:
                    checks["tripwire"] = "error: %s" % type(e).__name__
            else:
                checks["tripwire"] = ("degraded: fabric unavailable — "
                                      "tripwire scan not run")

            # Clean: record the nonce / sequence, persist, return.
            if nonce:
                seen[nonce] = now
                if len(seen) > _MAX_SEEN_NONCES:
                    for old in sorted(seen, key=seen.get)[:len(seen) - _MAX_SEEN_NONCES]:
                        seen.pop(old, None)
            self._state["sequences"][strand] = max(last_seq, seq)
            self._save_state()
            return Verdict("clean", "CLEAN", "all immune checks passed",
                           strand, checks=checks)

    def _emit(self, verdict, event):
        if self.decision_hook is None:
            return
        try:
            rec = verdict.to_dict()
            rec["entry_id"] = (event or {}).get("entry_id")
            rec["source_id"] = (event or {}).get("source_id", self.source_id)
            self.decision_hook(rec)
        except Exception:
            pass

    # -- full fabric-envelope path ---------------------------------------
    def verify_envelope(self, envelope, chain_head):
        """Verify a real fabric IntegrityEnvelope dict. Requires the
        fabric (fail-closed when unavailable). Returns a Verdict."""
        with self._lock:
            strand = str((envelope or {}).get("source_id") or self.source_id)
            checks = {"fabric_available": self.fabric_available}
            if not self.fabric_available:
                return Verdict("refused", "UNAVAILABLE",
                               "fabric unavailable: envelope verification "
                               "requires the fabric (cryptography)",
                               strand, checks=checks)
            f = self.fabric
            try:
                fields = set(f.IntegrityEnvelope.__dataclass_fields__)
                clean = {k: v for k, v in envelope.items() if k in fields}
                if isinstance(clean.get("silence_class"), str):
                    clean["silence_class"] = f.SilenceClass(
                        clean["silence_class"])
                env = f.IntegrityEnvelope(**clean)
            except Exception as e:
                return Verdict("quarantined", "TAMPER",
                               "malformed envelope: %s" % type(e).__name__,
                               strand, checks=checks)
            if self.is_quarantined(strand):
                return Verdict("refused", "QUARANTINED_STRAND",
                               "strand %r is quarantined" % strand,
                               strand, quarantined=True, checks=checks)
            auth = self.sources.get(env.source_id)
            if auth is None:
                self._quarantine_strand(strand, "FORGED",
                                        "unknown source", envelope)
                return Verdict("quarantined", "FORGED",
                               "unknown source %r" % env.source_id,
                               strand, quarantined=True, checks=checks)
            try:
                f.structural_check(env)
            except ValueError as e:
                self._quarantine_strand(strand, "TAMPER",
                                        "malformed: %s" % e, envelope)
                return Verdict("quarantined", "TAMPER",
                               "malformed envelope: %s" % e,
                               strand, quarantined=True, checks=checks)
            if not f.verify_sig(auth["public_hex"], "envelope",
                                env.signing_bytes(), env.signature):
                self._quarantine_strand(strand, "FORGED",
                                        "signature mismatch", envelope)
                return Verdict("quarantined", "FORGED",
                               "signature mismatch for source %r"
                               % env.source_id,
                               strand, quarantined=True, checks=checks)
            checks["signature"] = "ok"
            if f.sha256(env.data) != env.data_hash:
                self._quarantine_strand(strand, "TAMPER",
                                        "data hash mismatch", envelope)
                return Verdict("quarantined", "TAMPER",
                               "data hash mismatch",
                               strand, quarantined=True, checks=checks)
            checks["entry_hash"] = "ok"
            if chain_head and env.previous_state_hash not in ("", chain_head):
                self._quarantine_strand(
                    strand, "TAMPER",
                    "previous_state_hash does not match chain head", envelope)
                return Verdict("quarantined", "TAMPER",
                               "previous_state_hash does not match chain head",
                               strand, quarantined=True, checks=checks)
            checks["linkage"] = "ok" if chain_head else "skipped"
            # Replay + policy + OMEGA via the fabric's own pieces.
            event = {"strand": strand, "entry_id": env.envelope_hash,
                     "nonce": env.nonce, "sequence": env.sequence,
                     "data": env.data, "source_id": env.source_id}
            seen = self._state["seen_nonces"]
            last_seq = self._state["sequences"].get(strand, 0)
            if env.nonce in seen or env.sequence <= last_seq:
                self._quarantine_strand(strand, "REPLAY",
                                        "replay: nonce or sequence already "
                                        "seen", event)
                return Verdict("refused", "REPLAY",
                               "replay: nonce or sequence already seen",
                               strand, quarantined=True, checks=checks)
            if self._policy is not None:
                try:
                    authority = f.SourceAuthority(
                        public_hex=auth["public_hex"],
                        purposes=frozenset(auth.get("purposes", [])),
                        sovereigns=frozenset(auth.get("sovereigns", [])))
                    st, reason, _hold = self._policy.inspect(
                        env, int(time.time()), authority, 900, 120)
                    if st != f.IntegrityState.GREEN:
                        self._quarantine_strand(strand, "MALICIOUS_PATTERN",
                                                reason, event)
                        return Verdict("quarantined", "MALICIOUS_PATTERN",
                                       reason, strand, quarantined=True,
                                       checks=checks)
                    checks["tripwire"] = "ok"
                except Exception as e:
                    checks["tripwire"] = "error: %s" % type(e).__name__
            ok, why = f.OMEGA().challenge(env, int(time.time()), 120)
            if not ok:
                self._quarantine_strand(strand, "TAMPER", why, event)
                return Verdict("quarantined", "TAMPER", why,
                               strand, quarantined=True, checks=checks)
            seen[env.nonce] = int(time.time())
            self._state["sequences"][strand] = max(last_seq, env.sequence)
            self._save_state()
            return Verdict("clean", "CLEAN",
                           "envelope verified against fabric",
                           strand, checks=checks)

    # -- status ------------------------------------------------------------
    def status(self):
        return {"fabric_available": self.fabric_available,
                "fabric_path": self.fabric_path,
                "fabric_version_pin": FABRIC_VERSION_PIN,
                "source_id": self.source_id,
                "quarantined_strands": self.quarantined_strands(),
                "quarantine_total": len(self._state["quarantine_log"]),
                "seen_nonces": len(self._state["seen_nonces"]),
                "state_path": self.state_path}


# ---------------------------------------------------------------------------
# CLI (used by the Node Resilience Console; JSON in, verdict JSON out)
# ---------------------------------------------------------------------------

def _cli_check(args):
    layer = ImmuneLayer(args.state_dir, source_id=args.source_id,
                        fabric_path=args.fabric)
    with open(args.event_file, encoding="utf-8") as f:
        event = json.load(f)

    def _recompute(e):
        # Console contract: entry_hash = sha256 of the raw data string
        # (or of canonical JSON when data is not a string).
        data = e.get("data", "")
        raw = data if isinstance(data, str) else _canonical(data)
        return _sha256_hex(raw)

    chain_head = args.chain_head or None
    verdict = layer.detect_and_quarantine(
        chain_head, event,
        recompute_hash=_recompute if event.get("entry_hash") else None)
    print(json.dumps(verdict.to_dict(), sort_keys=True))
    return 0 if verdict.verdict == "clean" else (2 if verdict.verdict == "quarantined" else 3)


def _cli_status(args):
    layer = ImmuneLayer(args.state_dir, source_id=args.source_id,
                        fabric_path=args.fabric)
    print(json.dumps(layer.status(), sort_keys=True))
    return 0


def main(argv=None):
    p = argparse.ArgumentParser(prog="immune adapter")
    sub = p.add_subparsers(dest="cmd", required=True)
    c = sub.add_parser("check", help="check one event, print verdict JSON")
    c.add_argument("--state-dir", required=True)
    c.add_argument("--chain-head", default="")
    c.add_argument("--event-file", required=True)
    c.add_argument("--source-id", default="app")
    c.add_argument("--fabric", default=None)
    c.set_defaults(fn=_cli_check)
    s = sub.add_parser("status", help="print immune status JSON")
    s.add_argument("--state-dir", required=True)
    s.add_argument("--source-id", default="app")
    s.add_argument("--fabric", default=None)
    s.set_defaults(fn=_cli_status)
    args = p.parse_args(argv)
    return args.fn(args)


if __name__ == "__main__":
    sys.exit(main())
