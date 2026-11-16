"""AVA texts John by SMS (Twilio) — tests.

Never a real send: urlopen is always a fake, credentials are fake
env values (ACtest). What is asserted:
- the POST goes to the right Twilio URL with Basic auth
  base64(SID:TOKEN) and form fields From/To/Body;
- the owner-only guard refuses any number that is not John's
  (normalized: spaces/dashes/parens, +1 or bare digits);
- missing Twilio env vars -> queued, never a crash;
- an HTTP error -> queued, never lost;
- routine items are held for the digest, never sent at once;
- the digest sends ONE combined text and clears the list;
- a money message is refused without explicit approval;
- dedup blocks a repeat while the first is unresolved, and a
  resolve lets a genuinely new occurrence text again.
"""
import base64
import json
import os
import sys
import unittest
import urllib.error
import urllib.parse
from unittest import mock

sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))

import ava_sms  # noqa: E402
from ava_sms import AvaSms, send_text, normalize_number, is_owner_number  # noqa: E402

OWNER = "+17793813167"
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
    """Captures the request; returns a 201-style payload or raises."""

    def __init__(self, payload=None, error=None):
        self.calls = []
        self.payload = payload if payload is not None else {"sid": "SM123"}
        self.error = error

    def __call__(self, req, timeout=None):
        self.calls.append(req)
        if self.error is not None:
            raise self.error
        return FakeResp(self.payload)


def form_of(req):
    return dict(urllib.parse.parse_qsl(req.data.decode()))


class TestSendText(unittest.TestCase):
    def test_posts_to_twilio_with_basic_auth_and_form_fields(self):
        opener = FakeOpener()
        with mock.patch.dict(os.environ, FAKE_ENV):
            res = send_text(OWNER, "Problem: payment did not record",
                            _urlopen=opener)
        self.assertEqual(res["status"], "sent")
        self.assertEqual(res["sid"], "SM123")
        self.assertEqual(len(opener.calls), 1)
        req = opener.calls[0]
        self.assertEqual(
            req.full_url,
            "https://api.twilio.com/2010-04-01/Accounts/ACtest/Messages.json")
        self.assertEqual(req.get_method(), "POST")
        self.assertEqual(
            req.get_header("Authorization"),
            "Basic " + base64.b64encode(b"ACtest:tokentest").decode())
        fields = form_of(req)
        self.assertEqual(fields["From"], "+15550001111")
        self.assertEqual(fields["To"], OWNER)
        self.assertEqual(fields["Body"], "Problem: payment did not record")

    def test_number_normalization_accepts_johns_forms(self):
        for form in ["(779) 381-3167", "7793813167", "+1 779-381-3167",
                     "+17793813167", " 779 381 3167 "]:
            self.assertEqual(normalize_number(form), OWNER, form)
            self.assertTrue(is_owner_number(form))

    def test_owner_only_guard_refuses_any_other_number(self):
        opener = FakeOpener()
        with mock.patch.dict(os.environ, FAKE_ENV):
            for other in ["+15551234567", "5551234567", "+17793813168",
                          ""]:
                res = send_text(other, "hi", _urlopen=opener)
                self.assertEqual(res["status"], "refused", other)
                self.assertEqual(res["reason"], "only-owner", other)
        self.assertEqual(opener.calls, [])

    def test_missing_creds_queued_never_crashes(self):
        opener = FakeOpener()
        env = {k: v for k, v in os.environ.items()
               if k not in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN",
                            "TWILIO_FROM_NUMBER")}
        with mock.patch.dict(os.environ, env, clear=True):
            res = send_text(OWNER, "hi", _urlopen=opener)
        self.assertEqual(res["status"], "queued")
        self.assertEqual(res["reason"], "twilio-not-configured")
        self.assertEqual(opener.calls, [])

    def test_http_error_queued_never_lost(self):
        opener = FakeOpener(error=urllib.error.HTTPError(
            "https://api.twilio.com/x", 400, "bad", {}, None))
        with mock.patch.dict(os.environ, FAKE_ENV):
            res = send_text(OWNER, "hi", _urlopen=opener)
        self.assertEqual(res["status"], "queued")
        self.assertEqual(res["reason"], "twilio-error:400")

    def test_unreachable_queued(self):
        opener = FakeOpener(error=urllib.error.URLError("no route"))
        with mock.patch.dict(os.environ, FAKE_ENV):
            res = send_text(OWNER, "hi", _urlopen=opener)
        self.assertEqual(res["status"], "queued")
        self.assertEqual(res["reason"], "twilio-error:unreachable")


class TestNotifyAndDigest(unittest.TestCase):
    def _sms(self, opener=None):
        return AvaSms(owner_number=OWNER, _urlopen=opener)

    def test_routine_held_not_sent(self):
        opener = FakeOpener()
        with mock.patch.dict(os.environ, FAKE_ENV):
            sms = self._sms(opener)
            res = sms.notify("done", "Posted a lead for artist a1.",
                             urgency="routine")
        self.assertEqual(res["status"], "queued")
        self.assertEqual(res["reason"], "held-for-digest")
        self.assertEqual(opener.calls, [])
        self.assertEqual(len(sms.list_pending()), 1)

    def test_urgent_sends_now(self):
        opener = FakeOpener()
        with mock.patch.dict(os.environ, FAKE_ENV):
            sms = self._sms(opener)
            res = sms.notify("problem", "Payment did not record.",
                             urgency="urgent")
        self.assertEqual(res["status"], "sent")
        self.assertEqual(len(opener.calls), 1)

    def test_digest_sends_one_combined_text(self):
        opener = FakeOpener()
        with mock.patch.dict(os.environ, FAKE_ENV):
            sms = self._sms(opener)
            sms.notify("done", "Posted a lead.", urgency="routine")
            sms.notify("decision", "Copy fix needs your OK.",
                       urgency="routine")
            res = sms.send_digest()
        self.assertEqual(res["status"], "sent")
        self.assertEqual(res["items"], 2)
        self.assertEqual(len(opener.calls), 1)
        body = form_of(opener.calls[0])["Body"]
        self.assertIn("Posted a lead.", body)
        self.assertIn("Copy fix needs your OK.", body)
        self.assertEqual(sms.list_pending(), [])
        self.assertEqual(sms.send_digest()["status"], "nothing-pending")

    def test_digest_leaves_items_queued_when_unconfigured(self):
        opener = FakeOpener()
        env = {k: v for k, v in os.environ.items()
               if k not in ("TWILIO_ACCOUNT_SID", "TWILIO_AUTH_TOKEN",
                            "TWILIO_FROM_NUMBER")}
        with mock.patch.dict(os.environ, env, clear=True):
            sms = self._sms(opener)
            sms.notify("done", "Posted a lead.", urgency="routine")
            res = sms.send_digest()
        self.assertEqual(res["status"], "queued")
        self.assertEqual(res["reason"], "twilio-not-configured")
        self.assertEqual(res["items_held"], 1)
        self.assertEqual(len(sms.list_pending()), 1)
        self.assertEqual(opener.calls, [])

    def test_dedup_blocks_repeat_until_resolved(self):
        opener = FakeOpener()
        with mock.patch.dict(os.environ, FAKE_ENV):
            sms = self._sms(opener)
            first = sms.notify("problem", "Payment did not record.",
                               urgency="urgent", dedup_key="problem:abc")
            self.assertEqual(first["status"], "sent")
            dup = sms.notify("problem", "Payment did not record.",
                             urgency="urgent", dedup_key="problem:abc")
            self.assertEqual(dup["status"], "duplicate")
            self.assertEqual(len(opener.calls), 1)
            sms.resolve_dedup("problem:abc")
            again = sms.notify("problem", "Payment did not record.",
                               urgency="urgent", dedup_key="problem:abc")
            self.assertEqual(again["status"], "sent")
            self.assertEqual(len(opener.calls), 2)

    def test_money_refused_without_approval(self):
        opener = FakeOpener()
        with mock.patch.dict(os.environ, FAKE_ENV):
            sms = self._sms(opener)
            res = sms.notify("problem", "A $500 payment is due.",
                             urgency="urgent", about_money=True)
        self.assertEqual(res["status"], "refused")
        self.assertEqual(res["reason"], "money-needs-approval")
        self.assertEqual(opener.calls, [])

    def test_unknown_kind_refused(self):
        sms = self._sms(FakeOpener())
        res = sms.notify("spam", "hello")
        self.assertEqual(res["status"], "refused")

    def test_default_owner_number_is_johns(self):
        self.assertEqual(ava_sms.OWNER_SMS_NUMBER, OWNER)


if __name__ == "__main__":
    unittest.main()
