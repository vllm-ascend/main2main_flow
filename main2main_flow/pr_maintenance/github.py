"""GitHub reads and writes for the main2main maintenance commands.

Every call goes through the ``gh`` CLI, which the runner has authenticated with
the bot PAT.  The rebase push is the one exception: ``workspace`` swaps in the
submitter token for ``git`` only.
"""

from __future__ import annotations

import contextlib
import json
import os
import subprocess
import sys
import time
from datetime import datetime, timezone

from .policy import (
    AI_REVIEW_INLINE_MARKER,
    AI_REVIEW_LABEL,
    AUTO_AUTHOR,
    GITHUB_REPO,
    MAIN2MAIN_LABEL,
    MERGEABLE_POLL_ATTEMPTS,
    MERGEABLE_POLL_SECONDS,
    SKIP_RECENT_PUSH_MINUTES,
    is_auto_pr,
    is_conflicting,
    parse_review_state,
)

REVIEW_THREADS_QUERY = """
query($owner: String!, $name: String!, $number: Int!) {
  repository(owner: $owner, name: $name) {
    pullRequest(number: $number) {
      reviewThreads(first: 100) {
        nodes {
          id
          isResolved
          comments(first: 50) {
            nodes { databaseId body author { login } path line }
          }
        }
      }
    }
  }
}
"""

RESOLVE_THREAD_MUTATION = """
mutation($threadId: ID!) {
  resolveReviewThread(input: {threadId: $threadId}) {
    thread { id isResolved }
  }
}
"""


def gh_json(args: list[str], payload: dict | None = None):
    """Call ``gh api`` and decode the JSON response."""
    command = ["gh", "api", *args]
    input_text = None
    if payload is not None:
        command += ["--input", "-"]
        input_text = json.dumps(payload)
    result = subprocess.run(command, input=input_text, capture_output=True, text=True)
    if result.returncode:
        raise RuntimeError(f"gh api {' '.join(args)} failed: {result.stderr.strip()}")
    return json.loads(result.stdout) if result.stdout.strip() else None


# --- PR state ---


def pushed_recently(pull: dict, minutes: int = SKIP_RECENT_PUSH_MINUTES) -> bool:
    """Return whether the PR head was pushed within *minutes*."""
    sha = (pull.get("head") or {}).get("sha", "")
    if not sha:
        return False
    head_repo = ((pull.get("head") or {}).get("repo") or {}).get("full_name") or GITHUB_REPO
    try:
        data = gh_json([f"repos/{head_repo}/commits/{sha}"])
        raw = ((data.get("commit") or {}).get("committer") or {}).get("date", "")
        committed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (RuntimeError, ValueError, TypeError):
        return False
    age = datetime.now(timezone.utc) - committed
    return age.total_seconds() < minutes * 60


def refresh_mergeable(number: int) -> dict:
    """Fetch a PR, polling until GitHub has computed its mergeable state."""
    pull = {}
    for attempt in range(MERGEABLE_POLL_ATTEMPTS):
        pull = gh_json([f"repos/{GITHUB_REPO}/pulls/{number}"])
        if pull.get("mergeable_state") != "unknown":
            return pull
        if attempt + 1 < MERGEABLE_POLL_ATTEMPTS:
            time.sleep(MERGEABLE_POLL_SECONDS)
    return pull


def latest_open_pr() -> dict | None:
    """Return the newest open submitter-dev main2main PR, or None.

    GitHub search defaults to best-match order; PR numbers are monotonic, so
    sort locally and take the highest number.  Ineligible newest items are
    logged and skipped until the first eligible auto PR is found.
    """
    query = f"repo:{GITHUB_REPO} is:pr is:open label:{MAIN2MAIN_LABEL} author:{AUTO_AUTHOR}"
    pages = gh_json(
        ["--method", "GET", "search/issues", "-f", f"q={query}", "-f", "per_page=100", "--paginate", "--slurp"]
    )
    numbers = sorted(
        (item["number"] for page in pages for item in page.get("items", [])),
        reverse=True,
    )
    for number in numbers:
        pull = refresh_mergeable(number)
        eligible, reason = is_auto_pr(pull)
        if not eligible:
            print(f"[main2main-pr] skip #{number}: {reason}", file=sys.stderr)
            continue
        pull = dict(pull)
        pull.setdefault("number", number)
        return pull
    return None


def discover() -> list[dict]:
    """Return the newest conflicting submitter-dev main2main PR for the patrol.

    Only the newest open main2main PR (highest PR number) is considered: if
    it is not conflicting or was pushed recently, older open PRs are ignored
    for this patrol round instead of falling back to them.
    """
    pull = latest_open_pr()
    if pull is None:
        return []
    number = int(pull["number"])
    if not is_conflicting(pull):
        return []
    if pushed_recently(pull):
        print(f"[main2main-pr] skip #{number}: head pushed recently", file=sys.stderr)
        return []
    return [
        {
            "number": number,
            "head_sha": pull["head"]["sha"],
            "head_ref": pull["head"]["ref"],
        }
    ]


def guard(pr: int) -> dict:
    """Return the eligibility verdict for one PR as JSON."""
    pull = gh_json([f"repos/{GITHUB_REPO}/pulls/{pr}"])
    eligible, reason = is_auto_pr(pull)
    return {
        "ok": eligible,
        "reason": reason,
        "draft": bool(pull.get("draft")),
        "head_sha": (pull.get("head") or {}).get("sha", ""),
        "head_ref": (pull.get("head") or {}).get("ref", ""),
    }


# --- Labels and comments ---


def add_label(pr: int, label: str) -> None:
    """Add a label to the PR."""
    gh_json([f"repos/{GITHUB_REPO}/issues/{pr}/labels"], payload={"labels": [label]})


def remove_label(pr: int, label: str) -> None:
    """Remove a label, ignoring a label that is not present."""
    with contextlib.suppress(RuntimeError):
        gh_json([f"repos/{GITHUB_REPO}/issues/{pr}/labels/{label}", "--method", "DELETE"])


def ensure_label(label: str, color: str, description: str) -> None:
    """Create a repository label, tolerating one that already exists."""
    with contextlib.suppress(RuntimeError):
        gh_json(
            [f"repos/{GITHUB_REPO}/labels"],
            payload={"name": label, "color": color, "description": description},
        )


def rearm_ci(pr: int) -> None:
    """Comment ``/ci run`` so PR CI starts on the current head.

    ``pr_test.yaml`` on main no longer listens to ``pull_request: labeled``
    (and never runs on ``synchronize``); it is driven by the slash command,
    which dispatches ``pr-ci-run`` when ``command_router`` sees the comment.
    Removing and re-adding the old ``ci-run`` label only reaches the legacy
    release-branch handler and is a silent no-op on main.
    """
    comment(pr, "/ci run")


def _with_run_link(body: str) -> str:
    """Append the Actions run link a command reply does not already carry.

    Every ``/main2main`` command executes inside a workflow run, and
    Actions sets ``GITHUB_RUN_ID`` in every job by default, so no workflow
    plumbing is needed.  The exact-run-id check keeps a body that already
    names this run (write-back's "Verification run" line) from getting a
    duplicate, while a body referencing a *different* run still gets this
    run's link — that is the "reply without a link to this action" case.
    Outside Actions (local CLI) the variable is unset and nothing changes.
    """
    run_id = os.environ.get("GITHUB_RUN_ID")
    if not run_id or f"actions/runs/{run_id}" in body:
        return body
    return f"{body}\n\nAction run: https://github.com/{GITHUB_REPO}/actions/runs/{run_id}"


def comment(pr: int, body: str) -> None:
    """Post a top-level comment on the PR."""
    gh_json([f"repos/{GITHUB_REPO}/issues/{pr}/comments"], payload={"body": _with_run_link(body)})


def reply_to_comment(pr: int, comment_id: int, body: str) -> None:
    """Reply in a review comment thread."""
    gh_json(
        [f"repos/{GITHUB_REPO}/pulls/{pr}/comments/{comment_id}/replies"],
        payload={"body": _with_run_link(body)},
    )


def resolve_thread(thread_id: str) -> None:
    """Resolve a human review thread."""
    gh_json(["graphql", "-f", f"query={RESOLVE_THREAD_MUTATION}", "-F", f"threadId={thread_id}"])


# --- Review feedback collection ---


def issue_comments(pr: int) -> list[dict]:
    """Return every conversation comment on the PR (paginated, oldest first)."""
    pages = gh_json([f"repos/{GITHUB_REPO}/issues/{pr}/comments?per_page=100", "--paginate", "--slurp"])
    if not isinstance(pages, list):
        return []
    return [entry for page in pages if isinstance(page, list) for entry in page if isinstance(entry, dict)]


def ai_findings(pr: int, selected: tuple[str, ...]) -> list[dict]:
    """Return the open AI-review findings recorded in the summary comment."""
    state = parse_review_state(issue_comments(pr))
    if not state:
        return []
    findings = [f for f in state.get("findings", []) if f.get("status") == "open"]
    if selected:
        wanted = set(selected)
        findings = [f for f in findings if f.get("id") in wanted]
    return findings


def human_threads(pr: int) -> list[dict]:
    """Return the unresolved human review threads on the PR."""
    owner, name = GITHUB_REPO.split("/", 1)
    data = gh_json(
        [
            "graphql",
            "-f",
            f"query={REVIEW_THREADS_QUERY}",
            "-F",
            f"owner={owner}",
            "-F",
            f"name={name}",
            "-F",
            f"number={pr}",
        ]
    )
    nodes = (
        ((data.get("data") or {}).get("repository") or {})
        .get("pullRequest", {})
        .get("reviewThreads", {})
        .get("nodes", [])
    )
    threads: list[dict] = []
    for node in nodes:
        if node.get("isResolved"):
            continue
        comments = [c for c in node.get("comments", {}).get("nodes", []) if c.get("author")]
        if not comments:
            continue
        if any(AI_REVIEW_INLINE_MARKER in (c.get("body") or "") for c in comments):
            continue
        authors = {c["author"]["login"] for c in comments}
        if all(a.endswith("[bot]") or a == AUTO_AUTHOR for a in authors):
            continue
        threads.append(
            {
                "thread_id": node["id"],
                "path": comments[0].get("path") or "",
                "line": comments[0].get("line"),
                "comments": [
                    {
                        "id": c.get("databaseId"),
                        "author": c["author"]["login"],
                        "body": c.get("body", ""),
                    }
                    for c in comments
                ],
            }
        )
    return threads


def ai_review_enabled(pr: int) -> bool:
    """Return whether the PR currently carries the ``ai-review`` label."""
    pull = gh_json([f"repos/{GITHUB_REPO}/pulls/{pr}"]) or {}
    return AI_REVIEW_LABEL in {label["name"] for label in pull.get("labels", [])}


def read_allowlist() -> set[str]:
    """Read the AI review allowlist from main."""
    try:
        raw = subprocess.run(
            [
                "gh",
                "api",
                "-H",
                "Accept: application/vnd.github.raw",
                f"repos/{GITHUB_REPO}/contents/.github/agent-review/allowlist.txt?ref=main",
            ],
            capture_output=True,
            text=True,
            check=True,
        ).stdout
    except (subprocess.CalledProcessError, OSError):
        return set()
    return {user for line in raw.splitlines() if (user := line.split("#", 1)[0].strip())}
