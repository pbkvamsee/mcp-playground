"""Descope-protected FastMCP airline playground. All airline data is synthetic.

Auth is decided per tool (see TOOL_SCOPES): low-risk tools are public, the rest
each need one Descope scope. A tools/call without a token gets 401, and one whose
token lacks the scope gets 403 insufficient_scope, so the agent can step up.
Demo checkout links do not reserve seats, charge money or write bookings.
"""

import asyncio
import json
import logging
import os
import time
from datetime import date
from html import escape
from urllib.parse import urlencode

import httpx2
import jwt
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastmcp import FastMCP
from fastmcp.server.auth.providers.jwt import JWTVerifier
from fastmcp.server.dependencies import get_http_request

logging.basicConfig(level=logging.INFO)
logger = logging.getLogger("mcp-playground")

DESCOPE_PROJECT_ID = os.environ.get("DESCOPE_PROJECT_ID", "P3ML27ocPWZS6vulRanlFpjFkO20")
BASE_URL = os.environ.get("BASE_URL", "https://mcp-playground-production.up.railway.app").rstrip("/")
MCP_SERVER_URL = f"{BASE_URL}/mcp"
DESCOPE_ISSUER = f"https://api.descope.com/v1/apps/{DESCOPE_PROJECT_ID}"
DESCOPE_JWKS_URL = f"https://api.descope.com/{DESCOPE_PROJECT_ID}/.well-known/jwks.json"
RESOURCE_METADATA_URL = f"{BASE_URL}/.well-known/oauth-protected-resource/mcp"
PORT = int(os.environ.get("PORT", "8080"))

# The MCP acts as the MCP Governor: one confidential Descope client ("MCP Governor (playground)")
# used for token exchange (RFC 8693) to downstream APIs and for CIBA per-action approvals.
# Token exchange: Descope adds act.sub = this client.
DESCOPE_TOKEN_URL = f"https://api.descope.com/oauth2/v1/apps/{DESCOPE_PROJECT_ID}/token"
TRIPS_API_URL = f"{BASE_URL}/api/trips"  # Descope resource "United Trips API (demo)"
EXCHANGE_CLIENT_ID = os.environ.get("EXCHANGE_CLIENT_ID", "")
EXCHANGE_CLIENT_SECRET = os.environ.get("EXCHANGE_CLIENT_SECRET", "")
# CIBA (per-action approval) demo: the MCP asks Descope to get the member's approval for one checkout.
DESCOPE_BC_AUTHORIZE_URL = f"https://api.descope.com/oauth2/v1/apps/{DESCOPE_PROJECT_ID}/bc-authorize"
CIBA_CLIENT_ID = EXCHANGE_CLIENT_ID  # same Governor client
CIBA_CLIENT_SECRET = EXCHANGE_CLIENT_SECRET
CIBA_WAIT_SECONDS = int(os.environ.get("CIBA_WAIT_SECONDS", "45"))  # how long one tool call waits for approval
KNOWN_AGENTS = {  # display labels only; decisions use the client ID (azp)
    "https://claude.ai/oauth/mcp-oauth-client-metadata": "Claude",
    "https://claude.ai/oauth/claude-code-client-metadata": "Claude Code",
}
# Claims shown back to the user. Raw tokens are never returned or logged.
SHOWN_CLAIMS = ("sub", "loyalty_id", "azp", "client_id", "aud", "scope", "act", "iss", "iat", "exp")

AIRPORTS = {
    "ORD": {"name": "O'Hare International Airport", "city": "Chicago", "country": "United States"},
    "IST": {"name": "Istanbul Airport", "city": "Istanbul", "country": "Türkiye"},
    "MKE": {"name": "Milwaukee Mitchell International Airport", "city": "Milwaukee", "country": "United States"},
    "JFK": {"name": "John F. Kennedy International Airport", "city": "New York", "country": "United States"},
    "LHR": {"name": "Heathrow Airport", "city": "London", "country": "United Kingdom"},
    "HYD": {"name": "Rajiv Gandhi International Airport", "city": "Hyderabad", "country": "India"},
    "DXB": {"name": "Dubai International Airport", "city": "Dubai", "country": "United Arab Emirates"},
}

# Single consistent demo itinerary. None of these values is connected to an airline.
DEMO_FLIGHTS = [
    {"flight_number": "DEMO101", "departure_local": "09:00", "arrival_local": "16:30", "fare_usd": 850, "available_seats": 12},
    {"flight_number": "DEMO202", "departure_local": "14:30", "arrival_local": "22:00", "fare_usd": 920, "available_seats": 8},
]
DEMO_BOOKINGS = {
    "DEMO123": {
        "booking_reference": "DEMO123",
        "status": "CONFIRMED (SIMULATED)",
        "passenger": "Demo Traveler",
        "flight_number": "DEMO101",
        "origin": "ORD",
        "destination": "IST",
        "cabin": "Economy",
        "seat": "18A",
        "checked_bags": 1,
    }
}

# Per-tool auth. None = public (no sign-in). Every registered tool MUST be listed;
# startup fails otherwise, so a new tool can never become public by accident.
PUBLIC = None
TOOL_SCOPES = {
    "lookup_airport": PUBLIC,
    "get_baggage_allowance": PUBLIC,
    "get_flight_status": PUBLIC,
    "say_hello": PUBLIC,
    "search_flights": PUBLIC,
    "get_available_seats": "flights:read",
    "get_booking": "trips:read",
    "get_miles_balance": "mileageplus:read",
    # Checkout needs a signed-in user, then a per-action CIBA approval for booking:write
    # (no standing write access for the agent).
    "create_checkout_link": "flights:read",
}
TOOL_NAMES = list(TOOL_SCOPES)
SCOPES_SUPPORTED = sorted({scope for scope in TOOL_SCOPES.values() if scope})
SCOPE_DESCRIPTIONS = {
    "flights:read": "See seat availability on flights. Makes no changes.",
    "trips:read": "View your trips and bookings. Makes no changes.",
    "mileageplus:read": "View your MileagePlus miles balance. Makes no changes.",
    "booking:write": "Start a booking checkout for you to review and pay.",
}


def _airport(code: str) -> str:
    value = code.strip().upper()
    if len(value) != 3 or not value.isalpha():
        raise ValueError("Airport code must be three letters, e.g. ORD or IST")
    return value


def _date(value: str) -> str:
    try:
        return date.fromisoformat(value.strip()).isoformat()
    except ValueError as exc:
        raise ValueError("departure_date must be a valid YYYY-MM-DD date") from exc


def _flight(flight_number: str) -> dict:
    name = flight_number.strip().upper()
    for flight in DEMO_FLIGHTS:
        if flight["flight_number"] == name:
            return flight
    raise ValueError("Unknown demo flight. Try DEMO101 or DEMO202.")


# JWT validation only. Which scope is needed is decided per tool by ToolAuthMiddleware.
token_verifier = JWTVerifier(
    jwks_uri=DESCOPE_JWKS_URL,
    issuer=DESCOPE_ISSUER,
    audience=MCP_SERVER_URL,
)
mcp = FastMCP(name="Airline MCP Playground (Descope Protected)")


def hello(name: str) -> str:
    return f"Hello {name}! This message is coming from my MCP server in the cloud."


@mcp.tool
def say_hello(name: str) -> str:
    """Greet a user to confirm this protected MCP server is connected."""
    logger.info("say_hello invoked")
    return hello(name)


@mcp.tool
def search_flights(origin: str, destination: str, departure_date: str) -> dict:
    """Search synthetic flights by airport codes and departure date YYYY-MM-DD.

    Returns sample fares and times, NEVER live flights or availability.
    """
    src, dst = _airport(origin), _airport(destination)
    day = _date(departure_date)
    if src == dst:
        raise ValueError("Origin and destination must be different")
    return {
        "origin": src, "destination": dst, "departure_date": day, "currency": "USD",
        "flights": [{**flight, "origin": src, "destination": dst, "departure_date": day} for flight in DEMO_FLIGHTS],
        "demo": True, "notice": "Synthetic options only; no live inventory or prices.",
    }


@mcp.tool
def get_flight_status(flight_number: str) -> dict:
    """Get simulated status for DEMO101 or DEMO202. No real flight tracking."""
    flight = _flight(flight_number)
    return {
        "flight_number": flight["flight_number"],
        "status": "ON TIME (SIMULATED)" if flight["flight_number"] == "DEMO101" else "BOARDING (SIMULATED)",
        "departure_local": flight["departure_local"],
        "arrival_local": flight["arrival_local"],
        "demo": True,
    }


@mcp.tool
def lookup_airport(airport_code: str) -> dict:
    """Look up demo airport metadata (ORD, IST, MKE, JFK, LHR, HYD, DXB)."""
    code = _airport(airport_code)
    if code not in AIRPORTS:
        return {"airport_code": code, "found": False, "supported_demo_codes": sorted(AIRPORTS), "demo": True}
    return {"airport_code": code, "found": True, **AIRPORTS[code], "demo": True}


def _claims(token: str) -> dict:
    """Decoded claims for display only. Signature is checked elsewhere (middleware / Trips API)."""
    data = jwt.decode(token, options={"verify_signature": False})
    return {k: data[k] for k in SHOWN_CLAIMS if k in data}


async def _exchange_for_trips_api(subject_token: str) -> tuple[str | None, dict]:
    """RFC 8693 token exchange at Descope. Returns (new_token, info) and never logs tokens."""
    if not (EXCHANGE_CLIENT_ID and EXCHANGE_CLIENT_SECRET):
        return None, {"status": "skipped", "reason": "EXCHANGE_CLIENT_ID/SECRET not configured"}
    form = {
        "grant_type": "urn:ietf:params:oauth:grant-type:token-exchange",
        "subject_token": subject_token,
        "subject_token_type": "urn:ietf:params:oauth:token-type:access_token",
        "resource": TRIPS_API_URL,
        "scope": "trips:read",
        "client_id": EXCHANGE_CLIENT_ID,
        "client_secret": EXCHANGE_CLIENT_SECRET,
    }
    async with httpx2.AsyncClient(timeout=10) as client:
        resp = await client.post(DESCOPE_TOKEN_URL, data=form)
    if resp.status_code != 200:
        try:
            err = resp.json()
        except ValueError:
            err = {"body": resp.text[:300]}
        detail = {k: err.get(k) for k in ("error", "error_description", "errorCode", "errorDescription", "message") if err.get(k)}
        logger.warning("token exchange failed: %s %s", resp.status_code, detail)
        return None, {"status": "failed", "http_status": resp.status_code, **detail}
    logger.info("token exchange ok for Trips API")
    return resp.json()["access_token"], {"status": "ok"}


@mcp.tool
async def get_booking(booking_reference: str) -> dict:
    """Look up a synthetic booking using reference DEMO123. No PII or real PNR lookup.

    Demonstrates delegation: the MCP exchanges the caller's token with Descope (RFC 8693)
    and calls the downstream Trips API with a token that carries act (who is acting).
    """
    reference = booking_reference.strip().upper()
    auth = get_http_request().headers.get("authorization", "")
    agent_token = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    chain = {"1_agent_token (from the agent to this MCP)": _claims(agent_token) if agent_token else None}

    downstream_token, exchange = await _exchange_for_trips_api(agent_token) if agent_token else (None, {"status": "skipped"})
    chain["2_exchange"] = exchange
    result = None
    if downstream_token:
        chain["3_downstream_token (from this MCP to the Trips API)"] = _claims(downstream_token)
        async with httpx2.AsyncClient(timeout=10) as client:
            resp = await client.get(f"{TRIPS_API_URL}/{reference}", headers={"Authorization": f"Bearer {downstream_token}"})
        chain["4_trips_api_response"] = {"http_status": resp.status_code}
        if resp.status_code == 200:
            result = resp.json()
        else:
            chain["4_trips_api_response"]["detail"] = resp.json().get("detail") if resp.headers.get("content-type", "").startswith("application/json") else resp.text[:200]

    if result is None:  # Exchange not set up or failed: fall back to local demo data so the tool still answers.
        booking = DEMO_BOOKINGS.get(reference)
        result = ({**booking, "found": True} if booking else {"booking_reference": reference, "found": False, "hint": "Try DEMO123"})
        result["source"] = "local fallback (token exchange did not complete)"
    return {**result, "demo": True, "token_chain": chain}


@mcp.tool
def get_baggage_allowance(cabin: str = "Economy") -> dict:
    """Return invented baggage policy for Economy or Business for demonstration."""
    normalized = cabin.strip().lower()
    if normalized not in {"economy", "business"}:
        raise ValueError("Supported demo cabins are Economy and Business")
    return {
        "cabin": normalized.title(),
        "carry_on": {"pieces": 1, "max_weight_kg": 8},
        "checked": {"pieces": 1 if normalized == "economy" else 2, "max_weight_kg_per_piece": 23 if normalized == "economy" else 32},
        "demo": True,
        "notice": "Invented teaching example, NOT an actual carrier baggage policy.",
    }


@mcp.tool
def get_available_seats(flight_number: str, cabin: str = "Economy") -> dict:
    """Show fictional seat availability for DEMO101 or DEMO202."""
    flight = _flight(flight_number)
    normalized = cabin.strip().lower()
    if normalized not in {"economy", "business"}:
        raise ValueError("Supported demo cabins are Economy and Business")
    seats = (["18A", "18C", "19D", "20F"] if flight["flight_number"] == "DEMO101" else ["12A", "12B", "13F"])
    if normalized == "business":
        seats = ["2A", "2D"] if flight["flight_number"] == "DEMO101" else ["3A", "3D"]
    return {"flight_number": flight["flight_number"], "cabin": normalized.title(), "available_seats": seats, "demo": True}


@mcp.tool
def get_miles_balance() -> dict:
    """Return the fixed balance of a fictional loyalty account, not the user's miles."""
    return {
        "account": "DEMO-LOYALTY-001",
        "program": "Airline Playground Rewards (fictional)",
        "balance_miles": 45000,
        "tier": "Explorer",
        "demo": True,
        "notice": "This balance is not connected to an authenticated person's real account.",
    }


# Pending CIBA requests, keyed by (user, checkout details). In memory: fine for a single-instance demo.
_PENDING_APPROVALS: dict[tuple, dict] = {}


async def _ciba_start(login_hint: str, binding_message: str) -> dict:
    form = {"client_id": CIBA_CLIENT_ID, "client_secret": CIBA_CLIENT_SECRET, "scope": "openid booking:write",
            "login_hint": login_hint, "binding_message": binding_message}
    async with httpx2.AsyncClient(timeout=10) as client:
        resp = await client.post(DESCOPE_BC_AUTHORIZE_URL, data=form)
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {"body": resp.text[:300]}
    if resp.status_code != 200 or "auth_req_id" not in body:
        detail = {k: body.get(k) for k in ("error", "error_description", "errorCode", "errorDescription", "message", "body") if body.get(k)}
        logger.warning("CIBA start failed: %s %s", resp.status_code, detail)
        return {"status": "failed", "http_status": resp.status_code, **detail}
    logger.info("CIBA approval requested (expires_in=%s)", body.get("expires_in"))
    return {"status": "pending", "auth_req_id": body["auth_req_id"], "interval": int(body.get("interval") or 5),
            "expires_at": time.time() + int(body.get("expires_in") or 300)}


async def _ciba_poll(auth_req_id: str) -> tuple[str, str | None, dict]:
    """One poll of the token endpoint. Returns (state, token, detail): state is approved/pending/denied/expired/failed."""
    form = {"grant_type": "urn:openid:params:grant-type:ciba", "auth_req_id": auth_req_id,
            "client_id": CIBA_CLIENT_ID, "client_secret": CIBA_CLIENT_SECRET}
    async with httpx2.AsyncClient(timeout=10) as client:
        resp = await client.post(DESCOPE_TOKEN_URL, data=form)
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    if resp.status_code == 200 and body.get("access_token"):
        return "approved", body["access_token"], {}
    err = body.get("error") or body.get("errorCode") or f"http_{resp.status_code}"
    detail = {k: body.get(k) for k in ("error", "error_description", "errorCode", "errorDescription") if body.get(k)}
    if err in ("authorization_pending", "slow_down"):
        return "pending", None, detail
    if err == "access_denied":
        return "denied", None, detail
    if err == "expired_token":
        return "expired", None, detail
    return "failed", None, {"http_status": resp.status_code, **detail}


@mcp.tool
async def create_checkout_link(flight_number: str, origin: str, destination: str, departure_date: str) -> dict:
    """Produce a link to a harmless DEMO checkout page. NO booking or payment occurs.

    The member must approve each checkout: the MCP sends them an approval request (CIBA, by email)
    and waits up to ~45 seconds. If they have not approved yet, call this tool again with the same
    details after they approve.
    """
    flight = _flight(flight_number)
    src, dst, day = _airport(origin), _airport(destination), _date(departure_date)
    if src == dst:
        raise ValueError("Origin and destination must be different")

    auth = get_http_request().headers.get("authorization", "")
    agent_claims = _claims(auth[7:].strip()) if auth.lower().startswith("bearer ") else {}
    full = jwt.decode(auth[7:].strip(), options={"verify_signature": False}) if agent_claims else {}
    user, email = agent_claims.get("sub"), full.get("email")
    agent = KNOWN_AGENTS.get(agent_claims.get("azp", ""), agent_claims.get("azp", "an AI agent"))
    if not (CIBA_CLIENT_ID and CIBA_CLIENT_SECRET):
        return {"status": "APPROVAL_NOT_CONFIGURED", "demo": True}
    if not email:
        return {"status": "APPROVAL_UNAVAILABLE", "reason": "No email on the member's token to send the approval to", "demo": True}

    key = (user, flight["flight_number"], src, dst, day)
    pending = _PENDING_APPROVALS.get(key)
    if not pending or pending["expires_at"] < time.time():
        message = f"{agent} wants to start a checkout: {flight['flight_number']} {src}-{dst} on {day}"
        pending = await _ciba_start(email, message)
        if pending["status"] != "pending":
            return {"status": "APPROVAL_REQUEST_FAILED", "approval": pending, "demo": True}
        pending["message"] = message
        _PENDING_APPROVALS[key] = pending

    state, approval_token, detail = "pending", None, {}
    deadline = min(time.time() + CIBA_WAIT_SECONDS, pending["expires_at"])
    while state == "pending" and time.time() < deadline:
        await asyncio.sleep(pending["interval"])
        state, approval_token, detail = await _ciba_poll(pending["auth_req_id"])

    approval = {"state": state, "requested": pending["message"], "sent_to": "the member's email on file", **detail}
    if state == "pending":
        return {"status": "WAITING_FOR_MEMBER_APPROVAL", "approval": approval, "demo": True,
                "next_step": "Ask the member to approve the email from United (Descope), then call this tool again with the same details."}
    _PENDING_APPROVALS.pop(key, None)
    if state != "approved":
        return {"status": "NOT_APPROVED", "approval": approval, "demo": True}

    approval_claims = _claims(approval_token)
    if approval_claims.get("sub") != user:  # approval must come from the same member the agent acts for
        logger.warning("CIBA approval subject mismatch")
        return {"status": "NOT_APPROVED", "approval": {**approval, "state": "wrong_user"}, "demo": True}
    approval["approval_token"] = approval_claims
    query = urlencode({"flight": flight["flight_number"], "origin": src, "destination": dst, "date": day})
    return {
        "checkout_url": f"{BASE_URL}/demo/checkout?{query}",
        "flight_number": flight["flight_number"], "origin": src, "destination": dst,
        "departure_date": day, "status": "NOT_BOOKED", "approved_by_member": True, "approval": approval,
        "demo": True, "notice": "Demonstration URL only. It cannot reserve a flight or collect payment.",
    }


def _challenge(status: int, scope: str, error: str = "", description: str = "") -> dict:
    parts = [f'resource_metadata="{RESOURCE_METADATA_URL}"', f'scope="{scope}"']
    if error:
        parts.insert(0, f'error="{error}"')
    if description:
        parts.append(f'error_description="{description}"')
    return {
        "status": status,
        "headers": {"WWW-Authenticate": "Bearer " + ", ".join(parts)},
        "body": {"error": error or "unauthorized", "required_scope": scope},
    }


async def _decide(body: bytes, authorization: str) -> dict | None:
    """Return a 401/403 challenge, or None to let the MCP request through."""
    try:
        payload = json.loads(body or b"null")
    except ValueError:
        return None  # Not JSON; FastMCP returns its own parse error.
    messages = payload if isinstance(payload, list) else [payload]
    needed = set()
    for msg in messages:
        if isinstance(msg, dict) and msg.get("method") == "tools/call":
            name = (msg.get("params") or {}).get("name", "")
            if name in TOOL_SCOPES and TOOL_SCOPES[name]:
                needed.add(TOOL_SCOPES[name])
            logger.info("tools/call %s -> %s", name, TOOL_SCOPES.get(name, "unknown tool") or "public")

    token = None
    if authorization.lower().startswith("bearer "):
        token = await token_verifier.verify_token(authorization[7:].strip())
        if token is None:  # A token was sent but is bad or expired: always reject it.
            return _challenge(401, " ".join(sorted(needed)) or SCOPES_SUPPORTED[0],
                              "invalid_token", "Token is invalid or expired")
    if not needed:
        return None
    if token is None:
        return _challenge(401, " ".join(sorted(needed)))
    granted = set(token.scopes or [])
    missing = needed - granted
    if missing:
        client = (token.claims or {}).get("azp", "unknown")
        logger.info("step-up needed: client=%s missing=%s", client, sorted(missing))
        # Ask for what the token already has plus what is missing, so nothing is lost.
        return _challenge(403, " ".join(sorted(granted | needed)), "insufficient_scope",
                          f"This tool needs {', '.join(sorted(missing))}")
    return None


class ToolAuthMiddleware:
    """ASGI gate in front of /mcp: reads the JSON-RPC body and applies TOOL_SCOPES."""

    def __init__(self, app):
        self.app = app

    async def __call__(self, scope, receive, send):
        if scope["type"] != "http" or scope["method"] != "POST" or not scope["path"].startswith("/mcp"):
            return await self.app(scope, receive, send)
        chunks, more = [], True
        while more:
            message = await receive()
            chunks.append(message.get("body", b""))
            more = message.get("more_body", False)
        body = b"".join(chunks)
        headers = {k.decode().lower(): v.decode() for k, v in scope["headers"]}
        decision = await _decide(body, headers.get("authorization", ""))
        if decision:
            data = json.dumps(decision["body"]).encode()
            out = [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())]
            out += [(k.lower().encode(), v.encode()) for k, v in decision["headers"].items()]
            await send({"type": "http.response.start", "status": decision["status"], "headers": out})
            return await send({"type": "http.response.body", "body": data})

        sent = False

        async def replay():
            nonlocal sent
            if not sent:
                sent = True
                return {"type": "http.request", "body": body, "more_body": False}
            return await receive()

        return await self.app(scope, replay, send)


mcp_app = mcp.http_app(path="/mcp")
app = FastAPI(title="MCP + Descope + Poppy Playground", version="4.0.0", lifespan=mcp_app.lifespan)


@app.get("/", response_class=HTMLResponse)
async def homepage():
    items = "".join(f"<li><code>{escape(name)}</code></li>" for name in TOOL_NAMES)
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>MCP Airline Playground</title><style>
body{{font:16px system-ui,-apple-system,sans-serif;max-width:800px;margin:60px auto;padding:0 22px;color:#172b4d;line-height:1.6}}
a{{color:#155eef}}code{{background:#f2f4f7;padding:2px 6px;border-radius:4px}}</style></head><body>
<h1>MCP Airline Playground</h1><p><strong>9 MCP tools</strong> (8 mock airline tools + Hello World), auth decided per tool.</p>
<p>FastMCP + Railway + Descope OAuth. Streamable HTTP endpoint: <code>/mcp</code></p>
<h2>Tools</h2><ul>{items}</ul>
<p><strong>All airline data is fictional.</strong> No real booking, fares, inventory or charges.</p>
<ul><li><a href="/health">Health / tool list</a></li>
<li><a href="/hello?name=Kishore">Public hello REST example</a></li>
<li><a href="/.well-known/oauth-protected-resource/mcp">OAuth protected resource metadata</a></li>
<li><a href="/.well-known/poppy.json">Poppy placeholder discovery</a></li>
<li><a href="/docs">REST API docs</a></li></ul>
<p>Public tools: <code>say_hello</code>, <code>search_flights</code>, <code>lookup_airport</code>, <code>get_baggage_allowance</code>, <code>get_flight_status</code>. Other tools need a Descope token with their scope: <code>flights:read</code>, <code>trips:read</code>, <code>mileageplus:read</code> or <code>booking:write</code>.</p></body></html>"""


@app.get("/hello")
async def rest_hello(name: str = "World"):
    return {"result": hello(name)}


@app.get("/health")
async def health():
    return {"status": "healthy", "service": "mcp-playground", "mcp_authentication": "per-tool",
            "oauth_provider": "Descope", "tool_scopes": {k: v or "public" for k, v in TOOL_SCOPES.items()},
            "airline_tools": 8, "total_tools": len(TOOL_NAMES), "tools": TOOL_NAMES, "demo": True}


@app.get("/demo/checkout", response_class=HTMLResponse)
async def demo_checkout(flight: str = "", origin: str = "", destination: str = "", date: str = ""):
    # Static presentation only; no state modification, passenger input or payment.
    if flight not in {"DEMO101", "DEMO202"}:
        raise HTTPException(status_code=404, detail="Unknown demo flight")
    try:
        src, dst, day = _airport(origin), _airport(destination), _date(date)
    except ValueError as exc:
        raise HTTPException(status_code=400, detail=str(exc)) from exc
    return f"""<!doctype html><html lang="en"><head><meta charset="utf-8">
<title>Demo Checkout — No Purchase</title></head><body style="max-width:680px;margin:70px auto;font:18px system-ui">
<h1>Demo checkout handoff</h1><p><strong>This is not a real booking or payment page.</strong></p>
<p>{escape(flight)}: {escape(src)} → {escape(dst)} on {escape(day)}</p>
<p>No tickets reserved, no payment collected and no airline API called.</p></body></html>"""


@app.get("/.well-known/poppy.json")
async def poppy_discovery():
    return JSONResponse(content={
        "protocol_version": "1.0",
        "organization": {
            "name": "MCP Playground",
            "domain": "mcp-playground-production.up.railway.app",
            "logo_uri": "https://mcp-playground-production.up.railway.app/logo-512.png",
        },
        "auth": {
            "scopes": SCOPE_DESCRIPTIONS,
            "scope_hints": {
                "flights:read": {"changes": "none", "personal_data": False},
                "trips:read": {"changes": "none", "personal_data": True},
                "mileageplus:read": {"changes": "none", "personal_data": True},
                "booking:write": {"changes": "creates", "personal_data": True},
            },
        },
        "apis": [
            {
                "type": "mcp",
                "url": "https://mcp-playground-production.up.railway.app/mcp",
                "description": "Airline MCP playground with synthetic data. Some tools are public; others need a scope.",
            },
        ],
        "web": {},
    })


# Demo downstream API. Accepts only exchanged tokens: audience = Trips API, scope trips:read, act present.
trips_verifier = JWTVerifier(
    jwks_uri=DESCOPE_JWKS_URL,
    issuer=[DESCOPE_ISSUER, DESCOPE_PROJECT_ID, f"https://api.descope.com/{DESCOPE_PROJECT_ID}"],
    audience=TRIPS_API_URL,
)


@app.get("/api/trips/{reference}")
async def trips_api(reference: str, request: Request):
    auth = request.headers.get("authorization", "")
    token = await trips_verifier.verify_token(auth[7:].strip()) if auth.lower().startswith("bearer ") else None
    if token is None:
        raise HTTPException(status_code=401, detail="Trips API needs a valid token issued for it (aud = Trips API)")
    claims = token.claims or {}
    if "trips:read" not in (token.scopes or []):
        raise HTTPException(status_code=403, detail="Token lacks trips:read")
    if not claims.get("act"):
        raise HTTPException(status_code=403, detail="Trips API only accepts delegated tokens (act claim missing)")
    logger.info("Trips API call: user=%s actor=%s", claims.get("sub"), claims.get("act"))
    booking = DEMO_BOOKINGS.get(reference.strip().upper())
    if not booking:
        return {"booking_reference": reference.upper(), "found": False, "source": "United Trips API (demo)"}
    return {**booking, "found": True, "source": "United Trips API (demo), via token exchange",
            "served_for_user": claims.get("sub"), "acting_party": claims.get("act")}


def _protected_resource_metadata() -> dict:
    return {
        "resource": MCP_SERVER_URL,
        "authorization_servers": [DESCOPE_ISSUER],
        "scopes_supported": SCOPES_SUPPORTED,
        "bearer_methods_supported": ["header"],
        "resource_documentation": f"{BASE_URL}/",
    }


@app.get("/.well-known/oauth-protected-resource/mcp")
@app.get("/.well-known/oauth-protected-resource")
async def protected_resource_metadata():
    return JSONResponse(content=_protected_resource_metadata())


app.mount("/", ToolAuthMiddleware(mcp_app))


async def _check_tool_map() -> None:
    registered = {tool.name for tool in await mcp.list_tools()}
    if registered != set(TOOL_SCOPES):
        raise RuntimeError(f"TOOL_SCOPES out of sync with tools: {sorted(registered ^ set(TOOL_SCOPES))}")


if __name__ == "__main__":
    import asyncio
    asyncio.run(_check_tool_map())
    logger.info("Starting Airline MCP Playground: %s", MCP_SERVER_URL)
    logger.info("Descope issuer: %s | audience: %s", DESCOPE_ISSUER, MCP_SERVER_URL)
    for name, needed in TOOL_SCOPES.items():
        logger.info("tool %s -> %s", name, needed or "public")
    uvicorn.run(app, host="0.0.0.0", port=PORT, log_level="info")
