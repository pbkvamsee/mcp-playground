"""Descope-protected FastMCP airline playground. All airline data is synthetic.

Auth is decided per tool (see TOOL_SCOPES): low-risk tools are public, the rest
each need one Descope scope. A tools/call without a token gets 401, and one whose
token lacks the scope gets 403 insufficient_scope, so the agent can step up.
Demo checkout links do not reserve seats, charge money or write bookings.
"""

import asyncio
import hashlib
import json
import logging
import os
import secrets
import time
from datetime import date, datetime, timezone
from html import escape
from urllib.parse import urlencode

import httpx2
import jwt
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import HTMLResponse, JSONResponse
from fastmcp import FastMCP
from fastmcp.apps.config import AppConfig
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
DESCOPE_REVOKE_URL = f"https://api.descope.com/oauth2/v1/apps/{DESCOPE_PROJECT_ID}/revoke"
CIBA_CLIENT_ID = EXCHANGE_CLIENT_ID  # same Governor client
CIBA_CLIENT_SECRET = EXCHANGE_CLIENT_SECRET
CIBA_WAIT_SECONDS = int(os.environ.get("CIBA_WAIT_SECONDS", "10"))  # short wait to catch quick approvals; then the agent asks again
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
# Connecting an agent only grants CONNECT (identity, no data). Data access is approved by the
# member per scope through CIBA (see TOOL_APPROVALS), not granted to the agent's token.
PUBLIC = None
CONNECT = "account:connect"
TOOL_SCOPES = {
    "lookup_airport": PUBLIC,
    "get_baggage_allowance": PUBLIC,
    "get_flight_status": PUBLIC,
    "say_hello": PUBLIC,
    "search_flights": PUBLIC,
    "get_available_seats": CONNECT,
    "get_booking": CONNECT,
    "get_miles_balance": CONNECT,
    "create_checkout_link": CONNECT,
    "check_member_approval": CONNECT,  # app-only: used by the approval card, hidden from the model
    "revoke_member_approval": CONNECT,  # app-only: "Remove access" in the approval card
}
# Member approval each tool needs (CIBA): (scope, remember). remember=True keeps the grant in the
# Governor (refresh token, ~30 days); False asks every time (writes).
TOOL_APPROVALS = {
    "get_available_seats": ("flights:read", True),
    "get_booking": ("trips:read", True),
    "get_miles_balance": ("mileageplus:read", True),
    "create_checkout_link": ("booking:write", False),
}
APPROVAL_TEXT = {  # what the member sees in the approval request; {agent} is filled in
    "flights:read": "{agent} wants to see seat availability for you",
    "trips:read": "{agent} wants to see your trips and bookings",
    "mileageplus:read": "{agent} wants to see your MileagePlus miles balance",
}
TOOL_NAMES = list(TOOL_SCOPES)
SCOPES_SUPPORTED = sorted({scope for scope in TOOL_SCOPES.values() if scope})
SCOPE_DESCRIPTIONS = {
    CONNECT: "Connect to your MileagePlus account. No access to your trips, miles or bookings; United asks you separately for those.",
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


# ---------- Member approvals (CIBA) held by the Governor ----------
_PENDING_APPROVALS: dict[tuple, dict] = {}  # (user, scope, detail) -> pending CIBA request
_GRANTS: dict[tuple, dict] = {}             # (user, scope) -> remembered grant (in memory for the demo)
_PENDING_BY_ID: dict[str, tuple] = {}       # opaque approval_id (shown to the approval card) -> pending key

# MCP Apps: the approval card shown in the chat while the member approves by email. It checks the
# approval itself, so the member doesn't have to type "continue". Clients without MCP Apps get text.
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "approval_card.html"), encoding="utf-8") as _f:
    APPROVAL_CARD_HTML = _f.read()
# The address carries a hash of the card, so any change to it makes clients load the new copy
# (clients cache the card by its address).
APPROVAL_CARD_URI = f"ui://united/approval-card-{hashlib.sha256(APPROVAL_CARD_HTML.encode()).hexdigest()[:10]}.html"
APPROVAL_CARD = AppConfig(resource_uri=APPROVAL_CARD_URI, visibility=["model", "app"])


def _caller() -> dict:
    """Who is calling: member (sub/email) and agent (azp + display name), from the verified token."""
    auth = get_http_request().headers.get("authorization", "")
    raw = auth[7:].strip() if auth.lower().startswith("bearer ") else ""
    full = jwt.decode(raw, options={"verify_signature": False}) if raw else {}
    azp = full.get("azp", "")
    return {"raw": raw, "sub": full.get("sub"), "email": full.get("email"), "azp": azp,
            "agent": KNOWN_AGENTS.get(azp, azp or "An AI assistant")}


async def _ciba_start(login_hint: str, binding_message: str, scope: str, remember: bool) -> dict:
    scopes = f"openid {scope}" + (" offline_access" if remember else "")
    form = {"client_id": CIBA_CLIENT_ID, "client_secret": CIBA_CLIENT_SECRET, "scope": scopes,
            "login_hint": login_hint, "binding_message": binding_message}
    async with httpx2.AsyncClient(timeout=10) as client:
        resp = await client.post(DESCOPE_BC_AUTHORIZE_URL, data=form)
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {"body": resp.text[:300]}
    if resp.status_code != 200 or "auth_req_id" not in body:
        detail = {k: body.get(k) for k in ("error", "error_description", "errorCode", "errorDescription", "message", "body") if body.get(k)}
        logger.warning("CIBA start failed: %s %s", resp.status_code, detail)
        return {"status": "failed", "http_status": resp.status_code, **detail}
    logger.info("CIBA approval requested for %s (expires_in=%s)", scope, body.get("expires_in"))
    return {"status": "pending", "auth_req_id": body["auth_req_id"], "interval": int(body.get("interval") or 5),
            "expires_at": time.time() + int(body.get("expires_in") or 600)}


async def _token_call(form: dict) -> tuple[int, dict]:
    form = {**form, "client_id": CIBA_CLIENT_ID, "client_secret": CIBA_CLIENT_SECRET}
    async with httpx2.AsyncClient(timeout=10) as client:
        resp = await client.post(DESCOPE_TOKEN_URL, data=form)
    body = resp.json() if resp.headers.get("content-type", "").startswith("application/json") else {}
    return resp.status_code, body


async def _ciba_poll(auth_req_id: str) -> tuple[str, dict | None, dict]:
    """One poll. Returns (state, token_response, detail): state is approved/pending/denied/expired/failed."""
    status, body = await _token_call({"grant_type": "urn:openid:params:grant-type:ciba", "auth_req_id": auth_req_id})
    if status == 200 and body.get("access_token"):
        return "approved", body, {}
    err = body.get("error") or body.get("errorCode") or f"http_{status}"
    detail = {k: body.get(k) for k in ("error", "error_description", "errorCode", "errorDescription") if body.get(k)}
    if err in ("authorization_pending", "slow_down"):
        return "pending", None, detail
    if err == "access_denied":
        return "denied", None, detail
    if err == "expired_token":
        return "expired", None, detail
    return "failed", None, {"http_status": status, **detail}


async def _member_approval(tool: str, message: str | None = None, detail_key: tuple = ()) -> tuple[str | None, dict]:
    """Get the member's approval for this tool's scope. Returns (approval_token, info).

    approval_token is None when the member has not approved (yet); info then tells the agent what to do.
    Read scopes are remembered (refresh token kept by the Governor); writes are approved every time.
    """
    scope, remember = TOOL_APPROVALS[tool]
    who = _caller()
    user = who["sub"]
    if not (CIBA_CLIENT_ID and CIBA_CLIENT_SECRET):
        return None, {"status": "APPROVAL_NOT_CONFIGURED"}

    if remember:  # 1) remembered grant?
        grant = _GRANTS.get((user, scope))
        if grant and grant["expires_at"] > time.time() + 30:
            return grant["access_token"], {"status": "approved", "how": "remembered approval", "scope": scope,
                                            "approved_on": grant["approved_on"]}
        if grant and grant.get("refresh_token"):
            # Ask for this one scope only: a refresh otherwise returns every scope on the member's consent.
            status, body = await _token_call({"grant_type": "refresh_token", "refresh_token": grant["refresh_token"],
                                              "scope": f"openid {scope} offline_access"})
            if status == 200 and body.get("access_token"):
                _store_grant(user, scope, body, grant.get("refresh_token"), grant["approved_on"])
                return body["access_token"], {"status": "approved", "how": "remembered approval (refreshed)", "scope": scope,
                                              "approved_on": grant["approved_on"]}
            detail = {k: body.get(k) for k in ("error", "error_description", "errorCode", "errorDescription", "message") if body.get(k)}
            logger.warning("refresh for %s failed: %s %s; asking the member again", scope, status, detail)
            _GRANTS.pop((user, scope), None)

    if not who["email"]:
        return None, {"status": "APPROVAL_UNAVAILABLE", "reason": "No email on the member's account to send the approval to"}

    key = (user, scope, *detail_key)  # 2) pending request, or a new one
    pending = _PENDING_APPROVALS.get(key)
    resent = False
    if not pending or (pending["expires_at"] < time.time() and not pending.get("result")):
        resent = bool(pending)
        text = message or APPROVAL_TEXT[scope].format(agent=who["agent"])
        pending = await _start_pending(key, user, who["email"], text, scope, remember,
                                       pending["id"] if pending else None)
        if pending["status"] != "pending":
            return None, {"status": "APPROVAL_REQUEST_FAILED", "approval": pending}

    if pending.get("result"):  # the approval card already saw the member's answer
        state, body, detail = pending["result"]
    else:  # 3) short wait to catch a quick approval
        state, body, detail = "pending", None, {}
        deadline = min(time.time() + CIBA_WAIT_SECONDS, pending["expires_at"])
        while state == "pending" and time.time() < deadline:
            await asyncio.sleep(min(pending["interval"], max(1, deadline - time.time())))
            state, body, detail = await _ciba_poll(pending["auth_req_id"])

    info = {"scope": scope, "requested": pending["message"], "sent_to": "the member's email on file", **detail}
    if state == "pending":
        minutes = max(1, int((pending["expires_at"] - time.time()) // 60))
        note = "Your earlier approval link expired, so a new one was sent. " if resent else ""
        return None, {**info, "status": "WAITING_FOR_MEMBER_APPROVAL",
                      "approval_id": pending["id"], "expires_in": max(0, int(pending["expires_at"] - time.time())),
                      "expires_at": int(pending["expires_at"]),
                      "poll_seconds": pending["interval"],
                      "message_for_member": f"{note}United sent you an approval request by email: \"{pending['message']}\". "
                                            f"Approve it (valid about {minutes} more minutes) and the result will "
                                            "appear in the approval card above.",
                      "next_step": "The approval card in the chat already shows this status and will show the result "
                                   "by itself. Reply with one short sentence at most (e.g. 'Approve the email from United "
                                   "and your result will appear above.'). Do not repeat the card's details and do not call "
                                   "this tool again unless the member asks, or your app shows no approval card (then call "
                                   "it again after they say they approved)."}
    _drop_pending(key)
    if state != "approved":
        return None, {**info, "status": "NOT_APPROVED", "state": state}
    if _claims(body["access_token"]).get("sub") != user:  # must be the same member the agent acts for
        logger.warning("CIBA approval subject mismatch")
        return None, {**info, "status": "NOT_APPROVED", "state": "wrong_user"}
    if remember:
        _store_grant(user, scope, body, None)
    return body["access_token"], {**info, "status": "approved", "how": "approved just now",
                                  "approval_token": _claims(body["access_token"])}


async def _start_pending(key: tuple, user: str, email: str, text: str, scope: str, remember: bool,
                         approval_id: str | None = None) -> dict:
    """Send a new CIBA request and record it as pending. Keeps approval_id when re-sending."""
    pending = await _ciba_start(email, text, scope, remember)
    if pending["status"] != "pending":
        return pending
    pending.update(id=approval_id or secrets.token_urlsafe(12), user=user, email=email, message=text,
                   scope=scope, remember=remember)
    _PENDING_APPROVALS[key] = pending
    _PENDING_BY_ID[pending["id"]] = key
    return pending


def _drop_pending(key: tuple) -> None:
    pending = _PENDING_APPROVALS.pop(key, None)
    if pending:
        _PENDING_BY_ID.pop(pending.get("id"), None)


def _store_grant(user: str, scope: str, body: dict, old_refresh: str | None, approved_on: str | None = None) -> None:
    _GRANTS[(user, scope)] = {"access_token": body["access_token"],
                              "approved_on": approved_on or datetime.now(timezone.utc).isoformat(timespec="seconds"),  # UTC; the card shows local time
                              "refresh_token": body.get("refresh_token") or old_refresh,
                              "expires_at": time.time() + int(body.get("expires_in") or 600)}


def _needs_approval(info: dict) -> dict:
    return {**{k: v for k, v in info.items() if k != "approval_token"}, "demo": True}


@mcp.tool(app=APPROVAL_CARD)
async def get_booking(booking_reference: str) -> dict:
    """Look up a synthetic booking using reference DEMO123. No PII or real PNR lookup.

    Needs the member's approval to view trips (asked once by email, then remembered). Demonstrates
    delegation: the MCP exchanges the approved token with Descope (RFC 8693) and calls the
    downstream Trips API with a token that carries act (who is acting).
    """
    reference = booking_reference.strip().upper()
    approved_token, info = await _member_approval("get_booking")
    if not approved_token:
        return _needs_approval(info)
    agent_raw = _caller()["raw"]
    chain = {"0_member_approval": {k: info[k] for k in ("scope", "how", "approved_on") if k in info},
             "1_agent_token (from the agent to this MCP)": _claims(agent_raw) if agent_raw else None,
             "1b_approval_token (member approved trips:read for the Governor)": _claims(approved_token)}

    downstream_token, exchange = await _exchange_for_trips_api(approved_token)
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


@mcp.tool(app=APPROVAL_CARD)
async def get_available_seats(flight_number: str, cabin: str = "Economy") -> dict:
    """Show fictional seat availability for DEMO101 or DEMO202.

    Needs the member's approval to view seat availability (asked once by email, then remembered).
    """
    flight = _flight(flight_number)
    normalized = cabin.strip().lower()
    if normalized not in {"economy", "business"}:
        raise ValueError("Supported demo cabins are Economy and Business")
    approved_token, info = await _member_approval("get_available_seats")
    if not approved_token:
        return _needs_approval(info)
    seats = (["18A", "18C", "19D", "20F"] if flight["flight_number"] == "DEMO101" else ["12A", "12B", "13F"])
    if normalized == "business":
        seats = ["2A", "2D"] if flight["flight_number"] == "DEMO101" else ["3A", "3D"]
    return {"flight_number": flight["flight_number"], "cabin": normalized.title(), "available_seats": seats,
            "member_approval": info.get("how"), "approval_scope": info.get("scope"),
            "approved_on": info.get("approved_on"), "demo": True}


@mcp.tool(app=APPROVAL_CARD)
async def get_miles_balance() -> dict:
    """Return the fixed balance of a fictional loyalty account, not the user's miles.

    Needs the member's approval to view their miles (asked once by email, then remembered).
    """
    approved_token, info = await _member_approval("get_miles_balance")
    if not approved_token:
        return _needs_approval(info)
    return {
        "account": "DEMO-LOYALTY-001",
        "program": "Airline Playground Rewards (fictional)",
        "balance_miles": 45000,
        "tier": "Explorer",
        "member_approval": info.get("how"),
        "approval_scope": info.get("scope"),
        "approved_on": info.get("approved_on"),
        "demo": True,
        "notice": "This balance is not connected to an authenticated person's real account.",
    }


@mcp.tool(app=APPROVAL_CARD)
async def create_checkout_link(flight_number: str, origin: str, destination: str, departure_date: str) -> dict:
    """Produce a link to a harmless DEMO checkout page. NO booking or payment occurs.

    The member approves every checkout: United emails them an approval request. If it is not
    approved yet, tell the member, then call this tool again with the same details.
    """
    flight = _flight(flight_number)
    src, dst, day = _airport(origin), _airport(destination), _date(departure_date)
    if src == dst:
        raise ValueError("Origin and destination must be different")
    agent = _caller()["agent"]
    message = f"{agent} wants to start a checkout: {flight['flight_number']} {src}-{dst} on {day}"
    approved_token, info = await _member_approval("create_checkout_link", message,
                                                  (flight["flight_number"], src, dst, day))
    if not approved_token:
        return _needs_approval(info)
    query = urlencode({"flight": flight["flight_number"], "origin": src, "destination": dst, "date": day})
    return {
        "checkout_url": f"{BASE_URL}/demo/checkout?{query}",
        "flight_number": flight["flight_number"], "origin": src, "destination": dst,
        "departure_date": day, "status": "NOT_BOOKED", "approved_by_member": True, "approval": info,
        "demo": True, "notice": "Demonstration URL only. It cannot reserve a flight or collect payment.",
    }


@mcp.tool(app=AppConfig(visibility=["app"]))
async def check_member_approval(approval_id: str, resend: bool = False) -> dict:
    """Used by the approval card only (hidden from the model): checks one pending approval once.

    It can only look at approvals already started for the signed-in member; it never grants
    anything itself. The tool that asked for the approval finishes it when called again.
    """
    key = _PENDING_BY_ID.get(approval_id)
    pending = _PENDING_APPROVALS.get(key) if key else None
    if not pending or pending.get("user") != _caller()["sub"]:
        return {"state": "unknown"}
    if pending.get("result"):
        state = pending["result"][0]
    elif pending["expires_at"] < time.time():
        if not resend:
            return {"state": "expired", "requested": pending["message"]}
        fresh = await _start_pending(key, pending["user"], pending["email"], pending["message"],
                                     pending["scope"], pending["remember"], pending["id"])
        if fresh["status"] != "pending":
            return {"state": "failed"}
        pending, state = fresh, "pending"
    else:
        state, body, detail = await _ciba_poll(pending["auth_req_id"])
        if state != "pending":
            pending["result"] = (state, body, detail)  # kept until the tool is called again
    return {"state": state, "requested": pending["message"], "poll_seconds": pending["interval"],
            "expires_in": max(0, int(pending["expires_at"] - time.time()))}


@mcp.tool(app=AppConfig(visibility=["app"]))
async def revoke_member_approval(scope: str) -> dict:
    """Used by the approval card only (hidden from the model): the member removes a remembered approval.

    Forgets the grant and revokes its refresh token at Descope, so the agent has to ask by email again.
    """
    grant = _GRANTS.pop((_caller()["sub"], scope), None)
    if not grant:
        return {"removed": False, "reason": "no remembered approval for this scope"}
    revoked = None
    if grant.get("refresh_token"):
        form = {"token": grant["refresh_token"], "token_type_hint": "refresh_token",
                "client_id": CIBA_CLIENT_ID, "client_secret": CIBA_CLIENT_SECRET}
        async with httpx2.AsyncClient(timeout=10) as client:
            resp = await client.post(DESCOPE_REVOKE_URL, data=form)
        revoked = resp.status_code == 200
        logger.info("member removed remembered approval for %s (refresh token revoked: %s)", scope, revoked)
    return {"removed": True, "scope": scope, "refresh_token_revoked": revoked}


@mcp.resource(APPROVAL_CARD_URI, name="Member approval card", app=AppConfig(prefers_border=False))
def approval_card() -> str:
    return APPROVAL_CARD_HTML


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
        if isinstance(msg, dict) and msg.get("method") and msg.get("method") != "tools/call":
            params = msg.get("params") or {}
            extra = params.get("uri", "") if isinstance(params, dict) else ""
            if msg.get("method") == "initialize" and isinstance(params, dict):  # which client, and does it offer MCP Apps
                caps = params.get("capabilities") or {}
                extra = f"client={(params.get('clientInfo') or {}).get('name')} extensions={sorted((caps.get('extensions') or {}).keys())}"
            logger.info("mcp %s %s", msg["method"], extra)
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
    # CONNECT only means "a signed-in member": any valid token for this MCP satisfies it, whatever
    # scopes the agent happened to request. Data access never comes from the agent token's scopes;
    # it comes from the member's per-scope CIBA approvals.
    missing = (needed - {CONNECT}) - granted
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


_HOME_GROUPS = [
    ("Flights & status", "Public: no sign-in needed.", [
        ("search_flights", "Flights between two airports on a date, with fares and seats left."),
        ("get_flight_status", "On-time status, departure and arrival for a flight."),
        ("lookup_airport", "Name, city and country for an airport code."),
        ("get_baggage_allowance", "Carry-on and checked bag rules for a cabin."),
        ("say_hello", "Checks that your assistant reached the server."),
    ]),
    ("Your MileagePlus account", "Sign in once, then approve each kind of data by email.", [
        ("get_miles_balance", "Your MileagePlus miles and status."),
        ("get_booking", "A trip by confirmation number, through token exchange to the Trips API."),
        ("get_available_seats", "Open seats on a flight and cabin."),
    ]),
    ("Booking", "Approved by email every time.", [
        ("create_checkout_link", "A checkout link for one flight and date. You review and pay on the page."),
    ]),
]
_STARTED = time.time()
with open(os.path.join(os.path.dirname(os.path.abspath(__file__)), "homepage.html"), encoding="utf-8") as _f:
    HOMEPAGE_TEMPLATE = _f.read()


def _home_access(tool: str) -> str:
    approval = TOOL_APPROVALS.get(tool)
    if not approval:
        return '<span class="tag public">PUBLIC</span>', ""
    scope, remember = approval
    tag = '<span class="tag once">APPROVE ONCE · 30 DAYS</span>' if remember else '<span class="tag every">APPROVE EVERY TIME</span>'
    return tag, scope


@app.get("/", response_class=HTMLResponse)
async def homepage(request: Request):
    rows = []
    for title, note, tools in _HOME_GROUPS:
        rows.append(f'<tr class="group"><td colspan="4">{escape(title)}<span>{escape(note)}</span></td></tr>')
        for name, what in tools:
            tag, scope = _home_access(name)
            rows.append(f"<tr><td><code>{escape(name)}</code></td><td>{escape(what)}</td><td>{tag}</td>"
                        f'<td class="scope">{escape(scope)}</td></tr>')
    listed = [t for _, _, tools in _HOME_GROUPS for t, _ in tools]
    up = int(time.time() - _STARTED)
    uptime = f"{up // 86400}D {up % 86400 // 3600}H" if up >= 86400 else f"{up // 3600}H {up % 3600 // 60}M"
    version = (os.getenv("RAILWAY_GIT_COMMIT_SHA") or "dev")[:7]
    logo_url = os.getenv("HOMEPAGE_LOGO_URL", "")
    logo = f'<img src="{escape(logo_url)}" alt="">' if logo_url.startswith("https://") else ""
    base = str(request.base_url).rstrip("/")
    if "localhost" not in base and "127.0.0.1" not in base:
        base = base.replace("http://", "https://", 1)  # Railway terminates TLS at its proxy
    values = {
        "{{TOOL_ROWS}}": "".join(rows), "{{TOOL_COUNT}}": str(len(listed)),
        "{{PUBLIC_COUNT}}": str(sum(1 for t in listed if t not in TOOL_APPROVALS)),
        "{{APPROVAL_COUNT}}": str(sum(1 for t in listed if t in TOOL_APPROVALS)),
        "{{UPTIME}}": uptime, "{{VERSION}}": escape(version), "{{LOGO}}": logo,
        "{{MCP_URL}}": escape(f"{base}/mcp"),
    }
    html = HOMEPAGE_TEMPLATE
    for key, value in values.items():
        html = html.replace(key, value)
    return html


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
                CONNECT: {"changes": "none", "personal_data": False},
            },
        },
        "apis": [
            {
                "type": "mcp",
                "url": "https://mcp-playground-production.up.railway.app/mcp",
                "description": "Airline MCP playground with synthetic data. Some tools are public; others need the member to connect and approve access.",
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
