#!/usr/bin/env python3
"""Lint a requirements spec and report requirement-to-test traceability.

    python3 scripts/spec_lint.py [SPEC.md ...] [--root PATH] [--matrix] [--json]

Default spec: docs/sdd/SPEC.md. A requirement is a level-3 heading

    ### REQ-AREA-001 Short title

followed by ``Key: value`` lines. Required keys: ``Status`` (implemented,
planned or manual), ``Repo``, and a statement line starting with one of
``The``, ``When``, ``While``, ``If``, ``Where`` (EARS style) that contains
``shall``. ``implemented`` needs one or more ``Verify:`` anchors written
``path/to/test.py::Class`` or ``path/to/test.py::Class.method`` or
``path/to/test.py::function``; each must resolve to a real file and a
matching ``class``/``def`` in it. ``planned`` needs ``Unit:`` naming a work
unit id (see docs/sdd/plans). ``manual`` needs ``Evidence:``.

Read-only and stdlib-only: it parses text and never runs the tests.
Exit codes: 0 clean, 1 findings, 2 usage or I/O error.
"""

from __future__ import annotations

import argparse
import json
import pathlib
import re
import sys

REQ_HEADING = re.compile(r"^###\s+(REQ-[A-Z][A-Z0-9]*-\d{3})\s+(\S.*?)\s*$")
ANY_ID = re.compile(r"\bREQ-[A-Z][A-Z0-9]*-\d{3}\b")
FIELD = re.compile(r"^([A-Z][A-Za-z]+):\s*(.*)$")
STATUSES = ("implemented", "planned", "manual")
EARS_STARTS = ("The ", "When ", "While ", "If ", "Where ")
ANCHOR = re.compile(r"^([\w./-]+\.py)::([A-Za-z_]\w*)(?:\.([A-Za-z_]\w*))?$")


def _f(code, message, req=None):
    return {"code": code, "message": message, "id": req}


def parse(text):
    """Return (requirements, findings). Each requirement is a dict."""
    reqs, findings = [], []
    current = None
    for number, line in enumerate(text.splitlines(), 1):
        match = REQ_HEADING.match(line)
        if match:
            current = {
                "id": match.group(1),
                "title": match.group(2),
                "line": number,
                "fields": {},
                "statement": "",
            }
            reqs.append(current)
            continue
        if line.startswith("### REQ-"):
            findings.append(
                _f(
                    "spec.bad_id",
                    "line %d: requirement heading must look like "
                    "'### REQ-AREA-001 Title'" % number,
                )
            )
        if line.startswith("#"):
            current = None
            continue
        if current is None:
            continue
        field = FIELD.match(line)
        if field:
            current["fields"].setdefault(field.group(1), []).append(
                field.group(2).strip()
            )
        elif line.strip().startswith(EARS_STARTS) and not current["statement"]:
            current["statement"] = line.strip()
    return reqs, findings


def _resolves(root, anchor):
    """None when the anchor resolves, else the reason it does not."""
    match = ANCHOR.match(anchor)
    if not match:
        return "anchor %r is not path.py::Name or path.py::Class.method" % anchor
    path, first, second = match.groups()
    target = root / path
    if not target.is_file():
        return "test file %s does not exist" % path
    source = target.read_text(encoding="utf-8", errors="replace")
    if not re.search(r"^(?:class|def)\s+%s\b" % re.escape(first), source, re.M):
        return "%s has no class or function %s" % (path, first)
    if second and not re.search(r"^\s+def\s+%s\b" % re.escape(second), source, re.M):
        return "%s::%s has no method %s" % (path, first, second)
    return None


def plan_unit_ids(root):
    """Unit ids named in docs/sdd/plans/*.json, or None when there is no plans folder."""
    folder = pathlib.Path(root) / "docs" / "sdd" / "plans"
    if not folder.is_dir():
        return None
    ids = set()
    for plan in sorted(folder.glob("*.json")):
        try:
            doc = json.loads(plan.read_text(encoding="utf-8"))
        except (OSError, ValueError):
            continue
        for unit in doc.get("units", []) if isinstance(doc, dict) else []:
            if isinstance(unit, dict) and isinstance(unit.get("id"), str):
                ids.add(unit["id"])
    return ids


def lint(spec_text, root):
    reqs, findings = parse(spec_text)
    units = plan_unit_ids(root)
    seen = {}
    for req in reqs:
        rid, fields = req["id"], req["fields"]
        if rid in seen:
            findings.append(
                _f(
                    "spec.duplicate_id",
                    "%s is defined on lines %d and %d" % (rid, seen[rid], req["line"]),
                    rid,
                )
            )
        seen.setdefault(rid, req["line"])
        status = (fields.get("Status") or [""])[0]
        if status not in STATUSES:
            findings.append(
                _f(
                    "spec.status",
                    "Status must be one of %s, got %r" % ("/".join(STATUSES), status),
                    rid,
                )
            )
        if not fields.get("Repo"):
            findings.append(_f("spec.repo", "Repo is required", rid))
        if not req["statement"] or "shall" not in req["statement"]:
            findings.append(
                _f(
                    "spec.statement",
                    "needs an EARS statement (The/When/While/If/Where ... shall ...)",
                    rid,
                )
            )
        if status == "implemented":
            anchors = fields.get("Verify") or []
            if not anchors:
                findings.append(
                    _f(
                        "spec.verify_missing",
                        "an implemented requirement needs Verify:",
                        rid,
                    )
                )
            for anchor in anchors:
                reason = _resolves(root, anchor)
                if reason:
                    findings.append(_f("spec.verify_unresolved", reason, rid))
        elif status == "planned" and not fields.get("Unit"):
            findings.append(
                _f("spec.unit_missing", "a planned requirement needs Unit:", rid)
            )
        elif status == "planned" and units is not None:
            for unit in fields["Unit"]:
                if unit not in units:
                    findings.append(
                        _f(
                            "spec.unit_unknown",
                            "Unit %s is not in docs/sdd/plans/*.json" % unit,
                            rid,
                        )
                    )
        elif status == "manual" and not fields.get("Evidence"):
            findings.append(
                _f("spec.evidence_missing", "a manual requirement needs Evidence:", rid)
            )
    for ref in sorted(set(ANY_ID.findall(spec_text))):
        if ref not in seen:
            findings.append(
                _f("spec.dangling_ref", "%s is referenced but never defined" % ref, ref)
            )
    findings.sort(key=lambda f: (f["code"], f["id"] or "", f["message"]))
    return reqs, findings


def matrix(reqs):
    rows = ["| id | status | repo | verified by |", "|---|---|---|---|"]
    for req in reqs:
        fields = req["fields"]
        by = ", ".join(
            fields.get("Verify")
            or fields.get("Unit")
            or fields.get("Evidence")
            or ["none"]
        )
        rows.append(
            "| %s | %s | %s | %s |"
            % (
                req["id"],
                (fields.get("Status") or ["?"])[0],
                (fields.get("Repo") or ["?"])[0],
                by,
            )
        )
    return "\n".join(rows)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("specs", nargs="*")
    parser.add_argument(
        "--root", default=str(pathlib.Path(__file__).resolve().parents[1])
    )
    parser.add_argument("--matrix", action="store_true")
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)
    root = pathlib.Path(args.root)
    specs = args.specs or [str(root / "docs" / "sdd" / "SPEC.md")]
    all_findings, all_reqs = [], []
    for spec in specs:
        try:
            text = pathlib.Path(spec).read_text(encoding="utf-8")
        except OSError as exc:
            print("error: %s" % exc, file=sys.stderr)
            return 2
        reqs, findings = lint(text, root)
        all_reqs.extend(reqs)
        all_findings.extend(dict(f, spec=spec) for f in findings)
    if args.json:
        print(
            json.dumps(
                {
                    "ok": not all_findings,
                    "requirements": len(all_reqs),
                    "findings": all_findings,
                },
                indent=2,
                sort_keys=True,
            )
        )
    else:
        if args.matrix:
            print(matrix(all_reqs))
        for f in all_findings:
            print(
                "%s: %s %s: %s" % (f["spec"], f["code"], f["id"] or "-", f["message"])
            )
        print("%d requirements, %d findings" % (len(all_reqs), len(all_findings)))
    return 1 if all_findings else 0


if __name__ == "__main__":
    sys.exit(main())
