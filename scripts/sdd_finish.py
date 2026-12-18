#!/usr/bin/env python3
"""Finish the manual steps after the SDD implementation branches were pushed.

    python3 scripts/sdd_finish.py status
    python3 scripts/sdd_finish.py push            [--apply]
    python3 scripts/sdd_finish.py open-prs        [--apply]
    python3 scripts/sdd_finish.py launchd-hourly  [--apply]
    python3 scripts/sdd_finish.py launchd-gh-command [--ecc-checkout PATH] [--apply]
    python3 scripts/sdd_finish.py update-checkouts [--apply]
    python3 scripts/sdd_finish.py cleanup         [--apply]

Every command except status is a dry run until you add --apply. Nothing here
merges a pull request, force pushes, or edits a main branch except a fast
forward of a clean main checkout after its branch was merged on GitHub.
Standard library only. All commands take --root DIR (default
~/Documents/GitHub).

Exit codes: 0 done or nothing to do, 1 a step failed or was refused, 2 usage.
"""

from __future__ import annotations

import argparse
import datetime
import os
import pathlib
import shutil
import subprocess
import sys

OWNER = "kennylhilljr"
BRANCH = "sdd/spec-implementation"
ORCHESTRATOR = "openclaw-ecc-orchestrator"
# repo -> (branch, worktree path relative to the repo, PR title, PR body)
REPOS = {
    ORCHESTRATOR: (
        "worktree-openclaw-sdd-improvements",
        ".claude/worktrees/openclaw-sdd-improvements",
        "SDD spec, plans, spec lint and vacuous acceptance lint",
        "Adds docs/sdd (recommendations, spec, plans), scripts/spec_lint.py, the "
        "acceptance.vacuous plan lint finding, optional spec_refs on work units with "
        "plan_lint --spec, and a bridge that runs the 18 plan lint tests under unittest.\n\n"
        "Full suite: 1156 to 1189 tests, same failing set as before (sandbox ps limits).",
    ),
    "ecc-customization": (
        BRANCH,
        ".claude/worktrees/sdd-implementation",
        "SDD: drift report, templates, spec-lint, drain dead letter, pins, Linux CI",
        "Units ECC-01, 02, 03, 05, 06, 07 and 08. ECC-04 was skipped on purpose.\n\n"
        "ECC-08 changes a workflow file, so pushing it needs a token with the workflow scope.",
    ),
    "agent-control-plane-infra": (
        BRANCH,
        ".claude/worktrees/sdd-implementation",
        "SDD: spec and TODO lint, ids, decision records",
        "Units INF-01 to INF-06.",
    ),
    "issue-worker-bots": (
        BRANCH,
        ".claude/worktrees/sdd-implementation",
        "SDD: stall alerts, backoff, events log, red at base gate, scope check",
        "Units IWB-01 to IWB-07. The new gates can be turned off with "
        "require_red_at_merge and require_criteria.",
    ),
    "pr-review-bots": (
        BRANCH,
        ".claude/worktrees/sdd-implementation",
        "SDD: reviewer sees the issue, done markers, failure alerts, alert fallback",
        "Units PRB-01 to PRB-03 and the prbot half of IWB-06.",
    ),
}
# Work nobody has reviewed. push and open-prs skip these unless --include-unreviewed.
UNREVIEWED = {"agent-control-plane-infra"}
# installed polling job -> the event driven queue job that must be loaded first
HOURLY = {
    "com.kennylhilljr.prbot-watch": "com.kennylhilljr.prbot-watch-queue",
    "com.kennylhilljr.issue-intake": "com.kennylhilljr.issue-intake-queue",
}


class Runner:
    """Runs commands. Mutating ones run only with apply; otherwise they are printed."""

    def __init__(self, apply: bool):
        self.apply = apply
        self.log: list[tuple[list[str], bool]] = []

    def run(self, args, mutating=False):
        args = [str(a) for a in args]
        self.log.append((args, mutating))
        if mutating and not self.apply:
            print("  [dry run] would run: " + " ".join(args))
            return subprocess.CompletedProcess(args, 0, "", "")
        try:
            return subprocess.run(args, capture_output=True, text=True, timeout=300)
        except (OSError, subprocess.SubprocessError) as exc:
            return subprocess.CompletedProcess(args, 127, "", str(exc))


def say(text=""):
    print(text)


def last_line(out, default="unknown"):
    lines = (out.stderr or out.stdout or "").strip().splitlines()
    return lines[-1] if lines else default


def repo_paths(root, name):
    branch, rel, _, _ = REPOS[name]
    main = pathlib.Path(root) / name
    return main, main / rel, branch


def git(run, cwd, *args, mutating=False):
    return run.run(["git", "-C", cwd, *args], mutating=mutating)


def remote_sha(run, cwd, branch):
    out = git(run, cwd, "ls-remote", "--heads", "origin", branch)
    if out.returncode != 0 or not out.stdout.strip():
        return None
    return out.stdout.split()[0]


def local_sha(run, cwd):
    out = git(run, cwd, "rev-parse", "HEAD")
    return out.stdout.strip() if out.returncode == 0 else None


def is_merged(run, main, sha):
    """True when sha is an ancestor of origin/main in the main checkout."""
    if not sha:
        return False
    return (
        git(run, main, "merge-base", "--is-ancestor", sha, "origin/main").returncode
        == 0
    )


def plist_interval(run, path):
    out = run.run(["plutil", "-extract", "StartInterval", "raw", path])
    try:
        return int(out.stdout.strip())
    except ValueError:
        return None


def agent_dir():
    return pathlib.Path.home() / "Library" / "LaunchAgents"


def loaded(run, label):
    return (
        run.run(["launchctl", "print", "gui/%d/%s" % (os.getuid(), label)]).returncode
        == 0
    )


def backup(path):
    folder = pathlib.Path.home() / ".local" / "state" / "sdd-finish" / "backups"
    folder.mkdir(parents=True, exist_ok=True)
    stamp = datetime.datetime.now().strftime("%Y%m%d-%H%M%S")
    target = folder / ("%s.%s" % (pathlib.Path(path).name, stamp))
    shutil.copy2(path, target)
    return target


def reload_job(run, label, path):
    domain = "gui/%d" % os.getuid()
    run.run(["launchctl", "bootout", "%s/%s" % (domain, label)], mutating=True)
    return run.run(["launchctl", "bootstrap", domain, path], mutating=True)


def cmd_status(run, root, args):
    say("Branches and remotes")
    for name in REPOS:
        main, wt, branch = repo_paths(root, name)
        if not wt.is_dir():
            say("  %-26s no worktree at %s" % (name, wt))
            continue
        local, remote = local_sha(run, wt), remote_sha(run, wt, branch)
        dirty = bool(git(run, wt, "status", "--porcelain").stdout.strip())
        if remote is None:
            state = "NOT PUSHED (or remote unreachable)"
        elif remote == local:
            state = "pushed, in sync"
        else:
            state = "local differs from remote, run: push"
        merged = is_merged(run, main, local)
        say(
            "  %-26s %s %s%s%s"
            % (
                name,
                (local or "?")[:7],
                state,
                ", merged to origin/main" if merged else "",
                ", DIRTY" if dirty else "",
            )
        )
    say()
    say("Installed launchd jobs (StartInterval seconds)")
    for label, queue in HOURLY.items():
        path = agent_dir() / (label + ".plist")
        if not path.exists():
            say("  %-34s not installed" % label)
            continue
        say(
            "  %-34s %s, queue job %s"
            % (
                label,
                plist_interval(run, path),
                "loaded" if loaded(run, queue) else "NOT loaded",
            )
        )
    return 0


def skipped(name, args):
    if name in UNREVIEWED and not args.include_unreviewed:
        say("%s: skipped, its commits were never reviewed (add --include-unreviewed)" % name)
        return True
    return False


def cmd_push(run, root, args):
    failed = 0
    for name in REPOS:
        main, wt, branch = repo_paths(root, name)
        if not wt.is_dir() or skipped(name, args):
            continue
        local, remote = local_sha(run, wt), remote_sha(run, wt, branch)
        if local and local == remote:
            continue
        say("%s: pushing %s (%s)" % (name, branch, (local or "?")[:7]))
        out = git(run, wt, "push", "origin", "HEAD:refs/heads/" + branch, mutating=True)
        if out.returncode != 0:
            failed += 1
            say("  failed: " + last_line(out))
            if "workflow" in (out.stderr + out.stdout):
                say(
                    "  GitHub wants the workflow scope. Run: gh auth refresh -s workflow"
                )
                say("  then run this command again.")
    return 1 if failed else 0


def cmd_open_prs(run, root, args):
    failed = 0
    for name, (branch, _, title, body) in REPOS.items():
        main, wt, _ = repo_paths(root, name)
        if not wt.is_dir() or skipped(name, args):
            continue
        if remote_sha(run, wt, branch) is None:
            say(
                "%s: branch %s is not on the remote, skipping (run push first)"
                % (name, branch)
            )
            continue
        slug = "%s/%s" % (OWNER, name)
        existing = run.run(
            [
                "gh",
                "pr",
                "list",
                "-R",
                slug,
                "--head",
                branch,
                "--state",
                "all",
                "--json",
                "url",
                "--jq",
                ".[0].url",
            ]
        )
        if existing.stdout.strip():
            say("%s: pull request already exists: %s" % (name, existing.stdout.strip()))
            continue
        say("%s: opening a draft pull request" % name)
        out = run.run(
            [
                "gh",
                "pr",
                "create",
                "-R",
                slug,
                "--draft",
                "--base",
                "main",
                "--head",
                branch,
                "--title",
                title,
                "--body",
                body,
            ],
            mutating=True,
        )
        if out.returncode != 0:
            failed += 1
            say("  failed: " + last_line(out))
        elif out.stdout.strip():
            say("  " + out.stdout.strip())
    return 1 if failed else 0


def cmd_launchd_hourly(run, root, args):
    failed = 0
    for label, queue in HOURLY.items():
        path = agent_dir() / (label + ".plist")
        if not path.exists():
            say("%s: not installed, nothing to do" % label)
            continue
        current = plist_interval(run, path)
        if current == 3600:
            say("%s: already hourly" % label)
            continue
        if not loaded(run, queue):
            failed += 1
            say(
                "%s: refused. The queue job %s is not loaded, so event delivery is not "
                "covered. Install it first." % (label, queue)
            )
            continue
        say("%s: StartInterval %s -> 3600" % (label, current))
        saved = backup(path) if run.apply else None
        if saved:
            say("  backup: %s" % saved)
        run.run(
            ["plutil", "-replace", "StartInterval", "-integer", "3600", path],
            mutating=True,
        )
        if run.apply and run.run(["plutil", "-lint", path]).returncode != 0:
            shutil.copy2(saved, path)
            failed += 1
            say("  the edited plist did not lint, restored the backup")
            continue
        if reload_job(run, label, str(path)).returncode != 0:
            failed += 1
            say("  reload failed; roll back with: cp %s %s" % (saved, path))
    return 1 if failed else 0


def cmd_launchd_gh_command(run, root, args):
    checkout = pathlib.Path(args.ecc_checkout).expanduser()
    tool = checkout / "lib" / "ecctools.py"
    label = "com.kennylhilljr.openclaw-gh-command"
    path = agent_dir() / (label + ".plist")
    out = run.run([sys.executable, str(tool), "render-plist"])
    if out.returncode != 0 or not out.stdout.strip():
        say(
            "render-plist is not available in %s. Merge the ecc-customization pull request "
            "and update that checkout first." % checkout
        )
        return 1
    rendered = out.stdout
    if path.exists() and path.read_text() == rendered:
        say("%s: installed plist already matches the template" % label)
        return 0
    say("%s: installed plist differs from the rendered template" % label)
    if not run.apply:
        say(
            "  [dry run] would write %d bytes to %s and reload the job"
            % (len(rendered), path)
        )
        return 0
    if path.exists():
        say("  backup: %s" % backup(path))
    path.write_text(rendered)
    if run.run(["plutil", "-lint", str(path)]).returncode != 0:
        say("  the rendered plist did not lint; restore it from the backup above")
        return 1
    return 1 if reload_job(run, label, str(path)).returncode != 0 else 0


def cmd_update_checkouts(run, root, args):
    failed = 0
    for name in REPOS:
        main, wt, branch = repo_paths(root, name)
        if not (main / ".git").exists():
            continue
        git(run, main, "fetch", "origin")
        sha = local_sha(run, wt) if wt.is_dir() else None
        if not is_merged(run, main, sha):
            say(
                "%s: branch not merged into origin/main yet, leaving the checkout alone"
                % name
            )
            continue
        current = git(run, main, "branch", "--show-current").stdout.strip()
        dirty = bool(git(run, main, "status", "--porcelain").stdout.strip())
        if current != "main" or dirty:
            failed += 1
            say(
                "%s: refused, checkout is on %r%s"
                % (name, current, " with changes" if dirty else "")
            )
            continue
        say("%s: fast forwarding main" % name)
        out = git(run, main, "merge", "--ff-only", "origin/main", mutating=True)
        if out.returncode != 0:
            failed += 1
            say("  failed: " + last_line(out))
    return 1 if failed else 0


def cmd_cleanup(run, root, args):
    failed = 0
    for name in REPOS:
        main, wt, branch = repo_paths(root, name)
        if not wt.is_dir():
            continue
        git(run, main, "fetch", "origin")
        if not is_merged(run, main, local_sha(run, wt)):
            say("%s: branch not merged, keeping the worktree" % name)
            continue
        say("%s: removing worktree and local branch" % name)
        a = git(run, main, "worktree", "remove", str(wt), mutating=True)
        b = git(run, main, "branch", "-d", branch, mutating=True)
        if a.returncode or b.returncode:
            failed += 1
            say("  not removed: " + last_line(a if a.returncode else b))
    return 1 if failed else 0


COMMANDS = {
    "status": cmd_status,
    "push": cmd_push,
    "open-prs": cmd_open_prs,
    "launchd-hourly": cmd_launchd_hourly,
    "launchd-gh-command": cmd_launchd_gh_command,
    "update-checkouts": cmd_update_checkouts,
    "cleanup": cmd_cleanup,
}


def main(argv=None, runner=None):
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("command", choices=sorted(COMMANDS))
    parser.add_argument(
        "--apply", action="store_true", help="do it; the default is a dry run"
    )
    parser.add_argument(
        "--include-unreviewed",
        action="store_true",
        help="also push or open a pull request for unreviewed work",
    )
    parser.add_argument(
        "--root", default=str(pathlib.Path.home() / "Documents" / "GitHub")
    )
    parser.add_argument(
        "--ecc-checkout",
        default=None,
        help="main checkout of ecc-customization (launchd-gh-command)",
    )
    try:
        args = parser.parse_args(argv)
    except SystemExit as exc:
        return 0 if exc.code == 0 else 2
    if not args.ecc_checkout:
        args.ecc_checkout = str(pathlib.Path(args.root) / "ecc-customization")
    run = runner or Runner(args.apply)
    if args.command != "status" and not args.apply:
        say("Dry run: nothing will change. Add --apply to do it.\n")
    return COMMANDS[args.command](run, args.root, args)


if __name__ == "__main__":
    sys.exit(main())
