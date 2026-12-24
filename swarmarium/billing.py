"""The account owner's billing choice, and what the provider reports against it.

Included-only is a rule for this client, not a provider control. Codex has no
request field that forbids credits, so a turn that starts on included usage can
cross into credits at the provider. We check before every start, stop an
unfinished turn on explicit evidence, and report what changed afterwards.
"""

from decimal import Decimal, InvalidOperation
import os
import re

from .codex_activation import Hold

INCLUDED_ONLY = "included-only"
WITH_CREDITS = "ordinary-usage-with-existing-credit-consent"
CHOICES = {"included-only": INCLUDED_ONLY, "existing-credits": WITH_CREDITS}
OPTION = "SWARMARIUM_OWNER_ACCEPT_CREDIT_BALANCE"

MESSAGES = {
    "spend_limit": "Your account's own spending limit has been reached.",
    "spend_control_unreported": "Codex did not report whether your spending limit has been reached.",
    "workspace_credits_depleted": "Your ChatGPT workspace has run out of credits.",
    "workspace_usage_limit": "Your ChatGPT workspace has reached its usage limit.",
    "unrecognized_limit": "Codex reported a usage limit this version does not recognize.",
    "usage_verdict_missing": "Codex did not say whether included usage is available.",
    "usage_shape_unknown": "Codex reported usage in a form this version cannot read.",
    "billing_account_mismatch": "The usage report is for a different billing account than your sign-in.",
    "included_usage_exhausted": "Your included usage is used up. It becomes available again at its next reset.",
    "credits_not_authorized": "Your included usage is used up. You have credits, but chose not to use them.",
    "no_credit_balance": "Your included usage is used up and your account has no credits.",
    "credit_balance_zero": "Your included usage is used up and your credit balance is zero.",
    "credit_balance_invalid": "Your included usage is used up and the reported credit balance is not a valid amount.",
    "credits_unreported": "Your included usage is used up and Codex did not report your credits.",
    "credits_unlimited": "Your account reports unlimited credits, which this check cannot bound.",
    "credits_available": "Your account has credits, and Codex has no control that keeps a turn from using them.",
    "credits_unknown": "Codex did not clearly report that your account has no credits.",
    "billing_choice_invalid": "Choose included-only or existing-credits.",
    "billing_choice_mismatch": "The billing choice differs from the one saved for this pairing. Pair again to change it.",
}
_STOPS = {
    "workspace_owner_credits_depleted": "workspace_credits_depleted",
    "workspace_member_credits_depleted": "workspace_credits_depleted",
    "workspace_owner_usage_limit_reached": "workspace_usage_limit",
    "workspace_member_usage_limit_reached": "workspace_usage_limit",
}
REACHED = "rate_limit_reached"
STATES = {"included", "credits", "included_exhausted", "unknown", *MESSAGES}
MOVES = {"none", "unchanged", "decreased", "increased", "unknown"}


def need(ok, reason):
    if not ok:
        raise Hold(reason)


def choice(option=None):
    """The command line wins. The operator's environment variable states the same choice."""
    if option is None:
        option = "existing-credits" if os.environ.get(OPTION) == "1" else "included-only"
    need(option in CHOICES, "billing_choice_invalid")
    return CHOICES[option]


class Allowance:
    def __init__(self, billing=INCLUDED_ONLY):
        need(billing in CHOICES.values(), "billing_choice_invalid")
        self.billing = billing
        self.included = False
        self.credits = None  # True, False, or None when not known.
        self.amount = None
        self.empty = False  # Every reported credit field agrees that there are none.
        self.blocked = "credits_unreported"  # Why credits cannot pay. None when they can.

    def _stops(self, limits):
        """Real stops. Neither a billing choice nor a balance overrides them."""
        spend = limits.get("spendControlReached")
        need(spend is not True, "spend_limit")
        need(spend in (None, False), "usage_shape_unknown")
        reached = limits.get("rateLimitReachedType")
        if reached not in (None, REACHED):
            raise Hold(_STOPS.get(reached, "unrecognized_limit"))
        credits = limits.get("credits")
        need(credits is None or isinstance(credits, dict), "usage_shape_unknown")
        need(credits is None or credits.get("unlimited") is not True, "credits_unlimited")

    def _funds(self, credits, sparse):
        has, value = credits.get("hasCredits"), credits.get("balance")
        self.empty = (
            has is False
            and (credits.get("unlimited") is False or (sparse and self.empty and credits.get("unlimited") is None))
            and (value is None or (isinstance(value, str) and re.fullmatch(r"0+(\.0+)?", value) is not None))
        )
        if has is True and value is None and sparse and self.blocked is None:
            return  # An update may omit the amount. It does not withdraw the last one.
        self.credits, self.amount = has if type(has) is bool else None, None
        if has is False:
            self.blocked = "no_credit_balance"
        elif has is not True or (credits.get("unlimited") is not False and not sparse):
            self.blocked = "credits_unreported"
        elif value is None:
            self.blocked = None  # The protocol makes the amount optional. The flag is the verdict.
        else:
            try:
                amount = Decimal(value) if isinstance(value, str) else Decimal("nan")
            except InvalidOperation:
                amount = Decimal("nan")
            if not amount.is_finite() or amount < 0:
                self.blocked = "credit_balance_invalid"
            elif not amount:
                self.credits, self.amount, self.blocked = False, amount, "credit_balance_zero"
            else:
                self.amount, self.blocked = amount, None

    @staticmethod
    def _full_window(limits):
        full = False
        for name in ("primary", "secondary"):
            if limits.get(name):
                used = limits[name].get("usedPercent") if isinstance(limits[name], dict) else None
                need(type(used) is int and 0 <= used <= 100, "usage_shape_unknown")
                full = full or used == 100
        return full

    def read(self, usage, account):
        """A complete snapshot. Only this can grant or restore included usage."""
        self.included = False
        need(usage.get("accountId") == account, "billing_account_mismatch")
        limits, ordinary = usage.get("rateLimits"), usage.get("ordinaryUsageAllowed")
        need(isinstance(limits, dict), "usage_shape_unknown")
        self._stops(limits)
        need(limits.get("spendControlReached") is False, "spend_control_unreported")
        need(type(ordinary) is bool, "usage_verdict_missing")
        self._funds(limits.get("credits") or {}, sparse=False)
        full = self._full_window(limits)
        self.included = ordinary and limits.get("rateLimitReachedType") is None and not full

    def update(self, limits, *, running=False):
        """account/rateLimits/updated is sparse. A null grants nothing and undoes nothing."""
        need(isinstance(limits, dict), "usage_shape_unknown")
        self._stops(limits)
        if limits.get("credits") is not None:
            self._funds(limits["credits"], sparse=True)
        reached = limits.get("rateLimitReachedType") is not None
        if self._full_window(limits) or reached:
            self.included = False
        # Without credits an included-only turn cannot cost more. Let the provider end it.
        if running and reached and (self.billing == WITH_CREDITS or self.credits is not False):
            self.route()

    def route(self):
        """What would pay for a turn started now. Raises when nothing authorized can."""
        if self.included:
            return "included"
        if self.billing == WITH_CREDITS:
            need(self.blocked is None, self.blocked)
            return "credits"
        raise Hold("credits_not_authorized" if self.credits else "included_usage_exhausted")

    def bounded(self):
        """Included usage pays now, and the account reports no credits a turn could cross into.

        This is stricter than route(). It is still a reading and not a provider control: credits
        bought or granted later are only noticed at the next reading or update.
        """
        paid = self.route()
        need(paid == "included", "included_usage_exhausted")
        need(self.credits is not True, "credits_available")
        need(self.empty, "credits_unknown")
        return paid

    def report(self, before, usage, account):
        """Describe usage after a finished turn. Never judge the answer by it.

        The account may be busy elsewhere, so a lower balance is an observation,
        not proof that this turn spent it. Amounts stay on this computer.
        """
        now = Allowance(self.billing)
        try:
            now.read(usage(), account)
            try:
                after = now.route()
            except Hold as exc:
                after = "included_exhausted" if self.billing == INCLUDED_ONLY else str(exc)
        except Exception as exc:  # noqa: BLE001 - an unreadable report is unknown, not a failed turn
            after = str(exc) if isinstance(exc, Hold) and str(exc) in MESSAGES else "unknown"
        if self.credits is False and now.credits is False:
            moved = "none"
        elif None in (self.amount, now.amount):
            moved = "unknown"
        else:
            moved = ("unchanged", "increased", "decreased")[(now.amount > self.amount) - (now.amount < self.amount)]
        return dict(choice=self.billing, before=before, after=after, credit_balance=moved)


def check_report(value, billing):
    """The shape an authority accepts inside a receipt. It is the worker's own observation."""
    return (
        isinstance(value, dict)
        and set(value) == {"choice", "before", "after", "credit_balance"}
        and value["choice"] == billing
        and value["before"] in ("included", "credits")
        and (value["before"] == "included" or billing == WITH_CREDITS)
        and value["after"] in STATES
        and value["credit_balance"] in MOVES
    )
