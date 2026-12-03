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
| `installed` | Checker, rule, workflow, and `plans/README.md` written; one local commit (hash in the report) |
| `current` | Already installed, identical to the package |
| `pending-dirty` | Uncommitted changes present; nothing installed; retried next run |
| `conflict` | An existing file differs from installer output; nothing overwritten; a human decides |
| `stale` | Checker copy differs from the package; listed, not rewritten (use `--refresh` on an explicit install to update) |
| `skipped-no-origin` / `skipped-no-stack` | Not an eligible repo under the scan definition |
| `error` | Something failed; the detail says what; other repos still process |

Eligibility (scan mode): the repo has an `origin` remote and a code
stack marker (`package.json`, `pyproject.toml`, or
`requirements*.txt`). Hidden directories and the Plan-Drift package
itself are skipped. Explicit single-repo installs
(`install-plan-drift.py <repo>`) do not require an origin — you named
the repo.

Safety semantics, all modes:

- **Never pushes.** Installs are local commits. Publishing them is
  your normal review flow.
- **Never overwrites.** A file whose contents differ from what the
  installer would write stops that repo with a named conflict.
- **Never installs into a dirty tree** in scan mode. Explicit
  installs may use `--allow-dirty-staged`, which stages and commits
  only the install files and verifies the pre-existing dirty set is
  byte-identical afterward; refused if any dirty path is an install
  target.
- **Commits under your identity only.** If the repo has no git
  identity configured, the installer stops with instructions instead
  of setting one. `--no-commit` installs files only.
- **Inert until used.** With no `plans/current.plan.md`, the hook is
  a no-op and the CI checker step is skipped.

Results are written to `./plan-drift-registry.json` (override with
`--registry`) and printed per repo; `--json` for machine consumption.
Exit codes: `0` every repo installed or current; `1` some repo
pending/conflicting/stale; `2` scan error.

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
