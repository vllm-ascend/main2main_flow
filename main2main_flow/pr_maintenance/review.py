"""Resolve open review feedback on a main2main PR and publish the outcome.

The code changes come from an agent run, so everything that must stay
deterministic is owned here:

* CI/tooling configuration is snapshotted before the run and restored after it
  (``ci_config_guard``), and the vLLM pin files are dropped too — review
  feedback is never a reason to rewrite ``.github/``;
* the branch is pre-rebased onto current main before the agent runs (the
  snapshot above is taken after that rebase), so the fixes land on the tree
  the re-armed CI will verify;
* nothing is pushed without a code change and a fresh lease — except a
  rebase-only head, which is this command's own refresh of the PR;
* a new head re-requests AI review validation but does not request CI: the
  patrol comments ``/ci run`` only after the review has no open findings.
"""

from __future__ import annotations

import os
import subprocess
import sys
from pathlib import Path

from main2main_flow.scripts.utils.ci_config_guard import restore as restore_guarded_files
from main2main_flow.scripts.utils.ci_config_guard import snapshot as snapshot_guarded_files

from .agent import (
    AGENT_SUMMARY_FILE,
    DEFAULT_MODEL,
    build_prompt,
    entry_sha,
    load_resolution,
    no_changes_report,
    recover_agent_commit,
    run_agent,
    write_trace,
)
from .baseline_sync import update_baseline_if_current
from .github import (
    ai_findings,
    ai_review_enabled,
    add_label,
    comment,
    gh_json,
    human_threads,
    read_allowlist,
    reply_to_comment,
    resolve_thread,
)
from .lint_guard import lint_gate
from .policy import AI_REVIEW_LABEL, GITHUB_REPO, is_auto_pr
from .rebase import pre_rebase
from .workspace import changed_paths, commit_changes, git, prepare_workspace, push_with_lease

CI_GUARD_PHASE = "pr-maintenance-review"


def snapshot_ci_config(workspace: Path) -> dict[str, bytes]:
    """Byte-snapshot the CI/tooling config the agent must not edit."""
    return snapshot_guarded_files(workspace)


def drop_ci_changes(workspace: Path, snapshot: dict[str, bytes],
                     phase: str = CI_GUARD_PHASE) -> list[str]:
    """Revert the agent's CI/tooling edits and return the paths it tried.

    ``ci_config_guard.restore`` rewrites the guarded files from *snapshot* but
    leaves the two vLLM pin files alone (the daily flow is their only writer),
    so a pin edit is dropped here as well.  *phase* names the calling chain in
    the restore log (the rebase chain passes its own).
    """
    touched = restore_guarded_files(workspace, snapshot, phase)
    leftovers = [path for path in changed_paths(workspace) if path.startswith(".github/")]
    if leftovers:
        git(workspace, "checkout", "HEAD", "--", ".github")
        git(workspace, "clean", "-fd", "--", ".github")
    return sorted(set(touched) | set(leftovers))


def publish_review_outcome(
    pr: int, findings: list[dict], threads: list[dict], resolution: dict, new_sha: str, actor: str
) -> None:
    """Reply to every item, resolve handled threads and request a re-review."""
    items = {item.get("id"): item for item in resolution.get("items", []) if isinstance(item, dict)}
    if items:
        for finding in findings:
            item = items.get(finding.get("id"), {})
            status = item.get("status", "needs-discussion")
            note = item.get("note", "")
            if finding.get("comment_id"):
                reply_to_comment(
                    pr,
                    finding["comment_id"],
                    f"[Bot]: {status} in `{new_sha}`. {note}".strip(),
                )
        for thread in threads:
            item = items.get(thread["thread_id"], {})
            status = item.get("status", "needs-discussion")
            note = item.get("note", "")
            last = thread["comments"][-1]
            if last.get("id"):
                reply_to_comment(pr, last["id"], f"[Bot]: {status} in `{new_sha}`. {note}".strip())
            if status == "fixed":
                resolve_thread(thread["thread_id"])

    summary = resolution.get("summary", "")
    ids = [finding["id"] for finding in findings if finding.get("id")]
    allowlist = read_allowlist()
    token_owner = (gh_json(["user"]) or {}).get("login", "")
    if ids and token_owner in allowlist:
        if ai_review_enabled(pr):
            body = f"/ai-review {' '.join(ids)} fixed in {new_sha}"
            if summary:
                body += f"\n\n{summary}"
            comment(pr, body)
        else:
            # The comment form needs the label; adding it starts a full review.
            add_label(pr, AI_REVIEW_LABEL)
            note = f"[Bot]: AI review re-requested on `{new_sha}`."
            if summary:
                note += f"\n\n{summary}"
            comment(pr, note)
    elif ids:
        mention = f"@{actor} " if actor else ""
        comment(
            pr,
            f"{mention}fixes were pushed in `{new_sha}`. The service token is not on the AI review "
            f"allowlist, so run `/ai-review {' '.join(ids)} fixed in {new_sha}` to re-validate.",
        )
    elif summary:
        comment(pr, summary)
    elif not items:
        comment(
            pr,
            f"[Bot]: fixes were pushed in `{new_sha}`, but the agent did not report per-item "
            "status. Review the commit and resolve the handled threads manually.",
        )


def _report_unchanged_tree(
    pr: int, workspace: Path, entry: str, result, resolution: dict
) -> int:
    """Explain a clean tree after the agent ran, and fail on a contradiction.

    An agent that commits its own edits (the prompt forbids it) or edits
    another checkout leaves a clean worktree, which used to be reported as a
    benign no-op quoting the agent's own "applied fixes" summary and exiting
    0 (PR 25072).  Diagnostics are always persisted; when the agent's own
    report marks items ``fixed`` that are not in the tree, the round fails
    loudly instead of shipping a self-contradictory comment.
    """
    diagnostics = no_changes_report(workspace, entry, result, AGENT_SUMMARY_FILE.parent)
    summary = resolution.get("summary", "")
    claimed = [
        item.get("id", "?")
        for item in resolution.get("items", [])
        if isinstance(item, dict) and item.get("status") == "fixed"
    ]
    if claimed:
        body = (
            "[Bot]: the review-resolution agent reported "
            f"{len(claimed)} finding(s) as fixed ({', '.join(claimed)}), but the worktree is "
            "unchanged — those fixes were lost, not applied. Nothing was pushed."
        )
        if summary:
            body += f"\n\n{summary}"
        body += f"\n\n{diagnostics}"
        comment(pr, body)
        print(
            "[main2main-pr] agent claims fixes but left no tree change; see no-changes.md",
            file=sys.stderr,
        )
        return 1
    body = (
        "[Bot]: the review-resolution agent made no code changes, so nothing was pushed. "
        "The open findings and threads are unchanged."
    )
    if summary:
        body += f"\n\n{summary}"
    body += f"\n\n{diagnostics}"
    comment(pr, body)
    return 0


def resolve_review(pr: int, workspace: Path, findings: tuple[str, ...], actor: str) -> int:
    """Address review feedback, push the fixes and publish the outcome."""
    pull = gh_json([f"repos/{GITHUB_REPO}/pulls/{pr}"])
    eligible, reason = is_auto_pr(pull)
    if not eligible:
        comment(pr, f"[Bot]: main2main review resolution refused: {reason}.")
        print(f"[main2main-pr] refused: {reason}", file=sys.stderr)
        return 1

    try:
        expected = prepare_workspace(workspace, pull)
    except Exception as exc:  # noqa: BLE001 - a broken checkout is reported, not retried blindly
        comment(pr, f"[Bot]: could not prepare the PR workspace.\n\n```\n{exc}\n```")
        print(f"[main2main-pr] prepare workspace failed: {exc}", file=sys.stderr)
        return 1
    # Pre-rebase onto current main BEFORE checking review items / running the
    # agent: the PR CI the new head triggers rebases onto a main snapshot
    # before running, so a stale branch fails its CI no matter how good the
    # review fixes are.  Running it first also lets a conflict-only request
    # refresh the branch instead of returning "nothing to address".
    # The CI snapshot below is deliberately taken AFTER the rebase, so
    # main-side `.github/` changes are part of the baseline rather than
    # "agent CI edits" that would be reverted as forbidden.
    # Nothing is pushed here — the rebase rides along in the single push at
    # the end of this function.
    rebased: dict | None = None
    if os.environ.get("MAIN2MAIN_REVIEW_PRE_REBASE", "1") != "0":
        outcome = pre_rebase(workspace)
        if not outcome["ok"]:
            comment(
                pr,
                "[Bot]: main2main review resolution could not rebase the branch "
                "onto main before resolving — the pushed head would fail its CI "
                "the same way.\n\n"
                f"- mode: `{outcome.get('mode', 'error')}`\n"
                f"- detail: `{outcome.get('detail', 'unknown error')}`\n\n"
                "Run `/main2main --rebase` first; re-invoke the review "
                "resolution afterwards.",
            )
            print(
                f"[main2main-pr] pre-rebase failed ({outcome.get('mode', 'error')}): "
                f"{outcome.get('detail', '')}",
                file=sys.stderr,
            )
            return 1
        if outcome.get("moved"):
            rebased = outcome
            print(
                f"[main2main-pr] pre-rebase: branch moved onto "
                f"main@{outcome['base_sha'][:12]} (mode={outcome['mode']}, "
                f"conflicts resolved: {len(outcome.get('conflicts') or [])})",
                file=sys.stderr,
            )

    open_findings = ai_findings(pr, findings)
    threads = human_threads(pr)
    if not open_findings and not threads:
        if not rebased:
            comment(pr, "[Bot]: no open AI-review findings or unresolved human review threads to address.")
            return 0
        try:
            push_with_lease(workspace, pull["head"]["ref"], expected)
        except RuntimeError as exc:
            comment(pr, f"[Bot]: the rebased branch could not be pushed.\n\n```\n{exc}\n```")
            print(f"[main2main-pr] rebase-only push rejected: {exc}", file=sys.stderr)
            return 1
        _, baseline_note = update_baseline_if_current(workspace)
        print(f"[main2main-pr] baseline: {baseline_note}", file=sys.stderr)
        comment(
            pr,
            "[Bot]: no open AI-review findings or unresolved human review threads to "
            "address, but the branch was rebased "
            f"onto main@{rebased['base_sha'][:12]} (mode `{rebased['mode']}`, conflicts: "
            f"{', '.join(rebased.get('conflicts') or []) or 'none'}).",
        )
        return 0

    AGENT_SUMMARY_FILE.parent.mkdir(parents=True, exist_ok=True)
    AGENT_SUMMARY_FILE.unlink(missing_ok=True)
    # What the agent starts from: a commit it makes itself (against the
    # prompt) is folded back with a soft reset before "no changes" is decided.
    entry = entry_sha(workspace)
    ci_snapshot = snapshot_ci_config(workspace)
    # One bounded gate-retry round: a ruff error that survives the auto-fix
    # is fed back into a fresh agent run before the round is abandoned (the
    # fix chain's gate_retry convention).  Two resolve-review rounds on PR
    # 25714 failed byte-identically on a SIM105 whose fix ruff itself marks
    # unsafe — without the gate output in the prompt the agent simply writes
    # the same shape again, so a blind re-run buys nothing.
    # MAIN2MAIN_REVIEW_GATE_RETRY=0 restores the single-shot gate.
    gate_retries = 1 if os.environ.get("MAIN2MAIN_REVIEW_GATE_RETRY", "1") != "0" else 0
    gate_retry = ""
    result = None
    for attempt in range(1 + gate_retries):
        prompt = build_prompt(open_findings, threads, workspace=workspace,
                              gate_retry=gate_retry)
        try:
            result = run_agent(prompt, workspace,
                               os.environ.get("MAIN2MAIN_MODEL", DEFAULT_MODEL))
        except subprocess.TimeoutExpired:
            comment(pr, "[Bot]: review-resolution agent timed out; no changes were pushed.")
            print("[main2main-pr] review agent timed out", file=sys.stderr)
            return 1
        except OSError as exc:
            # A missing opencode binary (or any launch failure) must reach the PR
            # as a comment, not escape as a traceback only visible in the job log.
            comment(pr, f"[Bot]: review-resolution agent could not be launched.\n\n```\n{exc}\n```")
            print(f"[main2main-pr] agent launch failed: {exc}", file=sys.stderr)
            return 1

        # The transcript is the only record of what the agent actually did; it is
        # persisted even for a failing run (PR 24841's undiagnosable no-op).  A
        # gate-retry round gets its own file so the first evidence survives.
        trace_name = ("agent-trace.jsonl" if attempt == 0
                      else "agent-trace-retry.jsonl")
        write_trace(result.stdout, AGENT_SUMMARY_FILE.parent / trace_name)
        if result.returncode != 0:
            detail = (result.stderr or result.stdout or "no output").strip()[-2000:]
            comment(pr, f"[Bot]: review-resolution agent failed (exit {result.returncode}).\n\n```\n{detail}\n```")
            print(
                f"[main2main-pr] review agent failed (exit {result.returncode}): {detail[-500:]}",
                file=sys.stderr,
            )
            return 1

        # A commit the agent made itself hides its changes from `git status`.
        recovered = recover_agent_commit(workspace, entry)
        if recovered:
            print(f"[main2main-pr] {recovered}", file=sys.stderr)

        # Revert forbidden CI edits but keep the agent's code changes.
        blocked = drop_ci_changes(workspace, ci_snapshot)
        if blocked:
            comment(
                pr,
                "[Bot]: the review-resolution agent edited CI configuration "
                f"({', '.join(blocked)}). Those edits were discarded and nothing was pushed; "
                "CI changes need a human pull request.",
            )
            print(f"[main2main-pr] agent edited CI configuration: {', '.join(blocked)}", file=sys.stderr)
            return 1

        # The agent's edits go through the same lint gate the fix command uses;
        # auto-fixes ride along in the commit below.
        ok, lint_note = lint_gate(workspace)
        if ok:
            break
        gate_retry = lint_note
        print(f"[main2main-pr] ruff rejected attempt {attempt + 1} "
              f"of {1 + gate_retries}: {lint_note.strip()[-500:]}", file=sys.stderr)
    else:
        suffix = " and one gate-retry round" if gate_retries else ""
        comment(
            pr,
            "[Bot]: the review-resolution agent's changes still fail ruff after the "
            f"auto-fix{suffix}; nothing was pushed.\n\n```\n{gate_retry}\n```",
        )
        print(f"[main2main-pr] ruff still fails: {gate_retry.strip()[-500:]}", file=sys.stderr)
        return 1

    paths = changed_paths(workspace)
    if not paths:
        # The agent wrote no code, but the pre-rebase may have moved the
        # branch: this command also refreshes the PR onto main, so the
        # rebase itself is published and CI re-armed instead of being
        # silently dropped (PR 25909 sat unfixed for half a day because a
        # needed rebase was only ever a comment away).  The PR-25072
        # hardening still applies unchanged: a resolution claiming fixes
        # over a clean tree fails loudly WITHOUT pushing anything.
        resolution = load_resolution()
        if not rebased:
            return _report_unchanged_tree(pr, workspace, entry, result, resolution)
        claimed = [
            item.get("id", "?")
            for item in resolution.get("items", [])
            if isinstance(item, dict) and item.get("status") == "fixed"
        ]
        if claimed:
            return _report_unchanged_tree(pr, workspace, entry, result, resolution)
        try:
            push_with_lease(workspace, pull["head"]["ref"], expected)
        except RuntimeError as exc:
            comment(pr, f"[Bot]: the rebased branch could not be pushed.\n\n```\n{exc}\n```")
            print(f"[main2main-pr] rebase-only push rejected: {exc}", file=sys.stderr)
            return 1
        _, baseline_note = update_baseline_if_current(workspace)
        print(f"[main2main-pr] baseline: {baseline_note}", file=sys.stderr)
        comment(
            pr,
            "[Bot]: no review code changes were needed, but the branch was rebased "
            f"onto main@{rebased['base_sha'][:12]} (mode `{rebased['mode']}`, conflicts: "
            f"{', '.join(rebased.get('conflicts') or []) or 'none'}).",
        )
        return 0

    try:
        new_sha = commit_changes(workspace, "chore: address main2main review feedback")
    except RuntimeError as exc:
        comment(pr, f"[Bot]: the review fixes could not be committed.\n\n```\n{exc}\n```")
        print(f"[main2main-pr] review fixes could not be committed: {exc}", file=sys.stderr)
        return 1
    try:
        push_with_lease(workspace, pull["head"]["ref"], expected)
    except RuntimeError as exc:
        comment(pr, f"[Bot]: review fixes were committed but the push was rejected.\n\n```\n{exc}\n```")
        print(f"[main2main-pr] push rejected: {exc}", file=sys.stderr)
        return 1
    if rebased and rebased.get("conflicts"):
        # With code changes the rebase is visible in the commit history, but
        # a conflict resolution is agent output on top of main — say so.
        comment(
            pr,
            "[Bot]: the branch was rebased onto main@"
            f"{rebased['base_sha'][:12]} before the review fixes were applied "
            f"(conflicts resolved: {', '.join(rebased['conflicts'])}).",
        )

    # The fix survives the daily rebuild only through the baseline ref.
    baseline_updated, baseline_note = update_baseline_if_current(workspace)
    print(f"[main2main-pr] baseline: {baseline_note}", file=sys.stderr)

    # Do NOT comment /ci run here: the patrol requests CI only after the
    # re-review has no open findings.  publish_review_outcome re-requests
    # validation of the fixed findings, which clears the board for that.
    publish_review_outcome(pr, open_findings, threads, load_resolution(), new_sha, actor)
    if baseline_updated:
        comment(pr, f"[Bot]: main2main baseline {baseline_note}.")
    return 0
