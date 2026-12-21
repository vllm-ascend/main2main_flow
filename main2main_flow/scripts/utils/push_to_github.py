#!/usr/bin/env python3
"""Push the main2main patch as a new branch and open a GitHub pull request.

In CI mode (default when PUSH_TO_GITHUB=true):
  1. Ensure gh CLI is authenticated (use GH_TOKEN in CI, or existing gh auth).
  2. Configure git credential helper so git push uses the same token.
  3. If changes are already on a working branch (no --patch-path), use it directly;
     otherwise create a branch from the current commit and apply the final patch.
  4. Push the branch to the fork repo.
  5. Open a PR (non-draft by default; ``PR_DRAFT=true`` requests a draft) via
     ``gh pr create`` with proper commit-range title.
  6. Add labels (``main2main`` + ``ai-review``) and comment ``/review``
     (initial AI review runs before any ``/ci run``; adding labels alone
     starts no workflow in vllm-ascend).
  7. Write the PR URL to a file for downstream workflow steps.

In local mode (PUSH_TO_GITHUB not set):
  1-4: same as above.
  5. Open a regular (non-draft) PR.

Environment variables:
  PUSH_TO_GITHUB  — must be "true" to do anything
  GITHUB_REPO     — target repo "owner/name" (required, e.g. vllm-project/vllm-ascend)
  HEAD_FORK       — fork to push to (optional, e.g. vllm-ascend-ci/vllm-ascend)
  GH_TOKEN        — GitHub Personal Access Token (required in CI;
                    also used by git push via credential helper)
  PR_LABELS       — comma-separated labels to add (default: "main2main")
  PR_DRAFT        — "false" (default) or "true"
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
import time
from datetime import datetime
from pathlib import Path

from main2main_flow.scripts.utils import ci_config_guard
from main2main_flow.scripts.utils.utils import run_git, ts_print

DEFAULT_WORKSPACE_DIR = Path(__file__).parent.parent.parent / "workspace"

# Shared PR-discovery query: the daily runs title their PRs
# "[Misc]feat: adapt to vLLM main (<sha>)" (see _build_pr_title).
MAIN2MAIN_PR_SEARCH = "[Misc]feat: adapt to vLLM main in:title"


def _wait_for_fork_ref(head_fork: str, branch: str, expected_head: str,
                        timeout: int = 30) -> None:
    """Wait for the pushed branch to be visible on GitHub.

    After ``git push``, GitHub may take a moment to reflect the new ref.
    This polls ``git ls-remote`` until the fork branch matches the expected HEAD.
    """
    fork_url = f"https://github.com/{head_fork}.git"
    deadline = time.time() + timeout
    while time.time() < deadline:
        r = subprocess.run(
            ["git", "ls-remote", fork_url, f"refs/heads/{branch}"],
            capture_output=True, text=True,
        )
        if r.returncode == 0 and r.stdout.strip():
            remote_sha = r.stdout.strip().split()[0]
            if remote_sha == expected_head:
                ts_print(f"[push] Fork ref confirmed: {remote_sha[:8]}")
                return
        time.sleep(2)
    ts_print(f"[push] Warning: fork ref not confirmed within {timeout}s, proceeding anyway")


def _print_diff_diagnostics(ascend_path: Path, branch: str) -> None:
    """Print git diff and log for pre-push diagnostics."""
    r = subprocess.run(
        ["git", "diff", "--stat", "HEAD"],
        cwd=str(ascend_path), capture_output=True, text=True,
    )
    ts_print(f"[push] git diff --stat HEAD:\n{r.stdout.strip() or '(empty)'}")
    r = subprocess.run(
        ["git", "log", "--oneline", "-10"],
        cwd=str(ascend_path), capture_output=True, text=True,
    )
    ts_print(f"[push] git log --oneline -10:\n{r.stdout.strip()}")
    # Compare against upstream/main (vllm-project/vllm-ascend), which is the real base
    base_ref = _resolve_upstream_base(ascend_path, "main")
    if base_ref:
        r = subprocess.run(
            ["git", "rev-list", "--count", f"{base_ref}..{branch}"],
            cwd=str(ascend_path), capture_output=True, text=True,
        )
        count = r.stdout.strip()
        r2 = subprocess.run(
            ["git", "log", "--oneline", f"{base_ref}..{branch}"],
            cwd=str(ascend_path), capture_output=True, text=True,
        )
        ts_print(f"[push] Commits on {branch} not on upstream/main ({base_ref[:8]}): {count} commit(s)\n{r2.stdout.strip() or '(none)'}")
    else:
        ts_print("[push] Could not resolve upstream/main for comparison")


def _resolve_upstream_base(ascend_path: Path, base_branch: str) -> str:
    """Find the upstream base commit for comparison.

    Tries upstream/main, then origin/main, returns empty on failure.
    """
    for ref in (f"upstream/{base_branch}", f"origin/{base_branch}"):
        r = subprocess.run(
            ["git", "rev-parse", "--verify", ref],
            cwd=str(ascend_path), capture_output=True, text=True,
        )
        if r.returncode == 0:
            return r.stdout.strip()
    # Fallback: try ls-remote against the known upstream repo
    r = subprocess.run(
        ["git", "ls-remote", "https://github.com/vllm-project/vllm-ascend.git",
         f"refs/heads/{base_branch}"],
        capture_output=True, text=True,
    )
    if r.returncode == 0 and r.stdout.strip():
        return r.stdout.strip().split()[0]
    return ""


def resolve_squash_baseline(ascend_path: Path | str, fallback: str = "") -> str:
    """Return the PR-level squash baseline: pinned upstream/main, else fallback.

    schedule_main2main.yaml pins ``refs/remotes/upstream/main`` to the upstream
    SHA this run's branch was rebased onto — exactly the PR base.  Squashing
    against the checkout HEAD instead would leave previous runs' sync commits
    (accumulated one per run on the reused main2main_baseline) BELOW the
    baseline, so the PR grows one commit every run (PR #13767 had 4).
    Returns *fallback* when upstream/main is unavailable or not an ancestor of
    HEAD (the branch is always rebased onto it, so this only happens in
    degraded/local runs).
    """
    if not ascend_path:
        return fallback
    r = subprocess.run(
        ["git", "rev-parse", "--verify", "refs/remotes/upstream/main"],
        cwd=str(ascend_path), capture_output=True, text=True,
    )
    if r.returncode != 0:
        return fallback
    base = r.stdout.strip()
    r = subprocess.run(
        ["git", "merge-base", "--is-ancestor", base, "HEAD"],
        cwd=str(ascend_path), capture_output=True, text=True,
    )
    if r.returncode != 0:
        return fallback
    return base


def _has_divergent_commits(ascend_path: Path, branch: str, base_sha: str) -> bool:
    """Check whether *branch* has commits that are not in *base_sha*.

    Fails open (True) when rev-list errors: treating an error as "no
    divergent commits" would skip PR creation AND the baseline update for
    the whole run.
    """
    r = subprocess.run(
        ["git", "rev-list", "--count", f"{base_sha}..{branch}"],
        cwd=str(ascend_path), capture_output=True, text=True,
    )
    if r.returncode != 0:
        ts_print(f"[push] rev-list failed ({r.stderr.strip()[:200]}) — "
                 f"assuming divergent commits and proceeding")
        return True
    count = int(r.stdout.strip()) if r.stdout.strip().isdigit() else 0
    return count > 0


def _detect_default_branch(repo: Path | str, remote: str = "origin") -> str:
    try:
        r = subprocess.run(
            ["git", "symbolic-ref", f"refs/remotes/{remote}/HEAD"],
            cwd=str(repo), capture_output=True, text=True, check=True,
        )
        return r.stdout.strip().rsplit("/", 1)[-1]
    except subprocess.CalledProcessError:
        return "main"




_PROXY_HOST = "gh-proxy.test.osinfra.cn"


def _push_via_proxy(ascend_path: Path | None, head_fork: str, refspec: str,
                    *extra_args: str, lease_branch: str = "") -> None:
    """Push a refspec through the CI proxy with token embedded in the URL.

    The CI runner has ``url.*.insteadOf`` rewrites that route
    ``https://github.com/`` through ``gh-proxy.test.osinfra.cn``.  The proxy
    allows anonymous fetch but needs a PAT token in the URL for push.
    Retries 6 times with capped linear backoff (~3.5 min window).

    Two pack-size guards: before pushing, the remote destination tip is
    shallow-fetched when absent locally (keeps the pack a delta even when
    the local history diverges from the fork), and on an HTTP 413 rejection
    the same refspec is retried DIRECT against github.com (the resident
    jobs' results pushes prove that route works from the runners).

    Routes rotate across attempts: gh-proxy first, then the runner's own
    git-cdn rewrite (``url.*.insteadOf``) when one is configured, with a
    413'd route dropped from the rotation (its rejection is deterministic).
    gh-proxy sits behind a public WAF whose body-size limit produced
    30 consecutive 413s (run 33365868688); the git-cdn route is in-cluster
    and does not traverse that WAF.

    If ``lease_branch`` is given, re-fetch that branch to
    ``refs/remotes/m2m-lease/<branch>`` before EACH attempt - the lease ref
    must be fresh, or a stale ref makes --force-with-lease fail with
    "stale info" on every retry.  If the lease re-fetch itself fails
    (transient network), fall back to a plain --force for that attempt:
    the pushed branch has a single writer (the flow's concurrency group),
    so the lease is an extra guard, not a correctness requirement.

    The retry window is outage-scale (github.com blackouts of several
    minutes have been observed in CI): ~3.5 min of backoff per call, and
    callers may add their own outer retry loop.
    """
    token = os.environ.get("GH_TOKEN") or ""
    if not token:
        run_git(ascend_path, "push", *extra_args, "origin", refspec)
        return

    push_remote = "m2m-push"
    proxy_url = (
        f"https://x-access-token:{token}@"
        f"{_PROXY_HOST}/"
        f"https://github.com/{head_fork}.git"
    )
    cwd = str(ascend_path) if ascend_path else None
    attempts = 6

    # Second proxy route: the runner's own github rewrite
    # (``url.*.insteadOf``, e.g. an in-cluster git-cdn service).  It is
    # reachable wherever the runner's fetches work, and it does not sit
    # behind the public WAF fronting gh-proxy.  Discovered at runtime with
    # the token embedded — the pattern proven by _resolve_push_targets
    # (lessons.py); hosts without the rewrite simply get no extra route.
    gitcdn_url = ""
    cfg = subprocess.run(
        ["git", "config", "--get-regexp", r"^url\..*\.insteadof$"],
        cwd=cwd, capture_output=True, text=True)
    for line in cfg.stdout.splitlines():
        key, _, value = line.partition(" ")
        if "github.com" not in value:
            continue
        base = key[len("url."):-len(".insteadof")]
        scheme, _, rest = base.partition("://")
        if scheme and rest:
            gitcdn_url = (f"{scheme}://x-access-token:{token}@{rest}"
                          f"https://github.com/{head_fork}.git")
            break
        # ssh-form rewrites (no scheme) cannot carry the token in the URL —
        # keep scanning for an http(s) rewrite instead of stopping here.
    routes = [proxy_url] + ([gitcdn_url] if gitcdn_url else [])

    # Negotiation seed: the push pack degenerates to a full tree when the
    # client lacks the remote destination tip (fresh-mode histories diverge
    # from the fork), which once blew past the proxy's HTTP 413 body limit.
    # Shallow-fetch just that tip so pack-objects can exclude its tree as a
    # "have".  Best effort — a failed seed leaves negotiation to the push.
    dst = refspec.rsplit(":", 1)[-1] if ":" in refspec else ""
    dst_branch = (dst[len("refs/heads/"):]
                  if dst.startswith("refs/heads/") else "")
    if dst_branch:
        ls = subprocess.run(
            ["git", "ls-remote", f"https://github.com/{head_fork}.git",
             f"refs/heads/{dst_branch}"],
            cwd=cwd, capture_output=True, text=True, timeout=120)
        tip = ls.stdout.split()[0] if (ls.returncode == 0
                                       and ls.stdout.split()) else ""
        have_tip = subprocess.run(
            ["git", "cat-file", "-e", tip + "^{commit}"],
            cwd=cwd, capture_output=True).returncode == 0
        if tip and not have_tip:
            sf = subprocess.run(
                ["git", "fetch", "--force", "--no-tags", "--depth", "1",
                 proxy_url, f"refs/heads/{dst_branch}"],
                cwd=cwd, capture_output=True, text=True, timeout=300)
            if sf.returncode == 0:
                ts_print(f"[push] negotiation seed: remote {dst_branch} tip "
                         f"{tip[:12]} was absent locally — fetched shallow")
            else:
                ts_print(f"[push] negotiation seed fetch failed (push "
                         f"continues): {sf.stderr.strip()[:200]}")

    last_error = ""
    for attempt in range(1, attempts + 1):
        # Rotate routes across attempts: a proxy-specific failure (WAF 413,
        # transient outage) must not burn every attempt on the same path.
        route = routes[(attempt - 1) % len(routes)]
        push_args = extra_args
        if lease_branch:
            lf = subprocess.run(
                ["git", "fetch", f"https://github.com/{head_fork}.git",
                 f"refs/heads/{lease_branch}:refs/remotes/m2m-lease/{lease_branch}"],
                cwd=cwd, capture_output=True, text=True, timeout=120,
            )
            if lf.returncode != 0:
                ts_print(f"[push] lease re-fetch failed ({lf.stderr.strip()[:200]}) "
                         f"— falling back to plain --force", flush=True)
                push_args = tuple(
                    ("--force" if a.startswith("--force-with-lease=") else a)
                    for a in extra_args)
        subprocess.run(["git", "remote", "remove", push_remote],
                       cwd=cwd, capture_output=True, text=True)
        subprocess.run(["git", "remote", "add", push_remote, route],
                       cwd=cwd, capture_output=True, text=True)
        # remote add embeds the PAT in .git/config — the remove below must
        # run even when the push raises (e.g. TimeoutExpired), or the token
        # persists in the checkout for the rest of the job.
        try:
            r = subprocess.run(
                ["git", "-c", "http.https://github.com/.extraheader=",
                 "push", *push_args, push_remote, refspec],
                cwd=cwd, capture_output=True, text=True, timeout=900,
            )
        finally:
            subprocess.run(["git", "remote", "remove", push_remote],
                           cwd=cwd, capture_output=True, text=True)
        if r.returncode == 0:
            if r.stdout.strip():
                ts_print(f"[push] git push stdout:\n{r.stdout.strip()}", flush=True)
            return
        last_error = r.stderr.strip() or "(no stderr)"
        ts_print(
            f"[push] git push attempt {attempt}/{attempts} FAILED "
            f"(exit {r.returncode}):\n{last_error}",
            flush=True,
        )
        if re.search(r"\b(?:413|418)\b", last_error):
            # HTTP 413 = the proxy rejected the request body outright;
            # 418 = the WAF blocked the client outright (observed from
            # non-runner hosts, which the proxy only serves in-cluster).
            # Both are deterministic, so retrying through the same path
            # cannot help.  Drop the offending route from the rotation
            # (kept when it is the only route, preserving the
            # retry-with-backoff behavior for single-route hosts) and try
            # the remaining ones.
            if len(routes) > 1:
                routes = ([u for u in routes if u != route]
                          or [f"https://x-access-token:{token}"
                              f"@github.com/{head_fork}.git"])
                ts_print(f"[push] 413: dropped a proxy route from rotation "
                         f"({len(routes)} route(s) left)", flush=True)
            # The resident jobs' results pushes already go DIRECT to
            # github.com successfully (a token-in-URL is not matched by the
            # runner's url.*.insteadOf rewrite, so it bypasses the proxy).
            direct_url = (f"https://x-access-token:{token}"
                          f"@github.com/{head_fork}.git")
            dr = subprocess.run(
                ["git", "-c", "http.https://github.com/.extraheader=",
                 "push", *push_args, direct_url, refspec],
                cwd=cwd, capture_output=True, text=True, timeout=900,
            )
            if dr.returncode == 0:
                ts_print("[push] proxy rejected the push (HTTP 413/418); "
                         "direct github.com push succeeded", flush=True)
                return
            ts_print(f"[push] direct github.com push also failed: "
                     f"{dr.stderr.strip()[-400:]}", flush=True)
        if attempt < attempts:
            time.sleep(min(15 * attempt, 60))

    raise subprocess.CalledProcessError(128, ["git", "push", "..."],
                                        output="", stderr=last_error)


def _force_squash(ascend_path: Path, base_ref: str, branch: str) -> None:
    """Force-squash all commits above *base_ref* into one (no-op if <= 1).

    Safety net for the "exactly 1 commit per PR" invariant: if
    generate_final_post's squash was skipped or failed, this guarantees the
    pushed branch has a single commit above the PR base.
    """
    if not base_ref:
        return
    try:
        count = subprocess.run(
            ["git", "rev-list", "--count", f"{base_ref}..HEAD"],
            cwd=str(ascend_path), capture_output=True, text=True,
        )
        if count.returncode != 0 or int(count.stdout.strip() or "0") <= 1:
            return
        subprocess.run(["git", "reset", "--soft", base_ref],
                       cwd=str(ascend_path), capture_output=True)
        # Backstop: a .github/workflows edit must never reach the pushed
        # commit (run 35513059821's PAT-scope rejection).
        ci_config_guard.strip(ascend_path, "push force-squash")
        subprocess.run(["git", "add", "-A"], cwd=str(ascend_path), capture_output=True)
        # -s: upstream requires DCO on every commit; the squash commit is
        # the PR's only commit, so it must carry the sign-off itself
        # (the WF runner's git config used to supply it — flow-standalone
        # runs had none).
        subprocess.run(
            ["git", "commit", "-s", "-m", f"main2main: sync vllm upstream [{branch}]"],
            cwd=str(ascend_path), capture_output=True)
        ts_print(f"[push] Force-squashed {count.stdout.strip()} commits into 1 (base={base_ref[:8]})")
    except (ValueError, subprocess.CalledProcessError):
        pass


def _git_push(ascend_path: Path, branch: str, base_ref: str = "") -> None:
    # Final safety net: guarantee exactly 1 commit before push.
    # If generate_final_post squash failed for any reason, force-squash here.
    # Squash baseline: the pinned upstream/main (the PR base) — same as
    # generate_final_post.  DO NOT use origin/main: when
    # MAIN2MAIN_KEEP_BRANCH=true reuses a branch, origin/main (the fork's main)
    # lags behind upstream main, so origin/main..HEAD includes thousands of
    # upstream commits, and squashing them all produces a multi-GB commit that
    # git push rejects with HTTP 413.
    if not base_ref:
        # Self-heal when the caller didn't pass a base (e.g. CLI usage).
        base_ref = resolve_squash_baseline(ascend_path)
    if not base_ref:
        ts_print("[push] No squash baseline available, skipping force-squash safety net")
        _push_with_lease(ascend_path, branch)
        return

    _force_squash(ascend_path, base_ref, branch)
    # Preflight: if a committed forbidden .github change somehow survived
    # the two squash strips, abort LOUDLY instead of burning the push
    # retries on GitHub's PAT-scope rejection (run 35513059821).  Only the
    # two flow-owned pointer files may change under .github/.
    bad = ci_config_guard.committed_violations(ascend_path, base_ref)
    if bad:
        raise SystemExit(
            f"[push] refusing to push: the commit contains forbidden "
            f".github edit(s) ({', '.join(bad[:3])}) — only "
            f"vllm-main-verified.commit and vllm-release-tag.commit may "
            f"change; fix the task in code")
    _push_with_lease(ascend_path, branch)


def _push_with_lease(ascend_path: Path, branch: str) -> None:
    """Force-push with --force-with-lease, re-fetching the lease ref per attempt.

    --force-with-lease requires a remote-tracking ref (refs/remotes/<remote>/<branch>).
    On KEEP_BRANCH reuse the fork branch exists but the local repo has no
    tracking ref for it (actions/checkout doesn't fetch it), so a bare
    --force-with-lease would be rejected with "stale info".  _push_via_proxy
    fetches the fork's ref to refs/remotes/m2m-lease/<branch> before each
    attempt so the lease stays fresh.
    """
    head_fork = os.environ.get("HEAD_FORK", "")
    # Explicit lease form: <remote-side ref>:<local expect ref>.  The bare
    # single-arg form (--force-with-lease=m2m-lease/<branch>) names a
    # remote-side ref that does not exist, so git applies NO force and NO
    # lease protection — the push silently degrades to a protected fast-forward.
    _push_via_proxy(ascend_path, head_fork,
                    branch,
                    f"--force-with-lease=refs/heads/{branch}"
                    f":refs/remotes/m2m-lease/{branch}",
                    lease_branch=branch)


def _push_branch_to_fork(ascend_path: Path, branch: str, head_fork: str,
                         base_ref: str = "") -> str:
    """Push *branch* to the fork (or origin in local mode).

    Returns the PR head ref (``owner:branch`` for a fork push, plain branch
    for local).  Shared by the normal PR path and the gate-failure backup
    path so both use the same push hardening and origin restoration.
    """
    if not head_fork:
        _force_squash(ascend_path, base_ref, branch)
        run_git(ascend_path, "push", "origin", branch)
        ts_print(f"[push] Pushed branch '{branch}'.")
        return branch
    saved_origin = run_git(ascend_path, "config", "--get", "remote.origin.url").strip()
    fork_url = f"https://github.com/{head_fork}.git"
    try:
        run_git(ascend_path, "remote", "set-url", "origin", fork_url)
        ts_print(f"[push] Set origin to {fork_url}")
        _git_push(ascend_path, branch, base_ref=base_ref)
        ts_print(f"[push] Pushed to {fork_url}")
    finally:
        run_git(ascend_path, "remote", "set-url", "origin", saved_origin)
    return f"{head_fork.split('/')[0]}:{branch}"


def _close_old_main2main_prs(github_repo: str, current_pr_number: str) -> None:
    """Close old open main2main auto-PRs, keeping only the previous one.

    Identifies main2main PRs by title pattern ``[Misc]feat: adapt to vLLM main``.
    Draft state is no longer a keep signal (new PRs are created non-draft):
    the newest old PR (highest PR number) is retained as the previous PR and
    every older open one is closed with a comment pointing to the new PR.  The
    retained previous PR's fork branch is protected by
    ``_delete_old_main2main_branches``.
    """
    r = subprocess.run(
        ["gh", "pr", "list", "--repo", github_repo,
         "--search", MAIN2MAIN_PR_SEARCH,
         "--state", "open", "--json", "number,title,isDraft",
         "--limit", "50"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        ts_print(f"[push] gh pr list failed: {r.stderr.strip()[:300]}")
        return
    try:
        prs = json.loads(r.stdout)
    except json.JSONDecodeError:
        ts_print(f"[push] gh pr list returned non-JSON: {r.stdout[:200]}")
        return
    others = [pr for pr in prs if str(pr.get("number", "")) != current_pr_number]
    others.sort(key=lambda pr: int(pr.get("number") or 0), reverse=True)
    keep_num = str(others[0].get("number", "")) if others else ""
    ts_print(f"[push] Found {len(prs)} open main2main PR(s) to evaluate for closure")
    if keep_num:
        ts_print(f"[push] Keeping previous main2main PR #{keep_num}")
    for pr in prs:
        num = str(pr.get("number", ""))
        if num == current_pr_number:
            continue
        if num == keep_num:
            continue
        title = pr.get("title", "")
        ts_print(f"\n[push] Closing old main2main PR #{num}: {title}")
        cr = subprocess.run(
            ["gh", "pr", "close", num, "--repo", github_repo],
            capture_output=True, text=True,
        )
        if cr.returncode != 0:
            ts_print(f"[push]   failed to close #{num}: {cr.stderr.strip()[:300]}")
        else:
            subprocess.run(
                ["gh", "pr", "comment", num, "--repo", github_repo,
                 "-b", f"Superseded by #{current_pr_number}."],
                capture_output=True, text=True,
            )


def _update_baseline_ref(ascend_path: Path, head_fork: str,
                         source_branch: str) -> None:
    """Push the current vllm-ascend HEAD to the baseline ref.

    The baseline ref (refs/heads/main2main_baseline, overridable via
    MAIN2MAIN_BASELINE_REF for validation runs) marks "the vllm-ascend
    state corresponding to the last vllm commit that passed e2e".  Next
    day's run starts from this ref to do incremental adaptation instead of
    re-adapting from upstream/main.
    """
    if not head_fork:
        ts_print("[push] No HEAD_FORK configured, skipping baseline ref update")
        return
    baseline_ref = os.getenv("MAIN2MAIN_BASELINE_REF", "main2main_baseline")
    _push_via_proxy(ascend_path, head_fork,
                    f"{source_branch}:refs/heads/{baseline_ref}",
                    "--force")
    ts_print(f"[push] Updated {baseline_ref} -> {source_branch}")


def _update_baseline_after_push(ascend_path: Path, head_fork: str,
                                branch: str,
                                update_baseline: bool = True) -> bool:
    """Write the baseline ref after a push, unless the gate failed.

    A tree that failed the final quality gate must never become tomorrow's
    baseline: the next daily run would inherit an unverified adaptation.
    The fix chain writes the baseline back once a repair is verified.
    """
    if not update_baseline:
        ts_print("[push] Gate failed -> baseline ref NOT updated "
                 "(the /main2main --fix chain writes it after a verified repair)")
        return False
    if not branch:
        return False
    baseline_ok = False
    for attempt in range(1, 4):
        try:
            _update_baseline_ref(ascend_path, head_fork, branch)
            baseline_ok = True
            break
        except Exception as exc:
            ts_print(f"[push] baseline ref update attempt "
                     f"{attempt}/3 FAILED: {exc}", flush=True)
            if attempt < 3:
                time.sleep(30 * attempt)
    if not baseline_ok:
        ts_print("::error::[push] baseline ref NOT updated — the "
                 "next run will adapt from upstream/main (fresh "
                 "mode) instead of the accumulated baseline",
                 flush=True)
    return baseline_ok


def _open_pr_head_branches(github_repo: str) -> set[str] | None:
    """Head refs of all open main2main PRs (current + retained previous).

    Draft state no longer distinguishes merge candidates (new PRs are
    non-draft), so every still-open main2main PR's head branch is protected.
    Returns ``None`` when the query itself fails: the caller must then skip
    the cleanup rather than fall back to blind deletion — deleting the branch
    of an open PR cannot be undone automatically (the patrol could no longer
    fetch it to rebase/fix the PR).
    """
    r = subprocess.run(
        ["gh", "pr", "list", "--repo", github_repo,
         "--search", MAIN2MAIN_PR_SEARCH,
         "--state", "open", "--json", "headRefName",
         "--limit", "50"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        ts_print(f"[push] gh pr list failed: {r.stderr.strip()[:300]}")
        return None
    try:
        prs = json.loads(r.stdout)
    except json.JSONDecodeError:
        ts_print(f"[push] gh pr list returned non-JSON: {r.stdout[:200]}")
        return None
    return {pr.get("headRefName", "") for pr in prs} - {""}


def _delete_old_main2main_branches(ascend_path: Path, head_fork: str,
                                    github_repo: str = "",
                                    keep_n: int = 3) -> None:
    """Delete old main2main_auto_* branches from the fork, keeping newest N.

    Branches backing any open main2main PR are never deleted, no matter how
    old they are: losing the branch would strand the PR (see
    ``_open_pr_head_branches``).
    """
    if not head_fork:
        return
    protected = _open_pr_head_branches(github_repo) if github_repo else set()
    if protected is None:
        ts_print("[push] Skipping branch cleanup: could not determine open-PR head branches")
        return
    if protected:
        ts_print(f"[push] Protecting open-PR head branches: {', '.join(sorted(protected))}")
    # List all branches in the fork
    r = subprocess.run(
        ["gh", "api", f"repos/{head_fork}/branches", "--paginate",
         "-q", ".[].name"],
        capture_output=True, text=True,
    )
    if r.returncode != 0:
        ts_print(f"[push] Warning: failed to list branches: {r.stderr.strip()[:200]}")
        return
    branches = [b.strip() for b in r.stdout.splitlines() if b.strip()]
    # Filter main2main_auto_* timestamped branches (NEVER touch main2main_baseline)
    auto_branches = sorted(
        [b for b in branches if b.startswith("main2main_auto_")],
        reverse=True,  # newest first by timestamp string
    )
    to_delete = [b for b in auto_branches[keep_n:] if b not in protected]
    if not to_delete:
        return
    ts_print(f"[push] Deleting {len(to_delete)} old main2main_auto_* branches (keeping newest {keep_n})")
    for b in to_delete:
        if b == "main2main_baseline":
            continue
        try:
            _push_via_proxy(ascend_path, head_fork, f":refs/heads/{b}")
            ts_print(f"[push]   deleted {b}")
        except subprocess.CalledProcessError:
            ts_print(f"[push]   failed to delete {b}, continuing")


def _labels_present(github_repo: str, pr_number: str, labels: list[str]) -> list[str]:
    """Return the requested labels the PR is actually missing.

    An unreadable answer cannot prove a label is there, so it reports every
    requested label as missing — the caller then fails loudly instead of
    trusting silence (PR 25909/25840: the label POST failed on every recent
    auto PR and the warning was the only trace for a week).
    """
    result = subprocess.run(
        ["gh", "api", f"/repos/{github_repo}/issues/{pr_number}/labels",
         "-q", ".[].name"],
        capture_output=True, text=True, timeout=60,
    )
    if result.returncode != 0:
        return list(labels)
    current = {name.strip() for name in result.stdout.splitlines() if name.strip()}
    return [label for label in labels if label not in current]


def _add_labels(github_repo: str, pr_number: str, labels: list[str]) -> str | None:
    """Add *labels* to the PR; return None on success, the failure reason.

    Use REST API (not `gh pr edit` — that hits GraphQL which requires
    read:org scope).  POST with a JSON array of label names.
    --input - is REQUIRED: without it `gh api` ignores stdin and sends a
    nil body → 422 "Invalid request" (PRs then miss the PR label and
    vllm-ascend's ci-gate fails with "Selected tests are required" —
    PR #14376; the label was `ready-all`, now `main2main`).

    A POST that failed every round is NOT accepted as the PR's state: the
    repo's own labeler bot or a human may have added the label through
    another route, so the actual labels are read back before failing.
    Missing labels are a hard failure for the caller (a PR without
    `main2main` never runs its CI — every recent auto PR waited hours for a
    human to notice the silent warning; `DEV_SUBMITTER_TOKEN` has
    pull-requests:write but lacks the issues write the label POST needs).
    """
    if not labels:
        return None
    last_err = ""
    for attempt in range(1, 4):
        result = subprocess.run(
            ["gh", "api", "--method", "POST",
             "-H", "Accept: application/vnd.github+json",
             "--input", "-",
             f"/repos/{github_repo}/issues/{pr_number}/labels"],
            input=json.dumps(labels),  # ["main2main"]
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode == 0:
            ts_print(f"[push] Labels added: {labels}")
            return None
        last_err = result.stderr.strip()
        ts_print(f"[push] Label add attempt {attempt}/3 FAILED: {last_err}")
        if attempt < 3:
            time.sleep(15 * attempt)
    missing = _labels_present(github_repo, pr_number, labels)
    if not missing:
        ts_print(f"[push] Labels {labels} verified present on PR {pr_number} "
                 "after failed POST attempts (added via another route).")
        return None
    ts_print(
        f"::error::[push] Labels {missing} are MISSING on PR "
        f"{github_repo}#{pr_number} — vllm-ascend's ci-gate will not run "
        f"('Selected tests are required'). POST failed 3x: {last_err}"
    )
    return f"labels {missing} missing on PR {pr_number} after 3 attempts: {last_err}"


def _comment_pr_command(github_repo: str, pr_number: str,
                        command: str = "/review") -> str | None:
    """Post *command* on the PR; return None on success, failure reason.

    Adding labels triggers nothing by itself in vllm-ascend: an initial
    ``/review`` comment (with the ``ai-review`` label present) starts AI
    review first; the patrol requests ``/ci run`` only after the review has
    no open findings.  Uses the same REST API + retry shape as
    ``_add_labels``.
    """
    last_err = ""
    for attempt in range(1, 4):
        result = subprocess.run(
            ["gh", "api", "--method", "POST",
             "-H", "Accept: application/vnd.github+json",
             "--input", "-",
             f"/repos/{github_repo}/issues/{pr_number}/comments"],
            input=json.dumps({"body": command}),
            capture_output=True, text=True, timeout=120,
        )
        if result.returncode == 0:
            ts_print(f"[push] Posted {command} comment on PR {pr_number}")
            return None
        last_err = result.stderr.strip()
        ts_print(f"[push] {command} comment attempt {attempt}/3 FAILED: {last_err}")
        if attempt < 3:
            time.sleep(15 * attempt)
    ts_print(
        f"::error::[push] Failed to post {command} on PR "
        f"{github_repo}#{pr_number} — AI review will not start. "
        f"POST failed 3x: {last_err}"
    )
    return f"{command} comment failed on PR {pr_number} after 3 attempts: {last_err}"


def _label_and_request_review(github_repo: str, pr_number: str,
                              labels: list[str]) -> str | None:
    """Apply *labels* (+ ``ai-review``), then comment ``/review``.

    The comment waits for a successful label application: ``/review``
    requires the passive ``ai-review`` label, and a failed label POST likely
    means the token also lacks the issues:write permission the comment needs.
    """
    effective = list(dict.fromkeys([*labels, "ai-review"]))
    label_error = _add_labels(github_repo, pr_number, effective)
    if label_error:
        return label_error
    return _comment_pr_command(github_repo, pr_number, "/review")


def push_and_create_pr(
    ascend_path: Path,
    github_repo: str,
    patch_path: Path | None = None,
    summary_path: Path | None = None,
    workspace_dir: Path = DEFAULT_WORKSPACE_DIR,
    old_commit: str = "",
    new_commit: str = "",
    head_fork: str = "",
    draft: bool = False,
    labels: list[str] | None = None,
    branch_name: str = "",
    base_ref: str = "",
    update_baseline: bool = True,
) -> str:
    """Create a branch (or reuse current), push to fork, and open a GitHub PR.

    Returns the PR URL, or "" when preconditions are not met.
    Raises subprocess.CalledProcessError on git/gh failure — including a
    PR whose labels could not be applied and verified, or whose ``/review``
    comment could not be posted: without the ``main2main``/``ai-review``
    labels the PR's review/CI never starts, so the run fails loudly instead
    of shipping a silently unreviewed PR (raised only after the baseline
    write-back, which must not be lost to a label/comment problem).
    """
    if not github_repo:
        ts_print("[push] GITHUB_REPO is empty, cannot create PR.", file=sys.stderr)
        return ""

    summary_file = summary_path or workspace_dir / "final_summary.md"
    if not summary_file.exists():
        ts_print(f"[push] Summary file not found: {summary_file}, using empty description.", file=sys.stderr)
        pr_description = ""
    else:
        pr_description = summary_file.read_text(encoding="utf-8")

    # ---- branch ----
    current_branch = run_git(ascend_path, "branch", "--show-current").strip()
    is_detached = not current_branch

    patch_file = patch_path.resolve() if patch_path else None
    has_patch = patch_file and patch_file.exists()

    if is_detached and not has_patch:
        ts_print("[push] Detached HEAD and no patch to apply, cannot push.", file=sys.stderr)
        return ""

    try:
        # Tell gh CLI about github.com directly.  When the runner uses a git
        # proxy (url.insteadOf), git remotes point to the proxy host and gh
        # can't detect github.com from them.  This is essential for gh pr create.
        token = os.environ.get("GH_TOKEN") or ""
        if token:
            subprocess.run(
                ["gh", "auth", "login", "--with-token", "--hostname", "github.com"],
                input=token + "\n", text=True, capture_output=True,
            )
            ts_print("[push] gh auth login --with-token: done")

        # Decide branch and apply patch
        keep_branch = os.getenv("MAIN2MAIN_KEEP_BRANCH", "false").lower() == "true"
        if has_patch:
            if keep_branch and not is_detached:
                # Reuse existing branch.  generate_final_post already squashed
                # and committed — just push.  Only add a new commit if there are
                # uncommitted changes (e.g. format.sh modified files).
                branch = current_branch
                ts_print(f"[push] Reusing branch '{branch}'")
                run_git(ascend_path, "add", "-A")
                diff_cached = subprocess.run(
                    ["git", "diff", "--cached", "--stat"], cwd=str(ascend_path),
                    capture_output=True, text=True,
                ).stdout.strip()
                if diff_cached:
                    # Squash this into the existing commit
                    subprocess.run(["git", "commit", "--amend", "--no-edit"],
                                   cwd=str(ascend_path), capture_output=True)
                    ts_print("[push] Amended squash commit with format fixes.")
                else:
                    ts_print("[push] Working tree clean, push ready.")
            else:
                # Create fresh branch and apply patch
                ts = datetime.now().strftime("%Y%m%d-%H%M%S")
                branch = branch_name or f"update/main2main-{ts}"
                run_git(ascend_path, "checkout", "-b", branch)
                ts_print(f"\n[push] Created branch '{branch}', applying patch: {patch_file}")
                run_git(ascend_path, "apply", str(patch_file))
                run_git(ascend_path, "add", "-A")
                commit_msg = _build_commit_msg(old_commit, new_commit, ts)
                run_git(ascend_path, "commit", "-s", "-m", commit_msg)
                ts_print(f"[push] Committed as '{commit_msg}'.")
        elif is_detached:
            branch = branch_name or f"update/main2main-{datetime.now().strftime('%Y%m%d-%H%M%S')}"
            run_git(ascend_path, "checkout", "-b", branch)
            ts_print(f"[push] Created branch '{branch}' from detached HEAD.")
        else:
            # Reuse current branch, no patch to apply
            branch = current_branch
            ts_print(f"[push] Reusing current branch '{branch}' (already has step commits).")

            # ---- diagnostics before push ----
        _print_diff_diagnostics(ascend_path, branch)
        if patch_file and patch_file.exists():
            content = patch_file.read_text(encoding="utf-8")
            ts_print(f"[push] final_target.patch ({len(content)} bytes):\n{content[:3000]}")
        else:
            ts_print("[push] No final_target.patch found, using branch commits directly.")

        # ---- push ----
        head_ref = _push_branch_to_fork(
            ascend_path, branch, head_fork, base_ref=base_ref)

        # ---- PR ----
        base_branch = _detect_default_branch(ascend_path, remote="origin")
        local_head = run_git(ascend_path, "rev-parse", "HEAD").strip()
        ts_print(f"[push] Creating PR: head={head_ref} base={base_branch} repo={github_repo} local_head={local_head[:8]}")

        # Check if branch has commits that differ from the upstream base
        upstream_base = _resolve_upstream_base(ascend_path, base_branch)
        if upstream_base and not _has_divergent_commits(ascend_path, branch, upstream_base):
            ts_print(f"[push] Branch {branch} is at same commit as {base_branch} ({upstream_base[:8]}), skipping PR.")
            return ""

        # Verify the fork branch is visible on GitHub before PR creation
        if head_fork:
            _wait_for_fork_ref(head_fork, branch, local_head)

        pr_title = _build_pr_title(old_commit, new_commit)
        gh_cmd = [
            "gh", "pr", "create",
            "--title", pr_title,
            "--body", pr_description,
            "--head", head_ref,
            "--base", base_branch,
            "--repo", github_repo,
        ]
        if draft:
            gh_cmd.append("--draft")

        # gh pr create inspects git remotes to detect the GitHub host.
        # In proxy CI environments the origin URL points to the proxy,
        # so we temporarily swap it to the real github.com URL.  Pattern
        # from the verified triton-ascend push_to_github.py.
        pr_token = os.environ.get("GH_TOKEN") or ""
        saved_origin = run_git(ascend_path, "config", "--get", "remote.origin.url").strip()
        if pr_token and head_fork:
            pr_origin = f"https://x-access-token:{pr_token}@github.com/{head_fork}.git"
        else:
            pr_origin = saved_origin
        run_git(ascend_path, "remote", "set-url", "origin", pr_origin)

        last_pr_error = ""
        pr_url = ""
        try:
            for attempt in range(1, 6):
                result = subprocess.run(
                    gh_cmd, capture_output=True, text=True, cwd=str(ascend_path),
                    env={**os.environ, "GITHUB_TOKEN": pr_token, "GH_TOKEN": pr_token},
                )
                if result.returncode == 0:
                    pr_url = result.stdout.strip()
                    break
                last_pr_error = result.stderr.strip()
                ts_print(
                    f"[push] PR create attempt {attempt}/5 FAILED: {last_pr_error}",
                    flush=True,
                )
                if "No commits between" in last_pr_error:
                    ts_print("[push] No new commits to create PR for, skipping.")
                    return ""
                if attempt < 5:
                    time.sleep(10 * attempt)
            if not pr_url:
                raise subprocess.CalledProcessError(
                    1, gh_cmd, output="", stderr=last_pr_error)
        finally:
            run_git(ascend_path, "remote", "set-url", "origin", saved_origin)
        ts_print(f"\n[push] PR created: {pr_url}")

        # ---- labels + /review comment ----
        # 10s after create: GitHub is still finalizing the new PR, and an
        # immediate label POST can race that (user request 2026-09-13).
        # _label_and_request_review retries on top of this: the labels must
        # be confirmed before /review is posted, or AI review is not
        # authorized (and findings must clear before the patrol requests CI).
        pr_number = pr_url.rstrip("/").rsplit("/", 1)[-1]
        trigger_error: str | None = None
        if pr_number.isdigit():
            if labels is None:
                labels = ["main2main"]
            time.sleep(10)
            trigger_error = _label_and_request_review(github_repo, pr_number, labels)

        # ---- persist PR URL ----
        pr_url_file = "/tmp/main2main/pr_url.txt"
        Path("/tmp/main2main").mkdir(parents=True, exist_ok=True)
        Path(pr_url_file).write_text(pr_url + "\n")
        ts_print(f"[push] PR URL written to {pr_url_file}")

        # ---- close old main2main PRs ----
        _close_old_main2main_prs(github_repo, pr_number)

        # ---- update baseline ref for next day's incremental run ----
        # The branch we just pushed contains the accumulated adaptation
        # state; mark it as the baseline so tomorrow's run can rebase on
        # top instead of starting from upstream/main.  Must not be lost to
        # a transient failure silently: without it the next run falls back
        # to fresh mode and the incremental adaptation state is gone.
        _update_baseline_after_push(
            ascend_path, head_fork, branch, update_baseline=update_baseline)

        # ---- delete old main2main_auto_* timestamped branches ----
        keep_n = int(os.getenv("MAIN2MAIN_KEEP_BRANCHES", "3"))
        _delete_old_main2main_branches(ascend_path, head_fork,
                                        github_repo=github_repo, keep_n=keep_n)

        # ---- label / review-comment verdict ----
        # Deliberately the LAST step: the PR is already up and the baseline
        # ref above must survive a missing label or a missing /review
        # comment, or the next run silently loses the accumulated adaptation
        # (fresh mode).  Failing here turns the run red so the PR is seen the
        # same night instead of waiting hours for a human to notice AI review
        # never started.
        if trigger_error:
            raise subprocess.CalledProcessError(
                1,
                f"label + /review request on {github_repo}#{pr_number}",
                output=pr_url,
                stderr=trigger_error,
            )

    finally:
        # Only restore if we created a new branch from a different starting point
        if has_patch:
            run_git(ascend_path, "checkout", current_branch if not is_detached else "HEAD")
            ts_print("[push] Restored original ref.")

    return pr_url


def push_backup_branch(ascend_path: Path, head_fork: str,
                       branch_name: str = "", base_ref: str = "",
                       patch_path: Path | None = None,
                       old_commit: str = "", new_commit: str = "") -> str:
    """Push the adaptation tree as a gate-failure backup branch.

    Used when the final gate failed on e2e / release smoke (no PR per the
    2026-10-15 ruling) or when the gate-failed draft PR is disabled.  Only
    the branch is pushed: no PR, no labels, no old-PR cleanup, and no
    baseline ref update.  Returns the pushed branch name, or "" when it
    could not be pushed.

    When *patch_path* is given and HEAD is still at *base_ref* (the flow's
    ``generate_final_post`` restored the checkout before retention runs), a
    fresh ``main2main_auto_*`` branch is created from HEAD and the cumulative
    patch is applied — the patch is the surviving copy of the failed tree,
    including uncommitted gate fixes.  When HEAD already carries the
    adaptation (``MAIN2MAIN_KEEP_BRANCH=true``), uncommitted gate fixes are
    folded into the branch commit instead.
    """
    if not head_fork:
        ts_print("[push] HEAD_FORK is empty, cannot push backup branch.",
                 file=sys.stderr)
        return ""
    branch = branch_name or (
        f"main2main_auto_{datetime.now().strftime('%Y-%m-%d_%H-%M')}")
    current = run_git(ascend_path, "branch", "--show-current").strip()
    patch_file = patch_path.resolve() if patch_path else None
    has_patch = bool(patch_file and patch_file.exists()
                     and patch_file.stat().st_size > 0)

    apply_patch = False
    if has_patch:
        if base_ref:
            ahead = subprocess.run(
                ["git", "rev-list", "--count", f"{base_ref}..HEAD"],
                cwd=str(ascend_path), capture_output=True, text=True,
            )
            try:
                count = (int(ahead.stdout.strip() or "0")
                         if ahead.returncode == 0 else 1)
            except ValueError:
                count = 1
            apply_patch = count == 0
        else:
            apply_patch = True

    if current != branch:
        # Never push the checked-out baseline branch itself: a backup must be
        # a fresh branch so the baseline ref cannot be overwritten.
        run_git(ascend_path, "checkout", "-b", branch)
        ts_print(f"[push] Created backup branch '{branch}'.")
    if apply_patch:
        ts_print(f"[push] Applying cumulative patch to backup branch: "
                 f"{patch_file}")
        run_git(ascend_path, "apply", str(patch_file))

    # Gate fixes are uncommitted working-tree edits (or already included via
    # the replayed patch).  Fold them into the branch commit so the backup
    # matches the tree the gate actually evaluated.
    ci_config_guard.strip(ascend_path, "gate-failure backup")
    run_git(ascend_path, "add", "-A")
    cached = subprocess.run(
        ["git", "diff", "--cached", "--stat"], cwd=str(ascend_path),
        capture_output=True, text=True,
    ).stdout.strip()
    if cached or apply_patch:
        count = 0
        if base_ref:
            r = subprocess.run(
                ["git", "rev-list", "--count", f"{base_ref}..HEAD"],
                cwd=str(ascend_path), capture_output=True, text=True,
            )
            try:
                count = int(r.stdout.strip() or "0")
            except ValueError:
                count = 0
        if count > 0 and not apply_patch:
            run_git(ascend_path, "commit", "--amend", "--no-edit")
            ts_print("[push] Amended backup branch commit with gate fixes.")
        else:
            ts = datetime.now().strftime("%Y%m%d-%H%M%S")
            run_git(ascend_path, "commit", "-s", "-m",
                    _build_commit_msg(old_commit, new_commit, ts))
            ts_print("[push] Committed gate fixes onto backup branch.")

    _push_branch_to_fork(ascend_path, branch, head_fork, base_ref=base_ref)
    ts_print(f"[push] Backup branch pushed to {head_fork}:{branch} "
             "(no PR, baseline untouched)")
    return branch


def _build_commit_msg(old_commit: str, new_commit: str, ts: str) -> str:
    if old_commit and new_commit:
        short_old = old_commit[:8]
        short_new = new_commit[:8]
        return f"main2main: sync vllm upstream ({short_old}...{short_new}) [{ts}]"
    return f"main2main: sync vllm upstream ({ts})"


def _build_pr_title(old_commit: str, new_commit: str) -> str:
    if new_commit:
        return f"[Misc]feat: adapt to vLLM main ({new_commit[:8]})"
    return "main2main: sync vllm upstream"


def main() -> None:
    parser = argparse.ArgumentParser(
        description="Apply the main2main final patch to a new branch and open a GitHub PR."
    )
    parser.add_argument("--ascend-path", type=Path, required=True,
                        help="Local vllm-ascend repository path.")
    parser.add_argument("--patch-path", type=Path, default=None,
                        help="Path to final_target.patch (default: workspace/final_target.patch).")
    parser.add_argument("--summary-path", type=Path, default=None,
                        help="Markdown file used as PR description (default: workspace/final_summary.md).")
    parser.add_argument("--workspace-dir", type=Path, default=DEFAULT_WORKSPACE_DIR,
                        help="Workspace directory containing final_target.patch and final_summary.md.")
    parser.add_argument("--github-repo", default=os.getenv("GITHUB_REPO"),
                        required=not os.getenv("GITHUB_REPO"),
                        help="Target repo in owner/name form, e.g. vllm-project/vllm-ascend (or set $GITHUB_REPO).")
    parser.add_argument("--old-commit", default="",
                        help="Old vLLM commit for PR title (first 8 chars used).")
    parser.add_argument("--new-commit", default="",
                        help="New vLLM commit for PR title (first 8 chars used).")
    parser.add_argument("--head-fork", default=os.getenv("HEAD_FORK", ""),
                        help="Fork repo to push to, e.g. vllm-ascend-ci/vllm-ascend.")
    parser.add_argument("--draft", action="store_true",
                        default=os.getenv("PR_DRAFT", "false").lower() == "true",
                        help="Create as draft PR (default: false).")
    parser.add_argument("--labels", default=os.getenv("PR_LABELS", "main2main"),
                        help="Comma-separated labels to add to the PR.")
    parser.add_argument("--branch-name", default="",
                        help="Branch name (auto-generated if empty).")
    parser.add_argument("--push", action="store_true",
                        default=os.getenv("PUSH_TO_GITHUB", "false").lower() == "true",
                        help="Actually push and create PR (default: $PUSH_TO_GITHUB).")
    args = parser.parse_args()

    if not args.push:
        ts_print("[push] PUSH_TO_GITHUB is not true, skipping.", file=sys.stderr)
        sys.exit(0)

    label_list = [lbl.strip() for lbl in args.labels.split(",") if lbl.strip()] if args.labels else []

    push_and_create_pr(
        ascend_path=args.ascend_path,
        patch_path=args.patch_path,
        summary_path=args.summary_path,
        workspace_dir=args.workspace_dir,
        github_repo=args.github_repo,
        old_commit=args.old_commit,
        new_commit=args.new_commit,
        head_fork=args.head_fork,
        draft=args.draft,
        labels=label_list,
        branch_name=args.branch_name,
    )


if __name__ == "__main__":
    main()
