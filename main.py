from datetime import datetime, timedelta, timezone
import math
import os
import re
import time
from typing import Any, Dict, List, Optional

import requests
from flask import Flask, jsonify, redirect, request
from flask_cors import CORS
from flask_socketio import SocketIO

app = Flask(__name__)
CORS(app)
socketio = SocketIO(app, cors_allowed_origins="*")

SUPABASE_URL = os.environ.get("SUPABASE_URL")
SUPABASE_SERVICE_ROLE_KEY = os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
GOOGLE_API_KEY = os.environ.get("GOOGLE_API_KEY")
ADMIN_REPORTER_IDS = {
    value.strip()
    for value in os.environ.get("ADMIN_REPORTER_IDS", "").split(",")
    if value.strip()
}

HEADERS = {
    "apikey": SUPABASE_SERVICE_ROLE_KEY,
    "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
    "Content-Type": "application/json",
}

NEARBY_CACHE_TTL_MINUTES = 15
AUTOCOMPLETE_CACHE_TTL_SECONDS = 300
PLACE_DETAILS_CACHE_TTL_SECONDS = 86400
COOLDOWN_MINUTES = 10
RECENT_WINDOW_MINUTES = 60
MAX_SUBMIT_DISTANCE_MILES = 1.0
MAX_SEATS = 200
MAX_MEMORY_CACHE_ENTRIES = 500
NEARBY_PAGE_CACHE_TTL_SECONDS = NEARBY_CACHE_TTL_MINUTES * 60

autocomplete_cache: Dict[str, Dict[str, Any]] = {}
place_details_cache: Dict[str, Dict[str, Any]] = {}
nearby_page_cache: Dict[str, Dict[str, Any]] = {}


def now_utc() -> datetime:
    return datetime.now(timezone.utc)


def parse_iso_datetime(value: str) -> datetime:
    return datetime.fromisoformat(value.replace("Z", "+00:00"))


def json_error(message: str, status_code: int = 400, **extra: Any):
    payload = {"error": message}
    payload.update(extra)
    return jsonify(payload), status_code


def require_google_api_key():
    if not GOOGLE_API_KEY:
        raise RuntimeError("Missing GOOGLE_API_KEY on server")
    return GOOGLE_API_KEY


def haversine_miles(lat1: float, lon1: float, lat2: float, lon2: float) -> float:
    earth_radius_miles = 3958.8
    phi1 = math.radians(lat1)
    phi2 = math.radians(lat2)
    dphi = math.radians(lat2 - lat1)
    dlambda = math.radians(lon2 - lon1)

    a = (
        math.sin(dphi / 2) ** 2
        + math.cos(phi1) * math.cos(phi2) * math.sin(dlambda / 2) ** 2
    )
    c = 2 * math.atan2(math.sqrt(a), math.sqrt(1 - a))
    return earth_radius_miles * c


def build_nearby_cache_key(lat: str, lng: str, radius: str) -> str:
    # Round to about a third of a mile, so nearby searches share saved results
    # without one neighborhood being answered with another's bars.
    lat_key = f"{round(float(lat) * 200) / 200:.3f}"
    lng_key = f"{round(float(lng) * 200) / 200:.3f}"
    radius_key = str(max(500, int(round(float(radius) / 500) * 500)))
    return f"nearby3:{lat_key}:{lng_key}:{radius_key}"


def supabase_get(
    table: str,
    *,
    params: Optional[Dict[str, Any]] = None,
    timeout: int = 10,
):
    return requests.get(
        f"{SUPABASE_URL}/rest/v1/{table}",
        headers=HEADERS,
        params=params,
        timeout=timeout,
    )


def supabase_post(
    table: str,
    *,
    json_body: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    timeout: int = 10,
    merge_duplicates: bool = False,
):
    headers = HEADERS.copy()
    if merge_duplicates:
        headers["Prefer"] = "resolution=merge-duplicates"

    return requests.post(
        f"{SUPABASE_URL}/rest/v1/{table}",
        headers=headers,
        params=params,
        json=json_body,
        timeout=timeout,
    )


def supabase_patch(
    table: str,
    *,
    json_body: Dict[str, Any],
    params: Optional[Dict[str, Any]] = None,
    timeout: int = 10,
):
    return requests.patch(
        f"{SUPABASE_URL}/rest/v1/{table}",
        headers=HEADERS,
        params=params,
        json=json_body,
        timeout=timeout,
    )


def supabase_delete(table: str, *, params: Dict[str, Any], timeout: int = 10):
    return requests.delete(
        f"{SUPABASE_URL}/rest/v1/{table}",
        headers=HEADERS,
        params=params,
        timeout=timeout,
    )


def google_get(url: str, *, params: Dict[str, Any], timeout: int = 10):
    return requests.get(url, params=params, timeout=timeout)


def is_admin_reporter(reporter_id: Optional[str]) -> bool:
    if not reporter_id:
        return False
    return reporter_id in ADMIN_REPORTER_IDS


def get_hidden_place_ids(place_ids: List[str]) -> set[str]:
    if not place_ids:
        return set()

    quoted = ",".join([f'"{place_id}"' for place_id in place_ids])

    response = supabase_get(
        "hidden_places",
        params={
            "select": "place_id",
            "place_id": f"in.({quoted})",
            "active": "eq.true",
        },
    )

    if response.status_code != 200:
        print("HIDDEN PLACES GET ERROR:", response.status_code, response.text)
        return set()

    rows = response.json() or []
    return {
        row.get("place_id")
        for row in rows
        if isinstance(row.get("place_id"), str) and row.get("place_id")
    }


def filter_hidden_places_from_payload(payload: Dict[str, Any]) -> Dict[str, Any]:
    restaurants = payload.get("restaurants", []) or []
    bars = payload.get("bars", []) or []

    all_place_ids = [
        place.get("place_id")
        for place in [*restaurants, *bars]
        if isinstance(place, dict)
        and isinstance(place.get("place_id"), str)
        and place.get("place_id")
    ]

    hidden_place_ids = get_hidden_place_ids(all_place_ids)

    if not hidden_place_ids:
        return payload

    return {
        **payload,
        "restaurants": [
            place
            for place in restaurants
            if place.get("place_id") not in hidden_place_ids
        ],
        "bars": [
            place
            for place in bars
            if place.get("place_id") not in hidden_place_ids
        ],
    }


def filter_hidden_places_from_results(results: List[Dict[str, Any]]) -> List[Dict[str, Any]]:
    place_ids = [
        place.get("place_id")
        for place in results
        if isinstance(place, dict)
        and isinstance(place.get("place_id"), str)
        and place.get("place_id")
    ]

    hidden_place_ids = get_hidden_place_ids(place_ids)

    if not hidden_place_ids:
        return results

    return [
        place
        for place in results
        if place.get("place_id") not in hidden_place_ids
    ]


def get_memory_cache(
    cache_store: Dict[str, Dict[str, Any]],
    cache_key: str,
    ttl_seconds: int,
):
    entry = cache_store.get(cache_key)
    if not entry:
        return None

    created_at = entry.get("created_at")
    payload = entry.get("payload")

    if not isinstance(created_at, datetime):
        cache_store.pop(cache_key, None)
        return None

    if now_utc() - created_at > timedelta(seconds=ttl_seconds):
        cache_store.pop(cache_key, None)
        return None

    return payload


def set_memory_cache(
    cache_store: Dict[str, Dict[str, Any]],
    cache_key: str,
    payload: Any,
):
    # Keep the cache from growing forever: drop the oldest entries.
    while len(cache_store) >= MAX_MEMORY_CACHE_ENTRIES:
        cache_store.pop(next(iter(cache_store)), None)

    cache_store[cache_key] = {
        "created_at": now_utc(),
        "payload": payload,
    }


def get_nearby_cache(cache_key: str):
    response = supabase_get(
        "nearby_cache",
        params={
            "select": "cache_key,payload,updated_at",
            "cache_key": f"eq.{cache_key}",
            "limit": "1",
        },
    )

    if response.status_code != 200:
        print("NEARBY CACHE GET ERROR:", response.status_code, response.text)
        return None

    rows = response.json() or []
    if not rows:
        return None

    row = rows[0]
    updated_at = row.get("updated_at")
    payload = row.get("payload")

    if not updated_at or payload is None:
        return None

    try:
        updated = parse_iso_datetime(updated_at)
    except Exception:
        return None

    if now_utc() - updated > timedelta(minutes=NEARBY_CACHE_TTL_MINUTES):
        return None

    return payload


def set_nearby_cache(cache_key: str, payload: Any):
    body = {
        "cache_key": cache_key,
        "payload": payload,
        "updated_at": now_utc().isoformat(),
    }

    response = supabase_post(
        "nearby_cache",
        json_body=body,
        merge_duplicates=True,
    )

    if response.status_code not in (200, 201):
        print("NEARBY CACHE SET ERROR:", response.status_code, response.text)


def get_cached_place_lat_lng(place_id: str):
    response = supabase_get(
        "places_cache",
        params={
            "select": "place_id,lat,lng",
            "place_id": f"eq.{place_id}",
            "limit": "1",
        },
    )

    if response.status_code != 200:
        print("PLACES_CACHE GET ERROR:", response.status_code, response.text)
        return None

    rows = response.json() or []
    if not rows:
        return None

    row = rows[0]
    return float(row["lat"]), float(row["lng"])


def upsert_cached_place_lat_lng(place_id: str, lat: float, lng: float):
    payload = {
        "place_id": place_id,
        "lat": lat,
        "lng": lng,
        "updated_at": now_utc().isoformat(),
    }

    response = supabase_post(
        "places_cache",
        json_body=payload,
        merge_duplicates=True,
    )

    if response.status_code not in (200, 201):
        print("PLACES_CACHE UPSERT ERROR:", response.status_code, response.text)


def get_place_lat_lng(place_id: str):
    cached = get_cached_place_lat_lng(place_id)
    if cached is not None:
        return cached

    google_key = require_google_api_key()

    response = google_get(
        "https://maps.googleapis.com/maps/api/place/details/json",
        params={
            "place_id": place_id,
            "fields": "geometry/location",
            "key": google_key,
        },
    )
    payload = response.json()

    if payload.get("status") != "OK":
        raise RuntimeError(
            f"Places details error: {payload.get('status')} {payload.get('error_message')}"
        )

    location = payload["result"]["geometry"]["location"]
    lat = float(location["lat"])
    lng = float(location["lng"])

    try:
        upsert_cached_place_lat_lng(place_id, lat, lng)
    except Exception as error:
        print("PLACES_CACHE SAVE FAILED:", str(error))

    return lat, lng


def weighted_average_seats(weighted_sum: float, weight_total: float) -> int:
    # The tiny offset stops rounding error turning e.g. 6 seats into 5.
    return math.floor(weighted_sum / weight_total + 1e-9)


def calculate_weighted_status(rows: List[Dict[str, Any]]):
    current_time = now_utc()
    weighted_sum = 0.0
    weight_total = 0.0

    for row in rows:
        seats = row["seats"]
        created_at = parse_iso_datetime(row["created_at"])
        minutes_old = (current_time - created_at).total_seconds() / 60
        weight = max(0, RECENT_WINDOW_MINUTES - minutes_old)

        weighted_sum += seats * weight
        weight_total += weight

    average = (
        None
        if weight_total == 0
        else weighted_average_seats(weighted_sum, weight_total)
    )

    if not rows:
        return {"average": None, "minutes": None}

    latest_created_at = parse_iso_datetime(rows[0]["created_at"])
    minutes_ago = int((current_time - latest_created_at).total_seconds() / 60)

    return {"average": average, "minutes": minutes_ago}


def fetch_recent_report_for_cooldown(place_id: str, reporter_id: str):
    since = now_utc() - timedelta(minutes=COOLDOWN_MINUTES)

    response = supabase_get(
        "seat_reports",
        params={
            "select": "id,created_at",
            "place_id": f"eq.{place_id}",
            "reporter_id": f"eq.{reporter_id}",
            "created_at": f"gte.{since.isoformat()}",
            "order": "created_at.desc",
            "limit": "1",
        },
        timeout=10,
    )

    return response


def fetch_nearby_page(
    lat: str,
    lng: str,
    radius: str,
    place_type: str,
    google_key: str,
    next_page_token: Optional[str] = None,
):
    base_url = "https://maps.googleapis.com/maps/api/place/nearbysearch/json"

    if next_page_token:
        params = {
            "pagetoken": next_page_token,
            "key": google_key,
        }
    else:
        params = {
            "location": f"{lat},{lng}",
            "radius": radius,
            "type": place_type,
            "key": google_key,
        }

    response = google_get(base_url, params=params, timeout=10)
    payload = response.json()

    status = payload.get("status")
    if status not in ("OK", "ZERO_RESULTS"):
        print(f"NEARBY {place_type} status:", status)
        print(f"NEARBY {place_type} error:", payload.get("error_message"))
        return [], None, False

    return payload.get("results", []), payload.get("next_page_token"), True


# Fields for Google's newer search. It says whether a place serves drinks and
# takes reservations, which is how we spot restaurants that have a bar.
TEXT_SEARCH_FIELDS = ",".join(
    [
        "nextPageToken",
        "places.id",
        "places.displayName",
        "places.shortFormattedAddress",
        "places.location",
        "places.types",
        "places.photos",
        "places.rating",
        "places.priceLevel",
        "places.currentOpeningHours.openNow",
        "places.servesCocktails",
        "places.servesWine",
        "places.servesBeer",
        "places.reservable",
    ]
)

PRICE_LEVELS = {
    "PRICE_LEVEL_FREE": 0,
    "PRICE_LEVEL_INEXPENSIVE": 1,
    "PRICE_LEVEL_MODERATE": 2,
    "PRICE_LEVEL_EXPENSIVE": 3,
    "PRICE_LEVEL_VERY_EXPENSIVE": 4,
}

COUNTER_SERVICE_TYPES = {"cafe", "bakery", "meal_takeaway", "meal_delivery", "store"}
TEXT_PAGE_PREFIX = "text"
PHOTO_NAME_PATTERN = re.compile(r"places/[A-Za-z0-9_-]+/photos/[A-Za-z0-9_-]+")


def new_place_has_bar(place: Dict[str, Any]) -> bool:
    if "bar" in (place.get("types") or []) or place.get("servesCocktails"):
        return True
    serves_drinks = place.get("servesWine") or place.get("servesBeer")
    return bool(serves_drinks and place.get("reservable"))


def legacy_restaurant_may_have_bar(place: Dict[str, Any]) -> bool:
    # The older search doesn't mention drinks, so go by price and type.
    types = set(place.get("types") or [])
    if "bar" in types or "night_club" in types:
        return True
    return (place.get("price_level") or 0) >= 2 and not types & COUNTER_SERVICE_TYPES


def to_legacy_place(place: Dict[str, Any]) -> Dict[str, Any]:
    # Match the shape of the older search, so the app can treat them the same.
    location = place.get("location") or {}
    result: Dict[str, Any] = {
        "place_id": place.get("id"),
        "name": (place.get("displayName") or {}).get("text"),
        "vicinity": place.get("shortFormattedAddress"),
        "geometry": {
            "location": {
                "lat": location.get("latitude"),
                "lng": location.get("longitude"),
            }
        },
        "types": ["restaurant"]
        + (["bar"] if "bar" in (place.get("types") or []) else []),
        "photos": [
            {"photo_reference": photo.get("name")}
            for photo in (place.get("photos") or [])[:1]
        ],
    }

    if place.get("rating") is not None:
        result["rating"] = place["rating"]
    if place.get("priceLevel") in PRICE_LEVELS:
        result["price_level"] = PRICE_LEVELS[place["priceLevel"]]

    open_now = (place.get("currentOpeningHours") or {}).get("openNow")
    if open_now is not None:
        result["opening_hours"] = {"open_now": open_now}

    return result


def search_restaurants_with_bars(
    lat: float,
    lng: float,
    radius: float,
    google_key: str,
    page_token: Optional[str] = None,
):
    """Returns (places, next_page_token), or None if the search isn't available."""
    lat_span = radius / 111000
    lng_span = radius / (111000 * max(0.1, math.cos(math.radians(lat))))

    body: Dict[str, Any] = {
        "textQuery": "restaurant with a bar",
        "includedType": "restaurant",
        "pageSize": 20,
        "locationRestriction": {
            "rectangle": {
                "low": {"latitude": lat - lat_span, "longitude": lng - lng_span},
                "high": {"latitude": lat + lat_span, "longitude": lng + lng_span},
            }
        },
    }
    if page_token:
        body["pageToken"] = page_token

    try:
        response = requests.post(
            "https://places.googleapis.com/v1/places:searchText",
            headers={
                "Content-Type": "application/json",
                "X-Goog-Api-Key": google_key,
                "X-Goog-FieldMask": TEXT_SEARCH_FIELDS,
            },
            json=body,
            timeout=10,
        )
    except requests.RequestException as error:
        print("TEXT SEARCH FAILED:", type(error).__name__)
        return None

    if response.status_code != 200:
        print("TEXT SEARCH STATUS:", response.status_code, response.text[:300])
        return None

    payload = response.json()
    places = [
        to_legacy_place(place)
        for place in payload.get("places") or []
        if new_place_has_bar(place)
    ]

    next_token = payload.get("nextPageToken")
    if next_token:
        # Google needs the same search repeated with the token, so carry it along.
        next_token = f"{TEXT_PAGE_PREFIX}:{lat}:{lng}:{radius}:{next_token}"
    return places, next_token


def dedupe_places(places: List[Dict[str, Any]]):
    seen = set()
    output: List[Dict[str, Any]] = []

    for place in places:
        place_id = place.get("place_id")
        if not place_id or place_id in seen:
            continue
        seen.add(place_id)
        output.append(place)

    return output


def fetch_nearby_places_optimized(
    lat: str,
    lng: str,
    radius: str,
    place_type: str,
    google_key: str,
    min_results_before_paging: int = 18,
    allow_second_page: bool = True,
):
    first_page_results, next_page_token, _ = fetch_nearby_page(
        lat=lat,
        lng=lng,
        radius=radius,
        place_type=place_type,
        google_key=google_key,
    )

    all_results = list(first_page_results)

    if len(all_results) >= min_results_before_paging:
        return dedupe_places(all_results)

    if not allow_second_page or not next_page_token:
        return dedupe_places(all_results)

    time.sleep(2)

    second_page_results, _, _ = fetch_nearby_page(
        lat=lat,
        lng=lng,
        radius=radius,
        place_type=place_type,
        google_key=google_key,
        next_page_token=next_page_token,
    )

    all_results.extend(second_page_results)
    return dedupe_places(all_results)


def parse_total_seats(value: Any, open_seats: int) -> Optional[int]:
    # Optional, so ignore anything that doesn't make sense.
    try:
        total = int(value)
    except (TypeError, ValueError):
        return None

    if total < max(1, open_seats) or total > MAX_SEATS:
        return None
    return total


def typical_total_seats(rows: List[Dict[str, Any]]) -> Optional[int]:
    # The middle of the 5 newest counts, so one wrong count doesn't stick.
    totals = [row["total_seats"] for row in rows if row.get("total_seats")][:5]
    if not totals:
        return None
    return sorted(totals)[len(totals) // 2]


def fetch_total_seats(place_id: str) -> Optional[int]:
    response = supabase_get(
        "seat_reports",
        params={
            "select": "total_seats",
            "place_id": f"eq.{place_id}",
            "total_seats": "not.is.null",
            "order": "created_at.desc",
            "limit": "5",
        },
    )

    if response.status_code != 200:
        return None
    return typical_total_seats(response.json() or [])


@app.route("/submit", methods=["POST"])
def submit():
    data = request.json or {}

    place_id = data.get("place_id")
    bar_name = data.get("bar_name")
    seats = data.get("seats")
    has_bar_seating = data.get("has_bar_seating")
    reporter_id = data.get("reporter_id")
    reporter_lat = data.get("reporter_lat")
    reporter_lng = data.get("reporter_lng")

    if not place_id:
        return json_error("Missing place_id", 400)

    if reporter_id is None or str(reporter_id).strip() == "":
        return json_error("Missing reporter_id", 400)

    if seats is None:
        return json_error("Missing seats", 400)

    try:
        seats_num = int(seats)
        if seats_num < 0 or seats_num > MAX_SEATS:
            return json_error(f"Seats must be between 0 and {MAX_SEATS}", 400)
    except Exception:
        return json_error("Seats must be a number", 400)

    if reporter_lat is None or reporter_lng is None:
        return (
            jsonify(
                {
                    "error": "missing_location",
                    "message": "Please enable location to submit a report.",
                }
            ),
            400,
        )

    try:
        reporter_lat = float(reporter_lat)
        reporter_lng = float(reporter_lng)
    except Exception:
        return (
            jsonify(
                {
                    "error": "bad_location",
                    "message": "Invalid location.",
                }
            ),
            400,
        )

    try:
        place_lat, place_lng = get_place_lat_lng(place_id)
        distance_miles = haversine_miles(
            reporter_lat,
            reporter_lng,
            place_lat,
            place_lng,
        )

        if distance_miles > MAX_SUBMIT_DISTANCE_MILES:
            return (
                jsonify(
                    {
                        "error": "too_far",
                        "message": (
                            f"You must be within {MAX_SUBMIT_DISTANCE_MILES} miles "
                            "to submit a report."
                        ),
                        "distance_miles": distance_miles,
                    }
                ),
                403,
            )
    except Exception as error:
        print("PROXIMITY CHECK FAILED:", repr(error))
        print("place_id:", place_id)
        return (
            jsonify(
                {
                    "error": "proximity_check_failed",
                    "message": "Could not verify location. Try again.",
                }
            ),
            503,
        )

    cooldown_response = fetch_recent_report_for_cooldown(place_id, reporter_id)

    if cooldown_response.status_code != 200:
        print(
            "COOLDOWN CHECK ERROR:",
            cooldown_response.status_code,
            cooldown_response.text,
        )
    else:
        recent = cooldown_response.json() or []
        if recent:
            return (
                jsonify(
                    {
                        "error": "cooldown",
                        "message": (
                            f"Please wait {COOLDOWN_MINUTES} minutes before "
                            "reporting again for this place."
                        ),
                    }
                ),
                429,
            )

    payload = {
        "place_id": place_id,
        "bar_name": bar_name,
        "seats": seats_num,
        "reporter_id": reporter_id,
    }

    if has_bar_seating is not None:
        payload["has_bar_seating"] = bool(has_bar_seating)

    total_seats = parse_total_seats(data.get("total_seats"), seats_num)
    if total_seats is not None:
        payload["total_seats"] = total_seats

    response = supabase_post(
        "seat_reports",
        json_body=payload,
        timeout=10,
    )

    if response.status_code != 201:
        return jsonify({"error": response.text}), 400

    return jsonify({"success": True})


@app.route("/status/<path:place_id>", methods=["GET"])
def status(place_id):
    latest_response = supabase_get(
        "seat_reports",
        params={
            "place_id": f"eq.{place_id}",
            "order": "created_at.desc",
            "limit": "1",
        },
    )

    if latest_response.status_code != 200:
        return jsonify({"average": None, "minutes": None}), 200

    latest_rows = latest_response.json() or []
    if not latest_rows:
        return jsonify({"average": None, "minutes": None}), 200

    all_rows_response = supabase_get(
        "seat_reports",
        params={
            "place_id": f"eq.{place_id}",
            "order": "created_at.desc",
        },
    )

    if all_rows_response.status_code != 200:
        return jsonify({"average": None, "minutes": None}), 200

    rows = all_rows_response.json() or []
    result = calculate_weighted_status(rows)
    return jsonify(result)


@app.route("/status-batch", methods=["POST"])
def status_batch():
    data = request.json or {}
    place_ids = data.get("place_ids", [])

    if not isinstance(place_ids, list) or len(place_ids) == 0:
        return jsonify({"statuses": {}})

    quoted = ",".join([f'"{pid}"' for pid in place_ids])

    response = supabase_get(
        "seat_reports",
        params={
            "place_id": f"in.({quoted})",
            "select": "place_id,seats,created_at,has_bar_seating,total_seats",
            "order": "created_at.desc",
        },
        timeout=10,
    )

    if response.status_code != 200:
        return (
            jsonify(
                {
                    "where": "supabase batch GET /seat_reports",
                    "status_code": response.status_code,
                    "response_text": response.text,
                }
            ),
            500,
        )

    rows = response.json() or []
    current_time = now_utc()

    statuses = {
        pid: {
            "average": None,
            "minutes": None,
            "recent_reports": 0,
            "has_bar_seating": None,
            "total_seats": None,
        }
        for pid in place_ids
    }
    rows_by_place: Dict[str, List[Dict[str, Any]]] = {}

    weighted = {
        pid: {
            "weighted_sum": 0.0,
            "weight_total": 0.0,
        }
        for pid in place_ids
    }

    for row in rows:
        place_id = row["place_id"]
        if place_id not in statuses:
            continue

        rows_by_place.setdefault(place_id, []).append(row)

        created_at = parse_iso_datetime(row["created_at"])
        minutes_old = (current_time - created_at).total_seconds() / 60

        if statuses[place_id]["minutes"] is None:
            statuses[place_id]["minutes"] = int(minutes_old)

        if (
            statuses[place_id]["has_bar_seating"] is None
            and row.get("has_bar_seating") is not None
        ):
            statuses[place_id]["has_bar_seating"] = bool(row.get("has_bar_seating"))

        if minutes_old <= RECENT_WINDOW_MINUTES:
            statuses[place_id]["recent_reports"] += 1

        weight = max(0, RECENT_WINDOW_MINUTES - minutes_old)
        if weight > 0:
            seats = row["seats"]
            weighted[place_id]["weighted_sum"] += seats * weight
            weighted[place_id]["weight_total"] += weight

    for place_id in place_ids:
        statuses[place_id]["total_seats"] = typical_total_seats(
            rows_by_place.get(place_id, [])
        )
        weight_total = weighted[place_id]["weight_total"]
        if weight_total > 0:
            statuses[place_id]["average"] = weighted_average_seats(
                weighted[place_id]["weighted_sum"], weight_total
            )

    return jsonify({"statuses": statuses})


@app.route("/latest/<path:place_id>", methods=["GET"])
def latest(place_id):
    response = supabase_get(
        "seat_reports",
        params={
            "place_id": f"eq.{place_id}",
            "select": "seats,created_at",
            "order": "created_at.desc",
            "limit": "1",
        },
    )

    if response.status_code != 200:
        return jsonify({"seats": None, "minutes": None}), 200

    rows = response.json() or []
    if not rows:
        return jsonify({"seats": None, "minutes": None}), 200

    created_at = parse_iso_datetime(rows[0]["created_at"])
    minutes_ago = int((now_utc() - created_at).total_seconds() / 60)

    return jsonify(
        {
            "seats": rows[0]["seats"],
            "minutes": minutes_ago,
            "total_seats": fetch_total_seats(place_id),
        }
    )


@app.route("/last-update/<path:place_id>")
def last_update(place_id):
    response = supabase_get(
        "seat_reports",
        params={
            "place_id": f"eq.{place_id}",
            "order": "created_at.desc",
            "limit": "1",
        },
    )

    if response.status_code != 200:
        return (
            jsonify(
                {
                    "where": "supabase GET /seat_reports last-update",
                    "status_code": response.status_code,
                    "response_text": response.text,
                }
            ),
            500,
        )

    rows = response.json() or []
    if not rows:
        return jsonify({"minutes": None})

    created_at = parse_iso_datetime(rows[0]["created_at"])
    minutes_ago = int((now_utc() - created_at).total_seconds() / 60)

    return jsonify({"minutes": minutes_ago})


@app.route("/bar-seating-batch", methods=["POST"])
def bar_seating_batch():
    data = request.json or {}
    place_ids = data.get("place_ids") or []

    if not isinstance(place_ids, list) or not place_ids:
        return jsonify({"votes": {}})

    quoted = ",".join([f'"{pid}"' for pid in place_ids])

    response = supabase_get(
        "place_bar_seating_votes",
        params={
            "place_id": f"in.({quoted})",
        },
    )

    if response.status_code != 200:
        return jsonify({"error": response.text}), 500

    rows = response.json() or []
    output = {}

    for row in rows:
        place_id = row["place_id"]
        output[place_id] = {
            "yes": row.get("yes_votes", 0) or 0,
            "no": row.get("no_votes", 0) or 0,
            "total": row.get("total_votes", 0) or 0,
        }

    return jsonify({"votes": output})


def get_request_reporter_id() -> Optional[str]:
    # Sent as a header, not in the address, so it stays out of the server logs.
    reporter_id = request.headers.get("X-Reporter-Id", "").strip()
    if not reporter_id or len(reporter_id) > 100:
        return None
    return reporter_id


@app.route("/me/profile", methods=["GET"])
def my_profile():
    reporter_id = get_request_reporter_id()
    if not reporter_id:
        return json_error("missing reporter id", 400)

    saved = supabase_get(
        "saved_bars",
        params={
            "select": "id,place_id,name,neighborhood,note,created_at",
            "reporter_id": f"eq.{reporter_id}",
            "order": "created_at.desc",
        },
    )
    reports = supabase_get(
        "seat_reports",
        params={
            "select": "id,place_id,seats,created_at,bar_name",
            "reporter_id": f"eq.{reporter_id}",
            "order": "created_at.desc",
            "limit": "10",
        },
    )

    if saved.status_code != 200 or reports.status_code != 200:
        print("PROFILE LOAD ERROR:", saved.status_code, reports.status_code)
        return json_error("could not load profile", 502)

    return jsonify(
        {"saved_bars": saved.json() or [], "recent_reports": reports.json() or []}
    )


@app.route("/me/saved-bars", methods=["POST"])
def save_bar():
    reporter_id = get_request_reporter_id()
    if not reporter_id:
        return json_error("missing reporter id", 400)

    data = request.json or {}
    place_id = str(data.get("place_id") or "").strip()
    if not place_id:
        return json_error("missing place_id", 400)

    response = supabase_post(
        "saved_bars",
        params={"on_conflict": "reporter_id,place_id"},
        json_body={
            "reporter_id": reporter_id,
            "place_id": place_id,
            "name": str(data.get("name") or "Unknown place")[:200],
            "neighborhood": str(data.get("neighborhood") or "Unknown area")[:200],
            "note": str(data.get("note") or "Saved place")[:200],
        },
        merge_duplicates=True,
    )

    if response.status_code not in (200, 201):
        print("SAVE BAR ERROR:", response.status_code, response.text)
        return json_error("could not save bar", 502)

    return jsonify({"ok": True})


@app.route("/me/saved-bars/remove", methods=["POST"])
def remove_saved_bar():
    reporter_id = get_request_reporter_id()
    if not reporter_id:
        return json_error("missing reporter id", 400)

    data = request.json or {}
    place_id = str(data.get("place_id") or "").strip()
    if not place_id:
        return json_error("missing place_id", 400)

    response = supabase_delete(
        "saved_bars",
        params={"reporter_id": f"eq.{reporter_id}", "place_id": f"eq.{place_id}"},
    )

    if response.status_code not in (200, 204):
        print("REMOVE BAR ERROR:", response.status_code, response.text)
        return json_error("could not remove bar", 502)

    return jsonify({"ok": True})


@app.route("/admin/can-hide-place", methods=["GET"])
def admin_can_hide_place():
    reporter_id = request.args.get("reporter_id", "").strip()
    return jsonify({"allowed": is_admin_reporter(reporter_id)}), 200


@app.route("/admin/hide-place", methods=["POST"])
def admin_hide_place():
    data = request.json or {}

    reporter_id = str(data.get("reporter_id") or "").strip()
    place_id = str(data.get("place_id") or "").strip()
    name = str(data.get("name") or "").strip()
    reason = str(data.get("reason") or "").strip()

    if not is_admin_reporter(reporter_id):
        return json_error("forbidden", 403)

    if not place_id:
        return json_error("missing place_id", 400)

    existing = supabase_get(
        "hidden_places",
        params={
            "select": "place_id",
            "place_id": f"eq.{place_id}",
            "limit": "1",
        },
    )

    if existing.status_code != 200:
        return json_error("failed to check hidden place", 500, details=existing.text)

    rows = existing.json() or []

    if rows:
        response = supabase_patch(
            "hidden_places",
            json_body={
                "name": name or None,
                "reason": reason or "Hidden by admin",
                "hidden_by": reporter_id,
                "active": True,
                "updated_at": now_utc().isoformat(),
            },
            params={
                "place_id": f"eq.{place_id}",
            },
        )
    else:
        response = supabase_post(
            "hidden_places",
            json_body={
                "place_id": place_id,
                "name": name or None,
                "reason": reason or "Hidden by admin",
                "hidden_by": reporter_id,
                "active": True,
                "updated_at": now_utc().isoformat(),
            },
        )

    if response.status_code not in (200, 201, 204):
        return json_error("failed to hide place", 500, details=response.text)

    return jsonify({"ok": True, "place_id": place_id}), 200

@app.route("/places-nearby", methods=["GET"])
def places_nearby():
    lat = request.args.get("lat")
    lng = request.args.get("lng")
    radius = request.args.get("radius", "8000")

    if not lat or not lng:
        return json_error("missing coordinates", 400)

    try:
        google_key = require_google_api_key()
    except RuntimeError as error:
        return json_error(str(error), 500)

    cache_key = build_nearby_cache_key(lat, lng, radius)

    try:
        cached = get_nearby_cache(cache_key)
        if cached is not None:
            print("PLACES_NEARBY CACHE HIT:", cache_key)
            filtered_cached = filter_hidden_places_from_payload(cached)
            return jsonify(filtered_cached), 200

        print("PLACES_NEARBY CACHE MISS:", cache_key)

        found = search_restaurants_with_bars(
            float(lat), float(lng), float(radius), google_key
        )

        if found is not None:
            restaurants, restaurants_next_page_token = found
            restaurants_ok = True
        else:
            restaurants, restaurants_next_page_token, restaurants_ok = (
                fetch_nearby_page(
                    lat=lat,
                    lng=lng,
                    radius=radius,
                    place_type="restaurant",
                    google_key=google_key,
                )
            )
            restaurants = [
                place for place in restaurants if legacy_restaurant_may_have_bar(place)
            ]

        bars, bars_next_page_token, bars_ok = fetch_nearby_page(
            lat=lat,
            lng=lng,
            radius=radius,
            place_type="bar",
            google_key=google_key,
        )

        restaurants = dedupe_places(restaurants)
        bars = dedupe_places(bars)

        payload = {
            "restaurants": restaurants,
            "bars": bars,
            "restaurants_next_page_token": restaurants_next_page_token,
            "bars_next_page_token": bars_next_page_token,
        }

        filtered_payload = filter_hidden_places_from_payload(payload)

        # Don't save results from a failed Google call, or the area looks empty.
        if restaurants_ok and bars_ok:
            try:
                set_nearby_cache(cache_key, payload)
            except Exception as error:
                print("NEARBY CACHE SAVE FAILED:", repr(error))

        return jsonify(filtered_payload), 200

    except Exception as error:
        # The full error can contain the API key, so keep it out of the response.
        print("PLACES_NEARBY FAILED:", type(error).__name__)
        return json_error("places_nearby failed", 500)

@app.route("/places-nearby-page", methods=["GET"])
def places_nearby_page():
    page_token = request.args.get("page_token", "").strip()
    place_type = request.args.get("place_type", "").strip()

    if not page_token:
        return json_error("missing page_token", 400)

    if place_type not in ("bar", "restaurant"):
        return json_error("invalid place_type", 400)

    try:
        google_key = require_google_api_key()
    except RuntimeError as error:
        return json_error(str(error), 500)

    cached = get_memory_cache(
        nearby_page_cache,
        page_token,
        NEARBY_PAGE_CACHE_TTL_SECONDS,
    )
    if cached is not None:
        return (
            jsonify(
                {
                    "place_type": place_type,
                    "results": filter_hidden_places_from_results(cached["results"]),
                    "next_page_token": cached["next_page_token"],
                }
            ),
            200,
        )

    if page_token.startswith(f"{TEXT_PAGE_PREFIX}:"):
        try:
            _, lat, lng, radius, text_token = page_token.split(":", 4)
            found = search_restaurants_with_bars(
                float(lat), float(lng), float(radius), google_key, text_token
            )
        except ValueError:
            return json_error("invalid page_token", 400)

        if found is None:
            return json_error("places_nearby_page failed", 502)

        places, next_page_token = found
        results = dedupe_places(places)
        set_memory_cache(
            nearby_page_cache,
            page_token,
            {"results": results, "next_page_token": next_page_token},
        )
        return (
            jsonify(
                {
                    "place_type": place_type,
                    "results": filter_hidden_places_from_results(results),
                    "next_page_token": next_page_token,
                }
            ),
            200,
        )

    for attempt in range(4):
        response = google_get(
            "https://maps.googleapis.com/maps/api/place/nearbysearch/json",
            params={
                "pagetoken": page_token,
                "key": google_key,
            },
            timeout=10,
        )
        payload = response.json()
        status = payload.get("status")

        if status in ("OK", "ZERO_RESULTS"):
            results = dedupe_places(payload.get("results", []))
            if place_type == "restaurant":
                results = [
                    place for place in results if legacy_restaurant_may_have_bar(place)
                ]
            set_memory_cache(
                nearby_page_cache,
                page_token,
                {
                    "results": results,
                    "next_page_token": payload.get("next_page_token"),
                },
            )
            filtered_results = filter_hidden_places_from_results(results)

            return (
                jsonify(
                    {
                        "place_type": place_type,
                        "results": filtered_results,
                        "next_page_token": payload.get("next_page_token"),
                    }
                ),
                200,
            )

        if status == "INVALID_REQUEST":
            time.sleep(2)
            continue

        print("PLACES_NEARBY_PAGE ERROR:", status, payload.get("error_message"))
        return jsonify({"error": "places_nearby_page failed", "status": status}), 500

    return jsonify({"error": "page token not ready"}), 503


@app.route("/places-autocomplete", methods=["GET"])
def places_autocomplete():
    try:
        google_key = require_google_api_key()
    except RuntimeError as error:
        return json_error(str(error), 500)

    query = request.args.get("input", "").strip()
    if len(query) < 2:
        return jsonify({"predictions": []})

    lat = request.args.get("lat")
    lng = request.args.get("lng")
    radius = request.args.get("radius", "30000")

    normalized_query = " ".join(query.lower().split())
    lat_key = f"{float(lat):.2f}" if lat else "none"
    lng_key = f"{float(lng):.2f}" if lng else "none"
    cache_key = f"autocomplete:{normalized_query}:{lat_key}:{lng_key}:{radius}"

    cached = get_memory_cache(
        autocomplete_cache,
        cache_key,
        AUTOCOMPLETE_CACHE_TTL_SECONDS,
    )
    if cached is not None:
        print("AUTOCOMPLETE CACHE HIT:", cache_key)
        return jsonify(cached), 200

    params = {
        "input": query,
        "types": "establishment",
        "key": google_key,
        "strictbounds": "false",
    }

    if lat and lng:
        params["location"] = f"{lat},{lng}"
        params["radius"] = radius

    response = google_get(
        "https://maps.googleapis.com/maps/api/place/autocomplete/json",
        params=params,
        timeout=10,
    )
    payload = response.json()

    response_payload = {
        "status": payload.get("status"),
        "predictions": payload.get("predictions", []),
        "error_message": payload.get("error_message"),
    }

    if response_payload["status"] == "OK":
        set_memory_cache(autocomplete_cache, cache_key, response_payload)

    return jsonify(response_payload), 200

@app.route("/place-details", methods=["GET"])
def place_details():
    try:
        google_key = require_google_api_key()
    except RuntimeError as error:
        return json_error(str(error), 500)

    place_id = request.args.get("place_id", "").strip()
    if not place_id:
        return json_error("missing place_id", 400)

    fields = request.args.get(
        "fields",
        "place_id,name,vicinity,geometry,opening_hours,types,photos,rating,user_ratings_total,price_level",
    )

    cache_key = f"place-details:{place_id}:{fields}"
    cached = get_memory_cache(
        place_details_cache,
        cache_key,
        PLACE_DETAILS_CACHE_TTL_SECONDS,
    )
    if cached is not None:
        print("PLACE DETAILS CACHE HIT:", cache_key)
        return jsonify(cached), 200

    response = google_get(
        "https://maps.googleapis.com/maps/api/place/details/json",
        params={
            "place_id": place_id,
            "fields": fields,
            "key": google_key,
        },
        timeout=10,
    )
    payload = response.json()

    response_payload = {
        "status": payload.get("status"),
        "result": payload.get("result"),
        "error_message": payload.get("error_message"),
    }

    if response_payload["status"] == "OK":
        set_memory_cache(place_details_cache, cache_key, response_payload)

    return jsonify(response_payload), 200

@app.route("/place-photo", methods=["GET"])
def place_photo():
    try:
        google_key = require_google_api_key()
    except RuntimeError as error:
        return json_error(str(error), 500)

    ref = request.args.get("ref", "").strip()
    if not ref:
        return json_error("missing ref", 400)

    maxwidth = request.args.get("maxwidth", "800")

    # Ask Google for the photo here, then send the app only the final image
    # address, which does not contain the API key.
    if PHOTO_NAME_PATTERN.fullmatch(ref):
        photo_url = f"https://places.googleapis.com/v1/{ref}/media"
        photo_params = {"maxWidthPx": maxwidth, "key": google_key}
    else:
        photo_url = "https://maps.googleapis.com/maps/api/place/photo"
        photo_params = {
            "maxwidth": maxwidth,
            "photoreference": ref,
            "key": google_key,
        }

    try:
        response = requests.get(
            photo_url,
            params=photo_params,
            timeout=10,
            allow_redirects=False,
        )
    except requests.RequestException as error:
        print("PLACE PHOTO ERROR:", type(error).__name__)
        return json_error("photo unavailable", 502)

    image_url = response.headers.get("Location")
    if response.status_code not in (301, 302, 303, 307, 308) or not image_url:
        print("PLACE PHOTO ERROR: status", response.status_code)
        return json_error("photo unavailable", 502)

    if google_key in image_url:
        print("PLACE PHOTO ERROR: key found in image address")
        return json_error("photo unavailable", 502)

    return redirect(image_url, code=302)


if __name__ == "__main__":
    port = int(os.environ.get("PORT", 5000))
    socketio.run(app, host="0.0.0.0", port=port, allow_unsafe_werkzeug=True)
