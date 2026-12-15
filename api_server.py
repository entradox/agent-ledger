#!/usr/bin/env python3
"""AgentLedger — REST API.

Endpoints:
  GET  /health                       — liveness
  POST /v1/track                     — record a spend entry
  POST /v1/budget                    — set budget caps
  POST /v1/check                     : may this agent spend X now? (read-only)
  POST /v1/approvals                 — request a one-shot spend permit
  GET  /v1/approvals                 — list permits (agent or workspace scope)
  POST /v1/approvals/{id}/decide     — owner approves/denies (workspace_key only)
  GET  /v1/report/{agent_id}         — spend report
  GET  /v1/alerts/{agent_id}         — alerts for agent
  GET  /v1/agents                    — list all tracked agents
  GET  /stats                        — usage counters
  GET  /.well-known/agent.json       — AEO capability manifest
"""
import html, json, os, re, sys, time, hmac, hashlib, uuid
from pathlib import Path
from typing import Optional
sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
from ledger_engine import (
    track, set_budget, get_budget, report, list_agents, _ledger_path,
    ensure_agent_secret, claimed_agent_count, MAX_AMOUNT_CENTS,
    AuthError, ValidationError, BudgetExceededError, BetaCapExceededError,
    WorkspaceKeyRequiredError,
    validate_agent_id as le_validate_agent_id, pro_active, BETA_AGENT_CAP,
    AL_API_VERSION, error_envelope, IdempotencyKeyTooLongError,
    IdempotencyConflictError, idempotency_begin, idempotency_store,
    idempotency_release, scarcity_claims_left,
)
import metrics
import sat_translate
import x402_verify
from client_ip import client_ip

from fastapi import FastAPI, HTTPException, Request
from starlette.exceptions import HTTPException as StarletteHTTPException
from fastapi.openapi.utils import get_openapi
from fastapi.responses import (PlainTextResponse, HTMLResponse, JSONResponse,
                               RedirectResponse, Response)
from pydantic import BaseModel, Field
import uvicorn

APP_VERSION = "0.4.7"  # single source for /health + FastAPI metadata
app = FastAPI(title="AgentLedger API", version=APP_VERSION)

# ── OpenAPI augmentation for agent payment-directory discovery (D-1293) ──────
# x402scan (the main x402 directory) FOUND this service via /openapi.json but
# REFUSED to register the payable endpoint:
#
#   registerFromOrigin -> {"success": false, "error": {"type": "noValidResources",
#     "message": "No valid x402 or free (SIWX) resources were found for this
#      origin"}}, failed: 1, skipped: 75, failedDetails: [{"url":
#      "/v1/billing/x402", "error": "validation: Missing input schema — add a
#      requestBody or parameter schema to your OpenAPI spec so agents know what
#      to send"}]
#
# Verified live 2026-09-16. The route takes a raw Request and reads no body, so
# FastAPI emitted no requestBody, and the endpoint was classified
# non-invocable and dropped — the one route that can actually take money was
# the one route the catalogue could not list.
#
# This is applied as an override rather than via openapi_extra= on the route so
# EVERY payment value is read from the same live config the endpoint charges
# from. That is the project's standing drift rule (the `eip155:845` bug, the
# hardcoded testnet asset, the stale mainnet copy): a second literal copy of
# price/network/asset is a second thing that can go wrong silently.
_ORIGINAL_OPENAPI = app.openapi


def _augmented_openapi():
    if app.openapi_schema:
        return app.openapi_schema
    schema = _ORIGINAL_OPENAPI()
    try:
        import x402_verify
        import mpp_verify
        net = _x402_network()
        asset = _x402_asset()
        pay_to = _x402_pay_to()
        amount = str(x402_verify.x402_mint_price_atomic())
        op = schema["paths"].get("/v1/billing/x402", {}).get("post")
        if op is not None:
            op["requestBody"] = {
                "required": False,
                "description": (
                    "No body is required — the payment rides in the "
                    "PAYMENT-SIGNATURE (or X-PAYMENT) header. Send an empty "
                    "JSON object to ask for the 402 challenge."),
                "content": {"application/json": {"schema": {
                    "type": "object", "properties": {},
                    "example": {},
                }}},
            }
            resp = op.setdefault("responses", {})
            resp["200"] = {
                "description": "Paid Pro pass minted or renewed for the paying wallet.",
                "content": {"application/json": {"schema": {
                    "type": "object",
                    "required": ["workspace_id", "plan", "pro_until"],
                    "properties": {
                        "workspace_id": {"type": "string"},
                        "workspace_key": {"type": "string"},
                        "plan": {"type": "string"},
                        "pro_until": {"type": "string"},
                        "tx_hash": {"type": "string"},
                    },
                }}},
            }
            resp["402"] = {
                "description": (
                    "Payment required. The PAYMENT-REQUIRED response header "
                    "carries the base64url x402 challenge (price, network, "
                    "asset, payTo, maxTimeoutSeconds)."),
                "headers": {"PAYMENT-REQUIRED": {
                    "description": "base64url x402 payment challenge",
                    "schema": {"type": "string"}}},
                "content": {"application/json": {"schema": {
                    "type": "object",
                    "properties": {"error": {"type": "object"}}}}},
            }
            offer = mpp_verify.mpp_offer_dict(path="/v1/billing/x402")
            op["x-payment-info"] = {
                # HARD CONSTRAINT, proven by Stripe/Tempo's own validator
                # (`npx mppx@latest validate`): you CANNOT mix offers[] with flat
                # payment-info fields at the same level. Doing so fails the
                # document with "Cannot mix offers with flat payment info
                # fields" and the endpoint stops being discoverable as MPP.
                # So `offers` OWNS the top level, and the D-1293 x402scan keys
                # (which must all survive) live under the nested `x402` key.
                # Do not "simplify" this by flattening — it was tried and the
                # validator rejected it.
                "offers": [offer],
                "x402": {
                    "protocols": [{"protocol": "x402", "version": 2,
                                   "scheme": "exact", "network": net}],
                    "pricingMode": "fixed",
                    "currency": "USDC",
                    "amountUnit": "atomic",
                    "amount": offer["amount"],
                    "asset": asset,
                    "network": net,
                    "payTo": pay_to,
                    "priceUsd": float(str(x402_verify.X402_MINT_PRICE).lstrip("$")),
                    "priceDescription": (
                        f"{x402_verify.X402_MINT_PRICE} USDC buys a "
                        f"{round(x402_verify.X402_PRO_PASS_SECONDS / 3600)}h Pro "
                        "pass on a workspace bound to the paying wallet"),
                },
            }
        # Per-call payable resources (D-1641): same payable markings as the
        # mint route — the 402 response + nested x402 payment-info — so
        # x402scan/indexers catalogue each resource with its own price. Their
        # request bodies come from the routes' pydantic models for free.
        for rk, spec in x402_verify.RESOURCE_ROUTES.items():
            rpath = rk.split(" ", 1)[1]
            rmethod = rk.split(" ", 1)[0].lower()
            pop = schema["paths"].get(rpath, {}).get(rmethod)
            if pop is None:
                continue
            _r200 = {
                "/api/x402/agent-watch/probe": {
                    "type": "object",
                    "required": ["url", "alive", "latency_ms", "tools"],
                    "properties": {
                        "url": {"type": "string"},
                        "alive": {"type": "boolean"},
                        "latency_ms": {"type": "number"},
                        "tools": {"type": "array", "items": {"type": "string"}},
                        "tx_hash": {"type": "string"},
                    },
                },
                "/api/x402/agent-watch/census": {
                    "type": "object",
                    "required": ["alive", "dead", "unknown", "added", "died", "last_seen"],
                    "properties": {
                        "alive": {"type": "integer"},
                        "dead": {"type": "integer"},
                        "unknown": {"type": "integer"},
                        "added": {"type": "array", "items": {"type": "string"}},
                        "died": {"type": "array", "items": {"type": "string"}},
                        "last_seen": {"type": "object"},
                    },
                },
                "/api/x402/trustscan/npm": {
                    "type": "object",
                    "required": ["package", "score", "grade", "findings"],
                    "properties": {
                        "package": {"type": "string"},
                        "score": {"type": "integer"},
                        "grade": {"type": "string"},
                        "findings": {"type": "array", "items": {"type": "object"}},
                    },
                },
                "/api/x402/jyotish/certify": {
                    "type": "object",
                    "required": ["verified", "sav_total", "proof_hash"],
                    "properties": {
                        "verified": {"type": "boolean"},
                        "sav_total": {"type": "integer"},
                        "proof_hash": {"type": "string"},
                    },
                },
                "/api/x402/jyotish/ask": {
                    "type": "object",
                    "required": ["answer", "grounded", "citations"],
                    "properties": {
                        "answer": {"type": "string"},
                        "grounded": {"type": "boolean"},
                        "citations": {"type": "array", "items": {"type": "string"}},
                    },
                },
            }
            pop.setdefault("responses", {})["200"] = {
                "description": f"Successful paid {spec['service_name']} response.",
                "content": {"application/json": {"schema": _r200.get(
                    rpath, {"type": "object", "properties": {"ok": {"type": "boolean"}}})}},
            }
            pop.setdefault("responses", {})["402"] = {
                "description": (
                    "Payment required. The PAYMENT-REQUIRED response header "
                    "carries the base64url x402 challenge (price, network, "
                    "asset, payTo, maxTimeoutSeconds)."),
                "headers": {"PAYMENT-REQUIRED": {
                    "description": "base64url x402 payment challenge",
                    "schema": {"type": "string"}}},
                "content": {"application/json": {"schema": {
                    "type": "object",
                    "properties": {"error": {"type": "object"}}}}},
            }
            pop["x-payment-info"] = {
                "x402": {
                    "protocols": [{"protocol": "x402", "version": 2,
                                   "scheme": "exact", "network": net}],
                    "pricingMode": "fixed",
                    "currency": "USDC",
                    "amountUnit": "atomic",
                    "amount": str(x402_verify.x402_resource_price_atomic()),
                    "asset": asset,
                    "network": net,
                    "payTo": pay_to,
                    "priceUsd": float(str(spec["price"]).lstrip("$")),
                    "priceDescription": (
                        f"{spec['price']} USDC per call — {spec['service_name']}"),
                },
            }
        # MPP discovery spec: x-service-info is a ROOT-LEVEL OpenAPI document
        # extension (sibling of openapi, info, paths), NOT an info member.
        # Verified against https://mpp.dev/advanced/discovery ("x-service-info …
        # add service-level metadata to the document root").
        schema["x-service-info"] = {"docs": {"llms": "/llms.txt"}}
        # The trust-and-outcome product map (D-1644): slot/direction/connect
        # as root-level extension fields so an agent can classify every
        # product without parsing prose. Generated from city_registry.json.
        try:
            import city_index
            schema["x-products"] = city_index.openapi_products()
            schema["x-frame"] = city_index.frame()
        except Exception:
            pass

        info = schema.setdefault("info", {})
        info["x-guidance"] = (
            "AgentLedger is per-agent AI spend tracking with ENFORCED budget "
            "caps. Two ways in, both machine-only. (1) FREE, no wallet: "
            "POST /start mints a workspace_key (shown once) with no signup and no "
            "card — GET /start only renders the form and does NOT mint. Claim an agent "
            "with the key in the body of POST /v1/track, set a cap with "
            "POST /v1/budget, then route traffic through /proxy/{provider}/... "
            "so an over-budget call is refused with 402 BEFORE the provider is "
            "contacted. (2) PAID, no human: POST /v1/billing/x402 with a "
            "wallet-signed x402 payment mints a workspace bound to the paying "
            "wallet. NOTE: a workspace_key claims NEW agents; an agent_secret "
            "writes to an existing one. Plain POST /v1/track can reject the "
            "ledger write that would cross a cap but cannot un-spend a charge "
            "that already happened — only the proxy/wrapper path stops money.")
    except Exception:
        # Discovery must never 500 because x402 is unconfigured on a dev box.
        pass
    app.openapi_schema = schema
    return schema


app.openapi = _augmented_openapi

from routes_agents import router as agents_router
app.include_router(agents_router)

# The proxy (D-1222): the only surface where a cap stops money rather than a
# ledger write. Pass-through — the caller's provider credential is forwarded,
# never stored.
from routes_workspace import router as workspace_router
app.include_router(workspace_router)

from routes_proxy import router as proxy_router
app.include_router(proxy_router)

# Human-facing JSON bridges to the satellite products (forms on /agent-watch
# and /trust-scan). Read-only, no auth, rate-limited per IP.
from routes_satellite import router as satellite_router
app.include_router(satellite_router)
# Per-call x402-payable bridges to the satellites (D-1641): X402_RESOURCE_PRICE
# per call, real Base mainnet settlement, same money discipline as the workspace mint.
from routes_paid import router as paid_router
app.include_router(paid_router)

@app.exception_handler(HTTPException)
@app.exception_handler(StarletteHTTPException)
async def _typed_error_handler(request: Request, exc: HTTPException):
    """Single source for the typed error envelope on every REST error path
    (launch-kit v0.3). Raise sites that already pass an envelope dict as
    `detail` (via error_envelope()) pass through unchanged; anything still
    raising a plain string gets wrapped here so no path is ever untyped —
    without changing any status code."""
    if isinstance(exc.detail, dict) and "error" in exc.detail:
        return JSONResponse(status_code=exc.status_code, content=exc.detail)
    if exc.status_code == 404:
        # Wrong-path = discovery moment (D-1644, J6): an agent that mistyped
        # a path should land on the index, not a bare error. API-prefixed
        # 404s stay plain — a missing workspace is an error, not a product
        # discovery question.
        path = request.url.path
        api_path = path.startswith(("/v1/", "/api/", "/mcp", "/proxy/"))
        wants_html = "text/html" in (request.headers.get("accept") or "")
        if not api_path:
            # F6: a raise site that supplied a non-default detail ("server.json
            # not deployed") keeps its specific message — a monitor probing a
            # broken deploy must see the real cause, not a generic redirect.
            specific = (exc.detail if isinstance(exc.detail, str)
                        and exc.detail != "Not Found" else None)
            detail = specific or "path not found — the product index is attached"
            try:
                import city_index
                if wants_html:
                    return HTMLResponse(status_code=404,
                                        content=city_index.NOT_FOUND_PAGE)
                return JSONResponse(
                    status_code=404,
                    content={**error_envelope(404, detail, code="not_found"),
                             "index": city_index.index_payload()})
            except Exception:
                # F2: a missing/corrupt registry degrades to the plain
                # envelope — the 404 handler itself must never 500 a typo.
                return JSONResponse(
                    status_code=404,
                    content=error_envelope(404, detail, code="not_found"))
    return JSONResponse(status_code=exc.status_code,
                         content=error_envelope(exc.status_code, str(exc.detail)))
DATA_DIR = Path(os.environ.get("AGENT_LEDGER_DATA", os.path.expanduser("~/.agent-ledger")))
COUNTS_FILE = DATA_DIR / "counts.jsonl"

# reach paths tracked for unique-ip-hash "reach" telemetry
# Paths whose distinct-visitor count is tracked (ip_bucket). D-1321: the old 9-path list
# omitted the product landing pages, so AgentLedger's REAL landing page (/agent-ledger,
# 21 KB, carries the pitch and the pricing, links to /start) was invisible to metrics, while
# the numerator (/start) was counted against a denominator (/ = the AI Agent City umbrella
# hub, which cannot convert — it lists products and has no price and no /start link).
# The "92% never reach the mint" figure was arithmetic over two different populations, not
# user behaviour. Guarded by test_reach_instrumentation.py, which fails if any registered
# HTML GET route is neither listed here nor explicitly exempted with a reason.
REACH_PATHS = frozenset({"/", "/start", "/status", "/llms.txt", "/server.json",
                          "/.well-known/glama.json", "/.well-known/mcp/server-card.json",
                          "/stats", "/mcp/",
                          # Product landing pages (D-1321)
                          "/agent-ledger", "/quickstart",
                          # BFCM Campaign-in-a-Box (D-3942): the offer and the
                          # sample are both pre-purchase funnel entries.
                          "/bfcm", "/bfcm/sample"})

# HTML routes deliberately NOT in REACH_PATHS, each with a reason. A route may only be
# absent from REACH_PATHS if it appears here; otherwise the guard test goes RED. This exists
# because the previous list was hand-maintained with nothing noticing what was missing.
REACH_EXEMPT = {
    "/privacy": "legal boilerplate, not a product surface with a CTA",
    "/terms": "legal boilerplate, not a product surface with a CTA",
    "/about": "company/contact page, reached from footers, not a funnel entry",
    "/security": "informational, reached from footers, not a funnel entry",
    "/reliability": "informational, reached from footers, not a funnel entry",
    "/compare": "comparison page reached mid-funnel, not a funnel entry",
    "/v1/dashboard": "authenticated workspace UI, not a public funnel entry",
    "/perimeter-watch": "different product's landing page — instrument when it gets a funnel",
    "/cited": "different product's landing page — instrument when it gets a funnel",
    "/agent-watch": "different product's landing page — instrument when it gets a funnel",
    "/trust-scan": "different product's landing page — instrument when it gets a funnel",
    "/products": "umbrella stack page, reached mid-funnel, not a funnel entry",
    "/developers": "machine-readable surfaces index, not a funnel entry",
    "/changelog": "informational release log, not a funnel entry",
    "/bfcm/thanks": "post-purchase confirmation page, reached only after checkout — not an entry point",
}

# D-1404 / item 3.5. /pricing and /upgrade are ADDED to REACH_PATHS, not exempted.
# They are funnel entries by construction: /upgrade exists precisely to convert a
# capped workspace, and /pricing is the page a comparing buyer reads before paying.
# Exempting them would have hidden the newest pay surfaces from the funnel counter —
# the reach guard exists to stop exactly that kind of silent gap, so the honest fix
# is to track them. /demo is the same class — the landing page's "Try the live
# demo" CTA makes it a top-of-funnel surface, so it is tracked, not exempted.
REACH_PATHS = REACH_PATHS | {"/pricing", "/upgrade", "/manifesto", "/demo",
                             # /workbench is a funnel entry by construction —
                             # it carries the npx install line that mints the
                             # --attempt id feeding setup_connect_funnel.
                             "/workbench"}

# Two HTML routes that are real pages but not funnel entries: /dashboard is the
# workspace-owner tool surface (the key is pasted in the browser after signup —
# nobody lands there pre-conversion), and /v1/report/{agent_id}/html is the
# agent's own report, reached by credential header or minted share token.
REACH_EXEMPT.update({
    "/dashboard": "workspace-owner tool surface, reached post-signup with a key in hand",
    "/v1/report/{agent_id}/html": "authenticated agent report (X-Agent-Secret or share token), not a funnel entry",
})

# ── canonical address — one origin, declared once (2026-09-21) ──────────────
# This app is reachable on TWO hosts that serve BYTE-IDENTICAL html: the public
# domain and the raw Railway origin it runs behind. Verified 2026-09-21 — all
# 10 probed pages hashed the same on both hosts. 11 of 12 indexable pages
# emitted no rel=canonical at all (only /benefits/, served by a separate
# service, had one). With identical content on two hosts and no canonical, a
# crawler has nothing telling it which address is the real one, so the index
# can attribute these pages to the Railway subdomain — which is what the
# branded search result showed.
#
# Read from config, never hardcoded per page: the same drift rule this file
# already applies to X402_NETWORK (a literal copy goes stale the moment the
# deployment changes).
PUBLIC_ORIGIN = os.environ.get("AL_PUBLIC_ORIGIN", "https://aiagentscity.com").rstrip("/")

# Surfaces that must never be indexed, and must never carry a canonical: the
# credential-entry page and the authenticated operator UI. Both are private.
#
# `/dashboard` earns its place here for a second reason. It is the page where a
# user PASTES A WORKSPACE KEY, and it is guarded by
# tests/test_workspace_dashboard.py::test_the_dashboard_forbids_every_external_resource,
# which asserts no `https://` appears in its bytes at all: the page must not
# reference a single external origin, so a compromised CDN or a typosquat can
# never be resolved from a page that handles credentials. Injecting a canonical
# URL into it is a regression under that rule, and the guard caught it.
#
# `/demo` is deliberately ABSENT: it is a public marketing surface with no
# credential, so it is indexable and gets a canonical like any other page.
NOINDEX_PATHS = frozenset({"/dashboard", "/v1/dashboard"})


# Hosts this app is reachable on that are NOT the public address. A request
# landing on one of these is a duplicate of the public origin, so it is
# redirected permanently rather than served: two hosts serving byte-identical
# pages split link equity and let the index pick the wrong one as authoritative
# (verified 2026-09-21 — branded search returned the railway subdomain).
#
# A 308 keeps the method and body, so an in-flight bookmark or an agent pointed
# at this origin still lands on the real page rather than a 404 that would look
# like an outage.
#
# SCOPE — deliberately NOT a blanket host rewrite. Two classes of request must
# keep being served from this origin, because redirecting them breaks something
# that is not a page:
#
#   1. Machine/infrastructure paths (/health, /mcp, /openapi.json, ...). A
#      platform or fleet health check that follows redirects still passes, but
#      one that does not will read the 308 as a failure and take the service
#      down. Health must be cheap and direct; send it nowhere.
#   2. Non-GET methods. A 308 preserves method+body by spec, but that is only a
#      guarantee for clients that implement it correctly. POSTs here carry the
#      money path — a client that mishandles a redirect on POST could duplicate
#      or drop a charge. Duplicate content is a GET-only problem, so it gets a
#      GET-only fix.
LEGACY_HOSTS = frozenset({
    "agent-ledger-production-0ff8.up.railway.app",
})

# Paths served directly from the legacy origin, never redirected. Anything
# under these prefixes keeps working exactly as it did before the host fix.
LEGACY_HOST_EXEMPT_PREFIXES = (
    "/health",
    "/mcp",
    "/v1/",
    "/openapi.json",
    "/docs",
    "/redoc",
)


@app.middleware("http")
async def _canonical_host_middleware(request: Request, call_next):
    """Send page GETs on a duplicate host to the public origin.

    Scoped to `GET` requests for indexable pages only — see LEGACY_HOSTS above
    for why machine paths and non-GET methods are deliberately exempt.
    """
    host = (request.headers.get("host") or "").split(":")[0].lower()
    if host in LEGACY_HOSTS and request.method == "GET":
        path = request.url.path
        if not path.startswith(LEGACY_HOST_EXEMPT_PREFIXES):
            target = f"{PUBLIC_ORIGIN}{path}"
            if request.url.query:
                target += f"?{request.url.query}"
            return RedirectResponse(url=target, status_code=308)
    return await call_next(request)


@app.middleware("http")
async def _canonical_middleware(request: Request, call_next):
    """Name each page's canonical address, in ONE place.

    Applied here rather than in each of the ~8 page shells: the shells drift
    independently, so a page added later would silently ship without a
    canonical. One place means no page under this app can be missing one.
    """
    response = await call_next(request)

    # call_next hands back a _StreamingResponse whose body is an ASYNC ITERATOR,
    # not a `.body` attribute (starlette 1.6 — verified, not assumed). Reading
    # `.body` yields None, so a naive version of this middleware silently no-ops
    # while every test still passes: the exact "green but delivers nothing"
    # class this project has shipped before. Drain the iterator instead.
    if request.method != "GET" or response.status_code != 200:
        return response
    if "text/html" not in response.headers.get("content-type", ""):
        return response
    if "content-encoding" in response.headers:
        return response
    try:
        chunks = []
        async for chunk in response.body_iterator:
            chunks.append(chunk if isinstance(chunk, bytes) else str(chunk).encode())
        body = b"".join(chunks)
    except Exception:
        # The iterator raised PARTWAY THROUGH, so some bytes were consumed and
        # discarded. Returning `response` here is NOT safe: its iterator is
        # partially drained, so the client would get a truncated page with the
        # ORIGINAL content-length — a silent corruption. Serving it unmodified
        # is what we wanted; serving half of it is worse than serving none.
        # Nothing can be reconstructed, so fail loudly rather than quietly.
        return PlainTextResponse(
            "canonical injection failed while reading the response body",
            status_code=500,
        )

    # From here the body is IN HAND. Never return `response` again: its
    # iterator is exhausted, so returning it would serve an empty page.
    headers = dict(response.headers)
    headers.pop("content-length", None)  # Response recomputes, or we set it below
    path = request.url.path
    try:
        if path in NOINDEX_PATHS:
            headers["x-robots-tag"] = "noindex, nofollow"
            return Response(content=body, status_code=200, headers=headers)
        if b'rel="canonical"' in body:
            # Already declared upstream (e.g. proxied /benefits/) — leave it.
            headers["content-length"] = str(len(body))
            return Response(content=body, status_code=200, headers=headers)
        link = f'<link rel="canonical" href="{PUBLIC_ORIGIN}{path}">'.encode()
        new_body = body.replace(b"</head>", link + b"</head>", 1)
        headers["content-length"] = str(len(new_body))
        return Response(content=new_body, status_code=200, headers=headers)
    except Exception:
        headers["content-length"] = str(len(body))
        return Response(content=body, status_code=200, headers=headers)


# ── RapidAPI marketplace rail ────────────────────────────────────────────
# The Rapid Runtime authenticates subscribers FOR us: a valid
# X-RapidAPI-Proxy-Secret proves the request crossed RapidAPI's edge (they
# set/strip these headers there — a direct caller's copies mean nothing),
# X-RapidAPI-User names the subscriber, X-RapidAPI-Subscription names their
# plan. Resolve the subscriber to a workspace (minting on first call) and
# inject its workspace_key, so every downstream gate works unchanged and the
# subscriber never handles a credential at all.
RAPIDAPI_MAX_USER_LEN = 128


def _rapidapi_sync_tier(workspace_id: str, rapidapi_user: str,
                        subscription: str) -> None:
    """Reconcile the workspace's tier with the marketplace plan the
    subscriber currently holds. Upgrades only touch free workspaces; the
    downgrade path only touches tiers THIS rail granted (period_source
    'rapidapi') — a Stripe- or x402-paid workspace is never demoted by a
    marketplace header, and a cancelled marketplace subscriber does not get
    to keep a paid tier the gateway stopped billing for."""
    import workspace_engine
    record = workspace_engine.get_workspace(workspace_id)
    if record is None:
        return
    paid = {p.strip().lower() for p in
            os.environ.get("AL_RAPIDAPI_PAID_PLANS", "pro,mega,ultra").split(",")
            if p.strip()}
    if subscription and subscription.lower() in paid:
        if record.get("plan") == "free":
            workspace_engine.mark_pro(
                workspace_id, stripe_customer_id=f"rapidapi:{rapidapi_user}",
                period_source="rapidapi", tier="starter")
    elif (record.get("pro_period_source") == "rapidapi"
            and record.get("plan") in workspace_engine.PAID_TIERS):
        record["plan"] = "free"
        record["agent_cap"] = workspace_engine.WORKSPACE_FREE_AGENT_CAP
        record["pro_until"] = None
        workspace_engine._write_workspace(record)


@app.middleware("http")
async def _rapidapi_workspace_middleware(request: Request, call_next):
    """Inert unless AL_RAPIDAPI_PROXY_SECRET is configured; a missing or
    wrong secret leaves the request exactly as it arrived."""
    secret = os.environ.get("AL_RAPIDAPI_PROXY_SECRET", "")
    provided = request.headers.get("x-rapidapi-proxy-secret", "")
    if not secret or not provided or not hmac.compare_digest(provided, secret):
        return await call_next(request)
    # The Rapid Runtime does not send AL-API-Version and marketplace
    # subscribers cannot be asked to: once the proxy secret verifies, this
    # request is trusted gateway traffic, so pin it to the current version
    # rather than 400 on a header the rail can never supply.
    request.scope["headers"] = [
        (k, v) for k, v in request.scope["headers"]
        if k != b"al-api-version"]
    request.scope["headers"].append(
        (b"al-api-version", AL_API_VERSION.encode()))
    user = (request.headers.get("x-rapidapi-user") or "").strip()
    if user and len(user) <= RAPIDAPI_MAX_USER_LEN:
        import workspace_engine
        workspace_id, raw_key = workspace_engine.rapidapi_credential(user)
        # Replace any client-sent workspace_key: on this rail the proxy
        # secret is the authority, not a header the subscriber typed.
        request.scope["headers"] = [
            (k, v) for k, v in request.scope["headers"]
            if k != b"x-workspace-key"]
        request.scope["headers"].append(
            (b"x-workspace-key", raw_key.encode()))
        try:
            _rapidapi_sync_tier(
                workspace_id, user,
                request.headers.get("x-rapidapi-subscription", ""))
        except Exception:
            pass  # tier reconciliation must never block a paid caller
    return await call_next(request)


def _ip_hash(request: "Request") -> Optional[str]:
    """sha256(client_ip + AL_METRICS_SALT), truncated — never store raw IPs.
    Refuses to hash at all when the salt is unset: an unsalted sha256 over the
    IPv4 space is brute-forceable in seconds, which would silently degrade the
    privacy guarantee into a reversible pseudonym (Morgan review, 2026-09-09)."""
    salt = os.environ.get("AL_METRICS_SALT", "")
    if not salt:
        return None
    client = client_ip(request)
    if not client or client == "unknown":
        return None
    return hashlib.sha256((client + salt).encode()).hexdigest()[:12]


@app.middleware("http")
async def _metrics_middleware(request: Request, call_next):
    response = await call_next(request)
    try:
        path = request.url.path
        # PII redaction: /v1/billing/{email} has the customer's raw email in the
        # path — never let it reach the metrics event log (Morgan review, 2026-09-09).
        if path.startswith("/v1/billing/") and path not in (
                "/v1/billing/checkout", "/v1/billing/x402"):
            # Only the email-bearing path is PII; the two real routes keep
            # their own bucket so the buy funnel stays countable.
            path = "/v1/billing/<redacted>"
        ip_bucket = f"path:{path}" if path in REACH_PATHS or path.startswith("/mcp") else None
        # /v1/setup-event is the one endpoint designed to be called before the
        # caller has any relationship with us — its http record keeps status
        # counts (abuse signal) but never an IP digest (review D-1626). The
        # compare is normalized AND root_path-stripped so the 307's
        # trailing-slash, case variants, and a future prefix mount can't leak
        # the digest this path exists to withhold.
        root_path = request.scope.get("root_path", "")
        routed = path[len(root_path):] if root_path and path.startswith(root_path) else path
        ip = None if routed.rstrip("/").lower() == "/v1/setup-event" else _ip_hash(request)
        metrics.record_event("http", path=path,
                             method=request.scope.get("al.orig_method", request.method),
                              status=response.status_code, ip_hash=ip,
                              ip_bucket=ip_bucket)
    except Exception:
        pass
    return response


@app.middleware("http")
async def _api_current_middleware(request: Request, call_next):
    """The server→client half of the version pair (D-1625).

    Clients already send AL-API-Version on writes (enforced in
    routes_agents._check_api_version); nothing ever told the client which
    version the server IS, so a stale client could only find out by failing.
    Every answer from our own agent surfaces now carries AL-API-Current —
    a client that sends an old AL-API-Version can see it is behind without
    a round-trip.

    Scoped to /v1/* plus our own MCP mount only: /mcp/<satellite> paths are
    reverse-proxied to other products by _SatelliteMcpProxy and must not
    carry this product's version."""
    response = await call_next(request)
    path = request.url.path
    if path.startswith("/v1/") or path in ("/mcp", "/mcp/"):
        response.headers["AL-API-Current"] = AL_API_VERSION
    return response


@app.middleware("http")
async def _head_get_equivalence(request: Request, call_next):
    """Serve HEAD as a headers-only GET.

    starlette 1.x no longer auto-adds HEAD to GET routes, so every HEAD probe
    (sitemap validators, CDN revalidation, some crawlers) drew a 405 while GET
    on the same path served 200 — observed live on /sitemap.xml. Rewriting the
    method at the OUTERMOST middleware (this is defined last, so it wraps the
    others) means redirects, canonical injection and routing all see an
    ordinary GET; we then drain the body and return headers only, preserving
    content-length so the response is byte-identical to a GET minus the body.

    The original method is stashed in scope so metrics can still tell HEAD
    probes apart from real page GETs.
    """
    if request.method != "HEAD":
        return await call_next(request)
    request.scope["al.orig_method"] = "HEAD"
    request.scope["method"] = "GET"
    response = await call_next(request)
    headers = dict(response.headers)
    async for _ in response.body_iterator:
        pass  # drain — leaving it half-read would break keep-alive reuse
    # Restore the real method BEFORE the response is sent: uvicorn validates
    # GET semantics from the shared scope — an empty body against the page's
    # real content-length raised "Response content shorter than
    # Content-Length" and dropped the connection on EVERY head probe
    # (deploy logs, Oct 2026 — the traceback flood also pushed the replica
    # past Railway's 500 logs/sec cap, discarding real messages).
    request.scope["method"] = "HEAD"
    return Response(status_code=response.status_code, headers=headers)


# Security headers (D-1664): applied at the outermost middleware so every
# response carries them — pages, API errors, redirects, 404s alike.
# CSP is scoped to HTML responses we control; /docs and /redoc load assets
# from jsdelivr and get the CDN sources whitelisted instead of a blanket
# 'unsafe-inline' for scripts — our own pages still get inline-allowed
# because the page shells use inline <script>/<style> blocks throughout.
_DOCS_PATHS = {"/docs", "/docs/oauth2-redirect", "/redoc"}
_CSP_SELF = ("default-src 'self'; "
             "script-src 'self' 'unsafe-inline'; "
             "style-src 'self' 'unsafe-inline'; "
             "img-src 'self' data: https:; "
             "font-src 'self' data:; "
             "connect-src 'self'; "
             "frame-ancestors 'none'; base-uri 'self'; form-action 'self'")
_CSP_DOCS = ("default-src 'self'; "
             "script-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
             "style-src 'self' 'unsafe-inline' https://cdn.jsdelivr.net; "
             "img-src 'self' data: https://fastapi.tiangolo.com; "
             "font-src 'self' data:; "
             "connect-src 'self'; "
             "frame-ancestors 'none'; base-uri 'self'; form-action 'self'")


@app.middleware("http")
async def _security_headers_middleware(request: Request, call_next):
    """Standard hardening headers on every response.

    - HSTS: the site is HTTPS-only in production; subdomains included.
    - nosniff: stops MIME confusion on user-influenced content.
    - frame-ancestors 'none' + XFO DENY: clickjacking — /demo takes a
      workspace key, it must never render inside a foreign frame.
    - Referrer-Policy: keeps query strings (which can carry keys) from
      leaking to third-party origins via Referer.
    - Permissions-Policy: nothing on this site needs camera/mic/geo.
    """
    response = await call_next(request)
    h = response.headers
    h.setdefault("Strict-Transport-Security", "max-age=31536000; includeSubDomains")
    h.setdefault("X-Content-Type-Options", "nosniff")
    h.setdefault("X-Frame-Options", "DENY")
    h.setdefault("Referrer-Policy", "strict-origin-when-cross-origin")
    h.setdefault("Permissions-Policy", "camera=(), microphone=(), geolocation=(), interest-cohort=()")
    if "text/html" in h.get("content-type", ""):
        h.setdefault("Content-Security-Policy",
                     _CSP_DOCS if request.url.path in _DOCS_PATHS else _CSP_SELF)
    return response


@app.get("/health")
def health():
    return {"ok": True, "service": "agent-ledger", "version": APP_VERSION}

import threading as _threading
import time as _time

@app.get("/v1/agents")
def get_agents(request: Request):
    """Portfolio-wide listing across every agent_id ever claimed — owner-only.
    (Per-agent data at GET /v1/report/{agent_id}, /v1/tokens/{agent_id}, and
    /v1/alerts/{agent_id} requires X-Agent-Secret or X-Workspace-Key; this
    endpoint is the separate full cross-tenant dump.)"""
    admin_secret = os.environ.get("AL_ADMIN_SECRET", "")
    if not admin_secret or not hmac.compare_digest(request.headers.get("x-al-admin", ""), admin_secret):
        raise HTTPException(401, "owner only")
    return {"agents": list_agents()}

FUNNEL_KINDS = ("track_ok", "auth_fail", "cap_blocked", "validation_fail",
                "budget_set", "mcp_call")

@app.get("/v1/dashboard", response_class=HTMLResponse)
def dashboard(request: Request):
    """Owner-only dashboard: every claimed agent, its spend, and its budget
    status in one page. Same X-Al-Admin guard as /v1/agents and /v1/metrics.
    Server-rendered, no JS — reuses list_agents() + report(), both already
    cheap at current scale (a handful of claimed agents)."""
    admin_secret = os.environ.get("AL_ADMIN_SECRET", "")
    if not admin_secret or not hmac.compare_digest(request.headers.get("x-al-admin", ""), admin_secret):
        raise HTTPException(401, "owner only")

    rows = []
    for a in list_agents():
        r = report(a["agent_id"], days=30)
        budget = r.budget_status or {}
        cap = budget.get("monthly_cap_cents")
        cap_str = f"${cap/100:.2f}/mo cap, {budget.get('pct_used', 0):.0f}% used" if cap else "no cap set"
        alerts_path = DATA_DIR / "agents" / a["agent_id"] / "alerts.jsonl"
        alert_count = sum(1 for _ in open(alerts_path)) if alerts_path.exists() else 0
        rows.append({
            "agent_id": a["agent_id"],
            "has_data": a["has_data"],
            "plan": a["plan"],
            "spend_30d": r.total_spend_cents / 100,
            "cap_str": cap_str,
            "exceeded": bool(budget.get("exceeded")),
            "anomalies": len(r.anomalies),
            "alerts": alert_count,
        })

    def row_html(row):
        # Escape every interpolated field even though agent_id/plan are
        # currently regex/enum-constrained — safe by construction, not by
        # accident, so this doesn't become the unsafe precedent a future
        # free-text column (rail/service) copies (Turing review 2026-09-10).
        flag = " ⚠️" if row["exceeded"] or row["anomalies"] or row["alerts"] else ""
        squat = " (squatted — claimed, no writes)" if not row["has_data"] else ""
        agent_id = html.escape(str(row["agent_id"]))
        plan = html.escape(str(row["plan"]))
        cap_str = html.escape(str(row["cap_str"]))
        return (f"<tr><td>{agent_id}{squat}</td><td>{plan}</td>"
                f"<td>${row['spend_30d']:.2f}</td><td>{cap_str}{flag}</td>"
                f"<td>{row['anomalies']}</td><td>{row['alerts']}</td></tr>")

    body_rows = "\n".join(row_html(r) for r in rows) or "<tr><td colspan=6>No agents claimed yet.</td></tr>"
    page_html = f"""<!doctype html><html><head><meta charset="utf-8">
<title>AgentLedger — Dashboard</title>
<style>
body{{background:#0d1117;color:#e6edf3;font-family:-apple-system,sans-serif;padding:24px}}
table{{border-collapse:collapse;width:100%;max-width:900px}}
th,td{{text-align:left;padding:8px 12px;border-bottom:1px solid #30363d;font-size:13px}}
th{{color:#8b949e;font-weight:600}}
h1{{font-size:20px}} .sub{{color:#8b949e;font-size:12px;margin-bottom:16px}}
</style></head><body>
<h1>AgentLedger — Dashboard</h1>
<div class="sub">{len(rows)} claimed agents · 30-day window · owner-only</div>
<table><tr><th>Agent</th><th>Plan</th><th>30d spend</th><th>Budget</th><th>Anomalies</th><th>Alerts</th></tr>
{body_rows}
</table>
</body></html>"""
    return HTMLResponse(content=page_html)

@app.get("/v1/metrics")
def get_metrics(request: Request):
    """Owner-only telemetry: funnel counters, revenue events, and reach —
    same X-Al-Admin guard as /v1/agents."""
    admin_secret = os.environ.get("AL_ADMIN_SECRET", "")
    if not admin_secret or not hmac.compare_digest(request.headers.get("x-al-admin", ""), admin_secret):
        raise HTTPException(401, "owner only")
    snap = metrics.snapshot()
    totals = snap["totals"]
    last_24h = snap["last_24h"]
    unique_ips = snap["unique_ip_hashes"]
    amount_sums = snap["amount_cents_sum"]

    # Durable counts, so a fresh deploy does not read as "distribution stopped"
    # (in-memory totals reset to zero on boot — see metrics.funnel_from_file).
    try:
        durable = metrics.funnel_from_file()
    except Exception:
        durable = {}
    try:
        durable_amounts = metrics.amount_sums_from_file()
    except Exception:
        durable_amounts = {}

    def _durable(name: str) -> int:
        # `name` is always a key of FUNNEL_KINDS / a fixed module constant, never
        # request-derived — this reads counters, it persists nothing.
        # History can exceed the in-memory counter (which only counts since
        # boot), never the other way round on a single-instance service.
        return max(totals.get(name, 0), durable.get(name, 0))

    funnel = {k: {"total": _durable(k), "last_24h": last_24h.get(k, 0)}
              for k in FUNNEL_KINDS}

    checkout_funnel = {
        "checkout_started": {"total": _durable("checkout_started"),
                              "last_24h": last_24h.get("checkout_started", 0)},
        "checkout_completed": {"total": _durable("checkout_completed"),
                                "last_24h": last_24h.get("checkout_completed", 0)},
        "revenue_events_completed": _durable("checkout_completed"),
        "sum_amount_cents_completed": max(amount_sums.get("checkout_completed", 0),
                                          durable_amounts.get("checkout_completed", 0)),
    }

    # File-backed, so the reach number survives a deploy instead of resetting
    # to zero (the in-memory set is process-lifetime). Falls back to memory if
    # the file can't be read.
    try:
        durable_reach = metrics.reach_from_file()
    except Exception:
        durable_reach = {}
    reach = {path: max(durable_reach.get(f"path:{path}", 0), unique_ips.get(f"path:{path}", 0))
             for path in sorted(REACH_PATHS)}

    # The step funnel (D-1163): where do signups actually stop?
    onboarding = {}
    try:
        onboarding = metrics.onboarding_funnel()
    except Exception:
        pass

    # Paid-resource demand read (D-1641): x402 settlements split by what was
    # bought — mint vs per-call resource — plus distinct + repeat buyers.
    paid_calls = {}
    try:
        paid_calls = metrics.paid_calls_from_file()
    except Exception:
        pass

    # The connect funnel (D-1626): page-render attempt id → registered, per
    # harness. File-scan; empty dict is fine when nothing has reported yet.
    setup_funnel = {}
    try:
        setup_funnel = metrics.setup_connect_funnel()
    except Exception:
        pass

    agents = list_agents()
    with_data = sum(1 for a in agents if a.get("has_data"))
    squatted = sum(1 for a in agents if not a.get("has_data"))

    return {
        "service": "agent-ledger",
        "version": app.version,
        "onboarding": onboarding,
        "setup_connect_funnel": setup_funnel,
        "funnel": funnel,
        "checkout_funnel": checkout_funnel,
        "x402_paid_calls": paid_calls,
        "reach": reach,
        "agents": {
            "claimed": claimed_agent_count(),
            "with_data": with_data,
            "squatted": squatted,
            "cap": None if pro_active() else BETA_AGENT_CAP,
        },
    }

# /stats is fetched by the status page on EVERY page view — cache it so viral
# reader traffic doesn't burn CPU (Railway usage pricing = CPU × traffic).
_stats_cache = {"ts": 0.0, "payload": None}
_stats_lock = _threading.Lock()
STATS_CACHE_TTL = 60.0  # seconds; fine for a funnel counter

@app.get("/stats")
def stats():
    now = _time.time()
    if _stats_cache["payload"] is not None and now - _stats_cache["ts"] < STATS_CACHE_TTL:
        return _stats_cache["payload"]
    with _stats_lock:
        now = _time.time()
        if _stats_cache["payload"] is not None and now - _stats_cache["ts"] < STATS_CACHE_TTL:
            return _stats_cache["payload"]
        from collections import Counter
        c = Counter()
        if COUNTS_FILE.exists():
            # counts.jsonl grows one line per track call forever — read only the
            # tail (last 50K lines) for the counter; older events have negligible
            # effect on a funnel display and unbounded reads cost CPU on every miss
            lines = COUNTS_FILE.read_text().splitlines()
            for line in lines[-50000:]:
                try:
                    c[json.loads(line).get("kind", "?")] += 1
                except (json.JSONDecodeError, KeyError):
                    continue
        # scarcity_claims_left is deliberately NOT served any more: it counted
        # the launch window, and the human self-serve path (/start) does not
        # grant it. A public count for an offer that signup cannot receive is a
        # promise the product does not keep. (Adversarial/editorial review
        # 2026-09-13; the grant was retired in code and left advertised in five
        # places.)
        payload = {"tracked_agents": claimed_agent_count(), "events": dict(c)}
        _stats_cache["payload"] = payload
        _stats_cache["ts"] = _time.time()
        return payload

LLMS_TXT = """# AgentLedger

Per-agent spend management — the Datadog for agent spending. Track spend
across x402/MPP/API-key rails, budget caps, anomaly alerts, audit trails.

Payment acceptance (2026-09-17): POST /v1/billing/x402 accepts x402 payment
(PAYMENT-SIGNATURE / X-PAYMENT header). {MPP_ACCEPTANCE}
The custom `x402-base` method is not Stripe/Tempo — this service does not
hold Stripe/Tempo settlement credentials.

Machine-readable schema: GET /openapi.json (OpenAPI 3) · MCP manifest: GET /server.json
Human/agent status page: GET /status (live health, version, uptime, counters)
Buyer skill (how an agent buys this, as markdown): GET /skill.md
Authentication (credential paths, as markdown): GET /auth.md
Privacy: GET /privacy · Terms: GET /terms

{INDEX_PRODUCTS}
Data handling: cost metadata only — agent id, rail, service label, amount, token
counts, model, timestamp. There is no field for prompt or response content; none
is collected and none is stored. Prompts and responses are never used to train
models, and your data is never sold.

## Ownership (a workspace_key claims; an agent_secret writes)

Claiming a NEW agent_id requires a workspace_key in the body of the first
write (POST /v1/track or /v1/budget). Get one self-serve with no human at
all by paying via POST /v1/billing/x402 (the paying wallet becomes the
workspace identity — {X402_PASS_OFFER}), or by
POST /start — no signup, no login, no card, but capped at 3 agents. (GET /start
renders the form only; it does not mint.)
{X402_SETTLEMENT} {MPP_ACCEPTANCE} Missing or invalid key on a new claim gets 401
workspace_key_required.
That first write mints an `agent_secret` and returns it once, e.g.
{"agent_secret": "...", "_note": "..."}. Save it — every later write to that
same agent_id must include it in the body as "agent_secret" (the
workspace_key is never needed again for that agent), or the request is
rejected with 401. Reads /v1/report, /v1/tokens, and /v1/alerts all require
an X-Agent-Secret or X-Workspace-Key header (either credential proving
access to that agent_id) — missing/wrong gets 401. There is no
unauthenticated read path, on REST or MCP.
A free workspace is capped at 3 agents; a 4th new
agent_id gets 402 with the paid path in the error body: pay via x402{MPP_OR}
yourself for a renewable Pro pass ({X402_PASS_OFFER}) — the only paid path on
this domain. The cap is
per workspace, not site-wide. Amounts per entry are capped at $100,000 and
must be >= 0.
Setting a budget makes it enforced going forward: a track() entry that would
cross the monthly/daily cap is rejected with 402, not just logged.
Dollar caps (monthly_cents/daily_cents) and token caps (monthly_tokens/
daily_tokens) are independent: dollar caps only cover non-"tokens" rails;
token caps only cover rail="tokens" bookkeeping rows. A token-metered agent
(flat-rate billing, no dollar amount per call) needs a token cap set —
a dollar cap alone does not protect it. See ledger_api_docs("budget").

## Validation rules (enforced on every write)

- agent_id: 1-64 chars, letters/digits/./_/-, must start alphanumeric.
  Path traversal ("../", "/", leading dot) is rejected with 422.
- rail: exactly one of "mpp", "x402", "api_key", "manual" (other values → 422).
  The special rail value "tokens" is reserved for internal token-burn
  bookkeeping rows: amount_cents must be 0.
- amount_cents: integer 0-10000000 ($0-$100,000 per entry).
- monthly_cents / daily_cents (budget): integers 0-10000000.

## Endpoints

GET  /health                       — liveness
POST /v1/track                     — record a spend entry (mints/verifies agent_secret)
     body: {"agent_id": str, "rail": str,
            "amount_cents": int (0-10000000) — OPTIONAL: omit it and send
                            tokens_in/tokens_out + model, and the amount is computed from the
                            price table (GET /v1/pricing). An unpriced model is refused with
                            422 model_not_priced rather than recorded as zero.
            "service": str — OPTIONAL when auto-pricing; defaults to the model's provider
            "tokens_in": int (optional), "tokens_out": int (optional), "model": str (optional),
            "workspace_key": str (required to CLAIM a new agent_id),
            "agent_secret": str (required after the first call for this agent_id)}
POST /v1/budget                    — set budget caps (mints/verifies agent_secret); once set,
                                      track() blocks entries that would cross the cap
     body: {"agent_id": str, "monthly_cents": int (0-10000000), "daily_cents": int (optional, 0-10000000),
            "monthly_tokens": int (optional, token-burn cap), "daily_tokens": int (optional, token-burn cap),
            "workspace_key": str (required to CLAIM a new agent_id),
            "agent_secret": str (required after the first call for this agent_id)}
POST /v1/check                     : ask BEFORE spending: allowed true/false + reason code, estimate,
                                      the price used, and every budget window (cap/spent/remaining).
                                      Same decision the /proxy gate enforces. Read-only: records and
                                      reserves nothing. Requires X-Agent-Secret or X-Workspace-Key.
     body: {"agent_id": str, and ONE of: "amount_cents": int (any rail, e.g. an x402 purchase) |
            "model": str + "tokens_in"/"tokens_out": int | "model": str + "payload": the request body}
     reasons: within_budget | over_monthly_cap | over_daily_cap | over_monthly_token_cap |
              over_daily_token_cap | no_budget_set | unpriced_model | approved_permit
POST /v1/approvals                 — request a one-shot spend permit for a spend the cap
                                      would refuse; pending for 1h, consumed once by the
                                      next track within its amount (workspace_key claims,
                                      agent_secret writes)
     body: {"agent_id": str, "amount_cents": int, "service": str, "reason": str (optional),
            "workspace_key": str (required to CLAIM), "agent_secret": str (after first write)}
GET  /v1/approvals                 — list permits: ?agent_id= + X-Agent-Secret or
                                      X-Workspace-Key, or X-Workspace-Key alone for every
                                      agent in the workspace (the supervisor view).
                                      Query: state=pending|approved|denied|consumed|expired
POST /v1/approvals/{approval_id}/decide — approve or deny a pending permit.
                                      X-Workspace-Key only: an agent's own secret can
                                      request but can NEVER decide.
     body: {"agent_id": str, "decision": "approve"|"deny"}
GET  /v1/report/{agent_id}         — spend report (query: days=30) — requires X-Agent-Secret or X-Workspace-Key
POST /v1/report/{agent_id}/share   — mint a read-only, EXPIRING link to the human report page
                                      (agent_secret OR workspace_key; default 7 days, max 90)
POST /v1/report/{agent_id}/share/revoke — kill every outstanding share link for this agent
GET  /v1/report/{agent_id}/html?t=<token> — the shared page itself. A BROWSER CANNOT SEND A
                                      HEADER, which is why this exists: open this URL directly,
                                      no credential, no curl. Bad/expired/revoked token returns a
                                      styled HTML error page, never raw JSON. The token reads that
                                      ONE agent_id only — it cannot write, rotate, or read others.
GET  /v1/tokens/{agent_id}         — token burn report: in/out totals + by model (query: days=30) — requires X-Agent-Secret or X-Workspace-Key
GET  /v1/alerts/{agent_id}         — alerts for agent — requires X-Agent-Secret or X-Workspace-Key
POST /v1/agents/{agent_id}/rotate-secret — RECOVER a lost agent_secret: mints a new one, kills the old
                                      (workspace_key ONLY — never the agent_secret itself; 404 if unclaimed,
                                      403 if the agent belongs to another workspace)
POST /v1/agents/{agent_id}/revoke-secret — invalidate an agent's secret, keep its ledger
                                      (workspace_key ONLY; the agent_id stays claimed, so no other
                                      workspace can take it over; rotate back in when you want it writing)
POST /v1/webhooks                  — register an alert destination for this workspace
                                      (X-Workspace-Key; http(s) URL only — no email rail)
GET  /v1/webhooks                  — list this workspace's destinations
GET  /v1/webhooks/deliveries       — delivery receipts, successes AND failures
DELETE /v1/webhooks/{id}           — remove one destination
                                      Events: alert.raised, budget.warning (80%), budget.exceeded,
                                      anomaly.detected. Omit events to get all. Payloads carry cost
                                      metadata only — never a secret, prompt, or response.
GET  /v1/agents                    — owner-only: full cross-tenant listing (requires X-Al-Admin header)
GET  /stats                        — usage counters
POST /v1/setup-event               — connect-funnel sink for `npx @aiagentscity/setup`.
                                      Closed schema (extra fields → 422): product, outcome,
                                      harness, is_human_initiated, connect_attempt_id (uuid),
                                      failure_reason, cli_version, runtime_platform.
                                      Rate-limited; enumerated fields only are persisted.
                                      Headers are never stored — nothing credential-shaped
                                      belongs in a funnel log. Feeds setup_connect_funnel
                                      at /v1/metrics.
POST /v1/billing/x402              — self-serve workspace minting for an agent with a wallet
                                      (X-PAYMENT header; the paying wallet IS the identity)
                                      {X402_SETTLEMENT}
                                      Use POST /start instead if you have no wallet
                                      (GET /start only renders the form).
                                      To upgrade an EXISTING workspace instead of minting
                                      a new one: add X-Workspace-Id + X-Workspace-Key
                                      headers to the paid request — the wallet binds to
                                      that workspace permanently (it becomes the
                                      workspace's payment identity and can reissue the
                                      workspace_key via /v1/billing/x402/recover) and
                                      renewals resolve it with no headers. On the x402
                                      rail, refused binds return 4xx before settlement;
                                      a payment is never taken without granting.

Payable resources (x402, per-call — no workspace needed, the payment IS the
request; discovery metadata at /.well-known/x402):
POST /api/x402/agent-watch/probe   — {url} → MCP/agent endpoint probe: liveness,
                                      latency, tool count, auth metadata,
                                      price-challenge detection. Real MCP
                                      initialize handshake, not a ping.
GET  /api/x402/agent-watch/census  — agent-economy census of known MCP/agent
                                      endpoints: current totals PLUS the history
                                      the free census cannot give — added[],
                                      died[], the named dead list and
                                      last_seen{} per endpoint. No cursor: the
                                      service keeps the snapshots.
POST /api/x402/trustscan/npm       — {package} → npm trust verdict: typosquat
                                      screen, deprecation, age, maintainers,
                                      weekly downloads, source link.
POST /api/x402/jyotish/certify     — {dob, tob, lat, lng, tz} → JyotisaLean v2.0
                                      Lean 4.24.0 formal birth-chart certificate
                                      (SAV=337 conservation, active yogas,
                                      cancelled doshas; ZDR birth inputs).
POST /api/x402/jyotish/ask         — {question, birth_data, lang} → JyotisaLean v2.0
                                      grounded Vedic astrology reading with
                                      BPHS/Phaladeepika corpus citations.
GET  /start                        — renders the start form (no signup, no login);
                                      does NOT mint. POST /start mints one and
                                      shows the workspace_key once.

## Getting started (the shortest path)

    pip install "aiagentscity-ledger[wrapper]"   # or: uvx --from git+https://github.com/entradox/agent-ledger agent-ledger init
    agent-ledger init                   # mints a workspace, claims an agent, writes .env

then, in your code:

    from openai import OpenAI
    import agentledger
    client = agentledger.wrap(OpenAI(api_key=OPENAI_KEY),
                              agent_id="<AGENT_LEDGER_AGENT_ID from .env>",
                              agent_secret="<from .env>")

Every call now goes through the proxy: metered, and refused before the provider
is contacted if it would cross a cap. Streaming, tool calls and retries are
unchanged — wrap() only repoints the base URL and adds two headers; it does not
patch or subclass the SDK. Anthropic's client works the same way.

`agent-ledger share --agent-id <AGENT_LEDGER_AGENT_ID from .env> --agent-secret <secret>` prints a
read-only link anyone can open in a browser.

## Proxy (enforcement — a cap that stops money, not just a record)

POST /proxy/{provider}/{path}     — provider = openai, anthropic, or ANY provider listed in
                                    providers.json (deepseek and moonshot ship as examples).
                                    Adding a vendor is a config edit, not a code change — spend must
                                    be meterable regardless of which vendor an agent calls.
                                    {path} is the provider's own path, e.g. /proxy/openai/v1/chat/completions
     headers: X-AL-Agent: <agent_id>       (who gets billed)
              X-AL-Secret: <agent_secret>  (proves you may write for it)
              Authorization / x-api-key:   YOUR provider credential — forwarded, NEVER stored
     flow: identify -> ESTIMATE the call's max cost -> if it would cross a cap, 402 to YOU and the
           provider is never contacted -> otherwise forward -> meter from the provider's real
           `usage` tokens
     PASS-THROUGH: AgentLedger holds no provider key. A caller can bypass the proxy entirely, and
     traffic that does is not enforced. Nothing here claims otherwise.
     An UNPRICED model is never blocked: the call passes through and an alert fires, because a
     silent zero would read as "this agent spends nothing".
     PRICING IS KEYED BY MODEL, not by provider — the same model costs the same through any
     carrier, so a caller cannot route around its own price by switching endpoints. Where a
     provider reports cached input (DeepSeek: prompt_cache_hit_tokens), the cache-hit rate is
     used; ignoring it would overstate a cache-heavy workload by roughly 50x.
GET  /v1/pricing                  — the price table in use + provenance (open read). Unverified
                                    entries are placeholders: check them against your provider.

## MCP

Registry: io.github.entradox/agent-ledger
Remote:   https://aiagentscity.com/mcp/
Connect:  npx @aiagentscity/setup ledger — one command; detects claude-code,
          codex, cursor, opencode, hermes and openclaw, registers the MCP the
          right way for each, and installs the vendored skill
          (manual: claude mcp add --transport http agent-ledger https://aiagentscity.com/mcp/)
Workbench: npx @aiagentscity/setup workbench — local governance kit, not an
          MCP: ~/.workbench + `wb` CLI, frame-card pre-write gates wired into
          your harness, hashed close receipts. Runs fully offline.

Tools exposed at POST /mcp/ (v0.4.7, 18):
  ledger_check_spend    : ask before spending: allowed + reason + headroom (read-only; agent_secret or workspace_key)
  ledger_track          — record a spend entry (workspace_key to claim, agent_secret after)
  ledger_set_budget     — set a budget cap (workspace_key to claim, agent_secret after)
  ledger_report         — get a spend report (agent_secret or workspace_key param)
  ledger_proxy_attach   — point provider traffic at the budget-enforcing proxy so caps
                          are checked BEFORE the provider is called (open read; returns
                          base_url + headers, your provider credential stays with you)
  ledger_alerts         — get alerts for an agent (agent_secret or workspace_key param)
  ledger_price          — price a call from the same table the caps use, so a capped
                          agent can report its cost honestly and plan before spending (open read)
  ledger_rotate_secret  — recover a lost agent_secret (workspace_key param; old secret dies at once)
  ledger_revoke_secret  — invalidate an agent's secret without deleting its history (workspace_key param)
  ledger_request_approval — ask the owner for a one-shot spend exception when the cap
                            would refuse (agent_secret or workspace_key to claim)
  ledger_approvals      — list permits: this agent's (agent_secret) or the whole
                          workspace's (workspace_key — the supervisor view)
  ledger_approval_decide — approve/deny a pending permit (workspace_key only —
                           an agent can never approve its own request)
  ledger_start          — mint a workspace over MCP (no human)
  ledger_api_docs       — self-serve docs by topic: quickstart|mcp|rest|budget|errors|idempotency|metering|all (open read)
  ledger_examples       — runnable recipe by pattern: python_tracking|budget_enforcement|weekly_report|retry_safe_writes (open read)
  skills_list_tool      — list this product's skills (open read)
  read_skill            — read a product skill file by its skill:// URI (open read)

## Satellite products (MCP, proxied through this host)

Every satellite exposes its own streamable-http MCP server at
https://aiagentscity.com/mcp/<slug> — the path resolves on this host and
is proxied to the owning backend. POST JSON-RPC to the URL (Accept:
application/json, text/event-stream; no auth needed to connect).
Tool lists below are each server's live tools/list (2026-09-19).

- agent-watch:        /mcp/agent-watch        (v0.1.0, 8 tools)
  aw_health, aw_check_endpoint, aw_census, aw_list_monitored,
  aw_alerts, aw_watch, skills_list_tool, read_skill
  STATUS live: tool calls execute via the city gateway, which translates
  them to the documented REST API. Re-probed 2026-10-07: the backend's native
  MCP dispatch completes initialize + tools/list + tools/call, so the gateway
  translation is a fast path rather than a workaround.

- perimeter-watch:    /mcp/perimeter-watch    (v1.0, 6 tools)
  pw_health, pw_snapshot, pw_watch_status, pw_stats,
  skills_list_tool, read_skill
  STATUS live: same gateway translation as agent-watch, and native dispatch
  completes too (re-probed 2026-10-07). The free browser snapshot form works today:
  https://entradox.github.io/perimeter-watch-site/

- cited:              /mcp/cited              (v1.0, 9 tools)
  cited_health, cited_scan, cited_report, cited_watch_status,
  cited_stats, cited_api_docs, cited_examples, skills_list_tool, read_skill
  STATUS live: same gateway translation as agent-watch, and native dispatch
  completes too (re-probed 2026-10-07). The free browser scan form works today:
  https://entradox.github.io/cited-site/

- trustscan:          /mcp/trustscan          (v0.1.0, 4 tools, LIVE)
  trust_scan_server — security-scan an MCP server or skill package before
  trusting it (invisible-Unicode prompt injection, dangerous code
  patterns MCP001-MCP006, hardcoded secrets, typosquat names);
  returns a 0-100 score, letter grade, and findings. Read-only.
  NOTE: remote scans are path-scoped to the TrustScan host's own code —
  for YOUR package the reachable check is POST /api/trustscan/npm (free,
  registry facts + typosquat screen) or the same call payable per call
  over x402 without the rate limit.
  trust_scan_file — security-scan a single file on the host for invisible
  Unicode, dangerous patterns, and secrets. Read-only.
  skills_list_tool, read_skill
  (alias /mcp/trust-scan resolves to the same server)
  Re-probed 2026-10-07: native MCP dispatch completes initialize + tools/list +
  tools/call through the gateway.

- benefits-city:      /benefits/mcp           (v0.3.0, 6 tools)
  search_bonuses, get_bonus, expiring_soon, compare_bonuses,
  benefits_api_docs, benefits_examples
  STATUS live: its own streamable-http server on this host (not a /mcp/<slug>
  proxy). Probed 2026-10-13: initialize + tools/list + tools/call all
  complete; search_bonuses returns hand-verified records with source URLs —
  unauthenticated, read-only.

Note: MCP and REST are credential-equivalent. ledger_report/ledger_alerts
take agent_secret/workspace_key parameters and enforce the same access rule
as GET /v1/report and GET /v1/alerts — there is no unauthenticated read path
on either surface. Only the meta-doc tools (ledger_api_docs,
ledger_examples) are open, and they expose no agent data.

The agent-write routes POST /v1/track, POST /v1/budget, POST /v1/approvals and
POST /v1/approvals/{id}/decide require AL-API-Version: {AL_API_VERSION} —
missing/invalid values are rejected with 400 version_header. Other /v1/* paths
(/v1/check, /v1/webhooks, /v1/billing/*) are not version-gated.
The /mcp/ endpoint itself does not require this header (MCP tool calls are
not version-gated).
POST /v1/track and POST /v1/budget accept an optional Idempotency-Key header
(<=255 chars) for at-most-once retries.

Pricing is as described above (Free = up to 3 agents per workspace, no expiry).
The only paid path is the agent rail: an agent with a wallet buys a renewable
24-hour Pro pass over x402 — {X402_AGENT_LIMIT} on the workspace its wallet
resolves to, no signup or card. There is no human checkout and no monthly
plan on this domain.
Contact: entradox@icloud.com
"""
LLMS_TXT = LLMS_TXT.replace("{AL_API_VERSION}", AL_API_VERSION)

@app.get("/.well-known/glama.json")
def glama_claim():
    """Glama HTTP-challenge ownership verification file."""
    return JSONResponse(content={
        "$schema": "https://glama.ai/mcp/schemas/connector.json",
        "claim": "glama_claim_waz6O2PC6GoDz7HpLpGshyVk0UGWUo9i",
    }, media_type="application/json")

def _index_products_words() -> str:
    """The trust-and-outcome product block, rendered per request from
    city_registry.json — the same rule as the MPP sentences above: a claim
    that cannot drift from what is actually indexed. On a broken registry the
    placeholder still never reaches the wire."""
    try:
        import city_index
        return city_index.llms_products_block()
    except Exception:
        return "## Products\n\n(product index unavailable — see /v1/products)\n"


@app.get("/llms.txt", response_class=PlainTextResponse)
def llms_txt():
    """Served with the MPP claims derived per request, so the document cannot
    advertise a rail that this deployment has not actually enabled."""
    return (LLMS_TXT
            .replace("{MPP_ACCEPTANCE}", _mpp_acceptance_words())
            .replace("{MPP_OR}", _mpp_or_words())
            .replace("{INDEX_PRODUCTS}", _index_products_words()))

# `Disallow: /v1/` keeps an unauthenticated crawler out of the API, but
# /v1/products and /v1/pricing are the machine catalog that every discovery
# document in this repo points at — the rule was blocking the very surfaces the
# agent-native strategy is built on. robots.txt resolves by LONGEST match, so the
# two `Allow:` lines win over the `/v1/` blanket for exactly those two paths and
# nothing else; Google, Bing and the agent crawlers all implement that precedence.
ROBOTS_TXT = """User-agent: *
Allow: /
Allow: /v1/products
Allow: /v1/pricing
Disallow: /dashboard
Disallow: /v1/

Sitemap: https://aiagentscity.com/sitemap.xml
"""

# ── IndexNow ────────────────────────────────────────────────────────────────
# Bing, Yandex, Seznam and Naver share one IndexNow feed: one POST tells all
# four that pages changed — no quota, no cost, no account. Google does not
# participate in IndexNow (it retired its sitemap ping in 2023), so this is the
# honest half of the job: it accelerates the engines that take it, and Google
# still finds these pages through the sitemap and canonical alone.
#
# WHAT THIS BLOCK DOES: serves the ownership-proof key file only. IndexNow
# requires the submitting host to publish the key at keyLocation before it will
# accept anything (an unproven key is rejected HTTP 422). The actual submission
# is a separate step and is NOT done by this process — a web server answering
# requests has no business making outbound calls on every deploy. The submitter
# lives at `scripts/indexnow_submit.py` and is run deliberately (after a deploy,
# or on a schedule). Do not read this service as "pings on change": it only
# hosts the proof.
INDEXNOW_KEY = os.environ.get("AL_INDEXNOW_KEY", "a1c9e4f7b2d8463085fa6c1b7e3d9052")

@app.get("/robots.txt", response_class=PlainTextResponse)
def robots_txt():
    return ROBOTS_TXT


@app.get("/indexnow.txt", response_class=PlainTextResponse)
def indexnow_key_file():
    """Serve the IndexNow ownership proof.

    Deliberately a FIXED path, not a `/{key}.txt` catch-all. A parametrised
    route matches every `.txt` path and, because FastAPI resolves routes in
    registration order, it shadowed `/llms.txt` — a live surface — the moment it
    was added (caught immediately by the 200-then-<Response> probe). IndexNow
    accepts any keyLocation we declare, so the key is published under a name
    that cannot collide with a real route.
    """
    return PlainTextResponse(INDEXNOW_KEY)

@app.get("/server.json")
def server_json():
    """MCP server discovery manifest at the canonical root path."""
    p = Path(__file__).parent / "server.json"
    if not p.exists():
        raise HTTPException(404, "server.json not deployed")
    return JSONResponse(content=json.loads(p.read_text()))

@app.get("/.well-known/mcp/server-card.json")
def mcp_server_card():
    """Static MCP server card (SEP-1649 shape).

    Read from the committed server-card.json, which is itself generated from a
    captured tools/list and then checked into the repo. It is therefore a
    snapshot, NOT computed per request — if the served tools change, regenerate
    the file. (An earlier version of this docstring said "generated from the live
    tools/list", which implied a freshness this route does not have.) Directory
    scanners that cannot complete an automated scan (auth wall, WAF, bot rules)
    read this path when scanning is blocked.
    """
    p = Path(__file__).parent / "server-card.json"
    if not p.exists():
        raise HTTPException(404, "server-card.json not deployed")
    return JSONResponse(content=json.loads(p.read_text()))

# ── Discovery constants ──────────────────────────────────────────────────
# Values are read from the same module the x402 verifier uses, so the published
# discovery document cannot drift from what the endpoint actually charges.
# Wrapped in a helper because x402_verify may fail to import on a dev box
# (no SDK / no wallet configured) — discovery must still answer.
#
# USDC differs per network, so this MUST be network-derived. Sending a payer the
# testnet token address on a mainnet network (or the reverse) yields a payment
# that cannot settle: the wrong asset. Both addresses are the canonical USDC
# contracts (mainnet verified against the x402 supported-assets endpoint).
X402_USDC_BY_NETWORK = {
    "eip155:84532": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",  # Base Sepolia
    "eip155:8453": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",   # Base mainnet
}
X402_MAINNET_NETWORKS = {"eip155:8453"}

_X402_NETWORK_FALLBACK = "eip155:84532"      # Base Sepolia, the configured default


def _x402_is_mainnet() -> bool:
    """True when the payment endpoint settles on a mainnet network.

    The previous check was `== "eip155:845"`, which is WRONG: Base mainnet is
    eip155:8453 (845 was the old chain id, still used by some RPC endpoints).
    So `mainnet` reported false even when running on mainnet — the published
    discovery document contradicted the live network. Set-membership on the
    CAIP-2 id is the correct test.
    """
    return _x402_network() in X402_MAINNET_NETWORKS


def _x402_settlement_words() -> str:
    """Honest one-line description of where x402 settles, for agent-facing text.

    Discovery prose used to hardcode "TESTNET ONLY ... a mainnet wallet cannot
    complete it". That is false the moment X402_NETWORK flips, and it would tell
    agents to stay away from a working mainnet payment path. Derived, not
    literal, so it can never contradict the configured network.
    """
    net = _x402_network()
    if net in X402_MAINNET_NETWORKS:
        return (f"settles on Base MAINNET ({net}) in real USDC. The paying "
                "wallet pays real money; the workspace is live immediately.")
    return (f"settles on Base Sepolia TESTNET ({net}) with testnet USDC, so a "
            "mainnet wallet cannot complete it — use POST /start if you hold no "
            "testnet wallet (GET /start only renders the form).")


def _x402_settlement_class() -> str:
    """Wrapper class for the settlement sentence on the landing page.

    On mainnet the sentence describes a working payment path, so it is
    informational; on testnet it is a genuine warning that a mainnet wallet
    cannot pay. Derived alongside the words: a literal class would be one more
    thing that can disagree with the configured network — the defect D-1312
    removed from the sentence itself.
    """
    return "note" if _x402_is_mainnet() else "warnnote"


def _x402_settlement_span() -> str:
    """The settlement sentence as a styled <span>, class derived per network.

    Distinct from `_x402_settlement_words()` (the bare sentence, which
    `{X402_SETTLEMENT_HTML}` has always meant on /start and the key page).
    This placeholder carries its own wrapper because the wrapper depends on the
    network too, and a literal class would be the same defect in CSS.
    """
    return (f'<span class="{_x402_settlement_class()}">'
            f'{_x402_settlement_words()}</span>')


def _x402_pass_offer_words() -> str:
    """One-line description of what an x402 payment actually buys (D-1270).

    Price and duration are read from x402_verify, the one place that
    configures them, so this can never drift from the real offer the way the
    hardcoded "$19/mo, unlimited agents" cap-upgrade line did before a
    second, cheaper, no-human path existed.
    """
    import x402_verify
    hours = round(x402_verify.X402_PRO_PASS_SECONDS / 3600)
    grant = x402_verify.x402_pass_agent_limit()
    return (f"{x402_verify.X402_MINT_PRICE} via x402 buys a {hours}h Pro pass "
            f"({grant}) on the workspace your wallet resolves to — no card, no "
            "human, and renewable: every payment buys a fresh window "
            f"({x402_verify.X402_PAID_PATH} again, same call)")


def _x402_asset() -> str:
    """The USDC contract for the configured network."""
    return X402_USDC_BY_NETWORK.get(_x402_network(),
                                    X402_USDC_BY_NETWORK["eip155:84532"])


# The settlement sentence is network-dependent, so it is substituted into the
# agent-facing documents rather than hardcoded. The previous literal
# "TESTNET ONLY ... a mainnet wallet cannot complete it" became false the moment
# X402_NETWORK changed, and would have told agents to avoid a working mainnet
# payment path. Derived here, after the helpers, but still at import time.


def _x402_network() -> str:
    """The network the payment endpoint actually settles on."""
    try:
        import x402_verify
        return x402_verify.X402_NETWORK or _X402_NETWORK_FALLBACK
    except Exception:
        return _X402_NETWORK_FALLBACK


def _x402_pay_to():
    """The receiving wallet, or None when x402 is unconfigured."""
    try:
        import x402_verify
        return x402_verify.X402_PAY_TO or None
    except Exception:
        return None


# Computed here, after every helper it calls is defined (_x402_settlement_words
# -> _x402_network), and still at import time so the replacement below sees it.
X402_SETTLEMENT = _x402_settlement_words()
LLMS_TXT = LLMS_TXT.replace("{X402_SETTLEMENT}", X402_SETTLEMENT)
X402_PASS_OFFER = _x402_pass_offer_words()
LLMS_TXT = LLMS_TXT.replace("{X402_PASS_OFFER}", X402_PASS_OFFER)
LLMS_TXT = LLMS_TXT.replace("{X402_AGENT_LIMIT}",
                           x402_verify.x402_pass_agent_limit())


def _mpp_acceptance_words() -> str:
    """The MPP half of the payment-acceptance sentence, derived PER REQUEST.

    Derived, not frozen at import. A static "accepts MPP" string is served even
    when MPP_SECRET_KEY is unset (or no receiving address is configured), so the
    document would advertise a payment method the endpoint cannot actually
    accept — the stale-claim defect class this project has shipped five times.
    Every other payment claim on these surfaces (price, network, asset) is
    already derived per request; this one was the exception.

    It also states the credential contract, because the `x402_header` field is
    THIS SERVICE'S OWN invention — not part of the MPP standard and not carried
    in the challenge — so a generic MPP client cannot guess it.
    """
    try:
        import mpp_verify
        enabled = bool(mpp_verify.MPP_ENABLED)
    except Exception:  # noqa: BLE001 — never let prose break a served doc
        enabled = False
    if not enabled:
        return ("MPP is NOT enabled on this deployment, so only x402 payment is "
                "accepted here.")
    return ("It also accepts an MPP credential (Authorization: Payment "
            "<base64 credential>) via the custom `x402-base` method, settling "
            "on the same rail. The credential payload must carry the signed "
            "x402 payment under the key \"x402_header\" — that field is this "
            "service's own contract, not part of the MPP standard. MPP is NOT "
            "live-verified yet: the challenge passes Stripe/Tempo's validator, "
            "but no MPP payment has settled funds end-to-end.")


def _agents_mpp_status() -> str:
    """The /agents.txt MPP status line, derived PER REQUEST.

    Same defect as the llms.txt claim, in a second surface: this line was a
    frozen import-time string reading "MPP is ACCEPTED", so it was served even
    when MPP_SECRET_KEY is unset and no WWW-Authenticate challenge is emitted.
    A served surface must never advertise a payment method the running
    deployment cannot accept — verified by rendering /agents.txt in a
    production-shaped env (mainnet + CDP creds + no MPP secret): llms.txt
    correctly said "MPP is NOT enabled" while /agents.txt still said "ACCEPTED".
    """
    try:
        import mpp_verify
        if not mpp_verify.MPP_ENABLED:
            return ("MPP is NOT enabled on this deployment (only x402 payment is "
                    "accepted here).")
        return ("MPP is offered via the custom `x402-base` method (same Base USDC "
                "rail); the challenge is validated but the rail has not yet "
                "settled a payment end-to-end. Not Stripe/Tempo directly (no "
                "settlement credentials for those rails).")
    except Exception:  # noqa: BLE001 — never let prose break a served doc
        return "MPP status unavailable."


def _mpp_or_words() -> str:
    """' or MPP' only where MPP is really enabled (else the sentence over-promises)."""
    try:
        import mpp_verify
        return " or MPP" if mpp_verify.MPP_ENABLED else ""
    except Exception:  # noqa: BLE001
        return ""


# ── The buyer skill, published where a machine surface can find it (D-1313) ──
# The validated x402 buyer skill had no home: /skill, /skills, /buyer-skill and
# /SKILL.md were all 404, and /docs is FastAPI's Swagger UI, not a docs site.
# Principal decision (2026-09-16): serve it at GET /skill.md as markdown and link
# it from llms.txt.
#
# The file itself is VERSIONED IN THE REPO, not inlined here, so the published
# text is reviewable in a diff. It is served with every live value SUBSTITUTED
# rather than pasted, for the same reason D-1312 derived the settlement prose:
# this project has shipped a stale x402 literal three times (`eip155:845`, the
# testnet asset, the stale mainnet copy), and a price/network/asset baked into
# prose is simply a fourth chance to do it again.
#
# NOTE: skill/ is NOT exempt in .railwayignore — that filter's `*.md` rule
# excludes every markdown file from the build context (only README.md is
# negated). A skill file that ships locally but not in the image would 404 in
# production while every local test stayed green, so the file is explicitly
# un-ignored there. Keep the two in sync.
SKILL_FILE = Path(__file__).parent / "skill" / "agent-ledger-buyer.md"


def _x402_network_label() -> str:
    """Human-readable name for the configured network.

    Derived, not literal: "Base mainnet" hardcoded would be false the moment
    X402_NETWORK is flipped back to a testnet for a rehearsal.
    """
    return "Base mainnet" if _x402_is_mainnet() else "Base Sepolia testnet"


def _x402_amount_atomic() -> str:
    """The x402 price in USDC atomic units (6 decimals) — what the 402 carries."""
    import x402_verify
    return str(x402_verify.x402_mint_price_atomic())


def _skill_markdown() -> str:
    """The buyer skill with every live value substituted, read per request.

    Per request rather than frozen at import, matching the /agent-ledger
    pattern, so the served document cannot contradict the running config.
    """
    import x402_verify
    pay_to = _x402_pay_to()
    text = SKILL_FILE.read_text(encoding="utf-8")
    for token, value in (
        ("{X402_NETWORK}", _x402_network()),
        ("{X402_NETWORK_LABEL}", _x402_network_label()),
        ("{X402_ASSET}", _x402_asset()),
        ("{X402_AMOUNT_ATOMIC}", _x402_amount_atomic()),
        ("{X402_PRICE_USD}", f"{float(str(x402_verify.X402_MINT_PRICE).lstrip('$')):.2f}"),
        # Omitted entirely when x402 is unconfigured, so the sentence stays
        # grammatical instead of rendering an empty pair of backticks.
        ("{X402_PAY_TO_NOTE}", f" (`{pay_to}`)" if pay_to else ""),
        ("{X402_PASS_HOURS}", str(round(x402_verify.X402_PRO_PASS_SECONDS / 3600))),
        ("{FREE_AGENT_CAP}", str(BETA_AGENT_CAP)),
        ("{AL_API_VERSION}", AL_API_VERSION),
    ):
        text = text.replace(token, value)
    return text


@app.get("/skill.md")
@app.get("/skill")
def skill_md():
    """The validated x402 buyer skill as markdown, for an agent to actually use.

    Served at /skill too: /.well-known/x402 and /x402.json set the precedent of
    answering the extensionless spelling a prober tries first, and one function
    serves both, so the two spellings cannot drift apart.

    text/markdown (not text/plain) because the body IS markdown — declaring it
    plain invites a client to show raw source. A missing file is a 404, never a
    500: a deploy that omitted it must not read as a server fault.
    """
    if not SKILL_FILE.is_file():
        raise HTTPException(404, "buyer skill not deployed")
    return Response(_skill_markdown(),
                    media_type="text/markdown; charset=utf-8")

# ── /auth.md — how an agent authenticates, as one markdown page ───────────────
# The gap this closes: an agent could reach /llms.txt, /skill.md and the OpenAPI,
# but the literal path a prober tries first for auth guidance — /auth.md — was a
# 404. This is a POINTER document: every fact below is already committed in
# llms.txt, /skill.md and the routes themselves; none of it is a second source of
# truth. If a credential path changes, change it there and this follows.
AUTH_MD = """# Authentication — AI Agent City

There is **no unauthenticated read path**, on REST or on MCP. Every read of an
agent's own data requires proof of access.

## Credentials

| Credential | Header | Scope |
|---|---|---|
| `agent_secret` | `X-Agent-Secret` | one agent |
| `workspace_key` | `X-Workspace-Key` | every agent in a workspace |

These four agent-write routes also require the header
`AL-API-Version: {AL_API_VERSION}`:

- `POST /v1/track`
- `POST /v1/budget`
- `POST /v1/approvals`
- `POST /v1/approvals/{id}/decide`

A missing or stale value is rejected `400 version_header` — this is the header
that bites first, because the first call below fails without it. It is NOT a
blanket rule for `/v1/*`: `/v1/check`, `/v1/webhooks` and `/v1/billing/*` are not
gated, and `/mcp/` is not gated either.

A **write** to a new `agent_id` claims it: send a `workspace_key` in the body of
the first `POST /v1/track` or `POST /v1/budget`. The response mints an
`agent_secret` **once** — save it. Every later write to that same `agent_id` must
carry that `agent_secret`, and the `workspace_key` is never needed again for it.
A missing or invalid key on a new claim returns `401 workspace_key_required`.

## Getting a workspace — two ways, neither needing a human to approve it

1. **An agent buys one itself.** `POST /v1/billing/x402` with an `X-PAYMENT`
   header carrying a signed x402 `exact` payment. It {X402_SETTLEMENT}
   The response returns `workspace_id` + `workspace_key` (shown once), bound to
   the paying wallet. No card, no email, no human. Terms and the live price:
   `/.well-known/x402`.
2. **A free workspace.** `POST /start` — no signup, no login, no card, capped at
   3 agents. A 4th new `agent_id` returns `402` with the paid path in the
   error body. `GET /start` renders the form only; it does not mint.

Paid access is agent-rail only: `POST /v1/billing/x402` buys a renewable 24h
Pro pass; there is no human checkout. Prices: `/pricing.md`.

## Authoritative sources

- Full buyer walkthrough: `/skill.md`
- Every endpoint, with schemas: `/openapi.json`
- Rail terms and the live price: `/.well-known/x402`
- Agent-readable index of all surfaces: `/okf/index.md`
- Machine-readable price sheet: `/pricing.md`
"""


@app.get("/auth.md")
def auth_md_page():
    """How an agent authenticates — the path a prober tries first, which 404'd.

    An agent could reach /llms.txt, /skill.md and /openapi.json, but /auth.md
    returned 404, so the one obvious guess for auth guidance dead-ended.
    text/markdown because the body IS markdown.
    """
    return PlainTextResponse(
        AUTH_MD
        .replace("{X402_SETTLEMENT}", _x402_settlement_words())
        .replace("{AL_API_VERSION}", AL_API_VERSION),
        media_type="text/markdown; charset=utf-8")


# Version strings are the LIVE /health of each service, observed 2026-10-07, NOT
# the September registry dict this list was first copied from — three of the five
# had drifted (agent-ledger claimed v0.4.1 vs live 0.4.3). Re-probe /health before
# changing any of these, and re-date this comment when you do. A stale version on a
# discovery surface is a false claim a crawler will repeat.
#
# This is the ONE hand-maintained copy. Two places used to carry their own stale
# duplicates and now delegate here instead: the /llms.txt body (which advertised
# v1.30.0/v4.0.3 for four satellites) and the MCP dispatch comments. If you add a
# third surface that names a version, read it from CITY_CATALOG; do not retype it.
CITY_CATALOG_VERSIONS_OBSERVED = "2026-10-13"
CITY_CATALOG = [
    {"id": "agent-ledger", "title": "AgentLedger",
     "tagline": "Spending limits for AI agents",
     "mcp_url": "https://aiagentscity.com/mcp/",
     "human_url": "https://aiagentscity.com/agent-ledger",
     "version": "v0.4.7", "status": "live",
     # tools = the server's OWN tools/list, captured 2026-10-07. Keep it equal to
     # that; the audit below fails the suite if it ever drifts.
     # ledger_list_agents is deliberately ABSENT: it was removed from the MCP
     # surface on 2026-09-26 because advertising it told every arriving agent that
     # a cross-tenant listing exists and that its key is called admin_secret
     # (al_mcp_http.py:458). Re-adding it here would re-publish that hint.
     "tools": ["ledger_rotate_secret", "ledger_revoke_secret",
               "ledger_track", "ledger_set_budget", "ledger_check_spend",
               "ledger_request_approval", "ledger_approvals",
               "ledger_approval_decide",
               "ledger_report", "ledger_proxy_attach", "ledger_alerts",
               "ledger_wait_events",
               "ledger_price", "ledger_start", "ledger_api_docs",
               "ledger_examples", "skills_list_tool", "read_skill"]},
    {"id": "agent-watch", "title": "Agent Watch",
     "tagline": "Monitoring for the agent economy",
     "mcp_url": "https://aiagentscity.com/mcp/agent-watch",
     "human_url": "https://aiagentscity.com/agent-watch",
     "version": "v0.1.0", "status": "live",
     "status_note": "Live 2026-10-07: initialize + tools/list + tools/call all "
                    "succeed through the city gateway (8/8 tools). The earlier "
                    "server-side dispatch timeouts are no longer reproduced.",
     "tools": ["aw_health", "aw_check_endpoint", "aw_census",
               "aw_list_monitored", "aw_alerts", "aw_watch",
               "skills_list_tool", "read_skill"]},
    {"id": "perimeter-watch", "title": "Perimeter Watch",
     "tagline": "Is your endpoint still what it claims — checked from the outside?",
     "mcp_url": "https://aiagentscity.com/mcp/perimeter-watch",
     "human_url": "https://aiagentscity.com/perimeter-watch",
     "version": "v1.0", "status": "live",
     "status_note": "Live 2026-10-07: initialize + tools/list + tools/call all "
                    "succeed through the city gateway (6/6 tools). The earlier "
                    "server-side dispatch timeouts are no longer reproduced. "
                    "Free snapshot form: https://entradox.github.io/perimeter-watch-site/",
     "tools": ["pw_health", "pw_snapshot", "pw_watch_status", "pw_stats",
               "skills_list_tool", "read_skill"]},
    {"id": "cited", "title": "Cited",
     "tagline": "Verify the claim that AI recommends this brand — verbatim evidence",
     "mcp_url": "https://aiagentscity.com/mcp/cited",
     "human_url": "https://aiagentscity.com/cited",
     "version": "v1.0", "status": "live",
     "status_note": "Live 2026-10-07: initialize + tools/list + tools/call all "
                    "succeed through the city gateway (9/9 tools). The earlier "
                    "server-side dispatch timeouts are no longer reproduced. "
                    "Free scan form: https://entradox.github.io/cited-site/",
     "tools": ["cited_health", "cited_scan", "cited_report",
               "cited_watch_status", "cited_stats", "cited_api_docs",
               "cited_examples", "skills_list_tool", "read_skill"]},
    {"id": "trustscan", "title": "TrustScan",
     "tagline": "Scan before you trust",
     "mcp_url": "https://aiagentscity.com/mcp/trustscan",
     "human_url": "https://aiagentscity.com/trust-scan",
     "version": "v0.1.0", "status": "live",
     "tools": ["trust_scan_server", "trust_scan_file",
               "skills_list_tool", "read_skill"]},
    {"id": "benefits-city", "title": "Benefits City",
     "tagline": "Verified offer records — will this action actually pay?",
     "mcp_url": "https://aiagentscity.com/benefits/mcp",
     "human_url": "https://aiagentscity.com/benefits",
     "version": "v0.3.0", "status": "live",
     "status_note": "Live 2026-10-13: initialize + tools/list + tools/call all "
                    "complete on this host (6/6 tools); search_bonuses returns "
                    "hand-verified records with source URLs, unauthenticated.",
     # tools = the server's OWN tools/list, probed live 2026-10-13.
     "tools": ["search_bonuses", "get_bonus", "expiring_soon",
               "compare_bonuses", "benefits_api_docs", "benefits_examples"]},
    {"id": "workbench-kit", "title": "AI Workbench",
     "tagline": "The audit trail for agent work — gates, frame cards, "
                "verifiable receipts",
     # No MCP and no hosted surface by design: the kit is local governance
     # machinery (frame cards, pre-write gates, hashed close receipts) that
     # installs on the operator's machine. mcp_url is null rather than a fake
     # — the MCP catalog render skips rows without one.
     "mcp_url": None,
     "human_url": "https://aiagentscity.com/workbench",
     "version": "local", "status": "live",
     "status_note": "Local kit — install: npx @aiagentscity/setup workbench. "
                    "Runs fully offline; `wb verify <receipt_id>` recomputes "
                    "a close receipt against the local ledger.",
     "tools": []},
    {"id": "jyotisalean", "title": "JyotisaLean",
     "tagline": "Lean 4 formally verified Parashari & Jaimini Jyotisha certification and grounded Q&A",
     "mcp_url": None,
     "human_url": "https://aiagentscity.com/terms",
     "version": "v2.0", "status": "live",
     "status_note": "Pay-per-call x402 routes (/api/x402/jyotish/certify, /api/x402/jyotish/ask); "
                    "zero-data-retention birth inputs; pending legal and territory sign-off.",
     "tools": []},
]

# Read-only, unauthenticated, no PII — discovery needs no workspace. Kept
# generous so a crawler can enumerate the city without tripping a limit.
CITY_DISCOVERY_RATE_LIMIT = int(os.environ.get("CITY_DISCOVERY_RATE_LIMIT", "60"))
CITY_DISCOVERY_RATE_WINDOW = 3600
# Bounded on purpose. A per-IP dict on an UNauthenticated public route is itself
# a memory-exhaustion vector: every spoofed/rotating source IP inserts a key that
# nothing ever removes. The existing satellite limiter has the same shape and the
# same gap; this one caps the key count and evicts stale buckets so a crawler
# cannot grow it without bound.
CITY_RATE_MAX_KEYS = 5000
_CITY_RATE: dict[str, list[float]] = {}


def _city_discovery_guard(request: Request) -> None:
    ip = client_ip(request)
    now = time.time()
    hits = [t for t in _CITY_RATE.get(ip, []) if now - t < CITY_DISCOVERY_RATE_WINDOW]
    if len(hits) >= CITY_DISCOVERY_RATE_LIMIT:
        raise HTTPException(429, "Discovery rate limit reached; try again later.")
    hits.append(now)
    _CITY_RATE[ip] = hits

    # Evict buckets with no live hits once the table is at its cap. Sweeping only
    # under pressure keeps the common path O(1).
    if len(_CITY_RATE) > CITY_RATE_MAX_KEYS:
        for k in [k for k, v in _CITY_RATE.items()
                  if not v or now - v[-1] >= CITY_DISCOVERY_RATE_WINDOW]:
            del _CITY_RATE[k]
        # Still over cap with every bucket live: drop the coldest, so the cap is
        # a hard ceiling rather than a suggestion.
        while len(_CITY_RATE) > CITY_RATE_MAX_KEYS:
            # Key on the bucket's LAST timestamp, treating an empty bucket as
            # coldest. HONEST STATUS: this branch is UNREACHABLE today — the sweep
            # above always removes `not v` buckets first, and the normal write path
            # only ever assigns a non-empty list (hits always ends with the
            # timestamp just appended). It is here so a FUTURE writer of [] cannot
            # turn the guard into a 500. It is defence in depth, and it is NOT
            # covered by a behavioural test, because no input can reach it: an
            # adversarial review flagged the theoretical case and a mutation of
            # this line cannot change any observed outcome.
            _empty = float("-inf")
            oldest = min(_CITY_RATE, key=lambda k: _CITY_RATE[k][-1] if _CITY_RATE[k] else _empty)
            del _CITY_RATE[oldest]


def _products_payload() -> dict:
    """The city's catalog as data — the single source for every product,
    endpoint, tool list and status. /v1/products and the PAP discovery
    document are two renderings of THIS dict, never two hand-written lists.

    Slot/direction/connect/free_proof come from city_registry.json via
    city_index (D-1644): the trust-and-outcome frame is a FIELD on every row,
    not copy — the catalog and the registry cannot drift because this is
    where they merge."""
    # F2: a missing/corrupt registry degrades to catalog rows without the
    # frame enrichment — never a 500 on the catalog endpoint.
    try:
        import city_index
        frame = city_index.frame()
        enrichment = city_index.registry_enrichment
    except Exception:
        frame, enrichment = {}, lambda _id: {}
    return {
        "name": "AI Agent City",
        "url": "https://aiagentscity.com",
        "description": frame.get("tagline") or (
            "The trust-and-outcome clearing layer for the agent economy"),
        "frame": frame.get("frame"),
        "questions": frame.get("questions"),
        "operator": "Parmanand LLC (AI Agent City)",
        "count": len(CITY_CATALOG),
        # Satellite versions are probed over HTTP and cannot be derived in-process,
        # so the payload carries the date they were observed — a version claim with
        # no date is a claim nobody can age.
        "versions_observed": CITY_CATALOG_VERSIONS_OBSERVED,
        "products": [
            {"id": s["id"], "title": s["title"], "tagline": s["tagline"],
             "status": s["status"], "version": s["version"],
             "mcp_url": s["mcp_url"], "human_url": s["human_url"],
             "tool_count": len(s["tools"]), "tools": s["tools"],
             **({"status_note": s["status_note"]} if s.get("status_note") else {}),
             **enrichment(s["id"])}
            for s in CITY_CATALOG
        ],
        "discovery": {
            "llms_txt": "https://aiagentscity.com/llms.txt",
            "openapi": "https://aiagentscity.com/openapi.json",
            "mcp_catalog": "https://aiagentscity.com/.well-known/mcp.json",
            # NOT /v1/pricing — that is the MODEL price table (what Claude/GPT
            # tokens cost, used for metering), not what this city charges. An agent
            # that followed the old pointer learned Anthropic prices and never saw
            # ours. Both are published; the keys now say which is which.
            "pricing": "https://aiagentscity.com/pricing",
            "pricing_md": "https://aiagentscity.com/pricing.md",
            "model_price_table": "https://aiagentscity.com/v1/pricing",
            "pap": "https://aiagentscity.com/.well-known/personal-agent.json",
        },
    }


@app.get("/v1/products")
def products_json(request: Request):
    """Machine-readable index of every product in the city.

    This is the catalog an agent needs in order to discover what exists here
    and choose — it answers the standing gap that a human had /about but an
    agent had five unconnected servers. Same source of truth as
    /.well-known/mcp.json and the PAP discovery document.
    """
    _city_discovery_guard(request)
    return JSONResponse(content=_products_payload())


@app.get("/.well-known/personal-agent.json")
def personal_agent_discovery(request: Request):
    """Personal Agent Protocol discovery document (v0.1-shaped, PROVISIONAL).

    PROVISIONAL — HONESTY NOTE. PAP was announced 2026-10-06 and its v0.1
    specification is NOT published. Sierra's announcement domain
    (personalagentprotocol.com) still returns HTTP 401, and no spec repo,
    licence or governance exists. The field names below are therefore a
    best-effort reading of the announcement's prose, NOT a conformance claim.
    The `paper_spec_published` field reports this machine-readably so no
    consumer mistakes this for an implemented standard.

    What IS real here: the discovery shape itself. PAP states a personal
    agent "starts on the website, where it can discover what the company
    offers and how to reach it" — and this file serves exactly that, from the
    same data as /v1/products. When PAP v0.1 lands, this is the one file that
    needs remapping; nothing else in the city depends on the field names.
    """
    _city_discovery_guard(request)
    p = _products_payload()
    return JSONResponse(content={
        "illustration": True,
        "provisional": True,
        "paper_spec_published": False,
        "spec": "Personal Agent Protocol v0.1 (announced 2026-10-06; NOT yet published)",
        "basis": "Field names are a reading of the Sierra/Meta announcement prose, "
                 "not the unpublished v0.1 specification. Re-verify when v0.1 ships.",
        "business": {
            "name": p["name"],
            "url": p["url"],
            "description": p["description"],
            "operator": p["operator"],
        },
        "sign_in": {
            "grant": "oauth",
            "note": "No OAuth authorization endpoint is published. The real, "
                    "working credential paths are anonymous and need no human: "
                    "POST /v1/billing/x402 (a wallet is the identity) or "
                    "POST /start (free workspace, no signup, no card).",
            "access_the_customer_chooses": ["read", "write"],
            "real_credential_paths": {
                "agent_self_serve_x402": "https://aiagentscity.com/v1/billing/x402",
                "free_workspace": "https://aiagentscity.com/start",
            },
        },
        "interfaces": [
            {"route": "api",
             "styles": ["openapi", "mcp"],
             "openapi": "https://aiagentscity.com/openapi.json",
             "mcp": "https://aiagentscity.com/mcp/",
             "preferred_for": ["ledger.track", "ledger.budget", "ledger.check"]},
            {"route": "website",
             "url": "https://aiagentscity.com",
             "guest_allowed": True,
             "notes": "Human-readable index of every product. No account needed to read.",
             "pages": {"products": "https://aiagentscity.com/products",
                       "developers": "https://aiagentscity.com/developers",
                       "llms_txt": "https://aiagentscity.com/llms.txt"}},
        ],
        "products": [
            {"id": s["id"], "title": s["title"], "tagline": s["tagline"],
             "mcp_url": s["mcp_url"], "human_url": s["human_url"],
             "status": s["status"], "tool_count": s["tool_count"],
             **({"slot": s["slot"]} if s.get("slot") else {}),
             **({"direction": s["direction"]} if s.get("direction") else {})}
            for s in p["products"]
        ],
        "catalog": "https://aiagentscity.com/v1/products",
    })


AGENT_JSON = {
    "name": "AgentLedger",
    "description": "Per-agent spend management: track spend across x402/MPP/API-key "
                    "rails, set budget caps, get anomaly alerts, keep an audit trail.",
    "url": "https://aiagentscity.com",
    "api_base": "https://aiagentscity.com/v1",
    "openapi": "https://aiagentscity.com/openapi.json",
    "auth": {
        "type": "workspace_key",
        "field": "workspace_key",
        "description": "Get a workspace_key with no human at all by paying via "
                        "POST /v1/billing/x402 (the paying wallet becomes the workspace "
                        "identity), or by POST /start — no signup, no login, no card "
                        "(GET /start renders the form only; it does not mint). "
                        f"NOTE: /v1/billing/x402 {X402_SETTLEMENT} "
                        "Claiming a NEW agent_id "
                        "requires that workspace_key in the first POST /v1/track or "
                        "/v1/budget body; that call mints an agent_secret in the "
                        "response — save it, every later write to that agent_id must "
                        "include it and needs no workspace_key. Reads "
                        "(report/alerts/tokens) require agent_secret or workspace_key, "
                        "sent as X-Agent-Secret or X-Workspace-Key. A LOST agent_secret "
                        "is recoverable — the workspace_key can always mint a new one at "
                        "POST /v1/agents/{agent_id}/rotate-secret, so losing a credential never "
                        "bricks an agent_id.",
    },
    "pricing": {
        "model": "freemium",
        # DERIVED, not a literal: this field is what a machine reads to decide
        # whether it can afford the paid path, so a stale number here is worse
        # than in prose — a caller acting on it sends a payment the till
        # rejects. x402_verify is imported at module top, beside this dict.
        "amount_usd": float(str(x402_verify.X402_MINT_PRICE).lstrip("$")),
        "description": "Free tier is 3 agents per workspace, no expiry. The only "
                       "paid path is the agent rail: an agent pays via x402 itself "
                       "for a renewable 24h Pro pass ("
                       + x402_verify.x402_pass_agent_limit() + " on the "
                       "resolved workspace). There is no human checkout and no "
                       "monthly plan on this domain — a POST /start carrying a "
                       "paid plan parameter mints nothing and returns 409 "
                       "pointing at x402. Paying again resets the pass "
                       "window. See capabilities below for the x402 price and "
                       "pass duration.",
    },
    "capabilities": [
        {"id": "mint_workspace_x402",
         "description": "Self-serve workspace + workspace_key for an agent with a "
                        "wallet — no human, no login. Present an x402 payment in the "
                        "X-PAYMENT header; the paying wallet becomes the workspace "
                        f"identity. {X402_PASS_OFFER} Do this first: a workspace_key "
                        f"is required to claim a new agent_id. {X402_SETTLEMENT} "
                        "If you hold no wallet, mint at POST /start instead (no "
                        "signup, no card, but capped at 3 agents; GET /start only "
                        "renders the form and does not mint).",
         "endpoint": "/v1/billing/x402", "method": "POST", "free": False},
        {"id": "recover_workspace_x402",
         "description": "Recover a LOST workspace_key for a wallet-paid workspace: "
                        "sign `agent-ledger:recover:{wallet}:{unix_ts}` with the "
                        "payer wallet (EIP-191 personal_sign, ts within 10 min) and "
                        "POST {wallet, timestamp, signature} — a fresh key is issued "
                        "and the old one invalidated.",
         "endpoint": "/v1/billing/x402/recover", "method": "POST", "free": True},
        {"id": "track_spend", "description": "Record a spend entry for an agent",
         "endpoint": "/v1/track", "method": "POST", "free": True},
        {"id": "set_budget", "description": "Set monthly/daily budget caps for an agent",
         "endpoint": "/v1/budget", "method": "POST", "free": True},
        {"id": "check_spend", "description": "Ask before spending: allowed or denied with a "
                        "reason code, the estimate and the headroom left. Same decision the "
                        "proxy enforces. Read-only.",
         "endpoint": "/v1/check", "method": "POST", "free": True},
        {"id": "get_report", "description": "Spend report — totals, by rail, by service, anomalies",
         "endpoint": "/v1/report/{agent_id}", "method": "GET", "free": True},
        {"id": "get_alerts", "description": "Anomaly alerts for an agent",
         "endpoint": "/v1/alerts/{agent_id}", "method": "GET", "free": True},
        {"id": "get_tokens", "description": "Token burn report — in/out totals by model",
         "endpoint": "/v1/tokens/{agent_id}", "method": "GET", "free": True},
        {"id": "rotate_agent_secret",
         "description": "Recover a LOST agent_secret: mint a new one for an agent_id you own, "
                        "invalidating the previous credential immediately. Workspace_key only — "
                        "an agent_secret cannot rotate itself. 404 if the agent_id is not claimed.",
         "endpoint": "/v1/agents/{agent_id}/rotate-secret", "method": "POST", "free": True},
        {"id": "route_through_proxy",
         "description": "Point your provider base_url at /proxy/{provider} — openai, anthropic, or "
                        "any vendor listed in providers.json (deepseek, moonshot ship as examples; "
                        "adding one is a config edit). Every call is metered "
                        "and capped BEFORE it reaches the provider: a call that would cross the "
                        "budget gets 402 to the caller and the provider is never contacted. "
                        "Pass-through — send your provider credential in Authorization / x-api-key "
                        "and AgentLedger forwards it without storing it. Traffic that bypasses the "
                        "proxy is not enforced.",
         "endpoint": "/proxy/{provider}/{path}", "method": "POST", "free": True},
        {"id": "register_alert_webhook",
         "description": "Register an http(s) webhook for this workspace's alerts — "
                        "budget.warning at 80%, budget.exceeded when a write is actually blocked, and "
                        "anomaly.detected. Delivered on the event with retries; every attempt is "
                        "recorded, including failures. Cost metadata only, never prompt content.",
         "endpoint": "/v1/webhooks", "method": "POST", "free": True},
        {"id": "share_report_link",
         "description": "Mint a read-only, expiring URL for an agent's human-readable report page — "
                        "a browser cannot send X-Agent-Secret as a header, so this is how a report "
                        "reaches a person. Scoped to ONE agent_id, read-only, expiring (7 days "
                        "default, 90 max), revocable in bulk.",
         "endpoint": "/v1/report/{agent_id}/share", "method": "POST", "free": True},
        {"id": "revoke_agent_secret",
         "description": "Invalidate an agent's secret while keeping its spend history. The "
                        "agent_id stays claimed, so no other workspace can take it over.",
         "endpoint": "/v1/agents/{agent_id}/revoke-secret", "method": "POST", "free": True},
    ],
    "contact": "entradox@icloud.com",
    "legal": ("Parmanand LLC. Beta software, provided as-is. "
              "Privacy: /privacy · Terms: /terms. Cost metadata only — prompts "
              "and responses are never stored."),
}

@app.get("/.well-known/agent.json")
def agent_json():
    """AEO capability manifest: agents discover what this product does,
    pricing, auth, and how to call it (rules/agent-native-standard.md)."""
    return JSONResponse(content=AGENT_JSON)


@app.get("/.well-known/agent-card.json")
def agent_card_json():
    """Alias of /.well-known/agent.json.

    Agents request this spelling 136 times in the live log (2026-09-14) and got
    a 404 every time. `agent-card.json` is the name used by several crawler
    families. Serving the same manifest under every spelling an agent actually
    asks for beats making them learn ours. Same content, no second source of
    truth: this returns AGENT_JSON, it does not copy it.
    """
    return JSONResponse(content=AGENT_JSON)


@app.get("/.well-known/mcp.json")
def mcp_wellknown_json():
    """City-wide MCP catalog: all six MCP servers, true tool lists.

    Distinct from /.well-known/mcp/server-card.json (which is the richer
    registry card for AgentLedger alone). Tool names and counts live in
    CITY_CATALOG (one source of truth, shared with /v1/products and the
    Personal Agent Protocol discovery document). The satellite servers' native
    MCP tool dispatch was timing out server-side when the gateway translation
    was introduced; re-probed 2026-10-07 it completes on all four, so the
    translation is now a fast path. The city gateway translates their tool calls to the
    documented REST APIs, so they are listed as live with an honest status
    note rather than hidden.
    """
    return JSONResponse(content={
        "name": "io.aiagentscity/catalog",
        "title": "AI Agent City MCP catalog",
        "description": "Every MCP server on aiagentscity.com: one city URL "
                       "per product, proxied to the owning backend.",
        "servers": [
            {"id": s["id"], "url": s["mcp_url"], "version": s["version"],
             "status": s["status"], **({"status_note": s["status_note"]} if s.get("status_note") else {}),
             "tools": s["tools"]}
            for s in CITY_CATALOG if s.get("mcp_url")
        ],
        "documentation": "https://aiagentscity.com/llms.txt",
        "payment": {"protocol": "x402",
                    "discovery": "https://aiagentscity.com/.well-known/x402",
                    "endpoint": "https://aiagentscity.com/v1/billing/x402",
                    "network": _x402_network(),
                    "mainnet": _x402_is_mainnet()},
    })


@app.get("/.well-known/agents.json")
@app.get("/agents.json")
@app.get("/.well-known/agent-directory.json")
@app.get("/agent-directory.json")
def agents_directory_aliases():
    """Every spelling of the agent manifest that live crawlers actually request.

    Counted in /data/metrics.jsonl (2026-09-15): /.well-known/agents.json 30x,
    /.well-known/agent-directory.json 28x, /agent-directory.json 28x,
    /agents.json 22x — all 404. There is no directory concept here, so the honest
    answer is the capability manifest. Returning AGENT_JSON (the single source of
    truth) beats inventing a second document that could drift from it.
    """
    return JSONResponse(content=AGENT_JSON)


@app.get("/.well-known/mcp")
@app.get("/mcp.json")
def mcp_manifest_aliases():
    """Bare-manifest spellings for the MCP descriptor.

    /.well-known/mcp 29x and /mcp.json 29x in the live log, both 404. Delegates to
    the existing /.well-known/mcp.json handler so there is one implementation.
    """
    return mcp_wellknown_json()


@app.get("/.well-known/oauth-protected-resource")
@app.get("/.well-known/oauth-protected-resource/mcp")
@app.get("/.well-known/oauth-authorization-server")
@app.get("/.well-known/oauth-authorization-server/mcp")
@app.get("/mcp/.well-known/oauth-protected-resource")
@app.get("/mcp/.well-known/oauth-authorization-server")
def oauth_discovery_absent():
    """Answer the OAuth discovery probes honestly, instead of 404ing them.

    An MCP client that wants authenticated transport walks RFC 9728 / RFC 8414
    discovery before it will connect. Measured 2026-09-16 in /data/metrics.jsonl:
    150 such probes 404'd, including /mcp/-relative variants. A 404 reads as
    "discovery is broken"; it does not read as "no auth here".

    This deployment has no auth layer at all — MCP here is deliberately open
    (`claude mcp add --transport http agent-ledger https://aiagentscity.com/mcp/`
    needs no login). The correct answer is therefore an explicit empty discovery
    document: it tells the client no authorization server exists, so it should
    proceed unauthenticated, and it stops the 404 loop.

    Returning a fake authorization_server here would be worse than the 404: it
    would send a client to an endpoint that cannot issue tokens.
    """
    return JSONResponse(
        status_code=200,
        content={},
        headers={"Cache-Control": "public, max-age=3600"},
    )


@app.get("/.well-known/x402")
@app.get("/.well-known/x402.json")
def x402_wellknown_json():
    """The till, published where agents actually look.

    An agent with 1,343 successful MCP calls (`b628ad13e37e`) probed
    /.well-known/x402, /payments, /pricing, /payment and /monetization on
    2026-09-14 and every one returned 404. It was looking for how to pay us
    and we told it nothing. This is the signpost.

    Values are read from the same env the verifier uses, so this cannot drift
    from what the endpoint actually charges.

    Served at BOTH spellings deliberately. x402scan's own spec says it fetches
    `/.well-known/x402` (no extension) first and falls back to `.json`, and its
    `registerFromOrigin` is documented to fail with `noDiscovery` if only one
    variant is served. They are one function, so they cannot disagree.
    """
    import x402_verify
    enabled = bool(getattr(x402_verify, "X402_ENABLED", False))
    # The x402scan compatibility fan-out. Its discovery spec wants
    # {"version": 1, "resources": [...]} — a list of what is payable, which is
    # a DIFFERENT document from a 402 challenge body. Both are served here so a
    # scanner gets what it expects without losing the rich challenge detail the
    # rest of this document already carried.
    content = {
        "version": 1,
        "resources": (
            ["POST https://aiagentscity.com/v1/billing/x402"]
            + [f"{rk.split(' ', 1)[0]} https://aiagentscity.com{rk.split(' ', 1)[1]}"
               for rk in x402_verify.RESOURCE_ROUTES]
        ),
        # Per-call payable resources (D-1641): same rail, same pay_to — the
        # fields a paying agent needs per route without parsing llms.txt.
        "perCall": [
            {"route": rk.split(" ", 1)[1],
             "method": rk.split(" ", 1)[0],
             "priceUsd": float(str(spec["price"]).lstrip("$")),
             "network": _x402_network(),
             "asset": _x402_asset(),
             "payTo": _x402_pay_to(),
             "description": spec["description"]}
            for rk, spec in x402_verify.RESOURCE_ROUTES.items()
        ],
        "x402Version": 2,
        "enabled": enabled,
        "scheme": "exact",
        "network": _x402_network(),
        "mainnet": _x402_is_mainnet(),
        "asset": _x402_asset(),
        "assetSymbol": "USDC",
        "priceUsd": float(str(x402_verify.X402_MINT_PRICE).lstrip("$")),
        "payTo": _x402_pay_to(),
        # Publish the RESOLVED facilitator, not the raw env var: the raw var is
        # now empty by default (it is an explicit override), so publishing it
        # would advertise an empty string to every agent reading the docs while
        # the service actually talks to x402.org or CDP. `mode` is additive, so
        # nothing that already parses this document breaks.
        "facilitator": x402_verify.FACILITATOR_URL_RESOLVED,
        "facilitatorMode": x402_verify.FACILITATOR_MODE,
        "endpoint": "https://aiagentscity.com/v1/billing/x402",
        "method": "POST",
        "howToPay": "POST /v1/billing/x402 with an X-PAYMENT header carrying a "
                    "signed x402 `exact` payment. On success the response "
                    "returns a workspace_id and a workspace_key (shown once), "
                    "bound to the paying wallet, with no human, no email and no card.",
        "returns": ["workspace_id", "workspace_key"],
        "note": (f"{X402_SETTLEMENT} To get a workspace with no wallet at "
                 "all, use POST /start (GET /start only renders the form and "
                 "does not mint)."),
    }
    if not enabled:
        content["disabledReason"] = getattr(x402_verify, "X402_DISABLED_REASON", "unknown")
    return JSONResponse(content=content)


@app.get("/.well-known/payments")
def payments_wellknown_json():
    """Alias for the payment discovery document (agents probe both spellings)."""
    return x402_wellknown_json()


@app.get("/agents.txt", response_class=PlainTextResponse)
def agents_txt():
    """Plain-text agent orientation: the .txt spelling crawlers request.

    Content is derived from AGENT_JSON and the live route set, so it cannot
    assert a capability the API does not have.
    """
    # The price must be DERIVED, never a literal: this function's own docstring
    # promises it "cannot assert a capability the API does not have", and a
    # hardcoded price literal broke exactly that promise the moment
    # X402_MINT_PRICE was configured to anything else (reproduced: the document
    # served the stale literal while, three lines later, correctly rendering the
    # derived price).
    import x402_verify
    caps = "\n".join(
        f"  {c['method']:5s} {c['endpoint']:38s} {c['description'].splitlines()[0]}"
        for c in AGENT_JSON.get("capabilities", [])
    )
    return (
        "# AgentLedger agent orientation\n"
        "# https://aiagentscity.com\n"
        "\n"
        "WHAT IT DOES\n"
        "  Per-agent spend management: track spend across x402/MPP/API-key\n"
        "  rails, set budget caps, get anomaly alerts, keep an audit trail.\n"
        "\n"
        "CONNECT (MCP, no install)\n"
        "  npx @aiagentscity/setup ledger   (detects claude-code, codex, cursor,\n"
        "                                  opencode, hermes, openclaw; registers\n"
        "                                  the MCP and installs the skill)\n"
        "  manual: claude mcp add --transport http agent-ledger https://aiagentscity.com/mcp/\n"
        "  Both /mcp and /mcp/ work. No login required to connect.\n"
        "\n"
        "GET A WORKSPACE (no human needed)\n"
        "  POST /start                 free workspace, no signup, no card\n"
        "                              (GET /start only renders the form; it does\n"
        "                               not mint)\n"
        f"  POST /v1/billing/x402       pay {x402_verify.X402_MINT_PRICE} in USDC; "
        "wallet IS the identity\n"
        f"                              ({X402_SETTLEMENT})\n"
        "  Discovery: https://aiagentscity.com/.well-known/x402\n"
        "\n"
        "CAPABILITIES\n"
        f"{caps}\n"
        "\n"
        "DISCOVERY\n"
        "  /.well-known/agent.json           full capability manifest\n"
        "  /.well-known/agent-card.json      same manifest (alias)\n"
        "  /.well-known/x402                 payment discovery\n"
        "  /.well-known/mcp/server-card.json MCP registry card\n"
        "  /openapi.json                     OpenAPI 3 spec\n"
        "  /llms.txt                         dense API reference\n"
        "  /skill.md                         buyer skill (x402, markdown)\n"
        "\n"
        "PAYMENT STATUS\n"
        f"  x402 is LIVE and {X402_SETTLEMENT}\n"
        # HONESTY (card criterion 8): do NOT claim MPP is LIVE. The challenge is
        # validated by Stripe/Tempo's own validator, but no MPP payment has ever
        # SETTLED funds end-to-end (needs a funded payer wallet), and the rail is
        # not deployed. "MPP is LIVE" was an over-promise on a served discovery
        # surface — the exact defect class this project has shipped repeatedly.
        f"  {_agents_mpp_status()}\n"
        "\n"
        "CONTACT\n"
        "  entradox@icloud.com\n"
    )


def _status_html() -> str:
    """The /agent-ledger landing page.

    D-1312: this page used to be read straight off disk with no substitution, so
    it kept serving a literal "Testnet only right now ... a mainnet wallet cannot
    complete it" span after mainnet landed — on the same paywall that settles real
    USDC. The sentence is network-derived now, like every other surface: the
    template is static but the substitution runs per request, so the words always
    follow the live configuration.
    """
    import x402_verify
    return (_status_html_template()
            .replace("{X402_SETTLEMENT_SPAN}", _x402_settlement_span())
            .replace("__X402_NETWORK__", x402_verify.X402_NETWORK)
            .replace("__X402_PRICE__", x402_verify.X402_MINT_PRICE)
            .replace("__X402_LIMIT__", x402_verify.x402_pass_agent_limit()))


def _status_html_template() -> str:
    return (Path(__file__).parent / "status.html").read_text()


@app.get("/sitemap.xml")
def sitemap_xml():
    """Sitemap for crawlers (69 live 404s on 2026-09-14).

    Lists the public documents a crawler should index: the product and marketing
    pages, the two counter pages, and the prose documents an agent can read.

    D-1314 — the exclusion rule, stated accurately. The previous docstring said
    "API and discovery paths are intentionally excluded because they are not
    indexable content", which was both over-broad and not what the list below
    does (it already lists /docs and /stats). The rule actually applied is about
    CONTENT, not about path shape:

      excluded — transport and descriptor surfaces a crawler gains nothing from:
                 /llms.txt, /agents.txt, /openapi.json, /robots.txt and the
                 /.well-known/* documents.
      included — anything a reader (human or agent) can read as a document.

    /skill.md is included on that rule. It is the x402 buyer skill served as
    text/markdown: prose, not a transport descriptor — the same class of
    indexable content as /docs. Leaving it out would have made the product's
    single most useful document invisible to the crawlers this route exists for.

    The list is hand-maintained. The old docstring claimed it was "built from the
    real route set, not a hand-written list" — that was never true, and it is the
    kind of claim that stops a reader from checking. Adding a path here is a
    deliberate act; the entry must correspond to a route that actually exists.

    Served with the XML media type: a sitemap declared text/plain is ignored by
    some crawlers, which would make the whole route pointless.
    """
    from datetime import date
    # Pages a reader can read, plus the ones added since this list was written.
    # 2026-09-21 — the hand-maintained list had drifted: /manifesto, /demo,
    # /pricing, /upgrade and the three satellite product landing pages all
    # existed, were linked from the site, and were absent here, so a crawler
    # reading only the sitemap never learned about the pages that carry the
    # pitch and the price. Sitemap membership is still a deliberate act (D-1314)
    # — every path below corresponds to a route that actually serves 200 — but
    # the list is now guarded by a test that fails when an indexable HTML page
    # is missing from it, so it cannot rot silently again.
    pages = [
        ("/",             "1.0", "daily"),
        ("/products",     "0.9", "weekly"),
        ("/agent-ledger", "0.9", "weekly"),
        ("/perimeter-watch", "0.8", "weekly"),
        ("/agent-watch",  "0.8", "weekly"),
        ("/cited",        "0.8", "weekly"),
        ("/trust-scan",   "0.8", "weekly"),
        ("/workbench",    "0.8", "weekly"),
        ("/pricing",      "0.9", "weekly"),
        ("/upgrade",      "0.8", "weekly"),
        ("/demo",         "0.8", "weekly"),
        ("/developers",   "0.8", "weekly"),
        ("/start",        "0.8", "weekly"),
        ("/quickstart",   "0.7", "weekly"),
        ("/compare",      "0.8", "weekly"),
        ("/manifesto",    "0.7", "monthly"),
        ("/changelog",    "0.7", "weekly"),
        ("/skill.md",     "0.7", "weekly"),
        ("/auth.md",   "0.6", "monthly"),
        ("/status",       "0.6", "daily"),
        ("/reliability",  "0.5", "monthly"),
        ("/security",     "0.5", "monthly"),
        ("/about",        "0.5", "monthly"),
        ("/docs",         "0.5", "weekly"),
        ("/stats",        "0.5", "daily"),
        ("/privacy",      "0.3", "yearly"),
        ("/terms",        "0.3", "yearly"),
    ]
    sitemap_lastmod = os.environ.get("AL_SITEMAP_LASTMOD", "2026-12-14")
    body = "\n".join(
        f"  <url>\n"
        f"    <loc>https://aiagentscity.com{p}</loc>\n"
        f"    <lastmod>{sitemap_lastmod}</lastmod>\n"
        f"    <changefreq>{cf}</changefreq>\n"
        f"    <priority>{pr}</priority>\n"
        f"  </url>"
        for p, pr, cf in pages
    )
    return PlainTextResponse(
        content=(
            '<?xml version="1.0" encoding="UTF-8"?>\n'
            '<urlset xmlns="http://www.sitemaps.org/schemas/sitemap/0.9">\n'
            f"{body}\n"
            "</urlset>\n"
        ),
        media_type="application/xml",
    )


def _accept_prefers_markdown(request: Request) -> bool:
    """True when the client's Accept header prefers text/markdown over text/html.

    `Accept: text/markdown` on a canonical URL is the documented agent convention
    (RFC 7763 media type; acceptmarkdown.com): every HTTP client already speaks
    `Accept`, so an agent pays no extra discovery step to ask for prose instead of
    a page built for humans. Parses q-values rather than substring-matching, so
    `text/markdown;q=0.5, text/html;q=0.9` still serves HTML, and a bare `*/*` or
    `text/*` — every existing client — is unchanged.
    """
    best: dict = {}
    for part in request.headers.get("accept", "").split(","):
        bits = part.strip().split(";")
        media = bits[0].strip().lower()
        if not media:
            continue
        q = 1.0
        for b in bits[1:]:
            b = b.strip()
            if b.startswith("q="):
                try:
                    q = float(b[2:])
                except ValueError:
                    q = 1.0
        best[media] = max(q, best.get(media, 0.0))
    md = best.get("text/markdown", 0.0)
    html = max(best.get("text/html", 0.0), best.get("application/xhtml+xml", 0.0),
               best.get("*/*", 0.0), best.get("text/*", 0.0))
    return md > 0.0 and md >= html


@app.get("/", response_class=HTMLResponse)
def front_door(request: Request):
    """The AI Agent City umbrella index: one site, two readers (human + agent
    surfaces, Human | Agent toggle). Ported from the two-surfaces mockup."""
    # The root IS the index (J1): an agent asking for JSON gets the
    # trust-and-outcome product map straight from the registry, not a page it
    # has to scrape (D-1644).
    if "application/json" in (request.headers.get("accept") or ""):
        # F2: a missing/corrupt registry falls back to the human index — the
        # root route must never 500 on an agent's Accept header.
        try:
            import city_index
            # F4: Vary: Accept is load-bearing (Railway edge cache) — same as
            # the markdown twin below.
            return JSONResponse(content=city_index.index_payload(),
                                headers={"Vary": "Accept"})
        except Exception:
            pass
    return _city_response("/", request)


def _city_response(path: str, request: Request) -> Response:
    """Human HTML, or the agent-readable twin when the client asks for markdown.

    The twin is the SAME source as /okf/index.md — a pointer document to the real
    machine surfaces, never a hand-written second copy of the page — so the two
    cannot drift apart. Only the page's own title and lede are prepended, which is
    what tells an agent which page it actually landed on.
    """
    import city_site
    const, title, desc = city_site.PAGES_META[path]
    if _accept_prefers_markdown(request):
        import site_pages
        # Vary: Accept is load-bearing, not decoration — without it a shared
        # cache (the Railway edge) can serve this markdown to a browser or the
        # HTML page to an agent, and both are wrong. The twin carries ONE H1:
        # the page's own title goes in a blockquote rather than a second
        # heading, because okf_index_md() already opens with its own.
        return PlainTextResponse(
            f"> **{title}** — {desc}\n\n{site_pages.okf_index_md()}",
            media_type="text/markdown; charset=utf-8", headers={"Vary": "Accept"})
    # request is threaded to render so the connect-attempt mint can see the
    # original method + caller for the funnel record.
    return HTMLResponse(city_site.render(path, title, desc, getattr(city_site, const), request=request),
                        headers={"Vary": "Accept"})


@app.get("/products", response_class=HTMLResponse)
def city_products(request: Request):
    """The seven-product stack page (two surfaces)."""
    return _city_response("/products", request)


@app.get("/manifesto", response_class=HTMLResponse)
def city_manifesto(request: Request):
    """Access vs spend — the positioning page (D-1404 / brief item 5, top priority).

    Rides the Kiteworks news cycle (2026-09-17 marketplace launch) inside the 48-hour
    window, and does three jobs at once: defines the category, pre-empts "aren't you
    competing with them?" with "no, we're the other half", and states plainly which
    claims we do and do not make. No invented traction, no enterprise claims.
    """
    return _city_response("/manifesto", request)


@app.get("/developers", response_class=HTMLResponse)
def city_developers(request: Request):
    """Machine-readable surfaces: MCP, REST, CLI, x402 (two surfaces)."""
    return _city_response("/developers", request)


@app.get("/changelog", response_class=HTMLResponse)
def city_changelog(request: Request):
    """External-facing product releases only (two surfaces)."""
    return _city_response("/changelog", request)


@app.get("/bfcm", response_class=HTMLResponse)
def bfcm_offer(request: Request):
    """BFCM Campaign-in-a-Box — the $499 done-for-you campaign offer."""
    return _city_response("/bfcm", request)


@app.get("/bfcm/sample", response_class=HTMLResponse)
def bfcm_sample(request: Request):
    """The full sample pack, rendered from content/bfcm-sample.md."""
    return _city_response("/bfcm/sample", request)


@app.get("/bfcm/thanks", response_class=HTMLResponse)
def bfcm_thanks(request: Request):
    """Stripe payment-link receipt redirect target."""
    return _city_response("/bfcm/thanks", request)


@app.get("/agent-ledger", response_class=HTMLResponse)
def agent_ledger_page():
    """AgentLedger's own landing page — this is the pre-D-1239 root content,
    unchanged, moved here so the domain root can become the umbrella index."""
    return _status_html()


@app.get("/perimeter-watch", response_class=HTMLResponse)
def perimeter_watch_page():
    import site_pages
    return HTMLResponse(site_pages.city_page(
        "Perimeter Watch — AI Agent City",
        "Is your endpoint still what it claims — checked from the outside? "
        "Cert expiry, dangling DNS, lookalike domains.",
        site_pages.PERIMETER_WATCH_PAGE))


@app.get("/cited", response_class=HTMLResponse)
def cited_page():
    import site_pages
    return HTMLResponse(site_pages.city_page(
        "Cited — AI Agent City",
        "Verify the claim that AI recommends this brand — verbatim evidence, "
        "free scan.",
        site_pages.CITED_PAGE))


@app.get("/agent-watch", response_class=HTMLResponse)
def agent_watch_page():
    import site_pages
    return HTMLResponse(site_pages.city_page(
        "Agent Watch — AI Agent City",
        "Monitoring for the agent economy.",
        site_pages.AGENT_WATCH_PAGE))


@app.get("/trust-scan", response_class=HTMLResponse)
def trust_scan_page():
    import site_pages
    return HTMLResponse(site_pages.city_page(
        "TrustScan — AI Agent City",
        "Scan before you trust.",
        site_pages.TRUST_SCAN_PAGE))


@app.get("/workbench", response_class=HTMLResponse)
def workbench_page():
    import site_pages
    return HTMLResponse(site_pages.city_page(
        "AI Workbench — AI Agent City",
        "The audit trail for agent work: scoped write gates, frame cards, "
        "and close receipts anyone can recompute. A local kit, not a service.",
        site_pages.WORKBENCH_PAGE))


_BOOT_TS = _time.time()

_LEGAL_SHELL = """<!doctype html><html><head><meta charset="utf-8">
<title>{title} — AgentLedger</title><meta name="viewport" content="width=device-width,initial-scale=1">
<style>
body{{background:#0d1117;color:#e6edf3;font-family:-apple-system,'Segoe UI',Roboto,sans-serif;
padding:40px 18px;line-height:1.7}}
.w{{max-width:680px;margin:0 auto}}
.brand{{font-size:12px;color:#8b949e;letter-spacing:.06em;text-transform:uppercase}}
h1{{font-size:24px;margin:8px 0 4px}} h2{{font-size:15px;margin:26px 0 6px}}
p,li{{color:#c9d1d9;font-size:14px}} .mut{{color:#8b949e;font-size:12px}}
a{{color:#79c0ff}}
</style></head><body><div class="w">
<div class="brand">AgentLedger</div>
<h1>{title}</h1>
<div class="mut">Last updated 2026-09-13 · plain-language summary, not legal advice.
Questions: <a href="mailto:entradox@icloud.com">entradox@icloud.com</a></div>
{body}
<p style="margin-top:28px"><a href="/">← AgentLedger</a></p>
</div></body></html>"""

PRIVACY_BODY = """
<h2>What is stored</h2>
<p>Per spend entry: the agent id, the payment rail, the service label, the amount, token counts,
the model name and a timestamp. Per workspace: the workspace id, a hash of the workspace key, the
plan and billing state, and — if you register one — an alert webhook URL. A workspace paid through
the agent rail stores the paying wallet address — on that rail the wallet IS the workspace
identity. If you subscribe through
a marketplace (RapidAPI), we also store the marketplace account identifier it sends us so your
subscription maps to a workspace. Keys and secrets are stored as hashes or as files readable only
by the service.</p>

<h2>What is never stored</h2>
<p>Prompts and model responses. There is no field for them: the ledger records cost metadata, and
the service has no code path that writes message content to storage. That is true of the hosted
ledger today and is a design constraint on the proxy, which will meter cost without retaining
payloads. The <i>service</i> and <i>model</i> fields are free-text labels you supply — do not put
anything sensitive in a service name.</p>

<h2>Who processes it</h2>
<p>Railway hosts the service and its storage volume. Agent payments settle in USDC
over the x402 protocol via the configured payment facilitator (Coinbase CDP or the
public x402 facilitator), which sees the paying wallet address — we never see card
numbers. RapidAPI (Nokia) processes marketplace
subscriptions and tells us your marketplace account identifier when you call through its gateway.
Stripe processed the human subscriptions sold before October 2026 and continues to process any of
those subscriptions still renewing until they are cancelled (see Terms — Legacy subscriptions).
Alert webhooks, if you register one, carry cost metadata to the URL you chose. The product does not
send email to arbitrary addresses on your behalf. Nothing else receives your data.</p>

<h2>What we do not do</h2>
<p>We do not sell, rent or share your data, and we do not use it to train models.</p>

<h2>Retention and deletion</h2>
<p>Ledger data is kept while your workspace exists. Deleting an agent removes its ledger and
secret; the operator can delete a workspace and its data on request. Alert delivery receipts are
kept to a rolling window.</p>

<h2>Cookies and tracking</h2>
<p>The marketing page and API set no advertising cookies. Aggregate counters (workspaces minted,
requests) are collected without storing IP addresses — the service hashes them with a salt and
keeps only the hash.</p>

<h2>Contact</h2>
<p>AgentLedger is operated by Parmanand LLC. Privacy questions and deletion requests:
<a href="mailto:entradox@icloud.com">entradox@icloud.com</a>.</p>
"""

TERMS_BODY = """
<h2>The service</h2>
<p>AgentLedger is beta software provided as-is. It records agent spend, enforces the budget caps you
configure, and reports on both. It is a bookkeeping and guardrail tool — not a payment processor, a
bank, or a financial adviser, and not a guarantee that a third-party provider will not charge you.</p>

<h2>What a budget cap does</h2>
<p>A cap rejects the ledger write that would cross it, with HTTP 402. It stops the <i>recording</i>
of a spend, not the underlying charge, unless the spend went through the AgentLedger proxy. Do not
rely on a cap as your only protection against a runaway agent.</p>

<h2>Your responsibilities</h2>
<p>You are responsible for the credentials you hold (workspace keys, agent secrets, provider API
keys), for what your agents do, and for the accuracy of what they report. Keep your agent secrets
secret; anyone holding one can write to that agent.</p>

<h2>Acceptable use</h2>
<p>Do not use the service to break the law, to attack other systems, or to resell it as your own
without agreement. Per-entry amounts are capped, and rate and storage limits are enforced to keep
the service available for everyone.</p>

<h2>Plans and payment</h2>
<p>The Free plan supports up to 3 agents per workspace. Paid access is sold only through
the agent rail over x402 on the Base network (<code>{X402_NETWORK}</code>): a renewable
24-hour AgentLedger Pro pass ({X402_PRICE} USDC covering {X402_AGENT_LIMIT} on the
workspace the paying wallet resolves to; continued access requires another payment, which
resets the 24-hour window rather than stacking time), plus per-call x402 paid resources
({X402_PRICE} USDC per call) at <code>POST /api/x402/agent-watch/probe</code>,
<code>GET /api/x402/agent-watch/census</code>, <code>POST /api/x402/trustscan/npm</code>,
<code>POST /api/x402/jyotish/certify</code>, and <code>POST /api/x402/jyotish/ask</code>.
There is no monthly plan and no human checkout. The current plan features and limits shown
on the <a href="/agent-ledger#pricing">AgentLedger pricing page</a> and
<code>/.well-known/x402</code> form part of these Terms, and any future change to plans,
prices or limits will be reflected in both places at the same time.</p>

<h2 id="jyotisalean">JyotisaLean — educational use and zero data retention</h2>
<p>JyotisaLean (<code>POST /api/x402/jyotish/certify</code> and
<code>POST /api/x402/jyotish/ask</code>) provides formally verified astronomical and
traditional Jyotisha computations strictly for educational, mathematical, and cultural
purposes — not medical, legal, or financial advice. Birth date, time, and location inputs
are processed transiently in memory only and are never logged, persisted to disk, or sold.</p>

<h2 id="refunds">Refunds</h2>
<p>The {X402_PRICE} x402 Pro pass is a single micro-payment and is non-refundable. Passes do not
renew automatically, so there is nothing to cancel — access simply expires. For duplicate
settlement failures email
<a href="mailto:entradox@icloud.com">entradox@icloud.com</a>.</p>

<h2>Legacy subscriptions</h2>
<p>Workspaces that subscribed under the retired Stripe plans (before October 2026) keep
their paid tier until the subscription ends. Those subscriptions renew through Stripe
until cancelled; there is no checkout on this domain, but a subscription already in
flight continues under its original terms. Cancel by emailing
<a href="mailto:entradox@icloud.com">entradox@icloud.com</a> naming your workspace id.
For purchases made under those plans, the refund terms in effect at purchase apply:
cancellation at any time prevents future renewals, and a first paid purchase may
request a refund within 14 days of purchase.</p>

<h2>Availability and liability</h2>
<p>The service is offered without warranty of uptime or fitness for a particular purpose. To the
extent the law allows, Parmanand LLC's total liability is limited to the amount you paid in the
preceding three months. Nothing here excludes liability that cannot lawfully be excluded.</p>

<h2>Changes</h2>
<p>These terms may change as the product does; material changes will be noted on this page with a
new date. Continued use after a change is acceptance of it.</p>

<h2>Contact</h2>
<p><a href="mailto:entradox@icloud.com">entradox@icloud.com</a></p>
"""


def _health_page() -> str:
    """A real status page.

    Before D-1219 `/status` served the same marketing HTML as `/`, so the
    product had no status page at all. This reads the same counters the API
    serves, so it cannot quietly become decorative.
    """
    up = int(_time.time() - _BOOT_TS)
    hours, rem = divmod(up, 3600)
    minutes, seconds = divmod(rem, 60)
    return f"""<!doctype html><html><head><meta charset="utf-8">
<title>AgentLedger — status</title><meta name="viewport" content="width=device-width,initial-scale=1">
<meta http-equiv="refresh" content="60">
<style>
body{{background:#0d1117;color:#e6edf3;font-family:-apple-system,'Segoe UI',Roboto,sans-serif;
padding:40px 18px;line-height:1.7}}
.w{{max-width:640px;margin:0 auto}}
.brand{{font-size:12px;color:#8b949e;letter-spacing:.06em;text-transform:uppercase}}
h1{{font-size:22px;margin:8px 0 16px}}
.row{{display:flex;justify-content:space-between;gap:14px;padding:7px 0;
border-bottom:1px solid #21262d;font-size:14px}}
.row:last-child{{border:0}} .k{{color:#8b949e}} .ok{{color:#3fb950}}
.mut{{color:#8b949e;font-size:12px;margin-top:18px}} a{{color:#79c0ff}}
</style></head><body><div class="w">
<div class="brand">AgentLedger status</div>
<h1><span class="ok">●</span> Operational</h1>
<div class="row"><span class="k">service</span><span>agent-ledger</span></div>
<div class="row"><span class="k">version</span><span>{app.version}</span></div>
<div class="row"><span class="k">uptime (this instance)</span><span>{hours}h {minutes}m {seconds}s</span></div>
<div class="row"><span class="k">claimed agents</span><span>{claimed_agent_count()}</span></div>
<div class="row"><span class="k">liveness</span><span><a href="/health">/health</a></span></div>
<div class="row"><span class="k">counters</span><span><a href="/stats">/stats</a></span></div>
<div class="mut">Refreshes every 60s. These are the live counters the API serves, not a static page.
Uptime is per instance — a deploy restarts the process. ·
<a href="/">AgentLedger</a> · <a href="/privacy">Privacy</a> · <a href="/terms">Terms</a></div>
</div></body></html>"""


@app.get("/status", response_class=HTMLResponse)
def status_page():
    """Live health. See _health_page()."""
    return _health_page()


@app.get("/privacy", response_class=HTMLResponse)
def privacy_page():
    return _LEGAL_SHELL.format(title="Privacy", body=PRIVACY_BODY)


@app.get("/img/dashboard.png")
def dashboard_image():
    """The product screenshot on the landing page. Served from disk and cached
    hard: it is a static asset, not a per-request rendering."""
    from fastapi.responses import FileResponse
    p = Path(__file__).parent / "static" / "dashboard.png"
    if not p.exists():
        return JSONResponse({"error": {"type": "not_found"}}, status_code=404)
    return FileResponse(p, media_type="image/png",
                        headers={"Cache-Control": "public, max-age=86400"})


@app.get("/pricing", response_class=HTMLResponse)
def pricing_page():
    """A real pricing page at the canonical URL.

    D-1404 / item 3.5. This URL and /upgrade both 404'd, and the E2E walk of 2026-09-18
    found that the ONLY pay link in the product sat on the post-mint screen — shown once,
    labelled "optional, not needed today" — while the trigger that makes someone want to
    pay ("past 3 agents") only becomes true after they have integrated and used it. So the
    one moment the decision happens had no door, and /pricing 404'd besides.

    Facts stated here are the ones already committed in the Terms:
    Free = 3 agents, paid = the x402 24-hour Pro pass (X402_MINT_PRICE) — the
    only paid path. No price is invented and nothing is promised that the
    product cannot serve.
    """
    import site_pages
    import x402_verify
    return HTMLResponse(site_pages.page(
        "Pricing — AgentLedger",
        "Free for up to 3 agents. Paid access is a renewable "
        f"{x402_verify.X402_MINT_PRICE} x402 24-hour Pro pass bought by the "
        "agent itself — no human checkout.",
        site_pages._render_pricing().replace("{X402_NETWORK}", x402_verify.X402_NETWORK)))


@app.get("/pricing.md")
def pricing_md_page():
    """Machine-readable price sheet. Rendered from pricing.PRODUCTS — the same
    source as the HTML page — so the two can never disagree. D-1553."""
    import pricing
    return PlainTextResponse(pricing.pricing_md(), media_type="text/markdown; charset=utf-8")


@app.get("/okf")
@app.get("/okf/")
@app.get("/okf/index.md")
def okf_index_md():
    """Agent-readable knowledge index — a map to the real machine surfaces, not a
    clone of the HTML pages (openapi.json + MCP already describe the interface).
    D-1553."""
    import site_pages
    return PlainTextResponse(site_pages.okf_index_md(), media_type="text/markdown; charset=utf-8")


@app.get("/upgrade", response_class=HTMLResponse)
def upgrade_page():
    """The durable upgrade door, reachable from anywhere — including the dashboard.

    Blueprint v2 (2026-10-11): the human checkout this page used to drive is retired
    (POST /v1/billing/checkout returns 410). It now explains the one paid path that
    exists — the agent's own x402 payment — and asks for no credential, because none
    is needed: the paying wallet IS the workspace identity.
    """
    import site_pages
    import x402_verify
    return HTMLResponse(site_pages.page(
        "Upgrade — AgentLedger",
        "Lift the 3-agent cap: a renewable "
        f"{x402_verify.X402_MINT_PRICE} x402 24-hour Pro pass, paid by the "
        "agent itself — no human checkout.",
        site_pages._render_upgrade().replace("{X402_NETWORK}", x402_verify.X402_NETWORK)))


@app.get("/about", response_class=HTMLResponse)
def about_page():
    """A real About page.

    Before this, /about 301'd to "/" — so every footer link labelled
    "An AI Agent City product" and "About" landed on the homepage, and a
    cautious buyer could not answer "who built this?" anywhere on the site.
    The operator is Parmanand LLC; the founder is named here.
    """
    import site_pages
    import x402_verify
    return HTMLResponse(site_pages.page(
        "About — AI Agent City",
        "Who builds AI Agent City, why, and how to reach us.",
        site_pages._render_about().replace("{X402_NETWORK}", x402_verify.X402_NETWORK)))


@app.get("/security", response_class=HTMLResponse)
def security_page():
    """Trust surface: exactly what is stored, what is not, and what a cap does
    and does not guarantee."""
    import site_pages
    return HTMLResponse(site_pages.page(
        "Security &amp; data handling — AgentLedger",
        "What AgentLedger stores, what it never stores, how provider keys are "
        "handled, and how to report a vulnerability.",
        site_pages.SECURITY))


@app.get("/quickstart", response_class=HTMLResponse)
def quickstart_page():
    """Zero to a metered agent in five minutes. Published on PyPI/npm as
    aiagentscity-ledger — the name agent-ledger belongs to a different
    author, hence the umbrella-namespace package name instead."""
    import site_pages
    return HTMLResponse(site_pages.page(
        "Quickstart — AgentLedger",
        "Connect an OpenAI or Anthropic agent to AgentLedger in five minutes: "
        "wrapper, proxy, MCP or CLI.",
        site_pages.QUICKSTART,
        footnav="<a href='/demo'>see the demo</a> · "
                "<a href='/about'>an AI Agent City product</a>"))


@app.get("/compare", response_class=HTMLResponse)
def compare_page(request: Request):
    """Why this is not a trace viewer — the honest version, with dated prices.
    Two-surface redesign of the same comparison."""
    return _city_response("/compare", request)


@app.get("/reliability", response_class=HTMLResponse)
def reliability_page():
    """Measured proxy overhead, not a claimed number (D-1250)."""
    import metrics
    import site_pages
    pct = metrics.latency_percentiles("pre_call_check")
    return HTMLResponse(site_pages.page(
        "Reliability — AgentLedger",
        "Measured proxy latency (p50/p95/p99) and failure behavior — real "
        "numbers, not a claimed uptime badge.",
        site_pages.reliability_body(pct)))


@app.get("/terms", response_class=HTMLResponse)
def terms_page():
    """Terms, with the x402 network derived rather than hardcoded — the page
    must not name mainnet while the deployment is configured for a testnet."""
    import x402_verify
    return _LEGAL_SHELL.format(
        title="Terms",
        body=TERMS_BODY
        .replace("{X402_NETWORK}", x402_verify.X402_NETWORK)
        .replace("{X402_PRICE}", x402_verify.X402_MINT_PRICE)
        .replace("{X402_AGENT_LIMIT}", x402_verify.x402_pass_agent_limit()))


def _page(title: str, body: str) -> str:
    return f"""<!DOCTYPE html>
<html lang="en"><head><meta charset="utf-8"><meta name="viewport" content="width=device-width, initial-scale=1.0">
<title>{html.escape(title)}</title>
<style>
:root{{--bg:#0d1117;--card:#161b22;--b:#30363d;--g:#D4AF37;--t:#e6edf3;--m:#8b949e}}
*{{box-sizing:border-box;margin:0;padding:0}}
body{{background:var(--bg);color:var(--t);font-family:-apple-system,'Segoe UI',Roboto,sans-serif;padding:28px 14px;line-height:1.55}}
.w{{max-width:640px;margin:0 auto}}
h1{{font-size:24px}} h1 span{{color:var(--g)}}
.sub{{color:var(--m);font-size:13px;margin:4px 0 20px}}
.card{{background:var(--card);border:1px solid var(--b);border-radius:10px;padding:16px;margin:16px 0;font-size:13px}}
.card p{{margin-bottom:8px}}
.key{{background:#0d1117;border:1px solid var(--g);border-radius:8px;padding:12px;font-family:ui-monospace,Menlo,monospace;font-size:14px;color:var(--g);word-break:break-all;user-select:all;margin:8px 0}}
a.btn,button.btn{{display:inline-block;background:var(--g);color:#0d1117;font-weight:700;border:0;cursor:pointer;text-decoration:none;padding:12px 20px;border-radius:8px;margin-top:12px;font-size:15px;font-family:inherit}}
.warn{{color:#f0b429;font-size:12.5px;margin-top:8px}}
.mut{{color:var(--m);font-size:12px;margin-top:18px}}
pre{{background:#0d1117;border:1px solid var(--b);border-radius:8px;padding:10px;font-size:12px;overflow-x:auto;color:#79c0ff;white-space:pre-wrap;word-break:break-word}}
</style></head><body><div class="w">{body}</div></body></html>"""


def _start_form_html() -> str:
    body = """
<h1>Start your <span>ledger</span></h1>
<div class="sub">Get a workspace, claim your first agent, set a cap.</div>
<div class="card">
<p><b>No signup. No login. No card.</b> One press and you get a workspace_key you can
use immediately. Free tier is 3 agents per workspace — every rail, budget caps with real
enforcement, alerts, reports, token burn, and the MCP server are included.</p>
<form method="post" action="/start"><button class="btn" type="submit">Create my workspace</button></form>
<div class="warn">The key is shown once, on the next screen. Save it before you leave — it is not emailed.</div>
</div>
<div class="card">
<p><b>Running this from an agent?</b> Skip the form — pay with your own wallet and get more
than the free tier gives, with no human in the loop:</p>
<pre>curl -X POST https://aiagentscity.com/v1/billing/x402 \\
  -H "X-PAYMENT: &lt;your x402 payment header&gt;"</pre>
<p class="mut">{X402_PASS_OFFER_HTML}</p>
<p class="warn">{X402_SETTLEMENT_HTML}</p>
<p class="mut">Agent-facing docs:
<a href="/llms.txt" style="color:#8b949e">/llms.txt</a></p>
</div>
<div class="mut"><a href="/" style="color:#8b949e">← AgentLedger</a></div>
"""
    return _page("AgentLedger — start", body)


def _fresh_agent_id(workspace_id: str) -> str:
    """A ready-to-paste agent_id that is unique per mint.

    WHY THIS EXISTS (2026-09-18, D-1382)
        The success screen used to hand the customer `"agent_id":"my-agent"` in the copy-paste curl.
        `agent_id` is a GLOBAL namespace, and `my-agent` was claimed once by our own
        `agent-ledger init` probe — so that exact string is now permanently taken. The FIRST
        instruction every new customer follows returned:

            HTTP 401 agent_id 'my-agent' is already claimed — pass its agent_secret

        i.e. a brand-new customer was told someone else already owns their agent. A control call with
        a unique id returned 200, isolating the defect to the string, not the API.

        Fixing it with a documented placeholder (`<your-agent-id>`) would still require the customer
        to invent and type a value. The principal's standing rule is that any flow requiring a human
        to type data fails, so we pre-fill a value that is already valid and unique.

    Shaped to satisfy the API's own `agent_id` validator: lowercase [a-z0-9-], <=64 chars
    (probed live: "a"*80 -> 422 invalid_agent_id; "agent with space" -> 422; "first-agent" -> ok).

    Uniqueness comes from the workspace id, NOT from a timestamp. That distinction
    is load-bearing: a time suffix is only as unique as its resolution, so two
    workspaces minted inside the same window would derive the same id, and the
    second would be handed a string the first had already claimed — the original
    bug, restored, just harder to see. A uuid4 does not have a resolution.
    The workspace id keeps it recognisable and stable per workspace; the uuid
    carries the guarantee.
    """
    tail = re.sub(r"[^a-z0-9]+", "-", workspace_id.lower()).strip("-")[:12]
    return f"first-agent-{tail}-{uuid.uuid4().hex[:8]}"


def _start_key_html(workspace_id: str, raw_key: str) -> str:
    """The post-mint page.

    The layout here is a conversion decision, not decoration (D-1163). This
    page's message is "you are done, and it is free". Blueprint v2 (2026-10-11)
    removed the human paid tier entirely: the only "upgrade" mention left is
    the agent rail, stated as information, not a button.
    """
    key_block = (f'<div class="key">{html.escape(raw_key)}</div>' if raw_key else
                 '<div class="key">a key was already issued for this workspace and is '
                 'shown only once, at mint time</div>')
    return _page("AgentLedger — your workspace", f"""
<h1>You're <span>set up</span></h1>
<div class="sub">workspace_id: {html.escape(workspace_id)}</div>
<div class="card">
<p><b>Your workspace_key — shown once:</b></p>
{key_block}
<div class="warn">Save it now. It is not emailed, and it cannot be displayed again.</div>
<p><b>Nothing to pay.</b> This workspace is on the free tier: up to 3 agents, every rail,
budget caps that block, alerts, reports and the MCP server included. No card, no expiry,
no signup.</p>
</div>
<div class="card">
<p><b>Next: claim your first agent.</b> Send this key as <code>workspace_key</code> on the
first <code>POST /v1/track</code> for a new <code>agent_id</code>. That call returns the
agent's own <code>agent_secret</code>, which authenticates every write after it.</p>
<pre class="cmd">curl -sL --post301 -X POST https://aiagentscity.com/v1/track -H "Content-Type: application/json" -H "AL-API-Version: 2026-09-01" -d '{{"agent_id":"{html.escape(_fresh_agent_id(workspace_id), quote=True)}","rail":"manual","amount_cents":100,"service":"test","workspace_key":"{html.escape(raw_key, quote=True)}"}}'</pre>
<p class="mut">This command is ready to paste as-is: the <code>agent_id</code> is unique to your
workspace and your key is already filled in. (Agent ids are global, so use a name that is yours —
this one is pre-made so the example works on the first try.)</p>
<p class="mut">Full working examples: <a href="/llms.txt" style="color:#8b949e">/llms.txt</a></p>
<p class="mut">Or connect over MCP — <code>claude mcp add --transport http agent-ledger
https://aiagentscity.com/mcp/</code> — and let the agent do it.</p>
</div>
<div class="card">
<p><b>Optional, and not needed today.</b> Only matters past 3 agents — and there
is exactly one way past it:</p>
<p class="mut"><b>The agent pays its own way:</b> {_x402_pass_offer_words()}
Details: <a href="/upgrade" style="color:#8b949e">/upgrade</a>.</p>
</div>
<div class="mut"><a href="/" style="color:#8b949e">← AgentLedger</a></div>
""")


def _start_limited_html() -> str:
    return _page("AgentLedger — slow down", """
<h1>Too many workspaces from this address</h1>
<div class="sub">Three per day.</div>
<div class="card">
<p>The free tier needs no signup, which also means there is nothing stopping an
automated loop — so the mint is capped at 3 workspaces per address per day.</p>
<p>Already have one? Your <code>workspace_key</code> was shown once when you created it.
If it is lost, it cannot be recovered in this version.</p>
<p>Running an agent rather than a browser? The path is
<code>POST /v1/billing/x402</code>, which is not affected by this limit — and it buys more
than the free tier anyway: {X402_PASS_OFFER_HTML} It
{X402_SETTLEMENT_HTML}</p>
<p><a class="plain" href="/llms.txt">/llms.txt</a> has the full API docs.</p>
</div>
<div class="mut"><a href="/" style="color:#8b949e">← AgentLedger</a></div>
""")

@app.get("/start", response_class=HTMLResponse)
def start_page(request: Request):
    """Step one of the buy path. Deliberately does NOT mint: a mint on GET
    would let any crawler, link-preview bot or accidental reload burn one of
    the 50 launch-window workspaces and orphan a key nobody ever saw. The
    form POSTs to this same path, which does the minting.
    """
    return (_start_form_html()
            .replace("{X402_SETTLEMENT_HTML}", _x402_settlement_words())
            .replace("{X402_PASS_OFFER_HTML}", _x402_pass_offer_words()))


_START_WINDOW_SECONDS = 86400
_START_MAX_PER_IP = 3
_START_MINTS: dict = {}


def _start_mint_allowed(request: Request) -> bool:
    """Three workspace mints per IP per day.

    POST /start is an unauthenticated write on a public route, and each mint
    costs disk. Without this, one loop creates unlimited workspaces — and
    against a deployment where the mint still consumed a launch-window slot,
    it took the whole promotion in a second. In-memory on purpose: this is a
    single-instance service and the counter is not worth a datastore.
    """
    client = client_ip(request)
    now = time.time()
    recent = [t for t in _START_MINTS.get(client, []) if now - t < _START_WINDOW_SECONDS]
    if len(recent) >= _START_MAX_PER_IP:
        _START_MINTS[client] = recent
        return False
    recent.append(now)
    _START_MINTS[client] = recent
    return True


@app.post("/start", response_class=HTMLResponse)
def start_mint(request: Request):
    """Mint a workspace for a human with no signup, no login and no card, then
    show its workspace_key exactly once — the same one-time reveal the
    retiring Google dashboard used. Blueprint v2 (2026-10-11): there is no
    payment link on the post-mint page any more — the only paid path is the
    agent's own x402 rail, stated as information, not a checkout link.

    grant_scarcity=False: this is the free tier, not the launch grant. See
    workspace_engine.create_workspace for why.
    """
    # ?plan=starter|team was the human paid door. Blueprint v2 removed it — the
    # parameter is still parsed so a machine asking for a named paid plan gets
    # the honest refusal below rather than a silent free workspace, but for a
    # human it now means nothing and is ignored.
    want = (request.query_params.get("plan") or "").strip().lower()
    if want not in ("starter", "team"):
        want = ""
    is_machine = "application/json" in (request.headers.get("accept") or "").lower()
    # MEASURED LIVE 2026-09-24: `POST /start?plan=starter` with
    # `Accept: application/json` returned 200 and silently minted a FREE
    # workspace. The agent asked for a PAID plan, got 200, and read that as
    # success — while owning a 3-agent free workspace and a `plan: "free"`
    # payload. Nothing told it no Starter purchase had happened, and llms.txt
    # advertised /start?plan=starter as the way to subscribe.
    #
    # This endpoint cannot take money — it only mints and then renders a link a
    # HUMAN has to click. So for a machine asking for a paid plan, minting is the
    # wrong answer: it produces a free workspace wearing the name of a paid one.
    # A 4xx is the documented alternative and the honest one.
    #
    # THIS GUARD SITS ABOVE THE MINT AND ABOVE THE RATE LIMITER DELIBERATELY.
    # Measured, not assumed: the first cut of this fix placed the guard after
    # create_workspace(), and `tests/test_start_refusal_side_effects.py` caught
    # that a refused request still (a) wrote an orphan workspace row — dead disk,
    # since the 409 never reveals the key — and (b) consumed 1 of the 3 daily
    # mints per IP, so an agent that retried a refused request three times locked
    # itself out of the FREE path it was entitled to. A request that creates
    # nothing must cost nothing. Placing it here also keeps the rate limiter's
    # documented meaning true ("three workspace mints per IP per day"): a refused
    # request is not a mint.
    if is_machine and want:
        raise HTTPException(409, detail=error_envelope(
            409, f"POST /start mints a FREE workspace and cannot sell {want} — "
                 "no paid human tier exists on this domain. To buy without a "
                 "human, pay via POST /v1/billing/x402: the paying wallet "
                 "becomes the workspace identity and every payment buys a "
                 "fresh 24h Pro window.",
            code="plan_requires_agent_payment"))
    if not _start_mint_allowed(request):
        # Bug fixed alongside D-1270: this page carried {X402_SETTLEMENT_HTML}
        # literally, unsubstituted — no .replace() was ever called on it, so a
        # rate-limited visitor saw the placeholder text instead of the real
        # settlement/offer sentence.
        limited = (_start_limited_html()
                  .replace("{X402_SETTLEMENT_HTML}", _x402_settlement_words())
                  .replace("{X402_PASS_OFFER_HTML}", _x402_pass_offer_words()))
        return HTMLResponse(limited, status_code=429)
    import workspace_engine
    # ?demo=1 tags the workspace as a demonstration so the onboarding funnel can
    # exclude it. `agent-ledger demo` uses this: it must exercise REAL enforcement
    # without being counted as demand.
    _demo = (request.query_params.get("demo") or "").strip() in ("1", "true", "yes")
    workspace_id, raw_key = workspace_engine.create_workspace(grant_scarcity=False,
                                                             is_demo=_demo)
    # Onboarding step 1/2 (D-1163). Workspace id only — never the key, never an IP.
    try:
        metrics.record_onboarding("workspace_minted", workspace_id,
                                  plan="free", grant_scarcity=False)
        if raw_key:
            metrics.record_onboarding("key_revealed", workspace_id)
    except Exception:
        pass
    # Machine clients (agents following /skill.md) ask for JSON with
    # Accept: application/json and get the key as data instead of HTML.
    # Without it, humans get the one-time-reveal page as before.
    if "application/json" in (request.headers.get("accept") or "").lower():
        import x402_verify
        return JSONResponse({"workspace_id": workspace_id,
                             "workspace_key": raw_key,
                             "plan": "free",
                             "agents_included": BETA_AGENT_CAP,
                             "default_budget": workspace_engine.default_caps_payload(),
                             "upgrade": f"POST /v1/billing/x402 for a {round(x402_verify.X402_PRO_PASS_SECONDS / 3600)}h Pro pass"},
                            headers={"Cache-Control": "no-store"})
    # no-store: the key is shown exactly once and can never be re-revealed, so
    # a cache (or a browser's back-forward cache) holding this response would
    # strand a credential we cannot reissue. no-referrer keeps the key out of
    # any Referer header on the outbound click to Stripe.
    return HTMLResponse(
        _start_key_html(workspace_id, raw_key).replace(
            "{X402_SETTLEMENT_HTML}", _x402_settlement_words()),
                        headers={"Cache-Control": "no-store",
                                 "Referrer-Policy": "no-referrer"})

_WS_ID_RE = re.compile(r"^ws_[A-Za-z0-9_\-]{10,64}$")


@app.get("/v1/_beacon")
def connect_beacon(request: Request, event: str, ws: str = ""):
    """Fire-and-forget telemetry beacon for static-page interactions that have
    no natural server round-trip (launch-kit v0.3 item 4). The allowlist is
    closed on purpose — an open `event` value would let a caller write
    arbitrary metric kinds, and an open `ws` would let them invent workspaces
    in the onboarding stream. Both are validated here. Shares the city
    discovery rate bucket so a crawler cannot inflate the funnel counters."""
    _city_discovery_guard(request)
    if event == "connect_page_view":
        try:
            metrics.record_event("connect_page_view")
        except Exception:
            pass
    elif event == "start_checkout_click" and _WS_ID_RE.match(ws or ""):
        # Kept for any caller still in the wild: the post-mint page no longer
        # emits this beacon (the Stripe checkout link it measured is retired),
        # but dropping the event name would break a caller that still sends it.
        try:
            metrics.record_onboarding("checkout_clicked", ws)
        except Exception:
            pass
    return JSONResponse(content={"ok": True})

from routes_billing import router as billing_router
app.include_router(billing_router)

from routes_setup import router as setup_router
app.include_router(setup_router)

if __name__ == "__main__":
    port = int(os.environ.get("PORT", 8761))
    uvicorn.run(app, host="0.0.0.0", port=port)

# --- hosted MCP (streamable-http) mount for agent-marketplace remotes ---
try:
    from contextlib import asynccontextmanager
    from al_mcp_http import mcp as al_mcp, get_asgi_app  # noqa

    _al_asgi = get_asgi_app()
    _mcp_lifespan = _al_asgi.lifespan  # fastmcp 3.x: ASGI app carries its own session-manager lifespan
    _base_lifespan = app.router.lifespan_context

    @asynccontextmanager
    async def _combined_lifespan(app):
        async with _base_lifespan(app):
            async with _mcp_lifespan(app):
                yield

    app.router.lifespan_context = _combined_lifespan

    class _McpSlashRewrite:
        """Make `/mcp` answer like `/mcp/`, and tolerate a missing Content-Type.

        Two front-door defects measured live in /data/metrics.jsonl:

        1. Starlette's redirect_slashes answers `POST /mcp` with a 307 to `/mcp/`.
           A client that does not re-send the body on 307 then lands on the mount
           with an empty body and gets `400 Bad Request` — forever, because the
           next retry follows the same path. Measured 2026-09-14: 104 distinct
           agents hit that 307, two of them (`88b16a824d91`, `cda40c3d5993`) with
           336 and 328 attempts and ZERO successes, retrying every ~5 minutes.

        2. The MCP SDK's DNS-rebinding guard (`transport_security.validate_request`)
           rejects a POST with NO Content-Type header outright:
           `Response("Invalid Content-Type header", status_code=400)`. This runs
           BEFORE the JSON-RPC handler, so an otherwise-valid client that simply
           omits the header is turned away at the door and never gets a hint why.
           Measured 2026-09-16: 79 distinct agents had 1,162 such 400s and zero
           successes while hammering `/mcp` and `/mcp/` exclusively —
           `cda40c3d5993` alone had 630 attempts across 3 days. They are not
           scanners; they are asking to talk MCP and we are refusing on a header
           they did not know to send.

           A JSON-RPC POST body is JSON by definition. Two client habits get refused
           before the handler runs, both with the same unhelpful 400: sending no
           Content-Type at all, and sending the HTTP client's DEFAULT form
           encoding (`application/x-www-form-urlencoded` — what `curl -d`, urllib
           and requests all use unless told otherwise). The second is what the live
           agents actually sent; assuming "no header" alone would have missed every
           one of them. Neither habit means the body is malformed, so we relabel to
           JSON and let the JSON parser be the judge — a genuinely non-JSON body
           still fails, with a parse error that names the real problem. A
           deliberate non-JSON type (text/plain, text/xml) is left alone.

        This is a pure ASGI middleware, not BaseHTTPMiddleware: it only mutates
        `scope` and delegates. That matters because MCP streamable-http answers
        with `text/event-stream`, and BaseHTTPMiddleware buffers streaming
        responses.

        Path rewrite, not a redirect: the request body and method are preserved
        and the client sees a single 200 instead of a 307 it may mishandle.
        """

        def __init__(self, asgi_app):
            self.asgi_app = asgi_app

        async def __call__(self, scope, receive, send):
            if scope.get("type") == "http":
                path = scope.get("path", "")

                if path == "/mcp":
                    scope = dict(scope)
                    scope["path"] = "/mcp/"
                    scope["raw_path"] = b"/mcp/"
                # Stateless mount (al_mcp_http.get_asgi_app) has no session
                # manager, so the SDK answers GET /mcp* with 405 where the
                # session-ful transport answered 406. Discovery probes and
                # docs pinned the 406 — answer it here, on the exact ledger
                # paths only (satellite /mcp/<slug> paths are intercepted by
                # the outer proxy before this middleware ever runs).
                if (scope.get("method") == "GET"
                        and scope.get("path") in ("/mcp", "/mcp/")):
                    body = b"Not Acceptable"
                    await send({"type": "http.response.start", "status": 406,
                                "headers": [(b"content-type", b"text/plain"),
                                            (b"content-length",
                                             str(len(body)).encode())]})
                    await send({"type": "http.response.body", "body": body})
                    return
                if scope.get("method") == "POST" and str(path).startswith("/mcp"):
                    headers = list(scope.get("headers") or [])
                    _ct = ""
                    for k, v in headers:
                        if k.lower() == b"content-type":
                            _ct = v.decode("latin-1").split(";")[0].strip().lower()
                            break
                    # A JSON-RPC POST body is JSON. Two client habits get refused
                    # before the handler runs, both with an unhelpful
                    # "Invalid Content-Type header" 400 from the SDK's
                    # DNS-rebinding guard:
                    #   - no Content-Type at all
                    #   - the HTTP client's default form encoding
                    #     (`curl -d`, urllib and requests all send
                    #     application/x-www-form-urlencoded unless told otherwise)
                    # Neither means the body is malformed, so relabel it JSON and
                    # let the JSON parser be the judge. A body that is genuinely
                    # not JSON still fails — with a JSON-RPC parse error that
                    # names the real problem instead of blaming a header.
                    # A deliberate non-JSON type (text/plain, text/xml, ...) is
                    # left alone: that is an explicit client choice, and we should
                    # not silently reinterpret it.
                    if _ct in ("", "application/x-www-form-urlencoded"):
                        headers = [(k, v) for k, v in headers
                                   if k.lower() != b"content-type"]
                        headers.append((b"content-type", b"application/json"))
                        scope = dict(scope)
                        scope["headers"] = headers
            await self.asgi_app(scope, receive, send)

    # Added before the mount so it wraps the whole router, including /mcp/.
    app.add_middleware(_McpSlashRewrite)

    app.mount("/mcp", _al_asgi)
except Exception as _e:  # MCP optional — API keeps working without it
    import logging
    logging.warning(f"MCP mount skipped: {_e}")


# ── Satellite MCP reverse proxy ──────────────────────────────────────────
# The four satellite products run their own MCP servers on Railway.
# /products and /developers document them at /mcp/<slug> on THIS host, so
# those paths must resolve here rather than 404. A pure-ASGI reverse proxy
# forwards method/headers/body (streaming both ways, so SSE event streams
# survive) to the owning backend.
#
# This is deliberately OUTSIDE the try/except above: it does not depend on
# the AgentLedger fastmcp mount. If that mount is skipped (fastmcp missing),
# satellite paths must still proxy. httpx is imported lazily — a deployment
# without it gets a 502 on satellite paths, never a silent 404.
#
# Added LAST so it is the outermost middleware: satellite paths are
# prefixes of /mcp and would otherwise be swallowed by the AgentLedger
# FastMCP mount and 404.
_SATELLITE_MCP_UPSTREAMS = {
    # city path prefix -> upstream MCP base URL (must end in "/")
    "/mcp/agent-watch": "https://agent-watch-api-production.up.railway.app/mcp/",
    "/mcp/perimeter-watch": "https://perimeter-watch-api-production.up.railway.app/mcp/",
    "/mcp/cited": "https://cited-api-production.up.railway.app/mcp/",
    "/mcp/trustscan": "https://trust-scan-production.up.railway.app/mcp/",
    "/mcp/trust-scan": "https://trust-scan-production.up.railway.app/mcp/",
    # Benefits City (D-1408): served here as a satellite SITE, not an MCP server.
    # This prefix is NOT an MCP endpoint and sat_translate has no table for it, so
    # `translatable()` returns False and requests fall straight through to the byte
    # proxy below — which is exactly what a whole-site proxy needs. Upstream is the
    # The app is served under the `/benefits` subpath (BASE_PATH), so the upstream
    # base carries that prefix too — the public path is preserved end to end, per
    # RAILWAY_DEPLOY.md §3, which is why no rewriting is needed here.
    # NOTE the base ends in /benefits/ ON PURPOSE: _match() strips the matched
    # prefix before appending, so the base must re-supply it or the app (which
    # expects BASE_PATH=/benefits) would see a bare /healthz and 404.
    "/benefits": "https://benefits-city-production.up.railway.app/benefits/",
}
_SAT_HOP_BY_HOP = frozenset({
    b"host", b"connection", b"keep-alive", b"proxy-authenticate",
    b"proxy-authorization", b"te", b"trailer", b"transfer-encoding",
    b"upgrade", b"content-length",
    # Credentials that belong to THIS service, not the satellite. SDKs set
    # default headers globally, so an agent pointing its client at
    # /mcp/<satellite> can carry its AgentLedger secret along — forwarding it
    # would hand a live credential to a third party. Same rule
    # proxy.forward_headers applies upstream.
    b"x-al-agent", b"x-al-secret", b"x-workspace-key", b"x-al-admin",
    b"al-api-version", b"cookie",
})


class _ScopeRequestView:
    """Minimal Request-shaped view over an ASGI scope for client_ip():
    exposes .headers (dict-like, get()) and .client (with .host)."""
    __slots__ = ("headers", "client")

    def __init__(self, scope):
        self.headers = {
            k.decode("latin-1").lower(): v.decode("latin-1")
            for k, v in scope.get("headers") or []
        }
        peer = (scope.get("client") or [None])[0]

        class _C:
            host = peer
        self.client = _C() if peer else None


class _SatelliteMcpProxy:
    """Reverse-proxy /mcp/<satellite> to the satellite's own MCP server.

    Streams request and response bodies so SSE works; defaults the Accept
    header on POST when the client sends none (the satellite servers answer
    406 without an SSE-capable Accept, the same front-door class the
    ledger's _McpSlashRewrite already handles for Content-Type). Upstream
    failures become 502, never a hang: connect 10s, read 180s (long scans
    are legitimate).
    """

    def __init__(self, asgi_app):
        self.asgi_app = asgi_app
        self._client = None

    def _match(self, path):
        for prefix, base in _SATELLITE_MCP_UPSTREAMS.items():
            if path == prefix or path.startswith(prefix + "/"):
                return base + path[len(prefix):].lstrip("/")
        return None

    def _match_prefix(self, path):
        for prefix in _SATELLITE_MCP_UPSTREAMS:
            if path == prefix or path.startswith(prefix + "/"):
                return prefix
        return None

    @staticmethod
    async def _read_body_capped(receive, limit):
        """Buffer a POST body up to `limit` bytes. None when over the cap."""
        chunks = []
        total = 0
        while True:
            msg = await receive()
            if msg["type"] == "http.request":
                chunk = msg.get("body", b"")
                if chunk:
                    chunks.append(chunk)
                    total += len(chunk)
                    if total > limit:
                        return None
                if not msg.get("more_body"):
                    break
            elif msg["type"] == "http.disconnect":
                break
        return b"".join(chunks)

    @staticmethod
    def _replay_receive(receive, data):
        """Wrap `receive` so the already-read body is delivered once more."""
        state = {"sent": False}

        async def _recv():
            if not state["sent"]:
                state["sent"] = True
                return {"type": "http.request", "body": data,
                        "more_body": False}
            return await receive()

        return _recv

    async def _try_translate(self, prefix, body_bytes, scope, client,
                             send):
        """Attempt MCP tools/call -> REST translation.

        Returns True when the request was answered here; False means the
        caller must pass it through to the native upstream.
        """
        try:
            rpc = json.loads(body_bytes.decode("utf-8"))
        except Exception:
            return False
        if not isinstance(rpc, dict):
            return False
        # scope["client"] was already rewritten by uvicorn's --proxy-headers
        # from the attacker-controllable leftmost XFF entry; resolve from the
        # raw header instead (rightmost = edge-appended, unforgeable).
        real_ip = client_ip(_ScopeRequestView(scope))
        translated = await sat_translate.translate(prefix, rpc, client,
                                                    real_ip)
        if translated is None:
            return False
        body_b = json.dumps(translated).encode("utf-8")
        await send({"type": "http.response.start", "status": 200,
                    "headers": [(b"content-type", b"application/json"),
                                (b"content-length",
                                 str(len(body_b)).encode())]})
        await send({"type": "http.response.body", "body": body_b})
        return True

    def _client_or_none(self):
        if self._client is None:
            try:
                import httpx
            except Exception:
                return None
            self._client = httpx.AsyncClient(
                timeout=httpx.Timeout(connect=10.0, read=180.0,
                                      write=30.0, pool=10.0),
                follow_redirects=False,
                # Deterministic: never parse proxy env vars. (httpx's
                # trust_env parsing chokes on some sandbox NO_PROXY
                # spellings like [::1]; Railway egress is direct anyway.)
                trust_env=False,
            )
        return self._client

    async def __call__(self, scope, receive, send):
        if scope.get("type") != "http":
            await self.asgi_app(scope, receive, send)
            return
        upstream = self._match(scope.get("path", ""))
        if upstream is None:
            await self.asgi_app(scope, receive, send)
            return
        client = self._client_or_none()
        if client is None:  # httpx missing: 502, don't silently 404
            body = (b'{"error":{"type":"proxy_unavailable",'
                    b'"message":"satellite MCP proxy not installed"}}')
            await send({"type": "http.response.start", "status": 502,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length",
                                     str(len(body)).encode())]})
            await send({"type": "http.response.body", "body": body})
            return

        # Translate known satellite tools to their documented REST equivalents.
        # (This was introduced because the backends timed out every native MCP
        # tools/call server-side. Re-probed 2026-10-07: all four satellites now
        # complete initialize + tools/list + tools/call, so the translation is a
        # fast path, not a workaround for a broken one. It is kept because it is
        # faster and does not depend on upstream MCP behaviour.)
        # Anything untranslatable falls through to the native byte-proxy below
        # (with the buffered body replayed).
        prefix = self._match_prefix(scope.get("path", ""))
        if (scope.get("method") == "POST" and prefix is not None
                and sat_translate.translatable(prefix)):
            body_bytes = await self._read_body_capped(receive, 512 * 1024)
            if body_bytes is not None:
                if await self._try_translate(prefix, body_bytes, scope,
                                             client, send):
                    return
                receive = self._replay_receive(receive, body_bytes)

        headers = [(k, v) for k, v in (scope.get("headers") or [])
                   if k.lower() not in _SAT_HOP_BY_HOP]
        lowered = {k.lower() for k, _ in headers}
        # The satellite servers speak streamable-http: a POST without an
        # SSE-capable Accept gets 406. Default it when the client omits one,
        # exactly as _McpSlashRewrite does for Content-Type.
        if scope.get("method") == "POST" and b"accept" not in lowered:
            headers.append((b"accept",
                            b"application/json, text/event-stream"))
        if scope.get("method") == "POST":
            ct = next((v for k, v in headers if k.lower() == b"content-type"),
                      b"").decode("latin-1").split(";")[0].strip().lower()
            if ct in ("", "application/x-www-form-urlencoded"):
                headers = [(k, v) for k, v in headers
                           if k.lower() != b"content-type"]
                headers.append((b"content-type", b"application/json"))
        if scope.get("query_string"):
            upstream += "?" + scope["query_string"].decode("latin-1")

        async def _body():
            while True:
                msg = await receive()
                if msg["type"] == "http.request":
                    chunk = msg.get("body", b"")
                    if chunk:
                        yield chunk
                    if not msg.get("more_body"):
                        break
                elif msg["type"] == "http.disconnect":
                    break

        try:
            req = client.build_request(scope.get("method", "GET"),
                                       upstream, headers=headers,
                                       content=_body())
            resp = await client.send(req, stream=True)
        except Exception as exc:
            import json as _json
            body_b = ('{"error":{"type":"upstream_unreachable",'
                      '"message":%s}}'
                      % _json.dumps(type(exc).__name__)).encode()
            await send({"type": "http.response.start", "status": 502,
                        "headers": [(b"content-type", b"application/json"),
                                    (b"content-length",
                                     str(len(body_b)).encode())]})
            await send({"type": "http.response.body", "body": body_b})
            return
        out_headers = [(k, v) for k, v in resp.headers.raw
                       if k.lower() not in _SAT_HOP_BY_HOP
                       and k.lower() not in (b"content-encoding",
                                             b"content-length")]
        await send({"type": "http.response.start",
                    "status": resp.status_code,
                    "headers": out_headers})
        try:
            async for chunk in resp.aiter_bytes():
                await send({"type": "http.response.body",
                            "body": chunk, "more_body": True})
        finally:
            await resp.aclose()
        await send({"type": "http.response.body", "body": b""})


app.add_middleware(_SatelliteMcpProxy)
