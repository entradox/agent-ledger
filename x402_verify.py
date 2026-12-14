#!/usr/bin/env python3
"""x402 payment verification + settlement, via the real x402 Python SDK.

Replaces the earlier hand-rolled `urllib` POST to an unconfirmed facilitator
schema. This module wraps `x402.http.x402HTTPResourceServerSync` — the same
pattern Agent Watch uses on `/v1/probe/x402`, which has completed a real live
settlement — and adapts it to AgentLedger's need: verify + settle an incoming
payment and hand the route back `(verified, payer_wallet, tx_hash)` plus the
settlement detail the route already validates (recipient/amount/asset).

Configuration (all env, all optional — an unconfigured service degrades to
"x402 unavailable" rather than failing to start):

    X402_PAY_TO           receiving wallet address. NO DEFAULT — AgentLedger
                          must be given its own address; defaulting this would
                          route real funds to another product's treasury.
    X402_FACILITATOR_URL  explicit facilitator URL. When set it WINS over the
                          CDP credentials below — an operator overriding the
                          URL should not be silently ignored.
    CDP_API_KEY_ID        Coinbase CDP key id. When both this and the secret are
    CDP_API_KEY_SECRET    set, the CDP Facilitator is used instead of the free
                          public one. Required for mainnet: the public
                          facilitator at https://x402.org/facilitator serves
                          TESTNETS ONLY (verified 2026-09-15 — it advertises
                          base-sepolia/eip155:84532, solana-devnet, aptos:2,
                          hedera:testnet, stellar:testnet, xrpl:1, algorand:
                          testnet, and no Base mainnet). So the CDP Facilitator
                          is not an optimisation for mainnet, it is the only
                          supported path.
    X402_NETWORK          default eip155:84532 (Base Sepolia testnet).
                          eip155:8453 = Base mainnet (needs CDP creds).
    X402_MINT_PRICE       default $0.10 — price to mint a workspace.
    X402_RESOURCE_PRICE   default $0.10 — price per call on the three
                          per-call payable resources below. Both prices are
                          the SAME number on purpose: "our price" is one
                          number, so a page cannot quote one while the till
                          charges the other.

Import never raises: any failure (SDK missing, bad config, unreachable
facilitator at init) sets X402_ENABLED = False and `verify_payment` raises
X402Unavailable, which the route turns into a 503.
"""
import logging
import os

ROUTE_KEY = "POST /v1/billing/x402"

X402_PAY_TO = os.environ.get("X402_PAY_TO", "")
X402_FACILITATOR_URL = os.environ.get("X402_FACILITATOR_URL", "")
CDP_API_KEY_ID = os.environ.get("CDP_API_KEY_ID", "")
CDP_API_KEY_SECRET = os.environ.get("CDP_API_KEY_SECRET", "")
X402_NETWORK = os.environ.get("X402_NETWORK", "eip155:84532")
X402_MINT_PRICE = os.environ.get("X402_MINT_PRICE", "$0.10")


def x402_mint_price_atomic(decimals: int = 6) -> int:
    """The configured mint price in atomic units.

    Single source of truth: every discovery document, the x402 till, and
    the MPP offer all derive from X402_MINT_PRICE rather than carrying their
    own literal. X402_MINT_PRICE is a dollar-prefixed string; this strips the
    "$" and converts to base units (1e6 for USDC 6 decimals by default).
    """
    raw = str(X402_MINT_PRICE).lstrip("$")
    try:
        return int(round(float(raw) * (10 ** decimals)))
    except (TypeError, ValueError):
        raise ValueError(f"X402_MINT_PRICE={X402_MINT_PRICE!r} is not a valid price")

# What a settled x402 payment actually buys (D-1270): a time-boxed Pro pass —
# unlimited agents on the resolved workspace — rather than the free-tier-
# equivalent workspace it used to mint. Lives here, next to X402_MINT_PRICE,
# so every module that talks about the x402 offer (the billing route, the
# cap-exceeded quote) reads one number instead of each hardcoding its own.
X402_PRO_PASS_SECONDS = int(os.environ.get("X402_PRO_PASS_SECONDS", 24 * 3600))

# What the pass GRANTS (principal-owned pricing knob). Values:
#   "unlimited"  (default, current behaviour) — unlimited agents for the pass
#   "starter"    — the Starter cap (workspace_engine.STARTER_AGENT_CAP, 10 agents)
# The pass is RENEWABLE — a wallet may buy as many 24h windows as it pays for
# (blueprint v2, 2026-10-11: x402 is the only paid path on the domain, so
# repeat purchase must work). This knob only decides how generous each
# purchase is. Any other value logs a warning and falls back to "unlimited"
# so a typo can never silently change what a paying customer receives.
X402_TRIAL_GRANT = os.environ.get("X402_TRIAL_GRANT", "unlimited").strip().lower()
if X402_TRIAL_GRANT not in ("unlimited", "starter"):
    logging.warning(f"X402_TRIAL_GRANT={X402_TRIAL_GRANT!r} is not 'unlimited' or "
                    "'starter'; using 'unlimited'")
    X402_TRIAL_GRANT = "unlimited"

# The paid path an existing workspace holder is pointed at. Since blueprint v2
# (2026-10-11) x402 is the ONLY paid path on the domain — the human Stripe
# checkout is removed, so "pay again" and "pay the first time" are the same
# endpoint. A repeat settlement resolves to the wallet's existing workspace
# and resets the pass window (routes_billing.x402_billing).
X402_PAID_PATH = "/v1/billing/x402"

# ── Per-call payable resources (D-1641) ──────────────────────────────────────
# The traffic that actually pays here is the x402/agent-commerce fleet — it
# finds payable routes via /.well-known/x402 + llms.txt and pays PER CALL for a
# resource, not for a workspace mint. These routes sell the satellites'
# per-call work at the city layer.
#
# The price moved 10× (D-1676, 2026-10-15, principal directive). The one-cent
# toll from the first live week bought no demand signal: the only payer ever
# measured is an external x402 indexer/bot sweeping cheap endpoints, so repeat
# paid calls at one cent measured the sweep, not a willingness to pay. There is
# no outside customer to lose, and the price is the cheapest knob to move — a
# 10× raise re-prices the sweep without touching the free tier, the pass
# duration, or the idempotency rules.
X402_RESOURCE_PRICE = os.environ.get("X402_RESOURCE_PRICE", "$0.10")

RESOURCE_ROUTES: dict = {
    "POST /api/x402/agent-watch/probe": {
        "price": X402_RESOURCE_PRICE,
        "description": "Probe an MCP/agent endpoint: liveness, latency, tool "
                       "count, auth metadata, price-challenge detection. Real "
                       "MCP initialize handshake, not a ping.",
        "service_name": "Agent Watch",
        "tags": ["mcp", "monitoring", "liveness", "agent-economy"],
        "bazaar_in": {"type": "http", "method": "POST", "bodyType": "json",
                      "body": {"url": "https://example.com/mcp"}},
        "bazaar_out": {"type": "json", "example": {
            "ok": True,
            "result": {"alive": True, "tool_count": 8, "latency_p50_ms": 120}}},
    },
    "GET /api/x402/agent-watch/census": {
        "price": X402_RESOURCE_PRICE,
        "description": "Agent-economy census of known MCP/agent endpoints: the "
                       "current totals plus the history the free census cannot "
                       "give — endpoints added since the previous snapshot, "
                       "endpoints that went dead or left the registry, the named "
                       "dead list, and when each endpoint was last seen.",
        "service_name": "Agent Watch",
        "tags": ["mcp", "census", "agent-economy", "data"],
        "bazaar_in": {"type": "http", "method": "GET"},
        "bazaar_out": {"type": "json", "example": {
            "ok": True,
            "census": {"total": 0, "alive": 0, "dead": 0,
                       "unknown": 0, "pct_alive": 0},
            "added": [{"url": "https://example.com/mcp",
                       "first_seen": "2026-11-10T18:00:00Z"}],
            "died": [{"url": "https://gone.example/mcp", "reason": "gone",
                      "last_seen": "2026-11-09T18:00:00Z"}],
            "last_seen": {"https://example.com/mcp": {
                "at": "2026-11-10T18:00:00Z", "state": "not_dead"}}}},
    },
    "POST /api/x402/trustscan/npm": {
        "price": X402_RESOURCE_PRICE,
        "description": "Trust check an npm package before an agent installs "
                       "it: typosquat screen, deprecation, package age, "
                       "maintainers, weekly downloads, source link.",
        "service_name": "TrustScan",
        "tags": ["security", "npm", "supply-chain", "agent-economy"],
        "bazaar_in": {"type": "http", "method": "POST", "bodyType": "json",
                      "body": {"package": "express"}},
        "bazaar_out": {"type": "json", "example": {
            "ok": True, "found": True, "package": "express",
            "summary": "established package"}},
    },
    "POST /api/x402/jyotish/certify": {
        "price": X402_RESOURCE_PRICE,
        "description": "Formally certify a Vedic birth chart with the compiled "
                       "Lean 4.24.0 JyotisaLean kernel: True Chitra Paksha "
                       "positions, SAV=337 conservation check, active yogas, "
                       "and cancelled doshas.",
        "service_name": "JyotisaLean",
        "tags": ["jyotish", "vedic-astrology", "lean4", "verification",
                 "agent-economy"],
        "bazaar_in": {"type": "http", "method": "POST", "bodyType": "json",
                      "body": {"dob": "1990-08-15", "tob": "06:30",
                               "lat": 28.6139, "lng": 77.2090,
                               "tz": "Asia/Kolkata"}},
        "bazaar_out": {"type": "json", "example": {
            "ok": True, "lean_verified": True, "sav_total": 337,
            "active_rules_count": 12, "cancelled_rules": []}},
    },
    "POST /api/x402/jyotish/ask": {
        "price": X402_RESOURCE_PRICE,
        "description": "Answer a Vedic astrology question grounded in a "
                       "verified birth chart with classical BPHS/Phaladeepika "
                       "corpus citation verification.",
        "service_name": "JyotisaLean",
        "tags": ["jyotish", "vedic-astrology", "lean4", "citations",
                 "agent-economy"],
        "bazaar_in": {"type": "http", "method": "POST", "bodyType": "json",
                      "body": {
                          "question": "What does my current dasha indicate for career?",
                          "birth_data": {"dob": "1990-08-15", "tob": "06:30",
                                         "lat": 28.6139, "lng": 77.2090,
                                         "tz": "Asia/Kolkata"},
                          "lang": "en"}},
        "bazaar_out": {"type": "json", "example": {
            "ok": True, "answer": "...", "citation_status": "VERIFIED",
            "citation_resolved": 2, "citation_total": 2}},
    },
}


def x402_resource_price_atomic(decimals: int = 6) -> int:
    """The configured per-call resource price in atomic units."""
    raw = str(X402_RESOURCE_PRICE).lstrip("$")
    try:
        return int(round(float(raw) * (10 ** decimals)))
    except (TypeError, ValueError):
        raise ValueError(
            f"X402_RESOURCE_PRICE={X402_RESOURCE_PRICE!r} is not a valid price")


def x402_pass_tier() -> str:
    """The workspace tier the pass is granted as ("pro" = unlimited)."""
    return "starter" if X402_TRIAL_GRANT == "starter" else "pro"


def x402_pass_agent_limit() -> str:
    """The agent allowance the pass sells, in words — the single source every
    offer surface renders from, so a starter-configured deployment can never
    advertise "unlimited" while granting 10."""
    if x402_pass_tier() == "starter":
        import workspace_engine
        return f"up to {workspace_engine.STARTER_AGENT_CAP} agents"
    return "unlimited agents"


# Resolved facilitator: explicit URL wins, else CDP, else the free public one.
FACILITATOR_URL_RESOLVED = (X402_FACILITATOR_URL
                            or ("https://api.cdp.coinbase.com/platform/v2/x402"
                                if (CDP_API_KEY_ID and CDP_API_KEY_SECRET)
                                else "https://x402.org/facilitator"))
FACILITATOR_MODE = ("explicit-url" if X402_FACILITATOR_URL
                    else ("cdp" if (CDP_API_KEY_ID and CDP_API_KEY_SECRET)
                          else "public-testnet"))

# Mainnet identifiers, so a misconfiguration is caught at import rather than at
# the first real payment. The public facilitator cannot settle these.
_MAINNET_NETWORKS = {"eip155:8453", "solana:5eykt4UsFv8P8NJdTREpY1vzqKqZKvdp"}

# Canonical USDC contracts per network, so every module that needs the asset
# (discovery docs, MPP offer) reads one table instead of hardcoding its own.
X402_USDC_BY_NETWORK = {
    "eip155:84532": "0x036CbD53842c5426634e7929541eC2318f3dCF7e",  # Base Sepolia
    "eip155:8453": "0x833589fCD6eDb6E08f4c7C32D4f71b54bdA02913",   # Base mainnet
}

X402_ENABLED = False
X402_DISABLED_REASON = "not initialized"
resource_server = None
HTTPRequestContext = None

# Bazaar discovery declaration (x402 spec, specs/extensions/bazaar.md).
# The facilitator catalogs a resource ONLY when the settled PaymentPayload
# carries this extension — a plain settle indexes nothing. Module-level so
# tests can validate the shape against the SDK's own parser without building
# the resource server (which needs facilitator credentials).
_BAZAAR_DISCOVERY = {
    "info": {
        "input": {
            "type": "http",
            "method": "POST",
            "bodyType": "json",
            "body": {},
        },
        "output": {
            "type": "json",
            "example": {
                "workspace_id": "ws_example",
                "workspace_key": "wk_shown_once",
                "plan": "starter",
            },
        },
    },
    "schema": {
        "$schema": "https://json-schema.org/draft/2020-12/schema",
        "type": "object",
        "properties": {
            "input": {"type": "object"},
            "output": {"type": "object"},
        },
        "required": ["input"],
    },
}


class X402Unavailable(RuntimeError):
    """x402 is not configured/initialized on this service."""


def _init():
    """Build the resource server once at import. Never raises."""
    global X402_ENABLED, X402_DISABLED_REASON, resource_server, HTTPRequestContext
    try:
        if not X402_PAY_TO:
            raise RuntimeError("X402_PAY_TO not configured (no receiving address)")
        # Refuse a mainnet/mode mismatch instead of advertising a network no
        # configured facilitator can settle. Without this, X402_NETWORK=8453
        # plus no CDP creds would publish a mainnet 402 that can never complete —
        # a config error that only shows up as a failed real payment.
        if X402_NETWORK in _MAINNET_NETWORKS and FACILITATOR_MODE == "public-testnet":
            raise RuntimeError(
                f"X402_NETWORK={X402_NETWORK} is mainnet but no CDP credentials "
                "are set (CDP_API_KEY_ID/CDP_API_KEY_SECRET); the public "
                "facilitator serves testnets only, so this payment could never "
                "settle")
        from x402.http import (x402HTTPResourceServerSync, RouteConfig,
                               PaymentOption, HTTPFacilitatorClientSync,
                               FacilitatorConfig,
                               HTTPRequestContext as _HTTPRequestContext)
        from x402.server import x402ResourceServerSync
        from x402.mechanisms.evm.exact import ExactEvmServerScheme

        # CDP mode: build the authenticated client. create_facilitator_config()
        # returns a FacilitatorConfig, and it authenticates verify/settle
        # against the CDP Facilitator — it does not create a receiving wallet,
        # so X402_PAY_TO is still required and still ours.
        if FACILITATOR_MODE == "cdp":
            try:
                from cdp.x402 import create_facilitator_config
            except ImportError as exc:
                raise RuntimeError(
                    "CDP credentials are set but the cdp-sdk package is not "
                    "installed (pip install cdp-sdk)") from exc
            facilitator_cfg = create_facilitator_config(
                api_key_id=CDP_API_KEY_ID, api_key_secret=CDP_API_KEY_SECRET)
        else:
            facilitator_cfg = FacilitatorConfig(url=FACILITATOR_URL_RESOLVED)

        facilitator = HTTPFacilitatorClientSync(facilitator_cfg)
        core = x402ResourceServerSync(facilitator_clients=[facilitator])
        core.register(X402_NETWORK, ExactEvmServerScheme())
        # Bazaar discovery extension: the CDP facilitator catalogs a resource
        # only when the settled PaymentPayload carries the bazaar declaration —
        # plain settlements never reach the index (confirmed live 2026-10-04:
        # 4 settlements, discovery/search still 0 hits). Declaring it here puts
        # the extension in the 402's `extensions` block; clients echo it back
        # in the payload and the facilitator extracts it at settle.
        try:
            from x402.extensions.bazaar import bazaar_resource_server_extension
            core.register_extension(bazaar_resource_server_extension)
        except Exception:
            pass  # discovery metadata must never disable the pay route
        bazaar_ext = dict(_BAZAAR_DISCOVERY)
        routes = {
            ROUTE_KEY: RouteConfig(
                accepts=PaymentOption(
                    scheme="exact",
                    pay_to=X402_PAY_TO,
                    price=X402_MINT_PRICE,
                    # The resource server uses the literal string for display.
                    # We register it exactly as configured so the 402 envelope
                    # stays human-readable; amount enforcement is done by the
                    # atomic price helper below.
                    network=X402_NETWORK,
                    max_timeout_seconds=60,
                ),
                description="Claim an AgentLedger workspace. Pays once; returns "
                            "a workspace_id and a workspace_key (shown once) "
                            "bound to the paying wallet.",
                service_name="AgentLedger",
                tags=["agent-economy", "ledger", "billing", "workspace"],
                extensions={"bazaar": bazaar_ext},
            ),
        }
        # Per-call payable resources (D-1641): same pay_to/network/facilitator
        # as the mint, per-route price + bazaar input/output so discovery
        # indexes each resource with its real shape.
        for res_key, spec in RESOURCE_ROUTES.items():
            routes[res_key] = RouteConfig(
                accepts=PaymentOption(
                    scheme="exact",
                    pay_to=X402_PAY_TO,
                    price=spec["price"],
                    network=X402_NETWORK,
                    max_timeout_seconds=60,
                ),
                description=spec["description"],
                service_name=spec["service_name"],
                tags=spec["tags"],
                extensions={"bazaar": {
                    "info": {"input": spec["bazaar_in"],
                             "output": spec["bazaar_out"]},
                    "schema": dict(_BAZAAR_DISCOVERY["schema"]),
                }},
            )
        server = x402HTTPResourceServerSync(core, routes)
        init_res = core.initialize()
        if hasattr(init_res, "result") and init_res.result is False:
            raise RuntimeError("x402 core initialization failed")
        resource_server = server
        HTTPRequestContext = _HTTPRequestContext
        X402_ENABLED = True
        X402_DISABLED_REASON = ""
    except Exception as e:  # noqa: BLE001 — import must never break the app

        X402_ENABLED = False
        X402_DISABLED_REASON = str(e)[:200]
        logging.warning(f"x402 billing route disabled: {X402_DISABLED_REASON}")


_init()


class _FastAPIAdapter:
    """Framework adapter for the x402 SDK's HTTP protocol interface."""

    def __init__(self, request):
        self._r = request

    def get_header(self, name):
        return self._r.headers.get(name)

    def get_method(self):
        return self._r.method

    def get_path(self):
        return self._r.url.path

    def get_url(self):
        return str(self._r.url)

    def get_accept_header(self):
        return self._r.headers.get("accept", "application/json")

    def get_user_agent(self):
        return self._r.headers.get("user-agent", "")

    def get_query_params(self):
        return dict(self._r.query_params)

    def get_query_param(self, name):
        return self._r.query_params.get(name)

    def get_body(self):
        # The mint route takes no body — the payment IS the request.
        return ""


def _instructions_to_dict(resp):
    """HTTPResponseInstructions -> plain dict the route can return verbatim."""
    if resp is None:
        return None
    return {
        "status": resp.status,
        "headers": dict(resp.headers or {}),
        "body": resp.body if resp.body is not None else {},
    }


class SettlementOutcomeUnknown(Exception):
    """The settlement call was made, then failed in an unclassifiable way.

    Raised ONLY from around `process_settlement` — i.e. after the payment has
    been handed to the facilitator, where USDC may already have moved on-chain.
    Callers must NOT answer a retryable "pay me again" (that invites a double
    charge) and must NOT mint without a confirmed settlement. They return a
    non-retryable typed error instead.

    Why this lives here: only this module knows which line separates
    "verification refused" (definitively unpaid, safe to retry) from
    "settlement attempted" (ambiguous, never safe to invite a retry). Deriving
    that from a flag elsewhere would be a guess; deriving it here is exact.
    """

    def __init__(self, cause: BaseException, reference: str | None = None):
        self.cause = cause
        # The settlement reference (tx hash) when one is known. It normally is
        # not: this is raised when settlement failed mid-flight, before a hash
        # was returned. Kept as an explicit attribute so callers never have to
        # guess whether a reference exists.
        self.reference = reference
        super().__init__(
            f"settlement outcome unknown (reference={reference or 'unknown'}): "
            f"{cause}")


def _payer_from_payload(payment_payload) -> str | None:
    """The paying wallet, read from the signed payload — known BEFORE settlement.

    The settlement result only reveals the payer after the money has moved, which
    is too late to refuse. The EIP-3009 authorization (and Permit2's) carries the
    payer as `from`, covered by the signature the facilitator just verified.
    None when the shape is not one we recognise; the caller then lets settlement
    proceed (the route still honours and logs the purchase) rather than refusing
    a payment we cannot attribute.
    """
    inner = getattr(payment_payload, "payload", None)
    if not isinstance(inner, dict):
        return None
    for key in ("authorization", "permit2Authorization"):
        auth = inner.get(key)
        if isinstance(auth, dict):
            payer = auth.get("from") or auth.get("from_address")
            if isinstance(payer, str) and payer:
                return payer
    return None


def payer_from_payment_header(request) -> "str | None":
    """Decode the paying wallet from a signed payment header WITHOUT settling.

    The X-PAYMENT / PAYMENT-SIGNATURE header is base64url JSON whose payload
    carries the same authorization-from field _payer_from_payload reads after
    verification. Needed by the workspace-bind path (D-1647): a refused bind
    must happen before settlement, which means before verify_payment exists.
    Returns None when the header is missing or unreadable — never a refusal:
    an undecodable header belongs to the verifier's challenge path.
    """
    import base64
    import json as _json
    raw = (request.headers.get("payment-signature")
           or request.headers.get("x-payment"))
    if not raw:
        return None
    try:
        decoded = _json.loads(base64.urlsafe_b64decode(
            raw + "=" * (-len(raw) % 4)))   # tolerate stripped padding
    except Exception:
        return None
    inner = decoded.get("payload") if isinstance(decoded, dict) else None
    return _payer_from_payload(type("P", (), {"payload": inner})())


def verify_payment(request, route_key: str = ROUTE_KEY) -> dict:
    """Verify + settle the x402 payment carried on `request`.

    Takes the full FastAPI/Starlette Request (not just the X-PAYMENT header
    string) because the SDK needs method/path/URL/headers to build the
    payment requirements it advertises in a 402.

    `route_key` selects which registered RouteConfig prices the call — the mint
    route by default, a RESOURCE_ROUTES key for the per-call paid resources
    (D-1641). The ONE-TRIAL-PER-WALLET check only applies to the mint route:
    a paid resource must be re-payable, that repeat call IS the demand signal.

    Returns a dict with the contract the route already consumes:

        verified      bool
        payer_wallet  payer address, or None
        tx_hash       settlement transaction hash, or None
        recipient     the pay_to the payment was actually made against
        amount/asset/network  settlement detail
        settlement_headers    PAYMENT-RESPONSE headers to echo to the client
        unpaid_response       set when the SDK produced its own response
                              (the 402 with paymentRequirements, or a
                              settlement-failure response). The route must
                              forward it verbatim, headers included — that
                              402 envelope is how discovery clients learn
                              the price and the payment requirements.

    Raises X402Unavailable when x402 is not configured on this service.
    """
    if not X402_ENABLED or resource_server is None:
        raise X402Unavailable(X402_DISABLED_REASON or "x402 not configured")

    ctx = HTTPRequestContext(
        adapter=_FastAPIAdapter(request),
        path=request.url.path,
        method=request.method,
        # x402 has two live header conventions in the wild: v2 clients send
        # PAYMENT-SIGNATURE, v1 clients send X-PAYMENT. The SDK's own reference
        # FastAPI middleware checks both (payment-signature first) — mirrored
        # here since AgentLedger builds its own HTTPRequestContext by hand
        # instead of using that middleware. Missing this meant every v2 client
        # (the current, higher-adoption generation) signed and sent a valid
        # payment that this route silently never looked for.
        payment_header=(request.headers.get("payment-signature")
                        or request.headers.get("x-payment")),
        route_pattern=route_key,
    )
    outcome = resource_server.process_http_request(ctx)
    if outcome.response is not None:
        # No payment, invalid payment, or a verification error: the SDK's own
        # response (402 + PAYMENT-REQUIRED header) is the correct answer.
        return {"verified": False, "payer_wallet": None, "tx_hash": None,
                "unpaid_response": _instructions_to_dict(outcome.response)}

    if outcome.payment_payload is None or outcome.payment_requirements is None:
        # "no-payment-required" (route somehow unpriced) — there is no
        # settlement, so no payer and no tx_hash to bind a workspace to.
        # Refuse rather than call process_settlement with None.
        return {"verified": False, "payer_wallet": None, "tx_hash": None,
                "error": "no payment was required for this route — refusing "
                         "to mint without a settlement"}

    # ── SETTLEMENT BOUNDARY ──────────────────────────────────────────────────
    # Everything above is verification: a refusal there is definitively
    # "unpaid" and safe to answer with a retryable 402. Past this call the
    # facilitator may already have broadcast a USDC transfer, so a failure is
    # AMBIGUOUS and must never be reported as a plain "not paid".
    # A returned settle.success == False is a definitive refusal (the SDK
    # obtained an answer and it was no); only a RAISE is ambiguous.
    try:
        settle = resource_server.process_settlement(
            outcome.payment_payload, outcome.payment_requirements, ctx)
    except Exception as exc:  # noqa: BLE001 — classify, never mask
        raise SettlementOutcomeUnknown(exc) from exc
    if not settle.success:
        return {"verified": False, "payer_wallet": None, "tx_hash": None,
                "error": settle.error_reason,
                "unpaid_response": _instructions_to_dict(settle.response)}

    reqs = outcome.payment_requirements
    return {
        "verified": True,
        "payer_wallet": settle.payer,
        "tx_hash": settle.transaction,
        # pay_to on the requirements the payment was verified against is the
        # unambiguous "who was actually paid" field. The route still checks it
        # against X402_RECEIVING_ADDRESS when the operator has declared one.
        "recipient": getattr(reqs, "pay_to", None),
        "amount": getattr(reqs, "amount", None),
        "asset": getattr(reqs, "asset", None),
        "network": settle.network or getattr(reqs, "network", None),
        "settlement_headers": dict(settle.headers or {}),
    }
