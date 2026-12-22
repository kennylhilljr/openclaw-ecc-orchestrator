"""docs/routing.md and docs/cli.md describe the per-agent monthly caps (issues #92, #94, #98 and #104)."""

import os
import unittest

DOCS = os.path.join(os.path.dirname(os.path.dirname(os.path.abspath(__file__))), "docs")


def read(name):
    with open(os.path.join(DOCS, name), encoding="utf-8") as fh:
        return fh.read()


class MonthlyCapDocsTests(unittest.TestCase):
    def test_routing(self):
        _, found, rest = read("routing.md").partition("\n## Monthly caps per agent\n")
        self.assertTrue(found)
        section = rest.split("\n## ", 1)[0]
        for text in ("monthly_usd_by_agent", "requested_by_agent", "agent_monthly_cap_exceeded",
                     "agent_spend_unavailable", "tier_costs", "issues/95", "interactive", "`agent <id>`",
                     "team_spend", "product owner", "QA verifier", "`reviewing`", "agent_cap"):
            self.assertIn(text, section)
        gaps = section.split("Known gaps:", 1)[1]
        self.assertNotIn("issues/94", gaps)  # reviewer, QA and product owner turns are counted (issue #94)
        # Cancelled, stopped and running author attempts are counted (issue #98).
        for text in ("spend", "cancel", "shared_git_state_changed", "running"):
            self.assertIn(text, section)
        self.assertNotIn("issues/98", section)
        # The handoff repair turn and the skills pass are counted (issue #104).
        for text in ("handoff_repair", "skills_pass", "_repair_handoff", "_run_skills_pass"):
            self.assertIn(text, section)
        self.assertNotIn("issues/104", section)
        for text in ("skills pass", "handoff repair"):
            self.assertNotIn(text, gaps.lower())

    def test_cli(self):
        text = read("cli.md")
        self.assertIn("`agent <id>`", text)
        self.assertIn("routing.md#monthly-caps-per-agent", text)
        self.assertIn("skills pass", text)
        self.assertIn("handoff repair", text)


if __name__ == "__main__":
    unittest.main()
