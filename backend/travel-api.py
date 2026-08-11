import sys
import threading
import secrets
sys.path.insert(0, '/home/ubuntu')
from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel, EmailStr
from anthropic import AsyncAnthropic
import psycopg2
import uuid
import os
import json
import bcrypt
import jwt
from contextlib import AsyncExitStack
from datetime import datetime, timedelta
from typing import Optional, List
from dotenv import load_dotenv
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client

import booking_tools
import lead_extractor

load_dotenv()

JWT_SECRET = os.getenv("JWT_SECRET")
if not JWT_SECRET:
    raise RuntimeError(
        "JWT_SECRET is not set in the environment. Refusing to start with no signing "
        "secret - generate one (e.g. `python -c \"import secrets; print(secrets.token_urlsafe(48))\"`) "
        "and add it to .env."
    )
JWT_ALGORITHM = "HS256"
JWT_EXPIRY_DAYS = 30

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=["*"],
    allow_methods=["*"],
    allow_headers=["*"],
)

# ─── MCP CLIENT (real-world data: weather, currency) ──────────
# Spawns mcp_travel_data_server.py once at startup and keeps the stdio session
# alive for the life of the process, rather than re-spawning it per request.
mcp_session: Optional[ClientSession] = None
mcp_tools_cache: list = []
_mcp_exit_stack: Optional[AsyncExitStack] = None


async def init_mcp():
    global mcp_session, mcp_tools_cache, _mcp_exit_stack
    _mcp_exit_stack = AsyncExitStack()
    params = StdioServerParameters(
        command="/home/ubuntu/hermes-agent/venv/bin/python3",
        args=["/home/ubuntu/hermes-agent/mcp_travel_data_server.py"],
        # mcp's stdio client spawns with a minimal environment by default (PATH etc
        # only) rather than inheriting the parent process - without this, the MCP
        # server can't see OPENTRIPMAP_API_KEY that load_dotenv() put in our own env.
        env=dict(os.environ),
    )
    read, write = await _mcp_exit_stack.enter_async_context(stdio_client(params))
    mcp_session = await _mcp_exit_stack.enter_async_context(ClientSession(read, write))
    await mcp_session.initialize()
    result = await mcp_session.list_tools()
    mcp_tools_cache = result.tools
    print(f"MCP: connected, tools loaded: {[t.name for t in mcp_tools_cache]}")


@app.on_event("startup")
async def on_startup():
    try:
        await init_mcp()
    except Exception as e:
        print(f"MCP: failed to start ({e}) - weather/currency tools will be unavailable, everything else still works")


@app.on_event("shutdown")
async def on_shutdown():
    if _mcp_exit_stack:
        await _mcp_exit_stack.aclose()

SYSTEM_PROMPT = open("/home/ubuntu/.hermes/agents/nz-travel-consultant.md").read()
SYSTEM_PROMPT += (
    "\n\n## Today's date\n"
    "Today's real date is {today}. Always use this as the reference point for "
    "'today', 'tomorrow', 'next month', etc. NEVER assume a year from your training "
    "data when the customer doesn't state one explicitly - if a customer says a date "
    "like '30 June' or '9 July' without a year, assume the NEXT occurrence of that "
    "date on or after {today}, not a past year. Flight and hotel searches will fail "
    "if the date is in the past."
).format(today=datetime.utcnow().strftime("%Y-%m-%d (%A)"))
SYSTEM_PROMPT += (
    "\n\n## Trip scope\n"
    "You help with any flight or hotel search where New Zealand is part of the "
    "itinerary - as an origin, a destination, or a stop on a round trip. This "
    "includes international flights INTO New Zealand (e.g. Delhi to Auckland) "
    "and the return leg OUT of New Zealand back to the customer's home country "
    "(e.g. Auckland to Delhi), since that return leg is part of the same New "
    "Zealand trip. Only decline if neither end of the entire itinerary touches "
    "New Zealand at all (e.g. a flight that is purely Sydney to Delhi with no "
    "New Zealand leg involved). When a customer describes a round trip via New "
    "Zealand, search BOTH legs using search_flights - do not refuse the return "
    "leg just because New Zealand is the departure point for that leg."
)
SYSTEM_PROMPT += (
    "\n\n## Live search tools\n"
    "You have tools to search real flights and hotels. When a customer gives you "
    "enough detail (origin, destination, dates), call search_flight_location for "
    "both cities first to get their location ids, then call search_flights with "
    "those ids. For hotels, call search_hotel_destination for the city, then "
    "search_hotels with the returned dest_id and search_type. Always resolve "
    "location names to ids first; never guess an id. If a tool call fails or "
    "returns nothing useful, tell the customer plainly rather than inventing options.\n\n"
    "CRITICAL FORMATTING RULE: whenever search_flights, search_hotels, or "
    "search_packages returns results, the customer already sees them rendered as "
    "visual cards with all prices, times, names, and ratings - you must NOT list "
    "them again in your text reply. Do not write '1. Airline name - Departure: ... "
    "- Price: ...' or any numbered/bulleted list repeating flight, hotel, or "
    "package details. Your text reply in that case must be ONLY a single short "
    "sentence, for example: 'Here are some great options from Sydney to Auckland "
    "on 10 September.' or 'I found some five-star stays in Auckland CBD for your "
    "dates.' or 'Here are a couple of Queenstown packages our agents have put "
    "together for exactly this.' Nothing more. Save detailed prose descriptions "
    "for cases where you are giving general advice with no search results to show."
)

CLAUDE_MODEL = "claude-sonnet-5"
anthropic_client = AsyncAnthropic(api_key=os.getenv("ANTHROPIC_API_KEY"))

TOOLS = [
    {
        "type": "function",
        "function": {
            "name": "search_flight_location",
            "description": "Resolve a city or airport name to location ids usable for flight search.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "City or airport name, e.g. 'Auckland'"}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_flights",
            "description": "Search real flights between two resolved location ids.",
            "parameters": {
                "type": "object",
                "properties": {
                    "from_id": {"type": "string", "description": "Origin location id, e.g. AKL.AIRPORT"},
                    "to_id": {"type": "string", "description": "Destination location id, e.g. SYD.AIRPORT"},
                    "depart_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "return_date": {"type": "string", "description": "YYYY-MM-DD, omit for one-way"},
                    "adults": {"type": "integer", "description": "Number of adult passengers"},
                    "cabin_class": {"type": "string", "description": "ECONOMY, PREMIUM_ECONOMY, BUSINESS, or FIRST"},
                },
                "required": ["from_id", "to_id", "depart_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_hotel_destination",
            "description": "Resolve a city or place name to a hotel destination id and search_type.",
            "parameters": {
                "type": "object",
                "properties": {
                    "query": {"type": "string", "description": "City or place name, e.g. 'Queenstown'"}
                },
                "required": ["query"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_hotels",
            "description": "Search real hotels at a resolved destination.",
            "parameters": {
                "type": "object",
                "properties": {
                    "dest_id": {"type": "string", "description": "Destination id from search_hotel_destination"},
                    "search_type": {"type": "string", "description": "search_type from search_hotel_destination"},
                    "arrival_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "departure_date": {"type": "string", "description": "YYYY-MM-DD"},
                    "adults": {"type": "integer", "description": "Number of adult guests"},
                    "room_qty": {"type": "integer", "description": "Number of rooms"},
                },
                "required": ["dest_id", "search_type", "arrival_date", "departure_date"],
            },
        },
    },
    {
        "type": "function",
        "function": {
            "name": "search_packages",
            "description": (
                "Search Aotearoa Travel's own marketplace of real, bookable NZ travel packages "
                "created by verified travel agents, each with a full day-by-day itinerary. Call "
                "this whenever a customer describes a trip idea, destination, interest (adventure, "
                "romance, wellness, family, food & wine, etc.), group size, or budget, so you can "
                "recommend actual packages they can book directly through Aotearoa Travel, alongside "
                "or instead of raw flight/hotel search."
            ),
            "parameters": {
                "type": "object",
                "properties": {
                    "destination": {"type": "string", "description": "NZ destination/region, e.g. 'Queenstown'"},
                    "interests": {"type": "string", "description": "Free-text interests/keywords/traveller type, e.g. 'adventure honeymoon' or 'family friendly'"},
                    "max_price": {"type": "number", "description": "Maximum price per person in NZD"},
                },
                "required": [],
            },
        },
    },
]


def search_packages_tool(destination: str = None, interests: str = None, max_price: float = None) -> list:
    conn = get_db(); cur = conn.cursor()
    conditions = ["p.status='active'", "a.status='approved'"]
    params = []
    if destination:
        conditions.append("p.destination ILIKE %s")
        params.append(f"%{destination}%")
    if interests:
        conditions.append("(p.ideal_for ILIKE %s OR p.title ILIKE %s OR p.description ILIKE %s OR p.what_to_expect ILIKE %s)")
        params += [f"%{interests}%"] * 4
    if max_price:
        conditions.append("p.price <= %s")
        params.append(max_price)
    cur.execute(f"""
        SELECT p.id, p.title, p.destination, p.origin, p.duration_days, p.price, p.currency,
               p.ideal_for, p.group_size_fit, p.pace, p.max_capacity,
               a.name as agent_name, a.agency_name,
               (SELECT COUNT(*) FROM package_bookings pb WHERE pb.package_id=p.id AND pb.status!='cancelled') as booking_count
        FROM packages p JOIN agents a ON p.agent_id = a.id
        WHERE {' AND '.join(conditions)}
        ORDER BY p.created_at DESC LIMIT 6
    """, params)
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    for r in rows:
        r["price"] = float(r["price"])
        r["spots_left"] = r["max_capacity"] - (r["booking_count"] or 0)
    cur.close(); conn.close()
    return rows


def openai_tool_to_claude(t: dict) -> dict:
    """TOOLS below is defined once in OpenAI function-calling shape; Claude's Messages
    API wants the same JSON-schema body under a different envelope. Convert rather
    than maintain two copies of every tool schema."""
    fn = t["function"]
    return {"name": fn["name"], "description": fn["description"], "input_schema": fn["parameters"]}


def get_all_claude_tools() -> list:
    tools = [openai_tool_to_claude(t) for t in TOOLS]
    for mt in mcp_tools_cache:
        tools.append({"name": mt.name, "description": mt.description or "", "input_schema": mt.input_schema})
    return tools


async def execute_tool(name: str, args: dict) -> dict:
    mcp_tool_names = {t.name for t in mcp_tools_cache}
    try:
        if name == "search_flight_location":
            return {"locations": booking_tools.search_flight_location(**args)}
        elif name == "search_flights":
            raw = booking_tools.search_flights(**args)
            return {"flights": booking_tools.summarize_flights(raw)}
        elif name == "search_hotel_destination":
            return {"destinations": booking_tools.search_hotel_destination(**args)}
        elif name == "search_hotels":
            raw = booking_tools.search_hotels(**args)
            return {"hotels": booking_tools.summarize_hotels(raw)}
        elif name == "search_packages":
            return {"packages": search_packages_tool(**args)}
        elif name in mcp_tool_names:
            if not mcp_session:
                return {"error": "Real-world data tools are temporarily unavailable"}
            result = await mcp_session.call_tool(name, args)
            text = result.content[0].text if result.content else "{}"
            try:
                return json.loads(text)
            except json.JSONDecodeError:
                return {"result": text}
        else:
            return {"error": f"Unknown tool: {name}"}
    except Exception as e:
        import traceback
        print(f"TOOL ERROR in {name}: {e}")
        traceback.print_exc()
        return {"error": str(e)}


async def run_chat_with_tools(system: str, messages: list, max_rounds: int = 4) -> dict:
    last_flights = None
    last_hotels = None
    last_packages = None
    last_attractions = None
    last_events = None
    claude_tools = get_all_claude_tools()

    for _ in range(max_rounds):
        response = await anthropic_client.messages.create(
            model=CLAUDE_MODEL,
            max_tokens=1536,
            system=system,
            messages=messages,
            tools=claude_tools,
        )

        if response.stop_reason != "tool_use":
            reply = "".join(b.text for b in response.content if b.type == "text")
            return {"reply": reply, "flights": last_flights, "hotels": last_hotels, "packages": last_packages, "attractions": last_attractions, "events": last_events}

        messages.append({"role": "assistant", "content": response.content})

        tool_results = []
        for block in response.content:
            if block.type != "tool_use":
                continue
            result = await execute_tool(block.name, block.input or {})

            if "flights" in result and result["flights"]:
                last_flights = result["flights"]
            if "hotels" in result and result["hotels"]:
                last_hotels = result["hotels"]
            if "packages" in result and result["packages"]:
                last_packages = result["packages"]
            if "attractions" in result and result["attractions"]:
                last_attractions = result["attractions"]
            if "events" in result and result["events"]:
                last_events = result["events"]

            tool_results.append({
                "type": "tool_result",
                "tool_use_id": block.id,
                "content": json.dumps(result),
            })

        messages.append({"role": "user", "content": tool_results})

    final = await anthropic_client.messages.create(
        model=CLAUDE_MODEL,
        max_tokens=1536,
        system=system,
        messages=messages,
    )
    reply = "".join(b.text for b in final.content if b.type == "text")
    return {"reply": reply, "flights": last_flights, "hotels": last_hotels, "packages": last_packages, "attractions": last_attractions, "events": last_events}


def get_db():
    return psycopg2.connect(
        dbname=os.getenv("DB_NAME", "traveldb"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        host=os.getenv("DB_HOST", "localhost")
    )


def init_db():
    conn = get_db()
    cur = conn.cursor()
    cur.execute("""
        CREATE TABLE IF NOT EXISTS users (
            id SERIAL PRIMARY KEY,
            name TEXT NOT NULL,
            age INTEGER,
            phone TEXT,
            email TEXT UNIQUE NOT NULL,
            password_hash TEXT NOT NULL,
            social_handle TEXT,
            consent_given BOOLEAN DEFAULT true,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS conversations (
            id SERIAL PRIMARY KEY,
            session_id TEXT NOT NULL,
            user_id INTEGER REFERENCES users(id),
            role TEXT NOT NULL,
            message TEXT NOT NULL,
            timestamp TIMESTAMP DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS leads (
            id SERIAL PRIMARY KEY,
            session_id TEXT NOT NULL,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    cur.execute("""
        CREATE TABLE IF NOT EXISTS marketing_cookies (
            id SERIAL PRIMARY KEY,
            user_id INTEGER REFERENCES users(id),
            cookie_key TEXT NOT NULL,
            cookie_value TEXT,
            page_url TEXT,
            created_at TIMESTAMP DEFAULT NOW()
        )
    """)
    conn.commit()
    cur.close()
    conn.close()


init_db()


def hash_password(password: str) -> str:
    return bcrypt.hashpw(password.encode("utf-8"), bcrypt.gensalt()).decode("utf-8")


def verify_password(password: str, password_hash: str) -> bool:
    return bcrypt.checkpw(password.encode("utf-8"), password_hash.encode("utf-8"))


def create_token(user_id: int, email: str) -> str:
    payload = {
        "user_id": user_id,
        "email": email,
        "exp": datetime.utcnow() + timedelta(days=JWT_EXPIRY_DAYS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def create_agent_token(agent_id: int, email: str) -> str:
    payload = {
        "agent_id": agent_id,
        "email": email,
        "role": "agent",
        "exp": datetime.utcnow() + timedelta(days=JWT_EXPIRY_DAYS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def get_current_user(authorization: Optional[str]) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing or invalid Authorization header")
    token = authorization.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired, please log in again")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")
    return payload


def get_agent_from_token(authorization: Optional[str]) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing agent token")
    token = authorization.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if payload.get("role") != "agent":
            raise HTTPException(status_code=403, detail="Not an agent token")
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")


def create_influencer_token(influencer_id: int, email: str) -> str:
    payload = {
        "influencer_id": influencer_id,
        "email": email,
        "role": "influencer",
        "exp": datetime.utcnow() + timedelta(days=JWT_EXPIRY_DAYS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def get_influencer_from_token(authorization: Optional[str]) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing influencer token")
    token = authorization.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if payload.get("role") != "influencer":
            raise HTTPException(status_code=403, detail="Not an influencer token")
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")


def create_booking_with_commission(cur, pkg_id, user_id, lead_id, travellers, special_requests, referral_code=None, pay_with_wallet=False):
    """Creates a package_booking row with platform/influencer commission split computed
    and snapshotted at booking time, and credits the agent + influencer wallet balances.
    No real payment gateway exists yet — wallet_balance is an accounting ledger only.
    Commission is recognised at enquiry/booking time since there is currently no separate
    booking-confirmation step in the flow; reversed on cancellation.
    If pay_with_wallet is true, the customer's own wallet_balance must cover the full total
    (no partial/installment payments yet) and is debited immediately."""
    cur.execute("SELECT id, price, currency, agent_id FROM packages WHERE id=%s AND status='active'", (pkg_id,))
    pkg = cur.fetchone()
    if not pkg:
        raise HTTPException(status_code=404, detail="Package not found")
    total = float(pkg[1]) * travellers
    agent_id = pkg[3]

    paid_with_wallet = False
    if pay_with_wallet:
        cur.execute("SELECT wallet_balance FROM users WHERE id=%s", (user_id,))
        balance = float(cur.fetchone()[0])
        if balance < total:
            raise HTTPException(status_code=400, detail=f"Insufficient wallet balance: {balance:.2f} available, {total:.2f} required")
        paid_with_wallet = True

    cur.execute("SELECT commission_rate FROM agents WHERE id=%s", (agent_id,))
    agent_row = cur.fetchone()
    platform_rate = float(agent_row[0]) if agent_row and agent_row[0] is not None else 0.0
    platform_commission = round(total * platform_rate / 100, 2)

    influencer_id = None
    influencer_rate = None
    influencer_commission = None
    if referral_code:
        cur.execute("SELECT id, commission_rate FROM influencers WHERE referral_code=%s AND status='approved' AND is_active=true", (referral_code,))
        inf = cur.fetchone()
        if inf:
            influencer_id, influencer_rate = inf[0], float(inf[1])
            influencer_commission = round(total * influencer_rate / 100, 2)

    agent_payout = round(total - platform_commission, 2)

    cur.execute("""
        INSERT INTO package_bookings
            (package_id, user_id, lead_id, travellers, special_requests, total_price, status,
             influencer_id, platform_commission_rate, platform_commission_amount,
             influencer_commission_rate, influencer_commission_amount, agent_payout_amount,
             paid_with_wallet)
        VALUES (%s,%s,%s,%s,%s,%s,'pending',%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, (pkg_id, user_id, lead_id, travellers, special_requests, total,
          influencer_id, platform_rate, platform_commission,
          influencer_rate, influencer_commission, agent_payout, paid_with_wallet))
    booking_id = cur.fetchone()[0]

    if paid_with_wallet:
        cur.execute("UPDATE users SET wallet_balance = wallet_balance - %s WHERE id=%s", (total, user_id))
        cur.execute("""
            INSERT INTO wallet_transactions (user_id, type, amount, status, booking_id)
            VALUES (%s,'payment',%s,'completed',%s)
        """, (user_id, total, booking_id))

    cur.execute("UPDATE agents SET wallet_balance = wallet_balance + %s WHERE id=%s", (agent_payout, agent_id))
    if influencer_id:
        cur.execute("UPDATE influencers SET wallet_balance = wallet_balance + %s WHERE id=%s", (influencer_commission, influencer_id))

    return booking_id, total, pkg[2], paid_with_wallet


def reverse_booking_commission(cur, booking_id):
    """Reverses wallet credits for a booking being cancelled. Call before/along with
    setting status='cancelled'. If the booking was paid from the customer's own wallet,
    the refund is instant (no agent action needed) — returns 'processed' in that case so
    the caller can skip the usual 'requested' refund state; returns None otherwise so the
    caller falls back to its normal refund_status logic."""
    cur.execute("""
        SELECT pb.agent_payout_amount, pb.influencer_id, pb.influencer_commission_amount,
               p.agent_id, pb.paid_with_wallet, pb.total_price, pb.user_id
        FROM package_bookings pb JOIN packages p ON pb.package_id = p.id
        WHERE pb.id = %s
    """, (booking_id,))
    row = cur.fetchone()
    if not row:
        return None
    payout, influencer_id, influencer_commission, agent_id, paid_with_wallet, total_price, user_id = row
    if payout:
        cur.execute("UPDATE agents SET wallet_balance = wallet_balance - %s WHERE id=%s", (payout, agent_id))
    if influencer_id and influencer_commission:
        cur.execute("UPDATE influencers SET wallet_balance = wallet_balance - %s WHERE id=%s", (influencer_commission, influencer_id))
    if paid_with_wallet and total_price:
        cur.execute("UPDATE users SET wallet_balance = wallet_balance + %s WHERE id=%s", (total_price, user_id))
        cur.execute("""
            INSERT INTO wallet_transactions (user_id, type, amount, status, booking_id)
            VALUES (%s,'refund',%s,'completed',%s)
        """, (user_id, total_price, booking_id))
        return "processed"
    return None


def create_consultancy_request(cur, user_id, agent_id, session_id, message, pay_with_wallet=False):
    """Creates a consultancy_requests row. If the agent has a consultancy_rate set and the
    customer opted to pay_with_wallet, the rate is charged from their wallet immediately
    (same instant-debit pattern as create_booking_with_commission) and the request is
    rejected up front if the balance is short. Agents without a rate stay free/TBD, same
    as before this check existed - pay_with_wallet is simply ignored for them.
    When paid, the agent is credited their payout immediately too (rate minus platform
    commission, same commission_rate used for packages) - same instant-recognition timing
    as package bookings, so Module 4's payout processing can treat both the same way."""
    cur.execute("SELECT consultancy_rate, consultancy_currency, commission_rate FROM agents WHERE id=%s", (agent_id,))
    agent_row = cur.fetchone()
    if not agent_row:
        raise HTTPException(status_code=404, detail="Agent not found")
    rate, currency, agent_commission_rate = agent_row

    paid_with_wallet = False
    if pay_with_wallet and rate and float(rate) > 0:
        cur.execute("SELECT wallet_balance FROM users WHERE id=%s", (user_id,))
        balance = float(cur.fetchone()[0])
        if balance < float(rate):
            raise HTTPException(status_code=400, detail=f"Insufficient wallet balance: {balance:.2f} available, {float(rate):.2f} required")
        paid_with_wallet = True

    platform_rate = float(agent_commission_rate) if agent_commission_rate is not None else 0.0
    platform_commission = round(float(rate) * platform_rate / 100, 2) if paid_with_wallet else None
    agent_payout = round(float(rate) - platform_commission, 2) if paid_with_wallet else None

    cur.execute("""
        INSERT INTO consultancy_requests
            (user_id, agent_id, session_id, message, rate_agreed, paid_with_wallet,
             platform_commission_rate, platform_commission_amount, agent_payout_amount)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, (user_id, agent_id, session_id, message, rate if paid_with_wallet else None, paid_with_wallet,
          platform_rate if paid_with_wallet else None, platform_commission, agent_payout))
    req_id = cur.fetchone()[0]

    if paid_with_wallet:
        cur.execute("UPDATE users SET wallet_balance = wallet_balance - %s WHERE id=%s", (rate, user_id))
        cur.execute("""
            INSERT INTO wallet_transactions (user_id, type, amount, status, consultancy_request_id)
            VALUES (%s,'payment',%s,'completed',%s)
        """, (user_id, rate, req_id))
        cur.execute("UPDATE agents SET wallet_balance = wallet_balance + %s WHERE id=%s", (agent_payout, agent_id))

    return req_id, paid_with_wallet, float(rate) if paid_with_wallet else None, currency


# ─── REQUEST MODELS ───────────────────────────────────────────

class SignupRequest(BaseModel):
    name: str
    age: Optional[int] = None
    phone: Optional[str] = None
    email: EmailStr
    password: str
    social_handle: Optional[str] = None
    consent_given: bool = True


class LoginRequest(BaseModel):
    email: EmailStr
    password: str


class ChatRequest(BaseModel):
    message: str
    session_id: Optional[str] = None


class CookieEvent(BaseModel):
    cookie_key: str
    cookie_value: Optional[str] = None
    page_url: Optional[str] = None


class AgentRegisterRequest(BaseModel):
    name: str
    email: EmailStr
    password: str
    agency_name: Optional[str] = None
    phone: Optional[str] = None
    bio: Optional[str] = None
    specialties: Optional[str] = None
    consultancy_rate: Optional[float] = None
    consultancy_currency: str = "NZD"


class AgentLoginRequest(BaseModel):
    email: EmailStr
    password: str


class InfluencerRegisterRequest(BaseModel):
    name: str
    email: EmailStr
    password: str
    social_handle: Optional[str] = None
    bio: Optional[str] = None


class InfluencerLoginRequest(BaseModel):
    email: EmailStr
    password: str


class ItineraryDay(BaseModel):
    day: int
    title: str
    description: Optional[str] = None


class PackageRequest(BaseModel):
    title: str
    description: Optional[str] = None
    destination: str
    origin: Optional[str] = None
    duration_days: Optional[int] = None
    price: float
    currency: str = "NZD"
    includes: Optional[str] = None
    excludes: Optional[str] = None
    start_date: Optional[str] = None
    end_date: Optional[str] = None
    max_capacity: int = 10
    itinerary: Optional[List[ItineraryDay]] = None
    what_to_expect: Optional[str] = None
    ideal_for: Optional[str] = None
    group_size_fit: Optional[str] = None
    pace: Optional[str] = None


class LeadStatusUpdate(BaseModel):
    lead_status: str


class NotesUpdate(BaseModel):
    notes: str


class RejectionRequest(BaseModel):
    reason: Optional[str] = None


class CancelRequest(BaseModel):
    reason: Optional[str] = None


class CommissionRequest(BaseModel):
    commission_rate: float
    subscription_start: Optional[str] = None
    subscription_end: Optional[str] = None
    monthly_fee: Optional[float] = None


class ArticleRequest(BaseModel):
    type: str = "blog"
    title: str
    destination: Optional[str] = None
    summary: Optional[str] = None
    body: Optional[str] = None
    cover_emoji: Optional[str] = "🌿"


class ConsultancyRequest(BaseModel):
    agent_id: int
    session_id: Optional[str] = None
    message: Optional[str] = None
    pay_with_wallet: bool = False


# ─── USER AUTH ENDPOINTS ──────────────────────────────────────

@app.post("/signup")
async def signup(req: SignupRequest):
    if len(req.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id FROM users WHERE email=%s", (req.email,))
    if cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="An account with this email already exists")
    password_hash = hash_password(req.password)
    cur.execute(
        """INSERT INTO users (name, age, phone, email, password_hash, social_handle, consent_given)
           VALUES (%s, %s, %s, %s, %s, %s, %s) RETURNING id""",
        (req.name, req.age, req.phone, req.email, password_hash, req.social_handle, req.consent_given)
    )
    user_id = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    token = create_token(user_id, req.email)
    return {"token": token, "user_id": user_id, "name": req.name}


@app.post("/login")
async def login(req: LoginRequest):
    conn = get_db()
    cur = conn.cursor()
    cur.execute("SELECT id, name, password_hash FROM users WHERE email=%s", (req.email,))
    row = cur.fetchone()
    cur.close(); conn.close()
    if not row or not verify_password(req.password, row[2]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    user_id, name, _ = row
    token = create_token(user_id, req.email)
    return {"token": token, "user_id": user_id, "name": name}


# ─── PASSWORD RESET (travellers, agents, staff) ──────────────
# One shared pair of endpoints for all three account types rather than three near-duplicate
# routes - account_type picks which table gets read/written. Tokens are single-use, expire in
# 1 hour, and the forgot-password response is always the same generic message regardless of
# whether the email matched anything, to avoid leaking which emails have accounts.

_RESET_ACCOUNT_TABLES = {"user": "users", "agent": "agents", "staff": "staff"}


class ForgotPasswordRequest(BaseModel):
    email: str
    account_type: str


class ResetPasswordRequest(BaseModel):
    token: str
    new_password: str


@app.post("/auth/forgot-password")
async def forgot_password(req: ForgotPasswordRequest):
    if req.account_type not in _RESET_ACCOUNT_TABLES:
        raise HTTPException(status_code=400, detail="Invalid account type")
    table = _RESET_ACCOUNT_TABLES[req.account_type]
    conn = get_db(); cur = conn.cursor()
    cur.execute(f"SELECT id, name FROM {table} WHERE email=%s", (req.email,))
    row = cur.fetchone()
    if row:
        account_id, name = row
        token = secrets.token_urlsafe(32)
        cur.execute("""
            INSERT INTO password_reset_tokens (account_type, account_id, token, expires_at)
            VALUES (%s,%s,%s,NOW() + INTERVAL '1 hour')
        """, (req.account_type, account_id, token))
        conn.commit()
        reset_url = f"http://161.33.232.213/reset-password.html?token={token}"
        html = f"""
        <div style="font-family:sans-serif;max-width:480px;margin:0 auto">
          <h2 style="color:#1D6A4A">Reset your password</h2>
          <p>Hi {name},</p>
          <p>We received a request to reset your Aotearoa Travel password. Click below to choose
          a new one — this link expires in 1 hour.</p>
          <p><a href="{reset_url}" style="background:#1D6A4A;color:#fff;padding:10px 20px;border-radius:8px;text-decoration:none;display:inline-block">Reset Password</a></p>
          <p style="color:#6B6B65;font-size:12px">If you didn't request this, you can safely ignore this email.</p>
        </div>
        """
        threading.Thread(target=send_email, args=(req.email, "Reset your Aotearoa Travel password", html, "password_reset"), daemon=True).start()
    cur.close(); conn.close()
    return {"message": "If an account exists for that email, a reset link has been sent."}


@app.post("/auth/reset-password")
async def reset_password(req: ResetPasswordRequest):
    if len(req.new_password) < 8:
        raise HTTPException(status_code=400, detail="Password must be at least 8 characters")
    conn = get_db(); cur = conn.cursor()
    cur.execute(
        "SELECT account_type, account_id, expires_at, used_at FROM password_reset_tokens WHERE token=%s",
        (req.token,)
    )
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="Invalid or expired reset link")
    account_type, account_id, expires_at, used_at = row
    if used_at:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="This reset link has already been used")
    if expires_at < datetime.utcnow():
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="This reset link has expired")
    table = _RESET_ACCOUNT_TABLES[account_type]
    new_hash = hash_password(req.new_password)
    cur.execute(f"UPDATE {table} SET password_hash=%s WHERE id=%s", (new_hash, account_id))
    cur.execute("UPDATE password_reset_tokens SET used_at=NOW() WHERE token=%s", (req.token,))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Password updated. You can now log in."}


# ─── CHAT ENDPOINT ───────────────────────────────────────────

@app.post("/chat")
async def chat(req: ChatRequest, authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    user_id = user["user_id"]

    session_id = req.session_id or str(uuid.uuid4())
    conn = get_db()
    cur = conn.cursor()

    cur.execute("SELECT COUNT(*) FROM conversations WHERE session_id=%s", (session_id,))
    if cur.fetchone()[0] == 0:
        cur.execute("INSERT INTO leads (session_id) VALUES (%s)", (session_id,))

    cur.execute(
        "SELECT role, message FROM conversations WHERE session_id=%s ORDER BY timestamp",
        (session_id,)
    )
    history = [{"role": r, "content": m} for r, m in cur.fetchall()]

    cur.execute(
        "INSERT INTO conversations (session_id, user_id, role, message) VALUES (%s, %s, %s, %s)",
        (session_id, user_id, "user", req.message)
    )

    messages = history + [{"role": "user", "content": req.message}]
    result = await run_chat_with_tools(SYSTEM_PROMPT, messages)
    reply = result["reply"]

    cur.execute(
        "INSERT INTO conversations (session_id, user_id, role, message) VALUES (%s, %s, %s, %s)",
        (session_id, user_id, "assistant", reply)
    )
    conn.commit()
    cur.close()
    conn.close()

    def run_extraction():
        try:
            lead_extractor.extract_lead(user_id, session_id)
        except Exception as e:
            print(f"Lead extraction error: {e}")

    threading.Thread(target=run_extraction, daemon=True).start()

    return {
        "session_id": session_id,
        "reply": reply,
        "flights": result["flights"],
        "hotels": result["hotels"],
        "packages": result["packages"],
        "attractions": result["attractions"],
        "events": result["events"],
    }


@app.post("/track")
async def track_cookie(event: CookieEvent, authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    user_id = user["user_id"]
    conn = get_db()
    cur = conn.cursor()
    cur.execute(
        "INSERT INTO marketing_cookies (user_id, cookie_key, cookie_value, page_url) VALUES (%s, %s, %s, %s)",
        (user_id, event.cookie_key, event.cookie_value, event.page_url)
    )
    conn.commit(); cur.close(); conn.close()
    return {"status": "tracked"}


# ─── AGENT AUTH ENDPOINTS ────────────────────────────────────

@app.post("/agents/register")
async def agent_register(req: AgentRegisterRequest):
    if len(req.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id FROM agents WHERE email=%s", (req.email,))
    if cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="Email already registered")
    pw_hash = hash_password(req.password)
    cur.execute("""
        INSERT INTO agents (name, email, password_hash, agency_name, phone, bio,
            specialties, consultancy_rate, consultancy_currency)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, (req.name, req.email, pw_hash, req.agency_name, req.phone,
          req.bio, req.specialties, req.consultancy_rate, req.consultancy_currency))
    agent_id = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    return {"message": "Registration submitted. Awaiting admin approval.", "agent_id": agent_id}


@app.post("/agents/login")
async def agent_login(req: AgentLoginRequest):
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id, name, password_hash, status FROM agents WHERE email=%s", (req.email,))
    row = cur.fetchone()
    cur.close(); conn.close()
    if not row or not verify_password(req.password, row[2]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if row[3] == "pending":
        raise HTTPException(status_code=403, detail="Your registration is pending admin approval")
    if row[3] == "rejected":
        raise HTTPException(status_code=403, detail="Your registration was not approved")
    token = create_agent_token(row[0], req.email)
    return {"token": token, "agent_id": row[0], "name": row[1]}


@app.get("/agents/approved")
async def get_approved_agents():
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT id, name, agency_name, bio, specialties,
               consultancy_rate, consultancy_currency, profile_photo_url
        FROM agents WHERE status='approved' ORDER BY name
    """)
    cols = [d[0] for d in cur.description]
    rows = [dict(zip(cols, r)) for r in cur.fetchall()]
    cur.close(); conn.close()
    return rows


@app.get("/agents/me")
async def agent_me(authorization: Optional[str] = Header(None)):
    agent = get_agent_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT id, name, email, agency_name, phone, bio, specialties,
               consultancy_rate, consultancy_currency, status, created_at
        FROM agents WHERE id=%s
    """, (agent["agent_id"],))
    cols = [d[0] for d in cur.description]
    row = cur.fetchone()
    cur.close(); conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Agent not found")
    data = dict(zip(cols, row))
    if data.get("created_at"):
        data["created_at"] = data["created_at"].isoformat()
    return data


# ─── INFLUENCERS ───────────────────────────────────────────────

def generate_referral_code(name: str, cur) -> str:
    base = "".join(c.upper() if c.isalnum() else "" for c in name)[:8] or "INF"
    code = base
    n = 1
    while True:
        cur.execute("SELECT id FROM influencers WHERE referral_code=%s", (code,))
        if not cur.fetchone():
            return code
        n += 1
        code = f"{base}{n}"


@app.post("/influencers/register")
async def influencer_register(req: InfluencerRegisterRequest):
    if len(req.password) < 6:
        raise HTTPException(status_code=400, detail="Password must be at least 6 characters")
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id FROM influencers WHERE email=%s", (req.email,))
    if cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="Email already registered")
    pw_hash = hash_password(req.password)
    code = generate_referral_code(req.name, cur)
    cur.execute("""
        INSERT INTO influencers (name, email, password_hash, referral_code, social_handle, bio)
        VALUES (%s,%s,%s,%s,%s,%s) RETURNING id
    """, (req.name, req.email, pw_hash, code, req.social_handle, req.bio))
    influencer_id = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    return {"message": "Registration submitted. Awaiting admin approval.", "influencer_id": influencer_id, "referral_code": code}


@app.post("/influencers/login")
async def influencer_login(req: InfluencerLoginRequest):
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id, name, password_hash, status FROM influencers WHERE email=%s", (req.email,))
    row = cur.fetchone()
    cur.close(); conn.close()
    if not row or not verify_password(req.password, row[2]):
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if row[3] == "pending":
        raise HTTPException(status_code=403, detail="Your registration is pending admin approval")
    if row[3] == "rejected":
        raise HTTPException(status_code=403, detail="Your registration was not approved")
    token = create_influencer_token(row[0], req.email)
    return {"token": token, "influencer_id": row[0], "name": row[1]}


@app.get("/influencers/me")
async def influencer_me(authorization: Optional[str] = Header(None)):
    inf = get_influencer_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT id, name, email, referral_code, social_handle, bio, commission_rate,
               status, is_active, wallet_balance, created_at
        FROM influencers WHERE id=%s
    """, (inf["influencer_id"],))
    cols = [d[0] for d in cur.description]
    row = cur.fetchone()
    cur.close(); conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="Influencer not found")
    data = dict(zip(cols, row))
    if data.get("created_at"): data["created_at"] = data["created_at"].isoformat()
    data["wallet_balance"] = float(data["wallet_balance"])
    data["commission_rate"] = float(data["commission_rate"])
    return data


@app.get("/influencers/my-referrals")
async def influencer_my_referrals(authorization: Optional[str] = Header(None)):
    inf = get_influencer_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT pb.id, pb.status, pb.total_price, pb.influencer_commission_amount, pb.booked_at,
               p.title, p.destination
        FROM package_bookings pb JOIN packages p ON pb.package_id = p.id
        WHERE pb.influencer_id = %s ORDER BY pb.booked_at DESC
    """, (inf["influencer_id"],))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        if d.get("booked_at"): d["booked_at"] = d["booked_at"].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


# ─── ADMIN: INFLUENCER MANAGEMENT ─────────────────────────────

@app.get("/admin/influencers")
async def admin_list_influencers(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT i.id, i.name, i.email, i.referral_code, i.social_handle, i.commission_rate,
               i.status, i.is_active, i.wallet_balance, i.created_at, i.approved_at,
               COUNT(pb.id) as referral_count
        FROM influencers i
        LEFT JOIN package_bookings pb ON pb.influencer_id = i.id
        GROUP BY i.id ORDER BY i.created_at DESC
    """)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["created_at", "approved_at"]:
            if d.get(k): d[k] = d[k].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.post("/admin/influencers/{influencer_id}/approve")
async def admin_approve_influencer(influencer_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE influencers SET status='approved', approved_at=NOW() WHERE id=%s RETURNING id", (influencer_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Influencer not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Influencer approved"}


@app.post("/admin/influencers/{influencer_id}/reject")
async def admin_reject_influencer(influencer_id: int, req: RejectionRequest, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE influencers SET status='rejected', rejection_reason=%s WHERE id=%s RETURNING id", (req.reason, influencer_id))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Influencer not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Influencer rejected"}


@app.post("/admin/influencers/{influencer_id}/suspend")
async def admin_suspend_influencer(influencer_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE influencers SET is_active=false WHERE id=%s RETURNING id", (influencer_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Influencer not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Influencer suspended"}


@app.post("/admin/influencers/{influencer_id}/reactivate")
async def admin_reactivate_influencer(influencer_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE influencers SET is_active=true WHERE id=%s RETURNING id", (influencer_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Influencer not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Influencer reactivated"}


@app.delete("/admin/influencers/{influencer_id}")
async def admin_delete_influencer(influencer_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin"])
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("DELETE FROM influencers WHERE id=%s RETURNING id", (influencer_id,))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Influencer not found")
        conn.commit()
    except psycopg2.errors.ForeignKeyViolation:
        conn.rollback()
        raise HTTPException(status_code=400, detail="Cannot delete — this influencer has referred bookings on record. Suspend them instead.")
    finally:
        cur.close(); conn.close()
    return {"message": "Influencer deleted"}


@app.post("/admin/influencers/{influencer_id}/commission")
async def admin_set_influencer_commission(influencer_id: int, req: CommissionRequest, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE influencers SET commission_rate=%s WHERE id=%s RETURNING id", (req.commission_rate, influencer_id))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Influencer not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Commission rate updated"}


# ─── PACKAGES ENDPOINTS ──────────────────────────────────────

@app.post("/packages")
async def create_package(req: PackageRequest, authorization: Optional[str] = Header(None)):
    agent = get_agent_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    itinerary_json = json.dumps([d.dict() for d in req.itinerary]) if req.itinerary else None
    cur.execute("""
        INSERT INTO packages (agent_id, title, description, destination, origin,
            duration_days, price, currency, includes, excludes, start_date, end_date, max_capacity,
            itinerary, what_to_expect, ideal_for, group_size_fit, pace)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s::jsonb,%s,%s,%s,%s) RETURNING id
    """, (agent["agent_id"], req.title, req.description, req.destination, req.origin,
          req.duration_days, req.price, req.currency, req.includes, req.excludes,
          req.start_date, req.end_date, req.max_capacity,
          itinerary_json, req.what_to_expect, req.ideal_for, req.group_size_fit, req.pace))
    pkg_id = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    return {"message": "Package created", "package_id": pkg_id}


@app.put("/packages/{pkg_id}")
async def update_package(pkg_id: int, req: PackageRequest, authorization: Optional[str] = Header(None)):
    agent = get_agent_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    itinerary_json = json.dumps([d.dict() for d in req.itinerary]) if req.itinerary else None
    cur.execute("""
        UPDATE packages SET title=%s, description=%s, destination=%s, origin=%s,
            duration_days=%s, price=%s, currency=%s, includes=%s, excludes=%s,
            start_date=%s, end_date=%s, max_capacity=%s,
            itinerary=%s::jsonb, what_to_expect=%s, ideal_for=%s, group_size_fit=%s, pace=%s
        WHERE id=%s AND agent_id=%s RETURNING id
    """, (req.title, req.description, req.destination, req.origin,
          req.duration_days, req.price, req.currency, req.includes, req.excludes,
          req.start_date, req.end_date, req.max_capacity,
          itinerary_json, req.what_to_expect, req.ideal_for, req.group_size_fit, req.pace,
          pkg_id, agent["agent_id"]))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Package not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Package updated"}


@app.get("/packages/my")
async def my_packages(authorization: Optional[str] = Header(None)):
    agent = get_agent_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT p.*,
            (SELECT COUNT(*) FROM package_bookings pb
             WHERE pb.package_id=p.id AND pb.status!='cancelled') as booking_count
        FROM packages p WHERE p.agent_id=%s ORDER BY p.created_at DESC
    """, (agent["agent_id"],))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["start_date", "end_date", "created_at"]:
            if d.get(k): d[k] = str(d[k])
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.get("/packages/available")
async def available_packages():
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT p.*, a.name as agent_name, a.agency_name, a.profile_photo_url,
            (SELECT COUNT(*) FROM package_bookings pb
             WHERE pb.package_id=p.id AND pb.status!='cancelled') as booking_count
        FROM packages p
        JOIN agents a ON p.agent_id = a.id
        WHERE p.status='active' AND a.status='approved'
        ORDER BY p.created_at DESC
    """)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["start_date", "end_date", "created_at"]:
            if d.get(k): d[k] = str(d[k])
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.delete("/packages/{pkg_id}")
async def delete_package(pkg_id: int, authorization: Optional[str] = Header(None)):
    agent = get_agent_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute(
        "UPDATE packages SET status='inactive' WHERE id=%s AND agent_id=%s RETURNING id",
        (pkg_id, agent["agent_id"])
    )
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Package not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Package removed"}


@app.get("/packages/bookings")
async def agent_bookings(authorization: Optional[str] = Header(None)):
    agent = get_agent_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT pb.*, p.title as package_title, p.destination,
               u.name as user_name, u.email as user_email, u.phone as user_phone
        FROM package_bookings pb
        JOIN packages p ON pb.package_id = p.id
        JOIN users u ON pb.user_id = u.id
        WHERE p.agent_id=%s ORDER BY pb.booked_at DESC
    """, (agent["agent_id"],))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["booked_at", "confirmed_at", "completed_at", "cancelled_at", "refunded_at"]:
            if d.get(k): d[k] = d[k].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.get("/hotels/{hotel_id}/photos")
async def hotel_photos(hotel_id: str):
    """Proxies the RapidAPI hotel-photos lookup server-side, so the API key never has to
    ship in frontend JavaScript (browser JS is public - anything embedded there is exposed
    to every visitor, not just future readers of the source)."""
    try:
        return {"photos": booking_tools.get_hotel_photos(hotel_id)}
    except Exception:
        return {"photos": []}


@app.get("/packages/{pkg_id}")
async def get_package_detail(pkg_id: int):
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT p.*, a.name as agent_name, a.agency_name,
               a.email as agent_email, a.phone as agent_phone, a.bio as agent_bio,
               a.profile_photo_url,
               (SELECT COUNT(*) FROM package_bookings pb
                WHERE pb.package_id=p.id AND pb.status!='cancelled') as booking_count,
               (SELECT ROUND(AVG(rating),1) FROM reviews WHERE package_id=p.id AND is_approved=true) as avg_rating,
               (SELECT COUNT(*) FROM reviews WHERE package_id=p.id AND is_approved=true) as review_count
        FROM packages p
        JOIN agents a ON p.agent_id = a.id
        WHERE p.id=%s AND p.status='active'
    """, (pkg_id,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Package not found")
    cols = [d[0] for d in cur.description]
    d = dict(zip(cols, row))
    for k in ["start_date", "end_date", "created_at"]:
        if d.get(k): d[k] = str(d[k])
    if d.get("avg_rating") is not None: d["avg_rating"] = float(d["avg_rating"])
    cur.close(); conn.close()
    return d


@app.post("/packages/bookings/{booking_id}/refund")
async def process_booking_refund(booking_id: int, authorization: Optional[str] = Header(None)):
    agent = get_agent_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT pb.status, pb.refund_status, p.agent_id
        FROM package_bookings pb JOIN packages p ON pb.package_id = p.id
        WHERE pb.id = %s
    """, (booking_id,))
    row = cur.fetchone()
    if not row or row[2] != agent["agent_id"]:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Booking not found")
    if row[0] != "cancelled":
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="Only cancelled bookings can be refunded")
    if row[1] != "requested":
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail=f"Refund status is '{row[1]}', not awaiting processing")
    cur.execute("UPDATE package_bookings SET refund_status='processed', refunded_at=NOW() WHERE id=%s", (booking_id,))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Refund marked as processed"}


@app.post("/packages/bookings/{booking_id}/confirm")
async def confirm_booking(booking_id: int, authorization: Optional[str] = Header(None)):
    agent = get_agent_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT pb.status, p.agent_id
        FROM package_bookings pb JOIN packages p ON pb.package_id = p.id
        WHERE pb.id = %s
    """, (booking_id,))
    row = cur.fetchone()
    if not row or row[1] != agent["agent_id"]:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Booking not found")
    if row[0] != "pending":
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail=f"Only pending bookings can be confirmed (this one is {row[0]})")
    cur.execute("UPDATE package_bookings SET status='confirmed', confirmed_at=NOW() WHERE id=%s", (booking_id,))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Booking confirmed"}


@app.post("/packages/bookings/{booking_id}/complete")
async def complete_booking(booking_id: int, authorization: Optional[str] = Header(None)):
    agent = get_agent_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT pb.status, p.agent_id
        FROM package_bookings pb JOIN packages p ON pb.package_id = p.id
        WHERE pb.id = %s
    """, (booking_id,))
    row = cur.fetchone()
    if not row or row[1] != agent["agent_id"]:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Booking not found")
    if row[0] != "confirmed":
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail=f"Only confirmed bookings can be marked completed (this one is {row[0]})")
    cur.execute("UPDATE package_bookings SET status='completed', completed_at=NOW() WHERE id=%s", (booking_id,))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Booking marked completed"}


# ─── CONSULTANCY ENDPOINTS ───────────────────────────────────

@app.post("/consultancy/request")
async def request_consultancy(req: ConsultancyRequest, authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    conn = get_db(); cur = conn.cursor()
    try:
        req_id, paid_with_wallet, amount_charged, currency = create_consultancy_request(
            cur, user["user_id"], req.agent_id, req.session_id, req.message, req.pay_with_wallet)
        conn.commit()
    finally:
        cur.close(); conn.close()
    return {"message": "Consultancy request sent", "request_id": req_id,
            "paid_with_wallet": paid_with_wallet, "amount_charged": amount_charged, "currency": currency}


# ─── LEGACY LEADS ENDPOINTS ──────────────────────────────────

@app.get("/leads-data")
async def leads_data():
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("""
            SELECT el.id, el.session_id, el.name, el.destination, el.origin,
                   el.travel_dates, el.budget, el.group_size, el.cabin_class,
                   el.hotel_stars, el.hotel_location, el.special_requests,
                   el.readiness_score, el.readiness_reasoning, el.contacted,
                   el.extracted_at, el.lead_status, el.notes,
                   u.email, u.phone, u.social_handle
            FROM extracted_leads el
            LEFT JOIN users u ON el.user_id = u.id
            ORDER BY el.contacted ASC, el.readiness_score DESC, el.extracted_at DESC
        """)
        cols = [d[0] for d in cur.description]
        rows = [dict(zip(cols, row)) for row in cur.fetchall()]
        for r in rows:
            if r.get("extracted_at"):
                r["extracted_at"] = r["extracted_at"].isoformat()
        return rows
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        cur.close(); conn.close()


@app.post("/leads-data/{lead_id}/contacted")
async def mark_lead_contacted(lead_id: int):
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute(
            "UPDATE extracted_leads SET contacted=true WHERE id=%s RETURNING id",
            (lead_id,)
        )
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Lead not found")
        conn.commit()
        return {"status": "ok", "id": lead_id}
    except HTTPException:
        raise
    except Exception as e:
        raise HTTPException(status_code=500, detail=str(e))
    finally:
        cur.close(); conn.close()


# ─── ADMIN ENDPOINTS ─────────────────────────────────────────

@app.get("/admin/agents")
async def admin_list_agents(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT id, name, email, agency_name, phone, bio, specialties,
               consultancy_rate, consultancy_currency, status,
               rejection_reason, created_at, approved_at
        FROM agents ORDER BY created_at DESC
    """)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["created_at", "approved_at"]:
            if d.get(k): d[k] = d[k].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.post("/admin/agents/{agent_id}/approve")
async def admin_approve_agent(agent_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute(
        "UPDATE agents SET status='approved', approved_at=NOW() WHERE id=%s RETURNING id",
        (agent_id,)
    )
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Agent not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Agent approved"}


@app.post("/admin/agents/{agent_id}/reject")
async def admin_reject_agent(agent_id: int, req: RejectionRequest, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute(
        "UPDATE agents SET status='rejected', rejection_reason=%s WHERE id=%s RETURNING id",
        (req.reason, agent_id)
    )
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Agent not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Agent rejected"}


@app.get("/admin/leads")
async def admin_leads(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT el.*, u.email, u.phone, u.social_handle
        FROM extracted_leads el
        LEFT JOIN users u ON el.user_id = u.id
        ORDER BY el.extracted_at DESC
    """)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["extracted_at", "contacted_at", "status_updated_at"]:
            if d.get(k): d[k] = d[k].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.post("/admin/leads/{lead_id}/status")
async def admin_update_lead_status(lead_id: int, update: LeadStatusUpdate, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        UPDATE extracted_leads SET lead_status=%s, status_updated_at=NOW()
        WHERE id=%s RETURNING id
    """, (update.lead_status, lead_id))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Lead not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Status updated"}


@app.post("/admin/leads/{lead_id}/notes")
async def admin_save_notes(lead_id: int, data: NotesUpdate, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute(
        "UPDATE extracted_leads SET notes=%s WHERE id=%s RETURNING id",
        (data.notes, lead_id)
    )
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Lead not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Notes saved"}


# ─── MY TRIPS (CUSTOMER) ─────────────────────────────────────

@app.get("/my/bookings")
async def my_bookings(authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT pb.id, pb.status, pb.travellers, pb.total_price, pb.booked_at,
               pb.special_requests, pb.confirmed_at, pb.completed_at,
               pb.cancelled_at, pb.cancellation_reason, pb.refund_status, pb.refunded_at,
               p.id as package_id, p.title, p.destination, p.origin, p.duration_days,
               p.start_date, p.end_date, p.currency, p.includes,
               a.id as agent_id, a.name as agent_name, a.email as agent_email,
               a.phone as agent_phone, a.agency_name
        FROM package_bookings pb
        JOIN packages p ON pb.package_id = p.id
        JOIN agents a ON p.agent_id = a.id
        WHERE pb.user_id = %s
        ORDER BY pb.booked_at DESC
    """, (user["user_id"],))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["booked_at", "confirmed_at", "completed_at", "cancelled_at", "refunded_at", "start_date", "end_date"]:
            if d.get(k): d[k] = str(d[k])
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.post("/my/bookings/{booking_id}/cancel")
async def cancel_my_booking(booking_id: int, req: CancelRequest, authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT user_id, status, total_price FROM package_bookings WHERE id=%s", (booking_id,))
    row = cur.fetchone()
    if not row or row[0] != user["user_id"]:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Booking not found")
    if row[1] in ("cancelled", "completed"):
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail=f"Booking is already {row[1]} and cannot be cancelled")
    auto_refund_status = reverse_booking_commission(cur, booking_id)
    refund_status = auto_refund_status or ("requested" if row[2] and float(row[2]) > 0 else "none")
    cur.execute("""
        UPDATE package_bookings
        SET status='cancelled', cancelled_at=NOW(), cancellation_reason=%s,
            cancelled_by='customer', refund_status=%s
        WHERE id=%s
    """, (req.reason, refund_status, booking_id))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Booking cancelled", "refund_status": refund_status}


@app.get("/my/consultancy")
async def my_consultancy(authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT cr.id, cr.message, cr.status, cr.created_at, cr.responded_at,
               cr.rate_agreed, cr.cancelled_at, cr.cancellation_reason,
               cr.refund_status, cr.refunded_at,
               a.name as agent_name, a.email as agent_email,
               a.phone as agent_phone, a.agency_name,
               a.consultancy_rate, a.consultancy_currency
        FROM consultancy_requests cr
        JOIN agents a ON cr.agent_id = a.id
        WHERE cr.user_id = %s
        ORDER BY cr.created_at DESC
    """, (user["user_id"],))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["created_at", "responded_at", "cancelled_at", "refunded_at"]:
            if d.get(k): d[k] = d[k].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.post("/my/consultancy/{request_id}/cancel")
async def cancel_my_consultancy(request_id: int, req: CancelRequest, authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT user_id, status, rate_agreed, paid_with_wallet, agent_id, agent_payout_amount
        FROM consultancy_requests WHERE id=%s
    """, (request_id,))
    row = cur.fetchone()
    if not row or row[0] != user["user_id"]:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Consultancy request not found")
    if row[1] == "cancelled":
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="Request is already cancelled")
    rate_agreed, paid_with_wallet, agent_id, agent_payout = row[2], row[3], row[4], row[5]
    if paid_with_wallet and rate_agreed and float(rate_agreed) > 0:
        cur.execute("UPDATE users SET wallet_balance = wallet_balance + %s WHERE id=%s", (rate_agreed, user["user_id"]))
        cur.execute("""
            INSERT INTO wallet_transactions (user_id, type, amount, status, consultancy_request_id)
            VALUES (%s,'refund',%s,'completed',%s)
        """, (user["user_id"], rate_agreed, request_id))
        if agent_payout:
            cur.execute("UPDATE agents SET wallet_balance = wallet_balance - %s WHERE id=%s", (agent_payout, agent_id))
        refund_status = "processed"
    else:
        refund_status = "requested" if rate_agreed and float(rate_agreed) > 0 else "none"
    cur.execute("""
        UPDATE consultancy_requests
        SET status='cancelled', cancelled_at=NOW(), cancellation_reason=%s, refund_status=%s,
            refunded_at=CASE WHEN %s='processed' THEN NOW() ELSE refunded_at END
        WHERE id=%s
    """, (req.reason, refund_status, refund_status, request_id))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Consultancy request cancelled", "refund_status": refund_status}


class ConsultancyRespondRequest(BaseModel):
    status: str


@app.get("/consultancy/my-requests")
async def agent_consultancy_requests(authorization: Optional[str] = Header(None)):
    agent = get_agent_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT cr.id, cr.message, cr.status, cr.created_at, cr.responded_at,
               cr.rate_agreed, cr.paid_with_wallet, cr.agent_payout_amount,
               u.name as user_name, u.email as user_email, u.phone as user_phone
        FROM consultancy_requests cr
        JOIN users u ON cr.user_id = u.id
        WHERE cr.agent_id = %s
        ORDER BY cr.created_at DESC
    """, (agent["agent_id"],))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        if d.get("created_at"): d["created_at"] = d["created_at"].isoformat()
        if d.get("responded_at"): d["responded_at"] = d["responded_at"].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.post("/consultancy/{request_id}/respond")
async def agent_respond_consultancy(request_id: int, req: ConsultancyRespondRequest, authorization: Optional[str] = Header(None)):
    agent = get_agent_from_token(authorization)
    if req.status not in ("responded",):
        raise HTTPException(status_code=400, detail="Invalid status")
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT agent_id, status FROM consultancy_requests WHERE id=%s", (request_id,))
    row = cur.fetchone()
    if not row or row[0] != agent["agent_id"]:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Consultancy request not found")
    if row[1] == "cancelled":
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="Request was cancelled by the customer")
    cur.execute("""
        UPDATE consultancy_requests SET status=%s, responded_at=NOW() WHERE id=%s
    """, (req.status, request_id))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Marked as responded"}


@app.get("/my/sessions")
async def my_sessions(authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT session_id,
               MIN(timestamp) as started_at,
               MAX(timestamp) as last_message_at,
               COUNT(*) as message_count,
               (SELECT message FROM conversations c2
                WHERE c2.session_id = c.session_id AND c2.role = 'user'
                ORDER BY timestamp ASC LIMIT 1) as first_message
        FROM conversations c
        WHERE user_id = %s
        GROUP BY session_id
        ORDER BY last_message_at DESC
    """, (user["user_id"],))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["started_at", "last_message_at"]:
            if d.get(k): d[k] = d[k].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.get("/my/profile")
async def my_profile(authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT id, name, email, phone, social_handle, created_at
        FROM users WHERE id = %s
    """, (user["user_id"],))
    cols = [d[0] for d in cur.description]
    row = cur.fetchone()
    cur.close(); conn.close()
    if not row:
        raise HTTPException(status_code=404, detail="User not found")
    d = dict(zip(cols, row))
    if d.get("created_at"): d["created_at"] = d["created_at"].isoformat()
    return d


# ─── TRAVELLER WALLET ──────────────────────────────────────────
# No real payment gateway exists yet, so top-ups follow a manual-reconciliation
# flow: the customer records that they've paid (e.g. bank transfer) with a
# reference note, and staff confirm it against their bank statement before the
# wallet is credited. Payments and refunds against bookings are instant since
# they only move the platform's own ledger.

class WalletTopupRequest(BaseModel):
    amount: float
    method_note: Optional[str] = None


@app.get("/wallet/me")
async def wallet_me(authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT wallet_balance FROM users WHERE id=%s", (user["user_id"],))
    balance = float(cur.fetchone()[0])
    cur.execute("""
        SELECT id, type, amount, status, booking_id, method_note, created_at, confirmed_at
        FROM wallet_transactions WHERE user_id=%s ORDER BY created_at DESC LIMIT 50
    """, (user["user_id"],))
    cols = [d[0] for d in cur.description]
    txns = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        d["amount"] = float(d["amount"])
        for k in ["created_at", "confirmed_at"]:
            if d.get(k): d[k] = d[k].isoformat()
        txns.append(d)
    cur.close(); conn.close()
    return {"wallet_balance": balance, "transactions": txns}


@app.post("/wallet/topup-request")
async def wallet_topup_request(req: WalletTopupRequest, authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    if req.amount <= 0:
        raise HTTPException(status_code=400, detail="Amount must be greater than zero")
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO wallet_transactions (user_id, type, amount, status, method_note)
        VALUES (%s,'topup_requested',%s,'pending',%s) RETURNING id
    """, (user["user_id"], req.amount, req.method_note))
    txn_id = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    return {"message": "Top-up requested. Your wallet will be credited once our team confirms payment.", "transaction_id": txn_id}


@app.get("/admin/wallet/topups")
async def admin_list_topups(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT wt.id, wt.user_id, u.name as user_name, u.email as user_email,
               wt.amount, wt.status, wt.method_note, wt.created_at, wt.confirmed_at
        FROM wallet_transactions wt JOIN users u ON wt.user_id = u.id
        WHERE wt.type = 'topup_requested'
        ORDER BY wt.created_at DESC
    """)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        d["amount"] = float(d["amount"])
        for k in ["created_at", "confirmed_at"]:
            if d.get(k): d[k] = d[k].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.post("/admin/wallet/topups/{txn_id}/confirm")
async def admin_confirm_topup(txn_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT user_id, amount, status FROM wallet_transactions WHERE id=%s AND type='topup_requested'", (txn_id,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Top-up request not found")
    if row[2] != "pending":
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail=f"This request is already {row[2]}")
    user_id, amount = row[0], float(row[1])
    cur.execute("UPDATE users SET wallet_balance = wallet_balance + %s WHERE id=%s", (amount, user_id))
    cur.execute("""
        UPDATE wallet_transactions SET status='completed', confirmed_at=NOW(), confirmed_by_staff_id=%s
        WHERE id=%s
    """, (staff["staff_id"], txn_id))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Top-up confirmed and wallet credited"}


@app.post("/admin/wallet/topups/{txn_id}/reject")
async def admin_reject_topup(txn_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT status FROM wallet_transactions WHERE id=%s AND type='topup_requested'", (txn_id,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Top-up request not found")
    if row[0] != "pending":
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail=f"This request is already {row[0]}")
    cur.execute("""
        UPDATE wallet_transactions SET status='rejected', confirmed_at=NOW(), confirmed_by_staff_id=%s
        WHERE id=%s
    """, (staff["staff_id"], txn_id))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Top-up request rejected"}


# ─── HEALTH ──────────────────────────────────────────────────

@app.get("/health")
async def health():
    return {"status": "ok"}


# ─── PACKAGE ENQUIRY ─────────────────────────────────────────

class EnquiryRequest(BaseModel):
    travellers: int = 1
    travel_dates: Optional[str] = None
    special_requests: Optional[str] = None
    referral_code: Optional[str] = None
    pay_with_wallet: bool = False

@app.post("/packages/{pkg_id}/enquire")
async def package_enquire(pkg_id: int, req: EnquiryRequest, authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    user_id = user["user_id"]
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("SELECT id FROM extracted_leads WHERE user_id=%s ORDER BY extracted_at DESC LIMIT 1", (user_id,))
        lead_row = cur.fetchone()
        lead_id = lead_row[0] if lead_row else None
        booking_id, total, currency, paid_with_wallet = create_booking_with_commission(
            cur, pkg_id, user_id, lead_id, req.travellers, req.special_requests, req.referral_code, req.pay_with_wallet)
        if lead_id:
            cur.execute("UPDATE extracted_leads SET lead_status='customer', status_updated_at=NOW() WHERE id=%s", (lead_id,))
        conn.commit()
    finally:
        cur.close(); conn.close()
    return {"message": "Enquiry submitted successfully", "booking_id": booking_id, "total_price": total, "currency": currency, "paid_with_wallet": paid_with_wallet}


# ─── STAFF AUTH & MANAGEMENT ─────────────────────────────────

class StaffLoginRequest(BaseModel):
    email: EmailStr
    password: str

class StaffCreateRequest(BaseModel):
    name: str
    email: EmailStr
    password: str
    role: str = "support_staff"

class TaskCreateRequest(BaseModel):
    lead_id: Optional[int] = None
    assigned_to: int
    title: str
    description: Optional[str] = None
    priority: str = "medium"
    due_date: Optional[str] = None

class TaskUpdateRequest(BaseModel):
    status: str
    notes: Optional[str] = None

class ActivityLogRequest(BaseModel):
    action: str
    entity_type: Optional[str] = None
    entity_id: Optional[int] = None
    details: Optional[str] = None


def create_staff_token(staff_id: int, email: str, role: str) -> str:
    payload = {
        "staff_id": staff_id,
        "email": email,
        "role": role,
        "token_type": "staff",
        "exp": datetime.utcnow() + timedelta(days=JWT_EXPIRY_DAYS),
    }
    return jwt.encode(payload, JWT_SECRET, algorithm=JWT_ALGORITHM)


def get_staff_from_token(authorization: Optional[str]) -> dict:
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(status_code=401, detail="Missing staff token")
    token = authorization.split(" ", 1)[1]
    try:
        payload = jwt.decode(token, JWT_SECRET, algorithms=[JWT_ALGORITHM])
        if payload.get("token_type") != "staff":
            raise HTTPException(status_code=403, detail="Not a staff token")
        return payload
    except jwt.ExpiredSignatureError:
        raise HTTPException(status_code=401, detail="Token expired")
    except jwt.InvalidTokenError:
        raise HTTPException(status_code=401, detail="Invalid token")


def require_role(staff: dict, allowed_roles: list):
    if staff.get("role") not in allowed_roles:
        raise HTTPException(status_code=403, detail="Insufficient permissions")


@app.post("/staff/login")
async def staff_login(req: StaffLoginRequest):
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id, name, password_hash, role, is_active FROM staff WHERE email=%s", (req.email,))
    row = cur.fetchone()
    if not row or not verify_password(req.password, row[2]):
        cur.close(); conn.close()
        raise HTTPException(status_code=401, detail="Invalid email or password")
    if not row[4]:
        cur.close(); conn.close()
        raise HTTPException(status_code=403, detail="Your account has been deactivated")
    cur.execute("UPDATE staff SET last_login=NOW() WHERE id=%s", (row[0],))
    conn.commit(); cur.close(); conn.close()
    token = create_staff_token(row[0], req.email, row[3])
    return {"token": token, "staff_id": row[0], "name": row[1], "role": row[3]}


@app.post("/staff/create")
async def create_staff(req: StaffCreateRequest, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    # sales_manager can only create support_staff
    if staff["role"] == "sales_manager" and req.role not in ["support_staff"]:
        raise HTTPException(status_code=403, detail="Sales managers can only create support staff accounts")
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id FROM staff WHERE email=%s", (req.email,))
    if cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="Email already registered")
    pw_hash = hash_password(req.password)
    cur.execute("""
        INSERT INTO staff (name, email, password_hash, role, created_by)
        VALUES (%s,%s,%s,%s,%s) RETURNING id
    """, (req.name, req.email, pw_hash, req.role, staff["staff_id"]))
    new_id = cur.fetchone()[0]
    cur.execute("INSERT INTO activity_log (staff_id, action, entity_type, entity_id, details) VALUES (%s,%s,%s,%s,%s)",
        (staff["staff_id"], "created_staff", "staff", new_id, f"Created {req.role} account for {req.name}"))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Staff account created", "staff_id": new_id}


@app.get("/staff/list")
async def list_staff(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT s.id, s.name, s.email, s.role, s.is_active, s.last_login, s.created_at,
               c.name as created_by_name
        FROM staff s
        LEFT JOIN staff c ON s.created_by = c.id
        ORDER BY s.created_at DESC
    """)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["last_login", "created_at"]:
            if d.get(k): d[k] = d[k].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.post("/staff/{staff_id}/deactivate")
async def deactivate_staff(staff_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE staff SET is_active=false WHERE id=%s RETURNING id", (staff_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Staff not found")
    cur.execute("INSERT INTO activity_log (staff_id, action, entity_type, entity_id) VALUES (%s,%s,%s,%s)",
        (staff["staff_id"], "deactivated_staff", "staff", staff_id))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Staff deactivated"}


@app.post("/staff/{staff_id}/activate")
async def activate_staff(staff_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE staff SET is_active=true WHERE id=%s RETURNING id", (staff_id,))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Staff activated"}


@app.delete("/staff/{staff_id}")
async def delete_staff(staff_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin"])
    if staff_id == staff["staff_id"]:
        raise HTTPException(status_code=400, detail="Cannot delete your own account")
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("DELETE FROM staff WHERE id=%s RETURNING id", (staff_id,))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Staff not found")
        conn.commit()
    except psycopg2.errors.ForeignKeyViolation:
        conn.rollback()
        raise HTTPException(status_code=400, detail="Cannot delete — this staff member has tasks, activity log entries, or authored content on record. Deactivate them instead.")
    finally:
        cur.close(); conn.close()
    return {"message": "Staff deleted"}


# ─── ADMIN: TRAVELLER (USER) MANAGEMENT ──────────────────────

@app.get("/admin/users")
async def admin_list_users(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT u.id, u.name, u.email, u.phone, u.is_active, u.created_at, u.wallet_balance,
               COUNT(DISTINCT pb.id) as booking_count,
               COUNT(DISTINCT cr.id) as consultancy_count
        FROM users u
        LEFT JOIN package_bookings pb ON pb.user_id = u.id
        LEFT JOIN consultancy_requests cr ON cr.user_id = u.id
        GROUP BY u.id ORDER BY u.created_at DESC
    """)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        if d.get("created_at"): d["created_at"] = d["created_at"].isoformat()
        d["wallet_balance"] = float(d["wallet_balance"])
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.get("/admin/users/{user_id}/bookings")
async def admin_user_bookings(user_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT pb.id, pb.status, pb.travellers, pb.total_price, pb.booked_at,
               pb.refund_status, p.title, p.destination
        FROM package_bookings pb JOIN packages p ON pb.package_id = p.id
        WHERE pb.user_id = %s ORDER BY pb.booked_at DESC
    """, (user_id,))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        if d.get("booked_at"): d["booked_at"] = d["booked_at"].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.post("/admin/bookings/{booking_id}/cancel")
async def admin_cancel_booking(booking_id: int, req: CancelRequest, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT status, total_price FROM package_bookings WHERE id=%s", (booking_id,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Booking not found")
    if row[0] in ("cancelled", "completed"):
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail=f"Booking is already {row[0]}")
    auto_refund_status = reverse_booking_commission(cur, booking_id)
    refund_status = auto_refund_status or ("requested" if row[1] and float(row[1]) > 0 else "none")
    cur.execute("""
        UPDATE package_bookings
        SET status='cancelled', cancelled_at=NOW(), cancellation_reason=%s,
            cancelled_by='admin', refund_status=%s
        WHERE id=%s
    """, (req.reason, refund_status, booking_id))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Booking cancelled by admin", "refund_status": refund_status}


@app.post("/admin/users/{user_id}/suspend")
async def admin_suspend_user(user_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE users SET is_active=false WHERE id=%s RETURNING id", (user_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="User not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "User suspended"}


@app.post("/admin/users/{user_id}/reactivate")
async def admin_reactivate_user(user_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE users SET is_active=true WHERE id=%s RETURNING id", (user_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="User not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "User reactivated"}


class AdminUserUpdate(BaseModel):
    name: Optional[str] = None
    email: Optional[str] = None
    phone: Optional[str] = None


@app.patch("/admin/users/{user_id}")
async def admin_update_user(user_id: int, req: AdminUserUpdate, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id FROM users WHERE id=%s", (user_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="User not found")

    fields, values = [], []
    if req.name is not None:
        name = req.name.strip()
        if not name:
            cur.close(); conn.close()
            raise HTTPException(status_code=400, detail="Name cannot be empty")
        fields.append("name=%s"); values.append(name)
    if req.email is not None:
        email = req.email.strip().lower()
        if not email:
            cur.close(); conn.close()
            raise HTTPException(status_code=400, detail="Email cannot be empty")
        cur.execute("SELECT id FROM users WHERE email=%s AND id!=%s", (email, user_id))
        if cur.fetchone():
            cur.close(); conn.close()
            raise HTTPException(status_code=400, detail="Email already in use by another traveller")
        fields.append("email=%s"); values.append(email)
    if req.phone is not None:
        fields.append("phone=%s"); values.append(req.phone.strip() or None)

    if not fields:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="Nothing to update")

    values.append(user_id)
    cur.execute(f"UPDATE users SET {', '.join(fields)} WHERE id=%s", values)
    conn.commit(); cur.close(); conn.close()
    return {"message": "Traveller updated"}


@app.delete("/admin/users/{user_id}")
async def admin_delete_user(user_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin"])
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("DELETE FROM users WHERE id=%s RETURNING id", (user_id,))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="User not found")
        conn.commit()
    except psycopg2.errors.ForeignKeyViolation:
        conn.rollback()
        raise HTTPException(status_code=400, detail="Cannot delete — this traveller has bookings, reviews, or chat history on record. Suspend them instead.")
    finally:
        cur.close(); conn.close()
    return {"message": "User deleted"}


# ─── ADMIN: AGENT MANAGEMENT (staff-JWT) ─────────────────────
# Complements the legacy x-admin-password-gated /admin/agents/* approve/reject
# routes above. TODO: consolidate both onto one auth scheme (tracked in notes).

@app.get("/admin/agents/full")
async def admin_list_agents_full(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT a.id, a.name, a.email, a.agency_name, a.phone, a.status, a.is_active,
               a.commission_rate, a.subscription_start, a.subscription_end,
               a.monthly_fee, a.wallet_balance, a.rejection_reason,
               a.created_at, a.approved_at,
               COUNT(DISTINCT p.id) as package_count,
               COUNT(DISTINCT pb.id) as booking_count
        FROM agents a
        LEFT JOIN packages p ON p.agent_id = a.id
        LEFT JOIN package_bookings pb ON pb.package_id = p.id
        GROUP BY a.id ORDER BY a.created_at DESC
    """)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["created_at", "approved_at", "subscription_start", "subscription_end"]:
            if d.get(k): d[k] = str(d[k])
        if d.get("monthly_fee") is not None: d["monthly_fee"] = float(d["monthly_fee"])
        if d.get("wallet_balance") is not None: d["wallet_balance"] = float(d["wallet_balance"])
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.post("/admin/agents/{agent_id}/suspend")
async def admin_suspend_agent(agent_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE agents SET is_active=false WHERE id=%s RETURNING id", (agent_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Agent not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Agent suspended"}


@app.post("/admin/agents/{agent_id}/reactivate")
async def admin_reactivate_agent(agent_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE agents SET is_active=true WHERE id=%s RETURNING id", (agent_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Agent not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Agent reactivated"}


@app.delete("/admin/agents/{agent_id}")
async def admin_delete_agent(agent_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin"])
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("DELETE FROM agents WHERE id=%s RETURNING id", (agent_id,))
        if not cur.fetchone():
            raise HTTPException(status_code=404, detail="Agent not found")
        conn.commit()
    except psycopg2.errors.ForeignKeyViolation:
        conn.rollback()
        raise HTTPException(status_code=400, detail="Cannot delete — this agent has packages, bookings, or reviews on record. Suspend them instead.")
    finally:
        cur.close(); conn.close()
    return {"message": "Agent deleted"}


@app.post("/admin/agents/{agent_id}/commission")
async def admin_set_commission(agent_id: int, req: CommissionRequest, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        UPDATE agents SET commission_rate=%s, subscription_start=%s, subscription_end=%s,
               monthly_fee=COALESCE(%s, monthly_fee)
        WHERE id=%s RETURNING id
    """, (req.commission_rate, req.subscription_start, req.subscription_end, req.monthly_fee, agent_id))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Agent not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Agent terms updated"}


# ─── PAYOUTS (Module 4: paying out agent/influencer wallet balances) ─
# wallet_balance is a running ledger credited automatically at booking/consultation time
# (see create_booking_with_commission / create_consultancy_request) - these endpoints are
# for staff to record that money was actually paid out to the agent/influencer's real bank
# account (outside this system, since there's no payment gateway), same manual-reconciliation
# pattern already used for traveller wallet top-ups.

class PayoutRequest(BaseModel):
    amount: float
    method_note: Optional[str] = None


@app.post("/admin/agents/{agent_id}/payout")
async def payout_agent(agent_id: int, req: PayoutRequest, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    if req.amount <= 0:
        raise HTTPException(status_code=400, detail="Payout amount must be positive")
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT wallet_balance FROM agents WHERE id=%s", (agent_id,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Agent not found")
    balance = float(row[0])
    if req.amount > balance:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail=f"Payout exceeds wallet balance: {balance:.2f} available, {req.amount:.2f} requested")
    cur.execute("UPDATE agents SET wallet_balance = wallet_balance - %s WHERE id=%s", (req.amount, agent_id))
    cur.execute("""
        INSERT INTO payouts (agent_id, type, amount, method_note, staff_id)
        VALUES (%s,'payout',%s,%s,%s)
    """, (agent_id, req.amount, req.method_note, staff["staff_id"]))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Payout recorded"}


@app.post("/admin/agents/{agent_id}/charge-monthly-fee")
async def charge_agent_monthly_fee(agent_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT monthly_fee FROM agents WHERE id=%s", (agent_id,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Agent not found")
    fee = float(row[0] or 0)
    if fee <= 0:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail="This agent has no monthly fee configured")
    cur.execute("UPDATE agents SET wallet_balance = wallet_balance - %s WHERE id=%s", (fee, agent_id))
    cur.execute("""
        INSERT INTO payouts (agent_id, type, amount, method_note, staff_id)
        VALUES (%s,'monthly_fee_charge',%s,'Subscription fee',%s)
    """, (agent_id, fee, staff["staff_id"]))
    conn.commit(); cur.close(); conn.close()
    return {"message": f"Monthly fee of {fee:.2f} charged"}


@app.get("/admin/agents/{agent_id}/payouts")
async def agent_payout_history(agent_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT p.id, p.type, p.amount, p.method_note, p.created_at, s.name as staff_name
        FROM payouts p LEFT JOIN staff s ON p.staff_id = s.id
        WHERE p.agent_id = %s ORDER BY p.created_at DESC
    """, (agent_id,))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        if d.get("created_at"): d["created_at"] = d["created_at"].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.post("/admin/influencers/{influencer_id}/payout")
async def payout_influencer(influencer_id: int, req: PayoutRequest, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    if req.amount <= 0:
        raise HTTPException(status_code=400, detail="Payout amount must be positive")
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT wallet_balance FROM influencers WHERE id=%s", (influencer_id,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Influencer not found")
    balance = float(row[0])
    if req.amount > balance:
        cur.close(); conn.close()
        raise HTTPException(status_code=400, detail=f"Payout exceeds wallet balance: {balance:.2f} available, {req.amount:.2f} requested")
    cur.execute("UPDATE influencers SET wallet_balance = wallet_balance - %s WHERE id=%s", (req.amount, influencer_id))
    cur.execute("""
        INSERT INTO payouts (influencer_id, type, amount, method_note, staff_id)
        VALUES (%s,'payout',%s,%s,%s)
    """, (influencer_id, req.amount, req.method_note, staff["staff_id"]))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Payout recorded"}


@app.get("/admin/influencers/{influencer_id}/payouts")
async def influencer_payout_history(influencer_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT p.id, p.type, p.amount, p.method_note, p.created_at, s.name as staff_name
        FROM payouts p LEFT JOIN staff s ON p.staff_id = s.id
        WHERE p.influencer_id = %s ORDER BY p.created_at DESC
    """, (influencer_id,))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        if d.get("created_at"): d["created_at"] = d["created_at"].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


# ─── CONTENT MANAGEMENT (blog posts / destination guides) ────

def slugify(title: str) -> str:
    keep = "".join(c.lower() if c.isalnum() else "-" for c in title)
    while "--" in keep: keep = keep.replace("--", "-")
    return keep.strip("-")[:80] or "article"

@app.get("/content")
async def public_list_content(type: Optional[str] = None):
    conn = get_db(); cur = conn.cursor()
    q = "SELECT id, type, title, slug, destination, summary, cover_emoji, published_at FROM content_articles WHERE status='published'"
    params = []
    if type:
        q += " AND type=%s"; params.append(type)
    q += " ORDER BY published_at DESC"
    cur.execute(q, params)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        if d.get("published_at"): d["published_at"] = d["published_at"].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows

@app.get("/content/{slug}")
async def public_get_content(slug: str):
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        UPDATE content_articles SET view_count = view_count + 1
        WHERE slug=%s AND status='published' RETURNING
        id, type, title, slug, destination, summary, body, cover_emoji, view_count, published_at
    """, (slug,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Article not found")
    cols = [d[0] for d in cur.description]
    conn.commit()
    d = dict(zip(cols, row))
    if d.get("published_at"): d["published_at"] = d["published_at"].isoformat()
    cur.close(); conn.close()
    return d

@app.get("/admin/content")
async def admin_list_content(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT ca.id, ca.type, ca.title, ca.slug, ca.destination, ca.status,
               ca.view_count, ca.published_at, ca.created_at, s.name as author_name
        FROM content_articles ca LEFT JOIN staff s ON ca.author_staff_id = s.id
        ORDER BY ca.created_at DESC
    """)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["published_at", "created_at"]:
            if d.get(k): d[k] = d[k].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows

@app.get("/admin/content/{article_id}")
async def admin_get_content(article_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT * FROM content_articles WHERE id=%s", (article_id,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Article not found")
    cols = [d[0] for d in cur.description]
    d = dict(zip(cols, row))
    for k in ["published_at", "created_at", "updated_at"]:
        if d.get(k): d[k] = d[k].isoformat()
    cur.close(); conn.close()
    return d

@app.post("/admin/content")
async def admin_create_content(req: ArticleRequest, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    base_slug = slugify(req.title)
    slug = base_slug
    n = 1
    while True:
        cur.execute("SELECT id FROM content_articles WHERE slug=%s", (slug,))
        if not cur.fetchone(): break
        n += 1; slug = f"{base_slug}-{n}"
    cur.execute("""
        INSERT INTO content_articles (type, title, slug, destination, summary, body, cover_emoji, author_staff_id)
        VALUES (%s,%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, (req.type, req.title, slug, req.destination, req.summary, req.body, req.cover_emoji, staff["staff_id"]))
    new_id = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    return {"message": "Article created", "id": new_id, "slug": slug}

@app.put("/admin/content/{article_id}")
async def admin_update_content(article_id: int, req: ArticleRequest, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        UPDATE content_articles SET type=%s, title=%s, destination=%s, summary=%s,
               body=%s, cover_emoji=%s, updated_at=NOW()
        WHERE id=%s RETURNING id
    """, (req.type, req.title, req.destination, req.summary, req.body, req.cover_emoji, article_id))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Article not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Article updated"}

@app.post("/admin/content/{article_id}/publish")
async def admin_publish_content(article_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE content_articles SET status='published', published_at=NOW() WHERE id=%s RETURNING id", (article_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Article not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Article published"}

@app.post("/admin/content/{article_id}/unpublish")
async def admin_unpublish_content(article_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE content_articles SET status='draft' WHERE id=%s RETURNING id", (article_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Article not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Article unpublished"}

@app.delete("/admin/content/{article_id}")
async def admin_delete_content(article_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("DELETE FROM content_articles WHERE id=%s RETURNING id", (article_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Article not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Article deleted"}


# ─── UGC MODERATION (reviews) ─────────────────────────────────

@app.get("/admin/reviews")
async def admin_list_reviews(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT r.id, r.rating, r.title, r.comment, r.is_approved, r.created_at,
               u.name as reviewer_name, a.name as agent_name, p.title as package_title
        FROM reviews r
        LEFT JOIN users u ON r.user_id = u.id
        LEFT JOIN agents a ON r.agent_id = a.id
        LEFT JOIN packages p ON r.package_id = p.id
        ORDER BY r.created_at DESC
    """)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        if d.get("created_at"): d["created_at"] = d["created_at"].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows

@app.post("/admin/reviews/{review_id}/toggle")
async def admin_toggle_review(review_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager", "support_staff"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE reviews SET is_approved = NOT is_approved WHERE id=%s RETURNING is_approved", (review_id,))
    row = cur.fetchone()
    if not row:
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Review not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Review updated", "is_approved": row[0]}

@app.delete("/admin/reviews/{review_id}")
async def admin_delete_review(review_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("DELETE FROM reviews WHERE id=%s RETURNING id", (review_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Review not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Review deleted"}


@app.get("/staff/me")
async def staff_me(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("SELECT id, name, email, role, is_active, last_login, created_at FROM staff WHERE id=%s", (staff["staff_id"],))
    cols = [d[0] for d in cur.description]
    row = cur.fetchone()
    cur.close(); conn.close()
    if not row: raise HTTPException(status_code=404, detail="Not found")
    d = dict(zip(cols, row))
    for k in ["last_login", "created_at"]:
        if d.get(k): d[k] = d[k].isoformat()
    return d


# ─── TASKS ───────────────────────────────────────────────────

@app.post("/tasks")
async def create_task(req: TaskCreateRequest, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO tasks (lead_id, assigned_to, created_by, title, description, priority, due_date)
        VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, (req.lead_id, req.assigned_to, staff["staff_id"], req.title, req.description, req.priority, req.due_date))
    task_id = cur.fetchone()[0]
    cur.execute("INSERT INTO activity_log (staff_id, action, entity_type, entity_id, details) VALUES (%s,%s,%s,%s,%s)",
        (staff["staff_id"], "created_task", "task", task_id, f"Assigned to staff #{req.assigned_to}: {req.title}"))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Task created", "task_id": task_id}


@app.get("/tasks/my")
async def my_tasks(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT t.id, t.title, t.description, t.priority, t.status,
               t.due_date, t.created_at, t.completed_at,
               el.name as lead_name, el.destination, el.email as lead_email,
               el.phone as lead_phone, el.readiness_score,
               s.name as created_by_name
        FROM tasks t
        LEFT JOIN extracted_leads el ON t.lead_id = el.id
        LEFT JOIN staff s ON t.created_by = s.id
        WHERE t.assigned_to = %s
        ORDER BY
            CASE t.status WHEN 'pending' THEN 1 WHEN 'in_progress' THEN 2 ELSE 3 END,
            CASE t.priority WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,
            t.due_date ASC NULLS LAST
    """, (staff["staff_id"],))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["due_date", "created_at", "completed_at"]:
            if d.get(k): d[k] = str(d[k])
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.get("/tasks/all")
async def all_tasks(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT t.id, t.title, t.description, t.priority, t.status,
               t.due_date, t.created_at, t.completed_at,
               el.name as lead_name, el.destination, el.readiness_score,
               el.email as lead_email, el.phone as lead_phone,
               a.name as assigned_to_name, a.role as assigned_to_role,
               s.name as created_by_name
        FROM tasks t
        LEFT JOIN extracted_leads el ON t.lead_id = el.id
        LEFT JOIN staff a ON t.assigned_to = a.id
        LEFT JOIN staff s ON t.created_by = s.id
        ORDER BY
            CASE t.status WHEN 'pending' THEN 1 WHEN 'in_progress' THEN 2 ELSE 3 END,
            CASE t.priority WHEN 'high' THEN 1 WHEN 'medium' THEN 2 ELSE 3 END,
            t.due_date ASC NULLS LAST
    """)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        for k in ["due_date", "created_at", "completed_at"]:
            if d.get(k): d[k] = str(d[k])
        rows.append(d)
    cur.close(); conn.close()
    return rows


@app.post("/tasks/{task_id}/status")
async def update_task_status(task_id: int, req: TaskUpdateRequest, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    conn = get_db(); cur = conn.cursor()
    completed = "NOW()" if req.status == "completed" else "NULL"
    cur.execute(f"""
        UPDATE tasks SET status=%s, completed_at={completed}
        WHERE id=%s AND (assigned_to=%s OR %s IN (
            SELECT id FROM staff WHERE role IN ('super_admin','sales_manager')
        )) RETURNING id
    """, (req.status, task_id, staff["staff_id"], staff["staff_id"]))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Task not found or no permission")
    cur.execute("INSERT INTO activity_log (staff_id, action, entity_type, entity_id, details) VALUES (%s,%s,%s,%s,%s)",
        (staff["staff_id"], f"task_{req.status}", "task", task_id, req.notes))
    conn.commit(); cur.close(); conn.close()
    return {"message": "Task updated"}


@app.delete("/tasks/{task_id}")
async def delete_task(task_id: int, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("DELETE FROM tasks WHERE id=%s RETURNING id", (task_id,))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Task not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Task deleted"}


# ─── ACTIVITY LOG ────────────────────────────────────────────

@app.get("/activity-log")
async def get_activity_log(authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT al.id, al.action, al.entity_type, al.entity_id,
               al.details, al.created_at, s.name as staff_name, s.role
        FROM activity_log al
        LEFT JOIN staff s ON al.staff_id = s.id
        ORDER BY al.created_at DESC LIMIT 200
    """)
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        if d.get("created_at"): d["created_at"] = d["created_at"].isoformat()
        rows.append(d)
    cur.close(); conn.close()
    return rows


# ─── ADMIN: ASSIGN LEAD TO STAFF ─────────────────────────────

@app.post("/admin/leads/{lead_id}/assign")
async def assign_lead(lead_id: int, data: dict, authorization: Optional[str] = Header(None)):
    staff = get_staff_from_token(authorization)
    require_role(staff, ["super_admin", "sales_manager"])
    conn = get_db(); cur = conn.cursor()
    cur.execute("UPDATE extracted_leads SET assigned_agent_id=%s WHERE id=%s RETURNING id",
        (data.get("staff_id"), lead_id))
    if not cur.fetchone():
        cur.close(); conn.close()
        raise HTTPException(status_code=404, detail="Lead not found")
    conn.commit(); cur.close(); conn.close()
    return {"message": "Lead assigned"}


# ─── EMAIL NOTIFICATIONS ─────────────────────────────────────

import smtplib
from email.mime.text import MIMEText
from email.mime.multipart import MIMEMultipart

def send_email(to: str, subject: str, html_body: str, email_type: str = "general"):
    """Send email via Gmail SMTP. Logs to email_log table."""
    email_from = os.getenv("EMAIL_FROM")
    email_password = os.getenv("EMAIL_PASSWORD")
    if not email_from or not email_password:
        print("Email not configured - skipping")
        return False
    try:
        msg = MIMEMultipart("alternative")
        msg["Subject"] = subject
        msg["From"] = f"Aotearoa Travel <{email_from}>"
        msg["To"] = to
        msg.attach(MIMEText(html_body, "html"))
        with smtplib.SMTP_SSL("smtp.gmail.com", 465) as server:
            server.login(email_from, email_password)
            server.sendmail(email_from, to, msg.as_string())
        conn = get_db(); cur = conn.cursor()
        cur.execute("INSERT INTO email_log (recipient, subject, email_type, status) VALUES (%s,%s,%s,'sent')",
            (to, subject, email_type))
        conn.commit(); cur.close(); conn.close()
        print(f"Email sent to {to}: {subject}")
        return True
    except Exception as e:
        print(f"Email failed to {to}: {e}")
        return False

def email_booking_confirmed(booking_id: int):
    """Send booking confirmation email to customer."""
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("""
            SELECT pb.travellers, pb.total_price, pb.special_requests,
                   p.title, p.destination, p.start_date, p.end_date, p.currency,
                   u.name as user_name, u.email as user_email,
                   a.name as agent_name, a.email as agent_email, a.phone as agent_phone
            FROM package_bookings pb
            JOIN packages p ON pb.package_id = p.id
            JOIN users u ON pb.user_id = u.id
            JOIN agents a ON p.agent_id = a.id
            WHERE pb.id = %s
        """, (booking_id,))
        row = cur.fetchone()
        cur.close(); conn.close()
        if not row: return
        (travellers, total, requests, title, dest, start, end, currency,
         user_name, user_email, agent_name, agent_email, agent_phone) = row
        html = f"""
        <div style="font-family:Inter,sans-serif;max-width:560px;margin:0 auto;padding:20px">
          <div style="background:#0F4530;padding:24px;border-radius:12px 12px 0 0;text-align:center">
            <h1 style="color:#fff;font-size:24px;margin:0">🌿 Aotearoa Travel</h1>
            <p style="color:rgba(255,255,255,.7);margin:6px 0 0;font-size:14px">Your NZ Journey Starts Here</p>
          </div>
          <div style="background:#fff;padding:28px;border:1px solid #DDD9D1;border-top:none">
            <h2 style="color:#0F4530;font-size:20px;margin:0 0 6px">Enquiry Received! ✈️</h2>
            <p style="color:#6B6B65;font-size:14px;margin:0 0 20px">Hi {user_name}, your package enquiry has been received and your agent will be in touch shortly.</p>
            <div style="background:#F7F4EF;border-radius:10px;padding:18px;margin-bottom:20px">
              <h3 style="color:#1D6A4A;font-size:16px;margin:0 0 12px">{title}</h3>
              <table style="width:100%;font-size:13px;color:#1A1A18">
                <tr><td style="padding:4px 0;color:#6B6B65">Destination</td><td style="font-weight:600">📍 {dest}</td></tr>
                <tr><td style="padding:4px 0;color:#6B6B65">Travellers</td><td style="font-weight:600">👥 {travellers}</td></tr>
                <tr><td style="padding:4px 0;color:#6B6B65">Total Price</td><td style="font-weight:600;color:#1D6A4A">{currency} {total:,.2f}</td></tr>
                {f'<tr><td style="padding:4px 0;color:#6B6B65">Start Date</td><td style="font-weight:600">{start}</td></tr>' if start else ''}
                {f'<tr><td style="padding:4px 0;color:#6B6B65">End Date</td><td style="font-weight:600">{end}</td></tr>' if end else ''}
              </table>
            </div>
            <div style="background:#e8f5ee;border-radius:10px;padding:16px;margin-bottom:20px">
              <h4 style="color:#1D6A4A;margin:0 0 8px;font-size:14px">Your Agent</h4>
              <p style="margin:0;font-size:13px"><strong>{agent_name}</strong><br>
              📧 <a href="mailto:{agent_email}" style="color:#1D6A4A">{agent_email}</a>
              {f'<br>📞 {agent_phone}' if agent_phone else ''}</p>
            </div>
            <p style="font-size:13px;color:#6B6B65">Your agent will contact you within 24 hours to confirm your booking and arrange payment.</p>
            <div style="text-align:center;margin-top:20px">
              <a href="http://161.33.232.213/my-trips.html" style="background:#1D6A4A;color:#fff;padding:11px 24px;border-radius:9px;text-decoration:none;font-size:14px;font-weight:600">View My Trips</a>
            </div>
          </div>
          <div style="background:#F7F4EF;padding:14px;border-radius:0 0 12px 12px;text-align:center;font-size:11px;color:#6B6B65">
            © 2026 Aotearoa Travel · <a href="http://161.33.232.213" style="color:#1D6A4A">Visit Website</a>
          </div>
        </div>"""
        send_email(user_email, f"✈️ Enquiry Received — {title}", html, "booking_confirmed")
        # Also notify agent
        agent_html = f"""
        <div style="font-family:Inter,sans-serif;max-width:560px;margin:0 auto;padding:20px">
          <div style="background:#0F4530;padding:24px;border-radius:12px 12px 0 0;text-align:center">
            <h1 style="color:#fff;font-size:22px;margin:0">🌿 New Booking Enquiry</h1>
          </div>
          <div style="background:#fff;padding:28px;border:1px solid #DDD9D1;border-top:none">
            <h2 style="color:#0F4530;font-size:18px;margin:0 0 6px">New enquiry for: {title}</h2>
            <div style="background:#F7F4EF;border-radius:10px;padding:18px;margin:16px 0">
              <table style="width:100%;font-size:13px">
                <tr><td style="padding:4px 0;color:#6B6B65">Customer</td><td style="font-weight:600">{user_name}</td></tr>
                <tr><td style="padding:4px 0;color:#6B6B65">Email</td><td><a href="mailto:{user_email}" style="color:#1D6A4A">{user_email}</a></td></tr>
                <tr><td style="padding:4px 0;color:#6B6B65">Travellers</td><td style="font-weight:600">{travellers}</td></tr>
                <tr><td style="padding:4px 0;color:#6B6B65">Total Value</td><td style="font-weight:600;color:#1D6A4A">{currency} {total:,.2f}</td></tr>
                {f'<tr><td style="padding:4px 0;color:#6B6B65">Special Requests</td><td>{requests}</td></tr>' if requests else ''}
              </table>
            </div>
            <p style="font-size:13px;color:#6B6B65">Please contact the customer within 24 hours to confirm their booking.</p>
            <div style="text-align:center;margin-top:20px">
              <a href="http://161.33.232.213/agent-portal.html" style="background:#1D6A4A;color:#fff;padding:11px 24px;border-radius:9px;text-decoration:none;font-size:14px;font-weight:600">View in Agent Portal</a>
            </div>
          </div>
        </div>"""
        send_email(agent_email, f"🎯 New Booking Enquiry — {title}", agent_html, "agent_new_booking")
    except Exception as e:
        print(f"Booking email error: {e}")

def email_consultancy_request(request_id: int):
    """Notify agent of new consultancy request."""
    try:
        conn = get_db(); cur = conn.cursor()
        cur.execute("""
            SELECT cr.message, u.name as user_name, u.email as user_email,
                   a.name as agent_name, a.email as agent_email
            FROM consultancy_requests cr
            JOIN users u ON cr.user_id = u.id
            JOIN agents a ON cr.agent_id = a.id
            WHERE cr.id = %s
        """, (request_id,))
        row = cur.fetchone()
        cur.close(); conn.close()
        if not row: return
        message, user_name, user_email, agent_name, agent_email = row
        html = f"""
        <div style="font-family:Inter,sans-serif;max-width:560px;margin:0 auto;padding:20px">
          <div style="background:#0F4530;padding:24px;border-radius:12px 12px 0 0;text-align:center">
            <h1 style="color:#fff;font-size:22px;margin:0">💬 New Consultancy Request</h1>
          </div>
          <div style="background:#fff;padding:28px;border:1px solid #DDD9D1;border-top:none">
            <p style="color:#6B6B65;font-size:14px;margin:0 0 16px">Hi {agent_name}, a customer wants your help planning their NZ trip.</p>
            <div style="background:#F7F4EF;border-radius:10px;padding:18px;margin-bottom:16px">
              <p style="margin:0 0 8px;font-size:13px"><strong>From:</strong> {user_name}<br>
              <strong>Email:</strong> <a href="mailto:{user_email}" style="color:#1D6A4A">{user_email}</a></p>
              {f'<div style="background:#fff;border-radius:8px;padding:12px;margin-top:10px;font-size:13px;font-style:italic;color:#1A1A18">"{message}"</div>' if message else ''}
            </div>
            <div style="text-align:center;margin-top:20px">
              <a href="http://161.33.232.213/agent-portal.html" style="background:#1D6A4A;color:#fff;padding:11px 24px;border-radius:9px;text-decoration:none;font-size:14px;font-weight:600">View in Portal</a>
            </div>
          </div>
        </div>"""
        send_email(agent_email, f"💬 New Consultancy Request from {user_name}", html, "consultancy_request")
        # Confirm to customer
        confirm_html = f"""
        <div style="font-family:Inter,sans-serif;max-width:560px;margin:0 auto;padding:20px">
          <div style="background:#0F4530;padding:24px;border-radius:12px 12px 0 0;text-align:center">
            <h1 style="color:#fff;font-size:22px;margin:0">🌿 Request Sent!</h1>
          </div>
          <div style="background:#fff;padding:28px;border:1px solid #DDD9D1;border-top:none">
            <p style="font-size:14px;color:#6B6B65">Hi {user_name}, your consultancy request has been sent to <strong>{agent_name}</strong>. They will be in touch shortly at your registered email.</p>
            <div style="text-align:center;margin-top:20px">
              <a href="http://161.33.232.213/my-trips.html" style="background:#1D6A4A;color:#fff;padding:11px 24px;border-radius:9px;text-decoration:none;font-size:14px;font-weight:600">View My Requests</a>
            </div>
          </div>
        </div>"""
        send_email(user_email, f"✅ Consultancy Request Sent to {agent_name}", confirm_html, "consultancy_confirm")
    except Exception as e:
        print(f"Consultancy email error: {e}")


# Wire emails into existing endpoints by monkey-patching
_original_enquire = None

# ─── REVIEWS & RATINGS ───────────────────────────────────────

class ReviewRequest(BaseModel):
    agent_id: Optional[int] = None
    package_id: Optional[int] = None
    booking_id: Optional[int] = None
    rating: int
    title: Optional[str] = None
    comment: Optional[str] = None

@app.post("/reviews")
async def create_review(req: ReviewRequest, authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    if req.rating < 1 or req.rating > 5:
        raise HTTPException(status_code=400, detail="Rating must be between 1 and 5")
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        INSERT INTO reviews (user_id, agent_id, package_id, booking_id, rating, title, comment)
        VALUES (%s,%s,%s,%s,%s,%s,%s) RETURNING id
    """, (user["user_id"], req.agent_id, req.package_id, req.booking_id,
          req.rating, req.title, req.comment))
    review_id = cur.fetchone()[0]
    conn.commit(); cur.close(); conn.close()
    return {"message": "Review submitted", "review_id": review_id}

@app.get("/reviews/agent/{agent_id}")
async def agent_reviews(agent_id: int):
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT r.id, r.rating, r.title, r.comment, r.created_at,
               u.name as reviewer_name,
               p.title as package_title
        FROM reviews r
        JOIN users u ON r.user_id = u.id
        LEFT JOIN packages p ON r.package_id = p.id
        WHERE r.agent_id = %s AND r.is_approved = true
        ORDER BY r.created_at DESC
    """, (agent_id,))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        if d.get("created_at"): d["created_at"] = d["created_at"].isoformat()
        rows.append(d)
    cur.execute("""
        SELECT COUNT(*) as count, ROUND(AVG(rating),1) as avg_rating,
               COUNT(CASE WHEN rating=5 THEN 1 END) as five_star,
               COUNT(CASE WHEN rating=4 THEN 1 END) as four_star,
               COUNT(CASE WHEN rating=3 THEN 1 END) as three_star,
               COUNT(CASE WHEN rating<=2 THEN 1 END) as low_star
        FROM reviews WHERE agent_id=%s AND is_approved=true
    """, (agent_id,))
    stats = dict(zip([d[0] for d in cur.description], cur.fetchone()))
    cur.close(); conn.close()
    return {"reviews": rows, "stats": stats}

@app.get("/reviews/package/{package_id}")
async def package_reviews(package_id: int):
    conn = get_db(); cur = conn.cursor()
    cur.execute("""
        SELECT r.id, r.rating, r.title, r.comment, r.created_at,
               u.name as reviewer_name
        FROM reviews r
        JOIN users u ON r.user_id = u.id
        WHERE r.package_id = %s AND r.is_approved = true
        ORDER BY r.created_at DESC
    """, (package_id,))
    cols = [d[0] for d in cur.description]
    rows = []
    for r in cur.fetchall():
        d = dict(zip(cols, r))
        if d.get("created_at"): d["created_at"] = d["created_at"].isoformat()
        rows.append(d)
    cur.execute("SELECT COUNT(*), ROUND(AVG(rating),1) FROM reviews WHERE package_id=%s AND is_approved=true", (package_id,))
    count, avg = cur.fetchone()
    cur.close(); conn.close()
    return {"reviews": rows, "count": count or 0, "avg_rating": float(avg) if avg else 0}

# ─── AGENT ANALYTICS ─────────────────────────────────────────

@app.get("/agents/analytics")
async def agent_analytics(authorization: Optional[str] = Header(None)):
    agent = get_agent_from_token(authorization)
    conn = get_db(); cur = conn.cursor()

    # Package stats
    cur.execute("""
        SELECT p.id, p.title, p.destination, p.price, p.currency, p.status,
               COUNT(pb.id) as total_bookings,
               COUNT(CASE WHEN pb.status='confirmed' THEN 1 END) as confirmed,
               COUNT(CASE WHEN pb.status='completed' THEN 1 END) as completed,
               COALESCE(SUM(pb.total_price),0) as total_revenue,
               ROUND(AVG(r.rating),1) as avg_rating,
               COUNT(r.id) as review_count
        FROM packages p
        LEFT JOIN package_bookings pb ON p.id = pb.package_id
        LEFT JOIN reviews r ON p.id = r.package_id AND r.is_approved=true
        WHERE p.agent_id = %s
        GROUP BY p.id
        ORDER BY total_bookings DESC
    """, (agent["agent_id"],))
    pkg_cols = [d[0] for d in cur.description]
    packages = []
    for r in cur.fetchall():
        d = dict(zip(pkg_cols, r))
        d["total_revenue"] = float(d["total_revenue"])
        if d.get("avg_rating"): d["avg_rating"] = float(d["avg_rating"])
        packages.append(d)

    # Overall stats (computed via separate queries to avoid join fan-out
    # when a package has multiple bookings and multiple reviews at once)
    cur.execute("""
        SELECT COUNT(pb.id), COALESCE(SUM(pb.total_price),0)
        FROM package_bookings pb
        JOIN packages p ON pb.package_id = p.id
        WHERE p.agent_id = %s
    """, (agent["agent_id"],))
    total_bookings, total_revenue = cur.fetchone()

    cur.execute("SELECT COUNT(*) FROM consultancy_requests WHERE agent_id = %s", (agent["agent_id"],))
    consultancy_requests = cur.fetchone()[0]

    cur.execute("SELECT ROUND(AVG(rating),1), COUNT(*) FROM reviews WHERE agent_id = %s AND is_approved=true", (agent["agent_id"],))
    avg_rating, total_reviews = cur.fetchone()

    overall = {
        "total_bookings": total_bookings,
        "total_revenue": float(total_revenue),
        "consultancy_requests": consultancy_requests,
        "avg_rating": float(avg_rating) if avg_rating else None,
        "total_reviews": total_reviews,
    }

    # Monthly revenue (last 6 months)
    cur.execute("""
        SELECT TO_CHAR(pb.booked_at,'YYYY-MM') as month,
               COUNT(*) as bookings,
               COALESCE(SUM(pb.total_price),0) as revenue
        FROM package_bookings pb
        JOIN packages p ON pb.package_id = p.id
        WHERE p.agent_id = %s AND pb.booked_at >= NOW() - INTERVAL '6 months'
        GROUP BY month ORDER BY month
    """, (agent["agent_id"],))
    monthly = [{"month": r[0], "bookings": r[1], "revenue": float(r[2])} for r in cur.fetchall()]

    cur.close(); conn.close()
    return {"overall": overall, "packages": packages, "monthly": monthly}


# ─── UPDATED ENQUIRE WITH EMAIL ───────────────────────────────

@app.post("/packages/{pkg_id}/enquire-v2")
async def package_enquire_v2(pkg_id: int, req: EnquiryRequest, authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    user_id = user["user_id"]
    conn = get_db(); cur = conn.cursor()
    try:
        cur.execute("SELECT id FROM extracted_leads WHERE user_id=%s ORDER BY extracted_at DESC LIMIT 1", (user_id,))
        lead_row = cur.fetchone()
        lead_id = lead_row[0] if lead_row else None
        booking_id, total, currency, paid_with_wallet = create_booking_with_commission(
            cur, pkg_id, user_id, lead_id, req.travellers, req.special_requests, req.referral_code, req.pay_with_wallet)
        if lead_id:
            cur.execute("UPDATE extracted_leads SET lead_status='customer', status_updated_at=NOW() WHERE id=%s", (lead_id,))
        conn.commit()
    finally:
        cur.close(); conn.close()
    # Send emails in background
    import threading
    threading.Thread(target=email_booking_confirmed, args=(booking_id,), daemon=True).start()
    return {"message": "Enquiry submitted", "booking_id": booking_id, "total_price": total, "currency": currency, "paid_with_wallet": paid_with_wallet}


@app.post("/consultancy/request-v2")
async def request_consultancy_v2(req: ConsultancyRequest, authorization: Optional[str] = Header(None)):
    user = get_current_user(authorization)
    conn = get_db(); cur = conn.cursor()
    try:
        req_id, paid_with_wallet, amount_charged, currency = create_consultancy_request(
            cur, user["user_id"], req.agent_id, req.session_id, req.message, req.pay_with_wallet)
        conn.commit()
    finally:
        cur.close(); conn.close()
    import threading
    threading.Thread(target=email_consultancy_request, args=(req_id,), daemon=True).start()
    return {"message": "Request sent", "request_id": req_id,
            "paid_with_wallet": paid_with_wallet, "amount_charged": amount_charged, "currency": currency}
