"""AVA shared-memory braid client — Talent Agent Plus (v1.1).

Connects this app's AVA instance to the ONE shared AVA memory: one
identity `ava`, one hash-chained memory every instance reads and
writes, she lives in the Stitch. Design: AVA-UNIFIED-DESIGN.md
(2026-11-05); migration supabase/migrations/002_ava_unified.sql
(identical copy — apply it in the Supabase dashboard; see below).

One identity (public by design — fingerprint, never a private key):
  v2 resident `ava`, v3 key `sb-104d8a7cea512393092a90048ef9cc73`,
  Ed25519 fingerprint
  `104d8a7cea512393092a90048ef9cc73b109c00043315532a1bf8530668c9500`.
  The private key lives ONLY on the local VM; this app VERIFIES, it
  never signs, and the key never enters Supabase, code, chat, or
  memory. This instance writes as source `talent-agent-plus`.

One hash formula (design §3 — the same entry in every store only
when entry_id and entry_hash match byte-for-byte):
  entry_id   = sha256(canonical_json({thread_id, cycle_id, division,
               role, text, timestamp}))
  entry_hash = sha256(canonical_json(entry without entry_hash))
  canonical_json = json.dumps(obj, sort_keys=True, ensure_ascii=False)
  — keys sorted, ", " and ": " separators. The full entry's sorted
  keys: cycle_id, division, entry_id, evidence_hash, previous_hash,
  role, self_certified (false), stage ("WARM"), text, thread_id,
  timestamp, trust_state ("PROVISIONAL").

Write discipline (design §4): Supabase FIRST (assigns the chain
position, verifies the hash), then mirror verbatim locally. The
local mirror is NEVER ahead of Supabase. Sync pulls in seq order;
a pulled entry whose previous_hash does not equal the local head
STOPS the sync and reports the divergence — never silently repair,
never re-hash, never drop.

Six-layer gate — every write passes it, locally first (this module)
and then in the database (ava.append_memory). A refusal names the
failed layer: identity, schema, crypto, braid, transaction, audit.

Owner's-room rule (design §7): NOTHING from the owner's room ever
enters this chain. The chain holds AVA's own memory (facts,
corrections, decisions, preferences about the work and herself) —
never per-person private content and never room content.

Connection state — honest, never claimed:
  * "blocked"   — SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY not set
    here, or the URL is not https. Nothing is attempted.
  * "pending"   — configured, but the chain has not been verified
    (not yet checked, or unreachable). The migration may also be
    unapplied — applying it is a Supabase-dashboard step (John's).
  * "connected" — ava_verify_memory_chain succeeded against the
    live jga-apps project. Only then is a write→recall across apps
    proven live.
  This workspace holds no service-role key, so the state here is
  "blocked" until John's env/key step. The Render services already
  hold SUPABASE_URL + service-role key (Nov 5 record) — there the
  state is "pending" until the migration is applied and the chain
  verifies. The live proof (write in one app, recall in another
  with the same entry_id and entry_hash) is a follow-up, not
  claimed here.

Secrets: SUPABASE_URL and SUPABASE_SERVICE_ROLE_KEY come from the
environment ONLY. Never hardcoded, never logged, never in an error
message. Stdlib only (urllib), same pattern as supabase_store.py.
A `request_fn` transport may be injected for tests; production
always uses urllib over HTTPS.
"""

import hashlib
import json
import os
import re
import sys
import tempfile
import urllib.error
import urllib.request

SOURCE = "talent-agent-plus"

AVA_V2_RESIDENT = "ava"
AVA_V3_KEY_ID = "sb-104d8a7cea512393092a90048ef9cc73"
AVA_FINGERPRINT = ("104d8a7cea512393092a90048ef9cc73"
                   "b109c00043315532a1bf8530668c9500")
AVA_HOME_HAVEN = "StitchBridge v2 127.0.0.1:8471 / v3 127.0.0.1:8473 (private, local-only)"

DIVISIONS = ("EXECUTION", "MEMORY", "VERIFICATION", "EVIDENCE", "RECOVERY", "GOVERNANCE")
ROLES = ("user", "ava", "system")
SOURCES = ("ava-merged", "talent-agent-plus", "jays-graphic-arts")
GENESIS = "GENESIS"

IDENTITY = {"v2_resident": AVA_V2_RESIDENT, "v3_key_id": AVA_V3_KEY_ID,
            "fingerprint": AVA_FINGERPRINT, "home_haven": AVA_HOME_HAVEN}

_RPC_TIMEOUT = 10.0
_GATE_RE = re.compile(r"AVA_GATE_REFUSED layer=([a-z]+)")
_HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


# -- immune layer (fabric v4.1.1 detection + quarantine) -----------------
# The adapter reads the chain head and verifies a proposed write; it
# NEVER writes the chain. Detections surface here as GateRefused
# ("immune") and are recorded as Decision Records by ava_authority.
# Absent adapter -> the six-layer gate still runs on its own.

def _load_immune_adapter():
    candidates = [os.environ.get("JGA_IMMUNE_ADAPTER_DIR"),
                  os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "..", "..", "bct", "integrity-fabric-v4",
                               "integration"),
                  os.path.expanduser("~/workspace/bct/integrity-fabric-v4"
                                     "/integration"),
                  os.path.join(os.path.dirname(os.path.abspath(__file__)),
                               "immune")]
    for c in candidates:
        if c and os.path.isfile(os.path.join(c, "adapter.py")):
            if c not in sys.path:
                sys.path.insert(0, c)
            try:
                import adapter as _adapter  # noqa: E402
                return _adapter
            except Exception:
                return None
    return None


_ADAPTER = _load_immune_adapter()


def _immune_state_dir(explicit=None):
    """Durable immune state needs a durable path. Default is a
    per-process temp dir: on Render the filesystem is ephemeral, so
    cross-restart replay persistence needs JGA_IMMUNE_STATE_DIR set
    to durable storage (or immune_data_dir passed in)."""
    if explicit:
        return explicit
    env = os.environ.get("JGA_IMMUNE_STATE_DIR")
    if env:
        return env
    return tempfile.mkdtemp(prefix="tap-immune-")


class AvaBraidError(Exception):
    """A braid call failed. The message never contains a key."""


class GateRefused(AvaBraidError):
    """A write was refused; `layer` names the failed gate layer."""

    def __init__(self, layer, detail=""):
        self.layer = layer
        super().__init__("gate refused layer=%s %s" % (layer, detail))


class NotConfigured(AvaBraidError):
    """SUPABASE_URL / SUPABASE_SERVICE_ROLE_KEY missing or not https."""


# -- canonical hash (ONE formula, Python and SQL identical) -----------

def canonical_json(obj):
    return json.dumps(obj, sort_keys=True, ensure_ascii=False)


def compute_entry_id(thread_id, cycle_id, division, role, text, timestamp):
    preimage = {"cycle_id": cycle_id, "division": division, "role": role,
                "text": text, "thread_id": thread_id, "timestamp": timestamp}
    return hashlib.sha256(canonical_json(preimage).encode("utf-8")).hexdigest()


def compute_entry_hash(entry):
    full = {"cycle_id": entry["cycle_id"], "division": entry["division"],
            "entry_id": entry["entry_id"],
            "evidence_hash": entry.get("evidence_hash"),
            "previous_hash": entry["previous_hash"], "role": entry["role"],
            "self_certified": False, "stage": "WARM", "text": entry["text"],
            "thread_id": entry["thread_id"], "timestamp": entry["timestamp"],
            "trust_state": "PROVISIONAL"}
    return hashlib.sha256(canonical_json(full).encode("utf-8")).hexdigest()


def new_entry(thread_id, cycle_id, division, role, text, previous_hash,
              evidence_hash=None, timestamp=None):
    """Build a complete entry (entry_id + entry_hash filled in). The
    caller supplies previous_hash = the current chain head (or
    GENESIS for the first entry)."""
    import datetime
    ts = timestamp or datetime.datetime.now(datetime.timezone.utc).strftime(
        "%Y-%m-%dT%H:%M:%SZ")
    entry = {"thread_id": thread_id, "cycle_id": cycle_id,
             "division": division, "role": role, "text": text,
             "timestamp": ts, "evidence_hash": evidence_hash,
             "previous_hash": previous_hash}
    entry["entry_id"] = compute_entry_id(
        thread_id, cycle_id, division, role, text, ts)
    entry["entry_hash"] = compute_entry_hash(entry)
    return entry


# -- six-layer gate (local mirror of ava.append_memory) ----------------

def gate_entry(entry, *, head, known_entry_ids, source=SOURCE,
               check_head=True):
    """Check one entry against the six layers, in order. Returns
    (True, None, "") or (False, layer, reason). The database runs
    the same gate again — a local pass is necessary, never
    sufficient on its own. check_head=False skips the previous_hash
    comparison: the shared chain's head is the authority for that
    check, and the local mirror may lag behind it (see write())."""
    e = entry or {}
    # 1. identity — division known, source known, thread named.
    if e.get("division") not in DIVISIONS:
        return False, "identity", "unknown division %r" % (e.get("division"),)
    if source not in SOURCES:
        return False, "identity", "unknown source %r" % (source,)
    if not e.get("thread_id"):
        return False, "identity", "empty thread_id"
    # 2. schema — role, text bounds, no NUL byte, ids well-formed.
    if e.get("role") not in ROLES:
        return False, "schema", "unknown role %r" % (e.get("role"),)
    text = e.get("text")
    if not isinstance(text, str) or not (1 <= len(text) <= 100000):
        return False, "schema", "text length out of bounds"
    if "\x00" in text:
        return False, "schema", "text contains a NUL byte"
    if not e.get("cycle_id"):
        return False, "schema", "empty cycle_id"
    if not e.get("timestamp"):
        return False, "schema", "empty timestamp"
    if not _HEX64_RE.match(e.get("entry_id") or ""):
        return False, "schema", "entry_id not 64 hex chars"
    if not _HEX64_RE.match(e.get("entry_hash") or ""):
        return False, "schema", "entry_hash not 64 hex chars"
    # 3. crypto — entry_id and entry_hash recomputed; previous_hash
    #    must equal the chain head.
    if compute_entry_id(e["thread_id"], e["cycle_id"], e["division"],
                        e["role"], e["text"], e["timestamp"]) != e["entry_id"]:
        return False, "crypto", "entry_id mismatch"
    if compute_entry_hash(e) != e["entry_hash"]:
        return False, "crypto", "entry_hash mismatch"
    if check_head and e.get("previous_hash") != head:
        return False, "crypto", "previous_hash does not match chain head"
    # 4. braid — thread/cycle linkage present.
    if not e.get("thread_id") or not e.get("cycle_id"):
        return False, "braid", "thread/cycle linkage missing"
    # 5. transaction — entry_id unique.
    if e["entry_id"] in (known_entry_ids or set()):
        return False, "transaction", "entry_id already present"
    # 6. audit — the insert itself is the audit record.
    return True, None, ""


def entry_to_rpc_params(entry, source=SOURCE):
    """Map an entry to the ava_append_memory parameters."""
    if source not in SOURCES:
        raise ValueError("unknown source: %s" % source)
    return {
        "p_entry_id": entry["entry_id"],
        "p_timestamp": entry.get("timestamp"),
        "p_thread_id": entry["thread_id"],
        "p_cycle_id": entry["cycle_id"],
        "p_division": entry["division"],
        "p_role": entry["role"],
        "p_text": entry["text"],
        "p_evidence_hash": entry.get("evidence_hash"),
        "p_previous_hash": entry["previous_hash"],
        "p_entry_hash": entry["entry_hash"],
        "p_source": source,
    }


def normalize_row(row):
    """Map a Supabase ava.memories row to the local entry shape."""
    return {
        "entry_id": row["entry_id"],
        "timestamp": row.get("timestamp_text") or row.get("timestamp"),
        "thread_id": row["thread_id"],
        "cycle_id": row["cycle_id"],
        "division": row["division"],
        "role": row["role"],
        "text": row["text"],
        "evidence_hash": row.get("evidence_hash"),
        "trust_state": "PROVISIONAL",
        "self_certified": False,
        "previous_hash": row["previous_hash"],
        "stage": "WARM",
        "entry_hash": row["entry_hash"],
        "_source": row.get("source"),
        "_seq": row.get("seq"),
    }


class AvaBraid:
    """PostgREST client for the shared `ava` memory chain, plus the
    local verbatim mirror. Fail-safe: never raises on initialize,
    never logs a key, never retries in a loop."""

    def __init__(self, url=None, key=None, source=SOURCE, request_fn=None,
                 immune_data_dir=None):
        self._url = (url if url is not None
                     else (os.environ.get("SUPABASE_URL") or "").strip()).rstrip("/")
        self._key = (key if key is not None
                     else (os.environ.get("SUPABASE_SERVICE_ROLE_KEY") or "").strip())
        self.source = source
        self._request_fn = request_fn
        self._state = "blocked" if not self.configured else "pending"
        self._state_reason = ("Supabase URL/key not configured"
                              if not self.configured else "not yet verified")
        # Local verbatim mirror (v1, in-memory): the shared chain is
        # the durable store; this is only a cache, never ahead of it.
        self._local = {}
        self._local_head = GENESIS
        # Immune layer: detection + quarantine on the write path.
        self.immune = None
        self.immune_error = None
        if _ADAPTER is not None:
            try:
                self.immune = _ADAPTER.ImmuneLayer(
                    _immune_state_dir(immune_data_dir), source_id=source)
            except Exception as e:  # noqa: BLE001 - degraded, not fatal
                self.immune_error = "%s: %s" % (type(e).__name__, e)

    @classmethod
    def from_env(cls, source=SOURCE):
        return cls(source=source)

    @property
    def configured(self):
        return bool(self._url and self._key
                    and self._url.startswith("https://"))

    @property
    def local_head(self):
        return self._local_head

    @property
    def local_entries(self):
        return dict(self._local)

    def status(self):
        """Connection state — no network I/O. Call initialize() to
        (re)check the live chain."""
        return {"source": self.source, "configured": self.configured,
                "state": self._state, "reason": self._state_reason,
                "identity": dict(IDENTITY),
                "local_entries": len(self._local),
                "local_head": self._local_head,
                "immune": (self.immune.status() if self.immune is not None
                           else {"available": False,
                                 "error": self.immune_error})}

    def _headers(self):
        return {"apikey": self._key,
                "Authorization": "Bearer " + self._key,
                "Content-Type": "application/json"}

    def _request(self, method, path, body=None, timeout=_RPC_TIMEOUT):
        if not self.configured:
            raise NotConfigured("Supabase URL/key not configured")
        if self._request_fn is not None:
            return self._request_fn(method, path, body)
        data = json.dumps(body).encode("utf-8") if body is not None else None
        req = urllib.request.Request(self._url + path, data=data,
                                     headers=self._headers(), method=method)
        try:
            with urllib.request.urlopen(req, timeout=timeout) as resp:
                raw = resp.read().decode("utf-8")
                return resp.status, json.loads(raw) if raw.strip() else {}
        except urllib.error.HTTPError as e:
            detail = e.read().decode("utf-8", errors="replace")[:300]
            raise AvaBraidError(
                "Supabase HTTP %s on %s: %s" % (e.code, path, detail))
        except Exception as e:  # noqa: BLE001 - fail safe, short message
            raise AvaBraidError(
                "Supabase request failed on %s: %s" % (path, type(e).__name__))

    def _rpc(self, name, params=None):
        _, payload = self._request("POST", "/rest/v1/rpc/" + name,
                                   body=params or {})
        return payload

    # -- health -------------------------------------------------------
    def initialize(self):
        """Verify the live chain once. True = connected. False on any
        failure (unconfigured, unreachable, migration unapplied);
        never raises, never logs a key."""
        if not self.configured:
            self._state = "blocked"
            self._state_reason = "Supabase URL/key not configured in this environment"
            return False
        try:
            result = self.verify_chain()
            if isinstance(result, dict) and result.get("ok"):
                self._state = "connected"
                self._state_reason = ("chain verified: %s entries, state %s"
                                      % (result.get("entries"), result.get("state")))
                return True
            self._state = "pending"
            self._state_reason = "chain verifier did not report ok: %s" % (result,)
            return False
        except AvaBraidError as e:
            self._state = "pending"
            self._state_reason = str(e)
            return False

    # -- reads --------------------------------------------------------
    def verify_chain(self):
        return self._rpc("ava_verify_memory_chain")

    def get_identity(self):
        return self._rpc("ava_get_identity")

    def recall_memory(self, thread_id=None, cycle_id=None, division=None,
                      limit=20):
        rows = self._rpc("ava_recall_memory", {
            "p_thread_id": thread_id,
            "p_cycle_id": cycle_id,
            "p_division": division,
            "p_limit": max(1, min(int(limit), 100)),
        })
        if not isinstance(rows, list):
            raise AvaBraidError("ava_recall_memory did not return a list")
        return [normalize_row(r) for r in rows]

    def recall(self, **kw):
        """Recall reads the SHARED chain first (design §6). If the
        chain cannot be reached, fall back to the local mirror and
        say so — the caller must not mistake local for shared."""
        try:
            rows = self.recall_memory(**kw)
            return {"source": "shared", "entries": rows}
        except AvaBraidError as e:
            return {"source": "local-mirror", "entries": list(self._local.values()),
                    "note": "shared chain unreachable: %s" % (e,)}

    # -- writes -------------------------------------------------------
    def append_memory(self, entry):
        """Write one entry to the shared chain. Returns the entry_hash.
        Raises GateRefused (layer named) when the database gate
        refuses. Stores nothing locally — the caller mirrors verbatim
        after a successful return."""
        try:
            result = self._rpc("ava_append_memory",
                               entry_to_rpc_params(entry, self.source))
        except AvaBraidError as e:
            m = _GATE_RE.search(str(e))
            if m:
                raise GateRefused(m.group(1))
            raise
        if not isinstance(result, str) or len(result) != 64:
            raise AvaBraidError("ava_append_memory returned no entry hash")
        return result

    def _mirror_local(self, entry):
        """Gated verbatim append to the local mirror. The entry is
        stored exactly as the shared chain returned it — never
        re-hashed. Returns (ok, failed_layer)."""
        ok, layer, _ = gate_entry(entry, head=self._local_head,
                                  known_entry_ids=set(self._local),
                                  source=self.source)
        if not ok:
            return False, layer
        self._local[entry["entry_id"]] = dict(entry)
        self._local_head = entry["entry_hash"]
        return True, None

    def write(self, entry):
        """Write discipline in one call: local six-layer gate (the
        previous_hash check is the SHARED chain's job — the local
        mirror may lag behind it), then Supabase FIRST, then mirror
        verbatim locally. If the Supabase write fails, nothing is
        stored locally. If the local mirror is behind, it syncs from
        the shared chain first and retries; if it still cannot mirror
        (divergence), the shared write stands and the entry is
        returned with a local_mirror note — the shared chain is the
        durable store, the mirror is only a cache. Returns the entry.

        The immune layer runs BEFORE the gate: a tampered/forged entry
        quarantines its strand and is refused as layer "immune". An
        entry already in the local mirror is refused here as the
        gate's "transaction" layer (existing behaviour) so a benign
        local duplicate never quarantines a strand; the immune replay
        check then covers restarts, where the mirror is empty. The
        linkage check is skipped (chain_head None): the local mirror
        may lag, and the shared chain's gate is authoritative for
        previous_hash."""
        e = entry or {}
        if e.get("entry_id") in self._local:
            raise GateRefused("transaction", "entry_id already present")
        if self.immune is not None:
            verdict = self.immune.detect_and_quarantine(
                None,
                {"strand": e.get("thread_id") or "unknown",
                 "entry_id": e.get("entry_id"),
                 "entry_hash": e.get("entry_hash"),
                 "previous_hash": e.get("previous_hash"),
                 "data": e.get("text") or "",
                 "nonce": e.get("entry_id"),
                 "source_id": self.source},
                recompute_hash=lambda ev: compute_entry_hash(entry))
            if not verdict.ok:
                raise GateRefused("immune", verdict.reason)
        ok, layer, reason = gate_entry(entry, head=self._local_head,
                                       known_entry_ids=set(self._local),
                                       source=self.source, check_head=False)
        if not ok:
            raise GateRefused(layer, reason)
        entry_hash = self.append_memory(entry)
        if entry_hash != entry.get("entry_hash"):
            raise AvaBraidError("shared chain returned a different entry hash")
        mirrored, failed_layer = self._mirror_local(entry)
        if not mirrored:
            # Local mirror is behind another instance's writes: catch
            # up from the shared chain, then retry the mirror once.
            try:
                self.sync_from_shared()
            except AvaBraidError:
                pass
            if entry["entry_id"] in self._local:
                return entry  # the sync itself mirrored it verbatim
            mirrored, failed_layer = self._mirror_local(entry)
        if not mirrored:
            entry = dict(entry)
            entry["_local_mirror"] = ("behind: local mirror refused layer=%s"
                                      % (failed_layer,))
        return entry

    def sync_from_shared(self, limit=100):
        """Pull shared entries in seq order; append each one missing
        locally through the gated verbatim path. Stops at the first
        failure (e.g. a previous_hash that does not match the local
        head = chain divergence) and reports it. Never silently
        repairs, never re-hashes, never drops."""
        rows = self.recall_memory(limit=limit)
        synced = 0
        already = 0
        for entry in rows:
            if entry["entry_id"] in self._local:
                already += 1
                continue
            ok, layer = self._mirror_local(entry)
            if not ok:
                return {"ok": False, "synced": synced,
                        "already_present": already,
                        "stopped_at": entry["entry_id"],
                        "failed_layer": layer,
                        "state": "STOPPED_DIVERGENCE"}
            synced += 1
        return {"ok": True, "synced": synced, "already_present": already,
                "state": "SYNCED"}
