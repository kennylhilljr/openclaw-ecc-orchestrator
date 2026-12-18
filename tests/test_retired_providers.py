"""Issue #84: Kimi is retired. Team panels drop it, and the Keychain launcher
and weekly recertification no longer load its key or certify it."""

import os
import re
import unittest

from openclaw_ecc_orchestrator.team import config as TC

ROOT = os.path.dirname(os.path.dirname(os.path.abspath(__file__)))


def read(*parts):
    with open(os.path.join(ROOT, *parts), encoding="utf-8") as fh:
        return fh.read()


class TeamPanelTests(unittest.TestCase):
    def test_default_panels_name_no_retired_provider(self):
        cfg = TC.load({})
        for role in TC.ROLES:
            spec = cfg["roles"][role]
            for panel in (spec.get("panels") or {"*": spec.get("panel")}).values():
                self.assertNotIn("kimi", panel, role)
        self.assertNotIn("kimi", cfg["max_pack_tokens"])

    def test_an_older_team_json_naming_kimi_drops_it(self):
        cfg = TC.load({"roles": {"architect": {"panel": ["kimi", "codex"]},
                                 "pr_reviewer": {"panels": {"standard": ["Kimi", "gemini"]}}},
                       "max_pack_tokens": {"kimi": 200000}})
        self.assertEqual(TC.panel_for(cfg, "architect", "advanced"), ["codex"])
        self.assertEqual(TC.panel_for(cfg, "pr_reviewer", "standard"), ["gemini"])
        self.assertNotIn("kimi", cfg["max_pack_tokens"])

    def test_a_panel_of_only_retired_providers_loads_empty_and_picks_nobody(self):
        """No widening to providers the operator did not choose."""
        import tempfile
        from openclaw_ecc_orchestrator.team.rotation import Rotation
        cfg = TC.load({"roles": {"architect": {"panel": ["kimi"]},
                                 "pr_reviewer": {"panels": {"advanced": ["kimi"]}}}})
        self.assertEqual(TC.panel_for(cfg, "architect", "advanced"), [])
        self.assertEqual(TC.panel_for(cfg, "pr_reviewer", "advanced"), [])
        with tempfile.TemporaryDirectory() as tmp:
            cands = [{"runner": "codex", "model": "m", "estimated_cost_usd": 0.01, "cost_source": "catalog"}]
            choice, _ = Rotation(tmp + "/r.json").choose("architect", [], cands)
        self.assertIsNone(choice)


class LauncherTests(unittest.TestCase):
    def test_keychain_launcher_does_not_load_the_moonshot_key(self):
        loop = re.search(r"^for name in (.*); do$", read("bin", "with-keychain-secrets"), re.M)
        self.assertIsNotNone(loop)
        self.assertNotIn("MOONSHOT_API_KEY", loop.group(1).split())
        self.assertIn("GEMINI_API_KEY", loop.group(1).split())

    def test_weekly_recertification_does_not_certify_kimi(self):
        text = read("bin", "recertify-weekly")
        default = re.search(r"ECC_RECERT_RUNNERS:-([^}]*)\}", text)
        self.assertEqual(default.group(1).split(","), ["claude", "codex", "gemini", "groq"])
        self.assertNotIn("MOONSHOT_API_KEY", text)


if __name__ == "__main__":
    unittest.main()
