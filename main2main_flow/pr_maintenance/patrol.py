"""Patrol the newest open main2main PR and comment the next maintenance command.

The external two-hourly ``main2main-patrol`` dispatch only observes state and
posts one slash command; the command handlers keep ownership of the actual
rebase/fix/resolve-review work.  Deterministic guards run first:

* only the newest open submitter-dev main2main PR is considered;
* a busy PR (active PR CI / AI review / main2main command run, a pending
  status, or a head pushed within the recent-push window) is left alone;
* each command carries a hidden marker so the same head + action is never
  requested twice (``/ci rerun`` is keyed by the failed attempt so a new
  failure can be retried on a later patrol).

Then the fixed precedence is: open AI-review finding -> conflict -> failed
``ci-basic`` / ``ci-e2e-main2main`` (infra -> ``/ci rerun``, content ->
``--fix``, rebase/csrc -> ``--rebase``, unreadable logs -> no action) -> AI
review cleared with no main2main CI yet -> ``/ci run``.
"""

from __future__ import annotations

import json
import os
import re
import shutil
import sys
import tempfile
from pathlib import Path

from . import fix
from .github import (
    comment,
    gh_json,
    issue_comments,
    latest_open_pr,
    pushed_recently,
)
from .policy import (
    AI_REVIEW_PASSED_LABEL,
    GITHUB_REPO,
    is_conflicting,
    parse_review_state,
)

E2E_MAIN2MAIN_CONTEXT = "ci-e2e-main2main"
BASIC_CONTEXT = "ci-basic"
# PR-CI suite statuses whose failure should be classified into an action.  The
# lightweight tier (ci-basic: pre-commit / codeql) fails before the dual-vLLM
# ci-e2e-main2main suite even starts; both are actionable.
FAILURE_STATUS_CONTEXTS = (BASIC_CONTEXT, E2E_MAIN2MAIN_CONTEXT)
BUSY_STATUS_CONTEXTS = (
    "ai-review",
    "ci-basic",
    "ci-e2e",
    "ci-e2e-a5",
    "ci-e2e-main2main",
)
PR_TEST_WORKFLOW = "pr_test.yaml"
AI_REVIEW_WORKFLOW = "ai_review.yml"

_PATROL_MARKER_RE = re.compile(
    r"<!--\s*main2main-patrol\s+head=(?P<head>[0-9a-fA-F]*)\s+"
    r"action=(?P<action>[a-z-]+)(?:\s+key=(?P<key>[^\s>]+))?\s*-->"
)


def _marker(head: str, action: str, key: str = "") -> str:
    suffix = f" key={key}" if key else ""
    return f"<!-- main2main-patrol head={head} action={action}{suffix} -->"


def patrol_markers(comments: list[dict]) -> list[dict]:
    """Parse every patrol marker embedded in the PR comments."""
    found: list[dict] = []
    for entry in comments:
        body = entry.get("body", "") or ""
        for match in _PATROL_MARKER_RE.finditer(body):
            found.append(
                {
                    "head": match.group("head"),
                    "action": match.group("action"),
                    "key": match.group("key") or "",
                }
            )
    return found


def has_marker(
    comments: list[dict], head: str | None, action: str, key: str = ""
) -> bool:
    """Return whether this head + action was already requested by the patrol."""
    for marker in patrol_markers(comments):
        if marker["action"] != action:
            continue
        if head is not None and marker["head"] != head:
            continue
        if action == "ci-rerun" and marker["key"] != key:
            continue
        return True
    return False


def post_command(
    pr: int,
    command: str,
    action: str,
    head: str,
    key: str = "",
    extra_markers: tuple[str, ...] = (),
) -> None:
    """Post *command* as the first line followed by hidden dedup markers."""
    lines = [command, "", _marker(head, action, key)]
    lines.extend(extra_markers)
    comment(pr, "\n".join(lines))


def _active_runs(workflow: str) -> list[dict]:
    data = gh_json(
        [f"repos/{GITHUB_REPO}/actions/workflows/{workflow}/runs?per_page=100"]
    )
    if not isinstance(data, dict):
        return []
    return [
        run
        for run in data.get("workflow_runs") or []
        if isinstance(run, dict) and run.get("status") != "completed"
    ]


def busy_reason(pull: dict, statuses: dict[str, dict]) -> str:
    """Return why this PR must wait for the next patrol, or ``""``."""
    if pushed_recently(pull):
        return "head pushed recently"
    for context in BUSY_STATUS_CONTEXTS:
        status = statuses.get(context) or {}
        if status.get("state") == "pending":
            return f"pending status {context}"
    pr = int(pull.get("number") or 0)
    current_run = str(os.environ.get("GITHUB_RUN_ID") or "")
    marker = f"PR #{pr}"
    for workflow in (PR_TEST_WORKFLOW, fix.COMMAND_WORKFLOW, AI_REVIEW_WORKFLOW):
        for run in _active_runs(workflow):
            if str(run.get("id") or "") == current_run:
                continue
            title = str(run.get("display_title") or run.get("name") or "")
            if marker in title:
                return f"active {workflow} run {run.get('id')}: {title}"
    return ""


def _open_findings(pull: dict, state: dict | None) -> list[dict]:
    head = (pull.get("head") or {}).get("sha", "")
    if not state or state.get("head") != head:
        return []
    return [
        finding
        for finding in state.get("findings", [])
        if isinstance(finding, dict) and finding.get("status") == "open"
    ]


def _review_cleared(
    pull: dict,
    comments: list[dict],
    statuses: dict[str, dict],
    open_findings: list[dict],
) -> bool:
    if open_findings:
        return False
    if (statuses.get("ai-review") or {}).get("state") == "success":
        return True
    labels = {label.get("name") for label in pull.get("labels") or []}
    if AI_REVIEW_PASSED_LABEL in labels:
        return True
    return has_marker(comments, None, "review-cleared")


def _attempt_key(status: dict) -> str:
    raw = str(
        status.get("updated_at")
        or status.get("id")
        or status.get("target_url")
        or ""
    )
    raw = re.sub(r"[^A-Za-z0-9_.-]+", "_", raw).strip("_")
    return raw[:64] or "default"


def classify_suite_failures(pr: int, head_sha: str, statuses: list[dict]) -> str:
    """Classify failed PR-CI suite jobs into patrol action kinds.

    Returns ``"rerun"`` (all readable failures are infra), ``"fix"`` (any
    content failure), ``"rebase"`` (a rebase/csrc signature exists), or ``""``
    when the evidence is unavailable/ambiguous and the patrol must not act.
    """
    run_ids: list[str] = []
    for status in statuses:
        run_id = fix._parse_run_id(status.get("target_url", ""))
        if run_id and run_id not in run_ids:
            run_ids.append(run_id)
    if not run_ids:
        run_ids = fix._discover_pr_run_ids(GITHUB_REPO, pr, head_sha)
    jobs: list[dict] = []
    for rid in run_ids:
        jobs.extend(fix._failed_from_run(GITHUB_REPO, rid))
    jobs = fix._dedupe_jobs(jobs)
    if not jobs:
        return ""
    classify_log = fix._monitor().classify_log
    tmp = Path(tempfile.mkdtemp(prefix="main2main-patrol-"))
    classes: list[str] = []
    try:
        for job in jobs:
            job_id = str(job.get("job_id") or "")
            if not job_id:
                classes.append("unknown")
                continue
            name = fix._safe_name(str(job.get("name") or "job"))[:64]
            log_path = tmp / f"{name}-{job_id}.log"
            text, _err = fix._download_job_log(GITHUB_REPO, job_id, log_path)
            classification = classify_log(text)
            classes.append(classification)
            print(
                f"[main2main-pr] patrol: failed job {job.get('name')} -> "
                f"{classification}",
                file=sys.stderr,
            )
    finally:
        shutil.rmtree(tmp, ignore_errors=True)
    if any(item in ("rebase", "csrc") for item in classes):
        return "rebase"
    if any(item == "content" for item in classes):
        return "fix"
    if any(item == "unknown" for item in classes):
        return ""
    if classes and all(item == "infra" for item in classes):
        return "rerun"
    return ""


def _none(reason: str) -> dict:
    return {"action": "", "command": "", "reason": reason, "key": ""}


def choose_action(
    pull: dict,
    statuses: dict[str, dict],
    comments: list[dict],
    busy: str = "",
    failure_kind: str = "",
) -> dict:
    """Pick at most one slash command for this patrol round (pure)."""
    if busy:
        return _none(busy)
    head = (pull.get("head") or {}).get("sha", "")
    state = parse_review_state(comments)
    open_findings = _open_findings(pull, state)
    if open_findings:
        if has_marker(comments, head, "resolve-review"):
            return _none("resolve-review already requested for this head")
        return {
            "action": "resolve-review",
            "command": "/pr main2main --resolve-review",
            "reason": f"{len(open_findings)} open AI-review finding(s)",
            "key": "",
        }
    review_cleared = _review_cleared(pull, comments, statuses, open_findings)
    if is_conflicting(pull):
        if not review_cleared:
            return _none("PR is conflicting but AI review is not cleared yet")
        if has_marker(comments, head, "rebase"):
            return _none("rebase already requested for this head")
        return {
            "action": "rebase",
            "command": "/pr main2main --rebase",
            "reason": "PR is conflicting",
            "key": "",
        }
    failed_suites = [
        (context, statuses.get(context) or {})
        for context in FAILURE_STATUS_CONTEXTS
        if (statuses.get(context) or {}).get("state") in ("failure", "error")
    ]
    if failed_suites:
        context, status = failed_suites[0]
        if failure_kind == "rerun":
            key = _attempt_key(status)
            if has_marker(comments, head, "ci-rerun", key):
                return _none("ci rerun already requested for this failure")
            return {
                "action": "ci-rerun",
                "command": "/ci rerun",
                "reason": f"{context} failures are infra/non-code",
                "key": key,
            }
        if failure_kind == "fix":
            if has_marker(comments, head, "fix"):
                return _none("fix already requested for this head")
            return {
                "action": "fix",
                "command": "/pr main2main --fix",
                "reason": f"{context} has content failures",
                "key": "",
            }
        if failure_kind == "rebase":
            if has_marker(comments, head, "rebase"):
                return _none("rebase already requested for this head")
            return {
                "action": "rebase",
                "command": "/pr main2main --rebase",
                "reason": f"{context} carries a rebase/csrc signature",
                "key": "",
            }
        return _none(f"{context} failed; failure classification unavailable")
    e2e = statuses.get(E2E_MAIN2MAIN_CONTEXT) or {}
    if e2e.get("state") == "success":
        return _none("ci-e2e-main2main already passed")
    if e2e.get("state") == "pending":
        return _none("ci-e2e-main2main pending")
    if not review_cleared:
        return _none("AI review not cleared for this head")
    if has_marker(comments, head, "ci-run"):
        return _none("ci run already requested for this head")
    return {
        "action": "ci-run",
        "command": "/ci run",
        "reason": "AI review cleared and ci-e2e-main2main has not started",
        "key": "",
        "extra_markers": (_marker(head, "review-cleared"),),
    }


def run_patrol() -> int:
    """Run one patrol round and print its decision as JSON."""
    pull = latest_open_pr()
    if pull is None:
        print(json.dumps({"ok": True, "action": "", "reason": "no open main2main PR"}))
        return 0
    pr = int(pull["number"])
    head_sha = (pull.get("head") or {}).get("sha", "")
    comments = issue_comments(pr)
    statuses = {
        str(status.get("context") or ""): status
        for status in fix._commit_statuses(GITHUB_REPO, head_sha)
        if status.get("context")
    }
    busy = busy_reason(pull, statuses)
    failure_kind = ""
    failed_suites = [
        statuses.get(context) or {}
        for context in FAILURE_STATUS_CONTEXTS
        if (statuses.get(context) or {}).get("state") in ("failure", "error")
    ]
    if not busy and failed_suites:
        state = parse_review_state(comments)
        if not _open_findings(pull, state) and not is_conflicting(pull):
            failure_kind = classify_suite_failures(pr, head_sha, failed_suites)
    decision = choose_action(pull, statuses, comments, busy, failure_kind)
    action = decision.get("action") or ""
    command = decision.get("command") or ""
    reason = decision.get("reason") or ""
    if action and command:
        post_command(
            pr,
            command,
            action,
            head_sha,
            key=decision.get("key", ""),
            extra_markers=tuple(decision.get("extra_markers") or ()),
        )
        print(
            f"[main2main-pr] patrol: PR #{pr} -> {command} ({reason})",
            file=sys.stderr,
        )
    else:
        print(f"[main2main-pr] patrol: PR #{pr} no action: {reason}", file=sys.stderr)
    print(
        json.dumps(
            {
                "ok": True,
                "pr": pr,
                "head_sha": head_sha,
                "action": action,
                "reason": reason,
            }
        )
    )
    return 0
