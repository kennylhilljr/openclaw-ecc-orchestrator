"""Runner registry: profiles, retired runners and certified filtering."""

import unittest

from openclaw_ecc_orchestrator import schemas
from openclaw_ecc_orchestrator.runners import registry

NOW = 1_790_000_000.0


def record(runner, status="certified", expires_at="2026-12-31T00:00:00Z", **extra):
    doc = {"schema_version": "1.0", "runner": runner, "provider": runner, "status": status,
           "certified_at": "2026-09-01T00:00:00Z", "expires_at": expires_at, "version": "1",
           "models": [], "checks": [{"name": n, "status": "pass", "reason": ""}
                                    for n in schemas.CERTIFICATION_CHECKS]}
    doc.update(extra)
    return doc


class RegistryTests(unittest.TestCase):
    def test_profiles_exist_for_active_runners(self):
        for name in ("claude", "codex", "gemini", "groq", "openrouter"):
            profile = registry.get_profile(name)
            self.assertEqual(profile.name, name)

    def test_retired_never_in_profiles(self):
        for name in ("windsurf", "pi", "openai-api", "openai", "kimi", " Kimi "):
            self.assertNotIn(name, registry.PROFILES)
            with self.assertRaises(registry.RetiredRunnerError):
                registry.get_profile(name)

    def test_build_registry_rejects_retired(self):
        with self.assertRaises(registry.RetiredRunnerError):
            registry.build_registry(["claude", " PI "])
        self.assertEqual([p.name for p in registry.build_registry(["codex", "gemini"])],
                         ["codex", "gemini"])

    def test_certified_filter(self):
        records = [
            record("claude"),
            record("codex", status="failed"),
            record("openrouter", status="not_configured"),
            record("kimi"),  # retired 2026-12-17 (issue #84): an old certified record
            record("gemini", expires_at="2020-01-01T00:00:00Z"),
            record("windsurf"),  # forged: retired runner claiming certified
            record("groq", checks=[]),  # malformed certified record
        ]
        certified, excluded = registry.certified_runners(records, now=NOW)
        self.assertEqual(sorted(certified), ["claude"])
        reasons = {e["runner"]: e["reason"] for e in excluded}
        self.assertIn("retired", reasons["windsurf"])
        self.assertIn("expired", reasons["gemini"])
        self.assertIn("not_configured", reasons["openrouter"])
        self.assertEqual(reasons["kimi"], "retired runner")
        self.assertIn("invalid", reasons["groq"])

    def test_records_from_cli_versions_older_than_the_adapter_flags_are_not_routed(self):
        """Issue #70 review: read-only and cancel argv need Claude Code flags verified from 2.1.322 and Codex
        multi_agent_v2 verified from 0.169.1; an unexpired record made with an older CLI must not stay routable."""
        records = [record("claude", version="2.1.281 (Claude Code)"), record("codex", version="codex-cli 0.158.0-alpha.7")]
        certified, excluded = registry.certified_runners(records, now=NOW)
        self.assertEqual(certified, {})
        reasons = {e["runner"]: e["reason"] for e in excluded}
        self.assertIn("older than the minimum 2.1.322", reasons["claude"])
        self.assertIn("re-certify", reasons["codex"])
        prerelease = [record("codex", version="codex-cli 0.169.1-alpha.2")]
        self.assertIn("0.169.1-alpha.2, older than the minimum 0.169.1",
                      registry.certified_runners(prerelease, now=NOW)[1][0]["reason"])
        records = [record("claude", version="2.1.322 (Claude Code)"), record("codex", version="codex-cli 0.169.1"),
                   record("gemini", version="0.1"), record("groq", version=None)]
        certified, excluded = registry.certified_runners(records, now=NOW)
        self.assertEqual(sorted(certified), ["claude", "codex", "gemini", "groq"], excluded)

    def test_policy_roles(self):
        self.assertNotIn("author", registry.get_profile("openrouter").roles)
        self.assertIn("fallback", registry.get_profile("openrouter").roles)
        self.assertFalse(registry.get_profile("groq").high_risk_ok)
        self.assertEqual(registry.get_profile("groq").classes, ("economical",))
        self.assertNotIn("economical", registry.get_profile("claude").classes)

    def test_model_family(self):
        self.assertEqual(registry.model_family("openrouter", "anthropic/some-model"), "anthropic")
        self.assertEqual(registry.model_family("groq", "gpt-oss-large"), "openai")
        self.assertEqual(registry.model_family("claude", None), "anthropic")
        self.assertEqual(registry.model_family("codex", "anything"), "openai")
        self.assertTrue(registry.model_family("groq", "zzz-unknown").startswith("unknown"))
        # The Kimi runner is retired (issue #84); hosted Kimi models keep their family.
        self.assertEqual(registry.model_family("groq", "kimi-k2-instruct"), "moonshot")
        self.assertEqual(registry.model_family("openrouter", "moonshotai/kimi-k2"), "moonshot")


if __name__ == "__main__":
    unittest.main()
