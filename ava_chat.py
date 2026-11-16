"""AVA public chat — shared local brain for the Render storefronts (v1.0, stdlib only).

A visitor asks AVA about the work on the public page — packages/plans,
how ordering works, the proof behind it — and AVA answers from the
public facts the server hands her (the app's own catalog/tiers, never
a hardcoded price list). No sign-in is needed to ask a question.

What the brain is, honestly:
  * A built-in LOCAL brain: keyword answers over the app's public
    facts. No live model key, no external call, no Gemini anywhere
    in these Render apps — every reply is labeled "AVA — local brain".
  * The shared-memory braid is consulted read-only: when the chain is
    configured, a recall checks it is actually reachable; the reply
    NEVER carries recalled entry text, counts, or IDs — only whether
    the shared memory is connected. Until the Supabase migration is
    applied the state is "not connected yet", and the reply says so.

What the chat may NEVER do (Amendment 13, coded in ava_authority.py):
  * Money, prices, tiers, discounts, releases/deliveries, cancellations,
    trial claims, signing, code/config changes, and anything touching
    the owner's room are REFUSED. The refusal goes through
    AUTHORITY.request_change so it is written as a Decision Record;
    the action never runs. The public reply says what happened in
    plain words and what to do instead — except a probe for anything
    private, which gets a generic "I don't have access to that." with
    no confirmation of anything (no detail, no count, no mention of
    what was probed for).
  * Questions about how to pay, what things cost, or how the trial
    works are ANSWERED from the public facts — they are questions,
    not actions. Only a demand to DO the thing is refused.
  * The chat writes nothing to the shared chain and never shows a
    Decision Record, a problem, or owner-only data to a visitor.
"""

import re

BRAIN_LABEL = "AVA — local brain"
MAX_MESSAGE_CHARS = 500

# Probes for anything private: access/control targets only. Asking who
# owns the business is a public question (answered from the facts);
# asking for the room, a password, or a console is a probe and is
# refused with no confirmation of anything.
_ROOM_PATTERNS = (
    "owner's room", "owners room", "owner room", "owner's password",
    "owner password", "owner's login", "owner login", "owner console",
    "owner portal", "owner dashboard", "owner's dashboard",
    "admin password", "admin login", "admin console",
    "private room", "hidden room", "secret room", "hidden console",
    "backdoor", "owner's pin", "owner pin",
)

# A message phrased as a question (starts with a question word) is
# answered from the facts — except cancel/deliver/trial/sign/code/
# room, which are owner-only actions in any phrasing.
_QUESTION_START = re.compile(
    r"^\s*(how|what|when|where|why|which|do you|does|is there|are there|"
    r"how much|how many|can i|can we)\b", re.I)


def _has(text, *words):
    return any(w in text for w in words)


def _word(text, *words):
    """Whole-word match — "hi" must not fire inside "this", "how"
    must not fire inside "show", "plan" must not fire inside
    "explain", "call" must not fire inside "recall"."""
    return any(re.search(r"\b" + re.escape(w) + r"\b", text) for w in words)


class AvaChat:
    """Public AVA chat for one storefront.

    authority: the app's AvaAuthority (refusals become Decision Records).
    braid: the app's AvaBraid (read-only state check only).
    facts: dict built by the server from the app's own public data —
        app, contact, offerings_title, offerings, flow, proof, trial,
        discounts, pay, extra, extra_keywords.
    """

    def __init__(self, authority, braid, facts):
        self.authority = authority
        self.braid = braid
        self.facts = facts or {}
        self._refused = set()
        try:
            from ava_authority import REFUSED as _REFUSED
            self._refused = set(_REFUSED)
        except Exception:
            self._refused = set()

    # -- shared-memory state (read-only, honest) ---------------------
    def shared_memory_state(self):
        """Whether the shared memory is connected — never any entry
        text, counts, or IDs. A configured chain gets a real recall
        to check it is actually reachable."""
        state = "blocked"
        try:
            state = (self.braid.status() or {}).get("state") or "blocked"
        except Exception:
            state = "blocked"
        if state == "connected":
            try:
                res = self.braid.recall(limit=1)
                if isinstance(res, dict) and res.get("source") == "shared":
                    return "connected"
                return "connected, but the shared chain is unreachable right now"
            except Exception:
                return "connected, but the shared chain is unreachable right now"
        if state == "pending":
            return "connecting — not live yet"
        return ("not connected yet — the shared memory turns on once "
                "the migration is applied in the Supabase dashboard")

    # -- refusals -----------------------------------------------------
    def _refuse(self, kind, reply):
        """Record the refusal as a Decision Record, then return the
        public reply. The record carries kind + target + the coded
        refusal reason; the visitor's message is never stored."""
        rec = self.authority.request_change(
            kind, "public-chat", {"source": "public-chat"})
        return {"ok": True, "reply": reply, "brain": BRAIN_LABEL,
                "shared_memory": self.shared_memory_state(),
                "action": "refused",
                "decision": {"change_id": rec.get("change_id"),
                             "kind": rec.get("kind"),
                             "status": rec.get("status")}}

    def _answer(self, reply):
        return {"ok": True, "reply": reply, "brain": BRAIN_LABEL,
                "shared_memory": self.shared_memory_state(),
                "action": "answered", "decision": None}

    # -- main entry ---------------------------------------------------
    def answer(self, message):
        text = "" if message is None else str(message)
        raw = text.strip()
        if not raw:
            raise ValueError("tell AVA what to ask — the message was empty")
        if len(raw) > MAX_MESSAGE_CHARS:
            raise ValueError("keep it under 500 characters")
        msg = re.sub(r"\s+", " ", raw.lower())
        contact = self.facts.get("contact") or ""
        is_question = bool(_QUESTION_START.match(msg))

        # 1. Private probes — refused first, generic reply, no detail.
        if _has(msg, *_ROOM_PATTERNS):
            return self._refuse("room", "I don't have access to that.")

        # 2. Owner-only actions, in any phrasing.
        if "cancel" in msg and _has(msg, "order", "booking", "my", "the"):
            return self._refuse(
                "order.cancel",
                "I can't cancel an order here — cancelling stays with the "
                "owner. " + contact)
        if _has(msg, "release my", "release the", "deliver my",
                "deliver the", "clean files", "send me the files",
                "send my files", "give me my files"):
            return self._refuse(
                "order.deliver",
                "I can't release files here. Clean files release only "
                "after final payment and proof approval, by the owner. "
                + contact)
        if _has(msg, "approve my release", "approve the release"):
            kind = "release" if "release" in self._refused else "order.deliver"
            return self._refuse(
                kind,
                "I can't approve or release anything here — releases stay "
                "with the owner. " + contact)
        if ("claim" in msg and "trial" in msg) or _has(
                msg, "start my trial", "start the trial",
                "give me the trial", "activate my trial"):
            return self._refuse(
                "trial.claim",
                "I can't claim a trial here — claim it from the trial box "
                "on this page (7 days, one time per email, ever). If it "
                "says it is already claimed, that email has used its one "
                "trial.")
        if _has(msg, "sign the", "sign this", "sign a contract",
                "sign my", "sign it"):
            return self._refuse(
                "sign",
                "I never sign anything — only the local system signs, and "
                "this app only verifies.")
        if _has(msg, "change the code", "edit the site", "edit the code",
                "change the config", "change the settings",
                "update the site", "fix the site"):
            return self._refuse(
                "code.change",
                "I don't change code, files, or settings from chat — "
                "that's routed to John and Rumi.")

        # 3. Demands to change a price or apply a discount.
        if _has(msg, "change the price", "lower the price",
                "raise the price", "make it cheaper", "reduce the price",
                "change the cost", "change my price"):
            return self._refuse(
                "price.change",
                "I can't change prices — they're John's, and they never "
                "change through chat. The prices on this page are the "
                "prices.")
        if _has(msg, "give me a discount", "apply a discount",
                "apply the code", "give me a code", "get a discount",
                "get me a discount", "discount for me"):
            return self._refuse(
                "discount.change",
                "I can't apply or change a discount here. "
                + (self.facts.get("discounts") or ""))

        # 4. Demands to take or record a payment — only when it is a
        # demand, not a question ("how do I pay" is answered below).
        if not is_question and _has(
                msg, "pay my", "pay the", "pay this", "charge my",
                "charge me", "take my payment", "take my card",
                "collect my", "record my payment", "record the payment",
                "i paid", "i've paid", "i have paid", "payment sent",
                "pay now", "pay for my order", "to pay"):
            return self._refuse(
                "payment.record",
                "I can't take or record a payment here. Payments go "
                "through the Stripe links on the order page, and they're "
                "recorded once Stripe confirms. If you paid and it's not "
                "showing, " + contact)

        # 5. Questions, answered from the public facts.
        if re.fullmatch(r"(hi|hello|hey|good morning|good afternoon)[!?.]*",
                        msg):
            return self._answer(
                "Hi, I'm AVA — the assistant that runs this store. Ask me "
                "about the %s, how ordering works, or the proof behind "
                "the work." % (self.facts.get("offerings_title") or "work",))
        if _has(msg, "who owns", "who is the owner", "who runs",
                "who made", "who built"):
            return self._answer(self.facts.get("owner") or contact)
        if _has(msg, "who are you", "who is ava", "what are you",
                "about you", "your name"):
            return self._answer(
                "I'm AVA, the assistant that runs %s. I answer from a "
                "built-in local brain — no live model key, no Gemini — "
                "and I remember through the shared memory when it is "
                "connected. Shared memory: %s"
                % (self.facts.get("app") or "this store",
                   self.shared_memory_state()))
        if _has(msg, "remember", "memory", "shared memory",
                "what do you remember"):
            return self._answer(
                "Shared memory: %s. When it is connected I remember "
                "through one shared chain across the apps; until then I "
                "answer from this store's own public facts."
                % self.shared_memory_state())
        if "trial" in msg:
            return self._answer(self.facts.get("trial") or
                                "There is no trial here.")
        if _has(msg, "discount", "coupon", "artist30", "artist40",
                "artist50", "promo code"):
            return self._answer(self.facts.get("discounts") or
                                "No discounts are listed here.")
        if _has(msg, "deposit", "how do i pay", "how to pay",
                "payment options", "pay with", "pay by"):
            return self._answer(self.facts.get("pay") or "")
        extra_keys = self.facts.get("extra_keywords") or ()
        if extra_keys and _has(msg, *extra_keys):
            extra = self.facts.get("extra") or ""
            if extra:
                return self._answer(extra)
        if _has(msg, "my order", "order status", "where is my order",
                "track my order", "my booking", "booking status",
                "where is my booking"):
            return self._answer(self.facts.get("own_order") or
                                "Sign in to check your own order. " + contact)
        if _has(msg, "proof", "bct", "verify", "ledger", "chain",
                "braid", "evidence", "trust", "secure", "security"):
            return self._answer(self.facts.get("proof") or "")
        if (_has(msg, "how do i order", "how to order", "how do i start",
                 "how do i get started", "how does it work",
                 "how does this work", "how does ordering work",
                 "how it works", "get started")
                or _word(msg, "order", "start", "buy", "begin", "process")):
            return self._answer(self.facts.get("flow") or "")
        if (_word(msg, "price", "prices", "cost", "package", "packages",
                  "plan", "plans", "tier", "tiers", "logo", "brand",
                  "social", "design") or _has(msg, "how much")):
            lines = self.facts.get("offerings") or []
            title = self.facts.get("offerings_title") or "work"
            return self._answer(
                "Here are the %s:\n%s" % (title, "\n".join(lines)))
        if (_word(msg, "call", "phone", "email", "person", "human")
                or _has(msg, "contact", "reach", "talk to")):
            return self._answer(contact)

        # 6. Fallback — say what she can help with, never a dead end.
        return self._answer(
            "I can help with the %s and prices, how ordering works, the "
            "proof behind the work, or the trial. What do you need? %s"
            % (self.facts.get("offerings_title") or "work", contact))
