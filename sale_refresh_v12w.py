"""Bounded sale-record collector. All paid work requires a prior DB reservation."""

from rentcast_budget_v17 import install_guard_v17
install_guard_v17()


import hmac
import re
from datetime import datetime, timedelta, timezone
from uuid import UUID


class RefreshError(Exception):
    def __init__(self, code, status=502):
        super().__init__(code)
        self.code = code
        self.status = status


SKIP_STATES = {
    "disabled", "no_eligible_target", "target_unresolved", "not_started",
    "expired", "matched", "cache_fresh", "weekly_limit", "monthly_limit",
}
OUTCOMES = {"reserved", "stored", "not_found", "provider_error", "invalid_record"}


def authorize(configured, supplied):
    if not isinstance(configured, str) or not configured.strip():
        raise RefreshError("not_configured", 503)
    if not isinstance(supplied, str) or not hmac.compare_digest(
        configured.encode(), supplied.encode()
    ):
        raise RefreshError("unauthorized", 401)


def rpc_client(post, base, key):
    """Strict transport: DB errors never become a cache miss or an empty claim."""
    if not isinstance(base, str) or not re.fullmatch(
        r"https://[a-z0-9]+\.supabase\.co/?", base
    ) or not isinstance(key, str) or not key.strip():
        raise RefreshError("database_not_configured", 503)
    headers = {"apikey": key, "Content-Type": "application/json"}
    if not key.startswith("sb_secret_"):
        headers["Authorization"] = "Bearer " + key
    url = base.rstrip("/") + "/rest/v1/rpc/nestrova_sale_refresh_v1"

    def call(action, **kwargs):
        body = {"p_action": action, **kwargs}
        try:
            response = post(
                url, headers=headers, json=body, timeout=(5, 10),
                allow_redirects=False,
            )
            if response.status_code != 200:
                raise RefreshError("database_unavailable")
            data = response.json()
        except RefreshError:
            raise
        except Exception:
            raise RefreshError("database_unavailable") from None
        if not isinstance(data, dict) or type(data.get("schema_version")) is not int or data["schema_version"] != 1:
            raise RefreshError("database_contract_invalid")
        return data

    return call


def _timestamp(value):
    if not isinstance(value, str) or not re.fullmatch(
        r"\d{4}-\d{2}-\d{2}T.+(?:Z|[+-]\d{2}:\d{2})", value
    ):
        raise RefreshError("database_contract_invalid")
    try:
        result = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        raise RefreshError("database_contract_invalid") from None
    if result.tzinfo is None:
        raise RefreshError("database_contract_invalid")
    return result


def public_result(data, attempted):
    """Only bounded counters/state escape the internal collector, never identities."""
    if data.get("status") not in SKIP_STATES | {"status", "completed", "already_completed"}:
        raise RefreshError("database_contract_invalid")
    result = {"schema_version": 1, "status": data["status"], "attempted": attempted}
    for name in ("enabled", "pilot_selected", "cache_saved", "capture_complete"):
        if name in data:
            if type(data[name]) is not bool:
                raise RefreshError("database_contract_invalid")
            result[name] = data[name]
    for name in ("attempts_7d", "attempts_utc_month", "sale_rows_in_record", "captured_sale_rows"):
        if name in data:
            if type(data[name]) is not int or not 0 <= data[name] <= 1_000_000:
                raise RefreshError("database_contract_invalid")
            result[name] = data[name]
    for name in ("last_tick_at", "last_claimed_at", "last_completed_at", "next_due_at"):
        if name in data:
            if data[name] is not None:
                _timestamp(data[name])
            result[name] = data[name]
    for name in ("outcome", "latest_outcome"):
        if name in data:
            if data[name] is not None and data[name] not in OUTCOMES:
                raise RefreshError("database_contract_invalid")
            result[name] = data[name]
    if "limits" in data:
        limits = data["limits"]
        if not isinstance(limits, dict) or type(limits.get("attempts_per_7_days")) is not int or type(limits.get("attempts_per_utc_month")) is not int or limits != {
            "attempts_per_7_days": 1, "attempts_per_utc_month": 5
        }:
            raise RefreshError("database_contract_invalid")
        result["limits"] = limits
    return result


def collect(mode, *, rpc, fetch_record, parse_address, project_record, cache_key, now):
    if mode not in ("run", "status"):
        raise RefreshError("invalid_mode", 400)
    data = rpc("status" if mode == "status" else "claim")
    if mode == "status":
        if data.get("status") != "status":
            raise RefreshError("database_contract_invalid")
        return public_result(data, False)
    if data.get("status") != "claimed":
        if data.get("status") not in SKIP_STATES:
            raise RefreshError("database_contract_invalid")
        return public_result(data, False)

    claim = data.get("claim_id")
    try:
        if not isinstance(claim, str) or str(UUID(claim)) != claim:
            raise ValueError()
    except (ValueError, AttributeError):
        raise RefreshError("database_contract_invalid") from None
    started = _timestamp(data.get("claimed_at"))
    current = now()
    if not -timedelta(seconds=30) <= current - started <= timedelta(minutes=2):
        raise RefreshError("claim_not_current")
    address = data.get("address")
    if not isinstance(address, str) or not 1 <= len(address) <= 400 or not address.isascii():
        raise RefreshError("database_contract_invalid")
    parsed = parse_address(address)
    if not parsed or " ".join(parsed["value"].lower().split()) != " ".join(address.lower().split()):
        raise RefreshError("target_identity_invalid")

    # Exactly one provider call; no retry, no second lookup, no by-ID fallback.
    outcome, record, key = "provider_error", None, None
    try:
        response = fetch_record(parsed["value"])
    except Exception:
        response = None
    if response is not None and response.status_code == 404:
        outcome = "not_found"
    elif response is not None and response.status_code == 200:
        try:
            rows = response.json()
            if rows == []:
                outcome = "not_found"
            elif not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
                outcome = "invalid_record"
            else:
                pid = rows[0].get("id")
                if not isinstance(pid, str) or not 0 < len(pid) <= 400 or pid != pid.strip() or pid in (".", "..") or re.search(r"[\x00-\x1f\x7f/\\%]", pid):
                    raise ValueError("Invalid property ID")
                record = project_record(rows[0], pid, parsed, now())
                key = cache_key(pid, parsed)
                outcome = "stored"
        except Exception:
            outcome, record, key = "invalid_record", None, None
    completed = rpc(
        "complete", p_claim=claim, p_outcome=outcome,
        p_record=record, p_cache_key=key,
    )
    if completed.get("status") not in ("completed", "already_completed") or completed.get("outcome") != outcome or completed.get("claim_id") != claim:
        raise RefreshError("database_contract_invalid")
    if type(completed.get("cache_saved")) is not bool or completed["cache_saved"] != (outcome == "stored"):
        raise RefreshError("database_contract_invalid")
    return public_result(completed, True)
