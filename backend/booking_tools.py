import os
import requests
from datetime import datetime, date

RAPIDAPI_KEY = os.getenv("RAPIDAPI_KEY")
RAPIDAPI_HOST = "booking-com.p.rapidapi.com"
BASE_URL = f"https://{RAPIDAPI_HOST}/v1"

HEADERS = {
    "x-rapidapi-host": RAPIDAPI_HOST,
    "x-rapidapi-key": RAPIDAPI_KEY,
}


def _get(path: str, params: dict) -> dict:
    resp = requests.get(f"{BASE_URL}{path}", headers=HEADERS, params=params, timeout=30)
    resp.raise_for_status()
    return resp.json()


def search_flight_location(query: str) -> list:
    data = _get("/flights/locations", {"name": query, "locale": "en-gb"})
    results = data if isinstance(data, list) else data.get("data", [])
    airports = [r for r in results if r.get("type") == "AIRPORT"]
    for r in airports:
        if "code" in r and "id" not in r:
            r["id"] = r["code"]
    return airports if airports else results


def _fix_past_date(date_str: str) -> str:
    """If a date is in the past (commonly because the model used a stale training-data
    year), roll it forward to the next future occurrence of the same month/day."""
    try:
        d = datetime.strptime(date_str, "%Y-%m-%d").date()
    except ValueError:
        return date_str
    today = date.today()
    if d >= today:
        return date_str
    fixed_year = today.year if (d.month, d.day) >= (today.month, today.day) else today.year + 1
    try:
        return d.replace(year=fixed_year).strftime("%Y-%m-%d")
    except ValueError:
        # e.g. Feb 29 on a non-leap year
        return d.replace(year=fixed_year, day=28).strftime("%Y-%m-%d")


def search_flights(
    from_id: str,
    to_id: str,
    depart_date: str,
    return_date: str = None,
    adults: int = 1,
    children: str = None,
    cabin_class: str = "ECONOMY",
    currency_code: str = "NZD",
) -> dict:
    depart_date = _fix_past_date(depart_date)
    if return_date:
        return_date = _fix_past_date(return_date)

    params = {
        "from_code": from_id,
        "to_code": to_id,
        "depart_date": depart_date,
        "adults": adults,
        "order_by": "BEST",
        "flight_type": "ONEWAY" if not return_date else "ROUND",
        "locale": "en-gb",
        "currency": currency_code,
        "cabin_class": cabin_class,
        "page_number": 0,
    }
    if return_date:
        params["return_date"] = return_date
    if children:
        params["children_ages"] = children
    return _get("/flights/search", params)


def get_hotel_photos(hotel_id: str) -> list:
    """Fetches a hotel's photos server-side. Exists so the frontend never needs its own
    RapidAPI key - browser JS is public, so any key embedded there is exposed to everyone
    who views the page source, not just future readers of this repo."""
    data = _get("/hotels/photos", {"hotel_id": hotel_id, "locale": "en-gb"})
    return data if isinstance(data, list) else data.get("data", [])


def search_hotel_destination(query: str) -> list:
    data = _get("/hotels/locations", {"name": query, "locale": "en-gb"})
    results = data if isinstance(data, list) else data.get("data", [])
    # The raw API returns the search_type value under "dest_type" (e.g. "city",
    # "district"), but our search_hotels tool parameter is named "search_type".
    # Add an explicit "search_type" alias on every result so the model has the
    # exact field name it needs to copy across, instead of guessing.
    normalized = []
    for r in results:
        r = dict(r)
        if "search_type" not in r and "dest_type" in r:
            r["search_type"] = r["dest_type"]
        normalized.append(r)
    return normalized


def search_hotels(
    dest_id,
    search_type: str,
    arrival_date: str,
    departure_date: str,
    adults: int = 1,
    children_age: str = None,
    room_qty: int = 1,
    currency_code: str = "NZD",
) -> dict:
    arrival_date = _fix_past_date(arrival_date)
    departure_date = _fix_past_date(departure_date)

    params = {
        "dest_id": dest_id,
        "dest_type": search_type,
        "checkin_date": arrival_date,
        "checkout_date": departure_date,
        "adults_number": adults,
        "room_number": room_qty,
        "locale": "en-gb",
        "filter_by_currency": currency_code,
        "order_by": "popularity",
        "units": "metric",
        "page_number": 0,
    }
    if children_age:
        params["children_ages"] = children_age
    return _get("/hotels/search", params)


def summarize_flights(raw: dict, max_results: int = 5) -> list:
    """Return clean flight dicts ready for the frontend's structured card renderer."""
    results = []
    offers = []
    if isinstance(raw, list):
        offers = raw
    elif isinstance(raw, dict):
        offers = raw.get("flightOffers") or raw.get("data", {}).get("flightOffers") or raw.get("data") or []
        if isinstance(offers, dict):
            offers = offers.get("flightOffers", [])

    for offer in offers[:max_results]:
        try:
            price = offer.get("priceBreakdown", {}).get("total", {})
            segments = offer.get("segments", [])
            first_seg = segments[0] if segments else {}
            legs = first_seg.get("legs", [])
            airline = legs[0].get("carriersData", [{}])[0].get("name") if legs else "Unknown airline"
            num_legs = len(legs) if legs else 1
            stops = num_legs - 1

            origin_code = first_seg.get("departureAirport", {}).get("code", "")
            dest_code = first_seg.get("arrivalAirport", {}).get("code", "")

            results.append({
                "airline": airline,
                "price": float(price.get("units", 0)) if price.get("units") is not None else None,
                "currency": price.get("currencyCode", "NZD"),
                "departure_time": first_seg.get("departureTime"),
                "arrival_time": first_seg.get("arrivalTime"),
                "origin_code": origin_code,
                "destination_code": dest_code,
                "stops": stops,
                "is_direct": stops == 0,
                "duration_minutes": first_seg.get("totalTime", 0) // 60 if first_seg.get("totalTime") else None,
            })
        except Exception:
            continue
    return results


def summarize_hotels(raw: dict, max_results: int = 5) -> list:
    """Return clean hotel dicts ready for the frontend's structured card renderer, including photo URLs."""
    results = []
    hotels = []
    if isinstance(raw, list):
        hotels = raw
    elif isinstance(raw, dict):
        hotels = raw.get("result") or raw.get("data", {}).get("hotels") or raw.get("data") or []

    for hotel in hotels[:max_results]:
        try:
            name = hotel.get("hotel_name") or hotel.get("property", {}).get("name", "Unknown")
            price = hotel.get("min_total_price") or hotel.get("composite_price_breakdown", {}).get("gross_amount", {}).get("value")
            rating = hotel.get("review_score") or hotel.get("property", {}).get("reviewScore")
            review_count = hotel.get("review_nr") or hotel.get("property", {}).get("reviewCount")
            stars = hotel.get("class") or hotel.get("property", {}).get("propertyClass")
            photo_url = (
                hotel.get("max_photo_url")
                or hotel.get("main_photo_url")
                or hotel.get("property", {}).get("photoUrls", [None])[0]
            )
            free_cancellation = bool(hotel.get("is_free_cancellable") or hotel.get("free_cancellable"))

            results.append({
                "name": name,
                "price": float(price) if price else None,
                "currency": "NZD",
                "review_score": float(rating) if rating else None,
                "review_count": int(review_count) if review_count else None,
                "stars": int(stars) if stars else None,
                "photo_url": photo_url,
                "free_cancellation": free_cancellation,
                "hotel_id": hotel.get("hotel_id"),
            })
        except Exception:
            continue
    return results
