"""Per-call payable resources sold over x402 at the city layer (D-1641).

The traffic that actually pays on this host is the x402/agent-commerce fleet —
it finds payable routes via /.well-known/x402 + llms.txt and pays PER CALL for
a resource, not for a workspace mint. These routes sell the satellites'
per-call work. The free bridges in routes_satellite stay unchanged: free is the
funnel, these are the same calls with a price tag.

Money discipline, same as POST /v1/billing/x402:
  - input is validated BEFORE charging — a 422 never costs the payer
  - the settlement recipient must match the configured treasury address
  - the settlement tx_hash is the idempotency key: a replayed payment returns
    the cached resource instead of double-calling the upstream
  - an upstream failure AFTER settlement releases the key, so the same payment
    can retry and be re-served without paying again
  - a settlement whose outcome is ambiguous never gets a retryable 402 —
    that would invite a double charge
"""
from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from datetime import datetime
from typing import Any, Union

from fastapi import APIRouter, Body, HTTPException, Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, ValidationError

import metrics
import routes_satellite
import x402_verify
import ledger_engine
import aw_census_delta
from ledger_engine import (IdempotencyConflictError, IdempotencyKeyTooLongError,
                           error_envelope, idempotency_begin,
                           idempotency_release, idempotency_store)

router = APIRouter()

PROBE_ROUTE = "POST /api/x402/agent-watch/probe"
CENSUS_ROUTE = "GET /api/x402/agent-watch/census"
TRUSTSCAN_ROUTE = "POST /api/x402/trustscan/npm"
JYOTISH_CERTIFY_ROUTE = "POST /api/x402/jyotish/certify"
JYOTISH_ASK_ROUTE = "POST /api/x402/jyotish/ask"

JYOTISH_API_BASE = os.environ.get(
    "JYOTISH_API_BASE", "https://anagata-api.fly.dev"
).rstrip("/")

# The paid census needs the registry membership and the dead list, not just the
# totals. Both live on the same upstream census service as AW_CENSUS_URL.
AW_SERVICE_BASE = routes_satellite.AW_CENSUS_URL.rsplit("/v1/", 1)[0]
AW_ENDPOINTS_URL = f"{AW_SERVICE_BASE}/v1/endpoints"
AW_ALERTS_URL = f"{AW_SERVICE_BASE}/v1/alerts"


def _settle(request: Request, route_key: str):
    """Verify + settle the payment on `request` priced by `route_key`.

    Returns (result, None) on a confirmed settlement, or (result, response)
    where response is the payable answer to send verbatim — the SDK's own 402
    envelope carries the price/network/pay_to in PAYMENT-REQUIRED and IS the
    discovery surface.
    """
    try:
        result = x402_verify.verify_payment(request, route_key)
    except x402_verify.SettlementOutcomeUnknown as e:
        # Money may already have moved — never answer "pay again" here.
        raise HTTPException(502, detail=error_envelope(
            502, "settlement outcome unknown — the payment may already have "
                 "settled; do NOT pay again",
            error_type="api_error", code="settlement_outcome_unknown"))
    except x402_verify.X402Unavailable:
        raise HTTPException(503, detail=error_envelope(
            503, f"this deployment's x402 rail is not available on "
                 f"{x402_verify.X402_NETWORK} — see /llms.txt for how to pay "
                 "on an available rail",
            error_type="api_error", code="x402_unavailable"))
    except Exception:
        raise HTTPException(502, detail=error_envelope(
            502, "payment processing failed — nothing was settled, safe to retry",
            error_type="api_error", code="x402_processing_error"))

    if result["verified"]:
        return result, None
    unpaid = result.get("unpaid_response") or {"status": 402, "headers": {},
                                               "body": None}
    body = unpaid.get("body")
    if not body:
        body = error_envelope(
            unpaid["status"],
            "payment required — retry with a signed x402 payment header "
            "(PAYMENT-SIGNATURE or X-PAYMENT); the PAYMENT-REQUIRED response "
            "header carries the price, network and pay_to",
            error_type="payment_required_error", code="payment_required")
    return result, JSONResponse(status_code=unpaid["status"], content=body,
                                headers=dict(unpaid.get("headers") or {}))


def _payment_offered(request: Request) -> bool:
    """True when the caller presented an x402 payment.

    Mirrors the two live header conventions in x402_verify (v2 PAYMENT-SIGNATURE,
    v1 X-PAYMENT). Used only to order two duties correctly: an unpaid caller must
    be told the price BEFORE its body is judged (discovery), and a caller who IS
    paying must have its body judged BEFORE any settlement (a 422 never costs
    the payer).
    """
    offered = (request.headers.get("payment-signature")
               or request.headers.get("x-payment"))
    return offered is not None and offered.strip() != ""


def _challenge(request: Request, route_key: str) -> JSONResponse:
    """Answer an unpaid request with the 402 price challenge, body unjudged.

    verify_payment() only crosses the settlement boundary when a payment header
    is present, so with no header this is a pure discovery call — nothing is
    verified, nothing is settled.
    """
    _result, unpaid = _settle(request, route_key)
    if unpaid is None:  # defensive: a request with no payment cannot verify
        raise HTTPException(402, detail=error_envelope(
            402, "payment required", error_type="payment_required_error",
            code="payment_required"))
    return unpaid


def _invalid_body(exc: Exception) -> JSONResponse:
    """422 in the shape these paid routes already use for bad input."""
    msg = "invalid request body"
    errors = getattr(exc, "errors", lambda: [])()
    if errors:
        first = errors[0]
        loc = ".".join(str(p) for p in first.get("loc", ()) if p != "body")
        detail = str(first.get("msg") or msg)
        msg = f"{loc}: {detail}" if loc else detail
    return JSONResponse({"ok": False, "error": msg}, status_code=422)


def _check_recipient(result: dict) -> None:
    """A verified payment to a FOREIGN recipient must not serve the resource."""
    expected = (os.environ.get("X402_RECEIVING_ADDRESS")
                or os.environ.get("X402_PAY_TO", ""))
    recipient = result.get("recipient")
    if expected and (not recipient or str(recipient).lower() != expected.lower()):
        raise HTTPException(402, detail=error_envelope(
            402, "settlement recipient does not match this service's receiving "
                 "address — refusing to serve", error_type="payment_required_error",
            code="x402_recipient_mismatch"))


def _fulfill(result: dict, op: str, work):
    """Dedupe on the settlement tx_hash, run the paid work, cache the answer.

    `work()` returns the response body dict on success or raises HTTPException
    on upstream failure — a failure releases the idempotency slot so the same
    payment retries the resource instead of caching the error.
    """
    tx_hash = result.get("tx_hash")
    if not tx_hash:
        raise HTTPException(402, detail=error_envelope(
            402, "settlement transaction hash missing — payment cannot be "
                 "deduplicated, refusing to serve",
            error_type="payment_required_error", code="x402_no_tx_hash"))
    wallet = result.get("payer_wallet") or "x402"
    try:
        status, cached = idempotency_begin(tx_hash, wallet, op)
    except IdempotencyKeyTooLongError as e:
        raise HTTPException(400, detail=error_envelope(
            400, str(e), code="idempotency_key_too_long"))
    except IdempotencyConflictError as e:
        raise HTTPException(409, detail=error_envelope(
            409, str(e), code="idempotency_conflict"))
    if status == "cached":
        return JSONResponse(status_code=cached["status_code"],
                            content=cached["response"])
    try:
        body = work()
    except BaseException:
        idempotency_release(tx_hash, wallet, op)
        raise
    try:
        cents = round(int(result.get("amount")) / 10_000)
    except (TypeError, ValueError):
        cents = None
    # `wallet` is a public Base address, not a secret — it is what makes "did
    # the same buyer pay twice" (the card's actual demand question) countable.
    kwargs = {"resource": op, "wallet": wallet.lower()}
    if cents is not None:
        kwargs["amount_cents"] = cents
    metrics.record_event("x402_settled", **kwargs)
    import settlement_notifier
    settlement_notifier.notify_settlement(
        tx_hash=tx_hash,
        resource=op,
        amount_cents=cents,
        wallet_short=wallet.lower(),
    )
    idempotency_store(tx_hash, wallet, op, body, 200)
    headers = dict(result.get("settlement_headers") or {})
    return JSONResponse(status_code=200, content=body, headers=headers)


# ── Agent Watch: paid probe ──────────────────────────────────────────────────

@router.post("/api/x402/agent-watch/probe",
             openapi_extra={"requestBody": {
                 "required": True,
                 "content": {"application/json": {
                     "schema": {"$ref": "#/components/schemas/ProbeRequest"}}}}})
def paid_probe(request: Request, body: Any = Body(default=None)):
    """x402-payable endpoint probe — same upstream as the free
    /api/agent-watch/probe, minus the rate limit (the payment IS the limiter).

    Ordering is load-bearing in BOTH directions:
      • an unpaid caller gets the 402 price challenge BEFORE its body is judged,
        so a sweeper that posts an empty body learns the price instead of a 422
        (measured live 2026-10-23: a bare 422 hid this listing from sweepers);
      • a caller who has presented a payment is validated BEFORE settlement, so
        a 422 never costs the payer.
    """
    if not _payment_offered(request):
        return _challenge(request, PROBE_ROUTE)

    try:
        req = routes_satellite.ProbeRequest.model_validate(body or {})
    except ValidationError as exc:
        return _invalid_body(exc)
    err = routes_satellite._url_is_public(req.url)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=422)
    result, unpaid = _settle(request, PROBE_ROUTE)
    if unpaid is not None:
        return unpaid
    _check_recipient(result)

    def work():
        data, uerr = routes_satellite._post_json(
            routes_satellite.AW_PROBE_URL,
            {"url": req.url.strip(), "timeout": 25}, timeout=55)
        if uerr:
            raise HTTPException(502, detail=error_envelope(
                502, "probe backend unreachable right now — payment settled, "
                     "retry with the same payment to be re-served",
                error_type="api_error", code="upstream_unreachable"))
        data = data or {}
        return {"ok": True, "result": {
            "endpoint_url": data.get("endpoint_url") or req.url.strip(),
            "alive": data.get("alive"),
            "latency_p50_ms": data.get("latency_p50_ms"),
            "latency_p95_ms": data.get("latency_p95_ms"),
            "protocol": data.get("protocol"),
            "tool_count": data.get("tool_count"),
            "price_challenge_found": data.get("price_challenge_found"),
            "auth_metadata_present": data.get("auth_metadata_present"),
            "error": data.get("error"),
            "probed_at": data.get("probed_at"),
        }}

    return _fulfill(result, "aw_probe", work)


# ── Agent Watch: paid census ─────────────────────────────────────────────────

@router.get("/api/x402/agent-watch/census")
def paid_census(request: Request):
    """x402-payable ecosystem census — the totals AND the movement between snapshots.

    The free route can only answer "right now": five totals, no history. This one
    diffs the registry membership and the upstream dead list against the last
    stored snapshot and returns added[] / died[] / dead[] / last_seen{} beside the
    same five totals. Callers pass no cursor; the service keeps the history.
    """
    result, unpaid = _settle(request, CENSUS_ROUTE)
    if unpaid is not None:
        return unpaid
    _check_recipient(result)

    def _upstream(url: str, timeout: int, what: str) -> dict:
        data, uerr = routes_satellite._get_json(url, timeout=timeout)
        if uerr or not data:
            raise HTTPException(502, detail=error_envelope(
                502, f"{what} unreachable right now — payment settled, "
                     "retry with the same payment to be re-served",
                error_type="api_error", code="upstream_unreachable"))
        return data

    def work():
        data = _upstream(routes_satellite.AW_CENSUS_URL, 20, "census backend")
        endpoints = _upstream(AW_ENDPOINTS_URL, 25, "census registry")
        alerts = _upstream(AW_ALERTS_URL, 25, "census dead list")
        delta = aw_census_delta.record(
            aw_census_delta.snapshot_path(ledger_engine.DATA_DIR),
            urls=endpoints.get("endpoints") or [],
            dead_pairs=alerts.get("dead") or [],
            dead_total=data.get("dead"),
        )
        return {"ok": True, "census": {
            "total": data.get("total"), "alive": data.get("alive"),
            "dead": data.get("dead"), "unknown": data.get("unknown"),
            "pct_alive": data.get("pct_alive"),
        }, **delta}

    return _fulfill(result, "aw_census", work)


# ── TrustScan: paid npm check ────────────────────────────────────────────────

@router.post("/api/x402/trustscan/npm",
             openapi_extra={"requestBody": {
                 "required": True,
                 "content": {"application/json": {
                     "schema": {"$ref": "#/components/schemas/NpmCheckRequest"}}}}})
def paid_trustscan_npm(request: Request, body: Any = Body(default=None)):
    """x402-payable npm trust check — same verdict as the free
    /api/trustscan/npm form, minus the rate limit.

    Same two-way ordering as the probe: price first for an unpaid caller, body
    judged before settlement for a paying one.
    """
    if not _payment_offered(request):
        return _challenge(request, TRUSTSCAN_ROUTE)

    try:
        req = routes_satellite.NpmCheckRequest.model_validate(body or {})
    except ValidationError as exc:
        return _invalid_body(exc)

    name = (req.package or "").strip()
    if not name:
        return JSONResponse({"ok": False, "error": "enter a package name"},
                            status_code=422)
    if name != name.lower():
        return JSONResponse({"ok": False, "error": "npm names are lowercase",
                             "suggestion": name.lower()}, status_code=422)
    if not routes_satellite.NPM_NAME_RE.match(name):
        return JSONResponse({"ok": False,
                             "error": "that isn't a valid npm package name"},
                            status_code=422)
    result, unpaid = _settle(request, TRUSTSCAN_ROUTE)
    if unpaid is not None:
        return unpaid
    _check_recipient(result)

    def work():
        res = routes_satellite.npm_trust_check(name)
        if isinstance(res, JSONResponse):
            raise HTTPException(502, detail=error_envelope(
                502, "npm registry unreachable right now — payment settled, "
                     "retry with the same payment to be re-served",
                error_type="api_error", code="upstream_unreachable"))
        return res

    return _fulfill(result, "trustscan_npm", work)


# ── JyotisaLean: paid Lean 4 certification & grounded Q&A ───────────────────

class JyotishBirthData(BaseModel):
    dob: str
    tob: str
    lat: float
    lng: float
    tz: Union[float, int, str]


class JyotishAskRequest(BaseModel):
    question: str
    birth_data: JyotishBirthData
    lang: str = "en"


def _validate_jyotish_birth(b: JyotishBirthData) -> str | None:
    """Validate birth data before charging so malformed inputs return a free 422."""
    dob = (b.dob or "").strip()
    if not re.match(r"^\d{4}-\d{2}-\d{2}$", dob):
        return "'dob' must be a date in YYYY-MM-DD format."
    try:
        datetime.strptime(dob, "%Y-%m-%d")
    except ValueError:
        return "'dob' must be a real calendar date in YYYY-MM-DD format."
    if not 1800 <= int(dob[:4]) <= 2100:
        return "'dob' year must be between 1800 and 2100."
    tob = (b.tob or "").strip()
    if not re.match(r"^\d{1,2}:\d{2}$", tob):
        return "'tob' must be a time in HH:MM (24h) format."
    hh, mm = tob.split(":")
    if not (0 <= int(hh) <= 23 and 0 <= int(mm) <= 59):
        return "'tob' hour must be 00-23 and minute 00-59."
    if not (-90.0 <= b.lat <= 90.0):
        return "'lat' must be between -90 and 90."
    if not (-180.0 <= b.lng <= 180.0):
        return "'lng' must be between -180 and 180."
    if isinstance(b.tz, bool):
        return "'tz' must be a numeric UTC offset or an IANA zone name."
    if isinstance(b.tz, (int, float)) and not (-12.0 <= b.tz <= 14.0):
        return "'tz' numeric offset must be between -12 and 14 hours."
    if isinstance(b.tz, str) and not b.tz.strip():
        return "'tz' must be a non-empty IANA zone name or numeric UTC offset."
    return None


def _post_jyotish(path: str, payload: dict, api_key: str,
                  timeout: int = 60) -> tuple[dict | None, str | None]:
    """POST JSON to the upstream JyotisaLean B2B API with X-API-Key auth."""
    base = os.environ.get("JYOTISH_API_BASE", JYOTISH_API_BASE).rstrip("/")
    url = f"{base}{path}"
    raw = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        url,
        data=raw,
        method="POST",
        headers={
            "Content-Type": "application/json",
            "Accept": "application/json",
            "X-API-Key": api_key,
            "User-Agent": "agent-ledger-x402/1.0",
        },
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout) as resp:
            data = json.loads(resp.read().decode("utf-8"))
            if not isinstance(data, dict):
                return None, "invalid upstream response"
            return data, None
    except urllib.error.HTTPError as e:
        return None, f"upstream HTTP {e.code}"
    except Exception as e:
        return None, str(e)


def _inline_json_schema(model: type[BaseModel]) -> dict[str, Any]:
    """Return a self-contained JSON Schema with local $defs inlined for OpenAPI."""
    raw = model.model_json_schema()
    defs = raw.pop("$defs", None) or {}
    if not defs:
        return raw

    def _resolve(node: Any) -> Any:
        if isinstance(node, dict):
            ref = node.get("$ref")
            if isinstance(ref, str) and ref.startswith("#/$defs/"):
                key = ref.split("/", 2)[-1]
                if key in defs:
                    return _resolve(defs[key])
            return {k: _resolve(v) for k, v in node.items()}
        if isinstance(node, list):
            return [_resolve(item) for item in node]
        return node

    return _resolve(raw)


@router.post(
    "/api/x402/jyotish/certify",
    openapi_extra={"requestBody": {
        "required": True,
        "content": {"application/json": {
            "schema": _inline_json_schema(JyotishBirthData)}}}},
)
def paid_jyotish_certify(request: Request, body: Any = Body(default=None)):
    """x402-payable Lean 4.24.0 JyotisaLean birth chart certification.

    D-3993 ordering: quote 402 price before judging body for unpaid callers;
    validate body and upstream key BEFORE settling for paying callers.
    """
    if not _payment_offered(request):
        return _challenge(request, JYOTISH_CERTIFY_ROUTE)

    try:
        req = JyotishBirthData.model_validate(body or {})
    except ValidationError as exc:
        return _invalid_body(exc)
    err = _validate_jyotish_birth(req)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=422)
    api_key = os.environ.get("JYOTISH_B2B_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(503, detail=error_envelope(
            503, "jyotish backend not configured — nothing was settled",
            error_type="api_error", code="jyotish_not_configured"))
    result, unpaid = _settle(request, JYOTISH_CERTIFY_ROUTE)
    if unpaid is not None:
        return unpaid
    _check_recipient(result)

    payload = {
        "dob": req.dob.strip(),
        "tob": req.tob.strip(),
        "lat": req.lat,
        "lng": req.lng,
        "tz": req.tz.strip() if isinstance(req.tz, str) else req.tz,
    }

    def work():
        data, uerr = _post_jyotish(
            "/api/b2b/certify-chart", payload, api_key, timeout=45)
        if uerr or not data:
            raise HTTPException(502, detail=error_envelope(
                502, "jyotish certification backend unreachable right now — "
                     "payment settled, retry with the same payment to be "
                     "re-served",
                error_type="api_error", code="upstream_unreachable"))
        return {
            "ok": True,
            "deterministic": data.get("deterministic", True),
            "lean_verified": data.get("lean_verified"),
            "sav_total": data.get("sav_total"),
            "active_rules_count": data.get("active_rules_count"),
            "cancelled_rules": data.get("cancelled_rules", []),
            "birth_data": data.get("birth_data", payload),
            "certificate": data.get("certificate"),
        }

    return _fulfill(result, "jyotish_certify", work)


@router.post(
    "/api/x402/jyotish/ask",
    openapi_extra={"requestBody": {
        "required": True,
        "content": {"application/json": {
            "schema": _inline_json_schema(JyotishAskRequest)}}}},
)
def paid_jyotish_ask(request: Request, body: Any = Body(default=None)):
    """x402-payable grounded Jyotish Q&A with classical corpus citation checks.

    D-3993 ordering: quote 402 price before judging body for unpaid callers;
    validate body and upstream key BEFORE settling for paying callers.
    """
    if not _payment_offered(request):
        return _challenge(request, JYOTISH_ASK_ROUTE)

    try:
        req = JyotishAskRequest.model_validate(body or {})
    except ValidationError as exc:
        return _invalid_body(exc)
    question = (req.question or "").strip()
    if not question:
        return JSONResponse({"ok": False, "error": "'question' must be non-empty."},
                            status_code=422)
    if len(question) > 4000:
        return JSONResponse({"ok": False, "error": "'question' must be at most 4000 characters."},
                            status_code=422)
    err = _validate_jyotish_birth(req.birth_data)
    if err:
        return JSONResponse({"ok": False, "error": err}, status_code=422)
    lang = (req.lang or "en").strip().lower()
    if lang not in ("en", "hi"):
        return JSONResponse({"ok": False, "error": "'lang' must be 'en' or 'hi'."},
                            status_code=422)
    api_key = os.environ.get("JYOTISH_B2B_API_KEY", "").strip()
    if not api_key:
        raise HTTPException(503, detail=error_envelope(
            503, "jyotish backend not configured — nothing was settled",
            error_type="api_error", code="jyotish_not_configured"))
    result, unpaid = _settle(request, JYOTISH_ASK_ROUTE)
    if unpaid is not None:
        return unpaid
    _check_recipient(result)

    b = req.birth_data
    payload = {
        "question": question,
        "birth_data": {
            "dob": b.dob.strip(),
            "tob": b.tob.strip(),
            "lat": b.lat,
            "lng": b.lng,
            "tz": b.tz.strip() if isinstance(b.tz, str) else b.tz,
        },
        "lang": lang,
    }

    def work():
        data, uerr = _post_jyotish(
            "/api/b2b/ask", payload, api_key, timeout=95)
        if uerr or not data:
            raise HTTPException(502, detail=error_envelope(
                502, "jyotish Q&A backend unreachable right now — "
                     "payment settled, retry with the same payment to be "
                     "re-served",
                error_type="api_error", code="upstream_unreachable"))
        return {
            "ok": True,
            "answer": data.get("answer"),
            "citation_status": data.get("citation_status"),
            "citation_resolved": data.get("citation_resolved"),
            "citation_total": data.get("citation_total"),
            "citations": data.get("citations", []),
            "accuracy_gate": data.get("accuracy_gate"),
        }

    return _fulfill(result, "jyotish_ask", work)
