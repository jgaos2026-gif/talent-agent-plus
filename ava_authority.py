"""AVA change authority — Talent Agent Plus (v1.1).

"When you can't" means AVA is the fallback operator when Rumi is
unavailable or lacks the access — NOT a bypass around John's
approval. Every AVA change goes through the six-layer gate, is
written to the audit ledger as a Decision Record, and stays within
authorized scope. John holds exception review (Amendment 13);
humans stay at the approval gates.

What AVA MAY do (allow-list — applied immediately, Decision Record
written, and the record mirrored to the shared braid chain as a
GOVERNANCE entry when the chain is reachable):
  * memory.write — write a memory entry to the shared braid chain.
  * task.add — add a secretary task.
  * call.schedule — schedule a call (log only, never live telephony).
  * call.script — draft a call script.
  * campaign.draft — draft a campaign post (draft only, never posted live).
  * message.draft — draft a message.
  * production.note — add a production note.
  * content.fix — propose a fix to public sales-page copy. The apps
    serve copy from files, so this cannot be applied at runtime: it
    is recorded as pending-human for John/Rumi to apply. That is a
    real queue, not a silent drop.

What AVA may NEVER do (refusals — coded in, the refusal itself is
recorded as a Decision Record, the action never runs):
  * money — record a payment, move money, collect, clear, pay a cut.
    Money moves only at human approval gates.
  * prices — change any price, tier, package, or discount code.
    Prices are John's; they never change by AVA.
  * sign — sign anything. Only the local system signs; the apps
    verify, they never sign.
  * deliver — release clean files / deliverables. Clean files
    release only after final payment + proof approval, by a human.
  * cancel — cancel an order. Destructive; human only.
  * trial — claim a trial. Trial policy is one time per email ever,
    owner-gated.
  * code — edit code, files, or service config at runtime. Recorded
    and routed to John/Rumi.
  * room — anything touching the owner's room. Refused, always.
  * anything else — an unknown change kind is refused, never
    applied on a guess.

A Decision Record is written for EVERY request — applied, refused,
failed (the applier raised), or pending-human. Nothing is silently
dropped. The ledger is in-memory in v1 (same v1 limit as the rest
of the app); the shared chain is the durable copy of the record
when reachable. The record never contains a key, a password, or
room content.
"""

import time
import uuid

ACTOR = "ava"

# kind -> description. The server wires each kind to an applier
# callable (token, payload) -> result.
ALLOWED = {
    "memory.write": "Write a memory entry to the shared braid chain.",
    "task.add": "Add a secretary task.",
    "call.schedule": "Schedule a call (log only, never live telephony).",
    "call.script": "Draft a call script.",
    "campaign.draft": "Draft a campaign post (draft only, never posted live).",
    "message.draft": "Draft a message.",
    "production.note": "Add a production note.",
    "content.fix": "Propose a fix to public sales-page copy (queued for a human to apply).",
}

# kind -> refusal reason. Checked before the allow-list.
REFUSED = {
    "money.move": "Money moves only at human approval gates — AVA never moves money.",
    "payment.record": "Recording a payment is money — human approval gate only.",
    "booking.collect": "Collecting a booking is money — human approval gate only.",
    "merch.clear": "Clearing a merch order splits money — human approval gate only.",
    "booking.pay-cut": "Paying a cut is money — human approval gate only.",
    "release": "Approving or releasing a release stays at the human approval gate.",
    "price.change": "Prices are John's — AVA never changes a price, tier, package, or discount.",
    "tier.change": "Tiers are prices — AVA never changes them.",
    "discount.change": "Discount codes are prices — AVA never changes them.",
    "sign": "AVA never signs anything — only the local system signs; the apps verify.",
    "signature": "AVA never signs anything — only the local system signs; the apps verify.",
    "deliver": "Releasing clean files / deliverables stays at the human approval gate.",
    "order.deliver": "Clean files release only after final payment + proof approval, by a human.",
    "order.cancel": "Cancelling an order is destructive — human only.",
    "trial.claim": "Trial claims are owner-gated, one time per email ever.",
    "code.change": "AVA does not edit code, files, or service config at runtime — routed to John/Rumi.",
    "file.change": "AVA does not edit code, files, or service config at runtime — routed to John/Rumi.",
    "config.change": "AVA does not edit code, files, or service config at runtime — routed to John/Rumi.",
    "room": "Anything touching the owner's room is refused, always.",
}

# States an AVA order.state change may target. DELIVERED releases
# clean files and CANCELLED is destructive — both stay human-only.
ORDER_STATE_ALLOWED = ("IN_DESIGN", "PROOF_SENT")


class AvaAuthority:
    """Governed change requests for AVA as fallback operator.

    appliers: {kind: callable(token, payload) -> result}. The
    "memory.write" kind is handled here (via the braid), not by an
    applier. braid may be None (authority still governs and records
    locally; the chain mirror is then skipped and noted). allowed:
    this app's allow-list (kind -> description); the default is the
    module ALLOWED map. A kind is applied only if it is in this
    app's allow-list AND has an applier (or is memory.write /
    content.fix, handled here)."""

    def __init__(self, braid=None, appliers=None, allowed=None):
        self.braid = braid
        self.appliers = dict(appliers or {})
        self.allowed = dict(allowed) if allowed is not None else dict(ALLOWED)
        self._ledger = []

    def decisions(self):
        return [dict(d) for d in self._ledger]

    def _record(self, kind, target, status, reason, result=None,
                gate_layer=None):
        rec = {"change_id": uuid.uuid4().hex, "kind": kind,
               "target": target, "status": status, "reason": reason,
               "gate_layer": gate_layer, "actor": ACTOR,
               "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
               "result": result}
        self._ledger.append(rec)
        self._mirror_decision(rec)
        return rec

    def _mirror_decision(self, rec):
        """Mirror a Decision Record to the shared chain as a
        GOVERNANCE entry, best-effort. A chain failure never blocks
        the decision and never loses the local record — it is noted
        on the record itself."""
        if self.braid is None:
            rec["chain_mirror"] = "skipped: no braid client"
            return
        try:
            from ava_braid import new_entry
            text = ("AVA decision %s: %s on %s — %s"
                    % (rec["change_id"][:12], rec["kind"], rec["target"],
                       rec["status"]))
            entry = new_entry(thread_id="ava-decisions",
                              cycle_id="change-" + rec["change_id"][:12],
                              division="GOVERNANCE", role="ava", text=text,
                              previous_hash=self.braid.local_head)
            self.braid.write(entry)
            rec["chain_mirror"] = "mirrored: " + entry["entry_id"][:12] + "…"
        except Exception as e:  # noqa: BLE001 - best-effort mirror
            rec["chain_mirror"] = "failed: %s" % (type(e).__name__,)

    def request_change(self, kind, target, payload=None, token=None,
                       actor=ACTOR):
        """Ask AVA to make a change. Returns the Decision Record.
        Nothing here ever raises for a refused kind — the refusal IS
        the result, recorded in the ledger."""
        payload = payload or {}
        if actor != ACTOR:
            return self._record(kind, target, "refused",
                                "only AVA acts through this authority")
        if kind in REFUSED:
            return self._record(kind, target, "refused", REFUSED[kind])
        if kind not in self.allowed:
            return self._record(kind, target, "refused",
                                "unknown change kind %r — refused, never applied on a guess"
                                % (kind,))
        if kind == "content.fix":
            # Allowed in principle, not applicable at runtime (copy
            # lives in files). Queued for a human — never dropped.
            return self._record(kind, target, "pending-human",
                                "public copy lives in files: recorded for John/Rumi to apply")
        if kind == "memory.write":
            return self._apply_memory_write(target, payload)
        if kind == "order.state":
            state = (payload or {}).get("state")
            if state not in ORDER_STATE_ALLOWED:
                return self._record(
                    kind, target, "refused",
                    "order.state may only target IN_DESIGN or PROOF_SENT "
                    "(%r would release files or destroy the order — human only)"
                    % (state,))
        applier = self.appliers.get(kind)
        if applier is None:
            return self._record(kind, target, "failed",
                                "no applier wired for %r in this app" % (kind,))
        try:
            result = applier(token, payload)
        except Exception as e:  # noqa: BLE001 - failure is a record
            return self._record(kind, target, "failed",
                                "applier raised %s: %s" % (type(e).__name__, e))
        return self._record(kind, target, "applied",
                            self.allowed[kind], result=result)

    def _apply_memory_write(self, target, payload):
        if self.braid is None:
            return self._record("memory.write", target, "failed",
                                "no braid client wired in this app")
        try:
            from ava_braid import new_entry
            entry = new_entry(
                thread_id=(payload or {}).get("thread_id") or "ava-notes",
                cycle_id=(payload or {}).get("cycle_id") or "note-1",
                division=(payload or {}).get("division") or "MEMORY",
                role="ava", text=(payload or {}).get("text") or "",
                previous_hash=self.braid.local_head,
                evidence_hash=(payload or {}).get("evidence_hash"))
            written = self.braid.write(entry)
            return self._record("memory.write", target, "applied",
                                self.allowed["memory.write"],
                                result={"entry_id": written["entry_id"],
                                        "entry_hash": written["entry_hash"]})
        except Exception as e:  # noqa: BLE001 - failure is a record
            layer = getattr(e, "layer", None)
            return self._record("memory.write", target, "failed",
                                "braid write failed: %s" % (e,),
                                gate_layer=layer)
