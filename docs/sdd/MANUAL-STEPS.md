# Manual steps after the SDD implementation

Everything the agents could do is committed on feature branches. These steps need your credentials or your decision, so they were left for you. `scripts/sdd_finish.py` does each one for you. Every command is a dry run until you add `--apply`, and nothing in it merges a pull request.

Run all commands from the orchestrator worktree:

```sh
cd ~/Documents/GitHub/openclaw-ecc-orchestrator/.claude/worktrees/openclaw-sdd-improvements
```

## 1. Check where things stand

```sh
python3 scripts/sdd_finish.py status
```

It lists each repo's branch, whether the remote matches, whether the branch is already in `origin/main`, and the polling interval of the installed launchd jobs. Run it in a normal terminal. Inside a sandbox, `launchctl` can look empty and the queue jobs may show as not loaded when they are.

## 2. Push the branches that are not on GitHub

ecc-customization has one local commit (ECC-08, the Linux CI workflow) that GitHub rejected, because the bot app lacks the `workflows` permission. Your own login can push it once it has the scope:

```sh
gh auth refresh -s workflow
python3 scripts/sdd_finish.py push --apply
```

If you prefer to do it by hand:

```sh
git -C ~/Documents/GitHub/ecc-customization/.claude/worktrees/sdd-implementation push origin HEAD:refs/heads/sdd/spec-implementation
```

## 3. Open draft pull requests

```sh
python3 scripts/sdd_finish.py open-prs --apply
```

This opens one draft pull request per repo and skips any that already has one. Review and merge them yourself. Suggested order: pr-review-bots, issue-worker-bots, ecc-customization, then the orchestrator.

## 4. Decide about agent-control-plane-infra

The agent for INF-01 to INF-06 was stopped before it finished. Its commit sits in a local worktree and nobody has reviewed it, so `push` and `open-prs` skip it. Read it first:

```sh
git -C ~/Documents/GitHub/agent-control-plane-infra/.claude/worktrees/sdd-implementation log --stat main..HEAD
```

To publish it anyway, add `--include-unreviewed` to the push and open-prs commands. To finish the work, ask for INF-01 to INF-06 to be resumed.

## 5. After merging, update the installed checkouts

The launchd jobs run code from the main checkouts, so new behavior is live only after those checkouts have the merged code:

```sh
python3 scripts/sdd_finish.py update-checkouts --apply
```

It fast forwards a checkout only when the checkout is on `main`, has no local changes, and already contains your branch.

## 6. Move the pollers to hourly

The installed `prbot-watch` and `issue-intake` jobs poll every 300 seconds. The event driven queue jobs make that redundant, so hourly is a backstop. The command refuses to change a job whose queue job is not loaded, backs up the plist under `~/.local/state/sdd-finish/backups`, and lints the edit before reloading:

```sh
python3 scripts/sdd_finish.py launchd-hourly
python3 scripts/sdd_finish.py launchd-hourly --apply
```

Roll back by copying the backup over `~/Library/LaunchAgents/<label>.plist` and running `launchctl bootout` then `launchctl bootstrap gui/$(id -u) <plist>`.

## 7. Render the gh-command plist from the template

After the ecc-customization pull request is merged and its checkout updated:

```sh
python3 scripts/sdd_finish.py launchd-gh-command
python3 scripts/sdd_finish.py launchd-gh-command --apply
```

The first command says whether the installed plist differs from the rendered one. The second backs it up, writes the new one, lints it and reloads the job.

## 8. Decisions that are yours

- ECC-04 is committed locally in ecc-customization (`c426ccf`) and not pushed. It sets `async: true` on the post-edit hook. The hooks docs say an async hook's `additionalContext` reaches Claude on the next turn, and the hook sends its failures that way, but nobody has watched it happen. Check once: in that checkout, have a session save a Python file with a syntax error under `lib/` and see whether the failure report arrives. If it does not, run `git revert c426ccf`. It goes up with the next `push --apply`.
- The issue-worker-bots test suite was not run by me. The agent reported 612 tests with 3 sandbox limited failures. Run it before merging: `cd ~/Documents/GitHub/issue-worker-bots/.claude/worktrees/sdd-implementation && python3 -m unittest discover -s tests`.
- The planned requirements in `docs/sdd/SPEC.md` still say planned. After the sibling pull requests merge, update their status.

## 9. Clean up

Once a branch is merged, remove its worktree and local branch:

```sh
python3 scripts/sdd_finish.py cleanup --apply
```

It keeps any worktree whose branch is not yet in `origin/main`.
