#!/usr/bin/env python3
"""Post the Plan-Drift verdict where reviewers actually look.

Reads checker JSON and renders one sticky PR/MR comment: plain verdict
first, one line per finding, then the per-file table for readers who
want numbers. Also emits GitHub workflow-command annotations (inline
on the diff), a job summary, and — only when asked and the check is
fully clean — an approving review.

This script is CI-side only. The checker itself never touches the
network. Posting failure never changes the verdict: API errors print
a warning and exit 0. Broken input (missing or invalid JSON) exits 2.
The Action runs the verdict as a separate step, so the build result
comes from the checker either way.

GitHub env: GITHUB_TOKEN, GITHUB_REPOSITORY, PR number from
GITHUB_REF (refs/pull/N/merge) or the event payload at
GITHUB_EVENT_PATH. GitLab env (--gitlab): GITLAB_TOKEN,
CI_PROJECT_ID, CI_MERGE_REQUEST_IID, CI_API_V4_URL.

Standard library only (urllib). Deterministic rendering.
"""

from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import urllib.error
import urllib.request
from pathlib import Path

MARKER = "<!-- plan-drift -->"
DEFAULT_DOCS_URL = (
    "https://github.com/sENZ5hFx/plan-drift/blob/main/docs/v2-guide.md"
)
TABLE_COLLAPSE_OVER = 15
MAX_INLINE_NOTES = 20


# ---------------------------------------------------------------------------
# Rendering (pure functions; unit-tested without any network)
# ---------------------------------------------------------------------------

def verdict_line(checker: dict) -> str:
    errors = int(checker.get("errors", 0))
    warnings = int(checker.get("warnings", 0))
    changed = int(checker.get("changed_lines", 0))
    files = int(checker.get("files_changed", len(checker.get("files", []))))
    if checker.get("status") == "PASS" and errors == 0:
        line = (
            f"✅ Plan-Drift: inside the plan — {changed} lines, "
            f"{files} file{'s' if files != 1 else ''}"
        )
        if warnings:
            line += f" · {warnings} warning{'s' if warnings != 1 else ''} below"
        return line
    problems = errors if errors else warnings
    noun = "problem" if problems == 1 else "problems"
    return (
        f"❌ Plan-Drift: this change went outside the approved plan — "
        f"{problems} {noun}"
    )


def provenance_line(plan: str = "", commit: str = "", date: str = "",
                    base_ref: str = "") -> str:
    parts = []
    if plan:
        text = f"Plan: {plan}"
        if commit:
            text += f" @ {commit}"
            if date:
                text += f" ({date})"
        parts.append(text)
    if base_ref:
        parts.append(f"base: {base_ref}")
    return " · ".join(parts)


def finding_lines(checker: dict) -> list[str]:
    lines = []
    for finding in checker.get("findings", []):
        level = finding.get("level", "")
        icon = "❌" if level == "ERROR" else "⚠️"
        path = finding.get("file", "")
        message = finding.get("message", "")
        code = finding.get("code", "")
        where = f"`{path}` — " if path and path != "*" else ""
        lines.append(f"- {icon} {where}{message} (`{code}`)")
    return lines


def _touch_percent(entry: dict) -> str:
    ratio = entry.get("touch_ratio")
    if ratio is None:
        orig = int(entry.get("orig_lines", 0))
        removed = int(entry.get("removed", 0))
        ratio = (removed / orig) if orig else 0.0
    return f"{float(ratio) * 100:.0f}%"


def file_table(checker: dict) -> str:
    files = checker.get("files", [])
    if not files:
        return "_No files changed._"
    rows = [
        "| File | + | − | Orig | Touch | Class |",
        "| --- | ---: | ---: | ---: | ---: | --- |",
    ]
    for entry in files:
        path = str(entry.get("file", "")).replace("|", "\\|")
        rows.append(
            f"| `{path}` | {int(entry.get('added', 0))} | "
            f"{int(entry.get('removed', 0))} | "
            f"{int(entry.get('orig_lines', 0))} | "
            f"{_touch_percent(entry)} | {entry.get('class') or '—'} |"
        )
    table = "\n".join(rows)
    if len(files) > TABLE_COLLAPSE_OVER:
        return (
            f"<details>\n<summary>Per-file details ({len(files)} files)</summary>\n\n"
            f"{table}\n\n</details>"
        )
    return table


def render_comment(checker: dict, plan: str = "", commit: str = "",
                   date: str = "", base_ref: str = "",
                   docs_url: str = DEFAULT_DOCS_URL) -> str:
    """The sticky comment body. Plain words first, numbers after."""
    lines = [MARKER, f"### {verdict_line(checker)}"]
    provenance = provenance_line(plan, commit, date, base_ref)
    if provenance:
        lines.append(provenance)
    lines.append("")
    findings = finding_lines(checker)
    if findings:
        lines.extend(findings)
    else:
        lines.append("No problems found. Every changed file is in the plan,")
        lines.append("inside its budget, and inside the rewrite limit.")
    lines.append("")
    lines.append("**Per-file detail** (changed lines = added + removed;")
    lines.append("touch = share of the original file removed or replaced):")
    lines.append("")
    lines.append(file_table(checker))
    lines.append("")
    lines.append(
        "Deterministic check — no model calls, no network in the checker. "
        f"[How this check works]({docs_url}). "
        "To propose a plan update that matches the build, run "
        "`plan-drift revise` and review the diff before committing it."
    )
    return "\n".join(lines) + "\n"


def render_summary(checker: dict, plan: str = "", commit: str = "",
                   date: str = "", base_ref: str = "") -> str:
    """Job summary markdown (GITHUB_STEP_SUMMARY). Same facts, no marker."""
    lines = [f"## {verdict_line(checker)}"]
    provenance = provenance_line(plan, commit, date, base_ref)
    if provenance:
        lines.append(provenance)
    lines.append("")
    findings = finding_lines(checker)
    lines.extend(findings if findings else ["No problems found."])
    lines.append("")
    lines.append(file_table(checker))
    lines.append("")
    return "\n".join(lines) + "\n"


def _escape_command_data(text: str) -> str:
    return (
        text.replace("%", "%25").replace("\r", "%0D").replace("\n", "%0A")
    )


def _escape_command_property(text: str) -> str:
    return (
        _escape_command_data(text).replace(":", "%3A").replace(",", "%2C")
    )


def annotation_lines(checker: dict) -> list[str]:
    """GitHub workflow commands, one per finding, anchored at line 1.

    Findings are file-level (budgets and scope have no single line),
    so each annotation anchors at line 1 and says so in the message.
    The whole-change TOTAL_BUDGET finding has no file and gets no
    file property.
    """
    lines = []
    for finding in checker.get("findings", []):
        level = finding.get("level", "")
        command = "error" if level == "ERROR" else "warning"
        code = finding.get("code", "")
        path = finding.get("file", "")
        message = finding.get("message", "")
        title = _escape_command_property(f"Plan-Drift {code}")
        body = _escape_command_data(
            f"{message} (file-level finding; anchored at line 1)"
        )
        if path and path != "*":
            lines.append(
                f"::{command} file={_escape_command_property(path)},"
                f"line=1,title={title}::{body}"
            )
        else:
            lines.append(f"::{command} title={title}::{body}")
    return lines


def should_approve(checker: dict) -> bool:
    """Auto-approve only on a fully clean pass: no errors, no warnings."""
    return (
        checker.get("status") == "PASS"
        and int(checker.get("errors", 0)) == 0
        and int(checker.get("warnings", 0)) == 0
    )


APPROVE_BODY = (
    "Plan-Drift: this change is inside the approved plan. Deterministic "
    "check of scope, line budgets, and rewrite limits; no model calls. "
    "This approval is one signal only — branch protection and human "
    "review still govern the merge."
)


# ---------------------------------------------------------------------------
# Provenance from git (best effort; missing git never blocks posting)
# ---------------------------------------------------------------------------

def manifest_provenance(repo: str, plan: str) -> tuple[str, str]:
    if not plan:
        return "", ""
    result = subprocess.run(
        ["git", "-C", repo or ".", "log", "-1", "--format=%h %cs", "--", plan],
        capture_output=True, text=True,
    )
    if result.returncode != 0:
        return "", ""
    parts = result.stdout.strip().split()
    if len(parts) >= 2:
        return parts[0], parts[1]
    return (parts[0] if parts else ""), ""


# ---------------------------------------------------------------------------
# HTTP (urllib only). Every failure warns and returns None.
# ---------------------------------------------------------------------------

def _request(method: str, url: str, token: str, payload=None,
             gitlab: bool = False):
    data = None
    headers = {"Accept": "application/json"}
    if gitlab:
        headers["PRIVATE-TOKEN"] = token
    else:
        headers["Authorization"] = f"Bearer {token}"
        headers["Accept"] = "application/vnd.github+json"
        headers["X-GitHub-Api-Version"] = "2022-11-28"
    if payload is not None:
        data = json.dumps(payload).encode("utf-8")
        headers["Content-Type"] = "application/json"
    request = urllib.request.Request(url, data=data, headers=headers, method=method)
    try:
        with urllib.request.urlopen(request, timeout=30) as response:
            body = response.read().decode("utf-8")
            return json.loads(body) if body else {}
    except (urllib.error.URLError, urllib.error.HTTPError, ValueError) as exc:
        print(f"plan-drift poster: warning: {method} {url} failed: {exc}",
              file=sys.stderr)
        return None


def _github_pr_number() -> str:
    ref = os.environ.get("GITHUB_REF", "")
    match = re.match(r"refs/pull/(\d+)/", ref)
    if match:
        return match.group(1)
    event_path = os.environ.get("GITHUB_EVENT_PATH", "")
    if event_path and Path(event_path).exists():
        try:
            event = json.loads(Path(event_path).read_text(encoding="utf-8"))
            number = (event.get("pull_request") or {}).get("number")
            if number:
                return str(number)
        except (OSError, json.JSONDecodeError):
            pass
    return ""


def post_github(checker: dict, body: str, auto_approve: bool,
                post_comment: bool = True) -> None:
    token = os.environ.get("GITHUB_TOKEN", "")
    repo = os.environ.get("GITHUB_REPOSITORY", "")
    pr = _github_pr_number()
    if not token or not repo or not pr:
        print(
            "plan-drift poster: warning: GITHUB_TOKEN, GITHUB_REPOSITORY, "
            "or PR number missing; comment not posted",
            file=sys.stderr,
        )
        return
    base = f"https://api.github.com/repos/{repo}"
    if not post_comment:
        existing_id = None
        if auto_approve and should_approve(checker):
            _request("POST", f"{base}/pulls/{pr}/reviews", token,
                     {"event": "APPROVE", "body": APPROVE_BODY})
        return
    existing_id = None
    for page in range(1, 11):
        comments = _request(
            "GET", f"{base}/issues/{pr}/comments?per_page=100&page={page}", token
        )
        if not isinstance(comments, list):
            break
        for comment in comments:
            if MARKER in (comment.get("body") or ""):
                existing_id = comment.get("id")
                break
        if existing_id or len(comments) < 100:
            break
    if existing_id:
        _request("PATCH", f"{base}/issues/comments/{existing_id}", token,
                 {"body": body})
    else:
        _request("POST", f"{base}/issues/{pr}/comments", token, {"body": body})
    if auto_approve and should_approve(checker):
        result = _request(
            "POST", f"{base}/pulls/{pr}/reviews", token,
            {"event": "APPROVE", "body": APPROVE_BODY},
        )
        if result is None:
            print(
                "plan-drift poster: warning: auto-approve review was not "
                "posted (GitHub refuses approvals from the PR author)",
                file=sys.stderr,
            )


def post_gitlab(checker: dict, body: str, auto_approve: bool,
                inline: bool = True, post_comment: bool = True) -> None:
    token = os.environ.get("GITLAB_TOKEN", "")
    project = os.environ.get("CI_PROJECT_ID", "")
    iid = os.environ.get("CI_MERGE_REQUEST_IID", "")
    api = os.environ.get("CI_API_V4_URL", "https://gitlab.com/api/v4")
    if not token or not project or not iid:
        print(
            "plan-drift poster: warning: GITLAB_TOKEN, CI_PROJECT_ID, or "
            "CI_MERGE_REQUEST_IID missing; note not posted",
            file=sys.stderr,
        )
        return
    base = f"{api}/projects/{project}/merge_requests/{iid}"
    if not post_comment:
        if auto_approve and should_approve(checker):
            _request("POST", f"{base}/approve", token, {}, gitlab=True)
        return
    notes = _request("GET", f"{base}/notes?per_page=100", token, gitlab=True)
    existing_id = None
    if isinstance(notes, list):
        for note in notes:
            if MARKER in (note.get("body") or ""):
                existing_id = note.get("id")
                break
    if existing_id:
        _request("PUT", f"{base}/notes/{existing_id}", token,
                 {"body": body}, gitlab=True)
    else:
        _request("POST", f"{base}/notes", token, {"body": body}, gitlab=True)
    if inline:
        _gitlab_inline_notes(base, token, checker)
    if auto_approve and should_approve(checker):
        _request("POST", f"{base}/approve", token, {}, gitlab=True)


def _gitlab_inline_notes(base: str, token: str, checker: dict) -> None:
    """Best-effort inline discussion notes, anchored at line 1.

    GitLab positions need the MR diff refs (base/start/head SHAs).
    When the refs or a position are rejected, the sticky note above
    still carries every finding; inline notes are an extra layer,
    never the only copy. Capped to keep MRs readable.
    """
    versions = _request("GET", f"{base}/versions", token, gitlab=True)
    if not isinstance(versions, list) or not versions:
        print("plan-drift poster: warning: no MR versions; inline notes skipped",
              file=sys.stderr)
        return
    refs = versions[0].get("diff_refs") or {}
    if not all(refs.get(k) for k in ("base_sha", "start_sha", "head_sha")):
        print("plan-drift poster: warning: MR diff refs missing; inline notes skipped",
              file=sys.stderr)
        return
    posted = 0
    for finding in checker.get("findings", []):
        if posted >= MAX_INLINE_NOTES:
            break
        path = finding.get("file", "")
        if not path or path == "*":
            continue
        payload = {
            "body": (
                f"Plan-Drift {finding.get('code', '')}: "
                f"{finding.get('message', '')} "
                "(file-level finding; anchored at line 1)"
            ),
            "position": {
                "position_type": "text",
                "base_sha": refs["base_sha"],
                "start_sha": refs["start_sha"],
                "head_sha": refs["head_sha"],
                "new_path": path,
                "new_line": 1,
            },
        }
        result = _request("POST", f"{base}/discussions", token, payload,
                          gitlab=True)
        if result is not None:
            posted += 1


# ---------------------------------------------------------------------------
# CLI
# ---------------------------------------------------------------------------

def load_checker(path: str) -> dict:
    try:
        data = json.loads(Path(path).read_text(encoding="utf-8"))
    except OSError as exc:
        print(f"plan-drift poster: cannot read {path}: {exc}", file=sys.stderr)
        raise SystemExit(2)
    except json.JSONDecodeError as exc:
        print(f"plan-drift poster: {path} is not valid JSON: {exc}", file=sys.stderr)
        raise SystemExit(2)
    if not isinstance(data, dict) or "status" not in data:
        print("plan-drift poster: checker JSON has no status field", file=sys.stderr)
        raise SystemExit(2)
    return data


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Post the Plan-Drift verdict as a sticky PR/MR comment."
    )
    parser.add_argument("--json-file", required=True,
                        help="checker --json output file")
    parser.add_argument("--gitlab", action="store_true",
                        help="post to GitLab instead of GitHub")
    parser.add_argument("--plan", default="",
                        help="plan path shown in the provenance header")
    parser.add_argument("--base-ref", default="",
                        help="base ref shown in the provenance header")
    parser.add_argument("--repo", default=".",
                        help="repo directory for provenance lookup")
    parser.add_argument("--docs-url", default=DEFAULT_DOCS_URL)
    parser.add_argument("--annotations", action="store_true",
                        help="emit GitHub workflow-command annotations")
    parser.add_argument("--summary", action="store_true",
                        help="append the verdict to GITHUB_STEP_SUMMARY")
    parser.add_argument("--comment", action="store_true", default=True,
                        help="post or update the sticky comment (default)")
    parser.add_argument("--no-comment", dest="comment", action="store_false")
    parser.add_argument("--auto-approve", action="store_true",
                        help="approve when the check passes with no warnings")
    parser.add_argument("--no-inline", action="store_true",
                        help="GitLab: skip inline discussion notes")
    parser.add_argument("--dry-run", action="store_true",
                        help="print everything, call no API")
    args = parser.parse_args(argv)

    checker = load_checker(args.json_file)
    base_ref = args.base_ref or os.environ.get("GITHUB_BASE_REF", "") or os.environ.get(
        "CI_MERGE_REQUEST_TARGET_BRANCH_NAME", ""
    )
    commit, date = manifest_provenance(args.repo, args.plan)
    body = render_comment(
        checker, plan=args.plan, commit=commit, date=date,
        base_ref=base_ref, docs_url=args.docs_url,
    )

    # Annotations and summary first: they must survive any API failure.
    if args.annotations and not args.gitlab:
        for line in annotation_lines(checker):
            print(line)
    if args.summary:
        summary_path = os.environ.get("GITHUB_STEP_SUMMARY", "")
        summary = render_summary(
            checker, plan=args.plan, commit=commit, date=date,
            base_ref=base_ref,
        )
        if summary_path and not args.dry_run:
            try:
                with Path(summary_path).open("a", encoding="utf-8") as handle:
                    handle.write(summary)
            except OSError as exc:
                print(f"plan-drift poster: warning: summary not written: {exc}",
                      file=sys.stderr)
        elif args.dry_run:
            print(summary)

    if args.dry_run:
        print(body)
        if args.auto_approve:
            print(f"auto-approve would fire: {should_approve(checker)}")
        return 0
    if args.comment:
        if args.gitlab:
            post_gitlab(checker, body, args.auto_approve,
                        inline=not args.no_inline)
        else:
            post_github(checker, body, args.auto_approve)
    elif args.auto_approve:
        # Approval without a comment still needs the platform call.
        if args.gitlab:
            post_gitlab(checker, body, True, inline=False, post_comment=False)
        else:
            post_github(checker, body, True, post_comment=False)
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
