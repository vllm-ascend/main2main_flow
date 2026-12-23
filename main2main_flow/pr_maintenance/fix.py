"""Repair the failing CI of one main2main PR, verify before write-back.

``/main2main --fix`` is a four-stage chain in ``_main2main_pr_job.yaml``:

``scan``
    Collect the failing jobs of the PR head (round 1) or of the previous
    round's targeted-verification run (round 2+), fetch their logs and
    ``selected-test-logs-*`` artifacts, and classify them with the daily
    watcher's signatures.  When the current head has no CI verdict yet
    (another command pushed a new head without re-arming CI), round 1 falls
    back to the PR's latest ``ci-gate`` failure report (the failing suite runs
    it links) and repairs that evidence on the current head; only
    pre-commit, unit-test and end-to-end-test (e2e-main2main) failed jobs are
    accepted, and a gate-level or otherwise non-fixable report is skipped for
    the previous PR heads recorded by the bot's ``/ci run`` comments.  A
    settled verdict on the current head never falls back, and a pending one
    still waits.
    Only the newest attempt of each check name is
    considered — a superseded run is ``cancelled`` and its log is gone, so
    six stale entries must not drown the one real failure (PR 24841 run
    47834326521).  The artifact bundle is fetched BEFORE the infra verdict
    (it is the only evidence when the job-log download fails), CI logs are
    ANSI-stripped before any signature/target regex, and a log that could
    not be read is ``unknown`` — never "environmental".  Rebase/csrc
    signatures are redirected to ``--rebase``; infra failures are reported
    only (reruns have their own commands); content failures carry on.
``apply``
    Run one agent over the evidence, restore the CI configuration it must
    not touch, auto-fix and verify ruff plus the repo's pre-commit hooks,
    and publish the tree to the fork's ``main2main/fix/{pr}/r{round}``
    verification branch — the PR head itself never moves before
    verification.  The failed targets are routed through the repo's own
    ``select_tests.py`` so the next stage verifies exactly what CI runs,
    on the runners CI would use, in parallel.
``verify``
    (workflow side) ``_selected_tests.yaml`` over those groups.
``write-back``
    Push the verified branch to the PR head with a lease against the head
    the scan saw, write the baseline, re-arm the full CI.  A failed
    verification re-runs the chain once with the new evidence; the retry
    round continues from the previous verification branch so the earlier
    fix is never lost.
"""

from __future__ import annotations

import contextlib
import io
import json
import os
import re
import shutil
import subprocess
import sys
import tarfile
import tempfile
import time
import tokenize
import urllib.request
import zipfile
from pathlib import Path

from .agent import (
    DEFAULT_MODEL,
    FIX_SUMMARY_FILE,
    build_fix_prompt,
    entry_sha,
    load_fix_summary,
    no_changes_report,
    recover_agent_commit,
    run_agent,
    write_trace,
)
from .baseline_sync import update_baseline_if_current
from .github import comment, gh_json, rearm_ci
from .lint_guard import lint_gate, pip_install
from .policy import AUTO_HEAD_REPO, GITHUB_REPO, is_auto_pr
from .rebase import pre_rebase
from .review import drop_ci_changes, snapshot_ci_config
from .workspace import (
    PUSH_TIMEOUT,
    changed_paths,
    commit_changes,
    fetch_upstream,
    git,
    git_net,
    ls_remote,
    prepare_workspace,
    push_with_lease,
)

FIX_DIR = Path("/tmp/main2main-fix")
EVIDENCE_DIR = FIX_DIR / "evidence"
# The agent works inside the workspace, so the evidence is copied to this
# subdirectory and removed again before the fix is committed.
EVIDENCE_SUBDIR = "evidence"
DEFAULT_WORKSPACE = Path("/tmp/main2main-pr/repo")

VERIFY_BRANCH_TEMPLATE = "main2main/fix/{pr}/r{round}"
MAX_ROUNDS = 2
SCAN_WAIT_MINUTES = 10
SCAN_POLL_SECONDS = 60
COMMAND_WORKFLOW = "pr_main2main_command.yml"
SELECT_TESTS = ".github/workflows/scripts/select_tests.py"
VLLM_PIN_FILE = ".github/vllm-main-verified.commit"

# The fix chain's own CPU jobs (``_main2main_pr_job.yaml``, mode=fix) must
# never be read back as evidence: the write-back job exits non-zero on a red
# verification on purpose.  The wrapper names of ``pr_main2main_command.yml``
# are listed for the same reason (its ``run``/``fix-retry`` wrappers are
# reusable-workflow calls, and the inner ``run`` job of a fix-mode call is
# skipped, so at most a skipped check-run carries these names).
CHAIN_JOB_PREFIX = "main2main fix:"
COMMAND_JOBS = {"patrol", "authorize", "react", "run", "fix-retry"}

IGNORED_CONCLUSIONS = {"success", "neutral", "skipped"}
AGGREGATOR_MARKERS = ("ci-gate", "publish suite status")
_RUN_URL_RE = re.compile(r"/actions/runs/(\d+)")
# The ci-gate report comment the vllm-ascend CI publishes on every PR (edited
# in place) plus the suite contexts it reports.  Used as fallback evidence when
# the current PR head has no CI verdict yet (another command, e.g.
# --resolve-review, pushed a new head after the last CI run): the latest
# reported failure is still the failure to repair, applied to the current head.
CI_GATE_REPORT_MARKER = "<!-- vllm-ascend-ci-gate-report -->"
CI_SUITE_CONTEXTS = ("ci-basic", "ci-e2e", "ci-e2e-a5", "ci-e2e-main2main")
# Only failures in these job families are fixable CI evidence for the ci-gate
# fallback: pre-commit lint, unit tests (unit-test in PR CI / cpu-ut in the
# fix verify), and the main2main dual-vLLM E2E jobs.  Gate-level failures
# (approvals, labels, title, waiver) and other jobs (codeql, prepare,
# select-tests, csrc cache, suite publisher) are skipped and an older head is
# searched instead.
_FIXABLE_CI_JOB_MARKERS = ("pre-commit", "unit-test", "cpu-ut", "end-to-end-test")
_PREVIOUS_CI_HEAD_LIMIT = 5
_CI_RUN_COMMIT_RE = re.compile(r"\*\*Commit\*\*:\s*`?([0-9a-fA-F]{7,40})`?")
_CI_REPORT_STATE_RE = re.compile(r"ci-gate:\s*\*\*(?P<state>[a-z]+)\*\*")
_CI_REPORT_COMMIT_RE = re.compile(r"commit `(?P<sha>[0-9a-fA-F]{7,40})`")
_CI_REPORT_SUITE_RE = re.compile(
    r"^\|\s*`(?P<context>[^`]+)`\s*\|\s*"
    r"(?:\[(?P<state>[^\]]+)\]\((?P<url>[^)]*)\)|(?P<plain>[^|]+?))\s*\|$"
)
# A cancelled check-run is never actionable: it means the run was replaced
# (or a sibling job failed and this one never ran).  Its log is empty, so
# classifying it used to add pure noise to every round.
NON_ACTIONABLE_CONCLUSIONS = IGNORED_CONCLUSIONS | {"cancelled"}
# Job names of the checks that actually execute pytest.  A content failure
# in one of them must yield at least one routable target, or the "verify
# before write-back" promise silently degrades to push-unverified.  The
# markers are deliberately concrete: the workflow itself is called "E2E", so
# every check-run name starts with "E2E / " — matching "e2e" would sweep in
# `E2E / pre-commit`, whose findings never carry a pytest target.
TEST_JOB_MARKERS = ("cpu-ut", "card-(part", "run-selected-tests")
# The artifact bundle of one cpu-ut batch can be large (PR 24841's was a
# 7.5 MB pytest log); cap the download so an oversized bundle degrades to
# job-log-only evidence instead of killing the round.
ARTIFACT_LIMIT_ENV = "MAIN2MAIN_FIX_MAX_ARTIFACT_MB"
DEFAULT_MAX_ARTIFACT_MB = 512
_ARTIFACT_TEXT_LIMIT = 4 * 1024 * 1024
# Kill-switch for the apply stage's agent target extraction (see
# `_merge_agent_targets`): `0` restores the scan-time refusal for a content
# test job whose log yields no parsable pytest target.
AGENT_TARGETS_ENV = "MAIN2MAIN_FIX_AGENT_TARGETS"

# "  FAILED: tests/e2e/foo.py::test_bar" — run_selected_tests.sh's
# === TEST SUMMARY === block.
_SUMMARY_FAILED_RE = re.compile(r"^\s*FAILED:\s+(\S+)\s*$", re.M)
# "FAILED tests/e2e/foo.py::test_bar" — pytest's own short summary.
_PYTEST_FAILED_RE = re.compile(r"^FAILED\s+(tests/\S+)", re.M)
# "ERROR tests/ut/foo.py" (optionally " - ImportError: ...") — a file that
# died at collection: its tests never ran, so the line carries no case
# granularity and the FILE is the target (a "ERROR tests/foo.py::test_x"
# setup/teardown error keeps its node).  PR 25714: 17 files yielded 23
# ERROR lines and zero FAILED lines of their own, so the scan routed no
# target for any of them; the fix restored their imports, 7 previously
# unrun tests went red only in the pushed head's full batch, and the
# round completed "verified".  `\s*` up front: the self-hosted runner's
# step output may indent the colored summary lines.
_PYTEST_ERROR_RE = re.compile(r"^\s*ERROR\s+(tests/\S+)", re.M)
# "____ ERROR collecting tests/ut/foo.py ____" — pytest's ERRORS section
# header.  Run 49774384996 / PR 26556: the cpu-ut batch runs
# `pytest -n 8 -q -rs`, and `-rs` narrows the short summary to SKIPPED only,
# so the `ERROR tests/ut/foo.py` line PR 25714 parsed is never printed —
# one import error at collection failed the whole 897-target batch and the
# scan read 0 targets from a log that carried the file name right here.
# Like an ERROR summary line, a collection error has no case granularity:
# the FILE is the target, because its tests never ran and a fix that
# repairs the import must re-run all of them.
_PYTEST_COLLECT_ERROR_RE = re.compile(
    r"^\s*_{1,}\s*ERROR collecting\s+(tests/\S+?)\s*_{1,}\s*$", re.M
)
# "CodeQL finding (new): py/bind-socket-all-network-interfaces at tests/ut/
# foo.py:730 - ..." — the repo's CodeQL gate.  Only NEW findings block
# ("(pre-existing on base)" ones are listed but tolerated by the gate), and
# the line carries no case granularity, so the FILE is the target: the fix
# (rebinding a socket to loopback, or suppressing with justification) must
# keep that test green.  PR 26608: the log matched neither a pytest nor a
# mypy signature, classify_log called it infra, and the deterministic
# analysis was "repaired" with a rerun that reproduced it byte-identically.
# The path is not restricted to tests/: a finding in vllm_ascend source is
# still a fixable code defect; tests/ paths additionally route a pytest target
# while source paths are fixed from the finding evidence and verified by the
# guard set.
_CODEQL_FINDING_RE = re.compile(
    r"^\s*CodeQL finding \(new\):\s+\S+\s+at\s+(\S+?\.py):\d+", re.M
)
# The vllm checkout inside a selected-tests job log:
# "From https://github.com/vllm-project/vllm\n * tag v0.34.0 -> FETCH_HEAD"
# (the verified main pin is fetched as a commit sha).
_VLLM_REF_RE = re.compile(r"vllm-project/vllm\s+\*\s+(?:tag|branch|commit)\s+(\S+)")
# Job names carry the vLLM matrix value: "cpu-ut (vllm@v0.34.0)" and the
# chain's own "fix-verify (vllm@v0.34.0)" follow the same convention.
_NAME_VERSION_RE = re.compile(r"vllm@([^\s)]+)")
_ARTIFACT_VERSION_RE = re.compile(r"^selected-test-logs-vllm-(v[0-9][0-9A-Za-z.]*|[0-9a-f]{7,40})")
# pre-commit prints this banner for every hook that produced findings; a run
# that fails without any banner is an environment/setup failure, not a code
# finding (a hook that could not install never reports "- Hook id:").
_HOOK_FAILURE_RE = re.compile(r"^- Hook id: ", re.M)


def _monitor():
    """The shared check-run/signature helpers, imported lazily.

    ``pr_ci_monitor`` pulls the PR-push plumbing, which the CLI's rebase and
    review commands never need; resolving the module at call time also keeps
    ``monkeypatch.setattr(pr_ci_monitor, "classify_log", ...)`` effective.
    """
    from main2main_flow.scripts.utils import pr_ci_monitor

    return pr_ci_monitor


def _parse_details_url(url: str) -> tuple[str, str]:
    """.../actions/runs/<run_id>/job/<job_id> -> (run_id, job_id)."""
    match = re.search(r"/actions/runs/(\d+)/job/(\d+)", url or "")
    return (match.group(1), match.group(2)) if match else ("", "")


def _safe_name(name: str) -> str:
    return re.sub(r"[^A-Za-z0-9._-]+", "_", name)[:80] or "job"


def _node_file(target: str) -> str:
    return target.split("::", 1)[0]


def _sanitize_target(target: str) -> str:
    """Mirror run_selected_tests.sh's per-target log file naming."""
    name = target[len("tests/") :] if target.startswith("tests/") else target
    if name.endswith(".py"):
        name = name[: -len(".py")]
    return re.sub(r"[^a-zA-Z0-9_.-]", "_", name)


def _extract_failed_targets(text: str) -> list[str]:
    """Failed pytest targets named in one log, deduplicated in order.

    ANSI *and* the runner's per-line ``<job>\\t<step>\\t<timestamp>`` prefix are
    stripped first: ``run_selected_tests.sh`` runs ``pytest -sv --color=yes``
    (so the real line is ``\\x1b[31mFAILED\\x1b[0m tests/...``), and a
    ``gh run view --job ... --log`` download prefixes every line, so a
    ``^FAILED`` regex never fired for either reason.  Missing that made every
    round produce zero targets and therefore no targeted verification at all
    (PR 24841).

    Collection errors count too (PR 25714): a file that died at import
    yields ``ERROR tests/ut/foo.py`` with no case granularity — the whole
    file becomes a target, because its tests never ran and a fix that
    repairs the import must re-run all of them, not just the tests some
    other file failed.

    A ``-q -rs`` batch narrows the short summary to SKIPPED and prints
    neither FAILED nor ERROR lines (run 49774384996: 27908 passed, 1 error,
    zero summary targets); pytest's ERRORS section header
    ``____ ERROR collecting tests/ut/foo.py ____`` is the only per-file
    trace such a log carries, so it routes the file too.

    A NEW CodeQL gate finding counts as well (PR 26608): like a collection
    error it has no case granularity, so the flagged ``tests/`` FILE is the
    target — the fix must keep that test green.  Pre-existing-on-base
    findings never block the gate and never route a target here.
    """
    text = _monitor().normalize_log(text)
    found = [m.group(1) for m in _SUMMARY_FAILED_RE.finditer(text)]
    found += [m.group(1) for m in _PYTEST_FAILED_RE.finditer(text)]
    found += [m.group(1) for m in _PYTEST_ERROR_RE.finditer(text)]
    found += [m.group(1) for m in _PYTEST_COLLECT_ERROR_RE.finditer(text)]
    found += [m.group(1) for m in _CODEQL_FINDING_RE.finditer(text)]
    return [t for t in dict.fromkeys(found) if t.startswith("tests/")]


def _extract_codeql_findings(text: str) -> list[str]:
    """Every new CodeQL finding path named in a log (tests or source)."""
    normalized = _monitor().normalize_log(text)
    return list(dict.fromkeys(match.group(1) for match in _CODEQL_FINDING_RE.finditer(normalized)))


def _extract_vllm_ref(text: str) -> str:
    """The vLLM ref a selected-tests job installed, from its checkout log."""
    match = _VLLM_REF_RE.search(_monitor().normalize_log(text))
    return match.group(1) if match else ""


def _tail(text: str, lines: int = 30, width: int = 300) -> list[str]:
    stripped = [line[:width] for line in text.splitlines() if line.strip()]
    return stripped[-lines:]


# --- GitHub evidence plumbing (all through the bot PAT) ---


def _download_job_log(repo: str, job_id: str, dest: Path) -> tuple[str, str]:
    """Download one job's log into *dest*; returns ``(text, fetch_detail)``.

    ``gh api .../jobs/{id}/logs`` streams through a redirect the runner
    container's proxy can refuse, so a failure is retried once through a
    second endpoint and then *reported*.  It used to return an empty string
    silently, and ``classify_log("")`` called that "infra" — which is how
    ``/main2main --fix`` declared a real cpu-ut failure environmental
    (PR 24841, job 146708240393).  The failure detail travels with the
    record into ``scan.json``.
    """
    text = ""
    detail = "no job id in the check-run"
    if not job_id:
        dest.write_text("", encoding="utf-8")
        print(f"[main2main-pr] job log (no id): 0 byte(s) — {detail}",
              file=sys.stderr)
        return "", detail

    attempts = (
        # --allow-escape-sequences: a newer gh CLI refuses to print a log
        # that contains ANSI (run 49774384996: "the response contains
        # terminal escape sequences; pass --allow-escape-sequences to
        # output it anyway"), and the gh-run-view fallback below then
        # emits the escapes caret-mangled as literal "^[" (handled in
        # strip_ansi).  On an older gh the flag is unknown, the attempt
        # fails, and the fallback runs — exactly the old behaviour.
        (["gh", "api", "--allow-escape-sequences",
          f"repos/{repo}/actions/jobs/{job_id}/logs"], True),
        (["gh", "run", "view", "--repo", repo, "--job", job_id, "--log"],
         False),
    )
    problems: list[str] = []
    for index, (command, require_zero) in enumerate(attempts, start=1):
        try:
            result = subprocess.run(command, capture_output=True, text=True,
                                    timeout=300)
        except (OSError, subprocess.TimeoutExpired) as exc:
            problems.append(f"attempt {index}: {exc}")
            continue
        # `gh run view` exits non-zero for a failed run while still printing
        # the log, so only the API attempt requires a zero exit.
        candidate = result.stdout or ""
        if candidate.strip() and (result.returncode == 0 or not require_zero):
            text = candidate
            break
        problems.append(
            f"attempt {index}: exit {result.returncode}: "
            f"{(result.stderr or '').strip()[-300:] or 'empty output'}")
    if text:
        detail = ""
        if problems:
            # Keep WHY the first endpoint failed visible: the evidence artifact
            # is not uploaded when the scan refuses, so this stderr line is the
            # only trace of a proxy/redirect problem.
            detail = (
                f"recovered on attempt {len(problems) + 1} "
                f"({problems[0].replace(chr(10), ' ')[:200]})"
            )
    else:
        detail = "; ".join(problems) or "empty output"
    dest.write_text(text, encoding="utf-8")
    print(
        f"[main2main-pr] job log {job_id}: {len(text)} byte(s)"
        + (f" — {detail}" if detail else ""),
        file=sys.stderr,
    )
    return text, detail


def _check_runs(repo: str, sha: str) -> list[dict]:
    """Every check-run on *sha*, across all pages.

    ``per_page=100`` without pagination silently dropped entries once a sha
    accumulated more than 100 check-runs (several runs per sha is normal
    here: the automatic push run, a ``/run`` dispatch, the fix chain).
    """
    pages = gh_json(
        [f"repos/{repo}/commits/{sha}/check-runs?per_page=100",
         "--paginate", "--slurp"]
    )
    return [check for page in pages for check in page.get("check_runs", [])]


def _parse_run_id(url: str) -> str:
    match = _RUN_URL_RE.search(url or "")
    return match.group(1) if match else ""


def _commit_statuses(repo: str, sha: str) -> list[dict]:
    """Latest commit status per context on *sha* (Combined Status API).

    Refactored vllm-ascend CI publishes its suite verdicts
    (ci-basic/ci-e2e/ci-e2e-a5/ci-e2e-main2main) as commit statuses on the
    PR head SHA; their ``target_url`` points at the PR CI workflow run.
    Dispatch-triggered PR CI runs attach their job check-runs to the default
    branch SHA instead, so the statuses are the only link from the PR head to
    those jobs.  The API returns the single latest status per context.
    """
    pages = gh_json(
        [f"repos/{repo}/commits/{sha}/status?per_page=100", "--paginate", "--slurp"]
    )
    if not isinstance(pages, list):
        return []
    statuses: dict[str, dict] = {}
    for page in pages:
        if not isinstance(page, dict):
            continue
        for status in page.get("statuses") or []:
            context = status.get("context", "")
            if context and context not in statuses:
                statuses[context] = status
    return list(statuses.values())


def _status_run_ids(statuses: list[dict]) -> list[str]:
    """Run ids linked from the head's commit statuses, in order, deduped."""
    run_ids: list[str] = []
    for status in statuses:
        run_id = _parse_run_id(status.get("target_url", ""))
        if run_id and run_id not in run_ids:
            run_ids.append(run_id)
    return run_ids


def _artifact_head_sha(repo: str, run_id: str) -> str:
    """PR head SHA recorded in a run's ``ci-gate-result-*`` artifact."""
    try:
        artifacts = _list_artifacts(repo, run_id)
    except (RuntimeError, OSError):
        return ""
    for artifact in artifacts:
        name = str(artifact.get("name", ""))
        if not name.startswith("ci-gate-result-"):
            continue
        dest = Path(tempfile.mkdtemp(prefix="ci-gate-result-"))
        try:
            _download_artifact(repo, artifact["id"], dest)
            for path in dest.rglob("*.json"):
                try:
                    data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
                except (OSError, ValueError):
                    continue
                if isinstance(data, dict) and data.get("head_sha"):
                    return str(data["head_sha"])
        except (RuntimeError, OSError, zipfile.BadZipFile):
            continue
        finally:
            shutil.rmtree(dest, ignore_errors=True)
    return ""


def _discover_pr_run_ids(repo: str, pr: int, head_sha: str) -> list[str]:
    """Fallback run discovery when no head commit status links a run.

    A future CI refactor may rename or drop the suite statuses.  List recent
    runs (newest first) and keep the ones whose display title names this PR —
    verified against the run's ``ci-gate-result-*`` artifact head_sha when the
    run itself was dispatched on a different ref — plus any pull_request run
    whose head_sha is the PR head.
    """
    data = gh_json([f"repos/{repo}/actions/runs?per_page=100"])
    if not isinstance(data, dict):
        return []
    marker = f"PR #{pr}"
    run_ids: list[str] = []
    for run in data.get("workflow_runs") or []:
        if not isinstance(run, dict):
            continue
        run_id = str(run.get("id", ""))
        if not run_id or run.get("event") in ("issue_comment",):
            continue
        title = str(run.get("display_title") or run.get("name") or "")
        if marker not in title and run.get("head_sha") != head_sha:
            continue
        if run.get("head_sha") != head_sha and _artifact_head_sha(repo, run_id) != head_sha:
            continue
        if run_id not in run_ids:
            run_ids.append(run_id)
    return run_ids


def _pr_comments(pr: int) -> list[dict]:
    """Every conversation comment on the PR (paginated, oldest first)."""
    pages = gh_json(
        [f"repos/{GITHUB_REPO}/issues/{pr}/comments?per_page=100", "--paginate", "--slurp"]
    )
    if not isinstance(pages, list):
        return []
    if pages and all(isinstance(entry, dict) for entry in pages):
        return list(pages)
    return [
        entry
        for page in pages
        if isinstance(page, list)
        for entry in page
        if isinstance(entry, dict)
    ]


def _latest_ci_gate_report(pr: int) -> dict | None:
    """Parse the latest ci-gate report comment on the PR.

    ``ci_gate_status.py`` keeps one report comment per PR edited in place,
    marked with ``CI_GATE_REPORT_MARKER``.  Returns the verdict state, the
    short commit sha it printed and the suite rows (state + run link).
    """
    body = ""
    for entry in _pr_comments(pr):
        text = entry.get("body", "") or ""
        if CI_GATE_REPORT_MARKER in text:
            body = text
    if not body:
        return None
    state_match = _CI_REPORT_STATE_RE.search(body)
    sha_match = _CI_REPORT_COMMIT_RE.search(body)
    suites: dict[str, dict] = {}
    for line in body.splitlines():
        match = _CI_REPORT_SUITE_RE.match(line.strip())
        if not match:
            continue
        context = match.group("context")
        state = (match.group("state") or match.group("plain") or "").strip().lower()
        url = match.group("url") or ""
        suites[context] = {
            "state": state,
            "target_url": url,
            "run_id": _parse_run_id(url),
        }
    return {
        "state": state_match.group("state").lower() if state_match else "",
        "sha": sha_match.group("sha") if sha_match else "",
        "suites": suites,
    }


def _expand_commit_sha(short_sha: str) -> str:
    """Resolve a report's short sha to the full commit sha (best effort)."""
    if not short_sha:
        return ""
    if len(short_sha) >= 40:
        return short_sha
    try:
        data = gh_json([f"repos/{GITHUB_REPO}/commits/{short_sha}"])
    except (RuntimeError, OSError):
        return ""
    if isinstance(data, dict) and data.get("sha"):
        full = str(data["sha"])
        if full.lower().startswith(short_sha.lower()):
            return full
    return ""


def _is_fixable_ci_failure_job(name: str) -> bool:
    """Whether a failed CI job belongs to a family the fix chain repairs.

    The ci-gate fallback only accepts pre-commit, unit-test (``unit-test`` in
    PR CI / ``cpu-ut`` in the fix verify) and e2e-main2main (``end-to-end-test``
    and ``end-to-end-test-upstream``) failures.  Gate-level problems and other
    jobs (codeql, prepare, select-tests, csrc cache, the suite publisher) are
    not auto-fixable evidence.
    """
    lowered = (name or "").lower()
    if "publish suite status" in lowered or lowered.startswith(CHAIN_JOB_PREFIX.lower()):
        return False
    return any(marker in lowered for marker in _FIXABLE_CI_JOB_MARKERS)


def _previous_ci_run_heads(pr: int, current_head: str) -> list[str]:
    """Previous PR head SHAs from the bot's ``/ci run`` accepted comments."""
    heads: list[str] = []
    current = (current_head or "").lower()
    for entry in reversed(_pr_comments(pr)):
        body = entry.get("body", "") or ""
        for match in _CI_RUN_COMMIT_RE.finditer(body):
            sha = match.group(1)
            low = sha.lower()
            if low in heads:
                continue
            if current and (current.startswith(low) or low.startswith(current)):
                continue
            heads.append(sha)
            if len(heads) >= _PREVIOUS_CI_HEAD_LIMIT:
                return heads
    return heads


def _fixable_failed_jobs(run_ids: list[str]) -> list[dict]:
    """Failed jobs of *run_ids*, filtered to the fixable CI job families."""
    jobs: list[dict] = []
    for run_id in run_ids:
        jobs.extend(_failed_from_run(GITHUB_REPO, run_id))
    jobs = _dedupe_jobs(jobs)
    return [job for job in jobs if _is_fixable_ci_failure_job(str(job.get("name", "")))]


def _ci_failure_evidence_from_report(pr: int) -> dict | None:
    """Latest ci-gate failure report as evidence, if it carries fixable jobs."""
    report = _latest_ci_gate_report(pr)
    if not report or report.get("state") != "failure":
        return None
    failed_suites = [
        (context, row)
        for context, row in report.get("suites", {}).items()
        if row.get("state") in ("failure", "error")
    ]
    if not failed_suites:
        print(
            "[main2main-pr] latest ci-gate failure names no failed CI suite "
            "(gate-level failure); skipping it",
            file=sys.stderr,
        )
        return None
    run_ids: list[str] = []
    for _, row in failed_suites:
        run_id = row.get("run_id", "")
        if run_id and run_id not in run_ids:
            run_ids.append(run_id)
    if not run_ids:
        print(
            "[main2main-pr] latest ci-gate failure has no failed-suite run link; "
            "skipping it",
            file=sys.stderr,
        )
        return None
    evidence_head_sha = _expand_commit_sha(report.get("sha", ""))
    if not evidence_head_sha:
        for run_id in run_ids:
            candidate = _artifact_head_sha(GITHUB_REPO, run_id)
            if candidate:
                evidence_head_sha = candidate
                break
    if not evidence_head_sha:
        print(
            "[main2main-pr] latest ci-gate failure report has no resolvable head sha; "
            "cannot use it as evidence",
            file=sys.stderr,
        )
        return None
    failed_jobs = _fixable_failed_jobs(run_ids)
    if not failed_jobs:
        print(
            f"[main2main-pr] latest ci-gate failure on {evidence_head_sha[:12]} has no "
            "pre-commit/unit-test/e2e-main2main failed job; skipping it",
            file=sys.stderr,
        )
        return None
    print(
        f"[main2main-pr] using the latest ci-gate failure from commit "
        f"{evidence_head_sha[:12]}: {len(failed_jobs)} fixable failed job(s) from "
        f"{', '.join(context for context, _ in failed_suites)}",
        file=sys.stderr,
    )
    return {
        "evidence_head_sha": evidence_head_sha,
        "evidence_source": "ci_gate_report",
        "failed_jobs": failed_jobs,
        "run_ids": run_ids,
        "failed_suites": [context for context, _ in failed_suites],
        "suite_states": {
            context: row.get("state", "")
            for context, row in report.get("suites", {}).items()
        },
    }


def _ci_failure_evidence_from_previous_heads(pr: int, current_head: str) -> dict | None:
    """Walk previous PR heads for the newest usable CI failure."""
    for sha in _previous_ci_run_heads(pr, current_head):
        try:
            statuses = _commit_statuses(GITHUB_REPO, sha)
        except (RuntimeError, OSError) as exc:
            print(
                f"[main2main-pr] could not read CI statuses of previous head "
                f"{sha[:12]}: {exc}",
                file=sys.stderr,
            )
            continue
        failed_suites = [
            status
            for status in statuses
            if status.get("context") in CI_SUITE_CONTEXTS
            and status.get("state") in ("failure", "error")
        ]
        if not failed_suites:
            continue
        run_ids: list[str] = []
        for status in failed_suites:
            run_id = _parse_run_id(status.get("target_url", ""))
            if run_id and run_id not in run_ids:
                run_ids.append(run_id)
        if not run_ids:
            continue
        failed_jobs = _fixable_failed_jobs(run_ids)
        if not failed_jobs:
            print(
                f"[main2main-pr] previous head {sha[:12]} has only non-fixable CI "
                "failures; skipping it",
                file=sys.stderr,
            )
            continue
        print(
            f"[main2main-pr] using the previous CI failure from commit {sha[:12]} "
            f"(PR head is {(current_head or '')[:12]}): {len(failed_jobs)} fixable "
            f"failed job(s) from "
            f"{', '.join(str(status.get('context', '')) for status in failed_suites)}",
            file=sys.stderr,
        )
        return {
            "evidence_head_sha": sha,
            "evidence_source": "previous_ci_run",
            "failed_jobs": failed_jobs,
            "run_ids": run_ids,
            "failed_suites": [str(status.get("context", "")) for status in failed_suites],
            "suite_states": {
                str(status.get("context", "")): str(status.get("state", ""))
                for status in statuses
            },
        }
    return None


def _latest_ci_failure_evidence(pr: int, current_head: str) -> dict | None:
    """Use the PR's most recent usable CI failure when the head has no verdict.

    After another command pushes a new head (``--resolve-review``/``--rebase``)
    the head carries no ``ci-*`` status yet, but the failure the user wants
    repaired is the most recent CI failure on the PR.  Prefers the latest
    ci-gate failure report when it carries a fixable job (pre-commit /
    unit-test / e2e-main2main); otherwise skips it and walks previous PR head
    SHAs newest first.  Returns the failed jobs plus the head that produced
    them, or None when no candidate has a fixable failure.
    """
    evidence = _ci_failure_evidence_from_report(pr)
    if evidence is not None:
        return evidence
    return _ci_failure_evidence_from_previous_heads(pr, current_head)


def _dedupe_jobs(jobs: list[dict]) -> list[dict]:
    """Deduplicate job records across discovery sources."""
    seen: set[tuple[str, str, str]] = set()
    result: list[dict] = []
    for job in jobs:
        key = (str(job.get("run_id", "")), str(job.get("job_id", "")), str(job.get("name", "")))
        if key in seen:
            continue
        seen.add(key)
        result.append(job)
    return result


def _await_ci(
    repo: str, sha: str, wait_minutes: int
) -> tuple[list[dict], list[dict]] | None:
    """Poll head check-runs and commit statuses until the CI verdict settles.

    Returns ``(check_runs, commit_statuses)`` when all head check-runs are
    completed, no pending status still points at an active run, and at least
    one suite status or a ``ci-gate`` check-run has appeared.  Returns None on
    timeout.
    """
    deadline = time.monotonic() + wait_minutes * 60
    while True:
        runs = _check_runs(repo, sha)
        statuses = _commit_statuses(repo, sha)
        checks_done = bool(runs) and all(check.get("status") == "completed" for check in runs)
        active_pending = False
        for status in statuses:
            if status.get("state") != "pending":
                continue
            run_id = _parse_run_id(status.get("target_url", ""))
            if not run_id:
                active_pending = True
                break
            run = gh_json([f"repos/{repo}/actions/runs/{run_id}"])
            if not isinstance(run, dict) or run.get("status") != "completed":
                active_pending = True
                break
        have_verdict = bool(statuses) or any(
            check.get("name") == "ci-gate" for check in runs
        )
        if checks_done and not active_pending and have_verdict:
            return runs, statuses
        if time.monotonic() >= deadline:
            return None
        time.sleep(SCAN_POLL_SECONDS)


def _gate_failure(checks: list[dict]) -> dict | None:
    """The newest completed ``ci-gate`` check-run when it failed."""
    current, _ = _monitor().collapse_superseded(checks)
    for check in current:
        if "ci-gate" not in (check.get("name") or "").lower():
            continue
        if check.get("status") == "completed" and check.get("conclusion") == "failure":
            return check
    return None


def _candidate_failures(checks: list[dict]) -> list[dict]:
    """Completed, actionable, non-aggregator check-runs as plain job records."""
    failed = []
    for check in checks:
        if check.get("status") != "completed":
            continue
        if check.get("conclusion") in NON_ACTIONABLE_CONCLUSIONS:
            continue
        name = check.get("name", "")
        if any(marker in name.lower() for marker in AGGREGATOR_MARKERS):
            continue
        run_id, job_id = _parse_details_url(check.get("details_url", ""))
        failed.append({"name": name, "run_id": run_id, "job_id": job_id, "conclusion": check.get("conclusion")})
    return failed


def _split_failures(checks: list[dict]) -> tuple[list[dict], list[dict], list[dict]]:
    """(actionable failures, superseded checks, cancelled-only checks).

    ``collapse_superseded`` keeps one attempt per check name.  Whatever it
    dropped is pure noise — those runs were replaced, they end ``cancelled``
    and their logs are gone (PR 24841: 6 of the 7 "failures" on the head came
    from a superseded run).  A name whose only attempt was cancelled is no
    evidence either, but it must not be reported as "green" — hence the third
    bucket.
    """
    current, superseded = _monitor().collapse_superseded(checks)
    cancelled = [check for check in current if check.get("conclusion") == "cancelled"]
    return _candidate_failures(current), superseded, cancelled


def _failed_from_checks(checks: list[dict]) -> list[dict]:
    """Completed failing non-aggregator check-runs, newest attempt per name.

    Superseded attempts (older runs of the same check) are dropped: they are
    ``cancelled`` by definition and their logs are gone.
    """
    return _split_failures(checks)[0]


def _failed_from_run(repo: str, run_id: str) -> list[dict]:
    """Failed jobs of one workflow run, excluding the chain's own CPU jobs.

    Uses the Actions jobs API directly instead of check-runs: refactored
    vllm-ascend CI triggers PR CI via ``repository_dispatch``, whose job
    check-runs attach to the default-branch SHA rather than the PR head, and
    a future CI change may move them again.  The jobs endpoint always returns
    the run's own jobs for any event type.
    """
    pages = gh_json(
        [f"repos/{repo}/actions/runs/{run_id}/jobs?per_page=100", "--paginate", "--slurp"]
    )
    jobs: list[dict] = []
    if isinstance(pages, list):
        for page in pages:
            if isinstance(page, dict):
                jobs.extend(page.get("jobs") or [])
    failed = []
    for job in jobs:
        # The chain's own write-back job is still running while it dispatches
        # the next round; an in-flight job is never evidence of anything.
        if job.get("status") != "completed":
            continue
        conclusion = job.get("conclusion")
        if conclusion in NON_ACTIONABLE_CONCLUSIONS:
            continue
        name = job.get("name", "")
        if name.startswith(CHAIN_JOB_PREFIX) or name in COMMAND_JOBS:
            continue
        if any(marker in name.lower() for marker in AGGREGATOR_MARKERS):
            continue
        failed.append(
            {
                "name": name,
                "run_id": str(job.get("run_id") or run_id),
                "job_id": str(job.get("id", "")),
                "conclusion": conclusion,
            }
        )
    return failed


def _list_artifacts(repo: str, run_id: str) -> list[dict]:
    pages = gh_json([f"repos/{repo}/actions/runs/{run_id}/artifacts?per_page=100", "--paginate", "--slurp"])
    return [entry for page in pages for entry in page.get("artifacts", [])]


def _download_artifact(repo: str, artifact_id: int, dest_dir: Path) -> None:
    """Download and extract one run artifact (the container has no unzip)."""
    result = subprocess.run(
        ["gh", "api", f"repos/{repo}/actions/artifacts/{artifact_id}/zip"],
        capture_output=True,
        timeout=900,
    )
    if result.returncode:
        raise RuntimeError(f"artifact {artifact_id} download failed")
    dest_dir.mkdir(parents=True, exist_ok=True)
    with zipfile.ZipFile(io.BytesIO(result.stdout)) as bundle:
        bundle.extractall(dest_dir)


def _target_log_paths(target: str, artifacts_root: Path) -> list[str]:
    """Per-target pytest logs inside the downloaded artifacts, if any."""
    if not artifacts_root.is_dir():
        return []
    sanitized = _sanitize_target(target)
    return sorted(
        f"{EVIDENCE_SUBDIR}/artifacts/{p.relative_to(artifacts_root).as_posix()}"
        for p in artifacts_root.rglob(f"*-{sanitized}.log")
    )


def _artifact_limit_mb() -> int:
    try:
        return int(os.getenv(ARTIFACT_LIMIT_ENV, "") or DEFAULT_MAX_ARTIFACT_MB)
    except ValueError:
        return DEFAULT_MAX_ARTIFACT_MB


def _collect_artifacts(run_ids: set[str], artifacts_root: Path) -> list[str]:
    """Download every failing run's ``selected-test-logs-*`` bundle.

    Runs before any verdict is reached.  The bundle is the complete pytest
    output; the job log is the channel that a proxy/redirect can eat.  PR
    24841 shipped a green artifact and an empty job log, and the old order
    (verdict first, artifact only for already-content records) meant the one
    usable piece of evidence was never fetched.

    Layout: ``artifacts/run-<run_id>/<artifact name>/...`` — the artifact name
    repeats across runs, so a flat layout silently overwrote one run's logs
    with another's.
    """
    notes: list[str] = []
    if artifacts_root.exists():
        shutil.rmtree(artifacts_root)
    limit_bytes = _artifact_limit_mb() * 1024 * 1024
    total = 0
    for run_id in sorted(run_ids):
        try:
            artifacts = [
                artifact
                for artifact in _list_artifacts(GITHUB_REPO, run_id)
                if str(artifact.get("name", "")).startswith("selected-test-logs")
            ]
        except (RuntimeError, OSError) as exc:
            notes.append(f"run {run_id}: artifact list failed ({exc})")
            print(f"[main2main-pr] {notes[-1]}", file=sys.stderr)
            continue
        if not artifacts:
            notes.append(f"run {run_id}: no selected-test-logs artifact")
            print(f"[main2main-pr] {notes[-1]}", file=sys.stderr)
            continue
        downloaded_here = 0
        for artifact in artifacts:
            size = int(artifact.get("size_in_bytes") or 0)
            if limit_bytes and total + size > limit_bytes:
                notes.append(
                    f"run {run_id}: {artifact['name']} skipped ({size} byte(s) > "
                    f"{ARTIFACT_LIMIT_ENV}={_artifact_limit_mb()}MB budget)"
                )
                print(f"[main2main-pr] {notes[-1]}", file=sys.stderr)
                continue
            try:
                _download_artifact(GITHUB_REPO, artifact["id"], artifacts_root / f"run-{run_id}" / artifact["name"])
            except (RuntimeError, OSError, zipfile.BadZipFile) as exc:
                notes.append(f"run {run_id}: {artifact['name']} download failed ({exc})")
                print(f"[main2main-pr] {notes[-1]}", file=sys.stderr)
                continue
            total += size
            downloaded_here += 1
        print(
            f"[main2main-pr] run {run_id}: {downloaded_here}/{len(artifacts)} artifact(s), {total} byte(s) so far",
            file=sys.stderr,
        )
    return notes


def _record_artifact_dirs(record: dict, artifacts_root: Path) -> list[Path]:
    """The artifact bundles that belong to one failed job of one run."""
    run_id = record.get("run_id") or ""
    run_dir = artifacts_root / f"run-{run_id}"
    if not run_id or not run_dir.is_dir():
        return []
    dirs = sorted(path for path in run_dir.iterdir() if path.is_dir())
    if len(dirs) > 1:
        # Same run, several matrix jobs: match the vLLM ref first, then the
        # partition ("cpu-ut card-(part 1-1)" <-> "...-cpu-0card-1-1").
        version = _NAME_VERSION_RE.search(record.get("name", ""))
        if version:
            narrowed = [path for path in dirs if f"-vllm-{version.group(1)}-" in path.name]
            dirs = narrowed or dirs
        partition = re.search(r"part (\d+-\d+)", record.get("name", ""))
        if partition and len(dirs) > 1:
            narrowed = [path for path in dirs if path.name.endswith(f"-{partition.group(1)}")]
            dirs = narrowed or dirs
    return dirs


def _artifact_text(dirs: list[Path]) -> str:
    """Concatenated log text of the given artifact bundles.

    A batch log can be several MB and the pytest summary naming the failed
    tests sits at the END of it, so the cap keeps the head AND the tail —
    truncating only the head would drop the one actionable part (PR 24841's
    `1-cpu-ut.log` is 7.5 MB with the summary at line 57k).
    """
    chunks: list[str] = []
    for directory in dirs:
        for path in sorted(directory.rglob("*.log")):
            try:
                text = path.read_text(encoding="utf-8", errors="replace")
            except OSError:
                continue
            if len(text) > _ARTIFACT_TEXT_LIMIT:
                half = _ARTIFACT_TEXT_LIMIT // 2
                text = text[:half] + "\n…[truncated]…\n" + text[-half:]
            chunks.append(text)
    return "\n".join(chunks)


def _upgrade_from_artifacts(record: dict, artifacts_root: Path, classify_log) -> None:
    """Attach a record's artifact logs and re-classify an unreadable/silent one.

    The bundle is ALWAYS attached to ``artifact_text``: it is the clean
    ``pytest`` log, so target extraction must see it even when the job log was
    readable enough to be classified ``content`` (PR 24841: a 15.5 MB
    gh-downloaded job log classified content while its 7.5 MB bundle held the
    three FAILED lines the parser needed).  Only an upgrade is accepted for
    the classification itself: an artifact that says nothing cannot turn a
    readable "infra" verdict into "unknown".
    """
    dirs = _record_artifact_dirs(record, artifacts_root)
    if not dirs:
        return
    record["artifact_logs"] = [
        f"{EVIDENCE_SUBDIR}/artifacts/{path.relative_to(artifacts_root).as_posix()}"
        for directory in dirs
        for path in sorted(directory.rglob("*.log"))
    ]
    text = _artifact_text(dirs)
    record["artifact_text"] = text
    if record["classification"] not in ("infra", "unknown"):
        return
    upgraded = classify_log(text)
    print(
        f"[main2main-pr] {record['name']}: job log {record.get('bytes', 0)} byte(s) "
        f"({record['classification']}) -> artifact {len(text)} byte(s) ({upgraded})",
        file=sys.stderr,
    )
    if upgraded in ("content", "rebase", "csrc"):
        record["classification"] = upgraded
        record["log_source"] = "artifact"
        record["fetch_error"] = record.get("fetch_error") or "job log unreadable; classified from the artifact"


def _record_text(record: dict) -> str:
    """Every readable line of evidence for one job (job log + artifact logs)."""
    return "\n".join(part for part in (record.get("log_text"), record.get("artifact_text")) if part)


def _report_unparsed_failures(name: str, text: str) -> None:
    """Dump a few FAILED-bearing lines when a content job yields no target.

    Round 1 of PR 24841 refused with "no pytest target could be parsed" while
    the log plainly carried three FAILED lines (they sat behind a
    ``<job>\\t<step>\\t<timestamp>`` prefix).  The refusal does not upload the
    evidence artifact, so the job log is the only place the next occurrence
    can be diagnosed from — show what actually matched the marker.
    """
    lines = [line.strip() for line in _monitor().normalize_log(text).splitlines() if "FAILED" in line]
    if not lines:
        print(f"[main2main-pr] {name}: no FAILED marker anywhere in the evidence", file=sys.stderr)
        return
    print(
        f"[main2main-pr] {name}: {len(lines)} evidence line(s) carry FAILED but none parsed as a target:",
        file=sys.stderr,
    )
    for line in lines[:3]:
        print(f"[main2main-pr]   {line[:200]}", file=sys.stderr)


def _is_test_job(name: str) -> bool:
    return any(marker in (name or "").lower() for marker in TEST_JOB_MARKERS)


def _job_evidence(records: list[dict]) -> list[dict]:
    """Per-job diagnostics that survive the round even when nothing is fixed."""
    return [
        {
            "name": record.get("name", ""),
            "run_id": record.get("run_id", ""),
            "job_id": record.get("job_id", ""),
            "conclusion": record.get("conclusion", ""),
            "classification": record.get("classification", ""),
            "source": record.get("log_source") or ("job-log" if record.get("bytes") else ""),
            "bytes": record.get("bytes", 0),
            # Per-job parse result: "content but 0 targets" is exactly the shape
            # that refused round 1 of PR 24841, and it must be visible in the
            # evidence rather than only in the PR comment.
            "targets": len(record.get("targets") or []),
            "artifact_logs": len(record.get("artifact_logs") or []),
            "fetch_error": record.get("fetch_error", ""),
        }
        for record in records
    ]


def _write_scan_evidence(
    evidence: Path,
    payload: dict,
    records: list[dict],
    superseded: list[dict],
    cancelled: list[dict],
) -> None:
    """Write ``scan.json`` plus a human-readable ``summary.md``.

    Written on EVERY outcome, including "nothing actionable": the old
    ``has_fixables == false`` path left no artifact at all, so a misclassified
    round could not be investigated afterwards (PR 24841).
    """
    evidence.mkdir(parents=True, exist_ok=True)
    document = {
        **payload,
        "jobs": _job_evidence(records),
        "superseded": [
            {
                "name": check.get("name", ""),
                "conclusion": check.get("conclusion", ""),
                "details_url": check.get("details_url", ""),
            }
            for check in superseded
        ],
        "cancelled": [check.get("name", "") for check in cancelled],
    }
    (evidence / "scan.json").write_text(json.dumps(document, indent=2), encoding="utf-8")

    lines = [
        f"# main2main fix scan — PR {payload.get('pr')} round {payload.get('round')}",
        "",
        f"- head sha: `{payload.get('head_sha', '')}`",
    ]
    evidence_head_sha = payload.get("evidence_head_sha", "")
    if evidence_head_sha and evidence_head_sha != payload.get("head_sha"):
        lines.append(f"- evidence head sha: `{evidence_head_sha}`")
    lines += [
        f"- has fixables: `{payload.get('has_fixables')}`",
        f"- failed checks examined: {len(records)}",
        "",
        "| check | conclusion | classification | source | bytes | targets | artifact logs | fetch error |",
        "| --- | --- | --- | --- | --- | --- | --- | --- |",
    ]
    for entry in document["jobs"]:
        lines.append(
            f"| {entry['name']} | {entry['conclusion']} | {entry['classification']} | "
            f"{entry['source'] or '-'} | {entry['bytes']} | {entry['targets']} | "
            f"{entry['artifact_logs']} | {entry['fetch_error'] or '-'} |"
        )
    if document["superseded"]:
        lines += ["", "## Superseded check-runs (older attempt, not evidence)"]
        lines += [f"- {entry['name']} ({entry['conclusion']})" for entry in document["superseded"]]
    if document["cancelled"]:
        lines += ["", "## Cancelled-only check names (no attempt completed)"]
        lines += [f"- {name}" for name in document["cancelled"]]
    if document.get("notes"):
        lines += ["", "## Notes"]
        lines += [f"- {note}" for note in document["notes"]]
    (evidence / "summary.md").write_text("\n".join(lines) + "\n", encoding="utf-8")


# --- Scan stage ---


def _build_digest(
    records: list[dict],
    infra: list[dict],
    notes: list[str],
    artifacts_root: Path,
    version_targets: dict[str, list[str]] | None = None,
) -> str:
    lines: list[str] = []
    # Lane-first framing: the per-record "vllm ref under test" line is easy to
    # skim past, and a round that fixes only one lane's failures ships a no-op
    # for the other (PR 25714: round 1 repaired the main-lane contract failure
    # while both release-lane failures sat unaddressed in the same evidence).
    lanes = [(ref, lane_targets) for ref, lane_targets in (version_targets or {}).items() if lane_targets]
    if lanes:
        lines += ["## Failed targets by vLLM lane"]
        for ref, lane_targets in lanes:
            lines.append(f"- vllm@{ref}: {len(lane_targets)} target(s): " + ", ".join(lane_targets))
        lines += [
            "",
            "Every lane above is verified independently after the fix: a failure that",
            "appears on only one lane needs a fix that changes THAT lane's behaviour.",
        ]
    lines += ["## Failing checks to repair"]
    for record in records:
        lines += ["", f"### {record['name']} ({record.get('conclusion', '?')})"]
        if record.get("vllm_ref"):
            lines.append(f"vllm ref under test: `{record['vllm_ref']}`")
        lines.append(f"full log: {record['log']}")
        if record.get("fetch_error") and not record.get("bytes"):
            lines.append(f"job log unavailable: {record['fetch_error']}")
        for path in record.get("artifact_logs", []):
            lines.append(f"run log (pytest): {path}")
        if record.get("codeql_findings"):
            lines.append("codeql findings: " + ", ".join(record["codeql_findings"]))
        job_targets = record.get("targets")
        if job_targets is None:
            job_targets = _extract_failed_targets(_record_text(record))
        if job_targets:
            lines.append("failed targets: " + ", ".join(job_targets))
            for target in job_targets:
                for path in _target_log_paths(target, artifacts_root):
                    lines.append(f"per-target log ({target}): {path}")
        elif _is_test_job(record["name"]):
            lines.append(
                "NOTE: the deterministic parser found no pytest target in this log. "
                "Read the full log above and report every FAILED tests/** node id in "
                "your summary's check_targets (see the rule in the instructions)."
            )
        lines.append("log tail:")
        lines += _tail(_record_text(record))
    if infra:
        lines += ["", "## Environmental failures (reported, not fixed)"]
        lines += [f"- {record['name']} ({record.get('conclusion', '?')})" for record in infra]
    if notes:
        lines += ["", "## Notes"]
        lines += [f"- {note}" for note in notes]
    return "\n".join(lines)


def _scan_document(
    pr: int,
    round_no: int,
    head_sha: str,
    pr_branch: str,
    has_fixables: bool,
    infra: list[dict],
    unknown: list[dict],
    notes: list[str],
    **extra,
) -> dict:
    return {
        "pr": pr,
        "round": round_no,
        "head_sha": head_sha,
        "pr_branch": pr_branch,
        "has_fixables": has_fixables,
        "infra_jobs": [record["name"] for record in infra],
        "unknown_jobs": [record["name"] for record in unknown],
        "notes": notes,
        **extra,
    }


def _version_targets_from_records(content: list[dict], vllm_versions: list[str]) -> dict[str, list[str]]:
    """Group the failed targets under the vLLM version each failed on.

    A target is verified on the version(s) it actually failed on, not on
    every version of a cross product — a skewed failure split (one a2-1
    target on the release lane) must not fan the other lane's runner
    groups onto it too.  A record whose vLLM version could not be resolved
    keeps the conservative behaviour: its targets join every known
    version, which is exactly what the flat cross product ran.
    """
    version_targets: dict[str, list[str]] = {ref: [] for ref in vllm_versions}
    for record in content:
        ref = record.get("vllm_ref")
        for target in record.get("targets") or []:
            buckets = [version_targets[ref]] if ref else list(version_targets.values())
            for bucket in buckets:
                if target not in bucket:
                    bucket.append(target)
    return version_targets


def scan_stage(pr: int, round_no: int, source_run_id: str, wait_minutes: int) -> int:
    """Collect and classify the round's failures; write the evidence."""
    classify_log = _monitor().classify_log

    if not 1 <= round_no <= MAX_ROUNDS:
        comment(pr, f"[Bot]: main2main fix round {round_no} is outside the retry budget (1-{MAX_ROUNDS}).")
        print(f"[main2main-pr] round {round_no} out of range", file=sys.stderr)
        return 1

    pull = gh_json([f"repos/{GITHUB_REPO}/pulls/{pr}"])
    eligible, reason = is_auto_pr(pull)
    if not eligible:
        comment(pr, f"[Bot]: main2main fix refused: {reason}.")
        print(f"[main2main-pr] refused: {reason}", file=sys.stderr)
        return 1

    head_sha = pull["head"]["sha"]
    head_short = head_sha[:12]
    superseded: list[dict] = []
    cancelled: list[dict] = []
    discovery: dict = {}
    bad_statuses: list[dict] = []
    gate_failure: dict | None = None
    notes: list[str] = []
    used_fallback = False
    if source_run_id:
        failed_jobs = _failed_from_run(GITHUB_REPO, source_run_id)
    else:
        # Probe once first: a settled verdict on the current head wins.  If the
        # head carries no CI suite status at all (another command pushed a new
        # head and nobody re-armed CI yet), fall back to the PR's latest
        # ci-gate failure instead of idling for the full wait window.
        ci_state = _await_ci(GITHUB_REPO, head_sha, 0)
        if ci_state is None:
            statuses_now = _commit_statuses(GITHUB_REPO, head_sha)
            has_suite_ci = any(
                status.get("context") in CI_SUITE_CONTEXTS for status in statuses_now
            )
            fallback = None if has_suite_ci else _latest_ci_failure_evidence(pr, head_sha)
            if fallback is not None:
                used_fallback = True
                evidence_head_sha = fallback["evidence_head_sha"]
                failed_jobs = fallback["failed_jobs"]
                suites = ", ".join(fallback.get("failed_suites") or [])
                discovery = {
                    "evidence_head_sha": evidence_head_sha,
                    "evidence_source": fallback.get("evidence_source", "ci_gate_report"),
                    "evidence_run_ids": fallback.get("run_ids", []),
                    "evidence_suites": fallback.get("failed_suites", []),
                }
                if evidence_head_sha[:12].lower() == head_short.lower():
                    note = (
                        f"CI suite statuses on the current head `{head_short}` are not "
                        f"published yet; repairing its latest ci-gate failure report ({suites})."
                    )
                    comment(
                        pr,
                        f"[Bot]: main2main fix: CI suite statuses on the current PR head "
                        f"`{head_short}` are not published yet; using its latest ci-gate "
                        f"failure report ({suites}) as evidence.",
                    )
                else:
                    note = (
                        f"The current head `{head_short}` has no CI verdict yet; the "
                        f"evidence is the most recent usable CI failure from previous head "
                        f"`{evidence_head_sha[:12]}` ({suites}), applied to the current head."
                    )
                    comment(
                        pr,
                        f"[Bot]: main2main fix: the current PR head `{head_short}` has no CI "
                        f"verdict yet; using the most recent usable CI failure from previous "
                        f"head `{evidence_head_sha[:12]}` ({suites}) as evidence. The fix "
                        f"will be applied and verified on the current head.",
                    )
                notes.append(note)
            else:
                ci_state = _await_ci(GITHUB_REPO, head_sha, wait_minutes)
        if ci_state is not None:
            checks, statuses = ci_state
            failed_jobs, superseded, cancelled = _split_failures(checks)
            status_run_ids = _status_run_ids(statuses)
            if not status_run_ids:
                status_run_ids = _discover_pr_run_ids(GITHUB_REPO, pr, head_sha)
                if status_run_ids:
                    print(
                        f"[main2main-pr] no commit status linked a run; discovered run(s) "
                        f"{', '.join(status_run_ids)} from the Actions runs API",
                        file=sys.stderr,
                    )
            status_jobs: list[dict] = []
            for run_id in status_run_ids:
                status_jobs.extend(_failed_from_run(GITHUB_REPO, run_id))
            failed_jobs = _dedupe_jobs(failed_jobs + status_jobs)
            bad_statuses = [
                status
                for status in statuses
                if status.get("state") in ("failure", "error", "pending")
            ]
            gate_failure = _gate_failure(checks)
            discovery = {
                "suite_statuses": [
                    {
                        "context": status.get("context", ""),
                        "state": status.get("state", ""),
                        "target_url": status.get("target_url", ""),
                    }
                    for status in statuses
                ],
                "status_runs": status_run_ids,
            }
            if superseded:
                print(
                    f"[main2main-pr] {len(superseded)} superseded check(s) ignored "
                    "(an older attempt of the same check)",
                    file=sys.stderr,
                )
            if cancelled:
                print(
                    f"[main2main-pr] {len(cancelled)} check(s) with no completed attempt: "
                    + ", ".join(str(check.get("name", "")) for check in cancelled),
                    file=sys.stderr,
                )
        elif not used_fallback:
            comment(
                pr,
                "[Bot]: main2main fix: CI on the PR head has not finished yet (or has not "
                "started). Wait for it to finish, then re-invoke `/main2main --fix` so the "
                "failures can be collected.",
            )
            print(json.dumps({"ok": True, "has_fixables": False, "head_sha": head_sha}))
            return 0

    evidence = EVIDENCE_DIR
    logs_dir = evidence / "logs"
    logs_dir.mkdir(parents=True, exist_ok=True)
    records: list[dict] = []
    for job in failed_jobs:
        log_path = logs_dir / f"{_safe_name(job['name'])[:64]}-{job['job_id']}.log"
        if job["job_id"]:
            text, fetch_error = _download_job_log(GITHUB_REPO, job["job_id"], log_path)
        else:
            text, fetch_error = "", "no job id in the check-run"
            log_path.write_text("", encoding="utf-8")
        records.append(
            {
                **job,
                "classification": classify_log(text),
                "log_text": text,
                "log": f"{EVIDENCE_SUBDIR}/logs/{log_path.name}",
                "bytes": len(text),
                "fetch_error": fetch_error,
            }
        )

    # The pytest bundles are fetched for EVERY failing run, before any verdict
    # is reached: they are the only evidence when the job-log download fails,
    # and re-classifying from them is what turns a silent "environmental" into
    # an actionable failure (PR 24841).
    artifacts_root = evidence / "artifacts"
    notes.extend(_collect_artifacts({r["run_id"] for r in records if r["run_id"]}, artifacts_root))
    for record in records:
        _upgrade_from_artifacts(record, artifacts_root, classify_log)

    blockers = [r for r in records if r["classification"] in ("rebase", "csrc")]
    infra = [r for r in records if r["classification"] == "infra"]
    unknown = [r for r in records if r["classification"] == "unknown"]
    content = [r for r in records if r["classification"] == "content"]

    if blockers:
        comment(
            pr,
            "[Bot]: main2main fix: a failing check carries a rebase/csrc signature "
            f"(`{blockers[0]['name']}`). That is repo state, not test content — run "
            "`/main2main --rebase` first; re-invoke `/main2main --fix` afterwards for "
            "whatever still fails.",
        )
        _write_scan_evidence(
            evidence,
            _scan_document(
                pr, round_no, head_sha, pull["head"]["ref"], False, infra, unknown, notes, **discovery
            ),
            records,
            superseded,
            cancelled,
        )
        print(json.dumps({"ok": True, "has_fixables": False, "head_sha": head_sha}))
        return 0

    if not content:
        document = _scan_document(
            pr, round_no, head_sha, pull["head"]["ref"], False, infra, unknown, notes, **discovery
        )
        if unknown:
            body = [
                "[Bot]: main2main fix: the log of "
                f"{len(unknown)} failing check(s) could not be read, so the failure could not "
                "be classified:",
                "",
            ]
            body += [
                f"- {record['name']} (job {record.get('job_id') or '?'}: "
                f"{record.get('fetch_error') or 'empty log'})"
                for record in unknown
            ]
            body += [
                "",
                "This is NOT an environment verdict — the evidence was unavailable. The per-job "
                "diagnostics are in the `fix-evidence` artifact; re-invoke `/main2main --fix` once "
                "the logs are retrievable.",
            ]
            comment(pr, "\n".join(body))
            _write_scan_evidence(evidence, document, records, superseded, cancelled)
            print(json.dumps({"ok": True, "has_fixables": False, "head_sha": head_sha}))
            return 1
        if infra:
            body = [
                "[Bot]: main2main fix: the log of every failing check was readable and carries no "
                "test or lint failure signature, so these look environmental (runner/setup) — "
                "there is nothing to auto-fix:",
                "",
            ]
            body += [f"- {record['name']} ({record.get('conclusion', '?')})" for record in infra]
            body += [
                "",
                "Rerun the failed jobs, or re-invoke `/main2main --fix` once they have been rerun.",
            ]
            comment(pr, "\n".join(body))
        elif not records:
            names = [str(check.get("name", "")) for check in superseded]
            if bad_statuses:
                body = [
                    "[Bot]: main2main fix: a CI suite status on the PR head is not green, but "
                    "no actionable failed job was found for it:",
                    "",
                ]
                body += [
                    f"- `{status.get('context', '')}` = {status.get('state', '')}"
                    + (
                        f" ({status.get('target_url', '')})"
                        if status.get("target_url")
                        else ""
                    )
                    for status in bad_statuses
                ]
                body += [
                    "",
                    "This is not a green verdict. Check the suite run's jobs manually or "
                    "re-invoke `/main2main --fix` once it finishes.",
                ]
                comment(pr, "\n".join(body))
            elif gate_failure is not None:
                output = gate_failure.get("output") or {}
                gate_detail = " ".join(
                    part
                    for part in (
                        str(output.get("title") or "").strip(),
                        str(output.get("summary") or "").strip(),
                    )
                    if part
                )
                body = [
                    "[Bot]: main2main fix: the `ci-gate` check failed, but no failing CI suite "
                    "status was found. This is usually a non-CI gate condition (for example "
                    "missing CODEOWNERS approval, a nightly-failure label, or a waiver), not a "
                    "test failure — nothing to auto-fix.",
                ]
                if gate_detail:
                    body += ["", gate_detail[:1500]]
                comment(pr, "\n".join(body))
            elif cancelled:
                body = [
                    "[Bot]: main2main fix: no actionable failure — the check(s) below never "
                    "completed (every attempt was cancelled or replaced), so their state is not "
                    "evidence:",
                    "",
                ]
                body += [f"- {check.get('name', '')}" for check in cancelled]
                if names:
                    body += ["", "Superseded earlier attempts: " + ", ".join(names)]
                body += [
                    "",
                    "This is not a green verdict. Re-invoke `/main2main --fix` once the latest run finishes.",
                ]
                comment(pr, "\n".join(body))
            elif names:
                body = [
                    "[Bot]: main2main fix: no actionable failure — the earlier failing attempt(s) "
                    "were replaced by a newer run of the same check:",
                    "",
                ]
                body += [f"- {name}" for name in names]
                comment(pr, "\n".join(body))
            else:
                comment(pr, "[Bot]: main2main fix: CI on the PR head is green; nothing to do.")
        _write_scan_evidence(evidence, document, records, superseded, cancelled)
        print(json.dumps({"ok": True, "has_fixables": False, "head_sha": head_sha}))
        return 0

    targets: list[str] = []
    precommit_failed = False
    codeql_failed = False
    vllm_refs: list[str] = []
    for record in content:
        text = _record_text(record)
        # Parse once per job: the text can be ~20 MB (a gh-prefixed 15.5 MB job
        # log plus its 7.5 MB artifact bundle) and the digest, the refusal
        # guard and the evidence all read the same result.
        record["targets"] = _extract_failed_targets(text)
        targets.extend(record["targets"])
        codeql_findings = _extract_codeql_findings(text)
        if codeql_findings:
            record["codeql_findings"] = codeql_findings
            codeql_failed = True
        print(
            f"[main2main-pr] {record['name']}: {record['classification']} "
            f"(job log {record.get('bytes', 0)} byte(s), "
            f"{len(record.get('artifact_logs') or [])} artifact log(s)) "
            f"-> {len(record['targets'])} target(s)"
            + (f", codeql {len(codeql_findings)} finding(s)" if codeql_findings else ""),
            file=sys.stderr,
        )
        if not record["targets"] and _is_test_job(record["name"]):
            _report_unparsed_failures(record["name"], text)
        precommit_failed = precommit_failed or "pre-commit" in record["name"].lower()
        # The job name's matrix value is the primary source (the chain's own
        # verify jobs are named for it); the checkout log is the fallback for
        # upstream jobs whose names predate the convention.
        name_match = _NAME_VERSION_RE.search(record["name"])
        vllm_ref = name_match.group(1) if name_match else _extract_vllm_ref(text)
        if vllm_ref:
            record["vllm_ref"] = vllm_ref
            vllm_refs.append(vllm_ref)
        if "PR title must contain" in text:
            notes.append(
                "the PR title lacks a required prefix ([BugFix], [Feature], ...) — rename the "
                "PR, the agent cannot fix that"
            )
    targets = list(dict.fromkeys(targets))
    if not vllm_refs:
        for name in _artifact_names(artifacts_root):
            match = _ARTIFACT_VERSION_RE.match(name)
            if match:
                vllm_refs.append(match.group(1))
    vllm_versions = list(dict.fromkeys(vllm_refs))
    version_targets = _version_targets_from_records(content, vllm_versions)

    # A content test job whose log yields no parsable pytest target used to
    # refuse the round right here ("no pytest target could be parsed",
    # PR 24841).  That shape keeps recurring with every log layout the parser
    # has not seen (the `-q -rs` FAILURES-section of PR 26608), so the
    # refusal moved to the apply stage: the blind check is flagged
    # `needs_target_extraction`, the fix agent reads its raw log and names
    # the failed tests itself (validated against the worktree), and the round
    # is refused only when the agent cannot resolve one either.  Content that
    # is neither a test job (nothing for the agent to extract) nor pre-commit
    # nor carries targets still refuses here — nothing in the chain could
    # verify a fix for it.  `MAIN2MAIN_FIX_AGENT_TARGETS=0` restores the
    # scan-time refusal.
    blind = [
        record["name"]
        for record in content
        if _is_test_job(record["name"]) and not record["targets"]
    ]
    agent_targets_disabled = os.environ.get(AGENT_TARGETS_ENV, "1").lower() in (
        "0",
        "false",
        "no",
        "off",
    )
    if (
        (blind and agent_targets_disabled)
        or not (targets or precommit_failed or codeql_failed or blind)
    ):
        detail = blind or [record["name"] for record in content]
        body = [
            "[Bot]: main2main fix: the failing check(s) below run tests, but no pytest target "
            "could be parsed from the evidence, so a fix could not be verified:",
            "",
        ]
        body += [f"- {name}" for name in detail]
        body += [
            "",
            "Nothing was pushed. Evidence read: "
            + "; ".join(
                f"{record['name']} = job log {record.get('bytes', 0)} byte(s) + "
                f"{len(record.get('artifact_logs') or [])} artifact log(s)"
                for record in content
            )
            + ". It stays on the runner (`/tmp/main2main-fix`); re-run `/main2main --fix` to "
            "collect it again, or repair manually.",
        ]
        comment(pr, "\n".join(body))
        _write_scan_evidence(
            evidence,
            _scan_document(
                pr,
                round_no,
                head_sha,
                pull["head"]["ref"],
                False,
                infra,
                unknown,
                notes,
                targets=targets,
                **discovery,
            ),
            records,
            superseded,
            cancelled,
        )
        print(json.dumps({"ok": True, "has_fixables": False, "head_sha": head_sha}))
        return 1

    digest = _build_digest(content, infra, notes, artifacts_root, version_targets)
    document = _scan_document(
        pr,
        round_no,
        head_sha,
        pull["head"]["ref"],
        True,
        infra,
        unknown,
        notes,
        digest=digest,
        targets=targets,
        precommit_failed=precommit_failed,
        codeql_failed=codeql_failed,
        vllm_versions=vllm_versions,
        version_targets=version_targets,
        # Content test jobs the deterministic parser read 0 targets from:
        # the apply stage's fix agent extracts their failed node ids from
        # the raw logs (see `_merge_agent_targets`).
        needs_target_extraction=blind,
        # Machine-readable per-check view of the content failures: the apply
        # stage's coverage check (see `_uncovered_checks`) reads this to know
        # which checks the fix summary must account for.
        checks=[
            {
                "name": record["name"],
                "vllm_ref": record.get("vllm_ref", ""),
                "targets": list(record.get("targets") or []),
            }
            for record in content
        ],
        **discovery,
    )
    _write_scan_evidence(evidence, document, records, superseded, cancelled)

    body = f"[Bot]: main2main fix (round {round_no}): {len(content)} failing check(s) to repair"
    if targets:
        body += f", {len(targets)} failed test target(s)"
    if blind:
        body += (
            f"; {len(blind)} test-job check(s) carry failures the log parser could not "
            "route — the fix agent reads their raw logs and names the failed tests itself"
        )
    if precommit_failed:
        body += "; pre-commit"
    if codeql_failed:
        body += "; codeql"
    if infra:
        body += f"; {len(infra)} environmental failure(s) reported only"
    if unknown:
        body += f"; {len(unknown)} unreadable log(s) reported only"
    body += ".\n\nFixing on a verification branch — the PR head only moves after the targeted verification passes."
    comment(pr, body)
    print(json.dumps({"ok": True, "has_fixables": True, "head_sha": head_sha}))
    return 0


def _artifact_names(artifacts_root: Path) -> list[str]:
    """Names of the downloaded bundles (the directories one level below a run)."""
    if not artifacts_root.is_dir():
        return []
    return sorted({path.name for path in artifacts_root.glob("run-*/*") if path.is_dir()})


# --- Apply stage ---


def _sync_fork_main(workspace: Path) -> str:
    """Fast-forward the fork's main to upstream main; return the SHA.

    ``_selected_tests.yaml`` rebases its checkout onto ``origin main`` — from
    a fork checkout that means the fork's main, so it has to carry the
    upstream state before verification runs.

    The fork's main is the flow's own mirror, so a diverged one is reset with a
    lease against the tip read first (the ref has a single writer, the flow's
    concurrency group).  No fetch is needed for that: ``ls-remote`` is one
    round trip and the tip is all the lease requires.
    """
    sha = fetch_upstream(workspace)
    fork_main = ls_remote(workspace, "refs/heads/main")
    if fork_main == sha:
        return sha
    if fork_main:
        lease = (f"--force-with-lease=refs/heads/main:{fork_main}",)
        what = "reset fork main"
    else:
        lease = ()
        what = "create fork main"
    git_net(
        workspace,
        "push",
        "--progress",
        *lease,
        "{url}",
        f"{sha}:refs/heads/main",
        what=what,
        timeout=PUSH_TIMEOUT,
    )
    return sha


def _read_pin(workspace: Path) -> str:
    """The PR's primary vLLM ref, used when the evidence named none."""
    try:
        return (workspace / VLLM_PIN_FILE).read_text(encoding="utf-8").strip()
    except OSError:
        return "main"


def _assert_targets_routed(workspace: Path, targets: list[str], groups: list[dict]) -> None:
    """Every failed target that still exists must land on a runner group.

    A fix may legitimately delete a broken test, so a target whose file the
    agent removed is accepted without a group; one that still exists must be
    verified or the write-back would ship an unverified fix.
    """
    routed: set[str] = set()
    files: set[str] = set()
    for group in groups:
        tests = group.get("tests", "")
        for test in tests.split() if isinstance(tests, str) else list(tests):
            routed.add(test)
            files.add(_node_file(test))
    for target in targets:
        if target in routed or _node_file(target) in files:
            continue
        if (workspace / _node_file(target)).exists():
            raise RuntimeError(f"failed target {target} was not routed onto any runner group")


def _collapse_groups(groups: list[dict]) -> list[dict]:
    """Merge every group of one card-type family into its largest runner.

    ``select_tests.py`` splits every partition into ``partition: count``
    load-balanced buckets — parallelism tuned for the full PR CI, where dozens
    of one-card tests amortize seven a2 slots.  A fix round verifies only the
    failed node ids, and the same fan-out turned its 15 targets into 24
    runner jobs (PR 24841 run 48033319467: 7 a2-1 + 5 a3-2 buckets, times
    the two vLLM versions the failures were seen on), each paying the full
    checkout/install setup.

    The collapse folds two levels at once, both automatic for future labels:

    * the buckets of one partition fold into that partition's runner;
    * the partitions of one card-type family fold onto the family's largest
      runner: ``a3-2`` + ``a3-4`` become one ``a3-4`` job, ``310p-1/2/4``
      become one ``310p-4`` job.  ``run_selected_tests.sh`` reads the card
      count only for log/cache naming — each target drives its own world
      size — and the labels of one family share their image tag and csrc
      cache target, so a 2-card target on the 4-card runner sees an
      identical environment.

    The family key is the partition name without its trailing card count
    (``a3-2`` -> ``a3``), so ``a3-8`` / ``a5-2`` / ``a5-8`` ... need no
    registration here, while distinct machine classes (``a3-800i`` vs
    ``a3-800t``) stay distinct partitions and never cross-merge.  A family
    that arrives as a single group keeps its own runner: a lone ``a3-2``
    set must not occupy a scarcer 4-card machine for no job-count gain.

    ``MAIN2MAIN_FIX_COLLAPSE_GROUPS=0`` restores the fan-out for a round
    whose failures are numerous enough to need the wall-clock parallelism.
    """
    if os.environ.get("MAIN2MAIN_FIX_COLLAPSE_GROUPS", "1") == "0":
        return groups

    def group_tests(group: dict) -> list[str]:
        tests = group.get("tests", "")
        return tests.split() if isinstance(tests, str) else [str(t) for t in tests]

    def family_key(group: dict) -> str:
        name = str(group.get("partition_name") or group.get("runner") or group.get("npu_type") or "?")
        return re.sub(r"-\d+$", "", name)

    def card_count(group: dict) -> int:
        try:
            return int(group.get("num_npus") or 0)
        except (TypeError, ValueError):
            return 0

    families: dict[str, dict] = {}
    order: list[str] = []
    for group in groups:
        key = family_key(group)
        if key not in families:
            first = dict(group)
            first["partition"] = "1-1"
            first["_tests"] = set(group_tests(group))
            families[key] = first
            order.append(key)
            continue
        current = families[key]
        current["_tests"].update(group_tests(group))
        if card_count(group) > card_count(current):
            # The larger runner of the family takes over: its identity
            # (runner label, image tag, csrc cache target) wins and the
            # accumulated test set rides along.
            larger = dict(group)
            larger["partition"] = "1-1"
            larger["_tests"] = current["_tests"]
            families[key] = larger

    result: list[dict] = []
    for key in order:
        merged = families[key]
        tests = merged.pop("_tests")
        merged["tests"] = " ".join(sorted(tests))
        result.append(merged)
    return result


def _route_targets(
    workspace: Path, targets: list[str], list_name: str = "failed-targets.txt"
) -> list[dict]:
    """Route the failed targets through the repo's own selection script.

    ``select_tests.py`` maps each target to the runner group CI itself uses
    (UT -> CPU pool, E2E -> the hardware it belongs to), so the hardware
    allocation stays with the repo's configuration instead of living here.

    The script writes ``key=value`` lines to ``$GITHUB_OUTPUT`` when that
    variable is set and to stdout otherwise — and the fix chain runs inside an
    Actions step, so the inherited environment would send ``test_groups`` to
    the workflow's output file and leave our parser with nothing (PR 24841
    round 1: "select_tests.py printed no test_groups output" after the agent
    had already fixed the tree).  The copy of the environment handed to the
    child therefore drops ``GITHUB_OUTPUT``.
    """
    if not targets:
        return []
    import importlib.util

    if importlib.util.find_spec("yaml") is None and not pip_install("pyyaml"):
        raise RuntimeError("pyyaml is not available for select_tests.py")
    if not (workspace / SELECT_TESTS).is_file():
        raise RuntimeError(f"{SELECT_TESTS} not found in the workspace")
    list_file = FIX_DIR / list_name
    list_file.parent.mkdir(parents=True, exist_ok=True)
    list_file.write_text("\n".join(targets) + "\n", encoding="utf-8")
    env = {key: value for key, value in os.environ.items() if key != "GITHUB_OUTPUT"}
    result = subprocess.run(
        [sys.executable, SELECT_TESTS, "--test-list-file", str(list_file)],
        cwd=str(workspace),
        capture_output=True,
        text=True,
        timeout=600,
        env=env,
    )
    if result.returncode:
        raise RuntimeError(f"select_tests.py failed: {(result.stderr or result.stdout).strip()[-1000:]}")
    for line in result.stdout.splitlines():
        if line.startswith("test_groups="):
            raw = json.loads(line.partition("=")[2])
            groups = _collapse_groups(raw)
            if len(groups) < len(raw):
                print(
                    f"[main2main-pr] collapsed {len(raw)} runner group(s) into {len(groups)} "
                    "(one per card-type family, onto its largest runner; "
                    "MAIN2MAIN_FIX_COLLAPSE_GROUPS=0 restores the fan-out)",
                    file=sys.stderr,
                )
            _assert_targets_routed(workspace, targets, groups)
            return groups
    detail = f"{result.stdout}\n{result.stderr}".strip()[-1500:] or "no output at all"
    raise RuntimeError(f"select_tests.py printed no test_groups output:\n{detail}")


def _precommit_argv() -> list[str]:
    which = shutil.which("pre-commit")
    return [which] if which else [sys.executable, "-m", "pre_commit"]


def _run_precommit(workspace: Path) -> tuple[bool, str]:
    """One pre-commit pass over the whole tree, mirroring the CI lint job."""
    env = dict(os.environ)
    env.setdefault("SHELLCHECK_OPTS", "--exclude=SC2046,SC2006,SC2086")
    env.setdefault("GOPROXY", "https://repo.huaweicloud.com/repository/goproxy/")
    env.setdefault("GONOSUMDB", "*")
    try:
        result = subprocess.run(
            [*(_precommit_argv()), "run", "--all-files", "--hook-stage", "manual", "--show-diff-on-failure"],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=1800,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return True, f"skipped (pre-commit could not run: {exc})"
    output = f"{result.stdout}\n{result.stderr}"
    if result.returncode == 0:
        return True, "pre-commit passed"
    if not _HOOK_FAILURE_RE.search(output):
        # A failing run without a single hook finding is an environment
        # failure (hook installation, missing binaries); the upstream
        # pre-commit job stays the gate.
        return True, f"skipped (pre-commit could not run: {output.strip()[-800:]})"
    return False, output.strip()[-4000:]


def verify_precommit(workspace: Path) -> tuple[bool, str]:
    """Run the repo's pre-commit hooks on the whole tree.

    Auto-fixing hooks (``ruff --fix``, codespell ``--fix``, ...) rewrite
    files on a failing run, so a failed first pass that changed the tree gets
    one immediate second pass before the caller decides.
    """
    if shutil.which("pre-commit") is None and not pip_install("pre-commit"):
        return True, "skipped (pre-commit not installable; the CI pre-commit job remains the gate)"
    ok, output = _run_precommit(workspace)
    if not ok and changed_paths(workspace):
        ok, output = _run_precommit(workspace)
    return ok, output


# --- Local mypy gate (PR 25740) ---
#
# The repo's pre-commit hooks never run mypy: it is a separate step of the CI
# pre-commit job, which checks the vllm tree out at the verified main commit
# onto PYTHONPATH and runs `tools/mypy.sh` (``mypy --follow-imports skip
# --check-untyped-defs``) over ``vllm_ascend``, ``examples`` and ``tests``.
# The fix chain's local gates were therefore structurally blind to it: PR
# 25740's agent restored a compat shim byte-identically, shipped green ruff +
# green targeted UT, and the CI mypy step rejected the head with the same
# three ``[attr-defined]`` errors — twice (the round before, the agent had
# deleted the same shim to silence mypy, which broke cpu-ut).  This gate
# mirrors the CI invocation over the fix's own changed files so the
# monkey-patch class is caught before the push.

MYPY_GATE_ENV = "MAIN2MAIN_FIX_MYPY_GATE"
MYPY_TIMEOUT = 600
VLLM_SOURCE_TIMEOUT = 600
# CI's pre-commit job validates the pin the same way before checking it out;
# `_read_pin` falls back to "main", which must never be silently type-checked.
_PIN_SHA_RE = re.compile(r"^[0-9a-f]{7,40}$")
_VLLM_SOURCE_ROOT = Path(tempfile.gettempdir()) / "main2main-mypy-vllm"


def _mypy_targets(workspace: Path) -> list[str]:
    """Changed python files the CI mypy step would type-check.

    CI runs mypy over ``vllm_ascend``, ``examples`` and ``tests``; the local
    gate checks the fix's footprint inside those roots only — the rest of the
    tree stays CI's job.
    """
    targets = []
    for path in changed_paths(workspace):
        norm = path.replace("\\", "/")
        if norm.endswith(".py") and norm.split("/", 1)[0] in ("vllm_ascend", "examples", "tests"):
            targets.append(norm)
    return targets


def _download_vllm_source(pin: str) -> Path | None:
    """Fetch (and memoise) the vllm source tree at *pin*; return its dir.

    The returned directory holds the ``vllm`` package, ready for PYTHONPATH.
    git goes first (the self-hosted runners reach github.com through their
    mirror rewrite, which only git sees); the codeload tarball is the
    fallback.  Any failure returns None — the caller fails open and CI mypy
    stays the gate.
    """
    cached = _VLLM_SOURCE_ROOT / pin
    if (cached / "vllm").is_dir():
        return cached
    try:
        _VLLM_SOURCE_ROOT.mkdir(parents=True, exist_ok=True)
    except OSError:
        return None
    work = _VLLM_SOURCE_ROOT / f".tmp-{pin}-{os.getpid()}"
    shutil.rmtree(work, ignore_errors=True)
    try:
        work.mkdir(parents=True, exist_ok=True)
        # Route 1: plain git fetch — benefits from the runner's insteadOf
        # mirror, the one route to github.com the runners are proven to have.
        subprocess.run(
            ["git", "init", "-q", str(work)],
            capture_output=True,
            timeout=120,
            check=True,
        )
        subprocess.run(
            [
                "git",
                "-C",
                str(work),
                "fetch",
                "--depth",
                "1",
                "--quiet",
                "https://github.com/vllm-project/vllm.git",
                pin,
            ],
            capture_output=True,
            timeout=VLLM_SOURCE_TIMEOUT,
            check=True,
        )
        subprocess.run(
            ["git", "-C", str(work), "checkout", "--quiet", "FETCH_HEAD", "--", "vllm"],
            capture_output=True,
            timeout=120,
            check=True,
        )
        if (work / "vllm").is_dir():
            shutil.rmtree(work / ".git", ignore_errors=True)
            work.rename(cached)
            return cached
        raise RuntimeError("git checkout produced no vllm/ directory")
    except Exception as exc:  # noqa: BLE001 - fall through to the tarball route
        print(f"[main2main-pr] mypy gate: git fetch of vllm@{pin} failed: {exc}", file=sys.stderr)
    shutil.rmtree(work, ignore_errors=True)
    try:
        work.mkdir(parents=True, exist_ok=True)
        tarball = work / "vllm.tar.gz"
        with (
            urllib.request.urlopen(
                f"https://codeload.github.com/vllm-project/vllm/tar.gz/{pin}",
                timeout=VLLM_SOURCE_TIMEOUT,
            ) as response,
            open(tarball, "wb") as out,
        ):
            shutil.copyfileobj(response, out)
        with tarfile.open(tarball) as tar:
            members = tar.getmembers()
            root = members[0].name.split("/", 1)[0]
            for member in members:
                if member.name != f"{root}/vllm" and not member.name.startswith(f"{root}/vllm/"):
                    continue
                if not member.isfile():
                    continue
                dest = work / member.name[len(root) + 1 :]
                dest.parent.mkdir(parents=True, exist_ok=True)
                with tar.extractfile(member) as src, open(dest, "wb") as out:
                    shutil.copyfileobj(src, out)
        if (work / "vllm").is_dir():
            tarball.unlink(missing_ok=True)
            work.rename(cached)
            return cached
        return None
    except Exception as exc:  # noqa: BLE001 - fail open; CI mypy stays the gate
        print(f"[main2main-pr] mypy gate: vllm@{pin} source unavailable: {exc}", file=sys.stderr)
        shutil.rmtree(work, ignore_errors=True)
        return None


def verify_mypy(workspace: Path) -> tuple[bool, str]:
    """Mirror the CI pre-commit job's mypy step over the fix's changed files.

    Fail-open on tooling and environment errors (mypy uninstallable, vllm
    source unfetchable, mypy crash) — the CI mypy step stays the gate.
    Fail-closed on real findings: the caller hands the output to one bounded
    agent retry and blocks the push when it survives.
    """
    if os.getenv(MYPY_GATE_ENV, "1").lower() in ("0", "false", "no", "off"):
        return True, "skipped (mypy gate disabled)"
    targets = _mypy_targets(workspace)
    if not targets:
        return True, "mypy skipped (no changed python files under the CI mypy roots)"
    pin = _read_pin(workspace)
    if not _PIN_SHA_RE.match(pin):
        return True, f"mypy skipped (no pinned vllm commit: {pin!r}; CI mypy stays the gate)"
    try:
        import mypy  # noqa: F401
    except ImportError:
        if not pip_install("mypy"):
            return True, "skipped (mypy not installable; CI mypy stays the gate)"
    source = _download_vllm_source(pin)
    if source is None:
        return True, "skipped (vllm source unavailable; CI mypy stays the gate)"
    env = dict(os.environ)
    env["PYTHONPATH"] = os.pathsep.join(part for part in (str(source), env.get("PYTHONPATH", "")) if part)
    try:
        result = subprocess.run(
            [
                sys.executable,
                "-m",
                "mypy",
                "--follow-imports",
                "skip",
                "--check-untyped-defs",
                # The fix job's env lacks the vllm/torch runtime deps; only the
                # missing-import noise needs suppressing, not the findings.
                "--ignore-missing-imports",
                "--python-version",
                "3.10",
                *targets,
            ],
            cwd=str(workspace),
            capture_output=True,
            text=True,
            timeout=MYPY_TIMEOUT,
            env=env,
        )
    except (OSError, subprocess.TimeoutExpired) as exc:
        return True, f"skipped (mypy could not run: {exc})"
    output = f"{result.stdout}\n{result.stderr}".strip()
    if result.returncode == 1:
        return False, output[-4000:]
    if result.returncode != 0:
        return True, f"skipped (mypy exited {result.returncode}): {output[-500:]}"
    return True, f"mypy clean over {len(targets)} changed file(s)"


# --- Runtime guard for target-less rounds (PR 25740) ---
#
# A round whose scan carries no test targets (a pre-commit-only failure)
# routes no verification, and the write-back rule "skipped verification
# counts as green" then ships the fix unverified.  PR 25740's round 2 used
# exactly that hole: the agent deleted a runtime compat shim to silence
# mypy, the push went through without a single test, and cpu-ut went from
# green to 67 failed + 23 collection errors.  Such a round may now only
# push comment-level edits on runtime paths.

RUNTIME_GUARD_ENV = "MAIN2MAIN_FIX_RUNTIME_GUARD"
# Mirrors the flow's `_E2E_RUNTIME_EXCLUDES` (scripts flow.py): tests/ut,
# docs, .github and markdown cannot change engine behaviour; everything else
# (vllm_ascend, tests/e2e, examples, root conftests) can.
_NON_RUNTIME_PREFIXES = ("tests/ut/", "docs/", ".github/")
_NON_RUNTIME_SUFFIXES = (".md",)


def _is_runtime_path(path: str) -> bool:
    norm = path.replace("\\", "/")
    if norm.startswith(_NON_RUNTIME_PREFIXES):
        return False
    return not norm.endswith(_NON_RUNTIME_SUFFIXES)


def _code_tokens(source: str) -> list[str] | None:
    """Comment-insensitive token signature of python source.

    Two sources whose signatures are equal can only differ in comments,
    blank lines or line folding — none of which can change runtime
    behaviour.  ``None`` when the source does not tokenize; the caller
    treats that as a semantic change (conservative).
    """
    try:
        return [
            f"{token.type}:{token.string}"
            for token in tokenize.generate_tokens(io.StringIO(source).readline)
            if token.type not in (tokenize.COMMENT, tokenize.NL, tokenize.NEWLINE)
        ]
    except (tokenize.TokenError, SyntaxError, IndentationError, ValueError):
        return None


def _runtime_semantic_changes(workspace: Path) -> list[str]:
    """Runtime files whose code the fix actually changed.

    Modified python files are compared token-wise against HEAD, so a
    comment-only edit (the sanctioned shape for a target-less round, e.g.
    adding ``# type: ignore[attr-defined]``) does not count; docstring edits
    do count (a STRING token), which is deliberately conservative.  New,
    deleted, renamed and non-python runtime files always count.
    """
    semantic: list[str] = []
    try:
        status = git(workspace, "status", "--porcelain", "-uall")
    except Exception:  # noqa: BLE001 - an unreadable status fails closed
        return ["<git status unreadable>"]
    for entry in status.splitlines():
        if len(entry) < 4:
            continue
        code, path = entry[:2], entry[3:].strip().strip('"')
        if " -> " in path:
            path = path.split(" -> ", 1)[1]
        if not path or not _is_runtime_path(path):
            continue
        if not path.endswith(".py") or code.strip() != "M":
            semantic.append(path)
            continue
        try:
            new_source = (workspace / path).read_text(encoding="utf-8")
        except (OSError, UnicodeDecodeError):
            semantic.append(path)
            continue
        old_source = ""
        try:
            old_source = git(workspace, "show", f"HEAD:{path}")
        except Exception:  # noqa: BLE001 - no HEAD blob means new content
            semantic.append(path)
            continue
        if _code_tokens(new_source) != _code_tokens(old_source):
            semantic.append(path)
    return semantic


# --- Guard set: run the UTs importing the changed runtime modules (PR 25714) ---
#
# The failed-target set only proves what CI already ran red.  PR 25714: the
# fix restored a compat shim 17 collection-broken files depended on, the
# targeted verification re-ran the 61 failed nodes and went green, and the
# pushed head then failed the FULL cpu-ut batch on 7 previously-green tests
# asserting the values the shim now maps differently (`.hisparse_resident`
# vs the new `.hisparse_device`).  The tests a fix newly affects are green
# and therefore invisible to the failed-target routing.  The guard set
# closes that hole statically: every ``tests/ut/**/test_*.py`` importing a
# runtime module the fix changed rides along on every verification leg, so
# a stale assertion fails BEFORE the push (round 2 then sees them as
# ordinary failed targets and the agent updates the assertions).

GUARD_SET_ENV = "MAIN2MAIN_FIX_GUARD_SET"
# A cap keeps one broad import (a package __init__ or a leaf named "utils")
# from turning the verification into a second full batch; the ranking below
# keeps the most related files.
GUARD_SET_MAX_FILES = 12


def _module_import_patterns(path: str) -> list[tuple[re.Pattern, str]]:
    """Regex/import-name pairs matching test code that imports *path*.

    A changed ``vllm_ascend`` file is matched under two shapes: its dotted
    module name (``import vllm_ascend.ops.x``, ``from vllm_ascend.ops.x
    import y`` — and, for a package ``__init__``, any ``vllm_ascend.pkg.sub``
    reference, because importing a submodule executes the package init), and
    the short-name import of its leaf from the parent package
    (``from vllm_ascend import hisparse``).  The root package's own
    ``__init__`` matches every test in the tree and is skipped — only the
    full cpu-ut batch can verify a change that broad.
    """
    norm = path.replace("\\", "/")
    if not norm.startswith("vllm_ascend/") or not norm.endswith(".py"):
        return []
    parts = norm[len("vllm_ascend/") : -len(".py")].split("/")
    if parts[-1] == "__init__":
        parts = parts[:-1]
    if not parts:
        # The root package's own __init__ matches every test in the tree.
        return []
    module = "vllm_ascend." + ".".join(parts)
    parent, _, leaf = module.rpartition(".")
    return [
        (re.compile(rf"\b{re.escape(module)}\b"), module),
        (re.compile(rf"from\s+{re.escape(parent)}\s+import\s+\(?[^)\n#]*\b{re.escape(leaf)}\b"), module),
    ]


def _guard_set_targets(workspace: Path, changed: list[str], scan: dict) -> list[str]:
    """``tests/ut`` files importing any runtime module the fix changed.

    Files already carrying a failed target are not duplicated — they are
    verified anyway.  The set is capped (``GUARD_SET_MAX_FILES``), most
    related first: a test path sharing the module's names outranks an
    incidental importer, so a broad import cannot crowd the directly
    affected files out of the verification.  ``MAIN2MAIN_FIX_GUARD_SET=0``
    restores the failed-targets-only verification.
    """
    if os.environ.get(GUARD_SET_ENV, "1").lower() in ("0", "false", "no", "off"):
        return []
    patterns: list[tuple[re.Pattern, str]] = []
    for path in changed:
        patterns.extend(_module_import_patterns(path))
    if not patterns:
        return []
    excluded = {_node_file(target) for target in scan.get("targets") or []}
    hits: dict[str, set[str]] = {}
    for test in sorted((workspace / "tests" / "ut").rglob("test_*.py")):
        rel = test.relative_to(workspace).as_posix()
        if rel in excluded:
            continue
        try:
            source = test.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        matched = {module for pattern, module in patterns if pattern.search(source)}
        if matched:
            hits[rel] = matched
    if not hits:
        return []

    def rank(item: tuple[str, set[str]]) -> tuple[int, str]:
        rel, matched = item
        names = {part for module in matched for part in module.split(".")}
        tokens = set(re.split(r"[^0-9a-z]+", rel.lower()))
        return (-(len(names & tokens)), rel)

    ranked = sorted(hits.items(), key=rank)
    if len(ranked) > GUARD_SET_MAX_FILES:
        print(
            f"[main2main-pr] guard set capped at {GUARD_SET_MAX_FILES} of {len(ranked)} "
            "importing test file(s); the most related ones were kept "
            "(MAIN2MAIN_FIX_GUARD_SET=0 disables the guard set)",
            file=sys.stderr,
        )
    return [rel for rel, _ in ranked[:GUARD_SET_MAX_FILES]]


def _fail(pr: int, body: str, reason: str) -> int:
    """Comment the stage failure, echo it to the job log, and exit non-zero.

    The workflow captures the stage's stdout (``RESULT=$(python3 -m ...)``), so
    a failure reported only through the PR comment leaves the job log ending in
    silence — PR 24841 round 1 died right after "fetch ... ok" and the cause
    had to be inferred.  Every comment-and-stop branch goes through here.
    """
    comment(pr, body)
    print(f"[main2main-pr] {reason}", file=sys.stderr)
    return 1


def _version_target_map(scan: dict) -> dict[str, list[str]] | None:
    """Return the scan's per-version target map when it fully covers the targets.

    An absent, empty or partial map (an old evidence round, a version that
    could not be resolved for every record) falls back to the flat
    cross-version verification instead of silently skipping a target's
    verification.
    """
    mapping = scan.get("version_targets")
    if not isinstance(mapping, dict) or not mapping:
        return None
    covered = {target for targets in mapping.values() for target in targets}
    if not covered or not set(scan.get("targets") or []) <= covered:
        return None
    return mapping


def _targets_list_name(version: str) -> str:
    """Evidence file name for one version's routing input."""
    safe = re.sub(r"[^0-9A-Za-z._-]+", "-", version).strip("-") or "unknown"
    return f"failed-targets-{safe}.txt"


# --- Agent target extraction (the FAILURES-section shape, PR 26608) ---
#
# The deterministic parser only knows the shapes it has already seen (a
# FAILED/ERROR summary line, a collection-error header, a CodeQL finding
# line).  A `pytest -q -rs` batch prints none of them for its FAILED tests:
# `-rs` narrows the short summary to SKIPPED, so the only per-test trace is
# the FAILURES section header `____ test_name[param] ____`, which matches no
# signature.  PR 26608's refusing round read exactly that shape on the cpu-ut
# lane and stopped with "no pytest target could be parsed".  Instead of
# growing the regex list shape by shape — the NEXT unseen layout would need
# another patch — the apply stage hands the blind check's raw log to the fix
# agent, which reads prose far better than a signature list, and merges the
# node ids it reports back into the scan after deterministic validation, so a
# hallucinated target cannot steer the verification.

# An agent-reported target must be a pytest node id rooted at tests/.
_AGENT_TARGET_RE = re.compile(r"^tests/\S+\.py(::\S+)?$")


def _validate_agent_target(workspace: Path, target) -> str:
    """'' when *target* is verifiable, else the reason it is dropped."""
    if not isinstance(target, str) or not _AGENT_TARGET_RE.match(target):
        return "not a tests/** node id"
    if not (workspace / _node_file(target)).exists():
        return "file not present in the workspace (deleted by the fix or hallucinated)"
    return ""


def _match_check_key(name: str, candidates) -> str:
    """The check_targets key matching *name*; agent-shortened keys are allowed."""
    norm = _normalise_check_name(name)
    for key in candidates:
        candidate = _normalise_check_name(key)
        if candidate and (candidate == norm or candidate in norm or norm in candidate):
            return key
    return ""


def _merge_agent_targets(workspace: Path, scan: dict, summary: dict) -> dict:
    """Merge the agent's extracted targets into the scan; return the report.

    Only the checks the scan flagged ``needs_target_extraction`` (content
    test jobs the deterministic parser read 0 targets from) are resolved
    here.  The agent reports ``check_targets`` (check name -> node ids); a
    flat ``targets``/``targets_fixed`` list is the fallback and joins EVERY
    version bucket, mirroring the conservative rule an unresolvable vllm ref
    already gets.  A blind check the agent read as runner/container noise
    (disposition ``infra``) is reported instead of fixed; one it could not
    resolve at all is returned in ``unresolved`` and refuses the round —
    pushing it would move the PR head on a check nothing verified.
    """
    blind = [str(name) for name in scan.get("needs_target_extraction") or []]
    report: dict = {"checks": {}, "infra_checks": [], "unresolved": []}
    if not blind:
        return report
    checks = {
        str(entry["name"]): entry for entry in scan.get("checks") or [] if entry.get("name")
    }
    mapping = scan.get("version_targets")
    if not isinstance(mapping, dict):
        mapping = {}
    for ref in scan.get("vllm_versions") or []:
        mapping.setdefault(str(ref), [])
    raw = summary.get("check_targets")
    if not isinstance(raw, dict):
        raw = {}
    infra_named = {
        _normalise_check_name(item.get("check") or item.get("id") or "")
        for item in summary.get("items") or []
        if isinstance(item, dict) and str(item.get("disposition") or "").lower() == "infra"
    }
    infra_named.discard("")

    merged: list[str] = list(scan.get("targets") or [])
    for name in blind:
        key = _match_check_key(name, raw)
        valid: list[str] = []
        dropped: list[dict] = []
        for candidate in raw.get(key) or [] if key else []:
            reason = _validate_agent_target(workspace, candidate)
            if reason:
                dropped.append({"target": candidate, "reason": reason})
            elif candidate not in valid:
                valid.append(candidate)
        report["checks"][name] = {"key": key, "targets": valid, "dropped": dropped}
        if not valid:
            continue
        ref = str(checks.get(name, {}).get("vllm_ref") or "")
        buckets = [mapping.setdefault(ref, [])] if ref else list(mapping.values())
        for bucket in buckets:
            for target in valid:
                if target not in bucket:
                    bucket.append(target)
        if name in checks:
            check_targets = checks[name].setdefault("targets", [])
            check_targets.extend(t for t in valid if t not in check_targets)
        merged.extend(t for t in valid if t not in merged)

    # Flat fallback: targets the agent reported without a check mapping join
    # every version bucket (unattributable => verify everywhere) and resolve
    # the checks check_targets did not cover.
    flat: list[str] = []
    for key in ("targets", "targets_fixed"):
        values = summary.get(key) or []
        flat.extend(str(value) for value in values if isinstance(value, str))
    valid_flat = [
        candidate
        for candidate in dict.fromkeys(flat)
        if not _validate_agent_target(workspace, candidate) and candidate not in merged
    ]
    if valid_flat:
        for bucket in mapping.values():
            for target in valid_flat:
                if target not in bucket:
                    bucket.append(target)
        merged.extend(valid_flat)
        for name in blind:
            entry = report["checks"][name]
            if not entry["targets"]:
                entry["targets"] = list(valid_flat)
                entry["source"] = "flat"
                if name in checks:
                    check_targets = checks[name].setdefault("targets", [])
                    check_targets.extend(t for t in valid_flat if t not in check_targets)

    for name in blind:
        entry = report["checks"][name]
        if entry["targets"]:
            continue
        if _normalise_check_name(name) in infra_named:
            report["infra_checks"].append(name)
        else:
            report["unresolved"].append(name)
    scan["targets"] = merged
    if mapping:
        scan["version_targets"] = mapping
    return report


def _route_for_verification(
    workspace: Path, scan: dict, guard: list[str] | None = None
) -> tuple[list[dict], list[dict], list[str]]:
    """Route the failed targets, per vLLM version when the scan associated them.

    Returns ``(groups, verify_matrix, vllm_versions)``:

    * ``groups`` is the collapsed union of every version's groups — the
      shape the pre-matrix workflow yaml consumed, kept so the rollout is
      backward compatible (the old yaml cross-products it over all
      versions exactly as before);
    * ``verify_matrix`` is one entry per version leg, each carrying only
      the groups of the targets that failed on THAT version, as the
      matrix-include payload the verify job fans out on;
    * ``vllm_versions`` stays the flat version list for the same legacy
      consumers.

    *guard* is the round's guard set — ``tests/ut`` files importing the
    runtime modules the fix changed.  Guard files have no failing version
    to be attributed to, so they ride on EVERY version leg (the same
    conservative rule an unattributable failed target gets); they are
    recorded in ``guard-set.txt`` next to the routing evidence so a
    reviewer can see why the verification ran more than the failures.

    ``MAIN2MAIN_FIX_SCOPED_VERSIONS=0`` restores the cross product: every
    version verifies the union of the failed targets.
    """
    guard = list(guard or [])
    if guard:
        list_file = FIX_DIR / "guard-set.txt"
        list_file.parent.mkdir(parents=True, exist_ok=True)
        list_file.write_text("\n".join(guard) + "\n", encoding="utf-8")
        print(
            f"[main2main-pr] apply: guard set adds {len(guard)} previously-green "
            "test file(s) importing the changed modules to every verification leg",
            file=sys.stderr,
        )
    targets = list(scan.get("targets") or [])
    scoped = os.environ.get("MAIN2MAIN_FIX_SCOPED_VERSIONS", "1") != "0"
    mapping = _version_target_map(scan) if scoped else None
    if mapping:
        groups: list[dict] = []
        verify_matrix: list[dict] = []
        for version, version_targets in mapping.items():
            merged = version_targets + [path for path in guard if path not in version_targets]
            if not merged:
                # A version with no attributed target and no guard file has
                # nothing to verify.
                continue
            version_groups = _route_targets(workspace, merged, list_name=_targets_list_name(version))
            verify_matrix.append(
                {
                    "vllm_version": version,
                    "test_groups": json.dumps(version_groups, separators=(",", ":")),
                }
            )
            print(
                f"[main2main-pr] apply: routed {len(merged)} target(s) on vllm@{version} "
                f"into {len(version_groups)} group(s)",
                file=sys.stderr,
            )
            groups.extend(version_groups)
        # Re-collapse so the legacy output stays one group per family with
        # the union of the tests, not one per (family, version).
        return _collapse_groups(groups), verify_matrix, list(mapping)
    merged = targets + [path for path in guard if path not in targets]
    groups = _route_targets(workspace, merged)
    vllm_versions = list(scan.get("vllm_versions") or []) or [_read_pin(workspace)]
    union = json.dumps(groups, separators=(",", ":"))
    verify_matrix = [{"vllm_version": version, "test_groups": union} for version in vllm_versions]
    return groups, verify_matrix, vllm_versions


def _normalise_check_name(name: str) -> str:
    return " ".join(str(name or "").lower().split())


def _uncovered_checks(scan: dict, summary: dict) -> list[str]:
    """Content-failure checks the agent's summary does not account for.

    PR 25714 round 1 fixed only the main-lane contract failure while both
    release-lane failures were in the very same evidence; the targeted
    verification then rejected the push and a whole extra round (scan + agent
    + NPU legs) was spent on what one more focused agent pass covers.  The
    summary's ``items`` (one per failing check, per the prompt schema) is the
    primary signal; a summary without items degrades to the legacy text
    match — a check counts as covered when its name or one of its failed
    targets appears in ``targets_fixed``/``summary``/``notes``.  A scan
    without a ``checks`` list (older rounds) enforces nothing.
    """
    checks = [dict(entry) for entry in (scan.get("checks") or []) if entry.get("name")]
    if not checks:
        return []
    covered: set[str] = set()
    items = [item for item in (summary.get("items") or []) if isinstance(item, dict)]
    if items:
        named = {_normalise_check_name(item.get("check") or item.get("id") or "") for item in items}
        named.discard("")
        for entry in checks:
            norm = _normalise_check_name(entry["name"])
            # Bidirectional substring: the agent may shorten a long matrix
            # job name, and an over-long item may quote only the card part.
            if any(norm and (n == norm or n in norm or norm in n) for n in named):
                covered.add(entry["name"])
        return [entry["name"] for entry in checks if entry["name"] not in covered]
    text = " ".join(str(summary.get(key) or "") for key in ("summary", "notes"))
    for value in summary.get("targets_fixed") or []:
        text += f" {value}"
    low = text.lower()
    for entry in checks:
        norm = _normalise_check_name(entry["name"])
        if (norm and norm in low) or any(str(target).lower() in low for target in entry.get("targets") or []):
            covered.add(entry["name"])
    return [entry["name"] for entry in checks if entry["name"] not in covered]


def apply_stage(pr: int, round_no: int, workspace: Path, evidence_root: Path | None = None) -> int:
    """Fix the failures, verify the cheap gates, publish the verify branch.

    The workflow step captures this stage's stdout into ``$RESULT`` and reads
    every field with ``jq``, so stdout belongs to the JSON document alone.
    Any line printed before it makes jq's parse fail *inside* ``$(...)`` in
    an ``echo`` — a failure ``set -euo pipefail`` never sees, because the
    echo itself succeeds — and every output silently reads as the empty
    string (run 49248150745: one ``[baseline-rebase]`` ts_print line from the
    pre-rebase did exactly that; the verify job skipped on
    ``has-targets == ''`` and the write-back cloned ``--branch ''``,
    PR 25909).  The implementation therefore runs with stdout mirrored to
    stderr — every subprocess in the chain is ``capture_output``d, so the
    Python-level redirect covers them — and only the JSON itself is printed
    to the real stdout.
    """
    with contextlib.redirect_stdout(sys.stderr):
        outcome = _apply_stage(pr, round_no, workspace, evidence_root)
    if isinstance(outcome, dict):
        print(json.dumps(outcome))
        return 0
    return outcome


def _apply_stage(pr: int, round_no: int, workspace: Path, evidence_root: Path | None) -> int | dict:
    """Run the apply chain; return the output payload, or an exit code on failure."""
    evidence_root = evidence_root or EVIDENCE_DIR
    pull = gh_json([f"repos/{GITHUB_REPO}/pulls/{pr}"])
    eligible, reason = is_auto_pr(pull)
    if not eligible:
        comment(pr, f"[Bot]: main2main fix refused: {reason}.")
        print(f"[main2main-pr] refused: {reason}", file=sys.stderr)
        return 1
    try:
        scan = json.loads((evidence_root / "scan.json").read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        return _fail(
            pr,
            f"[Bot]: main2main fix found no scan evidence.\n\n```\n{exc}\n```",
            f"no scan evidence at {evidence_root / 'scan.json'}: {exc}",
        )

    if round_no <= 1:
        try:
            prepare_workspace(workspace, pull)
        except Exception as exc:  # noqa: BLE001 - a broken checkout is reported, not retried blindly
            return _fail(
                pr,
                f"[Bot]: main2main fix could not prepare the PR workspace.\n\n```\n{exc}\n```",
                f"prepare workspace failed: {exc}",
            )
    else:
        previous = VERIFY_BRANCH_TEMPLATE.format(pr=pr, round=round_no - 1)
        try:
            prepare_workspace(workspace, pull, ref=previous)
        except Exception as exc:  # noqa: BLE001 - a broken checkout is reported, not retried blindly
            return _fail(
                pr,
                f"[Bot]: main2main fix round {round_no} could not continue from `{previous}`.\n\n"
                f"```\n{exc}\n```",
                f"prepare workspace on {previous} failed: {exc}",
            )

    # Bring the workspace onto current main BEFORE the agent runs: the verify
    # legs rebase the published branch onto a main snapshot (`_selected_tests
    # .yaml` "Rebase on <base> snapshot", base_sha from fetch_upstream at
    # publish time), so a stale branch is a guaranteed late failure.  Rebasing
    # here puts the agent's fixes on the exact tree the verification will
    # test, and a conflict is resolved by the same adapter-rebase rounds
    # `/main2main --rebase` uses — instead of burning the agent round first
    # and discovering the dead end at verification (PR 25909: round 1 fixed
    # 85 targets, all 6 verify legs then died at "Rebase on main snapshot"
    # one hour after upstream #24887 landed in the same file, and the round-2
    # scan routed the whole chain to a manual `--rebase` nobody ran).
    # Nothing is pushed here: the PR head still only moves at write-back.
    if os.environ.get("MAIN2MAIN_FIX_PRE_REBASE", "1") != "0":
        rebased = pre_rebase(workspace)
        if not rebased["ok"]:
            return _fail(
                pr,
                "[Bot]: main2main fix could not rebase the branch onto main before "
                "fixing — the verification would fail the same way.\n\n"
                f"- mode: `{rebased.get('mode', 'error')}`\n"
                f"- detail: `{rebased.get('detail', 'unknown error')}`\n\n"
                "Run `/main2main --rebase` first; re-invoke `/main2main --fix` "
                "afterwards for whatever still fails.",
                f"pre-rebase failed ({rebased.get('mode', 'error')}): "
                f"{rebased.get('detail', '')}",
            )
        if rebased.get("moved"):
            print(
                f"[main2main-pr] pre-rebase: branch moved onto "
                f"main@{rebased['base_sha'][:12]} (mode={rebased['mode']}, "
                f"conflicts resolved: {len(rebased.get('conflicts') or [])})",
                file=sys.stderr,
            )

    # The evidence rides inside the workspace so the agent can read it; it
    # is removed again before anything is committed.
    evidence_in_tree = workspace / EVIDENCE_SUBDIR
    if evidence_in_tree.exists():
        shutil.rmtree(evidence_in_tree)
    shutil.copytree(evidence_root, evidence_in_tree)

    # What the agent starts from: a commit it makes itself (against the
    # prompt) is folded back with a soft reset before "no changes" is decided.
    entry = entry_sha(workspace)
    ci_snapshot = snapshot_ci_config(workspace)
    FIX_SUMMARY_FILE.parent.mkdir(parents=True, exist_ok=True)
    FIX_SUMMARY_FILE.unlink(missing_ok=True)
    model = os.environ.get("MAIN2MAIN_MODEL", DEFAULT_MODEL)
    prompt = build_fix_prompt(scan, round_no, workspace=workspace)
    try:
        result = run_agent(prompt, workspace, model)
    except subprocess.TimeoutExpired:
        return _fail(
            pr,
            "[Bot]: main2main fix agent timed out; no changes were pushed.",
            "fix agent timed out",
        )
    except OSError as exc:
        return _fail(
            pr,
            f"[Bot]: main2main fix agent could not be launched.\n\n```\n{exc}\n```",
            f"fix agent could not be launched: {exc}",
        )
    write_trace(result.stdout, evidence_root / f"agent-trace-r{round_no}.jsonl")
    if result.returncode != 0:
        detail = (result.stderr or result.stdout or "no output").strip()[-2000:]
        return _fail(
            pr,
            f"[Bot]: main2main fix agent failed (exit {result.returncode}).\n\n```\n{detail}\n```",
            f"fix agent failed (exit {result.returncode}): {detail[-500:]}",
        )
    recovered = recover_agent_commit(workspace, entry)
    if recovered:
        print(f"[main2main-pr] {recovered}", file=sys.stderr)

    # Coverage check (PR 25714): the round-1 agent repaired only the
    # main-lane failure while the release-lane failures sat in its evidence;
    # the verify legs then rejected the push and a full extra round was spent
    # on what one more focused agent pass covers.  One bounded retry, then
    # the CI verification stays the final judge — this never replaces it.
    if os.environ.get("MAIN2MAIN_FIX_COVERAGE_CHECK", "1") != "0":
        missing = _uncovered_checks(scan, load_fix_summary())
        if missing:
            print(
                "[main2main-pr] fix summary does not cover: " + ", ".join(missing),
                file=sys.stderr,
            )
            retry_lines = [f"- {name}" for name in missing]
            # The guard set computed from the agent's own edits: tell it which
            # previously-green tests import the modules it changed, so it can
            # update their assertions in this round instead of spending the
            # verification on them (PR 25714's seven stale `.hisparse_resident`
            # assertions would have been caught here).
            guard_hint = _guard_set_targets(workspace, _runtime_semantic_changes(workspace), scan)
            if guard_hint:
                retry_lines += [
                    "",
                    "These previously-green test files import the runtime modules your "
                    "fix changed; they are verified together with the failed targets. "
                    "If your fix changed a value they assert, update their expectations "
                    "in this round:",
                    *[f"- {path}" for path in guard_hint],
                ]
            try:
                coverage = run_agent(
                    build_fix_prompt(
                        scan,
                        round_no,
                        coverage_retry="\n".join(retry_lines),
                        workspace=workspace,
                    ),
                    workspace,
                    model,
                )
                write_trace(coverage.stdout, evidence_root / f"agent-trace-r{round_no}-coverage.jsonl")
                if coverage.returncode == 0:
                    recover_agent_commit(workspace, entry)
                else:
                    print("[main2main-pr] coverage retry agent failed; verification decides", file=sys.stderr)
            except (subprocess.TimeoutExpired, OSError) as exc:
                print(f"[main2main-pr] coverage retry agent launch failed: {exc}", file=sys.stderr)

    # Agent target extraction (PR 26608): the scan flagged content test jobs
    # whose logs the deterministic parser could not read a pytest target from
    # (the `-q -rs` FAILURES-section shape).  The prompt asked the agent to
    # name those failed node ids itself; they are merged here, validated
    # against the worktree, and the merge runs BEFORE the gates so a gate
    # retry cannot lose them from a rewritten summary.  A blind check the
    # agent read as runner/container noise (disposition "infra") is reported
    # and rerun; one it could not resolve at all refuses the round — pushing
    # it would move the PR head on a check nothing verified (the exact
    # "unverified push" shape PR 24841's refusal guarded against).
    if scan.get("needs_target_extraction"):
        report = _merge_agent_targets(workspace, scan, load_fix_summary())
        try:
            (evidence_root / "agent-analysis.json").write_text(
                json.dumps(report, indent=2), encoding="utf-8"
            )
        except OSError as exc:
            print(f"[main2main-pr] could not write agent-analysis.json: {exc}", file=sys.stderr)
        if report["infra_checks"]:
            comment(
                pr,
                "[Bot]: main2main fix: the check(s) below carry runner/container failures "
                "only — no test failure in their logs — so they are reported as "
                "environmental and need a rerun, not a code fix:\n\n"
                + "\n".join(f"- {name}" for name in report["infra_checks"]),
            )
        if report["unresolved"]:
            detail = "\n".join(f"- {name}" for name in report["unresolved"])
            return _fail(
                pr,
                "[Bot]: main2main fix: the failing check(s) below run tests, but no "
                "pytest target could be parsed from the evidence — the deterministic "
                "parser found nothing and the fix agent could not name a failed test "
                "either, so a fix could not be verified:\n\n"
                f"{detail}\n\n"
                "Nothing was pushed. The agent's analysis is in `agent-analysis.json` "
                "next to the round's evidence; re-run `/main2main --fix` or repair "
                "manually.",
                f"refused: no verifiable target for: {', '.join(report['unresolved'])}",
            )

    blocked = drop_ci_changes(workspace, ci_snapshot)
    if blocked:
        return _fail(
            pr,
            "[Bot]: the main2main fix agent edited CI configuration "
            f"({', '.join(blocked)}). Those edits were discarded and nothing was pushed; "
            "CI changes need a human pull request.",
            f"agent edited CI configuration: {', '.join(blocked)}",
        )

    # The ruff gate rides the same ONE bounded retry ladder as pre-commit
    # and mypy.  Failing fast here burned the whole round's agent work on a
    # duplicate the pre-rebase's auto-merge had created (PR 26608: the same
    # adaptation landed on the branch and on main, worded just differently
    # enough that git kept both hunks, and the duplicate keyword arguments
    # surfaced only here — with no agent round left to delete one copy).
    ok, gate_output = lint_gate(workspace)
    gate_kind = "ruff"
    if ok:
        ok, gate_output = verify_precommit(workspace)
        gate_kind = "pre-commit"
        if ok:
            # The pre-commit hooks never run mypy (it is a separate CI job step),
            # so a shim that satisfies ruff can still be CI-red (PR 25740).
            ok, mypy_output = verify_mypy(workspace)
            if not ok:
                gate_kind, gate_output = "mypy", mypy_output
    if not ok:
        # One bounded in-job retry: hand the gate output back to the agent.
        try:
            retry = run_agent(
                build_fix_prompt(scan, round_no, gate_retry=gate_output, gate_kind=gate_kind, workspace=workspace),
                workspace,
                model,
            )
            write_trace(retry.stdout, evidence_root / f"agent-trace-r{round_no}-retry.jsonl")
            if retry.returncode == 0:
                recover_agent_commit(workspace, entry)
            else:
                print("[main2main-pr] fix retry agent failed; the gate decides", file=sys.stderr)
        except (subprocess.TimeoutExpired, OSError) as exc:
            print(f"[main2main-pr] fix retry agent launch failed: {exc}", file=sys.stderr)
        drop_ci_changes(workspace, ci_snapshot)
        # The whole ladder re-runs from ruff: the retry agent may have
        # introduced new shapes the earlier gates have not seen.
        ok, gate_output = lint_gate(workspace)
        gate_kind = "ruff"
        if ok:
            ok, gate_output = verify_precommit(workspace)
            gate_kind = "pre-commit"
            if ok:
                ok, mypy_output = verify_mypy(workspace)
                if not ok:
                    gate_kind, gate_output = "mypy", mypy_output
        if not ok:
            return _fail(
                pr,
                "[Bot]: main2main fix: the local gates still fail after the auto-fix and "
                f"one agent retry ({gate_kind}); nothing was pushed.\n\n```\n" + gate_output.strip()[-2000:] + "\n```",
                f"{gate_kind} gate still fails: {gate_output.strip()[-500:]}",
            )

    shutil.rmtree(evidence_in_tree, ignore_errors=True)
    paths = changed_paths(workspace)
    summary = str(load_fix_summary().get("summary", ""))
    if not paths:
        body = "[Bot]: the main2main fix agent made no code changes, so nothing was pushed."
        if summary:
            body += f"\n\n{summary}"
        body += "\n\n" + no_changes_report(workspace, entry, result, evidence_root)
        return _fail(pr, body, "the agent left no tree change; see no-changes.md")

    # The guard set is computed BEFORE the commit: `changed_paths` reads the
    # working tree, which the commit below empties.  It routes the tests/ut
    # files importing the runtime modules this fix changed onto every
    # verification leg, so a fix that touches source code is verified against
    # its related UTs (PR 25714's stale-assertion round shipped without that).
    runtime_semantic = _runtime_semantic_changes(workspace)
    guard = _guard_set_targets(workspace, runtime_semantic, scan)
    if os.getenv(RUNTIME_GUARD_ENV, "1").lower() not in ("0", "false", "no", "off") and not scan.get("targets"):
        # PR 25740: a target-less (pre-commit-only) round routes no
        # verification, and "skipped counts as green" then ships runtime
        # edits untested — its round 2 deleted a compat shim this way.
        # A NON-EMPTY guard set makes the round verifiable after all: the
        # importing tests/ut files become the verification targets below,
        # so the runtime changes are tested (and repairable in round 2)
        # instead of refused.  Only a change whose modules no UT imports
        # is still refused — nothing in this chain could verify it.
        runtime = runtime_semantic
        if runtime and not guard:
            detail = "\n".join(
                [
                    "# Runtime guard (target-less round)",
                    "",
                    "The fix modified runtime code while this round's scan carries",
                    "no test targets to verify against, and no tests/ut file imports",
                    "the changed modules (guard set empty). Nothing was pushed.",
                    "",
                    "Semantic runtime files:",
                    *[f"- {path}" for path in runtime],
                    "",
                    "## git status --porcelain -uall",
                    "",
                    "```\n" + git(workspace, "status", "--porcelain", "-uall") + "\n```",
                ]
            )
            (evidence_root / "runtime-guard.md").write_text(detail, encoding="utf-8")
            return _fail(
                pr,
                "[Bot]: main2main fix refused to push: this round had no test targets "
                "to verify against and no tests/ut file imports the changed modules, "
                "but the fix modified runtime code "
                f"({', '.join(runtime)}).\n\n"
                "A pre-commit-only repair must stay behaviour-preserving (comments, "
                "`# type: ignore[...]`, docs) — the preferred shape for a mypy finding "
                "on a compat shim is a `# type: ignore[attr-defined]` comment, never "
                "deleting the shim. A runtime-semantic change would be pushed "
                "unverified (PR 25740's round 2 broke cpu-ut this way), so nothing "
                "was pushed. Re-run `/main2main --fix` for another behaviour-preserving "
                "attempt, or review and push the change manually.",
                f"refused: runtime changes without test targets: {', '.join(runtime)}",
            )

    new_sha = commit_changes(workspace, f"fix: repair main2main CI failures (round {round_no})")
    verify_branch = VERIFY_BRANCH_TEMPLATE.format(pr=pr, round=round_no)

    try:
        # Routing runs before anything is published: an unroutable target
        # means the verification could never be targeted, so there is no
        # point leaving a branch behind.
        groups, verify_matrix, vllm_versions = _route_for_verification(workspace, scan, guard=guard)
        base_sha = _sync_fork_main(workspace)
        git_net(
            workspace,
            "push",
            "--progress",
            "--force",
            "{url}",
            f"HEAD:refs/heads/{verify_branch}",
            what=f"publish {verify_branch}",
            timeout=PUSH_TIMEOUT,
        )
    except (RuntimeError, OSError, subprocess.TimeoutExpired) as exc:
        return _fail(
            pr,
            f"[Bot]: main2main fix could not route or publish the verification branch.\n\n```\n{exc}\n```",
            f"route/publish failed: {exc}",
        )

    print(
        f"[main2main-pr] apply: published {verify_branch} ({new_sha[:12]}) on fork main "
        f"{base_sha[:12]}; {len(groups)} routed group(s) for {len(scan.get('targets', []))} target(s) "
        f"+ {len(guard)} guard-set file(s) over {len(verify_matrix)} version leg(s)",
        file=sys.stderr,
    )

    return {
        "ok": True,
        "head_sha": scan.get("head_sha") or pull["head"]["sha"],
        "pr_branch": pull["head"]["ref"],
        "verify_branch": verify_branch,
        "verify_sha": new_sha,
        "test_groups": json.dumps(groups, separators=(",", ":")),
        "verify_matrix": verify_matrix,
        "has_targets": bool(groups),
        "vllm_versions": json.dumps(vllm_versions),
        "base_sha": base_sha,
        "head_repo": AUTO_HEAD_REPO,
        "summary": summary[:4000],
        "targets": "\n".join(scan.get("targets", []))[:4000],
        "guard_set": "\n".join(guard)[:4000],
    }


# --- Write-back stage ---


def _report_verify_failure(pr: int, round_no: int, run_id: str) -> int:
    failed = _failed_from_run(GITHUB_REPO, run_id) if run_id else []
    names = [job["name"] for job in failed][:10] or ["(failed jobs unavailable)"]
    body = [
        f"[Bot]: main2main fix (round {round_no}): the targeted verification failed.",
        "",
    ]
    body += [f"- {name}" for name in names]
    if run_id:
        body += ["", f"Verification run: https://github.com/{GITHUB_REPO}/actions/runs/{run_id}"]
    if round_no >= MAX_ROUNDS:
        body += [
            "",
            "The retry budget is exhausted; the PR head was left untouched and needs manual attention.",
        ]
        return _fail(pr, "\n".join(body), f"verification failed and round {round_no} is the last one")
    body += ["", f"Starting round {round_no + 1} with the new evidence automatically."]
    comment(pr, "\n".join(body))
    gh_json(
        [f"repos/{GITHUB_REPO}/actions/workflows/{COMMAND_WORKFLOW}/dispatches"],
        payload={
            "ref": "main",
            "inputs": {"pr": str(pr), "round": str(round_no + 1), "source-run-id": run_id},
        },
    )
    return 1


def writeback_stage(
    pr: int,
    round_no: int,
    verify_result: str,
    head_sha: str,
    verify_branch: str,
    verify_sha: str,
    run_id: str,
) -> int:
    """Move the verified branch onto the PR, or report and retry."""
    pull = gh_json([f"repos/{GITHUB_REPO}/pulls/{pr}"])
    eligible, reason = is_auto_pr(pull)
    if not eligible:
        comment(pr, f"[Bot]: main2main fix refused: {reason}.")
        print(f"[main2main-pr] refused: {reason}", file=sys.stderr)
        return 1

    if verify_result not in ("success", "skipped"):
        return _report_verify_failure(pr, round_no, run_id)

    if not verify_branch:
        # The apply stage's output contract broke upstream of this job: its
        # stdout reached the workflow polluted by non-JSON output, so jq read
        # every field as empty (run 49248150745) — which also means the verify
        # job may have been skipped on an empty has-targets, and this
        # "skipped" verdict therefore proves nothing.  Pushing now would move
        # the PR head on an unverified tree, so refuse loudly instead of
        # cloning ``--branch ""`` and reporting a misleading "the PR head may
        # have moved".
        return _fail(
            pr,
            "[Bot]: main2main fix write-back refused: the verification branch name "
            "arrived empty — the apply stage's output contract is broken, so the "
            "targeted verification above may also have been silently skipped.\n\n"
            "Nothing was pushed. Re-run `/main2main --fix` once the pipeline "
            "failure behind this is fixed.",
            "refused: empty verify branch (apply output contract broken)",
        )

    pr_branch = pull["head"]["ref"]
    # The lease pins the PR head the scan saw; an empty value would silently
    # degrade the push to an unconditional force.
    head_sha = head_sha or pull["head"]["sha"]
    workspace = DEFAULT_WORKSPACE
    try:
        prepare_workspace(workspace, pull, ref=verify_branch)
        actual = git(workspace, "rev-parse", "HEAD").strip()
        if verify_sha and actual != verify_sha:
            raise RuntimeError(f"verification branch moved from {verify_sha[:12]} to {actual[:12]}")
        push_with_lease(workspace, pr_branch, head_sha)
    except Exception as exc:  # noqa: BLE001 - a rejected lease is reported, not retried blindly
        return _fail(
            pr,
            "[Bot]: main2main fix could not write the verified branch back to the PR "
            f"(the PR head may have moved).\n\n```\n{exc}\n```",
            f"write-back failed: {exc}",
        )

    baseline_updated, baseline_note = update_baseline_if_current(workspace)
    rearm_ci(pr)
    body = (
        f"[Bot]: main2main fix (round {round_no}) completed.\n\n"
        f"- new head: `{(verify_sha or 'unknown')[:12]}` (verified on `{verify_branch}`)\n"
        f"- baseline: {baseline_note}\n\n"
        "The full CI has been re-armed on the new head and stays the final gate."
    )
    comment(pr, body)
    if baseline_updated:
        comment(pr, f"[Bot]: main2main baseline {baseline_note}.")
    return 0
