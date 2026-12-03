# Fleet scanner guide

One repo with a checker changes nothing. The scanner keeps the
contract on every repo your team builds in — including repos created
next month — without anyone remembering to install it.

## How it works

```bash
python3 scripts/install-plan-drift.py --scan \
  --scan-root ~/code --scan-root ~/work
```

For each child repo under the scan roots, the scanner reports one
status and acts accordingly:

| Status | Meaning |
|---|---|
| `installed` | Checker, rule, workflow, `plans/README.md`, and hooks written and verified; one local commit (hash in the report) |
| `installed-no-hook` | Files installed, but the hook could not be verified (foreign/shared/unwritable hooks path); exit 1 — fix the hooks setup, then re-run |
| `current` | Already installed: every file identical, hook verified, gitignore lines present |
| `pending-dirty` | Uncommitted changes present; nothing installed; retried next run |
| `pending-state` | Repo mid-merge/rebase/cherry-pick, detached HEAD, locked or conflicted index; nothing installed; retried next run |
| `conflict` | An existing file differs from installer output, or an install path is a symlink/non-regular file; nothing overwritten; a human decides |
| `stale` | Checker copy differs from the package; listed, not rewritten (use `--refresh` on an explicit install to update) |
| `skipped-no-origin` / `skipped-no-stack` | Not an eligible repo under the scan definition |
| `error` | Something failed and was rolled back; the detail says what; other repos still process |

Eligibility (scan mode): the repo has an `origin` remote and a code
stack marker (`package.json`, `pyproject.toml`, or
`requirements*.txt`). Hidden directories and the Plan-Drift package
itself are skipped. Explicit single-repo installs
(`install-plan-drift.py <repo>`) do not require an origin — you named
the repo.

Safety semantics, all modes:

- **Never pushes.** Installs are local commits. Publishing them is
  your normal review flow.
- **Never overwrites, never follows symlinks.** A file whose
  contents differ from what the installer would write stops that
  repo with a named conflict. Install paths containing a symlink,
  FIFO, or other non-regular file are refused before any write.
- **Preflight, then rollback.** Merge/rebase/cherry-pick state,
  detached HEAD, a locked or conflicted index, and LFS-filtered
  install targets are refused up front. If a write fails mid-install,
  everything written is rolled back. Concurrent installs of the same
  repo are serialized with a lock file.
- **The commit contains only install files.** The installer commits
  with `git commit --only`, so work you had staged is never swept
  into the install commit; the staged and dirty sets are verified
  unchanged afterward.
- **"Installed" means verified.** `current` requires every file
  identical *and* a working hook *and* the gitignore lines; a
  partial install is repaired, not blessed. A skipped or foreign
  hook is reported as `installed-no-hook` with exit 1, never as
  silent success. Hooks are installed for both `pre-commit` and
  `pre-merge-commit`, and read the checker and plan from `HEAD`, so
  a staged change cannot authorize itself.
- **Never installs into a dirty tree** in scan mode. Explicit
  installs may use `--allow-dirty-staged`, which stages and commits
  only the install files and verifies the pre-existing dirty and
  staged sets are unchanged afterward; refused if any dirty path is
  an install target.
- **Commits under your identity only.** If the repo has no git
  identity configured, the installer stops with instructions instead
  of setting one. `--no-commit` installs files only.
- **Inert until used.** With no `plans/current.plan.md`, the hook is
  a no-op and the CI checker step is skipped. Once a plan exists at
  the base ref, deleting it in a change fails CI.

Results are written to `./plan-drift-registry.json` (override with
`--registry`) and printed per repo; `--json` for machine consumption.
Exit codes: `0` every repo installed or current with a verified
hook; `1` some repo pending/conflicting/stale or installed without a
verified hook; `2` scan error. A corrupt registry file is preserved
as `plan-drift-registry.json.corrupt-<timestamp>` with a warning,
never silently discarded.

## Scheduling it

Weekly is enough for most fleets; the standing rule that covers the
gap is human: whoever creates a repo installs the checker before the
first agent build in it.

cron (Mondays 09:00, quiet unless something changed):

```cron
0 9 * * 1  cd ~/code && python3 ~/plan-drift/scripts/install-plan-drift.py --scan --scan-root ~/code >> ~/plan-drift-scan.log 2>&1
```

systemd timer:

```ini
# ~/.config/systemd/user/plan-drift-scan.service
[Unit]
Description=Plan-Drift fleet scan
[Service]
Type=oneshot
WorkingDirectory=%h/code
ExecStart=/usr/bin/python3 %h/plan-drift/scripts/install-plan-drift.py --scan --scan-root %h/code

# ~/.config/systemd/user/plan-drift-scan.timer
[Unit]
Description=Weekly Plan-Drift fleet scan
[Timer]
OnCalendar=Mon 09:00
Persistent=true
[Install]
WantedBy=timers.target
```

Read the report when it changes: installs to veto or keep, pending
repos whose trees stayed dirty, stale copies to refresh. A quiet week
needs no action — that is the system working.
