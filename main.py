
from rentcast_budget_v17 import (
    install_guard_v17,
    guest_get_v17,
    read_preview_v17,
    publish_preview_v17,
)

install_guard_v17()

import os
import time
from concurrent.futures import ThreadPoolExecutor
import re
from datetime import datetime, timezone
import requests
from fastapi import FastAPI, HTTPException, Header
from fastapi.middleware.cors import CORSMiddleware
from pydantic import BaseModel

API_KEY = os.getenv("RENTCAST_API_KEY")
NESTROVA_INTERNAL_API_KEY = os.getenv("NESTROVA_INTERNAL_API_KEY")
RESEND_API_KEY = os.getenv("RESEND_API_KEY")
SUPABASE_URL = (os.getenv("SUPABASE_URL") or "").rstrip("/")
SUPABASE_SERVICE_ROLE_KEY = os.getenv("SUPABASE_SERVICE_ROLE_KEY")
ALERT_FROM_EMAIL = os.getenv("ALERT_FROM_EMAIL", "Nestrova Alerts <onboarding@resend.dev>")
NESTROVA_APP_URL = os.getenv("NESTROVA_APP_URL", "https://home-deal-ai.vercel.app")

FREE_ANALYZE_MONTHLY_LIMIT = int(os.getenv("FREE_ANALYZE_MONTHLY_LIMIT", "5"))
FREE_FIND_DEALS_MONTHLY_LIMIT = int(os.getenv("FREE_FIND_DEALS_MONTHLY_LIMIT", "1"))
PRO_ANALYZE_MONTHLY_LIMIT = int(os.getenv("PRO_ANALYZE_MONTHLY_LIMIT", "50"))
PRO_FIND_DEALS_MONTHLY_LIMIT = int(os.getenv("PRO_FIND_DEALS_MONTHLY_LIMIT", "10"))

headers = {"X-Api-Key": API_KEY}

app = FastAPI()

app.add_middleware(
    CORSMiddleware,
    allow_origins=[
        "http://localhost:3000",
        "https://home-deal-ai.vercel.app",
    ],
    allow_credentials=False,
    allow_methods=["*"],
    allow_headers=["*"],
)


class AnalyzeRequest(BaseModel):
    address: str
    listing_price: float
    down_payment_percent: float = 25
    interest_rate: float = 6.5
    loan_term_years: int = 30
    user_id: str | None = None
    is_pro: bool = False


class FindDealsRequest(BaseModel):
    city: str
    state: str
    max_price: int
    limit: int = 5
    is_pro: bool = False
    user_id: str | None = None


class RunAlertsRequest(BaseModel):
    max_alerts: int = 25


# -----------------------------
# Cost protection + cache helpers
# -----------------------------

class BrowsePageRequest(FindDealsRequest):
    map_bounds: dict | None = None
    page_offset: int = 0
    expected_page_size: int | None = None
    zip_code: str | None = None
    property_address: str | None = None
    listing_filters: dict | None = None


class BrowseAreaRequest(FindDealsRequest):
    map_bounds: dict


def _nestrova_area_v11(bounds):
    import math

    if not isinstance(bounds, dict) or set(bounds) != {"south", "west", "north", "east"}:
        raise HTTPException(status_code=400, detail="Invalid map bounds.")

    if any(type(v) not in (int, float) or not -180 <= v <= 180 for v in bounds.values()):
        raise HTTPException(status_code=400, detail="Invalid map coordinates.")

    b = {k: round(float(v), 6) for k,v in bounds.items()}

    s,w,n,e = (b[k] for k in ("south", "west", "north", "east"))

    if not (-85 <= s < n <= 85 and -180 <= w < e <= 180):
        raise HTTPException(status_code=400, detail="Choose a smaller map area without crossing the date line.")

    near_equator = min(abs(s),abs(n)) if s*n > 0 else 0

    radius = max(.1, math.ceil(
        100 * 69.2 * math.hypot(
            (n-s)/2,
            (e-w)/2 * math.cos(math.radians(near_equator))
        )
    ) / 100)

    if radius > 25:
        raise HTTPException(status_code=400, detail="Zoom in to search this area (maximum radius 25 miles).")

    return {
        "bounds": b,
        "params": {
            "latitude": (s+n)/2,
            "longitude": (w+e)/2,
            "radius": radius
        }
    }


def rank_listing_candidate(listing, max_price):
    price = float(listing.get("price") or 0)

    if price <= 0:
        return -1000

    if price > float(max_price):
        return -1000

    score = 0.0

    property_type = str(
        listing.get("propertyType") or ""
    ).strip().lower()

    bedrooms = listing.get("bedrooms")
    bathrooms = listing.get("bathrooms")
    square_footage = listing.get("squareFootage")

    # Prefer typical residential inventory first.
    if (
        "single" in property_type
        or "detached" in property_type
    ):
        score += 25

    elif "condo" in property_type:
        score += 22

    elif "town" in property_type:
        score += 21

    elif (
        "multi" in property_type
        or "duplex" in property_type
        or "triplex" in property_type
        or "fourplex" in property_type
    ):
        score += 20

    elif (
        "manufactured" in property_type
        or "mobile" in property_type
    ):
        score += 12

    elif "land" in property_type:
        score -= 30

    elif property_type:
        score += 5

    # Reward listings with enough metadata for better comparison.
    if bedrooms is not None:
        score += 6

    if bathrooms is not None:
        score += 6

    try:
        sqft = float(square_footage or 0)
        if sqft > 0:
            score += 8
    except (TypeError, ValueError):
        pass

    # Slight preference for listings comfortably inside budget.
    budget_ratio = price / max(float(max_price), 1.0)

    if budget_ratio <= 0.85:
        score += 6
    elif budget_ratio <= 0.95:
        score += 3

    return round(score, 2)

def normalize_address(address):
    return re.sub(r"\s+", " ", address.strip().lower())


def make_property_data_cache_key(address):
    normalized_address = normalize_address(address)

    return (
        f"property_data|"
        f"{normalized_address}"
    )

def make_cache_key(address, listing_price, down_payment_percent=25, interest_rate=6.5, loan_term_years=30):
    normalized_address = normalize_address(address)
    return (
        f"analysis_v2|"
        f"{normalized_address}|"
        f"price:{round(float(listing_price), 2)}|"
        f"down:{round(float(down_payment_percent), 2)}|"
        f"rate:{round(float(interest_rate), 3)}|"
        f"term:{int(loan_term_years)}"
    )


def make_find_deals_cache_key(
    city,
    state,
    max_price,
    plan,
):
    normalized_city = re.sub(
        r"\s+",
        " ",
        str(city or "").strip().lower(),
    )

    normalized_state = (
        str(state or "")
        .strip()
        .upper()
    )

    normalized_plan = (
        str(plan or "free")
        .strip()
        .lower()
    )

    return (
        f"find_deals_v2|"
        f"{normalized_city}|"
        f"{normalized_state}|"
        f"{int(float(max_price))}|"
        f"{normalized_plan}"
    )



import threading as _nestrova_threading

_nestrova_supabase_http_local = _nestrova_threading.local()

def _nestrova_supabase_http():
    session = getattr(
        _nestrova_supabase_http_local,
        "session",
        None,
    )
    if session is None:
        session = requests.Session()
        _nestrova_supabase_http_local.session = session
    return session

def get_cached_find_deals(
    user_id,
    search_key,
):
    if (
        not user_id
        or not SUPABASE_URL
        or not SUPABASE_SERVICE_ROLE_KEY
    ):
        return None

    try:
        response = _nestrova_supabase_http().get(
            f"{SUPABASE_URL}/rest/v1/property_search_cache",
            headers=get_supabase_headers(),
            params={
                "user_id": f"eq.{user_id}",
                "search_key": f"eq.{search_key}",
                "select": "result,updated_at",
                "limit": "1",
            },
            timeout=10,
        )

        if response.status_code != 200:
            return None

        rows = response.json()

        if not rows:
            return None

        result = rows[0].get("result")
        updated_at = rows[0].get("updated_at")

        if not isinstance(result, dict):
            return None

        if not updated_at:
            return None

        try:
            cached_at = datetime.fromisoformat(
                str(updated_at).replace("Z", "+00:00")
            )

            if cached_at.tzinfo is None:
                cached_at = cached_at.replace(
                    tzinfo=timezone.utc
                )

            cache_age_seconds = (
                datetime.now(timezone.utc) - cached_at
            ).total_seconds()

            if cache_age_seconds > 1800:
                return None

        except Exception:
            return None

        cached_deals = result.get("deals")

        if not isinstance(cached_deals, list):
            return None

        if len(cached_deals) == 0:
            return None

        result = dict(result)
        result["search_cache_status"] = "hit"
        result["usage_charged"] = False

        return result

    except Exception:
        return None


def save_cached_find_deals(
    user_id,
    search_key,
    city,
    state,
    max_price,
    plan,
    result,
):
    if (
        not user_id
        or not SUPABASE_URL
        or not SUPABASE_SERVICE_ROLE_KEY
    ):
        return

    try:
        deals = result.get("deals")

        if not isinstance(deals, list):
            return

        if len(deals) == 0:
            return

        result_to_store = dict(result)
        result_to_store["search_cache_status"] = "stored"

        payload = {
            "user_id": user_id,
            "search_key": search_key,
            "city": city,
            "state": state,
            "max_price": max_price,
            "plan": plan,
            "result": result_to_store,
            "updated_at":
                datetime.now(timezone.utc).isoformat(),
        }

        _nestrova_supabase_http().post(
            f"{SUPABASE_URL}/rest/v1/property_search_cache",
            headers={
                **get_supabase_headers(),
                "Prefer":
                    "resolution=merge-duplicates,return=minimal",
            },
            params={
                "on_conflict":
                    "user_id,search_key",
            },
            json=payload,
            timeout=10,
        )

    except Exception:
        return

def get_property_market_data(address):
    cache_key = make_property_data_cache_key(
        address,
    )

    cached = get_cached_property(
        cache_key,
    )

    if cached:
        return {
            "value_data":
                cached.get("value_data") or {},
            "rent_data":
                cached.get("rent_data") or {},
            "cache_status": "hit",
        }

    def fetch_value_data():
        return requests.get(
            "https://api.rentcast.io/v1/avm/value",
            headers=headers,
            params={"address": address},
            timeout=15,
        )

    def fetch_rent_data():
        return requests.get(
            "https://api.rentcast.io/v1/avm/rent/long-term",
            headers=headers,
            params={"address": address},
            timeout=15,
        )

    market_data_started_at = time.perf_counter()

    with ThreadPoolExecutor(
        max_workers=2
    ) as executor:
        value_future = executor.submit(
            fetch_value_data
        )

        rent_future = executor.submit(
            fetch_rent_data
        )

        value_response = value_future.result()
        rent_response = rent_future.result()

    market_data_ms = round(
        (
            time.perf_counter()
            - market_data_started_at
        ) * 1000,
        2,
    )

    print(
        "[PROPERTY_MARKET_DATA_PARALLEL]",
        {
            "address": address,
            "market_data_ms": market_data_ms,
            "value_status":
                value_response.status_code,
            "rent_status":
                rent_response.status_code,
        },
        flush=True,
    )

    if value_response.status_code != 200:
        raise HTTPException(
            status_code=400,
            detail=
                "Could not get fair value data for this address.",
        )

    if rent_response.status_code != 200:
        raise HTTPException(
            status_code=400,
            detail=
                "Could not get rent estimate data for this address.",
        )

    value_data = value_response.json()
    rent_data = rent_response.json()
    payload = {
        "value_data": value_data,
        "rent_data": rent_data,
        "cache_status": "miss",
    }

    save_cached_property(
        cache_key,
        address,
        0,
        payload,
    )

    return payload

def get_cached_property(cache_key):
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        return None

    try:
        response = _nestrova_supabase_http().get(
            f"{SUPABASE_URL}/rest/v1/property_cache",
            headers=get_supabase_headers(),
            params={
                "cache_key": f"eq.{cache_key}",
                "select": "result,updated_at",
                "limit": "1",
            },
            timeout=10,
        )

        if response.status_code != 200:
            return None

        rows = response.json()
        if not rows:
            return None

        result = rows[0].get("result")
        if isinstance(result, dict):
            result["cache_status"] = "hit"
        return result

    except Exception:
        return None


def get_cached_properties(cache_keys):
    if (
        not cache_keys
        or not SUPABASE_URL
        or not SUPABASE_SERVICE_ROLE_KEY
    ):
        return {}

    try:
        unique_keys = list(dict.fromkeys(cache_keys))

        quoted_keys = []

        for cache_key in unique_keys:
            safe_key = (
                str(cache_key)
                .replace("\\", "\\\\")
                .replace('"', '\\"')
            )

            quoted_keys.append(
                f'"{safe_key}"'
            )

        response = _nestrova_supabase_http().get(
            f"{SUPABASE_URL}/rest/v1/property_cache",
            headers=get_supabase_headers(),
            params={
                "cache_key":
                    f"in.({','.join(quoted_keys)})",
                "select":
                    "cache_key,result,created_at",
            },
            timeout=10,
        )

        if response.status_code != 200:
            print(
                "[PROPERTY_CACHE_BATCH_FAILED]",
                {
                    "status":
                        response.status_code,
                    "key_count":
                        len(unique_keys),
                    "error":
                        response.text[:500],
                },
                flush=True,
            )

            return {}

        rows = response.json()

        cached_results = {}

        for row in rows:
            cache_key = row.get("cache_key")
            result = row.get("result")

            if (
                not cache_key
                or not isinstance(result, dict)
            ):
                continue

            result = dict(result)
            result["cache_status"] = "hit"

            cached_results[cache_key] = result

        return cached_results

    except Exception as error:
        print(
            "[PROPERTY_CACHE_BATCH_FAILED]",
            {
                "error_type":
                    type(error).__name__,
                "error":
                    str(error),
            },
            flush=True,
        )

        return {}

def save_cached_property(cache_key, address, listing_price, result):
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        return

    try:
        result_to_store = dict(result)
        result_to_store["cache_status"] = "stored"

        payload = {
            "cache_key": cache_key,
            "address": address,
            "listing_price": listing_price,
            "result": result_to_store,
        }

        _nestrova_supabase_http().post(
            f"{SUPABASE_URL}/rest/v1/property_cache",
            headers={
                **get_supabase_headers(),
                "Prefer": "resolution=merge-duplicates,return=minimal",
            },
            json=payload,
            timeout=10,
        )
    except Exception:
        return


def calculate_monthly_mortgage(listing_price, down_payment_percent, interest_rate, loan_term_years):
    down_payment = listing_price * (down_payment_percent / 100)
    loan_amount = listing_price - down_payment
    monthly_rate = (interest_rate / 100) / 12
    total_months = loan_term_years * 12

    if monthly_rate == 0:
        monthly_payment = loan_amount / total_months
    else:
        monthly_payment = (
            loan_amount * monthly_rate * (1 + monthly_rate) ** total_months
        ) / ((1 + monthly_rate) ** total_months - 1)

    return monthly_payment, loan_amount, down_payment


def _nestrova_construction_year_v2(value):
    """Return a reported construction year, without inventing a missing one."""
    if type(value) not in (int, float):
        return None
    if not 1600 <= value <= 2100:
        return None
    if value != int(value):
        return None
    return int(value)


def calculate_deal_score(discount_percent, gross_rent_yield, year_built, cash_flow):
    score = 0
    reasons = []
    year_built = _nestrova_construction_year_v2(year_built)

    if discount_percent >= 10:
        score += 40
        reasons.append("More than 10% below Fair Value (+40)")
    elif discount_percent >= 5:
        score += 30
        reasons.append("More than 5% below Fair Value (+30)")
    elif discount_percent >= 0:
        score += 15
        reasons.append("Slightly below Fair Value (+15)")
    else:
        score -= 10
        reasons.append("Above Fair Value (-10)")

    if gross_rent_yield >= 6:
        score += 30
        reasons.append("Rental yield above 6% (+30)")
    elif gross_rent_yield >= 4:
        score += 20
        reasons.append("Rental yield above 4% (+20)")
    elif gross_rent_yield >= 3:
        score += 10
        reasons.append("Rental yield above 3% (+10)")
    else:
        reasons.append("Low rental yield (+0)")

    if year_built is None:
        reasons.append("Construction year unavailable; no age adjustment applied (+0)")
    elif year_built >= 2015:
        score += 15
        reasons.append("Relatively new property (+15)")
    elif year_built >= 2000:
        score += 10
        reasons.append("Built after 2000 (+10)")
    elif year_built >= 1980:
        score += 5
        reasons.append("Built between 1980 and 1999 (+5)")
    else:
        score -= 5
        reasons.append("Aging property (-5)")

    if cash_flow >= 500:
        score += 15
        reasons.append("Strong positive monthly cash flow (+15)")
    elif cash_flow >= 0:
        score += 8
        reasons.append("Positive monthly cash flow (+8)")
    elif cash_flow >= -500:
        score -= 5
        reasons.append("Slightly negative monthly cash flow (-5)")
    else:
        score -= 15
        reasons.append("Weak monthly cash flow (-15)")

    return max(0, min(score, 100)), reasons


def calculate_forecast_score(discount_percent, gross_rent_yield, deal_score, cash_flow, year_built):
    score = 50
    reasons = []
    year_built = _nestrova_construction_year_v2(year_built)

    if discount_percent >= 10:
        score += 18
        reasons.append("Property appears significantly undervalued versus estimated fair value.")
    elif discount_percent >= 5:
        score += 12
        reasons.append("Property appears moderately undervalued versus estimated fair value.")
    elif discount_percent < -5:
        score -= 12
        reasons.append("Property appears overpriced versus estimated fair value.")

    if gross_rent_yield >= 6:
        score += 12
        reasons.append("Strong rental yield supports investment demand.")
    elif gross_rent_yield >= 4:
        score += 7
        reasons.append("Moderate rental yield supports stable investment potential.")
    else:
        score -= 6
        reasons.append("Low rental yield may limit investor demand.")

    if deal_score >= 80:
        score += 12
        reasons.append("High deal score indicates strong overall investment quality.")
    elif deal_score >= 65:
        score += 7
        reasons.append("Good deal score indicates above-average investment quality.")
    elif deal_score < 45:
        score -= 8
        reasons.append("Low deal score suggests weaker investment quality.")

    if cash_flow >= 500:
        score += 10
        reasons.append("Strong positive cash flow improves holding potential.")
    elif cash_flow >= 0:
        score += 5
        reasons.append("Positive cash flow improves holding stability.")
    elif cash_flow < -500:
        score -= 10
        reasons.append("Weak cash flow may reduce investment attractiveness.")

    if year_built is None:
        reasons.append("Construction year unavailable; age-based adjustment omitted.")
    elif year_built >= 2015:
        score += 5
        reasons.append("Newer property may reduce maintenance risk.")
    elif year_built < 1980:
        score -= 5
        reasons.append("Older property may carry higher repair risk.")

    score = max(0, min(score, 100))

    if score >= 80:
        outlook = "Strong Growth Potential"
    elif score >= 65:
        outlook = "Growth Potential"
    elif score >= 45:
        outlook = "Stable Outlook"
    elif score >= 25:
        outlook = "Limited Growth"
    else:
        outlook = "Weak Outlook"

    return score, outlook, reasons


def calculate_neighborhood_score(gross_rent_yield, cash_flow, year_built, deal_score, forecast_score):
    score = 50
    reasons = []
    year_built = _nestrova_construction_year_v2(year_built)

    if gross_rent_yield >= 6:
        score += 15
        reasons.append("Strong rental yield suggests healthy rental demand.")
    elif gross_rent_yield >= 4:
        score += 10
        reasons.append("Moderate rental yield suggests stable rental demand.")
    else:
        score -= 8
        reasons.append("Low rental yield may indicate weaker rental demand.")

    if cash_flow >= 500:
        score += 15
        reasons.append("Strong cash flow supports long-term holding strength.")
    elif cash_flow >= 0:
        score += 8
        reasons.append("Positive cash flow supports investment stability.")
    else:
        score -= 10
        reasons.append("Negative cash flow may create holding risk.")

    if year_built is None:
        reasons.append("Construction year unavailable; age-based adjustment omitted.")
    elif year_built >= 2015:
        score += 12
        reasons.append("Newer property may reduce repair and maintenance risk.")
    elif year_built >= 2000:
        score += 8
        reasons.append("Reported construction year is 2000 or later.")
    elif year_built < 1980:
        score -= 8
        reasons.append("Older property may require more maintenance review.")

    if deal_score >= 80:
        score += 10
        reasons.append("High deal score supports a strong local investment profile.")
    elif deal_score >= 65:
        score += 6
        reasons.append("Good deal score supports a positive investment profile.")
    elif deal_score < 45:
        score -= 8
        reasons.append("Lower deal score weakens the investment profile.")

    if forecast_score >= 80:
        score += 8
        reasons.append("Strong appreciation outlook supports neighborhood potential.")
    elif forecast_score >= 65:
        score += 5
        reasons.append("Positive appreciation outlook supports neighborhood potential.")
    elif forecast_score < 45:
        score -= 6
        reasons.append("Weak appreciation outlook may limit neighborhood upside.")

    score = max(0, min(score, 100))

    if score >= 85:
        grade = "Excellent Neighborhood Profile"
    elif score >= 70:
        grade = "Strong Neighborhood Profile"
    elif score >= 55:
        grade = "Stable Neighborhood Profile"
    elif score >= 40:
        grade = "Mixed Neighborhood Profile"
    else:
        grade = "Weak Neighborhood Profile"

    return score, grade, reasons

def build_ranked_comparables(value_data, limit=5):
    subject = value_data.get("subjectProperty") or {}
    raw_comparables = value_data.get("comparables") or []

    subject_sqft = float(
        subject.get("squareFootage") or 0
    )
    subject_year = int(
        subject.get("yearBuilt") or 0
    )
    subject_beds = float(
        subject.get("bedrooms") or 0
    )
    subject_baths = float(
        subject.get("bathrooms") or 0
    )
    subject_type = str(
        subject.get("propertyType") or ""
    ).strip().lower()

    ranked = []

    for comp in raw_comparables:
        try:
            correlation = float(
                comp.get("correlation") or 0
            )
            distance = float(
                comp.get("distance") or 999
            )

            comp_sqft = float(
                comp.get("squareFootage") or 0
            )
            comp_year = int(
                comp.get("yearBuilt") or 0
            )
            comp_beds = float(
                comp.get("bedrooms") or 0
            )
            comp_baths = float(
                comp.get("bathrooms") or 0
            )
            comp_type = str(
                comp.get("propertyType") or ""
            ).strip().lower()

            if subject_sqft > 0 and comp_sqft > 0:
                sqft_similarity = max(
                    0.0,
                    1.0
                    - abs(
                        comp_sqft - subject_sqft
                    )
                    / subject_sqft,
                )
            else:
                sqft_similarity = 0.5

            if subject_year > 0 and comp_year > 0:
                year_similarity = max(
                    0.0,
                    1.0
                    - abs(
                        comp_year - subject_year
                    )
                    / 25.0,
                )
            else:
                year_similarity = 0.5

            bed_similarity = max(
                0.0,
                1.0
                - min(
                    abs(comp_beds - subject_beds),
                    2.0,
                )
                / 2.0,
            )

            bath_similarity = max(
                0.0,
                1.0
                - min(
                    abs(comp_baths - subject_baths),
                    2.0,
                )
                / 2.0,
            )

            room_similarity = (
                bed_similarity
                + bath_similarity
            ) / 2.0

            distance_similarity = max(
                0.0,
                1.0
                - min(distance, 2.0) / 2.0,
            )

            type_similarity = (
                1.0
                if (
                    subject_type
                    and comp_type
                    and subject_type == comp_type
                )
                else 0.6
            )

            similarity_score = round(
                (
                    correlation * 0.35
                    + sqft_similarity * 0.25
                    + year_similarity * 0.12
                    + room_similarity * 0.10
                    + distance_similarity * 0.10
                    + type_similarity * 0.08
                )
                * 100
            )

            ranked.append(
                {
                    "id": comp.get("id"),
                    "address": comp.get(
                        "formattedAddress"
                    ),
                    "city": comp.get("city"),
                    "state": comp.get("state"),
                    "zip_code": comp.get(
                        "zipCode"
                    ),
                    "property_type": comp.get(
                        "propertyType"
                    ),
                    "bedrooms": comp.get(
                        "bedrooms"
                    ),
                    "bathrooms": comp.get(
                        "bathrooms"
                    ),
                    "square_footage": comp.get(
                        "squareFootage"
                    ),
                    "lot_size": comp.get(
                        "lotSize"
                    ),
                    "year_built": comp.get(
                        "yearBuilt"
                    ),
                    "status": comp.get("status"),
                    "price": comp.get("price"),
                    "listing_type": comp.get(
                        "listingType"
                    ),
                    "listed_date": comp.get(
                        "listedDate"
                    ),
                    "removed_date": comp.get(
                        "removedDate"
                    ),
                    "days_on_market": comp.get(
                        "daysOnMarket"
                    ),
                    "distance_miles": comp.get(
                        "distance"
                    ),
                    "days_old": comp.get(
                        "daysOld"
                    ),
                    "rentcast_correlation": comp.get(
                        "correlation"
                    ),
                    "similarity_score": max(
                        0,
                        min(100, similarity_score),
                    ),
                }
            )

        except (TypeError, ValueError):
            continue

    ranked.sort(
        key=lambda item: (
            item["similarity_score"],
            float(
                item.get(
                    "rentcast_correlation"
                )
                or 0
            ),
            -float(
                item.get("distance_miles")
                or 999
            ),
        ),
        reverse=True,
    )

    return ranked[: max(1, int(limit))]


def calculate_appreciation_forecast(forecast_score, deal_score, neighborhood_score):
    if forecast_score >= 90:
        appreciation = 10.0
    elif forecast_score >= 80:
        appreciation = 7.0
    elif forecast_score >= 70:
        appreciation = 5.0
    elif forecast_score >= 60:
        appreciation = 3.0
    elif forecast_score >= 50:
        appreciation = 1.0
    elif forecast_score >= 40:
        appreciation = -1.0
    else:
        appreciation = -3.5

    confidence = round((forecast_score + deal_score + neighborhood_score) / 3)

    return round(appreciation, 1), confidence


def calculate_overall_score(deal_score, forecast_score, neighborhood_score):
    return round(
        deal_score * 0.4
        + forecast_score * 0.35
        + neighborhood_score * 0.25
    )


def generate_summary(status, gross_rent_yield, year_built, cash_flow):
    summary = ""
    year_built = _nestrova_construction_year_v2(year_built)

    if status == "UNDERVALUED":
        summary += "The analysis input price is below estimated market value. "
    elif status == "OVERPRICED":
        summary += "The analysis input price is above estimated market value. "
    else:
        summary += "The analysis input price is close to estimated market value. "

    if gross_rent_yield >= 5:
        summary += "The rental yield is attractive for investment purposes. "
    elif gross_rent_yield >= 3:
        summary += "The rental yield is moderate and may appeal to long-term investors. "
    else:
        summary += "The rental yield is relatively low compared to many investment properties. "

    if cash_flow >= 0:
        summary += "The estimated monthly cash flow is positive based on the assumptions provided. "
    else:
        summary += "The estimated monthly cash flow is negative based on the assumptions provided. "

    if year_built is None:
        summary += "Construction year is unavailable; building age and condition require verification."
    elif year_built >= 2015:
        summary += "The property is relatively new, which may reduce maintenance costs."
    elif year_built >= 2000:
        summary += "The property is not very old, but maintenance costs should still be reviewed."
    else:
        summary += "The property is older, so maintenance and repair risks should be reviewed carefully."

    return summary

def generate_home_report(
    status,
    discount_percent,
    monthly_cash_flow,
    gross_rent_yield,
    overall_score,
):
    if overall_score >= 80:
        recommendation = "BUY"
        label = "Strong Buy"
    elif overall_score >= 65:
        recommendation = "CONSIDER_BUYING"
        label = "Consider Buying"
    elif overall_score >= 45:
        recommendation = "NEGOTIATE"
        label = "Negotiate"
    else:
        recommendation = "PASS"
        label = "Pass"

    strengths = []

    if status == "UNDERVALUED":
        strengths.append("The analysis input price is below estimated market value.")

    if gross_rent_yield >= 4:
        strengths.append("The property has healthy rental potential.")

    if monthly_cash_flow >= 0:
        strengths.append("Estimated monthly ownership performs reasonably well.")

    risks = []

    if status == "OVERPRICED":
        risks.append("The analysis input price is above estimated market value.")

    if monthly_cash_flow < 0:
        risks.append("Estimated monthly ownership cost exceeds rental income.")

    if gross_rent_yield < 3:
        risks.append("Rental demand may be weaker than average.")

    if recommendation == "BUY":
        thesis = (
            "This home appears attractively priced with a healthy overall outlook."
        )

    elif recommendation == "CONSIDER_BUYING":
        thesis = (
            "This home looks like a solid purchase, but you should review financing and monthly costs."
        )

    elif recommendation == "NEGOTIATE":
        thesis = (
            "The property has potential, but negotiating a lower purchase price is recommended."
        )

    else:
        thesis = (
            "There are enough concerns that waiting for a better opportunity may be the safer choice."
        )

    return {
        "recommended_action": recommendation,
        "recommendation_label": label,
        "investment_thesis": thesis,
        "key_strengths": strengths,
        "key_risks": risks,
    }

def generate_negotiation_strategy(
    listing_price,
    fair_value,
    discount_percent,
    comparables=None,
):
    """
    Nestrova Negotiation AI.

    Uses the analysis input price, AI fair value,
    and ranked comparable prices to estimate an
    opening offer, target price, and walk-away price.
    """

    comparable_prices = []

    for comp in comparables or []:
        try:
            price = float(comp.get("price") or 0)

            if price > 0:
                comparable_prices.append(price)

        except (TypeError, ValueError):
            continue

    comparable_prices.sort()

    comparable_median = None

    if comparable_prices:
        midpoint = len(comparable_prices) // 2

        if len(comparable_prices) % 2 == 1:
            comparable_median = comparable_prices[
                midpoint
            ]
        else:
            comparable_median = (
                comparable_prices[midpoint - 1]
                + comparable_prices[midpoint]
            ) / 2

    best_match_price = None

    if comparables:
        try:
            best_match_price = float(
                comparables[0].get("price") or 0
            )

            if best_match_price <= 0:
                best_match_price = None

        except (TypeError, ValueError, IndexError):
            best_match_price = None

    reference_values = [
        float(fair_value),
    ]

    if comparable_median:
        reference_values.append(
            comparable_median
        )

    if best_match_price:
        reference_values.append(
            best_match_price
        )

    market_reference = sum(
        reference_values
    ) / len(reference_values)

    strategy_reasons = []

    if discount_percent >= 5:
        opening_offer = listing_price * 0.975
        target_price = min(
            listing_price * 0.99,
            market_reference,
        )

        walk_away_price = min(
            fair_value * 1.01,
            market_reference * 1.02,
        )

        strategy_reasons.append(
            "The analysis input price is below estimated market value."
        )
        strategy_reasons.append(
            "Use a modest opening discount to avoid losing a strong-value property."
        )

    elif discount_percent >= 0:
        opening_offer = listing_price * 0.955

        target_price = min(
            listing_price * 0.985,
            market_reference,
        )

        walk_away_price = min(
            fair_value,
            market_reference * 1.01,
        )

        strategy_reasons.append(
            "The analysis input price is close to estimated market value, leaving room for measured negotiation."
        )
        strategy_reasons.append(
            "Comparable pricing should be used to support incremental counteroffers."
        )

    else:
        opening_offer = min(
            listing_price * 0.94,
            fair_value * 0.96,
            market_reference * 0.96,
        )

        target_price = min(
            fair_value * 0.985,
            market_reference * 0.985,
            listing_price * 0.97,
        )

        walk_away_price = min(
            fair_value,
            market_reference,
        )

        strategy_reasons.append(
            "The analysis input price is above estimated market value."
        )
        strategy_reasons.append(
            "The offer should remain disciplined unless inspection or market evidence justifies a premium."
        )

    if comparable_median:
        if listing_price < comparable_median:
            strategy_reasons.append(
                "The analysis input price is below the median asking price of the strongest comparables."
            )
        elif listing_price > comparable_median:
            strategy_reasons.append(
                "The analysis input price is above the median asking price of the strongest comparables."
            )
        else:
            strategy_reasons.append(
                "The analysis input price is aligned with the comparable median asking price."
            )

    if best_match_price:
        if listing_price < best_match_price:
            strategy_reasons.append(
                "The best-match comparable asking price is above the analysis input price."
            )
        elif listing_price > best_match_price:
            strategy_reasons.append(
                "The best-match comparable asking price is below the analysis input price."
            )

    opening_offer = max(
        0,
        min(opening_offer, listing_price),
    )

    target_price = max(
        opening_offer,
        min(target_price, listing_price),
    )

    walk_away_price = max(
        target_price,
        walk_away_price,
    )

    estimated_savings = max(
        0,
        listing_price - target_price,
    )

    if walk_away_price < listing_price:
        walk_away_price = min(
            listing_price,
            max(
                walk_away_price,
                target_price,
            ),
        )

    strategy = " ".join(
        strategy_reasons[:3]
    )

    return {
        "suggested_offer": round(
            opening_offer
        ),
        "recommended_target": round(
            target_price
        ),
        "maximum_offer": round(
            walk_away_price
        ),
        "walk_away_price": round(
            walk_away_price
        ),
        "estimated_savings": round(
            estimated_savings
        ),
        "comparable_median": (
            round(comparable_median)
            if comparable_median
            else None
        ),
        "best_match_price": (
            round(best_match_price)
            if best_match_price
            else None
        ),
        "market_reference": round(
            market_reference
        ),
        "comparable_count": len(
            comparable_prices
        ),
        "strategy": strategy,
        "strategy_reasons": strategy_reasons,
    }


def _nestrova_price_evidence_v1(address, input_price, value_data, market_data):
    from datetime import datetime, timezone
    import math
    import re

    def positive(v):
        if type(v) not in (int, float):
            return None
        try:
            n = float(v)
            return round(n, 2) if math.isfinite(n) and n > 0 else None
        except (ValueError, OverflowError):
            return None

    def normalized(v):
        return re.sub(r"[^a-z0-9]+", " ", v.casefold()).strip() if isinstance(v, str) else ""

    def date_only(v):
        if not isinstance(v, str):
            return None
        try:
            d = datetime.fromisoformat(v.replace("Z", "+00:00")).date()
            return d.isoformat() if d <= datetime.now(timezone.utc).date() else None
        except ValueError:
            return None

    data = value_data if isinstance(value_data, dict) else {}
    subject = data.get("subjectProperty")
    subject = subject if isinstance(subject, dict) else {}

    resolved = subject.get("formattedAddress")

    matched = (
        bool(normalized(address))
        and normalized(address) == normalized(resolved)
    )

    price = positive(data.get("price")) if matched else None
    low = positive(data.get("priceRangeLow")) if matched else None
    high = positive(data.get("priceRangeHigh")) if matched else None

    if (
        price is None
        or low is None
        or high is None
        or not low <= price <= high
    ):
        low = high = None

    sale_price = positive(subject.get("lastSalePrice")) if matched else None
    sale_date = date_only(subject.get("lastSaleDate")) if matched else None

    status = market_data.get("cache_status") if isinstance(market_data, dict) else None

    return {
        "schema_version": 1,
        "currency": "USD",

        "identity": (
            "exact_normalized_address"
            if matched else "unverified"
        ),

        "analysis_input_price": positive(input_price),

        # Input price is not evidence of an active listing.
        "current_listing": None,

        "market_value": {
            "amount": price,
            "low": low,
            "high": high,
            "source": "RentCast AVM",
        },

        "last_recorded_sale": {
            "amount": sale_price,
            "date": sale_date,
            "source": "RentCast subjectProperty",
        } if sale_price and sale_date else None,

        "comparable_price_kind": "listing_asking_price",

        # Do not fabricate a provider observation timestamp.
        "source_as_of": None,

        "cache_status": (
            status if status in ("hit", "miss") else "unknown"
        ),

        "legacy_forecast_status": "heuristic_not_validated",
    }

def analyze_single_property_uncached(address, listing_price, down_payment_percent=25, interest_rate=6.5, loan_term_years=30):
    market_data = get_property_market_data(
        address,
    )

    value_data = (
        market_data.get("value_data") or {}
    )

    rent_data = (
        market_data.get("rent_data") or {}
    )

    comparables = build_ranked_comparables(
        value_data,
        limit=5,
    )

    fair_value = value_data.get("price")
    low_value = value_data.get("priceRangeLow")
    high_value = value_data.get("priceRangeHigh")

    subject_property = (
        value_data.get("subjectProperty") or {}
    )

    year_built = _nestrova_construction_year_v2(
        subject_property.get("yearBuilt"),
    )

    monthly_rent = rent_data.get("rent")

    if not fair_value or not monthly_rent:
        raise HTTPException(status_code=400, detail="Missing property value or rent data.")

    annual_rent = monthly_rent * 12

    monthly_mortgage, loan_amount, down_payment = calculate_monthly_mortgage(
        listing_price,
        down_payment_percent,
        interest_rate,
        loan_term_years,
    )

    monthly_property_tax = (listing_price * 0.0125) / 12
    monthly_insurance = (listing_price * 0.0035) / 12
    monthly_maintenance = (listing_price * 0.01) / 12

    monthly_cash_flow = monthly_rent - monthly_mortgage - monthly_property_tax - monthly_insurance - monthly_maintenance

    discount_percent = ((fair_value - listing_price) / fair_value) * 100
    gross_rent_yield = (annual_rent / listing_price) * 100

    if discount_percent >= 5:
        status = "UNDERVALUED"
    elif discount_percent <= -5:
        status = "OVERPRICED"
    else:
        status = "FAIR PRICE"

    deal_score, reasons = calculate_deal_score(
        discount_percent,
        gross_rent_yield,
        year_built,
        monthly_cash_flow,
    )

    forecast_score, forecast_outlook, forecast_reasons = calculate_forecast_score(
        discount_percent,
        gross_rent_yield,
        deal_score,
        monthly_cash_flow,
        year_built,
    )

    neighborhood_score, neighborhood_grade, neighborhood_reasons = calculate_neighborhood_score(
        gross_rent_yield,
        monthly_cash_flow,
        year_built,
        deal_score,
        forecast_score,
    )
    
    expected_appreciation, confidence_score = calculate_appreciation_forecast(
        forecast_score,
        deal_score,
        neighborhood_score,
    )

    overall_score = calculate_overall_score(
        deal_score,
        forecast_score,
        neighborhood_score,
    )
    
    summary = generate_summary(status, gross_rent_yield, year_built, monthly_cash_flow)

    home_report = generate_home_report(
    status,
    discount_percent,
    monthly_cash_flow,
    gross_rent_yield,
    overall_score,
    )

    negotiation = generate_negotiation_strategy(
        listing_price,
        fair_value,
        discount_percent,
        comparables=comparables,
    )

    return {
        "analysis_schema_version": 2,
        "price_evidence": _nestrova_price_evidence_v1(
            address, listing_price, value_data, market_data,
        ),
        "address": address,
        "listing_price": round(listing_price, 2),
        "fair_value": round(fair_value, 2),
        "fair_value_low": round(low_value or fair_value, 2),
        "fair_value_high": round(high_value or fair_value, 2),
        "property_type": subject_property.get("propertyType"),
        "bedrooms": subject_property.get("bedrooms"),
        "bathrooms": subject_property.get("bathrooms"),
        "square_footage": subject_property.get("squareFootage"),
        "year_built": year_built,
        "latitude": subject_property.get("latitude"),
        "longitude": subject_property.get("longitude"),
        "estimated_monthly_rent": round(monthly_rent, 2),
        "discount_percent": round(discount_percent, 2),
        "gross_rent_yield": round(gross_rent_yield, 2),
        "status": status,
        "deal_score": deal_score,
        "reasons": reasons,
        "summary": summary,
        "forecast_score": forecast_score,
        "forecast_outlook": forecast_outlook,
        "forecast_reasons": forecast_reasons,
        "neighborhood_score": neighborhood_score,
        "neighborhood_grade": neighborhood_grade,
        "neighborhood_reasons": neighborhood_reasons,
        "expected_appreciation": expected_appreciation,
        "confidence_score": confidence_score,
        "overall_score": overall_score,
        "down_payment": round(down_payment, 2),
        "loan_amount": round(loan_amount, 2),
        "monthly_mortgage": round(monthly_mortgage, 2),
        "monthly_property_tax": round(monthly_property_tax, 2),
        "monthly_insurance": round(monthly_insurance, 2),
        "monthly_maintenance": round(monthly_maintenance, 2),
        "estimated_monthly_cash_flow": round(monthly_cash_flow, 2),
        "comparables": comparables,
        "comparable_count": len(comparables),
        "cache_status": "miss",
        "home_report": home_report,
        "negotiation": negotiation,
    }


def analyze_single_property(address, listing_price, down_payment_percent=25, interest_rate=6.5, loan_term_years=30):
    cache_key = make_cache_key(
        address,
        listing_price,
        down_payment_percent,
        interest_rate,
        loan_term_years,
    )

    cached_result = get_cached_property(cache_key)
    if cached_result:
        return cached_result

    result = analyze_single_property_uncached(
        address,
        listing_price,
        down_payment_percent,
        interest_rate,
        loan_term_years,
    )
    save_cached_property(cache_key, address, listing_price, result)
    return result


def get_supabase_headers():
    if not SUPABASE_URL or not SUPABASE_SERVICE_ROLE_KEY:
        raise HTTPException(
            status_code=500,
            detail="Supabase environment variables are missing.",
        )

    return {
        "apikey": SUPABASE_SERVICE_ROLE_KEY,
        "Authorization": f"Bearer {SUPABASE_SERVICE_ROLE_KEY}",
        "Content-Type": "application/json",
    }


def get_active_alerts(limit=25):
    supabase_headers = get_supabase_headers()

    response = requests.get(
        f"{SUPABASE_URL}/rest/v1/deal_alerts",
        headers=supabase_headers,
        params={
            "select": "*",
            "is_active": "eq.true",
            "limit": limit,
            "order": "created_at.desc",
        },
        timeout=20,
    )

    if response.status_code >= 400:
        raise HTTPException(
            status_code=500,
            detail=f"Could not load alerts: {response.text}",
        )

    return response.json()


def send_deal_alert_email(alert, deals):
    if not RESEND_API_KEY:
        raise HTTPException(
            status_code=500,
            detail="RESEND_API_KEY is missing.",
        )

    email = alert.get("email")
    if not email:
        return {
            "sent": False,
            "reason": "Alert has no email address.",
        }

    city = alert.get("city", "")
    state = alert.get("state", "")
    best_deal = deals[0]

    subject = f"New high-score deal found in {city}, {state}"

    appreciation = best_deal.get("expected_appreciation", 0)
    appreciation_text = f"+{appreciation}%" if appreciation and appreciation > 0 else f"{appreciation}%"

    html = f"""
    <div style="font-family: Arial, sans-serif; max-width: 640px; margin: 0 auto; color: #111827;">
      <h1 style="font-size: 26px; margin-bottom: 8px;">New high-score deal found</h1>
      <p style="font-size: 16px; color: #4b5563;">
        Nestrova found a property that matches your alert for <strong>{city}, {state}</strong>.
      </p>

      <div style="border: 1px solid #e5e7eb; border-radius: 16px; padding: 20px; margin-top: 20px;">
        <p style="font-size: 13px; color: #6b7280; margin: 0 0 8px;">Top Match</p>
        <h2 style="font-size: 22px; margin: 0 0 12px;">{best_deal.get("address", "Unknown address")}</h2>

        <p style="font-size: 16px; margin: 6px 0;"><strong>Overall Score:</strong> {best_deal.get("overall_score", "N/A")}/100</p>
        <p style="font-size: 16px; margin: 6px 0;"><strong>Deal Score:</strong> {best_deal.get("deal_score", "N/A")}/100</p>
        <p style="font-size: 16px; margin: 6px 0;"><strong>Expected Appreciation:</strong> {appreciation_text}</p>
        <p style="font-size: 16px; margin: 6px 0;"><strong>Cash Flow:</strong> ${round(best_deal.get("estimated_monthly_cash_flow", 0)):,}/mo</p>
        <p style="font-size: 16px; margin: 6px 0;"><strong>Price:</strong> ${round(best_deal.get("listing_price", 0)):,}</p>
      </div>

      <p style="margin-top: 24px;">
        <a href="{NESTROVA_APP_URL}" style="display: inline-block; background: #111827; color: white; padding: 12px 18px; border-radius: 10px; text-decoration: none; font-weight: bold;">
          View on Nestrova
        </a>
      </p>

      <p style="font-size: 12px; color: #6b7280; margin-top: 28px;">
        This alert is for informational purposes only and is not financial advice.
      </p>
    </div>
    """

    response = requests.post(
        "https://api.resend.com/emails",
        headers={
            "Authorization": f"Bearer {RESEND_API_KEY}",
            "Content-Type": "application/json",
        },
        json={
            "from": ALERT_FROM_EMAIL,
            "to": [email],
            "subject": subject,
            "html": html,
        },
        timeout=20,
    )

    if response.status_code >= 400:
        return {
            "sent": False,
            "email": email,
            "reason": response.text,
        }

    return {
        "sent": True,
        "email": email,
        "resend_response": response.json(),
    }

def verify_internal_request(internal_key: str | None):
    if not NESTROVA_INTERNAL_API_KEY:
        return

    if internal_key != NESTROVA_INTERNAL_API_KEY:
        raise HTTPException(status_code=401, detail="Invalid internal API key.")


def get_month_key():
    now = datetime.now(timezone.utc)
    return f"{now.year}-{str(now.month).zfill(2)}"


DEVELOPER_USER_IDS = {
    "d975af77-a678-4e08-b227-c1477f31783d",
}

def get_usage_limit(action, is_pro, user_id=None):
    if user_id in DEVELOPER_USER_IDS:
        return 999999
    if action == "analyze":
        return PRO_ANALYZE_MONTHLY_LIMIT if is_pro else FREE_ANALYZE_MONTHLY_LIMIT

    if action == "find_deals":
        return PRO_FIND_DEALS_MONTHLY_LIMIT if is_pro else FREE_FIND_DEALS_MONTHLY_LIMIT

    return 0


def get_usage_counts(user_id):
    if not user_id:
        return {
            "analyze_count": 0,
            "find_deals_count": 0,
            "month_key": get_month_key(),
        }

    supabase_headers = get_supabase_headers()
    month_key = get_month_key()

    response = requests.get(
        f"{SUPABASE_URL}/rest/v1/usage_limits",
        headers=supabase_headers,
        params={
            "user_id": f"eq.{user_id}",
            "month_key": f"eq.{month_key}",
            "select": "*",
            "limit": "1",
        },
        timeout=10,
    )

    if response.status_code >= 400:
        raise HTTPException(
            status_code=500,
            detail=f"Could not load usage limits: {response.text}",
        )

    rows = response.json()
    if not rows:
        return {
            "analyze_count": 0,
            "find_deals_count": 0,
            "month_key": month_key,
        }

    row = rows[0]
    return {
        "analyze_count": int(row.get("analyze_count") or 0),
        "find_deals_count": int(row.get("find_deals_count") or 0),
        "month_key": month_key,
    }


def enforce_usage_limit(user_id, action, is_pro):
    # Backward-compatible safety:
    # If user_id is not provided, do not break old frontend/docs tests.
    # The frontend should send Clerk user.id next so this becomes fully enforced per user.
    if not user_id:
        return {
            "allowed": True,
            "tracked": False,
            "reason": "No user_id provided; usage tracking skipped.",
        }

    counts = get_usage_counts(user_id)
    limit = get_usage_limit(action, is_pro, user_id)

    current_count = (
        counts["analyze_count"]
        if action == "analyze"
        else counts["find_deals_count"]
    )

    if current_count >= limit:
        raise HTTPException(
            status_code=429,
            detail=(
                f"Monthly {action.replace('_', ' ')} limit reached. "
                f"Limit: {limit}. Upgrade to Pro to continue."
            ),
        )

    return {
        "allowed": True,
        "tracked": True,
        "month_key": counts["month_key"],
        "current_count": current_count,
        "limit": limit,
        "remaining_before_request": max(limit - current_count, 0),
    }


def increment_usage(user_id, action, is_pro):
    if not user_id:
        return None

    counts = get_usage_counts(user_id)
    month_key = counts["month_key"]

    next_analyze_count = counts["analyze_count"]
    next_find_deals_count = counts["find_deals_count"]

    if action == "analyze":
        next_analyze_count += 1
        limit = get_usage_limit("analyze", is_pro)
        current = next_analyze_count
    else:
        next_find_deals_count += 1
        limit = get_usage_limit("find_deals", is_pro)
        current = next_find_deals_count

    payload = {
        "user_id": user_id,
        "month_key": month_key,
        "analyze_count": next_analyze_count,
        "find_deals_count": next_find_deals_count,
        "updated_at": datetime.now(timezone.utc).isoformat(),
    }

    response = requests.post(
        f"{SUPABASE_URL}/rest/v1/usage_limits",
        headers={
            **get_supabase_headers(),
            "Prefer": "resolution=merge-duplicates,return=minimal",
        },
        params={
            "on_conflict": "user_id,month_key",
        },
        json=payload,
        timeout=10,
    )

    if response.status_code >= 400:
        raise HTTPException(
            status_code=500,
            detail=f"Could not update usage limits: {response.text}",
        )

    return {
        "month_key": month_key,
        "action": action,
        "count": current,
        "limit": limit,
        "remaining": max(limit - current, 0),
        "is_pro": is_pro,
    }


@app.get("/")
def root():
    return {"message": "Home Deal API is running"}


@app.post("/analyze")
def analyze_property(
    request: AnalyzeRequest,
    x_nestrova_internal_key: str | None = Header(default=None),
):
    verify_internal_request(x_nestrova_internal_key)
    address = request.address.strip()

    if not address:
        raise HTTPException(status_code=400, detail="Property address is required.")

    if request.listing_price <= 0:
        raise HTTPException(status_code=400, detail="Listing price must be greater than 0.")

    enforce_usage_limit(
        user_id=request.user_id,
        action="analyze",
        is_pro=request.is_pro,
    )

    result = analyze_single_property(
        address=address,
        listing_price=request.listing_price,
        down_payment_percent=request.down_payment_percent,
        interest_rate=request.interest_rate,
        loan_term_years=request.loan_term_years,
    )

    result = dict(result)
    result["usage"] = increment_usage(
        user_id=request.user_id,
        action="analyze",
        is_pro=request.is_pro,
    )

    return result


def _nestrova_listing_snapshot_v1(rows, now=None):
    from datetime import datetime, timezone, timedelta, date
    import math

    def key(v):
        return " ".join(v.casefold().split()) if isinstance(v, str) else ""

    def money(v):
        if type(v) not in (int, float):
            return None
        try:
            x = round(float(v), 2)
            return x if math.isfinite(x) and x > 0 else None
        except (ValueError, OverflowError):
            return None

    def stamp(v):
        if not isinstance(v, str):
            return None
        try:
            dt = datetime.fromisoformat(v.replace("Z", "+00:00"))
            return dt.astimezone(timezone.utc) if dt.tzinfo else None
        except (ValueError, OverflowError):
            return None

    now = now or datetime.now(timezone.utc)
    index = {}

    for row in rows if isinstance(rows, list) else []:
        if not isinstance(row, dict):
            continue

        k = key(row.get("formattedAddress"))

        if not k:
            continue

        # Do not choose arbitrarily between duplicate addresses.
        if k in index:
            index[k] = None
            continue

        index[k] = None

        price = money(row.get("price"))
        seen = stamp(row.get("lastSeenDate"))
        removed = stamp(row.get("removedDate"))
        pid = row.get("id")

        if (
            row.get("status") != "Active"
            or price is None
            or not isinstance(pid, str)
            or not pid.strip()
            or seen is None
            or not timedelta(0) <= now-seen <= timedelta(hours=48)
            or (
                row.get("removedDate")
                and (removed is None or removed >= seen)
            )
        ):
            continue

        history = []
        raw = row.get("history")

        if isinstance(raw, dict):
            for day, entry in raw.items():
                try:
                    d = date.fromisoformat(day)
                    if d.isoformat() != day or d > now.date():
                        continue
                except (TypeError, ValueError):
                    continue

                if (
                    not isinstance(entry, dict)
                    or entry.get("event") != "Sale Listing"
                ):
                    continue

                p = money(entry.get("price"))

                if p is not None:
                    history.append({
                        "listing_date": day,
                        "last_known_asking_price": p
                    })

        history.sort(
            key=lambda x: x["listing_date"],
            reverse=True
        )

        index[k] = {
            "amount": price,
            "currency": "USD",
            "source": "RentCast sale listings",
            "provider_property_id": pid,
            "status_at_observation": "Active",
            "last_seen_at": seen.isoformat(),
            "observed_at": now.isoformat(),
            "fresh_until": min(
                seen + timedelta(hours=48),
                now + timedelta(hours=24)
            ).isoformat(),
            "listing_history": history[:20]
        }

    return index

def _nestrova_search_price_evidence_v1(analysis, index):
    address = analysis.get("address")

    k = (
        " ".join(address.casefold().split())
        if isinstance(address, str) else ""
    )

    # Reuse V11B2 price contract.
    # Old cached analysis must not invent sale records.
    base = _nestrova_price_evidence_v1(
        address,
        analysis.get("listing_price"),
        {},
        {}
    )

    prior = analysis.get("price_evidence")

    if (
        isinstance(prior, dict)
        and prior.get("schema_version") == 1
        and prior.get("currency") == "USD"
        and prior.get("analysis_input_price")
            == base["analysis_input_price"]
    ):
        base.update({
            key: prior[key]
            for key in (
                "identity",
                "market_value",
                "last_recorded_sale",
                "source_as_of",
                "cache_status"
            )
            if key in prior
        })

    listing = index.get(k)

    base["current_listing"] = (
        listing
        if isinstance(listing, dict)
        and base["analysis_input_price"] is not None
        and listing.get("amount") == base["analysis_input_price"]
        else None
    )

    return base

def _nestrova_parse_address_v11(value):

    if (
        not isinstance(value, str)
        or len(value) > 300
        or re.search(r"[\x00-\x1f\x7f|]", value)
    ):
        return None

    value = " ".join(value.split())

    match = re.fullmatch(
        r"([0-9][^,]+(?:,\s*[^,]+)*),\s*([^,]+),\s*"
        r"([A-Za-z]{2})(?:\s*,\s*|\s+)([0-9]{5})",
        value
    )

    if not match:
        return None

    street_parts = [p.strip() for p in match[1].split(",")]
    street = ", ".join(street_parts)
    city = match[2].strip()
    state = match[3].upper()
    zipcode = match[4]

    states = set(
        "AL AK AZ AR CA CO CT DE FL GA HI ID IL IN IA KS KY LA "
        "ME MD MA MI MN MS MO MT NE NV NH NJ NM NY NC ND OH OK "
        "OR PA RI SC SD TN TX UT VT VA WA WV WI WY DC".split()
    )

    if (
        not all(street_parts)
        or not re.match(r"^[0-9]\S*\s+\S", street_parts[0])
        or not city or len(city) > 100
        or state not in states
    ):
        return None

    return {
        "value": f"{street}, {city}, {state} {zipcode}",
        "provider_value": f"{street}, {city}, {state}, {zipcode}",
        "city": city,
        "state": state,
        "zip": zipcode
    }


def _nestrova_browse_location_v11(request, area):

    zipcode = getattr(request, "zip_code", None)
    address = getattr(request, "property_address", None)

    if zipcode is None and address is None:
        return None

    if area is not None or (zipcode is not None and address is not None):
        raise HTTPException(
            status_code=400,
            detail="Choose only one listing search location."
        )

    if zipcode is not None:

        if not isinstance(zipcode, str) or not re.fullmatch(
            r"[0-9]{5}", zipcode
        ):
            raise HTTPException(
                status_code=400,
                detail="Enter a valid five-digit US ZIP code."
            )

        return {
            "scope": "zip",
            "value": zipcode,
            "params": {"zipCode": zipcode},
            "city": "ZIP code"
        }

    parsed = _nestrova_parse_address_v11(address)

    if parsed is None:
        raise HTTPException(
            status_code=400,
            detail="Enter a complete street, city, state and ZIP code."
        )

    return {
        "scope": "address",
        "value": parsed["value"],
        "params": {"address": parsed["provider_value"]},
        "city": "Property address",
        "parsed": parsed
    }


def _nestrova_location_matches_v11(row, location):

    if location["scope"] == "zip":
        return row.get("zipCode") == location["value"]

    expected = location["parsed"]

    actual = _nestrova_parse_address_v11(
        row.get("formattedAddress")
    )

    return bool(
        actual
        and actual["value"].casefold() == expected["value"].casefold()
        and row.get("zipCode") == expected["zip"]
        and row.get("state") == expected["state"]
        and str(row.get("city") or "").strip().casefold()
            == expected["city"].casefold()
    )


def _nestrova_listing_filters_v11(raw, max_price):

    if raw is None:
        return {}

    if not isinstance(raw, dict):
        raise HTTPException(status_code=400, detail="Invalid search filters.")

    ranges = {
        "min_price": (1, 9007199254740991, 1),
        "min_beds": (1, 100, 1),
        "min_baths": (0.5, 100, 0.5),
        "min_sqft": (1, 1000000, 1),
        "min_year": (1600, 2100, 1)
    }

    types = {
        "Single Family", "Condo", "Townhouse",
        "Manufactured", "Multi-Family", "Apartment", "Land"
    }

    result = {}

    for key, value in raw.items():

        if key == "property_type":

            if not isinstance(value, str) or value not in types:
                raise HTTPException(status_code=400, detail="Invalid property type.")

            result[key] = value
            continue

        if key not in ranges:
            raise HTTPException(status_code=400, detail="Unsupported search filter.")

        low, high, step = ranges[key]

        if (
            type(value) not in (int, float)
            or not low <= value <= high
            or value % step != 0
        ):
            raise HTTPException(status_code=400, detail="Invalid numeric search filter.")

        result[key] = int(value) if value == int(value) else value

    if max_price > 0 and result.get("min_price", 0) > max_price:
        raise HTTPException(status_code=400, detail="Minimum price exceeds maximum price.")

    return result


def _nestrova_filter_params_v11(filters, max_price, exact_address=False):

    result = {}

    if exact_address:

        # Preserve existing F3 exact-address provider behavior.
        # New attribute constraints are verified against returned data.
        if max_price > 0:
            result["price"] = f"*:{max_price}"

        return result

    minimum = filters.get("min_price")

    if minimum is not None or max_price > 0:
        result["price"] = (
            f"{minimum if minimum is not None else '*'}:"
            f"{max_price if max_price > 0 else '*'}"
        )

    mapping = {
        "min_beds": "bedrooms",
        "min_baths": "bathrooms",
        "min_sqft": "squareFootage",
        "min_year": "yearBuilt"
    }

    for key, provider_key in mapping.items():
        if key in filters:
            result[provider_key] = f"{filters[key]}:*"

    if "property_type" in filters:
        result["propertyType"] = filters["property_type"]

    return result


def _nestrova_matches_filters_v11(row, price, filters):

    if price < filters.get("min_price", 0):
        return False

    if (
        "property_type" in filters and
        row.get("propertyType") != filters["property_type"]
    ):
        return False

    mapping = {
        "min_beds": ("bedrooms", 100),
        "min_baths": ("bathrooms", 100),
        "min_sqft": ("squareFootage", 1000000),
        "min_year": ("yearBuilt", 2100)
    }

    for key, (field, maximum) in mapping.items():

        if key not in filters:
            continue

        value = row.get(field)

        if (
            type(value) not in (int, float)
            or not filters[key] <= value <= maximum
        ):
            return False

    return True


def _nestrova_browse_rows_v11(rows, index, city, state, max_price, area=None, location=None, filters=None):
    import math
    if not isinstance(rows, list):
        raise HTTPException(status_code=502, detail="Invalid listing response.")

    def number(v, lo, hi):
        return v if type(v) in (int, float) and lo <= v <= hi and math.isfinite(v) else None

    result = []
    used = set()

    for row in rows:
        if not isinstance(row, dict):
            continue

        address = row.get("formattedAddress")

        if not isinstance(address, str) or not address.strip() or len(address)>300:
            continue

        row_city = row.get("city")
        row_state = row.get("state")

        if area is None and location is None:
            if str(row_city or "").strip().casefold() != city.casefold() or row_state != state:
                continue

        elif not (
            isinstance(row_city, str)
            and 0 < len(row_city.strip()) <= 100
            and isinstance(row_state, str)
            and len(row_state)==2
            and row_state.isascii()
            and row_state.isalpha()
            and row_state.isupper()
        ):
            continue

        if location is not None and not _nestrova_location_matches_v11(row, location):
            continue

        item = index.get(" ".join(address.casefold().split()))

        if not isinstance(item, dict) or (max_price > 0 and item["amount"] > max_price):
            continue

        if filters and not _nestrova_matches_filters_v11(row, item["amount"], filters):
            continue

        pid = item["provider_property_id"]

        if pid in used:
            continue

        lat = number(row.get("latitude"), -90, 90)
        lng = number(row.get("longitude"), -180, 180)

        if lat is None or lng is None or (lat == 0 and lng == 0):
            lat = lng = None

        if area is not None:
            b = area["bounds"]

            if lat is None or lng is None or not (
                b["south"] <= lat <= b["north"]
                and b["west"] <= lng <= b["east"]
            ):
                continue

        used.add(pid)

        deal = {
            "address": address.strip(),
            "city": row_city.strip() if area is not None or location is not None else city,
            "state": row_state if area is not None or location is not None else state,
            "listing_price": item["amount"],
            "latitude": lat,
            "longitude": lng,
            "property_type": row.get("propertyType")[:80] if isinstance(row.get("propertyType"), str) else None,
            "bedrooms": number(row.get("bedrooms"), 0, 100),
            "bathrooms": number(row.get("bathrooms"), 0, 100),
            "square_footage": number(row.get("squareFootage"), 1, 1000000),
            "year_built": number(row.get("yearBuilt"), 1600, 2100),
            "analysis_status": "not_requested",
        }

        deal["price_evidence"] = _nestrova_search_price_evidence_v1(deal, index)
        result.append(deal)

    return result

def _nestrova_browse_cache_ok_v11(payload):
    from datetime import datetime, timezone
    try:
        rows = payload["deals"]
        now = datetime.now(timezone.utc)
        return payload.get("mode") == "browse" and bool(rows) and all(
            r.get("analysis_status") == "not_requested" and
            datetime.fromisoformat(r["price_evidence"]["current_listing"]["fresh_until"]) > now
            for r in rows
        )
    except (KeyError, TypeError, ValueError, AttributeError):
        return False

class PropertyRecordRequestV11(BaseModel):
    address: str
    property_id: str
    mode: str = "cached"
    user_id: str | None = None
    is_pro: bool = False


def _nestrova_record_number_v11(value, minimum=0.01, maximum=1e12):

    if type(value) not in (int, float):
        return None

    if not minimum <= value <= maximum:
        return None

    result = round(value, 2)

    return result if result >= minimum else None


def _nestrova_record_day_v11(value, today):

    from datetime import datetime

    if not isinstance(value, str):
        return None

    if not re.match(r"^\d{4}-\d{2}-\d{2}(?:$|T)", value):
        return None

    try:
        day = datetime.fromisoformat(
            value.replace("Z", "+00:00")
        ).date()

        return day.isoformat() if day <= today else None

    except (ValueError, OverflowError):
        return None


def _nestrova_record_identity_v11(row, pid, parsed):

    if not isinstance(row, dict) or row.get("id") != pid:
        return False

    actual = _nestrova_parse_address_v11(
        row.get("formattedAddress")
    )

    return bool(
        actual
        and actual["value"].casefold() == parsed["value"].casefold()
        and row.get("state") == parsed["state"]
        and row.get("zipCode") == parsed["zip"]
        and str(row.get("city") or "").strip().casefold()
            == parsed["city"].casefold()
    )


def _nestrova_record_projection_v11(row, pid, parsed, now):

    if not _nestrova_record_identity_v11(row, pid, parsed):
        raise HTTPException(
            status_code=502,
            detail="Property identity could not be verified."
        )

    today = now.date()
    sales = {}

    def add_sale(day, amount):

        if day is None or amount is None:
            return

        if day not in sales:
            sales[day] = amount

        elif sales[day] != amount:
            sales[day] = None

    raw_history = row.get("history")

    if isinstance(raw_history, dict):

        for day, entry in raw_history.items():

            if not isinstance(entry, dict):
                continue

            if entry.get("event") != "Sale":
                continue

            verified_day = _nestrova_record_day_v11(
                entry.get("date"), today
            )

            if verified_day != day:
                continue

            add_sale(
                verified_day,
                _nestrova_record_number_v11(entry.get("price"))
            )

    add_sale(
        _nestrova_record_day_v11(row.get("lastSaleDate"), today),
        _nestrova_record_number_v11(row.get("lastSalePrice"))
    )

    history = [
        {"date": day, "amount": amount}
        for day, amount in sorted(sales.items(), reverse=True)
        if amount is not None
    ][:20]

    taxes = []

    raw_taxes = row.get("propertyTaxes")

    if isinstance(raw_taxes, dict):

        for key, item in raw_taxes.items():

            if not isinstance(item, dict):
                continue

            year = item.get("year")

            if (
                type(year) is not int
                or str(year) != key
                or not 1900 <= year <= today.year
            ):
                continue

            amount = _nestrova_record_number_v11(
                item.get("total"), 0
            )

            if amount is not None:
                taxes.append({"year": year, "amount": amount})

    taxes.sort(key=lambda item: item["year"], reverse=True)

    hoa = row.get("hoa")
    hoa = hoa if isinstance(hoa, dict) else {}

    year = row.get("yearBuilt")

    year = year if (
        type(year) is int and 1600 <= year <= 2100
    ) else None

    # Explicit allowlist. Never retain raw owner records.
    return {
        "schema_version": 1,
        "kind": "record",
        "currency": "USD",
        "source": "RentCast property records",
        "property_id": pid,
        "address": parsed["value"],
        "fetched_at": now.isoformat(),
        "sale_history": history,
        "conflicting_sale_dates_omitted": any(
            amount is None for amount in sales.values()
        ),
        "facts": {
            "lot_sqft": _nestrova_record_number_v11(
                row.get("lotSize"), 1, 1e9
            ),
            "year_built": year,
            "hoa_monthly": _nestrova_record_number_v11(
                hoa.get("fee"), 0
            ),
            "annual_tax": taxes[0] if taxes else None,
        }
    }


def _nestrova_record_cache_key_v11(pid, parsed):

    import hashlib
    import json

    identity = json.dumps(
        [pid, parsed["value"].casefold()],
        ensure_ascii=False,
        separators=(",", ":")
    )

    return "nestrova_property_record_v1|" + hashlib.sha256(
        identity.encode("utf-8")
    ).hexdigest()


def _nestrova_record_cache_valid_v11(value, pid, parsed, now):

    from datetime import datetime, timedelta

    if not isinstance(value, dict):
        return False

    if (
        value.get("schema_version") != 1
        or value.get("kind") != "record"
        or value.get("currency") != "USD"
        or value.get("source") != "RentCast property records"
        or value.get("property_id") != pid
        or not isinstance(value.get("address"), str)
        or value["address"].casefold() != parsed["value"].casefold()
        or not isinstance(value.get("sale_history"), list)
        or len(value["sale_history"]) > 20
        or not isinstance(value.get("facts"), dict)
    ):
        return False

    try:
        fetched = datetime.fromisoformat(value["fetched_at"])

        if fetched.tzinfo is None:
            return False

        return timedelta(0) <= now-fetched <= timedelta(hours=24)

    except (KeyError, TypeError, ValueError, OverflowError):
        return False


@app.post("/property-records")
def property_records_v11(
    request: PropertyRecordRequestV11,
    x_nestrova_internal_key: str | None = Header(default=None),
):

    import os
    import hmac
    from datetime import datetime, timezone
    from urllib.parse import quote

    configured = os.environ.get("NESTROVA_INTERNAL_API_KEY", "")

    if not configured.strip():
        raise HTTPException(
            status_code=503,
            detail="Property records are not configured."
        )

    if (
        not x_nestrova_internal_key
        or not hmac.compare_digest(
            configured.encode(),
            x_nestrova_internal_key.encode()
        )
        or not request.user_id
    ):
        raise HTTPException(
            status_code=401,
            detail="Sign in required."
        )

    verify_internal_request(x_nestrova_internal_key)

    parsed = _nestrova_parse_address_v11(request.address)
    pid = request.property_id

    if (
        parsed is None
        or not isinstance(pid, str)
        or not 0 < len(pid) <= 400
        or pid != pid.strip()
        or pid in (".", "..")
        or re.search(r"[\x00-\x1f\x7f/\\%]", pid)
        or request.mode not in ("cached", "full")
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid property record request."
        )

    now = datetime.now(timezone.utc)

    cache_key = _nestrova_record_cache_key_v11(pid, parsed)

    market_key = make_property_data_cache_key(
        parsed["value"]
    )

    keys = [cache_key]

    if request.mode == "cached":
        keys.append(market_key)

    cached = get_cached_properties(keys)

    stored = cached.get(cache_key)

    if _nestrova_record_cache_valid_v11(stored, pid, parsed, now):

        fields = (
            "schema_version", "kind", "currency", "source",
            "property_id", "fetched_at", "sale_history",
            "conflicting_sale_dates_omitted", "facts"
        )

        return {
            **{key: stored.get(key) for key in fields},
            "address": parsed["value"],
            "cache_status": "hit",
            "usage_charged": False
        }

    if request.mode == "cached":

        market = cached.get(market_key)
        market = market if isinstance(market, dict) else {}

        data = market.get("value_data")
        data = data if isinstance(data, dict) else {}

        subject = data.get("subjectProperty")

        if _nestrova_record_identity_v11(subject, pid, parsed):

            evidence = _nestrova_price_evidence_v1(
                parsed["value"], 0, data, market
            )

            sale = evidence.get("last_recorded_sale")

            if isinstance(sale, dict):

                return {
                    "kind": "cached_sale",
                    "currency": "USD",
                    "source": "RentCast subjectProperty (cached AVM)",
                    "property_id": pid,
                    "address": parsed["value"],
                    "sale_history": [{
                        "date": sale["date"],
                        "amount": sale["amount"]
                    }],
                    "facts": {},
                    "fetched_at": None,
                    "cache_status": "hit",
                    "usage_charged": False
                }

        return {
            "kind": "missing",
            "reason": "cache_miss",
            "currency": "USD",
            "property_id": pid,
            "address": parsed["value"],
            "sale_history": [],
            "facts": {},
            "usage_charged": False
        }

    # Retain existing per-user search allowance policy.
    # No paid provider call before quota verification.
    enforce_usage_limit(
        user_id=request.user_id,
        action="find_deals",
        is_pro=request.is_pro
    )

    url = (
        "https://api.rentcast.io/v1/properties/"
        + quote(pid, safe="")
    )

    try:
        response = requests.get(
            url,
            headers=headers,
            timeout=20,
            allow_redirects=False
        )

    except Exception:
        raise HTTPException(
            status_code=502,
            detail="Property record provider is unavailable."
        )

    if response.status_code == 404:

        return {
            "kind": "missing",
            "reason": "not_found",
            "currency": "USD",
            "property_id": pid,
            "address": parsed["value"],
            "sale_history": [],
            "facts": {},
            "usage_charged": False
        }

    if response.status_code != 200:
        raise HTTPException(
            status_code=502,
            detail="Property record provider is unavailable."
        )

    try:
        row = response.json()

    except Exception:
        raise HTTPException(
            status_code=502,
            detail="Invalid property record response."
        )

    result = _nestrova_record_projection_v11(
        row, pid, parsed, datetime.now(timezone.utc)
    )

    # Count one user search only after verifying the property and its data.
    # An explicitly reported zero tax or HOA fee is a valid observation.
    facts = result["facts"]
    has_records = bool(result["sale_history"]) or any(
        facts.get(field) is not None
        for field in ("annual_tax", "hoa_monthly", "lot_sqft", "year_built")
    )
    if has_records:
        increment_usage(
            user_id=request.user_id,
            action="find_deals",
            is_pro=request.is_pro
        )

    # Store only the allowlisted projection, not the raw response.
    save_cached_property(
        cache_key,
        parsed["value"],
        0,
        result
    )

    return {
        **result,
        "cache_status": "miss",
        "usage_charged": has_records
    }


@app.post("/internal/sale-refresh")
def sale_refresh_v12w(
    request: dict,
    x_nestrova_internal_key: str | None = Header(default=None),
):
    from sale_refresh_v12w import RefreshError, authorize, collect, rpc_client

    try:
        authorize(os.getenv("NESTROVA_INTERNAL_API_KEY"), x_nestrova_internal_key)
        if set(request) != {"mode"} or request.get("mode") not in ("run", "status"):
            raise RefreshError("invalid_request", 400)
        mode = request["mode"]
        if mode == "run" and (not API_KEY or not API_KEY.strip()):
            raise RefreshError("provider_not_configured", 503)
        rpc = rpc_client(requests.post, SUPABASE_URL, SUPABASE_SERVICE_ROLE_KEY)

        def fetch_record(address):
            return requests.get(
                "https://api.rentcast.io/v1/properties",
                params={"address": address},
                headers={"X-Api-Key": API_KEY, "Accept": "application/json"},
                timeout=(5, 20),
                allow_redirects=False,
            )

        return collect(
            mode, rpc=rpc, fetch_record=fetch_record,
            parse_address=_nestrova_parse_address_v11,
            project_record=_nestrova_record_projection_v11,
            cache_key=_nestrova_record_cache_key_v11,
            now=lambda: datetime.now(timezone.utc),
        )
    except RefreshError as error:
        raise HTTPException(status_code=error.status, detail="Sale refresh " + error.code + ".") from None
    except Exception:
        raise HTTPException(status_code=502, detail="Sale refresh could not be confirmed.") from None


@app.post("/find-deals")
def find_deals(
    request: FindDealsRequest,
    x_nestrova_internal_key: str | None = Header(default=None),
):
    return _nestrova_find_deals_v11(request, x_nestrova_internal_key, False)

@app.post("/find-deals/browse")
def browse_listings_v11(
    request: FindDealsRequest,
    x_nestrova_internal_key: str | None = Header(default=None),
):
    import os, hmac

    configured = os.environ.get("NESTROVA_INTERNAL_API_KEY", "")

    if not configured.strip():
        raise HTTPException(status_code=503, detail="Listing search is not configured.")

    if not x_nestrova_internal_key or not hmac.compare_digest(configured.encode(), x_nestrova_internal_key.encode()):
        raise HTTPException(status_code=401, detail="Unauthorized listing search.")

    if not request.user_id:
        raise HTTPException(status_code=401, detail="Sign in required.")

    return _nestrova_find_deals_v11(request, x_nestrova_internal_key, True)

@app.post("/find-deals/browse-area")
def browse_area_v11(
    request: BrowseAreaRequest,
    x_nestrova_internal_key: str | None = Header(default=None),
):
    return browse_listings_v11(request, x_nestrova_internal_key)



from pydantic import StrictInt, StrictStr


class GuestBrowsePreviewRequestV16(BaseModel):
    city: StrictStr
    state: StrictStr
    max_price: StrictInt
    zip_code: StrictStr | None = None
    guest_key: StrictStr

    class Config:
        extra = "forbid"


@app.post("/find-deals/guest-preview")
def guest_browse_preview_v16(
    request: GuestBrowsePreviewRequestV16,
    x_nestrova_internal_key: str | None = Header(default=None),
):
    import os
    import re
    import hmac
    from urllib.parse import urlparse

    configured = os.environ.get("NESTROVA_INTERNAL_API_KEY", "")

    if not configured.strip():
        raise HTTPException(
            status_code=503,
            detail="Listing search is not configured."
        )

    if (
        not x_nestrova_internal_key
        or not hmac.compare_digest(
            configured.encode(),
            x_nestrova_internal_key.encode()
        )
    ):
        raise HTTPException(
            status_code=401,
            detail="Unauthorized listing search."
        )

    # Disabled unless explicitly enabled.
    try:
        month_cap = int(
            os.environ.get(
                "NESTROVA_GUEST_BROWSE_MONTHLY_CAP", "0"
            )
        )
    except (ValueError, TypeError):
        month_cap = 0

    if (
        os.environ.get("NESTROVA_GUEST_BROWSE_ENABLED") != "1"
        or not 1 <= month_cap <= 20
    ):
        raise HTTPException(
            status_code=401,
            detail="Guest preview is unavailable. Sign in free to search."
        )

    if not re.fullmatch(r"[0-9a-f]{64}", request.guest_key):
        raise HTTPException(
            status_code=400,
            detail="Invalid guest preview identity."
        )

    city = request.city.strip().title()
    state = request.state.strip().upper()
    max_price = request.max_price

    location = _nestrova_browse_location_v11(request, None)

    if location is not None:
        city, state = location["city"], "US"

    if (
        not city
        or len(city) > 100
        or not re.fullmatch(r"[A-Z]{2}", state)
        or type(max_price) is not int
        or not 0 <= max_price <= 9007199254740991
    ):
        raise HTTPException(
            status_code=400,
            detail="Invalid listing search criteria."
        )

    # Guest quota is enforced at the backend, directly
    # before the listing provider can be contacted.
    shared_preview = read_preview_v17(
        city, state, max_price, location,
        _nestrova_browse_cache_ok_v11
    )

    if shared_preview is not None:
        return shared_preview

    db_url = (
        os.environ.get("SUPABASE_URL")
        or os.environ.get("NEXT_PUBLIC_SUPABASE_URL")
        or ""
    ).rstrip("/")

    db_key = (
        os.environ.get(
            "NESTROVA_GUEST_BROWSE_SUPABASE_SERVICE_ROLE_KEY"
        )
        or os.environ.get("SUPABASE_SERVICE_ROLE_KEY")
        or os.environ.get("SUPABASE_SERVICE_KEY")
        or ""
    )

    parsed = urlparse(db_url)

    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or not db_key.strip()
    ):
        raise HTTPException(
            status_code=503,
            detail="Guest preview is temporarily unavailable."
        )

    try:
        reservation = requests.post(
            db_url
            + "/rest/v1/rpc/reserve_nestrova_guest_browse_v16",
            headers={
                "apikey": db_key,
                "Authorization": "Bearer " + db_key,
                "Content-Type": "application/json"
            },
            json={
                "p_guest_key": request.guest_key,
                "p_month_cap": month_cap
            },
            timeout=8,
            allow_redirects=False
        )

        if reservation.status_code != 200:
            raise ValueError("quota unavailable")

        allowed = reservation.json()

        if type(allowed) is not bool:
            raise ValueError("invalid quota response")

    except Exception:
        raise HTTPException(
            status_code=503,
            detail="Guest preview is temporarily unavailable."
        )

    if not allowed:
        raise HTTPException(
            status_code=429,
            detail="Preview allowance reached. Sign in free to continue."
        )

    # One reserved attempt = at most one provider request.
    # No retry, member cache, usage mutation or analysis.
    try:
        provider = guest_get_v17(
            "https://api.rentcast.io/v1/listings/sale",
            headers=headers,
            params={
                **(
                    location["params"]
                    if location is not None
                    else {"city": city, "state": state}
                ),
                "status": "Active",
                "limit": 10,
                "offset": 0,
                **_nestrova_filter_params_v11(
                    {}, max_price, False
                ),
            },
            timeout=20,
            allow_redirects=False
        )

        if provider.status_code != 200:
            raise ValueError("provider unavailable")

        listings = provider.json()

        if not isinstance(listings, list) or len(listings) > 10:
            raise ValueError("invalid provider response")

        index = _nestrova_listing_snapshot_v1(listings)

        rows = _nestrova_browse_rows_v11(
            listings,
            index,
            city,
            state,
            max_price,
            None,
            location,
            {}
        )[:10]

    except Exception:
        raise HTTPException(
            status_code=502,
            detail="Listing provider unavailable."
        )

    full = len(listings) == 10

    payload = {
        "guest_preview": True,
        "mode": "browse",
        "search_scope": (
            location["scope"] if location else "city"
        ),
        **(
            {"location_value": location["value"]}
            if location else {}
        ),
        "map_bounds": None,
        "city": city,
        "state": state,
        "max_price": max_price,
        "plan": "free",
        "result_limit": 10,
        "search_limit": 10,
        "max_new_analyses": 0,
        "new_analysis_count": 0,
        "total_analyzed": 0,
        "deals": rows,
        "provider_count": len(listings),
        "returned_count": len(rows),
        "search_cache_status": "miss",
        "usage_charged": False,
        "pagination": {
            "offset": 0,
            "page_size": 10,
            "provider_count": len(listings),
            "next_offset": 10 if full else None,
            "end_reason": None if full else "provider_end"
        }
    }

    publish_preview_v17(
        city, state, max_price, location,
        payload, _nestrova_browse_cache_ok_v11
    )

    return payload


@app.post("/find-deals/browse-page")
def browse_page_v11(
    request: BrowsePageRequest,
    x_nestrova_internal_key: str | None = Header(default=None),
):
    return browse_listings_v11(request, x_nestrova_internal_key)


def _nestrova_find_deals_v11(request, x_nestrova_internal_key, browse):
    request_started_at = time.perf_counter()

    verify_internal_request(x_nestrova_internal_key)

    city = request.city.strip().title()
    state = request.state.strip().upper()
    max_price = request.max_price
    area = None

    if browse and getattr(request, "map_bounds", None) is not None:
        area = _nestrova_area_v11(request.map_bounds)
        city, state = "Map area", "US"

    location = _nestrova_browse_location_v11(request, area) if browse else None
    filters = _nestrova_listing_filters_v11(
        getattr(request, "listing_filters", None), max_price
    ) if browse else {}

    if location is not None:
        city, state = location["city"], "US"

    plan = (
        "pro"
        if request.is_pro
        else "free"
    )

    search_key = make_find_deals_cache_key(
        city,
        state,
        max_price,
        plan,
    )

    if not browse:
        search_key += "|analysis_v2"

    if browse:
        if not city or len(city)>100 or len(state)!=2 or not state.isascii() or not state.isalpha() or max_price<0:
            raise HTTPException(status_code=400, detail="Invalid listing search criteria.")

        search_key += "|browse_v11"

        if area is not None:
            search_key += "|viewport_v1|" + "|".join(
                f"{area['bounds'][k]:.6f}"
                for k in ("south", "west", "north", "east")
            )

    if location is not None:
        import hashlib

        location_digest = hashlib.sha256(
            location["value"].casefold().encode("utf-8")
        ).hexdigest()

        search_key += f"|location_v1|{location['scope']}|{location_digest}"

    if filters:
        import hashlib, json
        canonical = json.dumps(filters, sort_keys=True, separators=(",", ":"))
        search_key += "|filters_v1|" + hashlib.sha256(
            canonical.encode("utf-8")
        ).hexdigest()

    offset = getattr(request, "page_offset", None) if browse else None
    page_size = 25 if request.is_pro else 10

    if offset is not None:
        expected = getattr(request, "expected_page_size", None)
        if (type(offset) is not int or offset < 0 or offset > 3*page_size
            or offset % page_size or (offset > 0 and expected != page_size)
            or (expected is not None and expected != page_size)):
            raise HTTPException(status_code=400, detail="Invalid page or plan changed. Start a new search.")
        search_key += f"|page_v1|{page_size}|{offset}"

    cached_search = get_cached_find_deals(
        request.user_id,
        search_key,
    )

    if cached_search and (not browse or _nestrova_browse_cache_ok_v11(cached_search)):
        page = cached_search.get("pagination")
        page_ok = offset is None or (
            isinstance(page, dict) and page.get("offset") == offset
            and page.get("page_size") == page_size
        )
        location_ok = location is None or (
            cached_search.get("search_scope") == location["scope"]
            and isinstance(cached_search.get("location_value"), str)
            and cached_search["location_value"].casefold()
                == location["value"].casefold()
        )

        filters_ok = not filters or cached_search.get("listing_filters") == filters

        if filters_ok and location_ok and page_ok and (area is None or (
            cached_search.get("search_scope") == "viewport"
            and cached_search.get("map_bounds") == area["bounds"]
        )):
            if location is not None:
                if browse and area is None and not filters:
                    publish_preview_v17(
                        city, state, max_price, location,
                        cached_search, _nestrova_browse_cache_ok_v11
                    )
                return {**cached_search, "location_value": location["value"]}
            if browse and area is None and not filters:
                publish_preview_v17(
                    city, state, max_price, location,
                    cached_search, _nestrova_browse_cache_ok_v11
                )
            return cached_search

    enforce_usage_limit(
        user_id=request.user_id,
        action="find_deals",
        is_pro=request.is_pro,
    )

    if request.is_pro:
        # Cost protection: Pro can see more results, but we still limit expensive full analyses.
        result_limit = min(request.limit, 10)
        search_limit = 25
        max_new_analyses = 4
        plan = "pro"
    else:
        # Cost protection: Free users only trigger a small number of RentCast full analyses.
        result_limit = 3
        search_limit = 10
        max_new_analyses = 2
        plan = "free"

    rentcast_started_at = time.perf_counter()

    listings_response = requests.get(
        "https://api.rentcast.io/v1/listings/sale",
        headers=headers,
        params={
            **(
                area["params"] if area is not None
                else location["params"] if location is not None
                else {"city": city, "state": state}
            ),
            "status": "Active",
            "limit": search_limit,
            **({"offset": offset} if offset is not None else {}),
            **(_nestrova_filter_params_v11(
                filters, max_price,
                location is not None and location["scope"] == "address"
            ) if browse else {}),
        },
        timeout=20,
        **({"allow_redirects": False} if browse else {}),
    )

    if listings_response.status_code != 200:
        if browse:
            raise HTTPException(status_code=502, detail="Listing provider unavailable.")
        raise HTTPException(status_code=400, detail="Could not retrieve sale listings.")

    listings = listings_response.json()

    if browse and (
        not isinstance(listings, list)
        or len(listings) > search_limit
    ):
        raise HTTPException(status_code=502, detail="Invalid listing provider response.")

    _nestrova_sale_listing_index_v1 = _nestrova_listing_snapshot_v1(listings)


    rentcast_ms = round(
        (time.perf_counter() - rentcast_started_at) * 1000,
        2,
    )
    print(
        "[FIND_DEALS_RENTCAST]",
        {
            "city": city,
            "state": state,
            "max_price": max_price,
            "status": listings_response.status_code,
            "listing_count": len(listings),
            "rentcast_ms": rentcast_ms,
        },
        flush=True,
    )

    if browse:
        rows = _nestrova_browse_rows_v11(
            listings, _nestrova_sale_listing_index_v1,
            city, state, max_price, area, location, filters
        )[:search_limit]

        usage = increment_usage(
            user_id=request.user_id,
            action="find_deals",
            is_pro=request.is_pro
        )

        payload = {
            "mode": "browse",
            **({"listing_filters": filters} if filters else {}),
            "search_scope": (
                "viewport" if area is not None
                else location["scope"] if location is not None
                else "city"
            ),
            **({"location_value": location["value"]} if location is not None else {}),
            "map_bounds": area["bounds"] if area is not None else None,
            "city": city,
            "state": state,
            "max_price": max_price,
            "plan": plan,
            "result_limit": search_limit,
            "search_limit": search_limit,
            "max_new_analyses": 0,
            "new_analysis_count": 0,
            "total_analyzed": 0,
            "deals": rows,
            "provider_count": len(listings),
            "returned_count": len(rows),
            "usage": usage,
            "search_cache_status": "miss",
            "usage_charged": True,
        }

        if offset is not None:
            full = len(listings) == page_size
            capped = full and offset >= 3*page_size
            payload["pagination"] = {
                "offset": offset,
                "page_size": page_size,
                "provider_count": len(listings),
                "next_offset": offset + page_size if full and not capped else None,
                "end_reason": "page_cap" if capped else None if full else "provider_end",
            }

        save_cached_find_deals(
            request.user_id, search_key,
            city, state, max_price, plan, payload
        )

        if browse and area is None and not filters:
            publish_preview_v17(
                city, state, max_price, location,
                payload, _nestrova_browse_cache_ok_v11
            )
        return payload

    eligible_listings = []

    for listing in listings:
        score = rank_listing_candidate(
            listing,
            max_price,
        )

        if score <= -1000:
            continue

        eligible_listings.append(
            {
                "listing": listing,
                "pre_filter_score": score,
            }
        )

    eligible_listings.sort(
        key=lambda item: item["pre_filter_score"],
        reverse=True,
    )

    listings = [
        item["listing"]
        for item in eligible_listings
    ]

    print(
        "[FIND_DEALS_ELIGIBLE]",
        {
            "eligible_count": len(listings),
        },
        flush=True,
    )

    deals = []
    new_analysis_count = 0
    cache_hit_count = 0
    analysis_candidates = []

    cache_prep_started_at = time.perf_counter()

    def build_deal_payload(analysis):
        return {
            "price_evidence": _nestrova_search_price_evidence_v1(
                analysis, _nestrova_sale_listing_index_v1,
            ),
            "address": analysis["address"],
            "listing_price": analysis["listing_price"],
            "property_type": analysis.get("property_type"),
            "bedrooms": analysis.get("bedrooms"),
            "bathrooms": analysis.get("bathrooms"),
            "square_footage": analysis.get("square_footage"),
            "year_built": analysis.get("year_built"),
            "fair_value": analysis["fair_value"],
            "estimated_monthly_rent": analysis["estimated_monthly_rent"],
            "discount_percent": analysis["discount_percent"],
            "gross_rent_yield": analysis["gross_rent_yield"],
            "deal_score": analysis["deal_score"],
            "forecast_score": analysis["forecast_score"],
            "forecast_outlook": analysis["forecast_outlook"],
            "neighborhood_score": analysis["neighborhood_score"],
            "neighborhood_grade": analysis["neighborhood_grade"],
            "expected_appreciation": analysis["expected_appreciation"],
            "confidence_score": analysis["confidence_score"],
            "overall_score": analysis["overall_score"],
            "status": analysis["status"],
            "estimated_monthly_cash_flow":
                analysis["estimated_monthly_cash_flow"],
            "cache_status":
                analysis.get("cache_status", "unknown"),
        }

    cache_lookup_candidates = []

    for listing in listings:
        try:
            address_parts = [
                listing.get("addressLine1"),
                listing.get("addressLine2"),
            ]
            street_address = ", ".join(
                str(part).strip()
                for part in address_parts
                if part and str(part).strip()
            )

            city_value = str(listing.get("city") or "").strip()
            state_value = str(listing.get("state") or "").strip()
            zip_value = str(listing.get("zipCode") or "").strip()

            city_state_zip = ", ".join(
                part
                for part in [
                    city_value,
                    " ".join(
                        part
                        for part in [state_value, zip_value]
                        if part
                    ),
                ]
                if part
            )

            address = ", ".join(
                part
                for part in [street_address, city_state_zip]
                if part
            ) or listing.get("formattedAddress")
            listing_price = listing.get("price")

            if not address or not listing_price:
                continue

            if listing_price > max_price:
                continue

            cache_lookup_candidates.append(
                {
                    "address": address,
                    "listing_price": listing_price,
                    "cache_key": make_cache_key(
                        address,
                        listing_price,
                    ),
                }
            )

        except Exception as error:
            print(
                "[FIND_DEALS_ANALYSIS_FAILED]",
                {
                    "address":
                        listing.get("formattedAddress"),
                    "price":
                        listing.get("price"),
                    "error_type":
                        type(error).__name__,
                    "error":
                        str(error),
                },
                flush=True,
            )

    batch_cache_started_at = time.perf_counter()

    cached_properties = get_cached_properties(
        [
            item["cache_key"]
            for item in cache_lookup_candidates
        ]
    )

    batch_cache_ms = round(
        (
            time.perf_counter()
            - batch_cache_started_at
        ) * 1000,
        2,
    )

    print(
        "[FIND_DEALS_BATCH_CACHE]",
        {
            "candidate_count":
                len(cache_lookup_candidates),
            "cache_hit_count":
                len(cached_properties),
            "batch_cache_ms":
                batch_cache_ms,
        },
        flush=True,
    )

    for item in cache_lookup_candidates:
        analysis = cached_properties.get(
            item["cache_key"]
        )

        if analysis:
            cache_hit_count += 1

            print(
                "[FIND_DEALS_PROPERTY_CACHE_HIT]",
                {
                    "address": item["address"],
                    "cache_lookup_ms":
                        batch_cache_ms,
                },
                flush=True,
            )

            deals.append(
                build_deal_payload(analysis)
            )

            continue

        if (
            len(analysis_candidates)
            >= max_new_analyses
        ):
            continue

        analysis_candidates.append(
            {
                "address": item["address"],
                "listing_price":
                    item["listing_price"],
                "cache_key":
                    item["cache_key"],
                "cache_lookup_ms":
                    batch_cache_ms,
            }
        )
    cache_prep_ms = round(
        (
            time.perf_counter()
            - cache_prep_started_at
        ) * 1000,
        2,
    )

    print(
        "[FIND_DEALS_CACHE_PREP]",
        {
            "listing_count": len(listings),
            "analysis_candidate_count":
                len(analysis_candidates),
            "cache_hit_count": cache_hit_count,
            "cache_prep_ms": cache_prep_ms,
        },
        flush=True,
    )

    def analyze_find_deals_candidate(candidate):
        address = candidate["address"]

        try:
            analysis_started_at = (
                time.perf_counter()
            )

            analysis = (
                analyze_single_property_uncached(
                    address,
                    candidate["listing_price"],
                )
            )

            analysis_ms = round(
                (
                    time.perf_counter()
                    - analysis_started_at
                ) * 1000,
                2,
            )

            save_cached_property(
                candidate["cache_key"],
                address,
                candidate["listing_price"],
                analysis,
            )

            return {
                "ok": True,
                "analysis": analysis,
                "analysis_ms": analysis_ms,
                "cache_lookup_ms":
                    candidate["cache_lookup_ms"],
                "address": address,
            }

        except Exception as error:
            return {
                "ok": False,
                "address": address,
                "price":
                    candidate["listing_price"],
                "error_type":
                    type(error).__name__,
                "error": str(error),
            }

    parallel_started_at = time.perf_counter()

    if analysis_candidates:
        with ThreadPoolExecutor(
            max_workers=2
        ) as executor:
            analysis_results = list(
                executor.map(
                    analyze_find_deals_candidate,
                    analysis_candidates,
                )
            )

        for item in analysis_results:
            if not item["ok"]:
                print(
                    "[FIND_DEALS_ANALYSIS_FAILED]",
                    {
                        "address": item["address"],
                        "price": item["price"],
                        "error_type":
                            item["error_type"],
                        "error": item["error"],
                    },
                    flush=True,
                )

                continue

            print(
                "[FIND_DEALS_PROPERTY_ANALYSIS]",
                {
                    "address": item["address"],
                    "analysis_ms":
                        item["analysis_ms"],
                    "cache_lookup_ms":
                        item["cache_lookup_ms"],
                },
                flush=True,
            )

            deals.append(
                build_deal_payload(
                    item["analysis"]
                )
            )

            new_analysis_count += 1

    parallel_ms = round(
        (
            time.perf_counter()
            - parallel_started_at
        ) * 1000,
        2,
    )

    print(
        "[FIND_DEALS_PARALLEL]",
        {
            "candidate_count":
                len(analysis_candidates),
            "new_analysis_count":
                new_analysis_count,
            "parallel_ms": parallel_ms,
        },
        flush=True,
    )

    total_ms = round(
        (time.perf_counter() - request_started_at) * 1000,
        2,
    )

    print(
        "[FIND_DEALS_SUMMARY]",
        {
            "eligible_count": len(listings),
            "successful_deals": len(deals),
            "new_analysis_count": new_analysis_count,
            "cache_hit_count": cache_hit_count,
            "total_ms": total_ms,
        },
        flush=True,
    )

    deals = sorted(deals, key=lambda item: item["overall_score"], reverse=True)

    usage = increment_usage(
        user_id=request.user_id,
        action="find_deals",
        is_pro=request.is_pro,
    )

    response_payload = {
        "city": city,
        "state": state,
        "max_price": max_price,
        "plan": plan,
        "result_limit": result_limit,
        "search_limit": search_limit,
        "max_new_analyses": max_new_analyses,
        "new_analysis_count": new_analysis_count,
        "cache_hit_count": cache_hit_count,
        "total_analyzed": len(deals),
        "usage": usage,
        "deals": deals[:result_limit],
        "search_cache_status": "miss",
        "usage_charged": True,
    }

    save_cached_find_deals(
        request.user_id,
        search_key,
        city,
        state,
        max_price,
        plan,
        response_payload,
    )

    return response_payload


@app.post("/run-alerts")
def run_alerts(request: RunAlertsRequest):
    alerts = get_active_alerts(limit=request.max_alerts)

    results = []

    for alert in alerts:
        try:
            city = str(alert.get("city", "")).strip()
            state = str(alert.get("state", "")).strip().upper()
            max_price = int(alert.get("max_price") or 0)
            min_score = int(alert.get("min_score") or 0)

            if not city or not state or max_price <= 0:
                results.append({
                    "alert_id": alert.get("id"),
                    "sent": False,
                    "reason": "Invalid alert data.",
                })
                continue

            # Cost protection: scheduled alerts use the smaller analysis limit.
            # Upgrade this to is_pro=True only after paid plans are active.
            search_request = FindDealsRequest(
                city=city,
                state=state,
                max_price=max_price,
                limit=3,
                is_pro=False,
            )

            search_result = find_deals(search_request)
            matching_deals = [
                deal for deal in search_result["deals"]
                if int(deal.get("overall_score", 0)) >= min_score
            ]

            if not matching_deals:
                results.append({
                    "alert_id": alert.get("id"),
                    "city": city,
                    "state": state,
                    "sent": False,
                    "reason": "No matching deals found.",
                })
                continue

            email_result = send_deal_alert_email(alert, matching_deals)

            results.append({
                "alert_id": alert.get("id"),
                "city": city,
                "state": state,
                "matches": len(matching_deals),
                **email_result,
            })

        except Exception as error:
            results.append({
                "alert_id": alert.get("id"),
                "sent": False,
                "reason": str(error),
            })

    return {
        "alerts_checked": len(alerts),
        "emails_sent": len([item for item in results if item.get("sent")]),
        "results": results,
    }

# NESTROVA_V10B13_WARM_TIMING
from functools import wraps as _nv13_wraps
from time import perf_counter as _nv13_clock

def _nv13_profile(name, original):
    @_nv13_wraps(original)
    def traced(*args, **kwargs):
        started = _nv13_clock()
        status = "error"
        cache_state = "n/a"

        try:
            result = original(*args, **kwargs)
            status = "returned"

            if name in (
                "get_cached_property",
                "get_cached_find_deals",
                "get_cached_properties",
            ):
                cache_state = (
                    "hit" if result else "miss"
                )
            elif (
                name in (
                    "get_property_market_data",
                    "analyze_single_property",
                )
                and isinstance(result, dict)
            ):
                cache_state = str(
                    result.get("cache_status", "unknown")
                )[:20]

            return result

        finally:
            elapsed_ms = round(
                (_nv13_clock() - started) * 1000,
                2,
            )

            try:
                print(
                    "[NESTROVA_V10B13_TIMING]",
                    {
                        "stage": name,
                        "elapsed_ms": elapsed_ms,
                        "status": status,
                        "cache": cache_state,
                    },
                    flush=True,
                )
            except Exception:
                pass

    return traced

for _nv13_name in (
    "get_cached_find_deals",
    "save_cached_find_deals",
    "get_cached_property",
    "get_cached_properties",
    "save_cached_property",
    "get_property_market_data",
    "analyze_single_property_uncached",
    "analyze_single_property",
):
    globals()[_nv13_name] = _nv13_profile(
        _nv13_name,
        globals()[_nv13_name],
    )


@app.get("/health/rentcast-budget-v17")
def rentcast_budget_health_v17():

    from rentcast_budget_v17 import _rpc

    ready = _rpc(
        "reserve_nestrova_rentcast_v17",
        {"p_is_guest": None}
    ) is False

    return {
        "version": "v17",
        "guard_installed": bool(
            getattr(
                requests.adapters.HTTPAdapter.send,
                "_nestrova_v17",
                False
            )
        ),
        "database_ready": ready
    }
