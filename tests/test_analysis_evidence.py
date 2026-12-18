"""Offline regressions for analysis evidence; never import the live service.

The legacy root test.py calls an external provider. These tests load only the
named function definitions from main.py and replace all data/cache operations.
Run explicitly with: python -m unittest discover -s tests -v
"""

import ast
import copy
from datetime import datetime, timezone
from pathlib import Path
import re
import time
from types import SimpleNamespace
import unittest
from unittest.mock import Mock


SOURCE = Path(__file__).resolve().parents[1] / "main.py"
FUNCTIONS = {
    "normalize_address",
    "make_cache_key",
    "make_property_data_cache_key",
    "make_find_deals_cache_key",
    "get_property_market_data",
    "calculate_monthly_mortgage",
    "_nestrova_construction_year_v2",
    "calculate_deal_score",
    "calculate_forecast_score",
    "calculate_neighborhood_score",
    "calculate_appreciation_forecast",
    "calculate_overall_score",
    "generate_summary",
    "generate_home_report",
    "generate_negotiation_strategy",
    "_nestrova_price_evidence_v1",
    "analyze_single_property_uncached",
    "analyze_single_property",
    "_nestrova_find_deals_v11",
    "_nestrova_record_cache_key_v11",
}


def load_functions():
    tree = ast.parse(SOURCE.read_text(encoding="utf-8-sig"))
    definitions = [
        node for node in tree.body
        if isinstance(node, ast.FunctionDef) and node.name in FUNCTIONS
    ]
    if {node.name for node in definitions} != FUNCTIONS:
        raise AssertionError("An expected analysis function is missing")
    if any(node.decorator_list for node in definitions):
        raise AssertionError("Do not load endpoint decorators into offline tests")
    namespace = {"datetime": datetime, "timezone": timezone, "re": re, "time": time}
    exec(compile(ast.Module(body=definitions, type_ignores=[]), str(SOURCE), "exec"), namespace)
    return namespace


ADDRESS = "704 Gadwall, Irvine, CA 92618"
COMPARABLES = [
    {"price": 1570334},
    {"price": 1541322},
    {"price": 1462990},
    {"price": 1527990},
    {"price": 1449990},
]


def market_fixture():
    return {
        "value_data": {
            "price": 1513000,
            "priceRangeLow": 1437000,
            "priceRangeHigh": 1589000,
            "subjectProperty": {
                "formattedAddress": ADDRESS,
                "bedrooms": 4,
                "bathrooms": 3.5,
                "squareFootage": 2608,
                "propertyType": "Single Family",
            },
        },
        "rent_data": {"rent": 6360},
        "cache_status": "hit",
    }


class AnalysisEvidenceTests(unittest.TestCase):
    def setUp(self):
        self.api = load_functions()

    def analyze_fixture(self, market):
        self.api["get_property_market_data"] = Mock(return_value=copy.deepcopy(market))
        self.api["build_ranked_comparables"] = Mock(return_value=copy.deepcopy(COMPARABLES))
        return self.api["analyze_single_property_uncached"](ADDRESS, 1568334)

    def test_missing_year_does_not_receive_1990_age_bonus(self):
        score, reasons = self.api["calculate_deal_score"](6, 5, None, 600)
        self.assertEqual(score, 65)
        self.assertIn("Construction year unavailable; no age adjustment applied (+0)", reasons)
        self.assertNotIn("Older but acceptable condition (+5)", reasons)
        self.assertEqual(self.api["calculate_deal_score"](6, 5, 1990, 600)[0], 70)

    def test_valid_years_preserve_numeric_age_policy(self):
        expected = {1970: 60, 1990: 70, 2005: 75, 2018: 80}
        for year, score in expected.items():
            with self.subTest(year=year):
                self.assertEqual(self.api["calculate_deal_score"](6, 5, year, 600)[0], score)
        self.assertEqual(self.api["calculate_forecast_score"](6, 5, 65, 600, 1970)[0], 81)
        self.assertEqual(self.api["calculate_forecast_score"](6, 5, 65, 600, 2018)[0], 91)
        self.assertEqual(self.api["calculate_neighborhood_score"](5, 600, 1970, 65, 70)[0], 78)
        self.assertEqual(self.api["calculate_neighborhood_score"](5, 600, 2018, 65, 70)[0], 98)

    def test_year_validation_matches_the_existing_display_range(self):
        for year in (1600, 1980, 2000, 2015, 2100, 2018.0):
            with self.subTest(year=year):
                self.assertEqual(self.api["_nestrova_construction_year_v2"](year), int(year))

    def test_unknown_year_has_neutral_forecast_and_neighborhood_adjustments(self):
        forecast = self.api["calculate_forecast_score"](6, 5, 65, 600, None)
        neighborhood = self.api["calculate_neighborhood_score"](5, 600, None, 65, 70)
        self.assertEqual(forecast[0], 86)
        self.assertEqual(neighborhood[0], 86)
        for reasons in (forecast[2], neighborhood[2]):
            self.assertIn("Construction year unavailable; age-based adjustment omitted.", reasons)
            self.assertFalse(any("Older property" in reason or "Newer property" in reason for reason in reasons))

    def test_invalid_years_are_unknown_in_every_consumer(self):
        invalid = [None, True, False, "1990", "", 0, -1, 1599, 1990.5, 2101, float("nan"), float("inf"), {}]
        for year in invalid:
            with self.subTest(year=year):
                self.assertIsNone(self.api["_nestrova_construction_year_v2"](year))
                self.assertEqual(self.api["calculate_deal_score"](6, 5, year, 600)[0], 65)
                self.assertEqual(self.api["calculate_forecast_score"](6, 5, 65, 600, year)[0], 86)
                self.assertEqual(self.api["calculate_neighborhood_score"](5, 600, year, 65, 70)[0], 86)
                summary = self.api["generate_summary"]("FAIR PRICE", 5, year, 600)
                self.assertIn("Construction year is unavailable", summary)
                self.assertNotIn("The property is older", summary)

    def test_normalized_year_is_the_same_year_scored_and_returned(self):
        for year in (None, 0, "1990", 2018.0, 1990):
            with self.subTest(year=year):
                market = market_fixture()
                market["value_data"]["subjectProperty"]["yearBuilt"] = year
                result = self.analyze_fixture(market)
                expected = int(year) if type(year) in (int, float) and year >= 1600 else None
                self.assertEqual(result["year_built"], expected)
                self.assertEqual(result["analysis_schema_version"], 2)
                if expected is None:
                    self.assertIn("Construction year is unavailable", result["summary"])

    def test_missing_year_live_example_has_no_invented_age(self):
        result = self.analyze_fixture(market_fixture())
        self.assertIsNone(result["year_built"])
        self.assertIn("Construction year is unavailable", result["summary"])
        self.assertNotIn("The property is older", result["summary"])
        self.assertEqual(result["deal_score"], 0)
        self.assertEqual(result["forecast_score"], 39)
        self.assertEqual(result["neighborhood_score"], 36)
        self.assertEqual(result["confidence_score"], 25)
        self.assertEqual(result["overall_score"], 23)
        self.assertEqual(result["price_evidence"]["current_listing"], None)

    def test_summary_and_home_report_do_not_invent_verified_asking_price(self):
        for status in ("UNDERVALUED", "FAIR PRICE", "OVERPRICED"):
            with self.subTest(status=status):
                summary = self.api["generate_summary"](status, 5, None, -600)
                report = self.api["generate_home_report"](status, 6, -600, 5, 60)
                text = " ".join([summary, *report["key_strengths"], *report["key_risks"]])
                self.assertIn("analysis input price", text)
                self.assertNotIn("The asking price", text)
                self.assertNotIn("current asking price", text)

    def test_negotiation_narration_identifies_input_and_comparable_asks(self):
        for price in (1400000, 1513000, 1568334):
            with self.subTest(price=price):
                discount = 100 * (1513000 - price) / 1513000
                result = self.api["generate_negotiation_strategy"](price, 1513000, discount, COMPARABLES)
                text = " ".join(result["strategy_reasons"])
                self.assertNotIn("current asking price", text)
                self.assertNotIn("The subject listing", text)
                self.assertNotIn("The asking price already", text)
                self.assertIn("analysis input price", text)
                self.assertIn("median asking price", text)

    def test_negotiation_numbers_still_use_target_price_savings(self):
        result = self.api["generate_negotiation_strategy"](1568334, 1513000, -3.6572372769, COMPARABLES)
        self.assertEqual(result["suggested_offer"], 1452480)
        self.assertEqual(result["recommended_target"], 1490305)
        self.assertEqual(result["maximum_offer"], 1513000)
        self.assertEqual(result["estimated_savings"], 78029)
        self.assertEqual(result["estimated_savings"], 1568334 - result["recommended_target"])

    def test_versioned_derived_cache_reuses_original_market_data_cache(self):
        market = market_fixture()
        raw_key = self.api["make_property_data_cache_key"](ADDRESS)
        self.assertEqual(raw_key, "property_data|704 gadwall, irvine, ca 92618")
        self.api["get_cached_property"] = Mock(side_effect=lambda key: copy.deepcopy(market) if key == raw_key else None)
        self.api["build_ranked_comparables"] = Mock(return_value=copy.deepcopy(COMPARABLES))
        self.api["save_cached_property"] = Mock()
        result = self.api["analyze_single_property"](ADDRESS, 1568334)
        calls = self.api["get_cached_property"].call_args_list
        self.assertEqual(len(calls), 2)
        self.assertTrue(calls[0].args[0].startswith("analysis_v2|"))
        self.assertEqual(calls[1].args[0], raw_key)
        self.assertEqual(result["analysis_schema_version"], 2)
        self.api["save_cached_property"].assert_called_once()
        self.assertEqual(self.api["save_cached_property"].call_args.args[0], calls[0].args[0])

    def test_current_derived_cache_hit_performs_no_reanalysis(self):
        cached = {"analysis_schema_version": 2, "address": ADDRESS, "cache_status": "hit"}
        self.api["get_cached_property"] = Mock(return_value=cached)
        self.api["analyze_single_property_uncached"] = Mock(side_effect=AssertionError("Unexpected reanalysis"))
        self.api["save_cached_property"] = Mock(side_effect=AssertionError("Unexpected cache write"))
        result = self.api["analyze_single_property"](ADDRESS, 1568334)
        self.assertIs(result, cached)
        self.api["analyze_single_property_uncached"].assert_not_called()
        self.api["save_cached_property"].assert_not_called()

    def test_full_search_aggregate_version_changes_without_invalidating_browse(self):
        base = "find_deals_v2|irvine|CA|2000000|pro"
        revised = {"fixture": "revised-full-analysis"}
        browse = {"fixture": "existing-browse"}
        page = {"fixture": "existing-page", "pagination": {"offset": 25, "page_size": 25}}
        cache = {
            base: {"fixture": "legacy-full-analysis"},
            base + "|analysis_v2": revised,
            base + "|browse_v11": browse,
            base + "|browse_v11|page_v1|25|25": page,
        }
        self.api["verify_internal_request"] = Mock()
        self.api["_nestrova_browse_location_v11"] = Mock(return_value=None)
        self.api["_nestrova_listing_filters_v11"] = Mock(return_value={})
        self.api["_nestrova_browse_cache_ok_v11"] = Mock(return_value=True)
        self.api["get_cached_find_deals"] = Mock(side_effect=lambda user, key: cache[key])
        for is_browse, pagination, expected, expected_key in (
            (False, {}, revised, base + "|analysis_v2"),
            (True, {}, browse, base + "|browse_v11"),
            (True, {"page_offset": 25, "expected_page_size": 25}, page, base + "|browse_v11|page_v1|25|25"),
        ):
            with self.subTest(browse=is_browse, pagination=pagination):
                request = SimpleNamespace(city="Irvine", state="ca", max_price=2000000,
                    is_pro=True, user_id="fixture-user", limit=5, **pagination)
                result = self.api["_nestrova_find_deals_v11"](request, "fixture-internal-key", is_browse)
                self.assertIs(result, expected)
                self.api["get_cached_find_deals"].assert_called_with("fixture-user", expected_key)

    def test_property_record_cache_key_is_unchanged(self):
        result = self.api["_nestrova_record_cache_key_v11"](
            "fixture-property-id", {"value": ADDRESS},
        )
        self.assertEqual(result, "nestrova_property_record_v1|778273392095c9836f7526e725dae5382b0937eeb2cef7f9f8d8664e5e923722")


if __name__ == "__main__":
    unittest.main()
