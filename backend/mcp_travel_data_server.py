#!/usr/bin/env python3
"""MCP server exposing real-world data tools for the NZ travel concierge.

Weather (Open-Meteo) and currency (Frankfurter) are free and keyless. Attractions
(OpenTripMap) needs OPENTRIPMAP_API_KEY. Live events (Eventfinda, NZ's own events
platform - deliberately not Ticketmaster, which has poor NZ coverage) needs
EVENTFINDA_USERNAME/EVENTFINDA_PASSWORD (HTTP Basic auth, not a single API key).

Run standalone for testing: ./venv/bin/python3 mcp_travel_data_server.py
travel-api.py spawns this as a stdio subprocess via mcp.client.stdio.
"""
import os
import asyncio
import httpx
from typing import Optional
from mcp.server.mcpserver import MCPServer

mcp = MCPServer("nz-travel-data")

OPENTRIPMAP_API_KEY = os.getenv("OPENTRIPMAP_API_KEY", "")
EVENTFINDA_USERNAME = os.getenv("EVENTFINDA_USERNAME", "")
EVENTFINDA_PASSWORD = os.getenv("EVENTFINDA_PASSWORD", "")

WMO_WEATHER_CODES = {
    0: "Clear sky", 1: "Mainly clear", 2: "Partly cloudy", 3: "Overcast",
    45: "Fog", 48: "Depositing rime fog",
    51: "Light drizzle", 53: "Moderate drizzle", 55: "Dense drizzle",
    61: "Slight rain", 63: "Moderate rain", 65: "Heavy rain",
    71: "Slight snow", 73: "Moderate snow", 75: "Heavy snow",
    80: "Slight rain showers", 81: "Moderate rain showers", 82: "Violent rain showers",
    95: "Thunderstorm", 96: "Thunderstorm with slight hail", 99: "Thunderstorm with heavy hail",
}


async def _geocode(client: httpx.AsyncClient, location: str) -> dict | None:
    """Resolves a place name to coordinates. This concierge is NZ-focused and many
    place names (Queenstown, Hamilton, Richmond, New Plymouth...) collide with towns
    elsewhere in the world, so prefer a New Zealand match when one exists among the
    candidates; only fall back to the top global result for genuinely non-NZ places
    (the customer's home city, or a stopover on the return flight)."""
    geo = await client.get(
        "https://geocoding-api.open-meteo.com/v1/search",
        params={"name": location, "count": 10},
    )
    results = geo.json().get("results")
    if not results:
        return None
    return next((r for r in results if r.get("country_code") == "NZ"), results[0])


@mcp.tool()
async def get_weather(location: str, date: str = "") -> dict:
    """Get the weather forecast for a location, for trip planning and packing advice.

    Args:
        location: City or place name, e.g. 'Queenstown' or 'Auckland, New Zealand'.
        date: Optional date in YYYY-MM-DD format. Defaults to today. Forecasts only
            cover roughly the next 16 days - for dates further out, say so plainly
            rather than guessing, and fall back to general seasonal knowledge instead.
    """
    async with httpx.AsyncClient(timeout=15) as client:
        place = await _geocode(client, location)
        if not place:
            return {"error": f"Could not find location '{location}'"}
        resolved_name = f"{place['name']}, {place.get('country', '')}".strip(", ")

        params = {
            "latitude": place["latitude"],
            "longitude": place["longitude"],
            "daily": "weather_code,temperature_2m_max,temperature_2m_min,precipitation_sum,wind_speed_10m_max",
            "timezone": "auto",
        }
        if date:
            params["start_date"] = date
            params["end_date"] = date
        fc = await client.get("https://api.open-meteo.com/v1/forecast", params=params)
        daily = fc.json().get("daily")
        if not daily or not daily.get("time"):
            return {
                "error": "No forecast available for that date (forecasts only cover the next ~16 days)",
                "location": resolved_name,
            }
        code = daily["weather_code"][0]
        return {
            "location": resolved_name,
            "date": daily["time"][0],
            "condition": WMO_WEATHER_CODES.get(code, f"Unknown ({code})"),
            "temp_max_c": daily["temperature_2m_max"][0],
            "temp_min_c": daily["temperature_2m_min"][0],
            "precipitation_mm": daily["precipitation_sum"][0],
            "max_wind_kmh": daily["wind_speed_10m_max"][0],
        }


# OpenTripMap's "interesting_places" is a catch-all umbrella tag present on almost
# every place in its database - including generic municipal buildings and churches -
# so it must NOT be in this filter or it defeats the filter entirely. Tested live
# against Queenstown: this set surfaces the Skyline Gondola, real named viewpoints,
# Queenstown Gardens, Kiwi Birdlife Park, bungy sites; without it, results were
# almost entirely historic council buildings and churches near the town centre.
ATTRACTION_KINDS = "natural,view_points,amusements,gardens_and_parks,sport,beaches,water,museums"


@mcp.tool()

async def get_attractions(location: str, radius_km: float = 15, limit: int = 10) -> dict:
    """Find real tourist attractions, landmarks and points of interest near a place -
    natural sites, viewpoints, parks, museums, adventure activities, etc. Use for
    "what is there to do/see near X" questions. Distinct from search_packages
    (bookable agent packages with itineraries) - this is general points of interest,
    not something the customer books through Aotearoa Travel.

    Args:
        location: City or place name, e.g. 'Rotorua'.
        radius_km: Search radius in kilometres. Defaults to 15.
        limit: Max number of results. Defaults to 10.
    """
    if not OPENTRIPMAP_API_KEY:
        return {"error": "Attractions lookup is not configured (missing OPENTRIPMAP_API_KEY)"}
    async with httpx.AsyncClient(timeout=15) as client:
        place = await _geocode(client, location)
        if not place:
            return {"error": f"Could not find location '{location}'"}
        resolved_name = f"{place['name']}, {place.get('country', '')}".strip(", ")

        res = await client.get(
            "https://api.opentripmap.com/0.1/en/places/radius",
            params={
                "radius": radius_km * 1000,
                "lon": place["longitude"],
                "lat": place["latitude"],
                "kinds": ATTRACTION_KINDS,
                "format": "json",
                "limit": limit * 2,  # OSM data has many unnamed points; over-fetch, then drop blanks
                "apikey": OPENTRIPMAP_API_KEY,
            },
        )
        data = res.json()
        if isinstance(data, dict) and data.get("error"):
            return {"error": data["error"]}
        wanted_kinds = set(ATTRACTION_KINDS.split(","))
        attractions = []
        for p in data:
            if not p.get("name"):
                continue
            place_kinds = (p.get("kinds") or "").split(",")
            # A place's raw kinds list can include tags outside our filter (e.g.
            # Skyline Gondola also carries "railway_stations") - pick the first tag
            # that's actually one we searched for, not just the first tag overall.
            category = next((k for k in place_kinds if k in wanted_kinds), place_kinds[0] if place_kinds else "")
            attractions.append({
                "xid": p.get("xid"),
                "name": p.get("name"),
                "category": category.replace("_", " "),
                "distance_km": round(p.get("dist", 0) / 1000, 1),
            })
            if len(attractions) >= limit:
                break
        if not attractions:
            return {"location": resolved_name, "attractions": [], "note": "No notable attractions found in this radius - try a larger radius_km"}

        # The bulk radius search has no images; only the per-place detail lookup does.
        # Fetch details concurrently rather than serially - one extra round trip per
        # result, but they all happen in parallel. Roughly half of real-world results
        # have a photo (Wikipedia-linked places do, small OSM-only points usually don't).
        async def fetch_image(xid: str) -> Optional[str]:
            if not xid:
                return None
            try:
                d = await client.get(f"https://api.opentripmap.com/0.1/en/places/xid/{xid}", params={"apikey": OPENTRIPMAP_API_KEY})
                preview = d.json().get("preview")
                return preview.get("source") if preview else None
            except Exception:
                return None

        images = await asyncio.gather(*[fetch_image(a["xid"]) for a in attractions])
        for a, image_url in zip(attractions, images):
            a["image_url"] = image_url
            del a["xid"]
        return {"location": resolved_name, "attractions": attractions}


@mcp.tool()
async def get_exchange_rate(from_currency: str, to_currency: str, amount: float = 1) -> dict:
    """Convert an amount between currencies using live exchange rates, for giving
    customers budget estimates in their home currency.

    Args:
        from_currency: 3-letter ISO currency code, e.g. 'USD'.
        to_currency: 3-letter ISO currency code, e.g. 'NZD'.
        amount: Amount to convert. Defaults to 1 (i.e. just the raw rate).
    """
    async with httpx.AsyncClient(timeout=15) as client:
        res = await client.get(
            "https://api.frankfurter.dev/v1/latest",
            params={"base": from_currency.upper(), "symbols": to_currency.upper()},
        )
        data = res.json()
        rate = data.get("rates", {}).get(to_currency.upper())
        if rate is None:
            return {"error": f"Could not get an exchange rate for {from_currency} to {to_currency}"}
        return {
            "from": from_currency.upper(),
            "to": to_currency.upper(),
            "rate": rate,
            "amount": amount,
            "converted": round(amount * rate, 2),
            "date": data.get("date"),
        }


def _pick_eventfinda_image(images_obj: Optional[dict]) -> Optional[str]:
    """Eventfinda's images field nests a list of transforms at various sizes per
    image. Prefer one in the ~300-500px range (a sensible card thumbnail) over the
    full-resolution original."""
    if not images_obj or not images_obj.get("images"):
        return None
    img = images_obj["images"][0]
    transforms = (img.get("transforms") or {}).get("transforms") or []
    for t in transforms:
        if 300 <= (t.get("width") or 0) <= 500:
            return t["url"]
    return img.get("original_url")


@mcp.tool()
async def get_events(
    location: str,
    radius_km: float = 15,
    start_date: str = "",
    end_date: str = "",
    keyword: str = "",
    limit: int = 10,
) -> dict:
    """Find real live events - concerts, festivals, markets, shows - near an NZ place
    via Eventfinda, New Zealand's own events platform. Use for "what's on near X" or
    "anything happening during my trip" questions. Distinct from get_attractions
    (fixed points of interest, not time-bound) and search_packages (bookable agent
    packages).

    Args:
        location: City or place name, e.g. 'Wellington'.
        radius_km: Search radius in kilometres. Defaults to 15.
        start_date: Optional YYYY-MM-DD - only events on/after this date.
        end_date: Optional YYYY-MM-DD - only events on/before this date.
        keyword: Optional free-text search, e.g. 'jazz' or 'market'.
        limit: Max number of results. Defaults to 10.
    """
    if not (EVENTFINDA_USERNAME and EVENTFINDA_PASSWORD):
        return {"error": "Events lookup is not configured (missing EVENTFINDA_USERNAME/EVENTFINDA_PASSWORD)"}
    async with httpx.AsyncClient(timeout=15, auth=(EVENTFINDA_USERNAME, EVENTFINDA_PASSWORD)) as client:
        place = await _geocode(client, location)
        if not place:
            return {"error": f"Could not find location '{location}'"}
        resolved_name = f"{place['name']}, {place.get('country', '')}".strip(", ")

        params = {
            "point": f"{place['latitude']},{place['longitude']}",
            "radius": radius_km,
            "rows": limit,
            "order": "date",
            "fields": "event:(name,datetime_summary,location_summary,is_free,url,images)",
        }
        if start_date:
            params["start_date"] = start_date
        if end_date:
            params["end_date"] = end_date
        if keyword:
            params["q"] = keyword

        res = await client.get("https://api.eventfinda.co.nz/v2/events.json", params=params)
        if res.status_code != 200:
            return {"error": f"Eventfinda request failed ({res.status_code})"}
        data = res.json()
        events = [
            {
                "name": e.get("name"),
                "when": e.get("datetime_summary"),
                "where": e.get("location_summary"),
                "free": e.get("is_free"),
                "url": e.get("url"),
                "image_url": _pick_eventfinda_image(e.get("images")),
            }
            for e in data.get("events", [])
            if e.get("name")
        ]
        if not events:
            return {
                "location": resolved_name,
                "events": [],
                "note": "No events found for this search - try a larger radius_km or wider dates",
            }
        return {"location": resolved_name, "events": events}


if __name__ == "__main__":
    mcp.run()
