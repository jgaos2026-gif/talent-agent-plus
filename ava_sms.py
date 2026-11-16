"""AVA texts John by SMS (Twilio) — stdlib only.

Delivery mechanism for AVA's problem reports and for decisions
that need John: when something blocks a customer or an order, or
when AVA has finished work worth knowing about, she texts John —
she never texts a customer, and she never messages a customer
about a problem without the owner's approval.

Transport: Twilio REST API, urllib POST to
https://api.twilio.com/2010-04-01/Accounts/{SID}/Messages.json,
HTTP Basic auth base64(SID:TOKEN), form fields From/To/Body.
Credentials come ONLY from the environment — TWILIO_ACCOUNT_SID,
TWILIO_AUTH_TOKEN, TWILIO_FROM_NUMBER — and are never stored in
code, files, or tests (tests use fake env values like ACtest).

BLOCKER (John's step, not a code problem): Twilio itself is
blocked until John finishes the fresh signup — the Cloudflare
checkbox only he can click, plus a paid upgrade. Until then every
send degrades gracefully: missing credentials mean "queued", never
a crash, and the text waits in the pending list / notification log
where the owner problems view shows it. The moment Twilio is
unblocked, the same code sends.

Rules, coded in:
- AVA texts ONLY John. send_text refuses any `to` that is not the
  owner number (normalized: spaces/dashes/parens stripped, +1 or
  bare 10 digits accepted) — status "refused", reason "only-owner".
- A send that fails (HTTP error, unreachable) is "queued", never
  lost and never a crash — it stays visible for a retry.
- Money messages need explicit approval: notify(about_money=True)
  is refused unless approved=True is passed explicitly. No caller
  in this codebase passes approved=True without John's approval.
- One text per real need: notify() dedups on dedup_key — a key
  already sent and still unresolved returns "duplicate" and sends
  nothing. The key clears when the underlying problem is resolved
  (resolve_dedup), so a genuinely new occurrence texts again.
- Routine items ride the digest: notify(urgency="routine") holds
  the item; send_digest() sends ONE combined text and clears the
  list. Urgent items send now.
"""

import base64
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

# John's number. Overridable for tests via AVA_OWNER_PHONE; the
# default is his working Verizon number.
OWNER_SMS_NUMBER = os.environ.get("AVA_OWNER_PHONE", "+17793813167")

TWILIO_API_BASE = "https://api.twilio.com/2010-04-01"

NOTIFY_KINDS = ("problem", "decision", "done")


def normalize_number(raw):
    """Normalize a phone number for comparison: strip spaces,
    dashes, parens, dots; accept +1 or bare 10 digits."""
    digits = "".join(ch for ch in str(raw or "") if ch.isdigit())
    if len(digits) == 11 and digits.startswith("1"):
        return "+" + digits
    if len(digits) == 10:
        return "+1" + digits
    if str(raw or "").strip().startswith("+") and digits:
        return "+" + digits
    return digits


def is_owner_number(raw, owner_number=None):
    """True only for John's number."""
    owner = owner_number or OWNER_SMS_NUMBER
    return normalize_number(raw) == normalize_number(owner)


def twilio_configured():
    """True when all three Twilio env vars are present — i.e. a text
    can actually be sent right now. False until John's Twilio
    unblock (Cloudflare checkbox + paid upgrade)."""
    return _twilio_creds() is not None


def _twilio_creds():
    """Twilio credentials from the environment only. Returns
    (sid, token, from_number) or None when anything is missing."""
    sid = os.environ.get("TWILIO_ACCOUNT_SID", "").strip()
    token = os.environ.get("TWILIO_AUTH_TOKEN", "").strip()
    from_number = os.environ.get("TWILIO_FROM_NUMBER", "").strip()
    if not sid or not token or not from_number:
        return None
    return sid, token, from_number


def send_text(to, body, _urlopen=None):
    """Send one SMS to John. Returns a dict, never raises for a
    Twilio-side failure:
      {"status": "sent", "sid": ..., "to": ...} on HTTP 201;
      {"status": "refused", "reason": "only-owner"} for any `to`
        that is not John's number;
      {"status": "queued", "reason": "twilio-not-configured"} when
        any Twilio env var is missing (Twilio unblocked = John's
        step: Cloudflare checkbox + paid upgrade);
      {"status": "queued", "reason": "twilio-error:<code>"} on an
        HTTP error, or "twilio-error:unreachable" when Twilio
        cannot be reached at all.
    `_urlopen` is a test hook (a fake urlopen); production callers
    never pass it."""
    to_norm = normalize_number(to)
    if not is_owner_number(to):
        return {"status": "refused", "reason": "only-owner",
                "to": to_norm}
    creds = _twilio_creds()
    if creds is None:
        return {"status": "queued", "reason": "twilio-not-configured",
                "to": to_norm}
    sid, token, from_number = creds
    url = "%s/Accounts/%s/Messages.json" % (TWILIO_API_BASE, sid)
    data = urllib.parse.urlencode(
        {"From": from_number, "To": to_norm, "Body": body or ""}).encode()
    req = urllib.request.Request(url, data=data, method="POST")
    auth = base64.b64encode(("%s:%s" % (sid, token)).encode()).decode()
    req.add_header("Authorization", "Basic " + auth)
    req.add_header("Content-Type", "application/x-www-form-urlencoded")
    opener = _urlopen or urllib.request.urlopen
    try:
        with opener(req, timeout=15) as resp:
            payload = json.loads(resp.read().decode())
            return {"status": "sent", "sid": payload.get("sid"),
                    "to": to_norm}
    except urllib.error.HTTPError as e:
        return {"status": "queued",
                "reason": "twilio-error:%s" % (e.code,), "to": to_norm}
    except (urllib.error.URLError, TimeoutError, ValueError) as e:
        return {"status": "queued",
                "reason": "twilio-error:unreachable", "to": to_norm}


class AvaSms:
    """AVA's texting: urgent items send now, routine items ride one
    combined digest text, money messages need explicit approval,
    and a dedup key already sent-and-unresolved never texts twice.

    The pending list is in-memory in v1 (same v1 limit as the rest
    of the app); the Decision Record / problems list is the durable
    copy of what was queued — a restart loses the unsent digest
    items, not the record that they were queued.
    """

    def __init__(self, owner_number=None, _urlopen=None):
        self.owner_number = owner_number or OWNER_SMS_NUMBER
        self._urlopen = _urlopen
        self._pending = []
        self._sent_unresolved = set()

    def list_pending(self):
        """Routine items held for the digest (copies)."""
        return [dict(p) for p in self._pending]

    def resolve_dedup(self, dedup_key):
        """Mark a dedup key resolved: a genuinely new occurrence
        after this texts again."""
        if dedup_key:
            self._sent_unresolved.discard(dedup_key)

    def notify(self, kind, message, *, urgency="routine", dedup_key=None,
               about_money=False, approved=False):
        """Queue or send one notification to John.
        kind: "problem" | "decision" | "done".
        urgency "urgent" sends now; "routine" holds for the digest.
        about_money=True is refused unless approved=True is passed
        explicitly — and no caller passes approved=True without
        John's approval. dedup_key: a repeat while the first is
        still unresolved returns {"status": "duplicate"} and sends
        nothing."""
        if kind not in NOTIFY_KINDS:
            return {"status": "refused",
                    "reason": "unknown-kind:%s" % (kind,)}
        if about_money and not approved:
            return {"status": "refused",
                    "reason": "money-needs-approval"}
        if dedup_key and dedup_key in self._sent_unresolved:
            return {"status": "duplicate",
                    "reason": "already-sent-unresolved",
                    "dedup_key": dedup_key}
        text = str(message or "").strip()
        if urgency == "urgent":
            res = send_text(self.owner_number, text,
                            _urlopen=self._urlopen)
            if res.get("status") == "sent" and dedup_key:
                self._sent_unresolved.add(dedup_key)
            return res
        self._pending.append({
            "kind": kind, "message": text, "urgency": "routine",
            "dedup_key": dedup_key, "about_money": bool(about_money),
            "queued_at": time.strftime("%Y-%m-%dT%H:%M:%SZ",
                                       time.gmtime())})
        return {"status": "queued", "reason": "held-for-digest",
                "dedup_key": dedup_key}

    def send_digest(self):
        """Send ONE combined text of all pending routine items and
        clear the list. Returns {"status": "nothing-pending"} when
        there is nothing to send; if Twilio is not configured (or
        the send fails) the items stay queued and the reason says
        so — nothing is dropped."""
        if not self._pending:
            return {"status": "nothing-pending"}
        lines = ["AVA update (%d item%s):"
                 % (len(self._pending),
                    "s" if len(self._pending) != 1 else "")]
        for p in self._pending:
            lines.append("- [%s] %s" % (p["kind"], p["message"]))
        body = "\n".join(lines)
        res = send_text(self.owner_number, body, _urlopen=self._urlopen)
        if res.get("status") == "sent":
            for p in self._pending:
                if p.get("dedup_key"):
                    self._sent_unresolved.add(p["dedup_key"])
            sent_count = len(self._pending)
            self._pending = []
            return {"status": "sent", "sid": res.get("sid"),
                    "items": sent_count}
        return {"status": "queued", "reason": res.get("reason"),
                "items_held": len(self._pending)}
