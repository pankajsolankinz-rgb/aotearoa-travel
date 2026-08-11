import os
import json
import psycopg2
from openai import OpenAI

def get_client():
    return OpenAI(api_key=os.getenv("GROQ_API_KEY"), base_url="https://api.groq.com/openai/v1")

def get_db():
    return psycopg2.connect(
        dbname=os.getenv("DB_NAME", "traveldb"),
        user=os.getenv("DB_USER"),
        password=os.getenv("DB_PASSWORD"),
        host=os.getenv("DB_HOST", "localhost")
    )

def extract_lead(user_id: int, session_id: str):
    conn = get_db()
    cur = conn.cursor()

    # Get user info
    cur.execute("SELECT name, email, phone FROM users WHERE id=%s", (user_id,))
    user = cur.fetchone()
    user_name = user[0] if user else None
    user_email = user[1] if user else None
    user_phone = user[2] if user else None

    # Get full conversation
    cur.execute(
        "SELECT role, message FROM conversations WHERE session_id=%s ORDER BY timestamp",
        (session_id,)
    )
    rows = cur.fetchall()

    if not rows:
        cur.close(); conn.close()
        return

    conversation = "\n".join([f"{r[0].upper()}: {r[1]}" for r in rows])

    prompt = f"""You are a travel lead extraction specialist. Analyze this conversation between a customer and an NZ travel consultant AI, and extract structured lead information.

Customer registered details:
- Name: {user_name}
- Email: {user_email}
- Phone: {user_phone}

Conversation:
{conversation}

Extract and return ONLY a valid JSON object with these exact fields (use null if not mentioned):
{{
  "name": "customer full name",
  "email": "customer email",
  "phone": "customer phone number",
  "destination": "destination in New Zealand (city/region)",
  "origin": "where customer is travelling from",
  "travel_dates": "departure date or date range mentioned",
  "return_date": "return date if mentioned",
  "budget": "budget mentioned or inferred (e.g. NZD 500-1000)",
  "group_size": "number of travellers",
  "cabin_class": "economy/business/first if mentioned",
  "airline_preference": "preferred airline if mentioned",
  "hotel_stars": "star rating preference if mentioned",
  "hotel_location": "preferred hotel location/area",
  "special_requests": "any special needs, dietary, accessibility, honeymoon etc",
  "readiness_score": <integer 1-10 where 1=just browsing, 10=ready to book now>,
  "readiness_reasoning": "2-3 sentence explanation of why you gave this readiness score, citing specific things the customer said",
  "raw_summary": "3-4 sentence plain English summary of this customer and their travel plans"
}}

Return ONLY the JSON object, no other text."""

    try:
        response = get_client().chat.completions.create(
            model="llama-3.1-8b-instant",
            messages=[{"role": "user", "content": prompt}],
            max_tokens=1000,
        )
        raw = response.choices[0].message.content.strip()
        # Strip markdown code blocks if present
        if raw.startswith("```"):
            raw = raw.split("```")[1]
            if raw.startswith("json"):
                raw = raw[4:]
        data = json.loads(raw.strip())
    except Exception as e:
        print(f"Lead extraction failed for session {session_id}: {e}")
        cur.close(); conn.close()
        return

    # Check if lead already exists for this session
    cur.execute("SELECT id FROM extracted_leads WHERE session_id=%s", (session_id,))
    existing = cur.fetchone()

    if existing:
        cur.execute("""
            UPDATE extracted_leads SET
                name=%s, email=%s, phone=%s, destination=%s, origin=%s,
                travel_dates=%s, return_date=%s, budget=%s, group_size=%s,
                cabin_class=%s, airline_preference=%s, hotel_stars=%s,
                hotel_location=%s, special_requests=%s,
                readiness_score=%s, readiness_reasoning=%s, raw_summary=%s,
                extracted_at=NOW()
            WHERE session_id=%s
        """, (
            data.get("name") or user_name,
            data.get("email") or user_email,
            data.get("phone") or user_phone,
            data.get("destination"), data.get("origin"),
            data.get("travel_dates"), data.get("return_date"),
            data.get("budget"), data.get("group_size"),
            data.get("cabin_class"), data.get("airline_preference"),
            data.get("hotel_stars"), data.get("hotel_location"),
            data.get("special_requests"),
            data.get("readiness_score"), data.get("readiness_reasoning"),
            data.get("raw_summary"), session_id
        ))
    else:
        cur.execute("""
            INSERT INTO extracted_leads (
                user_id, session_id, name, email, phone,
                destination, origin, travel_dates, return_date,
                budget, group_size, cabin_class, airline_preference,
                hotel_stars, hotel_location, special_requests,
                readiness_score, readiness_reasoning, raw_summary
            ) VALUES (%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s,%s)
        """, (
            user_id, session_id,
            data.get("name") or user_name,
            data.get("email") or user_email,
            data.get("phone") or user_phone,
            data.get("destination"), data.get("origin"),
            data.get("travel_dates"), data.get("return_date"),
            data.get("budget"), data.get("group_size"),
            data.get("cabin_class"), data.get("airline_preference"),
            data.get("hotel_stars"), data.get("hotel_location"),
            data.get("special_requests"),
            data.get("readiness_score"), data.get("readiness_reasoning"),
            data.get("raw_summary")
        ))

    conn.commit()
    cur.close(); conn.close()
    print(f"Lead extracted for session {session_id}, readiness: {data.get('readiness_score')}/10")
