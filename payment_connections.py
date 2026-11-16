"""Payment connections — a registry, NOT a processor. Read this first.

Status, verified from John's own history (2026-11-02, updated 2026-11-16):
  * Stripe: connected through the adapter (stripe_adapter.py) WHEN a
    key is configured in the environment — live for sk_live_, test for
    sk_test_. The live account is acct_1UYZ8kDj8oZFH00u
    (jgaos2026@gmail.com). With no key set, Stripe is NOT_CONNECTED
    and the app stays receipt-only, exactly as before. The old
    "OAuth never completed" note below is the pre-adapter history;
    the registry status is now driven by the adapter (see
    combined.payment_status()).
  * No other processor is configured in this app.

What this module does:
  * Lists every payment connection and its status, so the app can
    never claim a connection it does not have.
  * Lets the OWNER register a connection NAME only (e.g. "stripe").
    Registering a name does NOT connect anything, does NOT store
    a key, and does NOT change status to connected. A key, if one
    is ever used, belongs in an environment variable (e.g.
    STRIPE_SECRET_KEY), never in code, never in chat, never in a
    store file.
  * Enforces the money rule at the boundary: this app records
    cleared money and splits it with 11VT, receipt-only. It moves
    NO bank funds directly. Charges go through Stripe Checkout via
    the adapter (stripe_adapter.py) — a separate, owner-approved
    module with its own tests — and cleared money in this app is
    recorded only after Stripe reports the session paid (see
    combined.record_stripe_payment()). Cleared money in this app
    must never be confused with a processor's "charge succeeded"
    event until that recording step runs.

If a future build claims "payments connected," check this
registry first. A name in this list is not a connection.
"""
from __future__ import annotations

from talent_agent_plus import AgentError

KNOWN_PROCESSORS = ("stripe", "shop_pay", "paypal")
# PayPal is listed only to record the decision: John does NOT use
# PayPal (2026-10-28) — leave it blocked, never register it as live.


class PaymentConnections:
    def __init__(self):
        self._registry: dict[str, dict] = {
            "stripe": {"status": "NOT_CONNECTED", "email_on_file": "jgaos2026@gmail.com",
                       "note": "Stripe Checkout via the adapter (env keys); status is driven by the adapter — see combined.payment_status()."},
            "shop_pay": {"status": "NOT_CONNECTED", "email_on_file": "",
                         "note": "No wallet connection configured in this app."},
            "paypal": {"status": "BLOCKED_BY_OWNER_DECISION", "email_on_file": "",
                       "note": "John does not use PayPal (2026-10-28). Leave blocked."},
        }

    def status(self) -> dict:
        return {"connections": dict(self._registry),
                "money_moved_by_this_app": False,
                "rule": "Receipt-only. Cleared money is recorded and split; no bank funds are moved here."}

    def is_connected(self, name: str) -> bool:
        return self._registry.get(name, {}).get("status") == "CONNECTED"

    def register_name(self, name: str) -> dict:
        """Record that a processor is INTENDED, not that it is connected."""
        if name not in KNOWN_PROCESSORS:
            raise AgentError(f"unknown processor {name!r}")
        if name == "paypal":
            raise AgentError("PayPal is blocked by John's decision; it cannot be registered as live.")
        self._registry[name]["status"] = "NAME_REGISTERED_NOT_CONNECTED"
        self._registry[name]["note"] = "Name only. No key stored. Connection still requires the processor's own OAuth/verification."
        return self._registry[name]

    def charge(self, *args, **kwargs):
        raise AgentError("No direct charge path exists in this registry. "
                         "Charges go through Stripe Checkout via the adapter "
                         "(combined.create_stripe_checkout), and cleared money "
                         "is recorded with collect()/clear_merch_order() only, "
                         "after Stripe reports it paid.")
