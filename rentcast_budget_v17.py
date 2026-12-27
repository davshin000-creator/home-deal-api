
import os
import json
import hashlib
import requests

from contextvars import ContextVar
from urllib.parse import urlparse

_guest = ContextVar("nestrova_guest_v17", default=False)


def _rpc(name, params):

    url = (
        os.getenv("SUPABASE_URL")
        or os.getenv("NEXT_PUBLIC_SUPABASE_URL")
        or ""
    ).rstrip("/")

    key = (
        os.getenv("NESTROVA_GUEST_BROWSE_SUPABASE_SERVICE_ROLE_KEY")
        or os.getenv("SUPABASE_SERVICE_ROLE_KEY")
        or os.getenv("SUPABASE_SERVICE_KEY")
        or ""
    )

    parsed = urlparse(url)

    if (
        parsed.scheme != "https"
        or not parsed.hostname
        or parsed.username
        or parsed.password
        or parsed.query
        or parsed.fragment
        or parsed.path not in ("", "/")
        or not key
    ):
        return None

    try:
        response = requests.post(
            url + "/rest/v1/rpc/" + name,
            headers={
                "apikey": key,
                "Authorization": "Bearer " + key,
                "Content-Type": "application/json"
            },
            json=params,
            timeout=6,
            allow_redirects=False
        )

        if response.status_code != 200:
            return None

        return response.json()

    except Exception:
        return None


def _blocked(request, status, message):

    response = requests.Response()
    response.status_code = status
    response.url = request.url
    response.request = request
    response.headers["Content-Type"] = "application/json"

    response._content = json.dumps({
        "detail": message,
        "error": "nestrova_provider_budget"
    }).encode("utf-8")

    return response


def install_guard_v17():

    cls = requests.adapters.HTTPAdapter

    if getattr(cls.send, "_nestrova_v17", False):
        return

    original = cls.send

    def guarded_send(adapter, request, *args, **kwargs):

        host = (
            urlparse(request.url).hostname or ""
        ).lower()

        if host != "api.rentcast.io":
            return original(
                adapter, request, *args, **kwargs
            )

        # Never allow hidden transport-level vendor retries.
        retries = getattr(adapter, "max_retries", None)

        if getattr(retries, "total", None) != 0:
            return _blocked(
                request, 503,
                "Listing provider retry configuration is blocked."
            )

        allowed = _rpc(
            "reserve_nestrova_rentcast_v17",
            {"p_is_guest": bool(_guest.get())}
        )

        if allowed is False:
            return _blocked(
                request, 429,
                "Live property data allowance reached."
            )

        if allowed is not True:
            return _blocked(
                request, 503,
                "Live property data is temporarily unavailable."
            )

        return original(
            adapter, request, *args, **kwargs
        )

    guarded_send._nestrova_v17 = True

    cls.send = guarded_send


def guest_get_v17(*args, **kwargs):

    token = _guest.set(True)

    try:
        return requests.get(*args, **kwargs)
    finally:
        _guest.reset(token)


def _cache_key(city, state, max_price, location):

    if location is not None:

        if location.get("scope") != "zip":
            return None

        scope = {
            "zip": location.get("value")
        }

    else:
        scope = {
            "city": str(city).strip().casefold(),
            "state": str(state).strip().upper()
        }

    scope["max_price"] = int(max_price)

    text = json.dumps(
        scope, sort_keys=True, separators=(",", ":")
    )

    return hashlib.sha256(
        text.encode("utf-8")
    ).hexdigest()


SAFE_ROW_FIELDS = {
    "id", "listing_id", "address", "formatted_address",
    "city", "state", "zip", "zip_code", "zipCode",
    "latitude", "longitude", "lat", "lng",
    "listing_price", "list_price", "price",
    "property_type", "bedrooms", "bathrooms",
    "square_footage", "lot_size", "year_built",
    "days_on_market", "listing_date", "listed_date",
    "listing_status", "status", "image_url",
    "provider", "source", "analysis_status",
    "price_evidence"
}


def publish_preview_v17(
    city, state, max_price,
    location, payload, validator
):

    try:

        cache_key = _cache_key(
            city, state, max_price, location
        )

        if not cache_key or not isinstance(payload, dict):
            return

        if payload.get("mode") != "browse":
            return

        if payload.get("plan") != "free":
            return

        if payload.get("new_analysis_count", 0) != 0:
            return

        page = payload.get("pagination") or {}

        if page.get("offset") != 0:
            return

        if page.get("page_size") != 10:
            return

        deals = payload.get("deals")

        if not isinstance(deals, list) or len(deals) > 10:
            return

        if not validator(payload):
            return

        clean = []

        for row in deals:

            if not isinstance(row, dict):
                return

            if row.get("analysis_status") != "not_requested":
                return

            clean.append({
                k: v for k, v in row.items()
                if k in SAFE_ROW_FIELDS
            })

        scope = "zip" if location else "city"

        result = {
            "guest_preview": True,
            "mode": "browse",
            "plan": "free",
            "search_scope": scope,
            "city": city,
            "state": state,
            "max_price": max_price,
            "map_bounds": None,
            "result_limit": 10,
            "search_limit": 10,
            "deals": clean,
            "provider_count": payload.get("provider_count", len(clean)),
            "returned_count": len(clean),
            "max_new_analyses": 0,
            "new_analysis_count": 0,
            "total_analyzed": 0,
            "usage_charged": False,
            "search_cache_status": "hit",
            "pagination": {
                "offset": 0,
                "page_size": 10,
                "provider_count": page.get(
                    "provider_count", len(clean)
                ),
                "next_offset": (
                    10 if page.get("next_offset") == 10 else None
                ),
                "end_reason": page.get("end_reason")
            }
        }

        if location:
            result["location_value"] = location["value"]

        _rpc(
            "write_nestrova_listing_cache_v17",
            {
                "p_cache_key": cache_key,
                "p_payload": result
            }
        )

    except Exception:
        # Cache problems must not prevent member searches.
        return


def read_preview_v17(
    city, state, max_price, location, validator
):

    try:

        key = _cache_key(
            city, state, max_price, location
        )

        if not key:
            return None

        result = _rpc(
            "read_nestrova_listing_cache_v17",
            {"p_cache_key": key}
        )

        if not isinstance(result, dict):
            return None

        if result.get("guest_preview") is not True:
            return None

        if result.get("plan") != "free":
            return None

        deals = result.get("deals")

        if not isinstance(deals, list) or len(deals) > 10:
            return None

        expected_scope = "zip" if location else "city"

        if result.get("search_scope") != expected_scope:
            return None

        if result.get("max_price") != max_price:
            return None

        if location:
            if result.get("location_value") != location.get("value"):
                return None
        else:
            if (
                str(result.get("city", "")).casefold()
                != str(city).casefold()
                or result.get("state") != state
            ):
                return None

        page = result.get("pagination") or {}

        if page.get("offset") != 0 or page.get("page_size") != 10:
            return None

        if not validator(result):
            return None

        result["search_cache_status"] = "hit"
        result["usage_charged"] = False

        return result

    except Exception:
        return None
