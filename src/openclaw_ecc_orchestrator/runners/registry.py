"""Runner registry: the only place runner names become routable profiles.

Retired runners (windsurf, pi, direct OpenAI API coding) have no profile and
are rejected with :class:`RetiredRunnerError` wherever a name is resolved,
so they cannot reach an active route through configuration or a forged
certification record. Uncertified runners are excluded, never shown as
degraded but available.
"""

from __future__ import annotations

import datetime as _dt
import re
from dataclasses import dataclass, field
from typing import Iterable, Mapping

from ..schemas import (RETIRED_PROVIDERS, is_retired, normalize_provider,
                       validate_certification_record)


# Oldest coding CLI version whose flags the adapters use (cli_adapters reads
# these). The subagent flags (--restricted, --tools, the Agent hook, --enable
# multi_agent_v2) were verified on Claude Code 2.1.322 and 2.1.345 and on
# codex-cli 0.169.1 and 0.178.0 (issue #70); the older pair is what the
# pipeline's Node install runs. To roll back, lower these and drop those flags.
MIN_CLI_VERSIONS = {"claude": (2, 1, 322), "codex": (0, 169, 1)}


def cli_version(text: object) -> tuple[int, ...] | None:
    """The first dotted version number in ``text`` (e.g. "2.1.345 (Claude Code)")."""
    match = re.search(r"(\d+)\.(\d+)(?:\.(\d+))?", text if isinstance(text, str) else "")
    if not match:
        return None
    return tuple(int(part) for part in match.groups() if part is not None)


def version_text(text: object) -> str:
    """The version as written, prerelease suffix included ("0.158.0-alpha.7")."""
    match = re.search(r"\d+\.\d+(?:\.\d+)?(?:-[0-9A-Za-z.]+)?", text if isinstance(text, str) else "")
    return match.group(0) if match else ""


def older_than(text: object, floor: tuple[int, ...] | None) -> bool:
    """True when ``text`` names a version below ``floor``; a prerelease of the
    floor itself ("0.169.1-alpha.2") counts as older. Unparseable text is not
    judged here (the installed check passes dev builds)."""
    found = cli_version(text)
    if not floor or not found:
        return False
    return found < floor or (found == floor and "-" in version_text(text))


class RetiredRunnerError(ValueError):
    """A retired runner or provider was requested."""


@dataclass(frozen=True)
class RunnerProfile:
    name: str
    provider: str
    family: str | None          # None: derive from the model id (hosting providers)
    kind: str                   # "coding_cli" | "api"
    classes: tuple[str, ...]    # capability classes this runner may author at
    roles: frozenset = field(default_factory=frozenset)
    review_classes: tuple[str, ...] = ()
    high_risk_ok: bool = True   # may author or review high-risk work
    model_source: str = "catalog"   # "catalog" (live discovery) | "cli" (policy aliases)
    conditional: str | None = None  # e.g. "large_context"
    default_cli_models: Mapping[str, str] = field(default_factory=dict)
    notes: str = ""


PROFILES: dict[str, RunnerProfile] = {
    "claude": RunnerProfile(
        name="claude", provider="claude", family="anthropic", kind="coding_cli",
        classes=("standard", "advanced"), review_classes=("standard", "advanced"),
        roles=frozenset({"author", "review", "coordination"}), model_source="cli",
        default_cli_models={"economical": "haiku", "standard": "sonnet", "advanced": "opus"},
        notes="haiku is for cheap coordination only; production enablement requires the "
              "CLI hang to be resolved, which the cancellation_timeout check evidences."),
    "codex": RunnerProfile(
        name="codex", provider="codex", family="openai", kind="coding_cli",
        classes=("economical", "standard", "advanced"),
        review_classes=("economical", "standard", "advanced"),
        roles=frozenset({"author", "review"}), model_source="cli",
        notes="subscription backed CLI; model aliases come from policy cli_models."),
    "gemini": RunnerProfile(
        name="gemini", provider="gemini", family="google", kind="api",
        classes=("economical", "standard", "advanced"),
        review_classes=("economical", "standard", "advanced"),
        roles=frozenset({"author", "review", "validation"}),
        notes="Gemini Flash class is the principal low-cost worker."),
    "groq": RunnerProfile(
        name="groq", provider="groq", family=None, kind="api",
        classes=("economical",), review_classes=("economical",),
        roles=frozenset({"author", "review", "validation"}), high_risk_ok=False,
        notes="low-risk tasks, test creation and validation; never alone for high-risk code."),
    "openrouter": RunnerProfile(
        name="openrouter", provider="openrouter", family=None, kind="api",
        classes=("economical", "standard", "advanced"),
        review_classes=("economical", "standard", "advanced"),
        roles=frozenset({"fallback", "review"}),
        notes="fallback and review only, pinned approved models and explicit data policy."),
    "kimi": RunnerProfile(
        name="kimi", provider="kimi", family="moonshot", kind="api",
        classes=("standard",), review_classes=("standard", "advanced"),
        roles=frozenset({"author", "review"}), conditional="large_context",
        notes="optional; only when certified and the context size warrants it. Reviews at advanced with "
              "the K3 reasoning model (TEAM-DELIVERY-v2 panels)."),
}

_FAMILY_HINTS = (
    ("anthropic/", "anthropic"), ("claude", "anthropic"),
    ("openai/", "openai"), ("gpt", "openai"), ("o1", "openai"), ("o3", "openai"),
    ("o4", "openai"), ("codex", "openai"),
    ("google/", "google"), ("gemini", "google"), ("gemma", "google"),
    ("meta-llama/", "meta"), ("llama", "meta"),
    ("moonshotai/", "moonshot"), ("kimi", "moonshot"), ("moonshot", "moonshot"),
    ("qwen/", "alibaba"), ("qwen", "alibaba"),
    ("deepseek", "deepseek"), ("mistralai/", "mistral"), ("mistral", "mistral"),
    ("mixtral", "mistral"), ("x-ai/", "xai"), ("grok", "xai"),
)


def _reject_retired(name: object) -> str:
    norm = normalize_provider(name)
    if is_retired(norm):
        raise RetiredRunnerError("runner is retired and must never be routed: %s" % norm)
    return norm


def get_profile(name: str) -> RunnerProfile:
    norm = _reject_retired(name)
    if norm not in PROFILES:
        raise KeyError("unknown runner: %s" % norm)
    return PROFILES[norm]


def build_registry(names: Iterable[str]) -> list[RunnerProfile]:
    """Resolve configured runner names; any retired name aborts the whole build."""
    return [get_profile(name) for name in names]


def model_family(runner: str, model_id: str | None) -> str:
    """Model family used for reviewer independence."""
    profile = get_profile(runner)
    if profile.family:
        return profile.family
    text = (model_id or "").strip().lower()
    for hint, family in _FAMILY_HINTS:
        if text.startswith(hint):
            return family
    if "/" in text:
        vendor = text.split("/", 1)[0]
        for hint, family in _FAMILY_HINTS:
            if vendor.startswith(hint.rstrip("/")):
                return family
    return "unknown:%s:%s" % (runner, text or "none")


def _parse_ts(value: object) -> float | None:
    if not isinstance(value, str):
        return None
    try:
        parsed = _dt.datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None:
        parsed = parsed.replace(tzinfo=_dt.timezone.utc)
    return parsed.timestamp()


def certified_runners(records: Iterable[Mapping], now: float) -> tuple[dict, list[dict]]:
    """Split certification records into ``{runner: record}`` and exclusions.

    Only valid, unexpired records with status ``certified`` for a known,
    non-retired runner survive. Everything else is excluded with a reason.
    """
    certified: dict[str, Mapping] = {}
    excluded: list[dict] = []
    for rec in records:
        runner = normalize_provider(rec.get("runner") if isinstance(rec, Mapping) else None)
        if not isinstance(rec, Mapping):
            excluded.append({"runner": "", "reason": "invalid record"})
            continue
        if runner in RETIRED_PROVIDERS or is_retired(rec.get("provider")):
            excluded.append({"runner": runner, "reason": "retired runner"})
            continue
        if runner not in PROFILES:
            excluded.append({"runner": runner, "reason": "unknown runner"})
            continue
        status = rec.get("status")
        if status != "certified":
            excluded.append({"runner": runner, "reason": "status %s" % status})
            continue
        report = validate_certification_record(dict(rec))
        if not report.ok:
            excluded.append({"runner": runner, "reason": "invalid record: %s"
                             % "; ".join(report.errors[:3])})
            continue
        expires = _parse_ts(rec.get("expires_at"))
        if expires is not None and expires <= now:
            excluded.append({"runner": runner, "reason": "certification expired"})
            continue
        # A record made with an older CLI predates flags the adapter now
        # passes; it must not stay routable until it expires (issue #70).
        floor = MIN_CLI_VERSIONS.get(runner)
        if older_than(rec.get("version"), floor):
            excluded.append({"runner": runner, "reason": "certified on %s %s, older than the minimum %s; "
                             "re-certify" % (runner, version_text(rec.get("version")), ".".join(map(str, floor)))})
            continue
        certified[runner] = rec
    return certified, excluded
