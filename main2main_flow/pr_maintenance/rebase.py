"""Rebase one main2main PR branch onto the latest upstream main.

The heavy lifting and every deterministic guard (pin values, ``.github/``
surface, conflict markers, Python syntax) live in
``main2main_flow.scripts.utils.baseline_rebase``; this module owns the
PR-specific policy around it:

* a PR branch must never be replaced by a fresh upstream checkout, so a
  ``use_fresh`` outcome is rolled back and reported as a failure;
* pushing is ``--force-with-lease`` against the head the job checked out;
* a successful push re-arms CI with a ``/ci run`` comment because
  ``pr_test.yaml`` does not run on ``synchronize``;
* a lint failure that survives the auto-fix gets one bounded gate-retry round
  (the fix chain's ``gate_retry`` convention) before the tree is abandoned —
  post-rebase duplicates (the same adaptation landed on both sides) are a
  one-copy-deletion fix an agent with the gate output makes in one round;
* ``pre_rebase`` is the push-free, comment-free variant the fix and
  resolve-review chains run BEFORE their agent rounds, so the agent works on
  the tree the verification will rebase onto.
"""

from __future__ import annotations

import contextlib
import os
import subprocess
import sys
from pathlib import Path

from .agent import (
    DEFAULT_MODEL,
    build_rebase_retry_prompt,
    entry_sha,
    recover_agent_commit,
    run_agent,
    write_trace,
)
from .baseline_sync import update_baseline_if_current
from .github import comment, gh_json, rearm_ci
from .lint_guard import lint_gate
from .policy import GITHUB_REPO, is_auto_pr, is_conflicting
from .workspace import changed_paths, commit_changes, fetch_upstream, git, prepare_workspace, push_with_lease

REBASE_MAX_ROUNDS = 3
REBASE_MAX_MINUTES = 45
# The gate-retry round's evidence (transcript) and CI-guard phase.  The
# trace directory follows the fix (/tmp/main2main-fix) and review
# (/tmp/main2main-review) conventions.
REBASE_TRACE_DIR = Path("/tmp/main2main-rebase")
CI_GUARD_PHASE = "pr-maintenance-rebase"


def rebase_pr_branch(workspace: Path, upstream_sha: str) -> dict:
    """Rebase the checked-out PR branch, protecting the adaptation commit."""
    from main2main_flow.scripts.utils.baseline_rebase import rebase_baseline

    snapshot = git(workspace, "rev-parse", "HEAD").strip()
    result = rebase_baseline(
        workspace,
        upstream_sha=upstream_sha,
        strict=True,
        allow_ai=True,
        # Keep the PR branch's commit history: this path protects the
        # adaptation commit and reviewers follow it round by round.  The
        # pre-replay squash only exists for the daily baseline, where the
        # chain is a leftover after the PR merged.
        squash=False,
        max_rounds=REBASE_MAX_ROUNDS,
        max_minutes=REBASE_MAX_MINUTES,
        workspace_dir=str(workspace.parent / "rebase-artifacts"),
    )
    if result.use_fresh:
        git(workspace, "reset", "--hard", snapshot)
        return {
            "ok": False,
            "mode": result.mode,
            "detail": "rebase would drop the adaptation commit; refusing to reset the PR branch",
        }
    if not result.ok:
        return {"ok": False, "mode": result.mode, "detail": result.detail}
    return {
        "ok": True,
        "mode": result.mode,
        "conflicts": list(result.conflict_files),
        "rounds": result.rounds,
        "pin": result.resolved_pin,
        "head": git(workspace, "rev-parse", "HEAD").strip(),
    }


def pre_rebase(workspace: Path) -> dict:
    """Rebase the checked-out workspace branch onto current upstream main.

    Shared pre-step for the fix and resolve-review chains: the agent round
    then runs on the rebased tree, which is the tree the verification legs
    (fix) or the PR CI (resolve-review) will rebase onto the same base — a
    branch that cannot rebase is a guaranteed late failure, discovered here
    BEFORE an agent round is burned on it (PR 25909: the agent fixed 85
    targets, all 6 verify legs then died at "Rebase on main snapshot"
    because upstream #24887 had landed in the same file, and the fix work
    was discarded).

    On failure ``rebaseline``/``rebase_pr_branch`` have already restored the
    checkout, so the caller may simply stop.  This never pushes and never
    comments — the two callers disagree on both — so the remote PR head is
    untouched and every caller's lease stays valid.

    Returns ``ok``/``mode``/``base_sha``/``moved`` (HEAD changed by the
    rebase) plus ``conflicts``/``rounds``/``head`` on success or ``detail``
    on failure.

    Every line the rebase prints goes to stderr: pr_maintenance reserves
    stdout for the JSON contracts the workflows read with jq.
    """
    base_sha = fetch_upstream(workspace)
    entry = git(workspace, "rev-parse", "HEAD").strip()
    # baseline_rebase reports every step through ts_print, which writes to
    # stdout — correct in the kickoff flow, whose stdout is the CI log, but
    # fatal here: the fix chain's apply stage hands the workflow a single
    # JSON document on stdout, and one stray line makes jq's parse fail
    # inside $(...) in echo (invisible to set -euo pipefail) so every output
    # reads as empty — run 49248150745's write-back cloned --branch "" that
    # way (PR 25909).  Mirror the chatter to stderr.
    with contextlib.redirect_stdout(sys.stderr):
        outcome = rebase_pr_branch(workspace, base_sha)
    outcome["base_sha"] = base_sha
    outcome["moved"] = bool(outcome.get("ok")) and outcome.get("head", entry) != entry
    return outcome


def rebase(pr: int, workspace: Path, force: bool) -> int:
    """Rebase the PR branch onto main and publish the outcome."""
    pull = gh_json([f"repos/{GITHUB_REPO}/pulls/{pr}"])
    eligible, reason = is_auto_pr(pull)
    if not eligible:
        comment(pr, f"[Bot]: main2main rebase refused: {reason}.")
        print(f"[main2main-pr] refused: {reason}", file=sys.stderr)
        return 1
    if not force and not is_conflicting(pull):
        print(f"[main2main-pr] #{pr} is not conflicting; nothing to do", file=sys.stderr)
        return 0

    try:
        expected = prepare_workspace(workspace, pull)
        upstream_sha = fetch_upstream(workspace)
        outcome = rebase_pr_branch(workspace, upstream_sha)
    except Exception as exc:  # noqa: BLE001 - any setup failure must be reported, not retried blindly
        comment(pr, f"[Bot]: main2main rebase failed before pushing.\n\n```\n{exc}\n```")
        print(f"[main2main-pr] rebase crashed: {exc}", file=sys.stderr)
        return 1

    if not outcome["ok"]:
        comment(
            pr,
            "[Bot]: main2main rebase could not be completed automatically.\n\n"
            f"- mode: `{outcome.get('mode', 'error')}`\n"
            f"- detail: {outcome.get('detail', 'unknown error')}\n\n"
            "The branch was left untouched; a human needs to resolve the conflict.",
        )
        print(
            f"[main2main-pr] rebase not completed ({outcome.get('mode', 'error')}): "
            f"{outcome.get('detail', 'unknown error')}",
            file=sys.stderr,
        )
        return 1

    # The rebase rounds may resolve conflicts with AI help; nothing it wrote
    # may reach the PR without passing the lint gate (auto-fixed in place,
    # committed here so the push carries them).  A surviving failure gets ONE
    # bounded retry round that sees the gate output before the tree is
    # abandoned — the gate_retry convention the fix and resolve-review
    # chains already use.  PR 26608 is the shape this repairs: git had
    # auto-merged the same adaptation twice (once from the branch, once from
    # main, worded just differently enough that git kept both hunks), the
    # duplicate keyword arguments only surfaced here, and no agent round was
    # left to delete one copy of them.  MAIN2MAIN_REBASE_GATE_RETRY=0
    # restores the single-shot gate.
    gate_retries = 1 if os.environ.get("MAIN2MAIN_REBASE_GATE_RETRY", "1") != "0" else 0
    ok, lint_note = lint_gate(workspace)
    if not ok and gate_retries:
        # Deferred import: review imports rebase (pre_rebase) at module level.
        from .review import drop_ci_changes, snapshot_ci_config

        entry = entry_sha(workspace)
        ci_snapshot = snapshot_ci_config(workspace)
        model = os.environ.get(
            "MAIN2MAIN_MODEL_REBASE",
            os.environ.get("MAIN2MAIN_MODEL", DEFAULT_MODEL),
        )
        try:
            result = run_agent(
                build_rebase_retry_prompt(workspace, lint_note), workspace, model)
        except (subprocess.TimeoutExpired, OSError) as exc:
            result = None
            print(f"[main2main-pr] rebase gate-retry agent launch failed: {exc}", file=sys.stderr)
        if result is not None:
            write_trace(result.stdout, REBASE_TRACE_DIR / "agent-trace-retry.jsonl")
            if result.returncode != 0:
                detail = (result.stderr or result.stdout or "no output").strip()[-500:]
                print(
                    f"[main2main-pr] rebase gate-retry agent failed "
                    f"(exit {result.returncode}): {detail}",
                    file=sys.stderr,
                )
            else:
                recover_agent_commit(workspace, entry)
        # The retry agent is a new touch on the tree, outside baseline_rebase's
        # own .github guard, so it gets the same mechanical CI-config guard
        # the review and fix chains run around every agent round (run
        # 35513059821: a "fixed" workflow yaml must never ride a green push).
        blocked = drop_ci_changes(workspace, ci_snapshot, CI_GUARD_PHASE)
        if blocked:
            comment(
                pr,
                "[Bot]: the main2main rebase gate-retry agent edited CI configuration "
                f"({', '.join(blocked)}). Those edits were discarded and nothing was "
                "pushed; CI changes need a human pull request.",
            )
            print(
                f"[main2main-pr] gate-retry agent edited CI configuration: {', '.join(blocked)}",
                file=sys.stderr,
            )
            return 1
        # The gate alone decides: a failed or timed-out agent round still gets
        # its (unchanged) tree graded here.
        ok, lint_note = lint_gate(workspace)
    if not ok:
        suffix = " and one gate-retry round" if gate_retries else ""
        comment(
            pr,
            "[Bot]: main2main rebase produced a tree, but ruff still fails after the "
            f"auto-fix{suffix}; nothing was pushed.\n\n```\n{lint_note}\n```",
        )
        print(f"[main2main-pr] ruff still fails: {lint_note.strip()[-500:]}", file=sys.stderr)
        return 1
    if changed_paths(workspace):
        outcome["head"] = commit_changes(workspace, "style: apply ruff auto-fixes after rebase")

    head_ref = pull["head"]["ref"]
    try:
        push_with_lease(workspace, head_ref, expected)
    except RuntimeError as exc:
        comment(pr, f"[Bot]: main2main rebase produced a tree but the push was rejected.\n\n```\n{exc}\n```")
        print(f"[main2main-pr] push rejected: {exc}", file=sys.stderr)
        return 1

    new_sha = outcome["head"]
    # The fix survives the daily rebuild only through the baseline ref.
    _, baseline_note = update_baseline_if_current(workspace)
    print(f"[main2main-pr] baseline: {baseline_note}", file=sys.stderr)
    rearm_ci(pr)
    conflicts = ", ".join(outcome.get("conflicts") or []) or "none"
    comment(
        pr,
        "[Bot]: main2main rebase completed.\n\n"
        f"- base: `{upstream_sha[:12]}`\n"
        f"- new head: `{new_sha[:12]}`\n"
        f"- mode: `{outcome['mode']}`\n"
        f"- conflict files: {conflicts}\n"
        f"- baseline: {baseline_note}\n\n"
        "E2E has been requested on the rebased head.",
    )
    return 0
