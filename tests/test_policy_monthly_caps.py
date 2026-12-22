"""budget.monthly_usd_by_agent in the repository policy (issue #92)."""

import json
import os
import unittest

from openclaw_ecc_orchestrator import schemas

try:
    from ._units import policy
except ImportError:  # discovered as a top level module
    from _units import policy

SCHEMA = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "schemas",
                      "repository_policy.schema.json")


def errors(caps):
    doc = policy()
    doc["budget"] = dict(doc["budget"], monthly_usd_by_agent=caps)
    return list(schemas.validate_repository_policy(doc).errors)


class PolicyMonthlyCapsTests(unittest.TestCase):
    def test_valid_caps(self):
        for caps in ({"main": 0.47, "worker": 10}, {"main": 0}, {}):
            with self.subTest(caps):
                self.assertEqual(errors(caps), [])

    def test_caps_are_optional(self):
        self.assertEqual(list(schemas.validate_repository_policy(policy()).errors), [])

    def test_invalid_caps(self):
        cases = [[], None, 5, {"main": -1}, {"main": "10"}, {"main": True}, {"main": None}, {"main": float("inf")},
                 {"Main": 1}, {"-x": 1}, {"": 1}, {"a b": 1}, {"main\n": 1}]
        for caps in cases:
            with self.subTest(repr(caps)):
                found = errors(caps)
                self.assertTrue(found)
                self.assertTrue(all("monthly_usd_by_agent" in e for e in found), found)
                # The generic "every budget value is a number" rule must not answer for it.
                self.assertNotIn("budget.'monthly_usd_by_agent' must be a non-negative number", found)

    def test_other_budget_values_are_still_checked(self):
        doc = policy()
        doc["budget"] = dict(doc["budget"], monthly_usd_by_agent={"main": 1}, max_cost_usd_total=-1)
        self.assertEqual(len(schemas.validate_repository_policy(doc).errors), 1)

    def test_agent_id_syntax(self):
        self.assertTrue(hasattr(schemas, "valid_agent_id"))
        for good in ("main", "reviewer", "a_b-1", "0"):
            self.assertTrue(schemas.valid_agent_id(good), good)
        for bad in ("Main", "_x", "-x", "", "a.b", "a\n", None, 5):
            self.assertFalse(schemas.valid_agent_id(bad), repr(bad))

    def test_json_schema_has_the_property(self):
        with open(SCHEMA, encoding="utf-8") as fh:
            budget = json.load(fh)["properties"]["budget"]["properties"]
        prop = budget.get("monthly_usd_by_agent") or {}
        self.assertEqual((prop.get("propertyNames") or {}).get("pattern"), getattr(schemas, "AGENT_ID_PATTERN", ""))
        self.assertEqual(prop.get("additionalProperties"), {"type": "number", "minimum": 0})


if __name__ == "__main__":
    unittest.main()
