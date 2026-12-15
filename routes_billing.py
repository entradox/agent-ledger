#!/usr/bin/env python3
"""Per-workspace Stripe billing — checkout.session.completed webhook
(HMAC-verified, fail-closed) and checkout-session creation. Moved out of
api_server.py (Task 6) so billing logic and its two endpoints
(/stripe/webhook, /v1/billing/checkout) live in one file, shared with
Task 7 (x402 also lands here). Workspace identity resolution goes
through identity.resolve_workspace_key() — this file holds routing/plumbing
only. The Google-session arm was removed in D-1162: checkout is authenticated
by the workspace's own key, and the payment URL carries client_reference_id so
the webhook upgrades the right workspace.

Fulfillment covers BOTH immediate and delayed payment methods:

  - Immediate (card, Klarna, Cash App Pay, Link): the session arrives with
    payment_status="paid" and `checkout.session.completed` fulfills it.
  - Delayed (US bank account / ACH Direct Debit, Boleto, SEPA, vouchers):
    the session arrives with payment_status="unpaid" and is fulfilled days
    later by `checkout.session.async_payment_succeeded`. That event MUST be
    handled — Stripe: "Automatic fulfillment with webhooks is required if you
    sell subscriptions or accept payment methods with delayed success
    notification." Without it, a bank-debit buyer's money settles and they
    are never upgraded.

The live payment link enables US bank, so the delayed path is reachable today,
not hypothetical.
"""
import hashlib
import hmac
import json
import logging
import os
import re
import time
import urllib.parse
import urllib.request
from typing import Optional

from fastapi import APIRouter, HTTPException, Request
from fastapi.responses import JSONResponse

from ledger_engine import DATA_DIR, error_envelope
import metrics

router = APIRouter()

# ── Stripe billing (LIVE, GASPERMIT acct) — mirrors Agent Watch's pattern ────
CUSTOMERS_FILE = DATA_DIR / "customers.jsonl"
GRANT_FAILURES_FILE = "grant_failures.jsonl"
# Skips where a settled payment would have DOWNGRADED a workspace. Separate from
# grant_failures.jsonl on purpose — see _record_tier_mismatch().
TIER_MISMATCH_FILE = "tier_mismatch.jsonl"

# Stripe's own limit for client_reference_id (docs.stripe.com/payment-links/
# url-parameters). Values above it are silently dropped by Stripe, but a
# correctly-signed body can carry anything, and the value becomes a filesystem
# path component — so it must be bounded before it reaches mark_pro().
MAX_CLIENT_REFERENCE_ID = 200

# A workspace_id is only ever "ws_" + token_urlsafe(16). Validating the shape
# before the value is used as a path component is what stops an absolute or
# traversing client_reference_id from escaping the workspaces directory, since
# pathlib.__truediv__ discards the left operand on an absolute right operand.
_WORKSPACE_ID_RE = re.compile(r"ws_[A-Za-z0-9_-]{1,200}")

# The Stripe account is SHARED across products — GasPermit, Perimeter Watch,
# Agent Watch and Contractor Reciprocity all have webhook endpoints on it, and
# Stripe fans every subscribed event out to every endpoint. Until D-1571 this
# handler recorded `checkout_abandoned` for ANY expired session: 57 of the 89
# all-time rows were GasPermit's $29 probe sessions, and the funnel read as
# buyer intent for a product that was never ours. `payment_link` is the
# discriminator — it is present on every session Stripe creates from a Payment
# Link (every AgentLedger session is link-created), and this deployment carries
# no Stripe secret, so line-item/product resolution is not available and the
# link id is the only payload-native product key there is.
_DEFAULT_STARTER_PLINK_ID = "plink_1UD8hQAYgZaqWHnhiT4bKfrM"


def _our_payment_links() -> frozenset:
    ids = {os.environ.get("AL_STRIPE_STARTER_PLINK_ID",
                          _DEFAULT_STARTER_PLINK_ID).strip()}
    team = os.environ.get("AL_STRIPE_TEAM_PLINK_ID", "").strip()
    if team:
        ids.add(team)
    return frozenset(i for i in ids if i)


def _session_ownership(sess: dict) -> str:
    """'ours' | 'foreign' | 'unknown' — shared-account session attribution.

    'foreign' requires POSITIVE evidence the session is not ours, and the
    only such evidence in the payload is a payment link outside the allowlist
    — a session made by a sibling product's link can never be our sale,
    whatever ref it carries. client_reference_id CANNOT prove foreignness:
    the payer controls it as a URL query param, so a non-workspace value is
    ambiguous (our sale with a garbage ref), and an unattributable PAID
    session must keep reaching grant_failures.jsonl — the adversarial suite
    pins that contract. 'unknown' sessions stay eligible for the money path
    but are excluded from the funnel steps, where the only cost of a wrong
    call is a polluted counter.
    """
    plink = str(sess.get("payment_link") or "").strip()
    if plink:
        return "ours" if plink in _our_payment_links() else "foreign"
    ref = str(sess.get("client_reference_id") or "").strip()
    if ref and _WORKSPACE_ID_RE.fullmatch(ref):
        return "ours"
    return "unknown"


def _record_tier_mismatch(incoming_tier: str, current_tier: str, session_id: str,
                          workspace_id: str, amount: Optional[int] = None) -> None:
    """Record a settled payment that was SKIPPED because it would downgrade.

    Why this is its own file and not grant_failures.jsonl: grant_failures.jsonl
    is the repair queue — "a customer paid and their workspace was never
    upgraded". Every row there needs a human to go grant something. A skipped
    downgrade is the opposite: the customer already holds a HIGHER tier than the
    one they just paid for, so nothing is owed and nothing needs repair. Putting
    these in the same file would inflate the repair queue with rows nobody should
    action, which is how the synthetic-event miscount of 2026-09-14 happened.

    What it is for: the amount→tier table derives the tier from the settled
    AMOUNT alone, so it cannot tell "bought a smaller seat" from "already a
    bigger customer". When it guesses wrong the guard suppresses the tier change
    silently. This ledger is what makes that suppression reviewable — it proves
    the guard fired, on which workspace, for which session, and for how much.

    Must never raise: this runs inside a webhook Stripe is waiting on. An
    exception here would turn a suppressed downgrade into a 500 and trigger
    endless Stripe retries for an event we deliberately did not apply.
    """
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": time.time(),
            "kind": "tier_downgrade_suppressed",
            "workspace_id": workspace_id,
            "stripe_session": session_id,
            "incoming_tier": incoming_tier,
            "current_tier": current_tier,
            "amount_total": amount,
            "action": "granted nothing; kept the higher tier",
        }
        with open(DATA_DIR / TIER_MISMATCH_FILE, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass


def _append_customer(rec: dict):
    DATA_DIR.mkdir(parents=True, exist_ok=True)
    with open(CUSTOMERS_FILE, "a") as f:
        f.write(json.dumps(rec) + "\n")


def _record_grant_failure(reason: str, session_id: str, email: str,
                          detail: str = "", workspace_id: str = "") -> None:
    """Record a paid-but-not-granted event so it can be found and repaired.

    The failure mode this exists for: a customer pays $19, and for any reason
    the workspace is never upgraded. Before this, the code did `pass` — the
    payment was simply lost with no trace. Money in, plan out, nothing in the
    logs.

    Written to its own file rather than customers.jsonl on purpose: a grant
    failure is NOT a customer. Mixing it in would let a failed upgrade inflate
    the customer count, which is the same class of error as the synthetic
    checkout events scrubbed on 2026-09-14.

    Must never raise. This runs inside a webhook that Stripe is waiting on; an
    exception here would turn a repairable bookkeeping miss into a 500 and
    trigger endless Stripe retries.
    """
    try:
        DATA_DIR.mkdir(parents=True, exist_ok=True)
        rec = {
            "ts": time.time(),
            "reason": reason,
            "stripe_session": session_id,
            "email": email,
            "workspace_id": workspace_id,
            "detail": detail,
            "revenue_impact_cents": 1900,
            "repaired": False,
        }
        with open(DATA_DIR / GRANT_FAILURES_FILE, "a") as f:
            f.write(json.dumps(rec) + "\n")
    except Exception:
        pass
    # Also surface in the onboarding funnel under a reserved id, so it is
    # visible in /v1/metrics without anyone having to know this file exists.
    try:
        metrics.record_onboarding("grant_failed", "__grant_failure__",
                                  reason=reason, stripe_session=session_id)
    except Exception:
        pass


def resolve_paying_workspace(sess: dict, email: str) -> str | None:
    """Return the workspace_id a settled session should upgrade, or None.

    None means the payment cannot be attributed, and a recorded
    `missing_client_reference_id` failure has already been written. Bounds and
    shape are enforced here rather than at the call sites so the immediate and
    delayed paths cannot diverge.
    """
    workspace_id = sess.get("client_reference_id")
    if workspace_id is None or str(workspace_id).strip() == "":
        _record_grant_failure("missing_client_reference_id",
                              sess.get("id", ""), email)
        return None
    workspace_id = str(workspace_id).strip()
    if len(workspace_id) > MAX_CLIENT_REFERENCE_ID:
        # Reaches the filesystem as a path component; an over-long value raises
        # OSError ENAMETOOLONG, which is not a WorkspaceError and used to escape
        # as a 500 with endless Stripe retries.
        _record_grant_failure("client_reference_id_too_long",
                              sess.get("id", ""), email,
                              f"len={len(workspace_id)}")
        return None
    # Shape check, defence in depth behind workspace_engine._ws_path(), which
    # also validates. An absolute or traversing value here would otherwise be
    # used as a path component by mark_pro(), escaping the workspaces dir —
    # Path.__truediv__ discards the left operand on an absolute right operand.
    # A workspace_id is only ever ws_<token>, so anything else is refused.
    if not _WORKSPACE_ID_RE.fullmatch(workspace_id):
        _record_grant_failure("client_reference_id_not_a_workspace_id",
                              sess.get("id", ""), email,
                              f"shape rejected (len={len(workspace_id)})")
        return None
    return workspace_id


def fulfill_paid_session(sess: dict, *, source: str) -> dict:
    """Grant entitlement for a session whose money has actually settled.

    Called from `checkout.session.completed` when payment_status is settled, and
    from `checkout.session.async_payment_succeeded` when a delayed method
    settles later. One implementation on purpose: the delayed path is exactly
    where a second copy would drift and silently stop granting.

    Never raises. Stripe is waiting on this response, and a deterministic
    failure must not become an endless retry loop.
    """
    email = (sess.get("customer_details") or {}).get("email") or sess.get("customer_email")
    if not email:
        # No email means no way to contact the buyer or reconcile them. Record
        # it rather than returning silently — this is still money we took.
        _record_grant_failure("no_email_on_settled_session",
                              sess.get("id", ""), "",
                              f"settled via {source}",
                              sess.get("client_reference_id") or "")
        return {"received": True, "granted": False, "reason": "no email on session"}

    amount = sess.get("amount_total") or 0
    # Tier by settled amount (cents). The Stripe dashboard is the price book —
    # this table must match the Payment Links it holds. Unknown amounts are
    # recorded, never granted.
    tier = {1900: "starter", 19000: "starter",      # $19/mo, $190/yr
            7900: "team", 79000: "team"}.get(amount)  # $79/mo, $790/yr
    plan = tier or "unknown"

    # ── D-1440: a settled Stripe payment must never DOWNGRADE a workspace ─────
    # Measured on live production 2026-09-24 with a signed checkout.session.completed
    # replay carrying amount_total=1900: a workspace at `plan: pro, agent_cap: null
    # (unlimited)` came back `plan: starter, agent_cap: 10`. Because this tier comes
    # from the AMOUNT ALONE, every Pro/Team customer who bought a Starter seat was
    # silently downgraded and had their agent cap cut.
    #
    # The guard lives HERE, at the amount→tier derivation, and deliberately NOT in
    # mark_pro(). mark_pro() is also the x402 pass grant, where a deliberate
    # Starter cap IS the design (X402_TRIAL_GRANT) — putting the guard there broke
    # that path and its tests. The amount table is the only caller that
    # cannot tell "bought a smaller seat" from "already a bigger customer", so it is
    # the only caller that needs the protection.
    #
    # A real Stripe downgrade arrives as a subscription-lifecycle event
    # (customer.subscription.updated/deleted), which carries the actual plan intent
    # and is applied by _handle_subscription_lifecycle().
    _RANK = {"starter": 1, "team": 2, "pro": 3}
    # Set by the guard below. Needed so the `else` branch at the end does not
    # misfile a DELIBERATE skip as a failed grant: with tier forced to None, that
    # branch would otherwise write `unexpected_amount` for a payment whose amount
    # was perfectly expected — a false alarm in the repair queue.
    _suppressed_downgrade = False
    try:
        import workspace_engine as _we
        _cur = str((_we.get_workspace(
            sess.get("client_reference_id") or "") or {}).get("plan") or "")
    except Exception:
        _cur = ""      # unreadable workspace: fall through, resolve_paying_workspace
                       # below records the real failure rather than guessing here
    if _cur in _RANK and tier and _RANK[tier] < _RANK[_cur]:
        # NOTE: `logging` must be imported IN THIS BRANCH, not referenced bare.
        # `fulfill_paid_session` contains a function-local `import logging` further
        # down (the onboarding-email path), which makes `logging` a local name for
        # the WHOLE function — a bare `logging.warning(...)` here raises
        # UnboundLocalError and would 500 the webhook. Caught by the guard tests
        # against the real handler; do not "simplify" this back to a bare call.
        import logging as _lg
        _lg.warning("stripe amount-derived tier %s would downgrade %s; "
                    "keeping %s (money never removes capability)",
                    tier, _cur, _cur)
        # The warning above goes to stderr and dies with the container. A skipped
        # money event must be findable AFTER the fact (Muse's fix contract #3), so
        # it is also written to its own append-only ledger. Deliberately NOT
        # grant_failures.jsonl: that file is the REPAIR QUEUE ("paid, not granted"),
        # and a skipped downgrade needs no repair — the customer already holds the
        # higher tier. Mixing them would inflate the queue, which is the same
        # counting error the synthetic-event scrub of 2026-09-14 was about.
        _record_tier_mismatch(incoming_tier=tier, current_tier=_cur,
                              session_id=str(sess.get("id") or ""),
                              workspace_id=str(sess.get("client_reference_id") or ""),
                              amount=amount)
        _suppressed_downgrade = True
        tier = None            # grant nothing, downgrade nothing
        plan = _cur

    _append_customer({"ts": time.time(), "email": email, "plan": plan,
                      "amount_total": amount,
                      "stripe_session": sess.get("id", ""),
                      "payment_status": str(sess.get("payment_status") or "unknown"),
                      "status": "active",
                      "authority": "confirmed-at-checkout",
                      "fulfilled_via": source})
    try:
        metrics.record_event("checkout_completed", amount_cents=amount)
        metrics.record_onboarding("checkout_completed",
                                  sess.get("client_reference_id") or "",
                                  amount_cents=amount)
    except Exception:
        pass

    granted = False
    if tier:
        workspace_id = resolve_paying_workspace(sess, email)
        if workspace_id:
            import workspace_engine
            # D-1269: write a clock. `pro_until=None` means "never expires", so
            # granting Pro with no deadline is what made a $19/month subscription
            # permanent. The checkout session does not carry the subscription's
            # period end, so a conservative backstop is used until a lifecycle
            # event supplies the exact value — invoice.paid for
            # billing_reason=subscription_create arrives within seconds and
            # corrects it. The backstop is deliberately slightly GENEROUS
            # (BILLING_PERIOD_BACKSTOP_SECONDS > one month) because expiring a
            # paying customer early is far worse than one extra day of access.
            subscription_id = sess.get("subscription") or ""
            try:
                # Computed inside the try: an unexpected payload shape here must
                # not escape as a 500, because Stripe retries a 5xx forever.
                period_end = _period_end_from(sess) or (
                    time.time() + BILLING_PERIOD_BACKSTOP_SECONDS)
                workspace_engine.mark_pro(
                    workspace_id, sess.get("customer", ""),
                    stripe_subscription_id=subscription_id,
                    pro_until=float(period_end),
                    period_source="checkout.session.completed",
                    tier=tier)
                granted = True
            except Exception as exc:
                # An unresolvable workspace_id used to be swallowed with `pass`,
                # silently converting a real payment into a non-account — the
                # worst possible failure for a $19 subscription.
                #
                # Catches Exception, not just WorkspaceError: an adversarial
                # pass found a bad path component raises OSError
                # (ENAMETOOLONG), which the narrow catch could never contain.
                _record_grant_failure("mark_pro_failed",
                                      sess.get("id", ""), email, str(exc),
                                      workspace_id)
    else:
        # Money settled but not at the Pro price. Do not grant, and do not be
        # silent about it.
        #
        # EXCEPT when the guard above deliberately suppressed a downgrade. In that
        # case the amount was entirely expected — the payment simply could not be
        # allowed to LOWER the tier — and it is already recorded, with its real
        # reason, in tier_mismatch.jsonl. Filing it here as `unexpected_amount`
        # would put a false row in the repair queue (paid, never granted) for an
        # event that needs no repair and whose grant succeeded in substance.
        if not _suppressed_downgrade:
            _record_grant_failure("unexpected_amount",
                                  sess.get("id", ""), email,
                                  f"amount_total={amount}",
                                  sess.get("client_reference_id") or "")

    try:
        from send_onboarding_email import send_onboarding_email
        send_onboarding_email(email, plan)
    except Exception as e:
        import logging
        logging.warning(f"onboarding email skipped: {e}")

    return {"received": True, "granted": granted, "plan": plan,
            "fulfilled_via": source}


# ── D-1269: Stripe subscription lifecycle ───────────────────────────────────
# Principal decision (2026-09-15): cancellation is PERIOD-END — a customer who
# cancels keeps Pro until the end of the period they already paid for. A failed
# renewal gets a GRACE window before downgrade, so a transient card problem
# never removes access from someone who is trying to pay.

#: How long a failed renewal keeps Pro before the workspace is downgraded.
#: Chosen to cover Stripe's own smart retries (default 4 attempts over ~3 weeks
#: is longer; 7 days covers the common transient-decline case) while bounding
#: how long a genuinely lapsed customer keeps being served for free.
RENEWAL_GRACE_SECONDS = 7 * 24 * 60 * 60

#: Backstop period written at checkout when the session carries no period end.
#: Deliberately a month plus slack: a billing period is one month, and the exact
#: value arrives on the following invoice.paid (billing_reason=subscription_create
#: or subscription_cycle) within seconds. Too short and a paying customer loses
#: access before their renewal is recorded; slightly generous costs at most a day.
BILLING_PERIOD_BACKSTOP_SECONDS = 32 * 24 * 60 * 60


def _period_end_from(obj: dict) -> int:
    """The paid-period end (unix seconds) from a Stripe subscription/invoice.

    Stripe moved this field: modern API versions put it on the subscription ITEM
    (`items.data[].current_period_end`), older ones on the subscription itself
    (`current_period_end`). Both are checked — reading only one silently yields
    0 on the other, which would write a period end of 1970 and instantly
    downgrade a paying customer. Returns 0 when genuinely absent.
    """
    for key in ("current_period_end", "period_end"):
        v = obj.get(key)
        if isinstance(v, (int, float)) and v > 0:
            return int(v)
    items = ((obj.get("items") or {}).get("data")) or []
    for item in items:
        if not isinstance(item, dict):
            continue
        for key in ("current_period_end", "period_end"):
            v = item.get(key)
            if isinstance(v, (int, float)) and v > 0:
                return int(v)
    return 0


def _resolve_lifecycle_workspace(obj: dict, customer_id: str) -> Optional[str]:
    """Find the workspace a lifecycle event refers to.

    Subscription and invoice payloads carry a CUSTOMER id and usually no
    workspace id — the `client_reference_id` that made checkout attribution work
    is not echoed on them. So the lookup order is:
      1. an explicit client_reference_id, when the payload has one;
      2. the by_stripe_customer index, written by mark_pro();
      3. a workspace whose stored owner_email matches the customer's email
         (covers a period when the index was not yet written).
    Returns None when it cannot be resolved; callers decide the consequence.
    """
    ref = str(obj.get("client_reference_id") or "").strip()
    if ref and _WORKSPACE_ID_RE.fullmatch(ref):
        # Only a workspace-shaped ref is worth resolving — anything else is a
        # sibling product's value, and feeding it to resolve_paying_workspace
        # writes a spurious shape-rejection row into the repair queue.
        wid = resolve_paying_workspace({"client_reference_id": ref}, "")
        if wid:
            return wid
    if customer_id:
        import workspace_engine
        rec = workspace_engine.get_workspace_by_stripe_customer(customer_id)
        if rec:
            return rec["workspace_id"]
    email = (obj.get("customer_email")
             or (obj.get("customer_details") or {}).get("email") or "")
    if email:
        import workspace_engine
        for rec in workspace_engine.iter_workspaces():
            if (rec.get("owner_email") or "").lower() == email.lower():
                return rec["workspace_id"]
    return None


def _lifecycle_unresolved_note(obj: dict, customer_id: str, kind: str,
                               detail: str) -> None:
    """Unattributed lifecycle event on a SHARED Stripe account.

    Once the subscription events are enabled on this endpoint, Stripe will
    deliver every sibling product's subscription/invoice objects here too.
    An unresolved one is therefore most likely a sibling's customer, not our
    lost payer — filing it in grant_failures.jsonl would fill the repair
    queue with events nobody can repair (same counting error tier_mismatch
    was split out for). It stays COUNTABLE via a plain event instead.
    Exception: if the customer email matches a payer we recorded, the event
    may genuinely be ours and it keeps its repair-queue row.
    """
    email = (obj.get("customer_email")
             or (obj.get("customer_details") or {}).get("email") or "").lower()
    ours = False
    if email and CUSTOMERS_FILE.exists():
        try:
            ours = any((json.loads(l).get("email") or "").lower() == email
                       for l in CUSTOMERS_FILE.read_text().splitlines()
                       if l.strip())
        except Exception:
            ours = True      # unreadable ledger: fail toward the repair queue
    if ours:
        _record_grant_failure(kind, obj.get("id", ""), email, detail,
                              customer_id)
    else:
        try:
            metrics.record_event("lifecycle_unresolved", detail=kind)
        except Exception:
            pass


def _stripe_lifecycle_blocked(wid: str) -> bool:
    """True when the workspace's live entitlement is x402-sourced.

    A Stripe lifecycle event applies to a Stripe subscription. If the
    workspace's current paid period was granted by an x402 pass — e.g. a
    lapsed Stripe customer who later paid over the agent rail — a straggler
    event for the dead subscription must not shrink, revoke, or re-stamp that
    entitlement (set_pro_period would rewrite pro_period_source and make the
    x402 grant invisible to this very check). Any fresh Stripe purchase sets
    pro_period_source at checkout.session.completed, so x402_pass here means
    the Stripe entitlement is dead by definition.
    """
    import workspace_engine
    rec = workspace_engine.get_workspace(wid)
    return bool(rec) and rec.get("pro_period_source") == "x402_pass"


def _handle_subscription_lifecycle(event_type: str, event: dict) -> Optional[dict]:
    """Dispatch the post-purchase subscription events. None = not ours.

    Never raises: Stripe retries a 5xx forever, and an unhandled exception here
    would turn one malformed event into an endless delivery loop.
    """
    obj = (event.get("data") or {}).get("object") or {}
    customer_id = obj.get("customer") or ""

    if event_type == "customer.subscription.deleted":
        # PERIOD-END CANCELLATION. Stripe sends this when a subscription ends —
        # both when a customer cancels and when it lapses. The customer already
        # paid for the current period, so they keep Pro until it actually ends:
        # honour the period, do not revoke on the event.
        wid = _resolve_lifecycle_workspace(obj, customer_id)
        if not wid:
            _lifecycle_unresolved_note(
                obj, customer_id, "cancel_unresolved",
                "subscription.deleted: no workspace for customer")
            return {"received": True, "revoked": False,
                    "reason": "workspace unresolved"}
        if _stripe_lifecycle_blocked(wid):
            return {"received": True, "revoked": False,
                    "reason": "live entitlement is x402-sourced",
                    "workspace_id": wid}
        period_end = _period_end_from(obj)
        import workspace_engine
        try:
            if period_end:
                workspace_engine.set_pro_period(
                    wid, float(period_end), source=event_type,
                    reason="cancelled — access runs to the paid period end")
            else:
                # No period end in the payload: keep Pro rather than guess a
                # deadline and cut off a paying customer early (fail open).
                pass
            metrics.record_event("subscription_cancelled")
            metrics.record_onboarding("subscription_cancelled", wid)
        except Exception as exc:
            _record_grant_failure("cancel_failed", obj.get("id", ""), "",
                                  str(exc), wid)
            return {"received": True, "revoked": False, "reason": str(exc)[:80]}
        return {"received": True, "revoked": False,
                "pro_until": period_end or None, "workspace_id": wid}

    if event_type == "customer.subscription.updated":
        # A plan change, a cancellation scheduled at period end, or a status
        # change. Keep pro_until in step with what Stripe says the period is, so
        # a subscription that is extended or shortened in the dashboard is
        # reflected here instead of drifting from the record.
        status = (obj.get("status") or "").lower()
        wid = _resolve_lifecycle_workspace(obj, customer_id)
        if not wid:
            return {"received": True, "updated": False,
                    "reason": "workspace unresolved"}
        if _stripe_lifecycle_blocked(wid):
            return {"received": True, "updated": False,
                    "reason": "live entitlement is x402-sourced",
                    "workspace_id": wid}
        period_end = _period_end_from(obj)
        import workspace_engine
        try:
            if status in ("active", "trialing"):
                workspace_engine.set_pro_period(
                    wid, float(period_end) if period_end else None,
                    source=event_type, reason=f"status={status}")
            elif status in ("canceled", "unpaid", "incomplete_expired"):
                # Already ended (not merely scheduled to). Honour the period
                # end if Stripe gives one, else revoke now.
                if period_end and period_end > time.time():
                    workspace_engine.set_pro_period(
                        wid, float(period_end), source=event_type,
                        reason=f"status={status}, runs to period end")
                else:
                    workspace_engine.revoke_pro(wid, reason=f"status={status}",
                                                source=event_type)
        except Exception as exc:
            _record_grant_failure("subscription_updated_failed",
                                  obj.get("id", ""), "", str(exc), wid)
            return {"received": True, "updated": False, "reason": str(exc)[:80]}
        return {"received": True, "updated": True, "status": status,
                "workspace_id": wid}

    if event_type == "invoice.paid":
        # RENEWAL vs INITIAL. The first invoice is recorded by
        # checkout.session.completed; counting it again here would double the
        # revenue figure. Only a subscription_cycle invoice is new money.
        reason = obj.get("billing_reason") or ""
        wid = _resolve_lifecycle_workspace(obj, customer_id)
        amount = obj.get("amount_paid") or 0
        if wid:
            import workspace_engine
            period_end = _period_end_from(obj)
            try:
                # A successful payment clears any grace deadline and moves the
                # clock to the new period. Skipped when the live entitlement is
                # x402-sourced — a stale invoice must not overwrite the pass.
                rec = workspace_engine.get_workspace(wid)
                if (rec and rec.get("plan") in workspace_engine.PAID_TIERS
                        and not _stripe_lifecycle_blocked(wid)):
                    workspace_engine.set_pro_period(
                        wid, float(period_end) if period_end else None,
                        source=event_type, reason=f"billing_reason={reason}")
                    # Clear a grace marker so a recovered customer reads as
                    # healthy rather than as still-failing.
                    if str(rec.get("pro_period_reason") or "").startswith("payment_failed"):
                        workspace_engine.clear_grace(wid)
            except Exception as exc:
                _record_grant_failure("invoice_paid_failed", obj.get("id", ""),
                                      "", str(exc), wid)
        if wid and reason == "subscription_cycle" and amount:
            # New recurring money. This is the line that makes months 2..N
            # visible; before D-1269 they were recorded nowhere. Gated on `wid`
            # (D-1571): on the shared account an unattributed renewal is a
            # sibling product's revenue, and counting it inflates ours the
            # same way unfiltered checkout_abandoned inflated the funnel.
            try:
                metrics.record_event("subscription_renewed",
                                     amount_cents=int(amount))
                if wid:
                    metrics.record_onboarding("subscription_renewed", wid,
                                              amount_cents=int(amount))
            except Exception:
                pass
        return {"received": True, "renewal": reason == "subscription_cycle",
                "amount_paid": amount, "workspace_id": wid or None}

    if event_type == "invoice.payment_failed":
        # GRACE, not an immediate cut-off. A declined card is usually transient
        # and Stripe retries; revoking on the first failure would remove access
        # from a customer who is actively trying to pay.
        wid = _resolve_lifecycle_workspace(obj, customer_id)
        if not wid:
            _lifecycle_unresolved_note(
                obj, customer_id, "payment_failed_unresolved",
                "invoice.payment_failed: no workspace for customer")
            return {"received": True, "grace": False,
                    "reason": "workspace unresolved"}
        if _stripe_lifecycle_blocked(wid):
            return {"received": True, "grace": False,
                    "reason": "live entitlement is x402-sourced",
                    "workspace_id": wid}
        import workspace_engine
        # Grace must never SHORTEN a period the customer already paid for. If
        # their paid period runs beyond the grace window, the later of the two
        # wins — otherwise a payment failure would remove access the customer
        # had already bought, which is worse than the leak it is closing.
        grace_until = time.time() + RENEWAL_GRACE_SECONDS
        try:
            rec = workspace_engine.get_workspace(wid)
            existing = (rec or {}).get("pro_until")
            if isinstance(existing, (int, float)) and existing > grace_until:
                grace_until = float(existing)
                grace_reason = ("payment_failed — grace shorter than the paid "
                                "period, keeping the paid period")
            else:
                grace_reason = "payment_failed — grace window, Pro retained"
            workspace_engine.set_pro_period(
                wid, grace_until, source=event_type, reason=grace_reason)
            metrics.record_event("subscription_payment_failed")
            metrics.record_onboarding("subscription_payment_failed", wid)
        except Exception as exc:
            _record_grant_failure("payment_failed_grace_failed",
                                  obj.get("id", ""), "", str(exc), wid)
            return {"received": True, "grace": False, "reason": str(exc)[:80]}
        return {"received": True, "grace": True, "workspace_id": wid,
                "grace_until": int(grace_until),
                "grace_days": RENEWAL_GRACE_SECONDS // 86400}

    return None


@router.post("/stripe/webhook")
async def stripe_webhook(request: Request):
    """Stripe fulfillment endpoint. HMAC-verified and fail-closed.

    Handles three event families:
      - checkout.session.<opened>  -> revenue-funnel leading indicator
      - checkout.session.expired   -> abandonment backstop
      - checkout.session.completed -> fulfill IF the money has settled
      - checkout.session.async_payment_succeeded -> fulfill the delayed case
    """
    payload = await request.body()
    sig = request.headers.get("stripe-signature", "")
    secret = os.environ.get("STRIPE_WEBHOOK_SECRET_AL", "")
    if not secret:
        # Fail closed: an unsigned/unverifiable webhook must never mutate state
        # (customers.jsonl, pro.flag). Missing secret on the service = config
        # error, and silently accepting the event would be an open write path.
        raise HTTPException(500, "webhook secret not configured — event rejected")
    try:
        parts = dict(p.split("=", 1) for p in sig.split(","))
        expected = hmac.new(secret.encode(), f"{parts.get('t','')}.".encode() + payload, hashlib.sha256).hexdigest()
        if not parts.get("t") or not hmac.compare_digest(parts.get("v1", ""), expected):
            raise HTTPException(400, "bad signature")
    except HTTPException:
        raise
    except Exception:
        raise HTTPException(400, "signature verification failed")

    # A correctly-signed but unparseable body must not become an unhandled 500.
    # Stripe would retry a 5xx forever, and a 500 masks the real cause. The
    # signature already proved the sender holds the secret, so a malformed body
    # is a bug or a truncated delivery, not an attack: answer 400 and stop.
    try:
        event = json.loads(payload)
    except Exception:
        raise HTTPException(400, "malformed JSON payload")
    if not isinstance(event, dict):
        raise HTTPException(400, "payload is not a JSON object")
    event_type = event.get("type", "")

    if event_type.startswith("checkout.session.") and event_type not in (
            "checkout.session.completed", "checkout.session.expired",
            "checkout.session.async_payment_succeeded",
            "checkout.session.async_payment_failed"):
        # a checkout session that opened (and hasn't hit a terminal state)
        # counts as revenue-funnel entry — leading indicator of purchase intent.
        # completed/expired excluded so Stripe retries and dead sessions never
        # inflate the funnel (Morgan review, 2026-09-09). Ownership-gated
        # (D-1571): a sibling product's opened session is not our intent signal.
        sess0 = (event.get("data") or {}).get("object") or {}
        if _session_ownership(sess0) == "ours":
            try:
                metrics.record_event("checkout_started")
            except Exception:
                pass

    if event_type == "checkout.session.expired":
        # Backstop, not a real-time signal: Stripe expires an unpaid session
        # ~24h after it is created, so an abandonment recorded here is up to a
        # day old. The client beacon (start_checkout_click) is what catches the
        # click itself; this catches the case where the buyer never came back.
        sess = (event.get("data") or {}).get("object") or {}
        # D-1571: only OUR sessions may enter the abandonment funnel. On the
        # shared account this branch fires for every sibling product too —
        # unfiltered, it counted 57 GasPermit probe sessions as AgentLedger
        # buyer intent. "unknown" is excluded: no positive attribution means
        # it is exactly the class of session that polluted the counter.
        if _session_ownership(sess) == "ours":
            try:
                metrics.record_onboarding("checkout_abandoned",
                                          sess.get("client_reference_id") or "")
            except Exception:
                pass
        return {"received": True, "ignored": event_type}

    if event_type in ("checkout.session.completed",
                      "checkout.session.async_payment_succeeded",
                      "checkout.session.async_payment_failed"):
        sess = (event.get("data") or {}).get("object") or {}
        if _session_ownership(sess) == "foreign":
            # A sibling product's session on the shared account. Positive
            # foreign evidence only — ambiguous sessions fall through to the
            # normal path so unattributable MONEY still reaches the repair
            # queue. 200, always: a 4xx sends Stripe into a redelivery loop on
            # events we legitimately received.
            return {"received": True, "ignored": "foreign_session"}

    if event_type == "checkout.session.async_payment_succeeded":
        # The delayed-method settlement. Stripe: "Automatic fulfillment with
        # webhooks is required if you sell subscriptions or accept payment
        # methods with delayed success notification." A US-bank (ACH) buyer's
        # money lands here days after checkout; without this branch they pay and
        # are never upgraded.
        sess = (event.get("data") or {}).get("object") or {}
        return fulfill_paid_session(sess, source=event_type)

    if event_type == "checkout.session.async_payment_failed":
        # The delayed payment bounced. No entitlement was ever granted, so
        # there is nothing to revoke — record it so the churn is visible.
        sess = (event.get("data") or {}).get("object") or {}
        _record_grant_failure("async_payment_failed",
                              sess.get("id", ""),
                              (sess.get("customer_details") or {}).get("email", ""),
                              "delayed payment method failed to settle",
                              sess.get("client_reference_id") or "")
        return {"received": True, "granted": False, "reason": "payment failed"}

    if event_type != "checkout.session.completed":
        # ── D-1269 subscription lifecycle ──────────────────────────────────
        # Every event below was previously dropped by this one line, which is
        # why a cancellable, renewable $19/month subscription behaved as a
        # one-time charge: cancellation, failed renewal and renewal were all
        # silently ignored. Dispatched before the fall-through.
        lifecycle = _handle_subscription_lifecycle(event_type, event)
        if lifecycle is not None:
            return lifecycle
        return {"received": True, "ignored": event.get("type")}

    sess = event["data"]["object"]
    email = (sess.get("customer_details") or {}).get("email") or sess.get("customer_email")
    if not email:
        return {"registered": False, "reason": "no email on session"}
    amount = sess.get("amount_total") or 0
    # Same amount→tier table as the completed-session path above: the Stripe
    # dashboard is the price book, unknown amounts are recorded, never granted.
    tier = {1900: "starter", 19000: "starter",
            7900: "team", 79000: "team"}.get(amount)
    plan = tier or "unknown"

    # `completed` is NOT the same as `paid`. Stripe: "A completed checkout
    # session does not mean that there was a successful payment" - the event
    # carries the money's real state in payment_status (one of `paid`,
    # `unpaid`, `no_payment_required`). With an async method (bank debit,
    # vouchers, Boleto, SEPA) the session completes with `unpaid` and settles
    # days later via checkout.session.async_payment_succeeded.
    #
    # Only an EXPLICIT `unpaid` blocks fulfillment. A missing/unknown value is
    # treated as settled, which is deliberate: payment_status is always present
    # on a real session, so the only way to reach that branch is a malformed or
    # unexpected payload - and failing closed there would mean taking a paying
    # customer's money and handing them nothing. Blocking on the positive
    # evidence of non-payment closes the async hole without risking a false
    # negative on the normal card path.
    payment_status = str(sess.get("payment_status") or "").lower()
    if payment_status == "unpaid":
        # Awaiting settlement. Do NOT grant and do NOT write a customer row —
        # the async_payment_succeeded handler above will do both when the money
        # actually lands. Recorded so the open sale is visible in the meantime.
        _record_grant_failure("payment_not_settled",
                              sess.get("id", ""), email,
                              f"payment_status={payment_status}",
                              sess.get("client_reference_id") or "")
        return {"received": True, "granted": False,
                "reason": "payment not settled", "payment_status": payment_status}

    return fulfill_paid_session(sess, source="checkout.session.completed")


@router.get("/v1/billing/{email}")
def billing_status(email: str, token: str = ""):
    """Customer plan lookup — OWNER-ONLY (Opus audit round 3: was an open
    email-enumeration oracle). Token = HMAC-SHA256("billing:<email>",
    AL_ADMIN_SECRET), truncated to 32 hex chars; the operator computes it,
    customers never see billing state of other emails."""
    import hashlib as _h, secrets as _secrets, hmac as _hmac
    admin_secret = os.environ.get("AL_ADMIN_SECRET", "")
    # keyed digest: sha256(secret || email) truncated to 128 bits — constant-time compare
    expected_token = _h.sha256(admin_secret.encode() + b"billing:" + email.lower().encode()).hexdigest()[:32] if admin_secret else ""
    if not (admin_secret and token and expected_token) or not _secrets.compare_digest(token, expected_token):
        raise HTTPException(401, "owner only (billing status is not public)")
    for line in (CUSTOMERS_FILE.read_text().splitlines() if CUSTOMERS_FILE.exists() else []):
        try:
            r = json.loads(line)
            if r.get("email", "").lower() == email.lower() and r.get("status") == "active":
                return {"email": email, "plan": r.get("plan"), "status": "active"}
        except Exception:
            continue
    return {"email": email, "plan": "beta", "status": "free_during_beta"}


def _has_active_non_pass_entitlement(record: dict) -> bool:
    """A paid entitlement a 24h x402 pass must not overwrite.

    Only ACTIVE non-pass entitlements count: a live Stripe/RapidAPI/scarcity
    period is worth more than a 24h window, so the settled payment is honoured
    without shrinking it. An x402 pass does NOT count — renewing it is the
    whole point of a repeat payment — and a lapsed subscription does not
    count either: revoke_pro leaves plan "free" but keeps stripe_customer_id
    for the index, so keying off that field took a lapsed payer's money and
    granted nothing.
    """
    import workspace_engine
    if record.get("plan") not in workspace_engine.PAID_TIERS:
        return False
    if record.get("pro_period_source") == "x402_pass":
        return False
    pro_until = record.get("pro_until")
    return pro_until is None or time.time() < pro_until


@router.post("/v1/billing/checkout")
def create_checkout(request: Request):
    """Gone — the human Stripe checkout door was removed (blueprint v2, 2026-10-11).

    x402 is now the only paid path on the domain. 410 (not 404): the route
    existed, callers in the wild may still hold it, and a typed envelope that
    names the replacement is more useful than a bare missing route. The Stripe
    webhook stays wired — a checkout that was already in flight when this
    shipped can still complete and must still be honoured.
    """
    raise HTTPException(410, detail=error_envelope(
        410, "this endpoint is retired — the human checkout door no longer "
             "exists on this domain. The only paid path is POST "
             "/v1/billing/x402: an x402 payment buys a renewable 24h Pro pass "
             "and the paying wallet becomes the workspace identity.",
        code="endpoint_retired"))


@router.post("/v1/billing/x402")
def x402_billing(request: Request):
    """Mint (or resolve) a workspace from a settled x402 payment.

    The settlement transaction hash is the idempotency key, per spec 3b —
    implemented on the SAME idempotency store /v1/track uses
    (idempotency_begin/store/release in ledger_engine), not a second
    bespoke mechanism. Consequences:

    - Replaying the SAME tx_hash returns the same workspace_id, but the
      raw workspace_key is REDACTED from the cached replay. The key is
      shown exactly once, in the original response; a replay must not
      re-expose it to anyone who can name the tx_hash. Same precedent as
      /v1/track and /v1/budget, which strip the minted agent_secret from
      their cached payloads for the same reason.
    - The pass is RENEWABLE (blueprint v2, 2026-10-11 — x402 is the only
      paid path on the domain). A second purchase from a known wallet resolves
      to its existing workspace with workspace_key: null (the key was already
      issued and only its hash is stored), grants a fresh pass window, and
      nothing is invalidated.
    """
    from ledger_engine import (idempotency_begin, idempotency_store,
                               idempotency_release, error_envelope,
                               IdempotencyKeyTooLongError, IdempotencyConflictError)
    import x402_verify, workspace_engine, mpp_verify

    # ── Workspace binding (D-1647), part 1 — BEFORE any settlement ─────────
    # A caller holding an existing workspace (typically a free /start
    # workspace that hit its agent cap) may attach this payment to it instead
    # of minting a new wallet workspace: send X-Workspace-Id + X-Workspace-Key
    # alongside the payment header. The workspace_key is the credential —
    # a settled payment alone never proves workspace ownership.
    #
    # ORDER IS LOAD-BEARING: mpp_verify.verify_credential settles inside —
    # so header-pair and credential checks must precede the MPP block below,
    # or a bad bind request on the MPP rail would take the money AND 4xx.
    # The payer-dependent conflict checks live in part 2 below: the payer is
    # only knowable pre-settlement on the x402 rail (decoded from the signed
    # payment header); on MPP there is no header to pre-decode, so a conflict
    # is caught post-settlement by bind_wallet_to_workspace and the pass
    # falls back to the wallet's own workspace — money paid is money
    # honoured, a refused bind never eats the settlement.
    bind_ws = (request.headers.get("x-workspace-id") or "").strip()
    bind_key = (request.headers.get("x-workspace-key") or "").strip()
    if bind_ws or bind_key:
        import identity
        if not (bind_ws and bind_key):
            raise HTTPException(400, detail=error_envelope(
                400, "bind requires BOTH X-Workspace-Id and X-Workspace-Key "
                     "headers", code="bind_headers_incomplete"))
        if identity.resolve_workspace_key(bind_key) != bind_ws:
            raise HTTPException(401, detail=error_envelope(
                401, "workspace_key does not match X-Workspace-Id",
                code="workspace_key_mismatch"))

    # Path A: an MPP credential can pay the same x402 settlement rail.
    # Check for MPP first because the x402 SDK treats a missing/invalid
    # X-PAYMENT header as a new 402 challenge; an MPP credential in
    # Authorization must be able to short-circuit that.
    mpp_receipt = None
    mpp_auth = request.headers.get("authorization")
    if mpp_auth and mpp_auth.strip().lower().startswith("payment "):
        try:
            mpp_receipt = mpp_verify.verify_credential(mpp_auth)
        except mpp_verify.SettlementOutcomeUnknown as ambiguous:
            # ── MONEY SAFETY: never swallow this one ─────────────────────────
            # The credential reached the settlement rail and then failed, so
            # USDC may already have moved on-chain. Falling through (the old
            # behaviour) answered with the x402 path's generic "payment
            # required — retry with a payment header", which tells an agent
            # that ALREADY PAID to pay again — a double charge, and the settled
            # tx_hash was never recorded so the retry was not even deduplicated.
            #
            # Answer with a distinct, non-retryable status instead. 409, not
            # 402: 402 means "pay me", and paying again is the one thing that
            # must not happen here. The reference is echoed so an operator can
            # reconcile the settlement against the chain.
            logging.error(
                "MPP settlement outcome unknown on /v1/billing/x402 "
                "(reference=%s): %r",
                getattr(ambiguous, "reference", None),
                getattr(ambiguous, "cause", ambiguous))
            raise HTTPException(409, detail=error_envelope(
                409,
                "your payment may have settled but could not be confirmed; do "
                "NOT retry with a new payment — quote this reference to "
                "support and it will be reconciled",
                error_type="payment_outcome_unknown",
                code="mpp_settlement_outcome_unknown"))
        except Exception as mpp_err:  # noqa: BLE001
            # Fall through to x402 path if the MPP credential cannot be
            # verified, so a client using x402 headers is not broken.
            # Safe: verify_credential only raises SettlementOutcomeUnknown once
            # the payment has entered the settlement rail (handled above); every
            # exception that reaches here was raised BEFORE settlement, so
            # nothing settled and a plain "not paid" answer is truthful.
            pass
    # ── Workspace binding (D-1647), part 2 — payer-dependent refusals ──────
    # These need the paying wallet. On the x402 rail it is decoded from the
    # signed payment header, so a conflicted bind is refused before
    # verify_payment settles a cent. On the MPP rail the payer only exists
    # after settlement — those conflicts are handled post-settlement by the
    # bind write + fallback below.
    if bind_ws:
        payer_pre = x402_verify.payer_from_payment_header(request)
        if payer_pre:
            norm = workspace_engine._normalize_wallet(payer_pre)
            target = workspace_engine.get_workspace(bind_ws)
            if (target is not None and target.get("wallet_address")
                    and target["wallet_address"] != norm):
                raise HTTPException(409, detail=error_envelope(
                    409, "this workspace is already bound to a different "
                         "wallet", code="wallet_conflict"))
            other = workspace_engine.get_workspace_by_wallet(norm)
            if other is not None and other["workspace_id"] != bind_ws:
                # Do NOT name the bound workspace_id: the payer is decoded
                # from a signed-but-unverified header, so before settlement
                # anyone can claim to be any wallet — naming ws_ would be a
                # free wallet→workspace oracle.
                raise HTTPException(409, detail=error_envelope(
                    409, "this wallet is already bound to a different "
                         "workspace — renewals resolve it without workspace "
                         "headers; drop the headers to renew it",
                         code="wallet_already_bound"))

    if mpp_receipt:
        # The MPP intent settled via the existing x402 path. Transform its
        # receipt into the same shape x402_verify returns so the rest of the
        # route (idempotency, workspace minting, metrics) is reused.
        #
        # INTEGRITY (proven necessary, not defensive style): the MPP branch must
        # carry the REAL settled values from the x402 result, never synthesize
        # them. A synthesized receipt mints a workspace with NO payment behind
        # it and bypasses the recipient check further down. Two concrete attacks
        # were reproduced and now fail closed:
        #   1. a receipt with NO stashed settlement result (result == {}) fell
        #      through to `verified: True` and minted a free workspace + key;
        #   2. a settlement whose recipient was NOT our pay_to, and whose amount
        #      was 1 atomic unit, ALSO minted — because this branch overwrote
        #      `recipient` with our own address, so the downstream recipient
        #      check passed by construction.
        # Rule: if the settled result is missing, unverified, or does not carry
        # a payer wallet, this is NOT a payment. Refuse it.
        settled = mpp_receipt.get("result") or {}
        if not settled.get("verified") or not settled.get("payer_wallet"):
            raise HTTPException(402, detail=error_envelope(
                402, "MPP credential presented a receipt with no settled x402 "
                     "payment behind it — refusing to mint a workspace",
                error_type="payment_required_error",
                code="mpp_no_settlement_backing"))
        # Recipient check, done HERE and against the method's own configured
        # pay_to — the address this endpoint advertised in its challenge. The
        # downstream check compares against the X402_* env vars, which are
        # absent on some deployments, so relying on it alone left this path
        # unguarded (reproduced: a settlement to a foreign address minted when
        # no X402_PAY_TO was set).
        #
        # FAIL CLOSED when we cannot determine our own receiving address: an
        # endpoint that does not know who it is cannot verify who was paid, and
        # minting on that basis hands out workspaces for free.
        expected_pay_to = (mpp_verify._load_x402_config() or {}).get("pay_to") or ""
        if not expected_pay_to:
            raise HTTPException(503, detail=error_envelope(
                503, "this service has no receiving address configured, so an "
                     "MPP settlement cannot be verified — refusing to mint",
                error_type="api_error", code="mpp_no_receiving_address"))
        settled_recipient = settled.get("recipient") or ""
        if settled_recipient.lower() != expected_pay_to.lower():
            raise HTTPException(402, detail=error_envelope(
                402, "MPP settlement recipient does not match the address this "
                     "endpoint advertised — refusing to mint",
                error_type="payment_required_error",
                code="mpp_recipient_mismatch"))
        # Pass the settled values through UNCHANGED so the existing recipient /
        # amount / asset checks below run against what actually settled.
        result = settled
    else:
        try:
            result = x402_verify.verify_payment(request)
        except x402_verify.SettlementOutcomeUnknown as ambiguous:
            # Same money-safety rule as the MPP branch above: the payment
            # reached the settlement rail and then failed ambiguously — USDC
            # may have moved. A retryable 402/503 here would invite a second
            # payment on top of the first; answer non-retryable instead.
            logging.error("x402 settlement outcome unknown on "
                          "/v1/billing/x402: %r", ambiguous)
            raise HTTPException(409, detail=error_envelope(
                409,
                "your payment may have settled but could not be confirmed; "
                "do NOT retry with a new payment — quote this reference to "
                "support and it will be reconciled",
                error_type="payment_outcome_unknown",
                code="x402_settlement_outcome_unknown"))
        except x402_verify.X402Unavailable as e:
            # Path A: even when x402 itself is unavailable (e.g. mainnet without CDP
            # creds), emit the MPP challenge if MPP is configured, so MPP-only
            # agents still get a payable challenge. The status stays 503 for x402
            # because that rail cannot settle; the body explains both.
            result = {"verified": False, "error": str(e), "unpaid_response": None}
        except Exception as e:
            # Path A: even when the x402 SDK raises an unexpected error, still
            # emit the MPP challenge if MPP is configured. A generic SDK failure
            # must not hide the MPP-only payment path from discovery agents.
            result = {"verified": False, "error": str(e), "unpaid_response": None}
    if not result["verified"]:
        # The SDK's own response (402 + PAYMENT-REQUIRED header listing price,
        # network and pay_to) is what discovery clients need; forward it
        # verbatim rather than flattening it to a bare 402 string.
        unpaid = result.get("unpaid_response")
        if not unpaid and result.get("error"):
            # x402 unavailable: no SDK response to forward, but we still want
            # to emit the MPP challenge below. Build a minimal typed body.
            unpaid = {"status": 503, "headers": {}, "body": None}
        if unpaid:
            body = unpaid.get("body")
            if not body:
                # The SDK's payment-required envelope is carried in the
                # PAYMENT-REQUIRED *header*, so an unauthenticated caller with
                # an empty or malformed request body got back literally `{}` —
                # a 402 that explains nothing. Keep the header (it is what a
                # discovery client parses) and add the same typed envelope every
                # other endpoint returns, so a human reading the response knows
                # what to do and a generic error handler recognises the shape.
                # The SDK's raw exception text is NOT safe to reflect to an
                # unauthenticated caller: it can carry absolute filesystem paths
                # and internal module names (reproduced: a synthesized error
                # string with "/Users/.../SECRET/path" was echoed verbatim into
                # the public body). But a refusal must still tell the agent which
                # NETWORK this deployment is configured for — an unexplained
                # non-payment surface is its own defect, asserted by
                # test_the_till_envelope_matches_the_configured_network. So name
                # the configured network and drop everything else.
                note = ("payment required — retry with a signed x402 payment "
                        "header (PAYMENT-SIGNATURE or X-PAYMENT); the "
                        "PAYMENT-REQUIRED response header carries the price, "
                        "network and pay_to"
                        if unpaid["status"] == 402 else
                        f"this deployment's x402 rail is not available on "
                        f"{x402_verify.X402_NETWORK} — see /llms.txt for how to "
                        f"pay on an available rail")
                etype = ("api_error" if unpaid["status"] == 503
                         else "payment_required_error")
                body = error_envelope(unpaid["status"], note,
                                      error_type=etype,
                                      code="payment_required" if unpaid["status"] == 402 else "x402_unavailable")
            response_headers = dict(unpaid.get("headers") or {})
            # Path A: add MPP WWW-Authenticate: Payment alongside the existing
            # x402 PAYMENT-REQUIRED header. This lets Stripe/Tempo MPP agents
            # discover and pay this endpoint. Fail closed: no secret means no
            # challenge (a challenge that cannot be verified is worse than none).
            if mpp_verify.requires_mpp_secret_key():
                realm = request.headers.get("host", "aiagentscity.com")
                # This is the UNAUTHENTICATED discovery path: any exception here
                # (an SDK fault, a missing method on a stub, a malformed realm)
                # would turn a public 402/503 into an unhandled 500. The challenge
                # is an enhancement to the response, never a precondition for it,
                # so a failure degrades to "no MPP challenge" — the x402
                # PAYMENT-REQUIRED header is still emitted and the endpoint stays
                # payable. Reproduced: a raising charge() propagated out of the
                # route and the caller saw a bare 500.
                try:
                    mpp_challenge = mpp_verify.build_challenge(request, realm=realm)
                    if mpp_challenge is not None:
                        response_headers["WWW-Authenticate"] = \
                            mpp_challenge.to_www_authenticate(realm)
                except Exception:  # noqa: BLE001 — discovery must never 500
                    pass
            return JSONResponse(status_code=unpaid["status"],
                                content=body,
                                headers=response_headers)
        raise HTTPException(402, detail=error_envelope(
            402, result.get("error") or "payment not verified",
            code="payment_not_verified"))
    wallet = result.get("payer_wallet")
    if not wallet:
        # Same defensive shape as the tx_hash guard below. A settlement with
        # no payer is an identity we cannot key a workspace to; attempting it
        # anyway surfaced as an unhandled sqlite3.IntegrityError -> 500
        # instead of a typed, actionable error.
        raise HTTPException(402, detail=error_envelope(
            402, "payer wallet missing from settlement — no identity to bind "
                 "a workspace to, refusing to mint", code="x402_no_payer_wallet"))
    # Settlement sanity: a verified payment to a FOREIGN recipient must not mint
    # a workspace. `recipient` is the pay_to on the PaymentRequirements the SDK
    # verified the payment against — the one field whose meaning is unambiguous.
    # Defence in depth: under the real SDK that pay_to comes from this service's
    # own X402_PAY_TO config, so a mismatch means the route and the treasury
    # config have drifted apart. X402_RECEIVING_ADDRESS defaults to X402_PAY_TO
    # so the two can never silently diverge when an operator only sets one (the
    # common case) — set X402_RECEIVING_ADDRESS explicitly only if it must differ
    # from X402_PAY_TO for a real reason.
    #
    # WHAT THIS DOES *NOT* CHECK — stated plainly because an earlier comment here
    # claimed otherwise and that claim was false: there is no AMOUNT check and no
    # ASSET check in this route, on either rail. Underpayment refusal rests
    # entirely on the x402 SDK's PaymentRequirements (`price=X402_MINT_PRICE`)
    # being verified by the facilitator under the "exact" scheme — which is why
    # an underpayment cannot currently reach `verified: True`. If this rail ever
    # moves to the "upto" scheme (where partial settlement is legitimate and
    # `settlement_overrides` exist), that missing amount guard becomes
    # load-bearing and MUST be added — comparing against
    # `x402_verify.x402_mint_price_atomic()`, never a literal.
    expected_recipient = os.environ.get("X402_RECEIVING_ADDRESS") or os.environ.get("X402_PAY_TO", "")
    if expected_recipient:
        recipient = result.get("recipient")
        if not recipient or str(recipient).lower() != expected_recipient.lower():
            raise HTTPException(402, detail=error_envelope(
                402, "settlement recipient does not match this service's "
                     "receiving address — refusing to mint",
                code="x402_recipient_mismatch"))
    tx_hash = result.get("tx_hash")
    if not tx_hash:
        # Without a settlement tx_hash there is no replay key, so a resubmit
        # could not be told apart from a fresh payment. Fail closed rather
        # than mint on an undedupable payment.
        raise HTTPException(402, detail=error_envelope(
            402, "settlement transaction hash missing — payment cannot be "
                 "deduplicated, refusing to mint", code="x402_no_tx_hash"))

    try:
        status, cached = idempotency_begin(tx_hash, wallet, "x402_mint")
    except IdempotencyKeyTooLongError as e:
        raise HTTPException(400, detail=error_envelope(
            400, str(e), code="idempotency_key_too_long"))
    except IdempotencyConflictError as e:
        raise HTTPException(409, detail=error_envelope(
            409, str(e), code="idempotency_conflict"))
    if status == "cached":
        return JSONResponse(status_code=cached["status_code"],
                            content=cached["response"])

    bound = False
    bind_error = None
    if bind_ws:
        try:
            # Re-validates wallet↔workspace 1:1 under the mint lock — the
            # pre-settlement check above can race a concurrent bind.
            workspace_engine.bind_wallet_to_workspace(bind_ws, wallet)
            workspace_id, raw_key, bound = bind_ws, None, True
        except workspace_engine.WorkspaceError as e:
            # Settlement already happened: the pass must land on SOME
            # workspace the payer controls. The wallet's own workspace is
            # that fallback — a refused bind never eats the payment. The
            # caller sees the refusal reason in `bind_error`.
            bind_error = str(e)
        except Exception as e:  # noqa: BLE001 — money moved; degrade, never eat
            # A non-WorkspaceError here (corrupt record, IO fault) is a
            # paid-but-ungranted risk: record it for repair and fall back —
            # the fallback grant below is what honours the payment.
            logging.error("x402 bind raised post-settlement (tx %s): %r",
                          tx_hash, e)
            _record_grant_failure("x402_bind_exception", tx_hash, "",
                                  detail=repr(e), workspace_id=bind_ws)
            bind_error = ("internal bind failure — logged for repair; the "
                          "pass was applied to your wallet's workspace")
    if not bound:
        try:
            workspace_id, raw_key = workspace_engine.create_workspace(
                wallet_address=wallet)
        except Exception:
            idempotency_release(tx_hash, wallet, "x402_mint")
            raise

    # Grant the Pro pass this settlement paid for. Every verified, deduplicated
    # settlement reaches this line exactly once (a replayed tx_hash returned
    # the cached response above and never gets here), so each real payment
    # buys its own 24h window — paying again resets the clock forward rather
    # than stacking, which matches "buy a day pass" rather than "bank time."
    #
    # The pass is renewable: a repeat settlement from a known wallet reaches
    # here with raw_key None (the workspace already existed) and is HONOURED —
    # pass window reset, event logged. The one thing a pass must not do is
    # overwrite an entitlement worth MORE than 24h — a live Stripe or RapidAPI
    # period — so only an active non-pass entitlement blocks the grant. A
    # lapsed one does NOT: revoke_pro keeps stripe_customer_id for the index,
    # and keying off that field alone took a former subscriber's payment and
    # granted nothing.
    try:
        existing = None if raw_key is not None else workspace_engine.get_workspace(workspace_id)
        if existing and _has_active_non_pass_entitlement(existing):
            logging.warning("x402 purchase honoured without touching plan: "
                            "workspace %s holds a live %s entitlement",
                            workspace_id,
                            existing.get("pro_period_source") or "paid")
        else:
            workspace_engine.mark_pro(
                workspace_id,
                (existing or {}).get("stripe_customer_id") or "",
                pro_until=time.time() + x402_verify.X402_PRO_PASS_SECONDS,
                period_source="x402_pass",
                tier=x402_verify.x402_pass_tier())
    except Exception as grant_err:
        # Settlement succeeded but the grant failed — the one outcome this
        # route exists to prevent. Record it for repair and KEEP the
        # idempotency row in-flight so a replayed tx_hash is a 409 conflict,
        # not a silent second mint.
        _record_grant_failure("x402_pass_grant_exception", tx_hash, "",
                              detail=repr(grant_err),
                              workspace_id=workspace_id)
        raise

    # amount is USDC atomic units (6 decimals) on the settlement the SDK
    # verified against — convert to cents for the same amount_cents field
    # checkout_completed already reports, so both payment rails roll up
    # together. Never let a malformed/missing amount break a real settlement.
    try:
        amount_cents = round(int(result.get("amount")) / 10_000)
    except (TypeError, ValueError):
        amount_cents = None
    event_kwargs = {"amount_cents": amount_cents} if amount_cents is not None else {}
    metrics.record_event("x402_settled", **event_kwargs)
    import settlement_notifier
    settlement_notifier.notify_settlement(
        tx_hash=tx_hash,
        resource="workspace_mint",
        amount_cents=amount_cents,
        wallet_short=wallet.lower(),
    )
    if bound:
        # The card's demand signal: a free-workspace operator converting by
        # binding their payment to a workspace they already hold.
        metrics.record_onboarding("x402_bound_paid", workspace_id,
                                  **event_kwargs)
        logging.info("x402 bound purchase: wallet %s bound to workspace %s "
                     "(tx %s)", wallet, workspace_id, tx_hash)
    elif raw_key is not None:
        # A genuinely new workspace was minted by this payment.
        metrics.record_onboarding("workspace_minted", workspace_id, source="x402")
        metrics.record_onboarding("x402_paid", workspace_id, **event_kwargs)
    else:
        # Same wallet, a later real payment — resolved to its existing
        # workspace and just extended/renewed the Pro window.
        metrics.record_onboarding("x402_repeat_paid", workspace_id, **event_kwargs)
        logging.info("x402 repeat purchase honoured: wallet %s bought another "
                     "%s pass (tx %s); workspace %s window reset",
                     wallet, x402_verify.X402_MINT_PRICE, tx_hash, workspace_id)

    payload = {"workspace_id": workspace_id, "workspace_key": raw_key}
    if bound:
        payload["bound_wallet"] = wallet
        payload["message"] = (
            "This payment upgraded the workspace named by your "
            "X-Workspace-Id/X-Workspace-Key headers and bound wallet "
            f"{wallet} to it — renewals from this wallet resolve here "
            "without the headers.")
    elif raw_key is None:
        payload["message"] = (
            "This payment resolved to your existing workspace; the original "
            "workspace_key is shown once at mint. To rotate into a fresh key, "
            "POST /v1/billing/x402/recover with a wallet signature.")
    if bind_error:
        # The payment settled but the bind raced/conflicted post-check — the
        # pass landed on the wallet's own workspace instead. Say so plainly.
        payload["bind_error"] = bind_error
        payload["message"] = (
            f"Workspace bind refused after settlement ({bind_error}); the "
            "payment was NOT lost — the pass was applied to the workspace "
            "bound to your paying wallet instead.")
    # SECURITY: the raw workspace_key must never be persisted in the
    # idempotency cache — a replayable cached response would re-expose it to
    # anyone who can name the settlement tx_hash. Same rule (and same shape)
    # as the minted agent_secret on /v1/track and /v1/budget.
    cached_payload = dict(payload)
    cached_payload.pop("workspace_key", None)
    cached_payload["_note"] = ("workspace_key is shown once at claim time and is "
                               "not included in cached (idempotent) replays.")
    idempotency_store(tx_hash, wallet, "x402_mint", cached_payload, 200)
    # Echo the SDK's PAYMENT-RESPONSE settlement headers so the paying client
    # can see its receipt (tx hash, network) alongside the minted workspace.
    response_headers = dict(result.get("settlement_headers") or {})
    # Path A: an MPP-paying client expects a Payment-Receipt header.
    if mpp_receipt:
        response_headers["Payment-Receipt"] = mpp_receipt["receipt"].to_payment_receipt()
    return JSONResponse(status_code=200, content=payload,
                        headers=response_headers)


# ── Wallet-signed key recovery (D-1576) ──────────────────────────────────────
# A workspace minted via POST /v1/billing/x402 binds to the payer wallet, and
# the workspace_key is shown once at mint and never stored — an agent that
# lost the key was permanently locked out of a workspace it paid for. The
# wallet IS the identity, so the recovery proof is a signature, not a shared
# secret: sign `agent-ledger:recover:{wallet}:{timestamp}` (EIP-191
# personal_sign) and we reissue a fresh workspace_key, invalidating the old
# one. eth_account ships in the image via x402[evm].
RECOVER_MAX_SKEW_S = 600
RECOVER_MESSAGE_PREFIX = "agent-ledger:recover:"


@router.post("/v1/billing/x402/recover")
async def x402_recover(request: Request):
    try:
        body = await request.json()
    except Exception:
        body = None
    if not isinstance(body, dict):
        raise HTTPException(400, detail=error_envelope(
            400, "JSON body required: {wallet, timestamp, signature}",
            code="recover_bad_body"))

    wallet = str(body.get("wallet") or "").strip()
    signature = str(body.get("signature") or "").strip()
    try:
        timestamp = int(body.get("timestamp"))
    except (TypeError, ValueError):
        timestamp = 0
    if not re.fullmatch(r"0x[0-9a-fA-F]{40}", wallet) or not signature:
        raise HTTPException(400, detail=error_envelope(
            400, "wallet must be a 0x-prefixed EVM address and signature a "
                 "hex string", code="recover_bad_fields"))
    if abs(time.time() - timestamp) > RECOVER_MAX_SKEW_S:
        raise HTTPException(400, detail=error_envelope(
            400, f"timestamp must be within {RECOVER_MAX_SKEW_S}s of now — "
                 "sign a fresh challenge", code="recover_stale_timestamp"))

    challenge = f"{RECOVER_MESSAGE_PREFIX}{wallet}:{timestamp}"
    try:
        from eth_account import Account
        from eth_account.messages import encode_defunct
        recovered = Account.recover_message(
            encode_defunct(text=challenge), signature=signature)
    except Exception:
        raise HTTPException(401, detail=error_envelope(
            401, "signature could not be recovered — sign "
                 f"`{challenge}` with the wallet's private key "
                 "(EIP-191 personal_sign)", code="recover_bad_signature"))
    if recovered.lower() != wallet.lower():
        raise HTTPException(401, detail=error_envelope(
            401, "signature verifies but not for this wallet",
            code="recover_wrong_wallet"))

    import workspace_engine
    record = workspace_engine.get_workspace_by_wallet(wallet)
    if record is None:
        # The signature proved ownership of the wallet — a 404 here tells the
        # caller "this wallet never paid us", not "you failed auth".
        raise HTTPException(404, detail=error_envelope(
            404, "no workspace is bound to this wallet — it has not paid via "
                 "x402 (or it paid before wallet binding)", code="recover_no_workspace"))

    workspace_id = record["workspace_id"]
    raw_key = workspace_engine.reissue_key(workspace_id)
    logging.warning("x402 recover: wallet %s reissued key for workspace %s",
                    wallet, workspace_id)
    metrics.record_event("x402_recovered")
    return {"workspace_id": workspace_id, "workspace_key": raw_key,
            "plan": record.get("plan"), "tier": record.get("tier"),
            "pro_until": record.get("pro_until"),
            "note": "previous workspace_key is invalidated; store this one — "
                    "it is shown once"}
