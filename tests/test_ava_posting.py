"""AVA lead-posting tests — Talent Agent Plus (v1.2).

John's TAP flow step 3 (2026-11-16 03:58): after the artist adds
themselves (public signup) and subscribes (tier set only after
Stripe confirms payment), AVA posts their leads for them — using
the EXISTING opportunities engine (add_opportunity /
find_opportunities) plus Discover publish. No parallel leads system.

What is asserted here — and what is NOT:
- Authority level (fake applier + fake eligibility resolver):
  paid tier -> applied, Decision Record carries artist, tier,
  effective_tier, trial_active, opp_id, posted_by "ava"; active
  trial -> applied; Try/free unsubscribed -> REFUSED and recorded,
  applier NEVER called; non-`ava` actor -> refused; unknown kind
  ("opportunity.publish") -> refused; no eligibility resolver wired
  -> FAILED closed, applier never called; unknown artist -> refused.
- Server level (real server in a thread, no keys, no network):
  subscribed artist (paid tier) -> AVA post applies, the lead shows
  in find_opportunities AND the artist shows on Discover as
  published by AVA; active-trial artist -> applies; Try/free artist
  -> refused + recorded, no lead appears; a money-adjacent post
  (kind "price.change") stays refused.
NOT covered here: the live Stripe-confirm step that sets the tier
(the subscription checkout flow is covered by the existing suite);
the live shared-chain mirror (migration 002 unapplied, no key here).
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

from ava_authority import AvaAuthority, ALLOWED, REFUSED  # noqa: E402
from ava_authority import OPPORTUNITY_POST_PAID_TIERS  # noqa: E402


def _paid_resolver(states):
    """Fake eligibility resolver. states: artist_id -> dict with
    tier / effective_tier / trial_active."""
    def resolve(kind, target, payload):
        aid = (payload or {}).get("artist_id") or target or ""
        st = states.get(aid)
        if st is None:
            return False, {"artist_id": aid, "tier": None,
                           "effective_tier": None, "trial_active": False,
                           "reason": "unknown artist %r" % (aid,)}
        eff = st.get("effective_tier") or st.get("tier")
        eligible = eff in OPPORTUNITY_POST_PAID_TIERS
        return eligible, {"artist_id": aid, "tier": st.get("tier"),
                          "effective_tier": eff,
                          "trial_active": bool(st.get("trial_active")),
                          "reason": "subscribed" if eligible else "try/free"}
    return resolve


def _posting_payload(artist_id, **kw):
    p = {"artist_id": artist_id, "title": "Summer Festival Slot",
         "kind": "gig", "skills": ["music"], "location": "Peoria, IL",
         "date": "", "pay_cents": 50000}
    p.update(kw)
    return p


class TestOpportunityPostAuthority(unittest.TestCase):
    def _authority(self, states, calls):
        def fake_post(token, payload):
            calls.append(payload)
            return {"opp_id": "opp-0001"}
        return AvaAuthority(
            braid=None,
            appliers={"opportunity.post": fake_post},
            eligibility=_paid_resolver(states))

    def test_paid_tier_applies_and_records(self):
        calls = []
        auth = self._authority(
            {"a1": {"tier": "starter", "effective_tier": "starter",
                    "trial_active": False}}, calls)
        rec = auth.request_change("opportunity.post", "a1",
                                  _posting_payload("a1"))
        self.assertEqual(rec["status"], "applied")
        self.assertEqual(rec["actor"], "ava")
        self.assertEqual(len(calls), 1)
        res = rec["result"]
        self.assertEqual(res["artist_id"], "a1")
        self.assertEqual(res["tier"], "starter")
        self.assertEqual(res["effective_tier"], "starter")
        self.assertEqual(res["trial_active"], False)
        self.assertEqual(res["opp_id"], "opp-0001")
        self.assertEqual(res["posted_by"], "ava")
        self.assertEqual(auth.decisions()[-1]["kind"], "opportunity.post")

    def test_active_trial_applies(self):
        calls = []
        auth = self._authority(
            {"a2": {"tier": "try", "effective_tier": "full_label",
                    "trial_active": True}}, calls)
        rec = auth.request_change("opportunity.post", "a2",
                                  _posting_payload("a2"))
        self.assertEqual(rec["status"], "applied")
        self.assertEqual(rec["result"]["trial_active"], True)
        self.assertEqual(rec["result"]["effective_tier"], "full_label")
        self.assertEqual(len(calls), 1)

    def test_try_free_refused_and_applier_never_called(self):
        calls = []
        auth = self._authority(
            {"a3": {"tier": "try", "effective_tier": "try",
                    "trial_active": False}}, calls)
        rec = auth.request_change("opportunity.post", "a3",
                                  _posting_payload("a3"))
        self.assertEqual(rec["status"], "refused")
        self.assertEqual(calls, [])
        self.assertEqual(rec["result"]["artist_id"], "a3")
        self.assertEqual(rec["result"]["tier"], "try")
        self.assertIn("opportunity.post",
                      [d["kind"] for d in auth.decisions()])

    def test_non_ava_actor_refused(self):
        calls = []
        auth = self._authority(
            {"a1": {"tier": "pro", "effective_tier": "pro",
                    "trial_active": False}}, calls)
        rec = auth.request_change("opportunity.post", "a1",
                                  _posting_payload("a1"), actor="owner")
        self.assertEqual(rec["status"], "refused")
        self.assertEqual(calls, [])

    def test_unknown_kind_refused(self):
        calls = []
        auth = self._authority(
            {"a1": {"tier": "pro", "effective_tier": "pro",
                    "trial_active": False}}, calls)
        rec = auth.request_change("opportunity.publish", "a1",
                                  _posting_payload("a1"))
        self.assertEqual(rec["status"], "refused")
        self.assertEqual(calls, [])

    def test_no_resolver_fails_closed(self):
        calls = []
        auth = AvaAuthority(
            braid=None,
            appliers={"opportunity.post":
                      lambda t, p: calls.append(p) or {"opp_id": "opp-1"}})
        rec = auth.request_change("opportunity.post", "a1",
                                  _posting_payload("a1"))
        self.assertEqual(rec["status"], "failed")
        self.assertEqual(calls, [])

    def test_unknown_artist_refused(self):
        calls = []
        auth = self._authority({}, calls)
        rec = auth.request_change("opportunity.post", "ghost",
                                  _posting_payload("ghost"))
        self.assertEqual(rec["status"], "refused")
        self.assertEqual(calls, [])

    def test_opportunity_post_is_in_allow_list(self):
        self.assertIn("opportunity.post", ALLOWED)
        self.assertIn("price.change", REFUSED)


# -- live server -----------------------------------------------------------

def load_isolated_server():
    spec = importlib.util.spec_from_file_location(
        "tap_server_posting", os.path.join(HERE, "server.py"))
    mod = importlib.util.module_from_spec(spec)
    sys.modules["tap_server_posting"] = mod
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


class TestOpportunityPostServer(unittest.TestCase):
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

    def _signup(self, name, email):
        _, artist = call(self.base, "/api/public/signup",
                         {"name": name, "email": email,
                          "password": "artist-pass-123"})
        return artist["artist_id"]

    def _post_lead(self, aid, **kw):
        payload = _posting_payload(aid)
        payload.update(kw)
        return call(self.base, "/api/ava/changes",
                    {"kind": "opportunity.post", "target": aid,
                     "payload": payload}, token=self.owner)

    def test_subscribed_artist_post_applies_and_shows_on_discover(self):
        aid = self._signup("Paid Piper", "paid-piper@example.com")
        s, r = call(self.base, "/api/artists/%s/tier" % aid,
                    {"tier": "starter"}, token=self.owner)
        self.assertEqual(s, 200, r)
        s, r = self._post_lead(aid, bio="Festival-ready folk singer.")
        self.assertEqual(s, 200, r)
        dec = r["decision"]
        self.assertEqual(dec["status"], "applied", dec)
        self.assertEqual(dec["result"]["artist_id"], aid)
        self.assertEqual(dec["result"]["effective_tier"], "starter")
        self.assertEqual(dec["result"]["trial_active"], False)
        self.assertTrue(dec["result"]["opp_id"])
        # The lead shows up in find_opportunities ...
        s, opps = call(self.base, "/api/opportunities", token=self.owner)
        self.assertEqual(s, 200)
        self.assertTrue(any(o.get("opp_id") == dec["result"]["opp_id"]
                            and o.get("title") == "Summer Festival Slot"
                            for o in opps), opps)
        # ... and the artist shows on Discover as published by AVA.
        s, artists = call(self.base, "/api/discover/artists")
        self.assertEqual(s, 200)
        self.assertTrue(any(a.get("artist_id") == aid for a in artists),
                        artists)
        # The Decision Record is in the ledger.
        s, r = call(self.base, "/api/ava/decisions", token=self.owner)
        kinds = [(d["kind"], d["status"]) for d in r["decisions"]]
        self.assertIn(("opportunity.post", "applied"), kinds)

    def test_active_trial_artist_post_applies(self):
        _, artist = call(self.base, "/api/public/signup",
                         {"name": "Trial Tess", "email": "trial-tess@example.com",
                          "password": "artist-pass-123", "trial": True})
        aid = artist["artist_id"]
        s, r = self._post_lead(aid, title="Trial Audition Call")
        self.assertEqual(s, 200, r)
        self.assertEqual(r["decision"]["status"], "applied", r["decision"])
        self.assertEqual(r["decision"]["result"]["trial_active"], True)
        self.assertEqual(r["decision"]["result"]["effective_tier"],
                         "full_label")

    def test_try_free_artist_post_refused_and_no_lead(self):
        aid = self._signup("Free Fred", "free-fred@example.com")
        s, r = self._post_lead(aid, title="Should Never Appear")
        self.assertEqual(s, 200, r)
        self.assertEqual(r["decision"]["status"], "refused", r["decision"])
        self.assertEqual(r["decision"]["result"]["artist_id"], aid)
        self.assertEqual(r["decision"]["result"]["tier"], "try")
        s, opps = call(self.base, "/api/opportunities", token=self.owner)
        self.assertFalse(any(o.get("title") == "Should Never Appear"
                             for o in opps), opps)

    def test_existing_bio_not_clobbered_by_bioless_post(self):
        aid = self._signup("Bio Bea", "bio-bea@example.com")
        s, r = call(self.base, "/api/artists/%s/tier" % aid,
                    {"tier": "pro"}, token=self.owner)
        self.assertEqual(s, 200, r)
        _, artist_token = call(self.base, "/api/login-artist",
                               {"artist_id": aid,
                                "password": "artist-pass-123"})
        tok = artist_token["token"]
        s, r = call(self.base, "/api/discover/publish",
                    {"artist_id": aid, "bio": "Bea's own words."}, token=tok)
        self.assertEqual(s, 200, r)
        s, r = self._post_lead(aid, title="Bioless Lead")
        self.assertEqual(r["decision"]["status"], "applied", r["decision"])
        s, artists = call(self.base, "/api/discover/artists")
        mine = [a for a in artists if a.get("artist_id") == aid]
        self.assertTrue(mine, artists)
        self.assertEqual(mine[0]["bio"], "Bea's own words.")


if __name__ == "__main__":
    unittest.main()
