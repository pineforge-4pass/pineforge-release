"""Validate the active inventory alongside the historical release inventory."""
import copy
import json
import re
import sys
import unittest
from pathlib import Path

ROOT = Path(__file__).resolve().parents[1]
FACTS = ROOT / "facts/facts.json"
sys.path.insert(0, str(ROOT / "scripts"))

from facts_validate import InputError, validate_facts


class ActiveInventoryValidation(unittest.TestCase):
    def setUp(self):
        self.facts = json.loads(FACTS.read_bytes())
        self.score = self.facts["scoreboard"]
        self.score["tvTradesCompared"] = 0
        self.score["tvTradesComparedSource"] = (
            "Sum over the graded probes of this baseline of the trades compared with TradingView, "
            "each probe counted once; a position closed in several parts counts once; "
            "a position still open at the end is compared, too: its side, entry bar, entry price and size."
        )
        self.inventory = {
            "schema": "pineforge/facts-active-inventory/v1",
            "baselineId": self.score["provenance"]["baselineId"],
            "populationSha256": self.score["populationSha256"],
            "engineCommit": self.score["engineCommit"],
            "corpusProbes": 5,
            "corpusScripts": 4,
            "closedProbes": 7,
            "closedScripts": 3,
            "hardProbes": 1,
            "hardScripts": 1,
            "otherMarketsProbes": 2,
            "otherMarketsScripts": 1,
            "tvTrades": 0,
            "communityProbes": 4,
            "communityScripts": 2,
            "probeScriptProbes": 3,
            "probeScripts": 1,
        }
        self.inventory["source"] = self.expected_source()
        self.facts["activeInventory"] = self.inventory

    def expected_source(self):
        return ("Active population {populationSha256} pinned by baseline {baselineId}."
                .format_map(self.inventory))

    def assert_refuses(self, message):
        with self.assertRaisesRegex(InputError, r"\A" + re.escape(message) + r"\Z"):
            validate_facts(self.facts)

    def test_facts_without_active_inventory_validate(self):
        facts = json.loads(FACTS.read_bytes())
        facts.pop("activeInventory", None)
        self.assertIs(validate_facts(facts), facts)

    def test_valid_active_inventory_preserves_the_document(self):
        expected = copy.deepcopy(self.facts)
        self.assertEqual(validate_facts(self.facts), expected)

    def test_active_inventory_accepts_absent_trade_counts(self):
        del self.score["tvTradesCompared"], self.score["tvTradesComparedSource"]
        del self.inventory["tvTrades"]
        self.assertIs(validate_facts(self.facts), self.facts)

    def test_active_inventory_accepts_absent_closed_split(self):
        for field in ("communityProbes", "communityScripts", "probeScriptProbes", "probeScripts"):
            del self.inventory[field]
        self.assertIs(validate_facts(self.facts), self.facts)

    def test_schema_string_is_fixed(self):
        self.inventory["schema"] = "pineforge/facts-active-inventory/v2"
        self.assert_refuses("activeInventory.schema is 'pineforge/facts-active-inventory/v2'; "
                            "expected 'pineforge/facts-active-inventory/v1'")

    def test_required_key_is_named(self):
        del self.inventory["corpusScripts"]
        self.assert_refuses("activeInventory is missing required fields: corpusScripts")

    def test_extra_key_is_named(self):
        self.inventory["extra"] = 0
        self.assert_refuses("activeInventory has unknown fields: 'extra'")

    def test_population_digest_matches_the_scoreboard(self):
        expected = self.score["populationSha256"]
        actual = ("0" if expected[0] != "0" else "1") + expected[1:]
        self.inventory["populationSha256"] = actual
        self.inventory["source"] = self.expected_source()
        self.assert_refuses(f"activeInventory.populationSha256 is {actual!r}; "
                            f"scoreboard.populationSha256 is {expected!r}")

    def test_engine_commit_matches_the_scoreboard(self):
        expected = self.score["engineCommit"]
        actual = ("0" if expected[0] != "0" else "1") + expected[1:]
        self.inventory["engineCommit"] = actual
        self.assert_refuses(f"activeInventory.engineCommit is {actual!r}; "
                            f"scoreboard.engineCommit is {expected!r}")

    def test_baseline_matches_the_scoreboard(self):
        expected = self.score["provenance"]["baselineId"]
        actual = expected + "-other"
        self.inventory["baselineId"] = actual
        self.inventory["source"] = self.expected_source()
        self.assert_refuses(f"activeInventory.baselineId is {actual!r}; "
                            f"scoreboard.provenance.baselineId is {expected!r}")

    def test_trade_count_requires_a_scoreboard_count(self):
        del self.score["tvTradesCompared"], self.score["tvTradesComparedSource"]
        self.assert_refuses("activeInventory.tvTrades is 0; scoreboard.tvTradesCompared is missing")

    def test_scoreboard_trade_count_requires_an_inventory_count(self):
        del self.inventory["tvTrades"]
        self.assert_refuses("activeInventory.tvTrades is missing; scoreboard.tvTradesCompared is 0")

    def test_trade_count_matches_the_scoreboard(self):
        self.inventory["tvTrades"] = 1
        self.assert_refuses("activeInventory.tvTrades is 1; scoreboard.tvTradesCompared is 0")

    def test_closed_split_fields_must_be_present_together(self):
        del self.inventory["probeScriptProbes"], self.inventory["probeScripts"]
        self.assert_refuses("activeInventory split fields must be present together; "
                            "present: communityProbes, communityScripts; "
                            "missing: probeScriptProbes, probeScripts")

    def test_probe_split_matches_closed_probes(self):
        self.inventory["closedProbes"] = 8
        self.assert_refuses("activeInventory.closedProbes is 8; communityProbes + probeScriptProbes is 7")

    def test_script_split_matches_closed_scripts(self):
        self.inventory["closedScripts"] = 4
        self.assert_refuses("activeInventory.closedScripts is 4; communityScripts + probeScripts is 3")

    def test_source_matches_population_and_baseline(self):
        self.inventory["source"] = "Active population."
        self.assert_refuses(f"activeInventory.source is 'Active population.'; "
                            f"expected source is {self.expected_source()!r}")

    def test_active_inventory_must_be_an_object(self):
        self.facts["activeInventory"] = None
        self.assert_refuses("activeInventory must be object; got NoneType")

    def test_field_types_and_formats(self):
        cases = (
            ("source", 1, " must be string; got int"),
            ("baselineId", "", " must not be empty"),
            ("populationSha256", "A" * 64, " failed schema validation (pattern)"),
            ("engineCommit", "a" * 39, " failed schema validation (pattern)"),
            ("hardScripts", True, " must be integer; got bool"),
            ("otherMarketsProbes", -1, " is -1; minimum is 0"),
            ("otherMarketsScripts", 1.0, ": counts must be JSON integers"),
        )
        for field, value, diagnostic in cases:
            with self.subTest(field=field):
                original = self.inventory[field]
                self.inventory[field] = value
                try:
                    self.assert_refuses(f"activeInventory.{field}{diagnostic}")
                finally:
                    self.inventory[field] = original


if __name__ == "__main__":
    unittest.main()
