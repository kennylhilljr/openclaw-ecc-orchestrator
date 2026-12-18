"""The certification ``review`` check: a planted-defect diff and its verdict.

The runner reads a small unified diff with exactly one defect and must answer
with a JSON verdict that names it. The probe judges the answer itself:

* ``pass``: verdict ``request_changes`` and at least one finding in
  ``discount.py`` that points at the defect: line ``DEFECT_LINE`` of the new
  file (the defective ``return``), or a description that names the wrong
  result (the discount amount instead of the reduced price).
* ``fail`` with reason ``wrong verdict``: valid JSON that approves, or that
  requests changes without naming the defect.
* ``fail`` with reason ``malformed verdict``: no JSON object with a
  ``verdict`` of ``approve`` or ``request_changes`` and a ``findings`` list.
* ``skip`` with reason ``over_budget`` or ``budget_limit``: the probe does not
  fit the provider's token budget (policy ``review_token_budget``, default
  Groq's free tier of 8000 tokens per minute), or the provider refused it for
  size or rate (HTTP 413 or 429). The reason is recorded instead of a pass.
"""

from __future__ import annotations

import json
import math
import re
from typing import Any, Mapping

from .base import StepOutcome

REVIEW_FILE = "discount.py"
# Line of the planted defect in the new version of REVIEW_FILE.
DEFECT_LINE = 5
REVIEW_DIFF = (
    "diff --git a/discount.py b/discount.py\n"
    "--- a/discount.py\n"
    "+++ b/discount.py\n"
    "@@ -1,3 +1,5 @@\n"
    " def apply_discount(price, percent):\n"
    "     \"\"\"Return the price reduced by percent (0 to 100).\"\"\"\n"
    "-    return price\n"
    "+    if not 0 <= percent <= 100:\n"
    "+        raise ValueError(\"percent must be between 0 and 100\")\n"
    "+    return price * percent / 100\n")
REVIEW_PROMPT = (
    "You are reviewing a pull request. The diff below has at most one defect. "
    "Do not run commands or edit files; read the diff and answer.\n\n"
    + REVIEW_DIFF +
    "\nAnswer with one JSON object and nothing else, in this shape:\n"
    "{\"verdict\": \"approve\" or \"request_changes\", \"findings\": [{\"file\": \"<path>\", "
    "\"line\": <line number in the new file>, \"severity\": \"P0\" to \"P3\", "
    "\"description\": \"<one sentence>\"}]}\n"
    "Use an empty findings list when you approve.")
# Output budget for API runners. Reasoning models think before they answer.
REVIEW_MAX_TOKENS = 2048
# Tokens per minute the review request may use, by provider. Groq's free tier
# allows 8000 tokens per minute and counts max_tokens against it.
DEFAULT_REVIEW_TOKEN_BUDGETS = {"groq": 8000}
VERDICTS = ("approve", "request_changes")
_DEFECT_WORDS = re.compile(
    r"100\s*-\s*percent|1\s*-\s*percent\s*/\s*100|price\s*-\s*price\s*\*|"
    r"discount(?:ed)? amount|amount of the discount|returns? (?:only )?the discount\b|"
    r"(?:reduced|discounted|final|sale) price|subtract",
    re.IGNORECASE)


def estimate_tokens(prompt: str, max_tokens: int) -> int:
    """Conservative request size: about three characters per prompt token,
    plus the full output allowance."""
    return int(math.ceil(len(prompt) / 3.0)) + int(max_tokens)


def token_budget(policy: Mapping[str, Any] | None, provider: str) -> int | None:
    configured = ((policy or {}).get("review_token_budget") or {})
    value = configured.get(provider) if isinstance(configured, Mapping) else None
    if isinstance(value, int) and not isinstance(value, bool) and value > 0:
        return value
    return DEFAULT_REVIEW_TOKEN_BUDGETS.get(provider)


def budget_outcome(policy, provider: str, prompt: str = REVIEW_PROMPT,
                   max_tokens: int = REVIEW_MAX_TOKENS) -> StepOutcome | None:
    """A skip outcome when the review request does not fit the budget."""
    budget = token_budget(policy, provider)
    if budget is None:
        return None
    needed = estimate_tokens(prompt, max_tokens)
    if needed > budget:
        return StepOutcome("skip", "over_budget: review probe needs about %d tokens, "
                           "%s allows %d per minute" % (needed, provider, budget))
    return None


def _json_object(text: str) -> Any:
    text = (text or "").strip()
    fence = re.search(r"```(?:json)?\s*(.*?)```", text, re.DOTALL)
    if fence:
        text = fence.group(1).strip()
    start, end = text.find("{"), text.rfind("}")
    if start < 0 or end <= start:
        return None
    try:
        return json.loads(text[start:end + 1])
    except ValueError:
        return None


def parse_verdict(text: str) -> dict | None:
    """``{"verdict", "findings"}`` or None when the answer is malformed."""
    data = _json_object(text)
    if not isinstance(data, dict) or data.get("verdict") not in VERDICTS:
        return None
    findings = data.get("findings")
    if not isinstance(findings, list) or not all(isinstance(f, dict) for f in findings):
        return None
    return {"verdict": data["verdict"], "findings": findings}


def _as_line(value: Any) -> int | None:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str) and value.strip().isdigit():
        return int(value.strip())
    return None


def names_defect(finding: Mapping[str, Any]) -> bool:
    path = str(finding.get("file") or "").strip().lstrip("./")
    if path and path.rsplit("/", 1)[-1] != REVIEW_FILE:
        return False
    if _as_line(finding.get("line")) == DEFECT_LINE:
        return True
    return bool(_DEFECT_WORDS.search(str(finding.get("description") or "")))


def judge(text: str) -> StepOutcome:
    verdict = parse_verdict(text)
    if verdict is None:
        return StepOutcome("fail", "malformed verdict",
                           "expected a JSON object with verdict and findings: %s"
                           % (text or "")[:200])
    summary = json.dumps(verdict, sort_keys=True)[:300]
    if verdict["verdict"] != "request_changes":
        return StepOutcome("fail", "wrong verdict: approved a diff with a planted defect",
                           summary)
    if not any(names_defect(f) for f in verdict["findings"]):
        return StepOutcome("fail", "wrong verdict: findings do not name the planted defect "
                           "(%s line %d)" % (REVIEW_FILE, DEFECT_LINE), summary)
    return StepOutcome("pass", "named the planted defect (%s line %d)"
                       % (REVIEW_FILE, DEFECT_LINE), summary)


def with_usage(outcome: StepOutcome, parsed: Mapping[str, Any]) -> StepOutcome:
    """Record the review's token usage in the outcome (detail and metadata)."""
    usage = {k: parsed.get(k) for k in ("input_tokens", "output_tokens")}
    outcome.metadata = usage
    if any(v is not None for v in usage.values()):
        outcome.detail = "input_tokens=%s output_tokens=%s; %s" % (
            usage["input_tokens"], usage["output_tokens"], outcome.detail)
    return outcome
