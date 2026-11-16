"""Stripe adapter for Talent Agent Plus — thin, stdlib-only, mockable.

What this module is: the single place that talks to Stripe. It reads
the secret/publishable keys from the environment (never from code, never
from chat, never logged), detects live vs test mode from the secret-key
prefix, and creates real Checkout Sessions / PaymentIntents through the
Stripe REST API using only the standard library (urllib). There is no
`stripe` package dependency — the live Render service is stdlib-only.

Modes (secret-key prefix; Stripe's Dashboard creates restricted keys,
rk_live_/rk_test_, by default, and standard keys, sk_live_/sk_test_):
  * sk_live_... / rk_live_... -> "live"      (real money; the jgaos2026 account)
  * sk_test_... / rk_test_... -> "test"      (Stripe test mode)
  * unset / anything else -> "not_connected" (everything keeps working
    exactly as today: receipt-only, Stripe NOT_CONNECTED, charges refused)

When no key is configured, every charge-creating call raises AgentError
("Stripe is not connected") instead of crashing or pretending. The app
layer catches that and reports Stripe as unavailable.

Money rule, unchanged: this adapter moves no money by itself in this
codebase — it asks Stripe to create a Checkout Session / PaymentIntent
and reports back what Stripe says. A payment only becomes a receipt in
this app when the caller records it through the existing paths
(TalentAgent.collect / MerchantStore.clear_order, i.e. the same 11VT
split as a recorded receipt) after Stripe reports it paid. See
combined.record_stripe_payment().

Testing: pass http_post / http_get callables to the constructor and no
network is touched. Tests use fake sk_test_/sk_live_ values in test env
only. No key value is ever included in any return value, log, or error
message — status output is a mode string only.
"""
from __future__ import annotations

import hashlib
import hmac
import json
import os
import time
import urllib.error
import urllib.parse
import urllib.request

from talent_agent_plus import AgentError, TIERS, normalize_tier

API_BASE = "https://api.stripe.com/v1"
# First-month half-off coupon (2026-11-16, John's rule): 50% off,
# once — the first month of a monthly subscription costs half the
# monthly price and the subscription still recurs at full price.
FIRST_MONTH_COUPON_ID = "first_month_half_off"
# Stripe issues restricted keys (rk_live_/rk_test_) by default in the
# Dashboard, and standard keys (sk_live_/sk_test_). Both are real API
# keys for the same account and mode; accept both.
LIVE_PREFIXES = ("sk_live_", "rk_live_")
TEST_PREFIXES = ("sk_test_", "rk_test_")


class StripeError(AgentError):
    """A Stripe-side failure (bad request, auth, network). No key material
    is ever included in the message."""


def tier_price_cents(tier: str, yearly: bool = False) -> int:
    """The flat subscription price for a tier, from the core TIERS table
    (never re-typed here, so prices cannot drift from enforcement)."""
    t = normalize_tier(tier)
    return TIERS[t]["yearly_cents" if yearly else "monthly_cents"]


def detect_mode(secret_key: str | None) -> str:
    """live / test / not_connected, from the secret-key prefix only."""
    if not secret_key:
        return "not_connected"
    if secret_key.startswith(LIVE_PREFIXES):
        return "live"
    if secret_key.startswith(TEST_PREFIXES):
        return "test"
    return "not_connected"


class StripeAdapter:
    """Thin Stripe client. Construct with from_env() in production."""

    def __init__(self, secret_key: str | None = None,
                 publishable_key: str | None = None,
                 webhook_secret: str | None = None,
                 http_post=None, http_get=None,
                 _env=None, _from_env: bool = False):
        # Keys are held in memory only, never logged, never returned.
        self._secret_key = (secret_key or "").strip() or None
        self._publishable_key = (publishable_key or "").strip() or None
        self._webhook_secret = (webhook_secret or "").strip() or None
        self._http_post = http_post
        self._http_get = http_get
        # Adapters built by from_env() re-read their keys from the env
        # mapping on every mode/status check, so a key change (Render
        # env edit + redeploy, or a test mutating the env dict) takes
        # effect without reconstructing the app — the same call-time
        # behaviour Jay's Graphic Arts already has. Adapters built
        # with explicit keys never re-read (tests, injected fakes).
        self._env = _env
        self._from_env = _from_env

    def _refresh_keys(self) -> None:
        if not self._from_env or self._env is None:
            return
        self._secret_key = (self._env.get("STRIPE_SECRET_KEY") or "").strip() or None
        self._publishable_key = (self._env.get("STRIPE_PUBLISHABLE_KEY") or "").strip() or None
        self._webhook_secret = (self._env.get("STRIPE_WEBHOOK_SECRET") or "").strip() or None

    @classmethod
    def from_env(cls, env=None) -> "StripeAdapter":
        env = env if env is not None else os.environ
        return cls(secret_key=env.get("STRIPE_SECRET_KEY"),
                   publishable_key=env.get("STRIPE_PUBLISHABLE_KEY"),
                   webhook_secret=env.get("STRIPE_WEBHOOK_SECRET"),
                   _env=env, _from_env=True)

    # -- status (safe to expose: mode strings only, never key values) --
    @property
    def mode(self) -> str:
        self._refresh_keys()
        return detect_mode(self._secret_key)

    @property
    def configured(self) -> bool:
        self._refresh_keys()
        return self.mode != "not_connected"

    def status(self) -> dict:
        self._refresh_keys()
        return {"stripe": self.mode,
                "configured": self.configured,
                "publishable_key_configured": bool(self._publishable_key),
                "webhook_configured": bool(self._webhook_secret)}

    def _require_configured(self) -> None:
        if not self.configured:
            raise AgentError(
                "Stripe is not connected — set STRIPE_SECRET_KEY (and "
                "STRIPE_PUBLISHABLE_KEY) in the environment. Payments stay "
                "receipt-only until then; nothing here charges anyone.")

    # -- low-level transport (stdlib urllib; injectable for tests) ------
    def _post(self, path: str, fields: dict) -> dict:
        self._require_configured()
        if self._http_post is not None:
            return self._http_post(path, fields)
        body = urllib.parse.urlencode(fields).encode()
        req = urllib.request.Request(
            API_BASE + path, data=body, method="POST",
            headers={"Authorization": "Bearer " + self._secret_key,
                     "Content-Type": "application/x-www-form-urlencoded"})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raise StripeError("Stripe request failed (HTTP %s): %s"
                              % (e.code, _stripe_error_text(e)))
        except urllib.error.URLError as e:
            raise StripeError("Stripe request failed (network): %s" % e.reason)

    def _get(self, path: str) -> dict:
        self._require_configured()
        if self._http_get is not None:
            return self._http_get(path)
        req = urllib.request.Request(
            API_BASE + path, method="GET",
            headers={"Authorization": "Bearer " + self._secret_key})
        try:
            with urllib.request.urlopen(req, timeout=30) as r:
                return json.loads(r.read().decode())
        except urllib.error.HTTPError as e:
            raise StripeError("Stripe request failed (HTTP %s): %s"
                              % (e.code, _stripe_error_text(e)))
        except urllib.error.URLError as e:
            raise StripeError("Stripe request failed (network): %s" % e.reason)

    # -- Checkout Sessions / PaymentIntents ------------------------------
    def create_coupon(self, coupon_id: str = FIRST_MONTH_COUPON_ID,
                      percent_off: int = 50) -> dict:
        """Create (or reuse, if it already exists) the first-month
        half-off coupon: 50% off, once, applied to the first invoice
        of a monthly subscription. Idempotent — if Stripe reports
        the coupon id already exists, that coupon is reused and no
        second coupon is created. Returns the coupon dict."""
        try:
            return self._post("/coupons", {
                "id": coupon_id,
                "percent_off": str(percent_off),
                "duration": "once",
            })
        except StripeError as e:
            if "already exists" in str(e).lower() or "resource_already_exists" in str(e).lower():
                return self._get("/coupons/" + urllib.parse.quote(coupon_id))
            raise

    def create_checkout_session(self, *, amount_cents: int, currency: str = "usd",
                                description: str = "", success_url: str = "",
                                cancel_url: str = "",
                                metadata: dict | None = None,
                                subscription: bool = False,
                                interval: str = "month",
                                coupon_id: str | None = None) -> dict:
        """Create a Stripe Checkout Session. subscription=True makes a
        recurring session (interval 'month' or 'year'); otherwise a
        one-off payment session. coupon_id (optional) applies a Stripe
        coupon as a one-time discount on the session — the customer
        pays the discounted amount and the subscription still recurs
        at full price. Omitting it leaves the default behaviour
        unchanged. Returns Stripe's session dict (id, url,
        payment_status, ...). Raises AgentError when unconfigured."""
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise AgentError("checkout amount must be a positive integer number of cents")
        if subscription and interval not in ("month", "year"):
            raise AgentError("subscription interval must be 'month' or 'year'")
        fields = {
            "mode": "subscription" if subscription else "payment",
            "success_url": success_url or "https://talent-agent-plus.onrender.com/?checkout=success",
            "cancel_url": cancel_url or "https://talent-agent-plus.onrender.com/?checkout=cancelled",
            "line_items[0][quantity]": "1",
            "line_items[0][price_data][currency]": (currency or "usd").lower(),
            "line_items[0][price_data][unit_amount]": str(amount_cents),
            "line_items[0][price_data][product_data][name]": description or "Talent Agent Plus",
        }
        if subscription:
            fields["line_items[0][price_data][recurring][interval]"] = interval
        if coupon_id:
            fields["discounts[0][coupon]"] = coupon_id
        for k, v in (metadata or {}).items():
            fields["metadata[%s]" % k] = str(v)
        return self._post("/checkout/sessions", fields)

    def create_payment_intent(self, *, amount_cents: int, currency: str = "usd",
                              description: str = "",
                              metadata: dict | None = None) -> dict:
        """Create a PaymentIntent for a one-off payment. Returns Stripe's
        PaymentIntent dict (id, client_secret, status, ...)."""
        if not isinstance(amount_cents, int) or amount_cents <= 0:
            raise AgentError("payment amount must be a positive integer number of cents")
        fields = {"amount": str(amount_cents),
                  "currency": (currency or "usd").lower(),
                  "description": description or "Talent Agent Plus",
                  "automatic_payment_methods[enabled]": "true"}
        for k, v in (metadata or {}).items():
            fields["metadata[%s]" % k] = str(v)
        return self._post("/payment_intents", fields)

    def retrieve_checkout_session(self, session_id: str) -> dict:
        if not session_id or not isinstance(session_id, str):
            raise AgentError("a Stripe checkout session id is required")
        return self._get("/checkout/sessions/" + urllib.parse.quote(session_id))

    def retrieve_payment_intent(self, payment_intent_id: str) -> dict:
        if not payment_intent_id or not isinstance(payment_intent_id, str):
            raise AgentError("a Stripe payment intent id is required")
        return self._get("/payment_intents/" + urllib.parse.quote(payment_intent_id))

    # -- paid checks ------------------------------------------------------
    @staticmethod
    def session_paid(session: dict) -> bool:
        """A Checkout Session counts as paid only when Stripe says its
        payment_status is 'paid'."""
        return isinstance(session, dict) and session.get("payment_status") == "paid"

    @staticmethod
    def payment_intent_succeeded(intent: dict) -> bool:
        return isinstance(intent, dict) and intent.get("status") == "succeeded"

    # -- webhooks ---------------------------------------------------------
    def verify_webhook_signature(self, payload: bytes, header: str | None,
                                 secret: str | None = None,
                                 tolerance_seconds: int = 300) -> bool:
        """Verify a Stripe webhook signature header (t=...,v1=...).
        Returns False on any failure. Never raises for bad input.
        All v1 values in the header are checked (Stripe may send more
        than one during a secret rotation); any match within the time
        tolerance verifies."""
        secret = secret if secret is not None else self._webhook_secret
        if not secret or not isinstance(payload, (bytes, bytearray)) or not header:
            return False
        try:
            timestamp = None
            candidates = []
            for part in str(header).split(","):
                if "=" not in part:
                    continue
                k, v = part.split("=", 1)
                if k.strip() == "t":
                    timestamp = int(v.strip())
                elif k.strip() == "v1":
                    candidates.append(v.strip())
            if timestamp is None or not candidates:
                return False
            expected = hmac.new(secret.encode(), b"%d.%s" % (timestamp, bytes(payload)),
                                hashlib.sha256).hexdigest()
            if abs(int(time.time()) - timestamp) > tolerance_seconds:
                return False
            return any(hmac.compare_digest(expected, v) for v in candidates if v)
        except (ValueError, TypeError):
            return False


def _stripe_error_text(http_error) -> str:
    """Pull Stripe's own error message out of an HTTPError body, without
    ever including credentials (Stripe error bodies carry none)."""
    try:
        body = json.loads(http_error.read().decode())
        return str(body.get("error", {}).get("message", body))[:300]
    except Exception:
        return "no detail returned"
