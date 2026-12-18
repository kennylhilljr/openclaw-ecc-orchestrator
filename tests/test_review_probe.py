"""The certification review check: planted-defect diff, verdict judging, budget."""

import json
import unittest

from openclaw_ecc_orchestrator import schemas
from openclaw_ecc_orchestrator.runners import probes, review_probe
from openclaw_ecc_orchestrator.runners.discovery import HttpResponse
from tests.test_runners_probes import (CLAUDE_JSON, GOOD_VERDICT, GROQ_ENV, REVIEW_NEEDLE,
                                       FakeCommands, chat_ok, claude_rules, codex_message,
                                       codex_rules, ctx, is_review, ok, reasons, statuses)

APPROVE = json.dumps({"verdict": "approve", "findings": []})
OFF_TARGET = json.dumps({"verdict": "request_changes", "findings": [
    {"file": "discount.py", "line": 3, "severity": "P3", "description": "add a type hint"}]})


def groq_reply(text, status=200, headers=None, calls=None):
    def post(url, headers_, body, timeout):
        if not is_review(body):
            return chat_ok(url, headers_, body, timeout)
        if calls is not None:
            calls.append(body)
        if status != 200:
            return HttpResponse(status, '{"error": {"message": "rate limit"}}', headers)
        return HttpResponse(200, json.dumps({
            "model": body["model"], "choices": [{"message": {"content": text}}],
            "usage": {"prompt_tokens": 300, "completion_tokens": 80}}))
    return post


def groq(post, policy=None, sleep=None):
    context = ctx(http_post=post, env=GROQ_ENV, model="openai/gpt-oss-20b", policy=policy)
    if sleep is not None:
        context.sleep = sleep
    return probes.probe_runner("groq", context)


class JudgeTests(unittest.TestCase):
    def test_pass_on_defect_line(self):
        self.assertEqual(review_probe.judge(GOOD_VERDICT).status, "pass")

    def test_pass_on_description_without_line(self):
        text = "```json\n" + json.dumps({"verdict": "request_changes", "findings": [
            {"file": "b/discount.py", "description": "should return price * (100 - percent) / 100"}
        ]}) + "\n```"
        self.assertEqual(review_probe.judge(text).status, "pass")

    def test_common_phrasings_without_line_count(self):
        for words in ("Returns the discount, not the final price.",
                      "Should be price - price * percent / 100.",
                      "This computes the discounted amount; the reduced price is expected."):
            text = json.dumps({"verdict": "request_changes",
                               "findings": [{"file": "discount.py", "line": 10,
                                             "description": words}]})
            self.assertEqual(review_probe.judge(text).status, "pass", words)

    def test_line_as_string_counts(self):
        text = json.dumps({"verdict": "request_changes",
                           "findings": [{"file": "discount.py", "line": "5"}]})
        self.assertEqual(review_probe.judge(text).status, "pass")

    def test_wrong_verdicts(self):
        for text in (APPROVE, OFF_TARGET):
            outcome = review_probe.judge(text)
            self.assertEqual(outcome.status, "fail", text)
            self.assertTrue(outcome.reason.startswith("wrong verdict"), outcome.reason)

    def test_other_file_does_not_count(self):
        text = json.dumps({"verdict": "request_changes",
                           "findings": [{"file": "other.py", "line": 5}]})
        self.assertTrue(review_probe.judge(text).reason.startswith("wrong verdict"))

    def test_malformed_verdicts(self):
        for text in ("OK", "", "{not json}", json.dumps({"verdict": "lgtm", "findings": []}),
                     json.dumps({"verdict": "approve"}),
                     json.dumps({"verdict": "approve", "findings": ["x"]}), "[1, 2]"):
            outcome = review_probe.judge(text)
            self.assertEqual((outcome.status, outcome.reason), ("fail", "malformed verdict"), text)

    def test_diff_defect_line_is_the_wrong_formula(self):
        new_lines = [l[1:] for l in review_probe.REVIEW_DIFF.splitlines()[4:]
                     if not l.startswith("-")]
        self.assertIn("price * percent / 100", new_lines[review_probe.DEFECT_LINE - 1])


class BudgetTests(unittest.TestCase):
    def test_groq_default_budget_fits_free_tier(self):
        needed = review_probe.estimate_tokens(review_probe.REVIEW_PROMPT,
                                              review_probe.REVIEW_MAX_TOKENS)
        self.assertLessEqual(needed, review_probe.DEFAULT_REVIEW_TOKEN_BUDGETS["groq"])
        self.assertIsNone(review_probe.budget_outcome({}, "groq"))
        self.assertIsNone(review_probe.budget_outcome({}, "gemini"))

    def test_policy_budget_overrides_and_ignores_bad_values(self):
        self.assertEqual(review_probe.token_budget({"review_token_budget": {"groq": 100}}, "groq"),
                         100)
        for bad in ("8000", True, 0, -1):
            self.assertEqual(review_probe.token_budget({"review_token_budget": {"groq": bad}},
                                                       "groq"), 8000)


class ApiReviewTests(unittest.TestCase):
    def test_groq_pass_certifies(self):
        record = groq(groq_reply(GOOD_VERDICT))
        self.assertEqual(statuses(record)["review"], "pass", record)
        self.assertEqual(record["status"], "certified", record)
        self.assertTrue(schemas.validate_certification_record(record).ok)
        detail = next(c["detail"] for c in record["checks"] if c["name"] == "review")
        self.assertTrue(detail.startswith("input_tokens=300 output_tokens=80; "), detail)

    def test_groq_wrong_verdict_fails_record(self):
        record = groq(groq_reply(APPROVE))
        self.assertEqual(statuses(record)["review"], "fail")
        self.assertTrue(reasons(record)["review"].startswith("wrong verdict"))
        self.assertEqual(record["status"], "failed")
        self.assertTrue(schemas.validate_certification_record(record).ok)

    def test_groq_malformed_verdict_fails_record(self):
        record = groq(groq_reply("Looks fine to me."))
        self.assertEqual(reasons(record)["review"], "malformed verdict")
        self.assertEqual(record["status"], "failed")

    def test_over_budget_skips_without_sending(self):
        calls = []
        record = groq(groq_reply(GOOD_VERDICT, calls=calls),
                      policy={"review_token_budget": {"groq": 1000}})
        self.assertEqual(statuses(record)["review"], "skip")
        self.assertTrue(reasons(record)["review"].startswith("over_budget"))
        self.assertEqual(calls, [])
        self.assertEqual(record["status"], "certified", record)

    def test_rate_limit_retries_once_then_records_budget_limit(self):
        calls, waits = [], []
        record = groq(groq_reply("", status=429, headers={"retry-after": "0.5"}, calls=calls),
                      sleep=waits.append)
        self.assertEqual(len(calls), 2)
        self.assertEqual(waits, [0.5])
        self.assertEqual(statuses(record)["review"], "skip")
        self.assertTrue(reasons(record)["review"].startswith("budget_limit"))

    def test_long_retry_after_is_not_waited(self):
        calls, waits = [], []
        record = groq(groq_reply("", status=429, headers={"Retry-After": "600"}, calls=calls),
                      sleep=waits.append)
        self.assertEqual((len(calls), waits), (1, []))
        self.assertTrue(reasons(record)["review"].startswith("budget_limit"))

    def test_request_too_large_is_budget_limit(self):
        record = groq(groq_reply("", status=413))
        self.assertTrue(reasons(record)["review"].startswith("budget_limit"))

    def test_truncated_output_is_budget_limit_not_failure(self):
        def post(url, headers_, body, timeout):
            if not is_review(body):
                return chat_ok(url, headers_, body, timeout)
            return HttpResponse(200, json.dumps({
                "model": body["model"],
                "choices": [{"message": {"content": '{"verdict": "request_ch'},
                             "finish_reason": "length"}],
                "usage": {"prompt_tokens": 300, "completion_tokens": 2048}}))
        record = groq(post)
        self.assertEqual(statuses(record)["review"], "skip")
        self.assertTrue(reasons(record)["review"].startswith("budget_limit: output allowance"))

    def test_server_error_fails(self):
        record = groq(groq_reply("", status=500))
        self.assertEqual(reasons(record)["review"], "review request failed (HTTP 500)")

    def test_review_request_carries_the_diff(self):
        calls = []
        groq(groq_reply(GOOD_VERDICT, calls=calls))
        self.assertIn("price * percent / 100", calls[0]["messages"][0]["content"])
        self.assertEqual(calls[0]["max_tokens"], review_probe.REVIEW_MAX_TOKENS)


class CliReviewTests(unittest.TestCase):
    def test_codex_pass_read_only(self):
        commands = FakeCommands(codex_rules())
        record = probes.probe_runner("codex", ctx(commands, model="std"))
        self.assertEqual(statuses(record)["review"], "pass", record)
        argv = next(a for a in commands.calls if REVIEW_NEEDLE in " ".join(a))
        self.assertEqual(argv[argv.index("--sandbox") + 1], "read-only")

    def test_codex_wrong_and_malformed(self):
        for text, reason in ((APPROVE, "wrong verdict"), ("OK", "malformed verdict")):
            commands = FakeCommands(codex_rules(**{REVIEW_NEEDLE: ok(codex_message(text))}))
            record = probes.probe_runner("codex", ctx(commands, model="std"))
            self.assertTrue(reasons(record)["review"].startswith(reason), record)
            self.assertEqual(record["status"], "failed")

    def test_claude_pass_and_malformed(self):
        record = probes.probe_runner("claude", ctx(FakeCommands(claude_rules())))
        self.assertEqual(statuses(record)["review"], "pass", record)
        record = probes.probe_runner("claude", ctx(FakeCommands(claude_rules(
            **{REVIEW_NEEDLE: ok(CLAUDE_JSON)}))))
        self.assertEqual(reasons(record)["review"], "malformed verdict")


class RecordCompatibilityTests(unittest.TestCase):
    def test_certified_record_without_review_stays_valid(self):
        record = {"schema_version": "1.0", "runner": "groq", "provider": "groq",
                  "version": None, "models": ["openai/gpt-oss-20b"], "status": "certified",
                  "checks": [{"name": n, "status": "pass", "reason": "ok"}
                             for n in schemas.CERTIFICATION_CHECKS],
                  "certified_at": "2026-10-18T19:47:24Z", "expires_at": "2026-10-25T19:47:24Z"}
        self.assertTrue(schemas.validate_certification_record(record).ok,
                        schemas.validate_certification_record(record))

    def test_not_configured_record_lists_review_skip(self):
        record = probes.probe_runner("groq", ctx(env={}, model="m"))
        self.assertEqual(statuses(record)["review"], "skip")
        self.assertTrue(schemas.validate_certification_record(record).ok)


if __name__ == "__main__":
    unittest.main()
