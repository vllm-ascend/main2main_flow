"""Rebase the accumulated main2main baseline onto upstream main inside the flow.

``schedule_main2main.yaml`` used to run ``git rebase`` in ``resolve-source``
and silently ``git rebase --abort`` on conflict, then start in fresh mode.
Run #323 (2026-12-04) is the reason this lives here now: the baseline pinned
``5f898254`` (vLLM merged 2026-12-03) while vllm-ascend main had moved 39
commits, the 104-file baseline sync commit conflicted on 7 files, the abort
was silent, and the run fell back to main's ``65ada0c4`` pin — 686 commits,
21 steps, 5h28m, one commit shipped.

The flow now performs the rebase itself and hands conflicts to the
``adapter-rebase`` role.  Everything after the adapter is deterministic:
pin files must keep the baseline's values, ``.github/`` may only differ in
those pin files, no conflict markers / syntax errors may survive, and a
failed resolution aborts the rebase (loudly) instead of shipping a tree that
was never verified.

When upstream main already pins a vLLM commit at or ahead of the baseline's
(main merged a newer main2main PR, or both are at the same level), the
baseline's incremental state adds nothing and replaying it only re-opens an
already-covered range: the run resets to upstream main and starts from there
(``mode=main_ahead``).  The ancestry test runs in the **vLLM** checkout -- the
pins are vLLM commit SHAs and are not objects of the vllm-ascend repository --
and an inconclusive comparison (missing commit, empty pin) falls back to the
replay with the reason recorded.  This pin comparison takes precedence over
the "baseline already based on upstream" noop shortcut: identical pins always
start from upstream main, even when the baseline was already rebased onto main
(run #348).  ``MAIN2MAIN_BASELINE_MAIN_AHEAD=0`` restores the replay
unconditionally.

Two more decisions run before the replay, both learned from run 52343353979
(2026-12-28, the 01:00 run that died in four minutes with no adaptation at
all):

* **Has the baseline's PR already landed?**  ``gh api
  repos/<repo>/commits/<baseline>/pulls`` says merged/closed/open.  A merged
  PR means main holds the squashed equivalent, so replaying the chain can
  only re-open the same files — the branch is reset to main
  (``mode=pr_merged``).  This is decisive: no pin inference, no conflict
  resolution, no dependence on the adapter.  ``MAIN2MAIN_BASELINE_PR_STATE=0``
  disables it, and any API failure degrades to ``unknown`` so a rebase can
  never fail because GitHub was unreachable.
* **Collapse the chain into one replay commit.**  Review-feedback and CI-fix
  rounds leave N commits editing the same handful of files; replaying them
  one by one spends one adapter round per commit and the budget (default 3)
  is gone on the same files.  ``_squash_for_single_replay`` rewrites
  ``upstream..head`` as one commit on the merge base, so each file conflicts
  once.  ``MAIN2MAIN_BASELINE_SQUASH=0`` disables it.

The pin comparison also auto-detects ``<workspace>/vllm-upstream`` when the
caller passes neither *vllm_path* nor *workspace_dir* — that is the
workflow's ``Create working branch`` pre-step, which otherwise replays the
baseline and only lets the flow take the ``main_ahead`` decision later.

This module deliberately does not import ``opencode_adapter`` at module
level: the adapter import exits the process when the ``opencode`` binary is
missing, and the deterministic rebase fast path must keep working without it.
"""

from __future__ import annotations

import ast
import json
import os
import re
import subprocess
import time
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any, Callable

from main2main_flow.scripts.utils.utils import (
    BASELINE_REBASE_BASELINE_PATCH,
    BASELINE_REBASE_CONFLICT_FILE,
    BASELINE_REBASE_CONFLICT_PATCH,
    BASELINE_REBASE_DIR,
    BASELINE_REBASE_GUARD_FILE,
    BASELINE_REBASE_NOTES_FILE,
    BASELINE_REBASE_RESULT_FILE,
    BASELINE_REBASE_UPSTREAM_COMMITS,
    BASELINE_REBASE_UPSTREAM_PATCH,
    WORKSPACE_DIR,
    ts_print,
)

# The only files under .github/ a baseline sync commit may change.  Broader
# CI-config edits are stripped by ci_config_guard at the squash chokepoints;
# a rebase that resurrects them (e.g. "resolve" a workflow conflict by taking
# the baseline side) must never reach a verified-green tree.
PIN_FILES = (
    ".github/vllm-main-verified.commit",
    ".github/vllm-release-tag.commit",
)
_ALLOWED_GITHUB_FILES = frozenset(PIN_FILES)
_CONFLICT_MARKER_RE = re.compile(r"^(?:<{7} |={7}$|>{7} )", re.M)

# The fork's ``main2main_baseline`` branch keeps the previous run's whole
# commit chain: the sync commit plus every review-feedback / CI-fix round the
# PR needed.  Once that PR is merged, main carries the same content in ONE
# squashed commit, so replaying the chain conflicts on each of those commits
# again (squash merges are invisible to git's ancestry).  Run 52343353979
# (2026-12-28) replayed 5 commits that all touched
# ``vllm_ascend/ops/gdn_checkpoint.py`` and its two UT files; rounds 1/2/3
# went to commits 2/3/4 of the *same* files, the budget ran out, and the job
# died inside ``Create working branch`` — the flow step itself never ran (0
# seconds), so there was no adaptation and no PR.
_DEFAULT_REPO = "vllm-project/vllm-ascend"


@dataclass
class RebaseResult:
    """Outcome of one baseline rebase attempt.

    ``ok`` means the run may continue.  ``use_fresh`` means it continues in
    fresh mode (the branch was moved to upstream main): the baseline was
    fully upstreamed, main's pin was at or ahead of the baseline's, or the
    baseline could not be resolved and strict mode is off.  ``ok=False`` is
    an environment/guard failure the caller must surface loudly.

    ``mode`` is one of: ``skipped`` (no SHA handed over), ``noop`` (baseline
    already based on upstream; only reached when main's pin is behind the
    baseline's or the pin comparison is unavailable — identical pins are
    decided as ``main_ahead`` first), ``clean`` (replayed without conflicts),
    ``adapter`` (conflicts resolved by the adapter), ``pr_merged`` /
    ``pr_closed`` / ``main_ahead`` / ``fully_upstreamed`` (fresh mode, not an
    error), ``exhausted`` / ``guard_failed`` / ``adapter_unavailable`` /
    ``timeout`` (resolution failed; ``ok=True`` only when strict is off and
    the branch was reset to upstream), and ``error`` (the rebase never
    started).

    ``pr_merged`` is the decisive test: the baseline commit's own PR already
    landed, so main holds the squashed equivalent and replaying the chain can
    only re-open the same files (run 52343353979).  It needs no pin inference
    and no conflict resolution at all.

    A baseline pin NEWER than main's is NOT a fresh outcome: while the last
    main2main PR is unmerged the baseline always leads main, so the baseline
    replays and keeps its pin (run #342 / PR 25740).  The former
    ``baseline_ahead`` mode was removed — its ancestry test queried the
    ascend repo for vLLM SHAs, so it never fired in CI, and had it fired it
    would have fresh-reset on every pending-PR run (the run #323 shape).
    """

    mode: str = "skipped"
    ok: bool = True
    use_fresh: bool = False
    baseline_sha: str = ""
    upstream_sha: str = ""
    baseline_pin: str = ""
    baseline_tag: str = ""
    resolved_pin: str = ""
    resolved_tag: str = ""
    conflict_files: list[str] = field(default_factory=list)
    rounds: int = 0
    adapter_calls: int = 0
    strict: bool = True
    detail: str = ""
    artifacts_dir: str = ""
    # Observability for the "why did the 01:00 run die in 4 minutes" question:
    # the PR state of the baseline commit, the vLLM checkout used for the pin
    # comparison, and how many commits the pre-replay squash collapsed.
    pr_state: str = ""
    pr_detail: str = ""
    vllm_path: str = ""
    squashed_commits: int = 0

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _git(repo: Path, *args: str, timeout: int = 600,
         check: bool = False) -> subprocess.CompletedProcess:
    # Lenient decode: this helper carries diff text (conflict / side patches)
    # for evidence and adapter prompts, and a non-UTF-8 byte anywhere in it
    # must not abort the rebase at startup (the run 47524837508 crash shape).
    return subprocess.run(
        ["git", *args], cwd=str(repo), capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=timeout, check=check,
    )


def _out(repo: Path, *args: str) -> str:
    r = _git(repo, *args)
    return r.stdout.strip() if r.returncode == 0 else ""


def _env_flag(name: str, default: str) -> bool:
    raw = os.environ.get(name) or default
    return raw.strip().lower() not in ("0", "false", "no", "off", "")


def _env_int(name: str, default: int) -> int:
    try:
        return int(os.environ.get(name) or default)
    except ValueError:
        return default


def _read_pin(repo: Path, rev: str = "") -> tuple[str, str]:
    """Return (vllm-main pin, release tag) as committed at *rev* (default: HEAD)."""
    pins = []
    for rel in PIN_FILES:
        spec = f"{rev}:{rel}" if rev else rel
        if rev:
            text = _out(repo, "show", spec)
        else:
            path = repo / rel
            text = path.read_text(encoding="utf-8").strip() if path.exists() else ""
        pins.append(text.strip())
    return pins[0], pins[1]


def _is_ancestor(repo: Path, older: str, newer: str) -> bool:
    if not older or not newer:
        return False
    return _git(repo, "merge-base", "--is-ancestor", older, newer).returncode == 0


def _commit_present(repo: Path, rev: str) -> bool:
    return _git(repo, "cat-file", "-e", f"{rev}^{{commit}}").returncode == 0


def _pins_at_or_ahead(vllm_repo: Path, baseline_pin: str,
                      main_pin: str) -> tuple[str, str]:
    """Classify the two vLLM pins: ``ahead``, ``behind`` or ``inconclusive``.

    The comparison must run in the vLLM checkout: both values are vLLM commit
    SHAs, which are not objects of the vllm-ascend repository (a
    ``merge-base --is-ancestor`` on the ascend repo can never resolve them).
    An inconclusive comparison (pin commit missing from the vLLM checkout,
    empty pin, incomparable pins) returns ``inconclusive`` plus the reason,
    so the caller falls back to replaying the baseline.  ``behind`` — the
    baseline pins a NEWER vLLM commit than main — is the normal daily state
    while the last main2main PR is unmerged: the caller replays and keeps
    the baseline's pin (run #342 / PR 25740).
    """
    if not baseline_pin or not main_pin:
        return "inconclusive", "pin file missing on one side"
    if baseline_pin == main_pin:
        return "ahead", "identical pins"
    if not (vllm_repo / ".git").exists():
        return "inconclusive", f"vLLM checkout {vllm_repo} is not a git repository"
    if not _commit_present(vllm_repo, baseline_pin):
        return "inconclusive", f"baseline pin {baseline_pin[:12]} is not in the vLLM checkout"
    if not _commit_present(vllm_repo, main_pin):
        return "inconclusive", f"upstream pin {main_pin[:12]} is not in the vLLM checkout"
    if _is_ancestor(vllm_repo, baseline_pin, main_pin):
        return "ahead", "the baseline pin is an ancestor of the upstream pin"
    if _is_ancestor(vllm_repo, main_pin, baseline_pin):
        return "behind", "the upstream pin is an ancestor of the baseline pin"
    return "inconclusive", "the pins are not comparable on vLLM main"


def _repo_slug(ascend_path: Path) -> str:
    """owner/name of the repository the baseline PRs are opened against."""
    for name in ("UPSTREAM_REPO", "GITHUB_REPOSITORY", "MAIN2MAIN_REPO"):
        value = (os.environ.get(name) or "").strip()
        if value.count("/") == 1:
            return value
    remote = (_out(ascend_path, "config", "--get", "remote.upstream.url")
              or _out(ascend_path, "config", "--get", "remote.origin.url"))
    match = re.search(r"([\w.-]+/[\w.-]+?)(?:\.git)?/?$", remote or "")
    return match.group(1) if match else _DEFAULT_REPO


def _pr_state_for_commit(ascend_path: Path, sha: str) -> tuple[str, str]:
    """Does the baseline commit's own PR already exist, and in what state?

    Returns ``(state, detail)`` with state ``merged`` / ``closed`` /
    ``open`` / ``unknown``.  This is the decisive "is there anything left to
    replay" test: after a squash merge main holds the same content, but git
    cannot see it, so replaying the chain conflicts commit after commit
    (run 52343353979).  Any GitHub/gh failure degrades to ``unknown`` — a
    rebase must never fail because the API was unreachable.
    """
    if not sha:
        return "unknown", "no baseline sha"
    if not _env_flag("MAIN2MAIN_BASELINE_PR_STATE", "1"):
        return "unknown", "MAIN2MAIN_BASELINE_PR_STATE=0"
    slug = _repo_slug(ascend_path)
    try:
        run = subprocess.run(
            ["gh", "api", f"repos/{slug}/commits/{sha}/pulls"],
            capture_output=True, text=True, encoding="utf-8",
            errors="replace", timeout=60)
    except (OSError, subprocess.SubprocessError) as exc:
        return "unknown", f"gh api unavailable: {exc}"
    if run.returncode != 0:
        return "unknown", ("gh api failed: "
                           f"{(run.stderr or run.stdout or '').strip()[-200:]}")
    try:
        prs = json.loads(run.stdout or "[]")
    except json.JSONDecodeError:
        return "unknown", "gh api returned non-JSON"
    if not isinstance(prs, list) or not prs:
        return "unknown", f"no PR found for {sha[:12]}"
    exact = [p for p in prs
             if ((p.get("head") or {}).get("sha") or "") == sha]
    pr = (exact or prs)[0]
    number = pr.get("number")
    state = (pr.get("state") or "").lower()
    if pr.get("merged_at") or state == "merged":
        return "merged", f"#{number} merged at {pr.get('merged_at') or '-'}"
    if state == "closed":
        return "closed", f"#{number} closed without merge"
    if state == "open":
        return "open", f"#{number} still open"
    return "unknown", f"#{number} state={state or '-'}"


def _resolve_vllm_path(ascend_path: Path, vllm_path: str | Path | None,
                       workspace_dir: str | Path | None) -> Path | None:
    """Locate the vLLM checkout used for the baseline/main pin comparison.

    The workflow's ``Create working branch`` pre-step calls
    ``rebase_baseline(workspace, upstream_sha=...)`` and never passes the
    vLLM checkout, so the pin comparison was skipped there and the run
    replayed a baseline whose pin main had already caught up with — the same
    decision the flow takes 40 minutes later (run 365/366 both logged
    ``identical pins — starting from upstream main`` *after* a replay that
    had already resolved conflicts).  ``pr_maintenance`` passes
    *workspace_dir* to keep its artifacts next to the PR tree and must never
    be reset, so auto-detection is limited to callers that pass neither
    (the daily pre-step).
    """
    if vllm_path:
        return Path(vllm_path)
    if workspace_dir is not None:
        return None
    gha_workspace = (os.environ.get("GITHUB_WORKSPACE") or "").strip()
    candidates = [
        (os.environ.get("MAIN2MAIN_VLLM_PATH") or "").strip(),
        str(ascend_path / "vllm-upstream"),
        str(ascend_path.parent / "vllm-upstream"),
    ]
    if gha_workspace:
        candidates.append(str(Path(gha_workspace) / "vllm-upstream"))
    for candidate in candidates:
        if candidate and (Path(candidate) / ".git").exists():
            return Path(candidate)
    return None


def _squash_for_single_replay(repo: Path, upstream: str, head: str) -> int:
    """Collapse ``upstream..head`` into one commit so each file conflicts once.

    A baseline that went through N review-feedback / CI-fix rounds carries N
    commits editing the same handful of files; replaying them one by one
    spends one adapter round per conflicting commit, and the round budget
    (``MAIN2MAIN_BASELINE_REBASE_ROUNDS``, default 3) is consumed by the same
    files (run 52343353979: commits 2/3/4 of 5).  Only the final tree matters
    here, so the range is collapsed onto its merge base before the replay:
    one conflicting commit, one resolution round.  A chain whose commits touch
    disjoint files is left alone — it already spends at most one round per
    file.  Returns the number of commits collapsed (0 when nothing was done).
    """
    if not _env_flag("MAIN2MAIN_BASELINE_SQUASH", "1"):
        return 0
    try:
        count = int(_out(repo, "rev-list", "--count",
                         f"{upstream}..{head}") or 0)
    except ValueError:
        return 0
    if count <= 1:
        return 0
    # Only collapse when the commits overlap: disjoint commits (x.py then
    # y.py) each conflict at most once already, and squashing them would
    # merge independent adaptations into one round (regression covered by
    # test_two_conflicting_baseline_commits_take_one_round_each).
    touched: dict[str, int] = {}
    for line in _out(repo, "log", "--format=", "--name-only",
                     f"{upstream}..{head}").splitlines():
        rel = line.strip()
        if rel:
            touched[rel] = touched.get(rel, 0) + 1
    if not any(hits > 1 for hits in touched.values()):
        return 0
    merge_base = _out(repo, "merge-base", head, upstream)
    tree = _out(repo, "rev-parse", f"{head}^{{tree}}")
    if not merge_base or not tree:
        return 0
    name = (os.environ.get("MAIN2MAIN_GIT_NAME")
            or _out(repo, "config", "--get", "user.name") or "main2main-bot")
    email = (os.environ.get("MAIN2MAIN_GIT_EMAIL")
             or _out(repo, "config", "--get", "user.email")
             or "main2main@localhost")
    message = (
        f"main2main: squash {count} baseline commit(s) before replay\n\n"
        f"The baseline carried {count} commits from sync / review-feedback / "
        f"CI-fix rounds that edit the same files.  Replaying them one by one "
        f"burns one adapter round per commit on the same conflicts; the tree "
        f"is replayed as one commit instead.\n")
    run = subprocess.run(
        ["git", "-c", f"user.name={name}", "-c", f"user.email={email}",
         "commit-tree", tree, "-p", merge_base, "-F", "-"],
        cwd=str(repo), input=message, capture_output=True, text=True,
        encoding="utf-8", errors="replace", timeout=120)
    if run.returncode != 0:
        ts_print("[baseline-rebase] squash skipped (commit-tree failed): "
                 + (run.stderr or "").strip()[-300:])
        return 0
    squashed = (run.stdout or "").strip()
    if not squashed:
        return 0
    if _git(repo, "reset", "--hard", squashed).returncode != 0:
        return 0
    ts_print(f"[baseline-rebase] squashed {count} baseline commit(s) into one "
             f"replay commit {squashed[:12]} (each file conflicts once)")
    return count


def _rebase_in_progress(repo: Path) -> bool:
    for name in ("rebase-merge", "rebase-apply"):
        path = _out(repo, "rev-parse", "--git-path", name)
        if path:
            p = Path(path)
            if not p.is_absolute():
                p = repo / p
            if p.exists():
                return True
    return False


def _unmerged(repo: Path) -> list[str]:
    return _out(repo, "diff", "--name-only", "--diff-filter=U").splitlines()


def _markers_present(text: str) -> bool:
    return bool(_CONFLICT_MARKER_RE.search(text))


def _guard_conflict_edits(repo: Path, conflicts: list[str]) -> list[str]:
    """Deterministic checks on the adapter's resolution of *conflicts*."""
    problems: list[str] = []
    for rel in conflicts:
        path = repo / rel
        if not path.exists():
            problems.append(f"{rel}: the adapter deleted the conflicted file")
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            problems.append(f"{rel}: unreadable ({exc})")
            continue
        if _markers_present(text):
            problems.append(f"{rel}: conflict markers still present")
        if rel.endswith((".py", ".pyi")):
            try:
                ast.parse(text)
            except SyntaxError as exc:
                problems.append(
                    f"{rel}: syntax error after resolution (line {exc.lineno}: "
                    f"{exc.msg})")
    return problems


def _changed_outside_conflicts(repo: Path, conflicts: list[str]) -> list[str]:
    """Paths the adapter touched that were not conflicted.

    Resolution must stay confined to the conflicted files: an edit elsewhere
    would silently enter the rebased sync commit without any conflict context
    or review.
    """
    allowed = set(conflicts)
    tracked = _out(repo, "diff", "--name-only").splitlines()
    return [p for p in dict.fromkeys(tracked) if p not in allowed]


def _github_surface_violations(repo: Path, upstream: str) -> list[str]:
    changed = _out(repo, "diff", "--name-only", upstream, "HEAD", "--",
                   ".github").splitlines()
    return [p for p in changed if p not in _ALLOWED_GITHUB_FILES]


def _stray_markers(repo: Path, upstream: str) -> list[str]:
    """Conflicted-looking text left anywhere the rebase touched.

    Scoped to the rebase diff (upstream..HEAD): a whole-tree grep would also
    read test fixtures and golden files that legitimately contain marker
    text, and would abort a valid rebase.
    """
    hits: list[str] = []
    for rel in _out(repo, "diff", "--name-only", upstream, "HEAD").splitlines():
        path = repo / rel
        if not path.is_file():
            continue
        try:
            text = path.read_text(encoding="utf-8", errors="replace")
        except OSError:
            continue
        if _markers_present(text):
            hits.append(rel)
    return hits[:20]


def _untracked(repo: Path) -> set[str]:
    return set(_out(repo, "ls-files", "--others", "--exclude-standard")
               .splitlines())


def _resolve_pin_conflicts(repo: Path, conflicts: list[str],
                           baseline_sha: str) -> list[str]:
    """Resolve `.github` pin conflicts to the baseline value, deterministically.

    The pins must keep the baseline's values no matter what the adapter does,
    so they are never delegated: a conflicted pin file is rewritten from the
    baseline commit and staged here.  Returns the files that were fixed.
    """
    fixed: list[str] = []
    for rel in list(conflicts):
        if rel not in PIN_FILES:
            continue
        text = _out(repo, "show", f"{baseline_sha}:{rel}")
        if not text:
            continue
        path = repo / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text if text.endswith("\n") else text + "\n",
                        encoding="utf-8")
        _git(repo, "add", "--", rel)
        fixed.append(rel)
    if fixed:
        ts_print("[baseline-rebase] pin conflict(s) resolved to the baseline "
                 f"value: {', '.join(fixed)}")
    return fixed


def _write(path: Path, text: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text if text.endswith("\n") else text + "\n",
                    encoding="utf-8")
    return str(path)


def _default_adapter_call(inputs: dict[str, Any]) -> Any:
    from main2main_flow.scripts.agent.opencode_adapter import (
        run_opencode_adapter,
    )
    # Fresh session every round: the next round's conflicts are a different
    # file set, and the gate's fix rounds showed a poisoned long session is
    # never worth reusing (run 47376794639's 24 identical 400s).
    return run_opencode_adapter(inputs, session_id="")


def _adapter_inputs(repo: Path, round_dir: Path, conflicts: list[str],
                    baseline_sha: str, upstream_sha: str, merge_base: str,
                    baseline_pin: str, baseline_tag: str, round_no: int,
                    max_rounds: int, guard_problems: list[str]) -> dict:
    conflict_patch = _write(
        round_dir / BASELINE_REBASE_CONFLICT_PATCH, _out(repo, "diff"))
    baseline_patch = _write(
        round_dir / BASELINE_REBASE_BASELINE_PATCH,
        _out(repo, "diff", merge_base, baseline_sha, "--", *conflicts))
    upstream_patch = _write(
        round_dir / BASELINE_REBASE_UPSTREAM_PATCH,
        _out(repo, "diff", merge_base, upstream_sha, "--", *conflicts))
    commits = _write(
        round_dir / BASELINE_REBASE_UPSTREAM_COMMITS,
        _out(repo, "log", "--oneline", "--no-decorate",
             f"{merge_base}..{upstream_sha}"))
    guard_file = ""
    if guard_problems:
        guard_file = _write(round_dir / BASELINE_REBASE_GUARD_FILE,
                            "\n".join(guard_problems))
    error_logs = [conflict_patch, baseline_patch, upstream_patch, commits]
    if guard_file:
        error_logs.append(guard_file)
    error_logs.extend(str(repo / rel) for rel in conflicts)
    return {
        "role": "adapter-rebase",
        "mode": "rebase",
        "step_id": f"baseline-rebase-round-{round_no}",
        "step_dir": str(round_dir),
        "ascend_path": str(repo),
        "repo_path": str(repo),
        "conflict_files": "\n".join(conflicts),
        "conflict_patch": conflict_patch,
        "baseline_patch": baseline_patch,
        "upstream_patch": upstream_patch,
        "upstream_commits": commits,
        "baseline_sha": baseline_sha,
        "upstream_sha": upstream_sha,
        "pin_expected": json.dumps(
            {"vllm-main-verified": baseline_pin,
             "vllm-release-tag": baseline_tag}, ensure_ascii=False),
        "round": str(round_no),
        "max_rounds": str(max_rounds),
        "artifacts_dir": str(round_dir),
        "notes_file": str(round_dir / BASELINE_REBASE_NOTES_FILE),
        "error_logs": json.dumps(error_logs, ensure_ascii=False),
    }


def rebase_baseline(
    ascend_path: str | Path,
    *,
    upstream_sha: str = "",
    vllm_path: str | Path | None = None,
    adapter_call: Callable[[dict[str, Any]], Any] | None = None,
    workspace_dir: str | Path | None = None,
    max_rounds: int | None = None,
    strict: bool | None = None,
    allow_ai: bool | None = None,
    max_minutes: int | None = None,
    squash: bool | None = None,
) -> RebaseResult:
    """Rebase the checked-out baseline onto *upstream_sha*.

    The working tree must already be checked out at the baseline commit (the
    workflow's ``Create working branch`` does ``git checkout -B`` at the
    baseline SHA).  On success HEAD is a rebased baseline commit; on failure
    the rebase is aborted and, unless strict, the branch is reset to
    ``upstream_sha`` so the run continues in fresh mode.

    When *vllm_path* is given (the daily flow), the two vLLM pins are compared
    first: an upstream pin at or ahead of the baseline's makes the incremental
    state unusable (nothing left to replay), so the branch is reset to
    ``upstream_sha`` and ``mode=main_ahead`` marks the fresh outcome.  A
    baseline pin NEWER than upstream main's (a main2main PR still unmerged —
    the normal daily state) or an inconclusive comparison (pin commit missing
    from the vLLM checkout, empty pin) keeps the replay and records why; the
    replay's guards force both pin files to the baseline's values, so the
    newer pin survives.  Callers that must never be reset
    (``pr_maintenance``) simply omit *vllm_path*.
    """
    repo = Path(ascend_path)
    result = RebaseResult(
        strict=_env_flag("MAIN2MAIN_BASELINE_STRICT", "1") if strict is None
        else strict)
    strict = result.strict
    allow_ai = (_env_flag("MAIN2MAIN_BASELINE_REBASE_AI", "1")
                if allow_ai is None else allow_ai)
    max_rounds = (_env_int("MAIN2MAIN_BASELINE_REBASE_ROUNDS", 3)
                  if max_rounds is None else max_rounds)
    max_minutes = (_env_int("MAIN2MAIN_BASELINE_REBASE_MAX_MIN", 45)
                   if max_minutes is None else max_minutes)
    deadline = time.monotonic() + max_minutes * 60
    base_dir = Path(workspace_dir or WORKSPACE_DIR) / BASELINE_REBASE_DIR
    base_dir.mkdir(parents=True, exist_ok=True)
    result.artifacts_dir = str(base_dir)

    def finish() -> RebaseResult:
        result.resolved_pin, result.resolved_tag = _read_pin(repo)
        ts_print(f"[baseline-rebase] summary: mode={result.mode} "
                 f"ok={result.ok} fresh={result.use_fresh} "
                 f"rounds={result.rounds} pr_state={result.pr_state or '-'} "
                 f"pin_compare={'yes' if result.vllm_path else 'no'} "
                 f"squashed={result.squashed_commits}")
        (base_dir / BASELINE_REBASE_RESULT_FILE).write_text(
            json.dumps(result.to_dict(), indent=2, ensure_ascii=False) + "\n",
            encoding="utf-8")
        return result

    def abort(fresh: bool) -> RebaseResult:
        # A guard failure can happen AFTER the rebase finished (the tree is
        # at the rebased commit, no rebase state left to abort).  In that case
        # put the branch back on the baseline commit first, so the caller
        # never keeps a tree the guards rejected.
        if _rebase_in_progress(repo):
            _git(repo, "rebase", "--abort")
        elif result.baseline_sha and _out(repo, "rev-parse", "HEAD") \
                != result.baseline_sha:
            _git(repo, "reset", "--hard", result.baseline_sha)
        if fresh:
            _git(repo, "reset", "--hard", upstream)
            # The run may continue in fresh mode; mode/detail still record why
            # the baseline was dropped, and _run_baseline_rebase logs it.
            result.use_fresh = True
            result.ok = True
        return finish()

    if not (repo / ".git").exists():
        result.mode, result.ok = "error", False
        result.detail = f"{repo} is not a git checkout"
        return finish()

    upstream = upstream_sha or _out(
        repo, "rev-parse", "--verify", "refs/remotes/upstream/main")
    if not upstream:
        result.mode, result.ok = "error", False
        result.detail = "no upstream SHA (pass MAIN2MAIN_BASELINE_REBASE_SHA)"
        return finish()

    head = _out(repo, "rev-parse", "HEAD")
    result.baseline_sha, result.upstream_sha = head, upstream
    result.baseline_pin, result.baseline_tag = _read_pin(repo)
    main_pin, _ = _read_pin(repo, upstream)

    # 1. Did the baseline's own PR already land?  Decisive and cheap: no pin
    # inference, no conflict resolution.  A merged PR means main carries the
    # squashed equivalent, so a replay can only re-open the same files (run
    # 52343353979 died that way before the flow even started).
    pr_state, pr_detail = _pr_state_for_commit(repo, head)
    result.pr_state, result.pr_detail = pr_state, pr_detail
    if pr_state == "merged":
        result.mode, result.use_fresh = "pr_merged", True
        result.detail = (
            f"baseline {head[:12]} belongs to {pr_detail}; upstream already "
            f"carries the squashed equivalent — starting from upstream main")
        ts_print("[baseline-rebase] " + result.detail
                 + " — continuing in fresh mode")
        return abort(fresh=True)
    if pr_state == "closed":
        ts_print(f"[baseline-rebase] WARNING: baseline {head[:12]} is "
                 f"{pr_detail}; replaying it re-proposes a PR the "
                 f"maintainers closed (set "
                 f"MAIN2MAIN_BASELINE_CLOSED_PR_RESET=1 to start from main "
                 f"instead)")
        if _env_flag("MAIN2MAIN_BASELINE_CLOSED_PR_RESET", "0"):
            result.mode, result.use_fresh = "pr_closed", True
            result.detail = (f"baseline {head[:12]} belongs to {pr_detail} — "
                             f"starting from upstream main")
            ts_print("[baseline-rebase] " + result.detail
                     + " — continuing in fresh mode")
            return abort(fresh=True)
    else:
        ts_print(f"[baseline-rebase] baseline PR state: {pr_detail}")

    # 2. Pin comparison.  The pre-step never passes the vLLM checkout, so
    # detect it there (callers that pass workspace_dir are excluded).
    vllm_repo = _resolve_vllm_path(repo, vllm_path, workspace_dir)
    result.vllm_path = str(vllm_repo) if vllm_repo else ""
    # Upstream main already pins a vLLM commit at or ahead of the baseline's:
    # the incremental state adds nothing and replaying it re-opens a range main
    # already covers.  Start from main instead (user decision 2026-12-11).
    # This comparison MUST run before the ancestry noop check: identical pins
    # always start from upstream main, even when the baseline already sits on
    # main (run #348: the PR watcher had rebased the baseline onto current
    # main, so the noop shortcut masked main_ahead and the run inherited the
    # stacked duplicate adaptation layer instead of starting from main --
    # user decision 2026-12-15).
    if vllm_repo and _env_flag("MAIN2MAIN_BASELINE_MAIN_AHEAD", "1"):
        status, why = _pins_at_or_ahead(
            vllm_repo, result.baseline_pin, main_pin)
        if status == "ahead":
            result.mode, result.use_fresh = "main_ahead", True
            result.detail = (
                f"upstream pin {main_pin[:12]} is at or ahead of the baseline "
                f"pin {result.baseline_pin[:12]} ({why}) — starting from "
                f"upstream main")
            ts_print("[baseline-rebase] " + result.detail
                     + " — continuing in fresh mode")
            return abort(fresh=True)
        if status == "behind":
            # A main2main PR is still unmerged: the baseline pin leads
            # main's by design.  Replay and keep the pin — a fresh reset
            # here would re-open the range the pending PR already covers
            # (run #342 / PR 25740 is the healthy shape, run #323 the
            # reset's).
            result.detail = (
                f"upstream pin {main_pin[:12]} is behind the baseline pin "
                f"{result.baseline_pin[:12]} (a main2main PR is still "
                f"unmerged) — replaying the baseline to keep the newer pin")
        else:
            result.detail = ("main/baseline pin comparison inconclusive "
                             f"({why}) — replaying the baseline")
        ts_print("[baseline-rebase] " + result.detail)

    # Only reachable when the pin comparison did not already decide: main's
    # pin is behind the baseline's (pending-PR state) or the comparison is
    # unavailable/inconclusive.
    if head == upstream or _is_ancestor(repo, upstream, head):
        result.mode = "noop"
        ts_print("[baseline-rebase] baseline is already based on "
                 f"{upstream[:12]} — nothing to replay")
        return finish()

    # NOTE: there is deliberately no ``baseline_ahead`` branch here.  A
    # baseline pin NEWER than upstream main's is the normal daily state
    # while the last main2main PR is unmerged, so the baseline replays and
    # keeps its pin.  The former branch (2026-12) was removed: it queried
    # the ASCEND repo for two vLLM SHAs (never resolvable objects there),
    # so it could not fire in CI, and had it fired it would have fresh-reset
    # on every pending-PR run — the run #323 shape, systematic.
    merge_base = _out(repo, "merge-base", head, upstream)
    # Collapse review-feedback / CI-fix chains before the replay: one adapter
    # round per *file* instead of one per commit (run 52343353979 spent all
    # three rounds on commits 2/3/4 of the same three files).
    if squash is not False:
        result.squashed_commits = _squash_for_single_replay(repo, upstream,
                                                           head)
    ts_print(f"[baseline-rebase] replaying baseline {head[:12]} onto "
             f"upstream {upstream[:12]}"
             + (f" (as {result.squashed_commits} squashed commit(s))"
                if result.squashed_commits else ""))
    rb = _git(repo, "rebase", "--empty=drop", upstream)
    if rb.returncode == 0:
        return _finalise(repo, result, upstream, main_pin, finish, abort)

    if not _rebase_in_progress(repo):
        result.mode, result.ok = "error", False
        result.detail = (rb.stderr or rb.stdout or "git rebase failed").strip()
        ts_print(f"[baseline-rebase] rebase failed before any conflict: "
                 f"{result.detail[-500:]}")
        return finish()

    guard_problems: list[str] = []
    for round_no in range(1, max_rounds + 1):
        result.rounds = round_no
        if time.monotonic() > deadline:
            result.mode, result.ok = "timeout", False
            result.detail = f"adapter budget {max_minutes}min exhausted"
            ts_print(f"[baseline-rebase] {result.detail}")
            return abort(fresh=not strict)
        conflicts = _unmerged(repo)
        if conflicts:
            resolved = _resolve_pin_conflicts(repo, conflicts,
                                              result.baseline_sha)
            if resolved:
                conflicts = [c for c in conflicts if c not in resolved]
        if not conflicts:
            # Conflict-free stop (e.g. an empty commit the drop policy did not
            # cover): just continue without an adapter round.
            if _continue(repo):
                return _finalise(repo, result, upstream, main_pin, finish,
                                 abort)
            if _rebase_in_progress(repo):
                # A later commit of the baseline conflicted: handle it in the
                # next round instead of calling this a failure.
                continue
            result.mode, result.ok = "error", False
            result.detail = ("git rebase --continue failed without any "
                             "conflicted file")
            return abort(fresh=not strict)
        result.conflict_files = conflicts
        ts_print(f"[baseline-rebase] round {round_no}/{max_rounds}: "
                 f"{len(conflicts)} conflicted file(s): "
                 f"{', '.join(conflicts)}")
        if not allow_ai:
            result.mode, result.ok = "exhausted", False
            result.detail = "conflicts present and MAIN2MAIN_BASELINE_REBASE_AI=0"
            return abort(fresh=not strict)
        if adapter_call is None and not _adapter_available():
            result.mode, result.ok = "adapter_unavailable", False
            result.detail = "opencode adapter is not importable"
            return abort(fresh=not strict)

        round_dir = base_dir / f"round-{round_no}"
        round_dir.mkdir(parents=True, exist_ok=True)
        (round_dir / BASELINE_REBASE_CONFLICT_FILE).write_text(
            "\n".join(conflicts) + "\n", encoding="utf-8")
        inputs = _adapter_inputs(
            repo, round_dir, conflicts, head, upstream, merge_base,
            result.baseline_pin, result.baseline_tag, round_no, max_rounds,
            guard_problems)
        call = adapter_call or _default_adapter_call
        result.adapter_calls += 1
        untracked_before = _untracked(repo)
        adapt = call(inputs)
        fatal = getattr(adapt, "fatal_reason", "") or ""
        if fatal:
            result.mode, result.ok = "adapter_unavailable", False
            result.detail = fatal
            ts_print(f"[baseline-rebase] adapter unavailable ({fatal}) — "
                     "aborting instead of burning the remaining rounds")
            return abort(fresh=not strict)

        guard_problems = _guard_conflict_edits(repo, conflicts)
        guard_problems += [
            f"{p}: edited but not conflicted — resolution must stay within "
            f"the conflicted files" for p in _changed_outside_conflicts(
                repo, conflicts)
        ]
        # A stray new file is not staged by the `git add -- <conflicts>`
        # below, but it would be picked up by the next step's `git add -A`.
        guard_problems += [
            f"{p}: new file created by the adapter (a rebase resolution "
            f"edits conflicted files only)" for p in
            sorted(_untracked(repo) - untracked_before)]
        if guard_problems:
            result.detail = "; ".join(guard_problems)
            ts_print(f"[baseline-rebase] round {round_no} rejected: "
                     f"{result.detail}")
            if round_no == max_rounds:
                result.mode, result.ok = "guard_failed", False
                return abort(fresh=not strict)
            continue

        _git(repo, "add", "--", *conflicts)
        if _continue(repo):
            return _finalise(repo, result, upstream, main_pin, finish, abort)
        if not _rebase_in_progress(repo):
            result.mode, result.ok = "error", False
            result.detail = "git rebase --continue failed (no rebase state left)"
            return abort(fresh=not strict)

    result.mode, result.ok = "exhausted", False
    result.detail = result.detail or (
        f"conflicts unresolved after {max_rounds} round(s)")
    ts_print(f"[baseline-rebase] {result.detail} — aborting the rebase"
             + ("" if strict else "; continuing in fresh mode"))
    return abort(fresh=not strict)


def _continue(repo: Path) -> bool:
    r = _git(repo, "-c", "core.editor=true", "rebase", "--continue")
    if r.returncode == 0:
        return True
    stderr = (r.stderr or r.stdout or "").strip()
    if stderr:
        ts_print("[baseline-rebase] rebase --continue: "
                 + stderr[-800:])
    return False


def _adapter_available() -> bool:
    try:
        from main2main_flow.scripts.agent import opencode_adapter  # noqa: F401
        return True
    except (SystemExit, ImportError, OSError):
        return False


def _finalise(repo: Path, result: RebaseResult, upstream: str,
              main_pin: str, finish: Callable[[], RebaseResult],
              abort: Callable[[bool], RebaseResult]) -> RebaseResult:
    """Verify the rebased tree, then accept it or abort deterministically."""
    head = _out(repo, "rev-parse", "HEAD")
    if head == upstream:
        # Every baseline change is already upstream: fresh planning is the
        # only meaningful mode left, but it is not a failure.
        result.mode, result.use_fresh = "fully_upstreamed", True
        result.detail = ("the rebase dropped every baseline commit — the "
                         "adaptation is already upstream")
        ts_print("[baseline-rebase] " + result.detail)
        return finish()

    result.resolved_pin, result.resolved_tag = _read_pin(repo)
    problems: list[str] = []
    if result.baseline_pin and result.resolved_pin != result.baseline_pin:
        problems.append(
            f"vllm-main-verified.commit changed from baseline "
            f"{result.baseline_pin[:12]} to {result.resolved_pin[:12]} "
            f"(upstream {main_pin[:12]}) — the rebase lost the baseline pin")
    if result.baseline_tag and result.resolved_tag != result.baseline_tag:
        problems.append(
            f"vllm-release-tag.commit changed from baseline "
            f"{result.baseline_tag} to {result.resolved_tag}")
    problems += [
        f".github/{p}: CI/config change resurrected by the rebase"
        for p in _github_surface_violations(repo, upstream)]
    problems += [f"stray conflict marker: {m}"
                 for m in _stray_markers(repo, upstream)]
    if not _is_ancestor(repo, upstream, head):
        problems.append(f"upstream {upstream[:12]} is not an ancestor of HEAD")

    if problems:
        result.mode, result.ok = "guard_failed", False
        result.detail = "; ".join(problems)
        ts_print("[baseline-rebase] GUARD FAILED: " + result.detail)
        return abort(fresh=not result.strict)

    result.mode = "clean" if result.adapter_calls == 0 else "adapter"
    result.ok = True
    ts_print(f"[baseline-rebase] baseline rebased onto {upstream[:12]} "
             f"({result.mode}, pin {result.resolved_pin[:12]}, "
             f"{len(result.conflict_files)} conflicted file(s), "
             f"{result.adapter_calls} adapter round(s))")
    return finish()
