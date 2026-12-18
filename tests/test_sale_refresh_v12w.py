"""Offline collector tests: import only the pure module, AST-extract main helpers.

No live main.py import, environment file, database or provider is accessed.
Transport and all runtime environment values are explicit test fixtures.
"""

import ast
import copy
from datetime import datetime, timedelta, timezone
import importlib.util
import json
from pathlib import Path
import re
import sys
from types import SimpleNamespace
import unittest
from unittest.mock import Mock, patch


ROOT = Path(__file__).resolve().parents[1]
NOW = datetime(2026, 12, 19, 8, 30, tzinfo=timezone.utc)
ADDRESS = "100 Fixture Way, Irvine, CA 92618"
PID = "fixture-provider-property"
CLAIM_ID = "11111111-2222-4333-8444-555555555555"
INTERNAL = "fixture-internal-key-not-a-real-secret"
PROVIDER = "fixture-provider-key-not-a-real-secret"
DATABASE = "fixture-database-key-not-a-real-secret"
PRIVATE = "PRIVATE_PROVIDER_OWNER_OR_CREDENTIAL_MUST_NOT_ESCAPE"

spec = importlib.util.spec_from_file_location("sale_refresh_v12w", ROOT / "sale_refresh_v12w.py")
refresh = importlib.util.module_from_spec(spec)
spec.loader.exec_module(refresh)


class HTTPException(Exception):
    def __init__(self, status_code, detail):
        super().__init__(detail)
        self.status_code = status_code
        self.detail = detail


class FrozenDatetime(datetime):
    @classmethod
    def now(cls, tz=None):
        return NOW if tz is not None else NOW.replace(tzinfo=None)


class Response:
    def __init__(self, status_code=200, data=None, error=None):
        self.status_code = status_code
        self.data = data
        self.error = error

    def json(self):
        if self.error is not None:
            raise self.error
        return copy.deepcopy(self.data)


FUNCTIONS = {
    "_nestrova_parse_address_v11", "_nestrova_record_number_v11",
    "_nestrova_record_day_v11", "_nestrova_record_identity_v11",
    "_nestrova_record_projection_v11", "_nestrova_record_cache_key_v11",
    "sale_refresh_v12w",
}


def load_functions():
    tree = ast.parse((ROOT / "main.py").read_text(encoding="utf-8-sig"))
    nodes = [node for node in tree.body if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS]
    if {node.name for node in nodes} != FUNCTIONS:
        raise AssertionError("An expected production function is missing")
    for node in nodes:
        if node.name == "sale_refresh_v12w":
            # The sole route decorator is metadata; never execute app decorators.
            if len(node.decorator_list) != 1:
                raise AssertionError("Unexpected sale-refresh route decorators")
            node.decorator_list = []
        elif node.decorator_list:
            raise AssertionError("Do not execute other decorated functions")
    namespace = {
        "datetime": FrozenDatetime, "timezone": timezone, "re": re,
        "HTTPException": HTTPException, "Header": lambda **_: None,
    }
    exec(compile(ast.Module(body=nodes, type_ignores=[]), str(ROOT / "main.py"), "exec"), namespace)
    return namespace


def claim(**changes):
    return {
        "schema_version": 1, "status": "claimed", "claim_id": CLAIM_ID,
        "claimed_at": NOW.isoformat(), "address": ADDRESS, **changes,
    }


def provider_record(**changes):
    return {
        "id": PID, "formattedAddress": ADDRESS, "city": "Irvine",
        "state": "CA", "zipCode": "92618", "lotSize": 5000,
        "yearBuilt": 1999, "hoa": {"fee": 0},
        "lastSaleDate": "2026-12-17", "lastSalePrice": 1300000,
        "history": {
            "2026-12-16": {"event": "Sale", "date": "2026-12-16", "price": 1250000},
            "2026-12-17": {"event": "Sale", "date": "2026-12-17", "price": 1300000},
            "2027-01-01": {"event": "Sale", "date": "2027-01-01", "price": 1400000},
            "2026-12-18": {"event": "Listing", "date": "2026-12-18", "price": 1550000},
        },
        "propertyTaxes": {
            "2025": {"year": 2025, "total": 9000},
            "2026": {"year": 2026, "total": 10000},
            "2027": {"year": 2027, "total": 11000},
        },
        "owner": {"name": PRIVATE, "mailingAddress": PRIVATE},
        "ownerOccupied": True, "privateDetail": PRIVATE,
        **changes,
    }


def completed(body):
    record = body.get("p_record")
    count = len(record["sale_history"]) if record else 0
    conflict = bool(record and record["conflicting_sale_dates_omitted"])
    return {
        "schema_version": 1, "status": "completed", "claim_id": body["p_claim"],
        "outcome": body["p_outcome"], "cache_saved": body["p_outcome"] == "stored",
        "sale_rows_in_record": count, "captured_sale_rows": 0 if conflict else count,
        "capture_complete": not conflict,
    }


class CollectorTests(unittest.TestCase):
    def setUp(self):
        self.api = load_functions()
        self.actions = []
        self.claim_data = claim()
        self.status_data = {
            "schema_version": 1, "status": "status", "enabled": True,
            "attempts_7d": 0, "attempts_utc_month": 0,
            "limits": {"attempts_per_7_days": 1, "attempts_per_utc_month": 5},
            "last_tick_at": None, "latest_outcome": None,
        }
        self.completion = None
        self.get = Mock(return_value=Response(data=[provider_record()]))
        self.post = Mock(side_effect=self.db_post)
        self.api.update({
            "os": SimpleNamespace(getenv=lambda name: INTERNAL if name == "NESTROVA_INTERNAL_API_KEY" else None),
            "requests": SimpleNamespace(get=self.get, post=self.post),
            "API_KEY": PROVIDER, "SUPABASE_URL": "https://fixture.supabase.co",
            "SUPABASE_SERVICE_ROLE_KEY": DATABASE,
        })
        self.module_patch = patch.dict(sys.modules, {"sale_refresh_v12w": refresh})
        self.module_patch.start()
        self.addCleanup(self.module_patch.stop)

    def db_post(self, _url, **options):
        body = copy.deepcopy(options["json"])
        self.actions.append(body)
        action = body["p_action"]
        if action == "status":
            return Response(data=self.status_data)
        if action == "claim":
            return Response(data=self.claim_data)
        if action == "complete":
            if self.completion is not None:
                return self.completion(body)
            return Response(data=completed(body))
        raise AssertionError("Unexpected DB action")

    def run_route(self, body=None, key=INTERNAL):
        return self.api["sale_refresh_v12w"]({"mode": "run"} if body is None else body, key)

    def assert_http_error(self, code, action):
        with self.assertRaises(HTTPException) as raised:
            action()
        self.assertEqual(raised.exception.status_code, code)
        self.assertNotIn(PRIVATE, str(raised.exception))
        self.assertNotIn(DATABASE, str(raised.exception))
        self.assertNotIn(PROVIDER, str(raised.exception))
        return raised.exception

    def test_authentication_denies_missing_or_wrong_keys_before_any_io(self):
        for key in (None, "", "incorrect", INTERNAL[:-1] + "X"):
            with self.subTest(key=key):
                self.assert_http_error(401, lambda: self.run_route(key=key))
        self.post.assert_not_called()
        self.get.assert_not_called()

    def test_missing_internal_configuration_fails_closed(self):
        self.api["os"] = SimpleNamespace(getenv=lambda _: None)
        self.assert_http_error(503, self.run_route)
        self.post.assert_not_called()
        self.get.assert_not_called()

    def test_unknown_or_target_override_request_parameters_never_reach_database(self):
        for body in ({}, {"mode": "force"}, {"mode": None}, {"mode": "run", "address": ADDRESS},
                     {"mode": "run", "force": True}, {"mode": "status", "user_id": PRIVATE}):
            with self.subTest(body=body):
                self.assert_http_error(400, lambda: self.run_route(body))
        self.post.assert_not_called()
        self.get.assert_not_called()

    def test_status_does_not_require_provider_key_or_make_claim(self):
        self.api["API_KEY"] = None
        result = self.run_route({"mode": "status"})
        self.assertEqual(result["status"], "status")
        self.assertIs(result["attempted"], False)
        self.assertEqual(self.actions, [{"p_action": "status"}])
        self.get.assert_not_called()

    def test_run_requires_provider_configuration_before_reserving(self):
        self.api["API_KEY"] = ""
        self.assert_http_error(503, self.run_route)
        self.post.assert_not_called()
        self.get.assert_not_called()

    def test_database_failure_or_invalid_contract_never_becomes_a_paid_cache_miss(self):
        failures = [Response(500, {"detail": PRIVATE}), Response(302, {}),
                    Response(error=ValueError(PRIVATE)), Response(data=[]),
                    Response(data={"schema_version": True}), Response(data={"schema_version": 2}),
                    RuntimeError(PRIVATE)]
        for failure in failures:
            with self.subTest(kind=type(failure).__name__):
                self.post.side_effect = failure if isinstance(failure, Exception) else None
                self.post.return_value = failure
                self.assert_http_error(502, self.run_route)
        self.get.assert_not_called()

    def test_invalid_database_configuration_never_sends_credentials(self):
        for base in (None, "http://fixture.supabase.co", "https://fixture.supabase.co/path", "https://other.example"):
            self.api["SUPABASE_URL"] = base
            with self.subTest(base=base):
                self.assert_http_error(503, self.run_route)
        self.post.assert_not_called()
        self.get.assert_not_called()

    def test_all_nonclaim_states_skip_provider_and_completion(self):
        for state in sorted(refresh.SKIP_STATES):
            self.claim_data = {"schema_version": 1, "status": state}
            with self.subTest(state=state):
                result = self.run_route()
                self.assertEqual(result, {"schema_version": 1, "status": state, "attempted": False})
        self.assertTrue(all(a["p_action"] == "claim" for a in self.actions))
        self.get.assert_not_called()

    def test_invalid_claim_identity_or_age_prevents_provider_call(self):
        invalid_claims = [claim(claim_id="not-a-uuid"), claim(address="92618"),
                          claim(address="100 Fíxture Way, Irvine, CA 92618"),
                          claim(address="100 Fixture Way, Irvine, CA, 92618"),
                          claim(claimed_at=(NOW - timedelta(minutes=3)).isoformat()),
                          claim(claimed_at=(NOW + timedelta(minutes=1)).isoformat()),
                          claim(claimed_at="not-a-time")]
        for item in invalid_claims:
            self.claim_data = item
            with self.subTest(item=item):
                self.assert_http_error(502, self.run_route)
        self.get.assert_not_called()
        self.assertTrue(all(a["p_action"] == "claim" for a in self.actions))

    def test_one_exact_address_request_uses_shared_projection_and_cache_key(self):
        result = self.run_route()
        self.assertEqual([a["p_action"] for a in self.actions], ["claim", "complete"])
        self.get.assert_called_once_with(
            "https://api.rentcast.io/v1/properties", params={"address": ADDRESS},
            headers={"X-Api-Key": PROVIDER, "Accept": "application/json"},
            timeout=(5, 20), allow_redirects=False,
        )
        body = self.actions[1]
        expected = self.api["_nestrova_record_projection_v11"](
            provider_record(), PID, self.api["_nestrova_parse_address_v11"](ADDRESS), NOW,
        )
        self.assertEqual(body["p_record"], expected)
        self.assertEqual(body["p_cache_key"], self.api["_nestrova_record_cache_key_v11"](
            PID, self.api["_nestrova_parse_address_v11"](ADDRESS)))
        self.assertEqual(body["p_outcome"], "stored")
        self.assertEqual(result["sale_rows_in_record"], 2)
        self.assertTrue(result["attempted"])
        self.assertTrue(result["cache_saved"])
        self.assertNotIn(PRIVATE, json.dumps(body))
        self.assertNotIn("user_id", json.dumps(body))
        self.assertFalse({"claim_id", "property_id", "address"} & result.keys())

    def test_duplicate_invocation_consumes_only_one_claimed_provider_attempt(self):
        first = self.run_route()
        self.claim_data = {"schema_version": 1, "status": "weekly_limit", "attempts_7d": 1}
        second = self.run_route()
        self.assertTrue(first["attempted"])
        self.assertFalse(second["attempted"])
        self.get.assert_called_once()
        self.assertEqual([a["p_action"] for a in self.actions], ["claim", "complete", "claim"])

    def test_404_and_empty_response_are_counted_not_found_without_retry(self):
        for response in (Response(404, {"detail": PRIVATE}), Response(data=[])):
            with self.subTest(status=response.status_code):
                self.get.reset_mock()
                self.get.return_value = response
                result = self.run_route()
                self.assertEqual(result["outcome"], "not_found")
                self.assertTrue(result["attempted"])
                self.assertFalse(result["cache_saved"])
                self.assertIsNone(self.actions[-1]["p_record"])
                self.get.assert_called_once()

    def test_provider_errors_and_timeout_are_completed_once_without_retry(self):
        for outcome in (Response(401, {"detail": PRIVATE}), Response(429, {}),
                        Response(500, {}), TimeoutError(PRIVATE)):
            with self.subTest(kind=type(outcome).__name__):
                self.get.reset_mock()
                self.get.side_effect = outcome if isinstance(outcome, Exception) else None
                self.get.return_value = outcome
                result = self.run_route()
                self.assertEqual(result["outcome"], "provider_error")
                self.assertTrue(result["attempted"])
                self.assertFalse(result["cache_saved"])
                self.assertNotIn(PRIVATE, json.dumps(result))
                self.get.assert_called_once()

    def test_ambiguous_malformed_or_mismatched_records_are_not_stored(self):
        invalid = [Response(data=[provider_record(), provider_record()]),
                   Response(data=provider_record()), Response(data=[None]),
                   Response(data=[provider_record(formattedAddress="101 Fixture Way, Irvine, CA 92618")]),
                   Response(data=[provider_record(zipCode="92617")]),
                   Response(data=[provider_record(id="../wrong")]),
                   Response(error=ValueError(PRIVATE))]
        for response in invalid:
            with self.subTest(response=response.data):
                self.get.reset_mock()
                self.get.return_value = response
                result = self.run_route()
                self.assertEqual(result["outcome"], "invalid_record")
                self.assertTrue(result["attempted"])
                self.assertFalse(result["cache_saved"])
                self.assertIsNone(self.actions[-1]["p_record"])
                self.assertIsNone(self.actions[-1]["p_cache_key"])
                self.get.assert_called_once()

    def test_completion_failure_never_returns_false_persistence_success_or_refetches(self):
        self.completion = lambda _: Response(500, {"message": PRIVATE})
        self.assert_http_error(502, self.run_route)
        self.get.assert_called_once()
        self.assertEqual([a["p_action"] for a in self.actions], ["claim", "complete"])

    def test_mismatched_completion_contract_is_rejected(self):
        changes = [{"claim_id": "different"}, {"outcome": "provider_error"},
                   {"cache_saved": False}, {"status": "status"}]
        for change in changes:
            with self.subTest(change=change):
                self.get.reset_mock()
                self.completion = lambda body, c=change: Response(data={**completed(body), **c})
                self.assert_http_error(502, self.run_route)
                self.get.assert_called_once()

    def test_shared_projection_omits_future_dates_and_conflicting_sale_amounts(self):
        self.get.return_value = Response(data=[provider_record(lastSalePrice=1300001)])
        result = self.run_route()
        record = self.actions[-1]["p_record"]
        self.assertEqual(record["sale_history"], [{"date": "2026-12-16", "amount": 1250000}])
        self.assertTrue(record["conflicting_sale_dates_omitted"])
        self.assertEqual(record["facts"]["annual_tax"], {"year": 2026, "amount": 10000})
        self.assertEqual(record["facts"]["hoa_monthly"], 0)
        self.assertFalse(result["capture_complete"])

    def test_rpc_transports_legacy_and_secret_keys_without_incorrect_bearer(self):
        for key in (DATABASE, "sb_secret_fixture_not_real"):
            self.api["SUPABASE_SERVICE_ROLE_KEY"] = key
            self.post.reset_mock()
            self.run_route({"mode": "status"})
            call = self.post.call_args
            self.assertEqual(call.args[0], "https://fixture.supabase.co/rest/v1/rpc/nestrova_sale_refresh_v1")
            self.assertEqual(call.kwargs["headers"]["apikey"], key)
            if key.startswith("sb_secret_"):
                self.assertNotIn("Authorization", call.kwargs["headers"])
            else:
                self.assertEqual(call.kwargs["headers"]["Authorization"], "Bearer " + key)
            self.assertEqual(call.kwargs["timeout"], (5, 10))
            self.assertFalse(call.kwargs["allow_redirects"])

    def test_public_status_omits_private_fields_and_rejects_bad_counts(self):
        self.status_data.update({"claim_id": PRIVATE, "address": PRIVATE, "property_id": PRIVATE,
                                 "detail": PRIVATE, "owner": PRIVATE})
        result = self.run_route({"mode": "status"})
        self.assertNotIn(PRIVATE, json.dumps(result))
        for value in (True, -1, 0.5, PRIVATE):
            self.status_data["attempts_7d"] = value
            with self.subTest(value=value):
                self.assert_http_error(502, lambda: self.run_route({"mode": "status"}))
        self.get.assert_not_called()


if __name__ == "__main__":
    unittest.main()
