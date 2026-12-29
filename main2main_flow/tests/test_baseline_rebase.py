"""Baseline rebase tests: deterministic fast path, adapter rounds, guards.

Run #323 is the regression these protect: a conflicting baseline rebase was
aborted silently inside ``schedule_main2main.yaml`` and the run fell back to
main's older pin (11-day range, 21 steps, 5h28m).  The flow now rebases and
only accepts a result that passes the deterministic guards below.
"""

from __future__ import annotations

import re
import subprocess
from pathlib import Path
from types import SimpleNamespace

from main2main_flow.scripts.utils import baseline_rebase as br

PIN = ".github/vllm-main-verified.commit"
TAG = ".github/vllm-release-tag.commit"
PIN_A = "a" * 40
PIN_B = "b" * 40
PIN_C = "c" * 40


def _git(repo: Path, *args: str) -> str:
    r = subprocess.run(["git", *args], cwd=str(repo), capture_output=True,
                       text=True)
    if r.returncode != 0:
        raise AssertionError(f"git {' '.join(args)} failed: {r.stderr}")
    return r.stdout.strip()


def _write(repo: Path, rel: str, text: str) -> None:
    path = repo / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _commit(repo: Path, msg: str) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-m", msg)
    return _git(repo, "rev-parse", "HEAD")


def _make_repo(tmp_path: Path, files: dict[str, str],
               pin: str = PIN_A) -> Path:
    repo = tmp_path / "ascend"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "tester")
    _git(repo, "config", "core.autocrlf", "false")
    _write(repo, PIN, pin + "\n")
    _write(repo, TAG, "v0.28.0\n")
    for rel, text in files.items():
        _write(repo, rel, text)
    _commit(repo, "base")
    _git(repo, "branch", "baseline")
    return repo


def _advance(repo: Path, files: dict[str, str], msg: str) -> str:
    for rel, text in files.items():
        _write(repo, rel, text)
    return _commit(repo, msg)


def _diverged(tmp_path: Path, files: dict[str, str],
              baseline_files: dict[str, str],
              main_files: dict[str, str],
              pin: str = PIN_A) -> tuple[Path, str]:
    """Base commit, then one commit on ``baseline`` and one on ``main``."""
    repo = _make_repo(tmp_path, files, pin=pin)
    _git(repo, "checkout", "baseline")
    _advance(repo, baseline_files, "baseline adaptation")
    _git(repo, "checkout", "main")
    main_sha = _advance(repo, main_files, "main work")
    _git(repo, "checkout", "baseline")
    return repo, main_sha


def _adapter(writes: dict[str, str | None], fatal: str = ""):
    def call(inputs):
        repo = Path(inputs["repo_path"])
        for rel, text in writes.items():
            path = repo / rel
            if text is None:
                path.unlink(missing_ok=True)
            else:
                path.write_text(text, encoding="utf-8", newline="\n")
        return SimpleNamespace(modified_files=list(writes), fatal_reason=fatal,
                               step_summary="", session_id="")
    return call


def _run(repo: Path, upstream: str, tmp_path: Path, **kwargs) -> br.RebaseResult:
    kwargs.setdefault("strict", True)
    kwargs.setdefault("max_rounds", 1)
    kwargs.setdefault("allow_ai", True)
    return br.rebase_baseline(repo, upstream_sha=upstream,
                              workspace_dir=tmp_path / "ws", **kwargs)


def test_clean_rebase_does_not_call_adapter(tmp_path):
    repo, main_sha = _diverged(
        tmp_path, {"x.py": "VALUE = 1\n"},
        {"x.py": "VALUE = 2\n"}, {"other.py": "OTHER = 2\n"})

    def boom(_inputs):
        raise AssertionError("adapter must not run for a clean rebase")

    result = _run(repo, main_sha, tmp_path, adapter_call=boom)

    assert result.ok and result.mode == "clean"
    assert result.adapter_calls == 0
    assert result.resolved_pin == PIN_A
    assert _git(repo, "rev-parse", "HEAD") != main_sha
    assert (repo / "other.py").exists()


def test_conflict_resolved_by_adapter_keeps_baseline_pin(tmp_path):
    repo, main_sha = _diverged(
        tmp_path, {"x.py": "VALUE = 1\n"},
        {"x.py": "VALUE = 2\n"}, {"x.py": "VALUE = 3\n"})

    result = _run(repo, main_sha, tmp_path, adapter_call=_adapter({
        "x.py": "VALUE = 3\nBASELINE_GUARD = True\n"}))

    assert result.ok, result.detail
    assert result.mode == "adapter"
    assert result.adapter_calls == 1
    assert result.conflict_files == ["x.py"]
    assert result.resolved_pin == PIN_A
    assert (repo / PIN).read_text(encoding="utf-8").strip() == PIN_A
    assert "BASELINE_GUARD" in (repo / "x.py").read_text(encoding="utf-8")
    assert not br._rebase_in_progress(repo)


def test_pin_conflict_is_resolved_to_baseline_value_without_adapter(tmp_path):
    repo, main_sha = _diverged(
        tmp_path, {"x.py": "VALUE = 1\n"},
        {PIN: PIN_B + "\n", "x.py": "VALUE = 2\n"},
        {PIN: PIN_C + "\n", "x.py": "VALUE = 3\n"})
    seen: list[str] = []

    def adapter(inputs):
        seen.append(inputs["conflict_files"])
        (Path(inputs["repo_path"]) / "x.py").write_text(
            "VALUE = 3\n", encoding="utf-8", newline="\n")
        return SimpleNamespace(modified_files=["x.py"], fatal_reason="",
                               step_summary="", session_id="")

    result = _run(repo, main_sha, tmp_path, adapter_call=adapter)

    assert result.ok, result.detail
    # The pin is never delegated to the adapter: it is resolved from the
    # baseline commit before the round starts.
    assert PIN not in seen[0]
    assert result.resolved_pin == PIN_B
    assert (repo / PIN).read_text(encoding="utf-8").strip() == PIN_B


def test_pin_rewritten_by_adapter_is_rejected(tmp_path):
    repo, main_sha = _diverged(
        tmp_path, {"x.py": "VALUE = 1\n"},
        {PIN: PIN_B + "\n", "x.py": "VALUE = 2\n"},
        {PIN: PIN_C + "\n", "x.py": "VALUE = 3\n"})

    result = _run(repo, main_sha, tmp_path, adapter_call=_adapter({
        PIN: PIN_C + "\n", "x.py": "VALUE = 3\n"}))

    assert not result.ok
    assert result.mode == "guard_failed"
    assert "edited but not conflicted" in result.detail


def test_ci_config_change_resurrected_by_rebase_is_rejected(tmp_path):
    repo, main_sha = _diverged(
        tmp_path,
        {"x.py": "VALUE = 1\n", ".github/workflows/ci.yaml": "on: push\n"},
        {".github/workflows/ci.yaml": "on: pull_request\n"},
        {".github/workflows/ci.yaml": "on: workflow_dispatch\n"})

    result = _run(repo, main_sha, tmp_path, adapter_call=_adapter({
        ".github/workflows/ci.yaml": "on: pull_request\n"}))

    assert not result.ok
    assert result.mode == "guard_failed"
    assert ".github/workflows/ci.yaml" in result.detail


def test_adapter_deleting_a_conflicted_file_is_rejected(tmp_path):
    repo, main_sha = _diverged(
        tmp_path, {"x.py": "VALUE = 1\n"},
        {"x.py": "VALUE = 2\n"}, {"x.py": "VALUE = 3\n"})
    baseline_sha = _git(repo, "rev-parse", "HEAD")

    result = _run(repo, main_sha, tmp_path,
                  adapter_call=_adapter({"x.py": None}))

    assert not result.ok
    assert result.mode == "guard_failed"
    assert "deleted" in result.detail
    assert _git(repo, "rev-parse", "HEAD") == baseline_sha


def test_markers_surviving_one_round_are_retried(tmp_path):
    repo, main_sha = _diverged(
        tmp_path, {"x.py": "VALUE = 1\n"},
        {"x.py": "VALUE = 2\n"}, {"x.py": "VALUE = 3\n"})
    calls: list[int] = []

    def adapter(inputs):
        calls.append(1)
        target = Path(inputs["repo_path"]) / "x.py"
        if len(calls) == 1:
            target.write_text(
                "VALUE = 1\n<<<<<<< .our\nVALUE = 2\n=======\nVALUE = 3\n"
                ">>>>>>> .their\n", encoding="utf-8", newline="\n")
        else:
            target.write_text("VALUE = 3\n", encoding="utf-8", newline="\n")
        return SimpleNamespace(modified_files=["x.py"], fatal_reason="",
                               step_summary="", session_id="")

    result = _run(repo, main_sha, tmp_path, adapter_call=adapter, max_rounds=2)

    assert result.ok, result.detail
    assert len(calls) == 2
    assert result.adapter_calls == 2


def test_two_conflicting_baseline_commits_take_one_round_each(tmp_path):
    repo, main_sha = _diverged(
        tmp_path, {"x.py": "VALUE = 1\n", "y.py": "OTHER = 1\n"},
        {"x.py": "VALUE = 2\n"}, {"x.py": "VALUE = 3\n",
                                  "y.py": "OTHER = 3\n"})
    # A second baseline commit conflicts on the other rewritten file.
    _advance(repo, {"y.py": "OTHER = 2\n"}, "baseline second")

    seen: list[str] = []

    def adapter(inputs):
        repo_dir = Path(inputs["repo_path"])
        for name, value in (("x.py", "VALUE"), ("y.py", "OTHER")):
            path = repo_dir / name
            if name in inputs["conflict_files"]:
                path.write_text(f"{value} = 3\n", encoding="utf-8",
                                newline="\n")
                seen.append(name)
        return SimpleNamespace(modified_files=list(seen), fatal_reason="",
                               step_summary="", session_id="")

    result = _run(repo, main_sha, tmp_path, adapter_call=adapter, max_rounds=3)

    assert result.ok, result.detail
    assert seen == ["x.py", "y.py"], seen
    assert result.adapter_calls == 2
    assert (repo / "x.py").read_text(encoding="utf-8").strip() == "VALUE = 3"
    assert (repo / "y.py").read_text(encoding="utf-8").strip() == "OTHER = 3"


def test_new_untracked_file_by_adapter_is_rejected(tmp_path):
    repo, main_sha = _diverged(
        tmp_path, {"x.py": "VALUE = 1\n"},
        {"x.py": "VALUE = 2\n"}, {"x.py": "VALUE = 3\n"})

    def adapter(inputs):
        repo_dir = Path(inputs["repo_path"])
        (repo_dir / "x.py").write_text("VALUE = 3\n", encoding="utf-8",
                                       newline="\n")
        (repo_dir / "scratch_notes.py").write_text("X = 1\n", encoding="utf-8",
                                                   newline="\n")
        return SimpleNamespace(modified_files=["x.py", "scratch_notes.py"],
                               fatal_reason="", step_summary="",
                               session_id="")

    result = _run(repo, main_sha, tmp_path, adapter_call=adapter)

    assert not result.ok
    assert result.mode == "guard_failed"
    assert "scratch_notes.py" in result.detail


def test_fatal_adapter_aborts_without_consuming_rounds(tmp_path):
    repo, main_sha = _diverged(
        tmp_path, {"x.py": "VALUE = 1\n"},
        {"x.py": "VALUE = 2\n"}, {"x.py": "VALUE = 3\n"})

    result = _run(repo, main_sha, tmp_path,
                  adapter_call=_adapter({}, fatal="context_limit: too long"),
                  max_rounds=3)

    assert not result.ok
    assert result.mode == "adapter_unavailable"
    assert result.adapter_calls == 1
    assert "context_limit" in result.detail


def test_strict_off_falls_back_to_upstream(tmp_path):
    repo, main_sha = _diverged(
        tmp_path, {"x.py": "VALUE = 1\n"},
        {"x.py": "VALUE = 2\n"}, {"x.py": "VALUE = 3\n"})

    result = _run(repo, main_sha, tmp_path, strict=False,
                  adapter_call=_adapter({"x.py": None}))

    assert result.use_fresh, result.detail
    assert result.mode == "guard_failed"
    assert _git(repo, "rev-parse", "HEAD") == main_sha


def test_baseline_behind_upstream_is_fully_upstreamed(tmp_path):
    repo = _make_repo(tmp_path, {"x.py": "VALUE = 1\n"})
    main_sha = _advance(repo, {"other.py": "OTHER = 2\n"}, "main work")

    _git(repo, "checkout", "baseline")
    result = _run(repo, main_sha, tmp_path, strict=True)

    assert result.ok
    assert result.mode == "fully_upstreamed"
    assert result.use_fresh
    assert _git(repo, "rev-parse", "HEAD") == main_sha


def test_baseline_newer_than_main_replays_and_keeps_the_pin(tmp_path):
    repo = tmp_path / "ascend"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "tester")
    _git(repo, "config", "core.autocrlf", "false")
    _write(repo, "x.py", "VALUE = 1\n")
    c1 = _commit(repo, "c1")
    _write(repo, PIN, c1 + "\n")
    c2 = _commit(repo, "c2")
    _git(repo, "branch", "main-snapshot")
    _git(repo, "checkout", "-b", "baseline", c1)
    _write(repo, PIN, c2 + "\n")
    _write(repo, "x.py", "VALUE = 2\n")
    _commit(repo, "c3")
    _git(repo, "branch", "-f", "main", "main-snapshot")

    result = _run(repo, c2, tmp_path)

    # A baseline pin newer than main's is the pending-PR norm (run #342 /
    # PR 25740): replay the baseline, keep the newer pin, never reset onto
    # main.  The deleted baseline_ahead branch fresh-reset here.
    assert result.ok
    assert result.mode == "clean"
    assert not result.use_fresh
    assert result.resolved_pin == c2
    assert _git(repo, "rev-parse", "HEAD") != c2
    assert (repo / PIN).read_text(encoding="utf-8").strip() == c2
    assert _git(repo, "show", "HEAD:x.py").strip() == "VALUE = 2"


def _vllm_history(tmp_path: Path) -> tuple[Path, str, str, str]:
    """A vLLM checkout with three linear commits (oldest → newest)."""
    repo = tmp_path / "vllm"
    repo.mkdir()
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "t@example.com")
    _git(repo, "config", "user.name", "tester")
    _git(repo, "config", "core.autocrlf", "false")
    shas = []
    for value in ("A", "B", "C"):
        _write(repo, "vllm/model.py", f"VALUE = {value!r}\n")
        shas.append(_commit(repo, f"vllm {value}"))
    return repo, *shas


def _pin_sides(tmp_path: Path, base_pin: str, baseline_pin: str,
               upstream_pin: str) -> tuple[Path, str]:
    """Ascend repo where the baseline and main each bump the vLLM pin."""
    repo = _make_repo(tmp_path, {"x.py": "VALUE = 1\n"}, pin=base_pin)
    _git(repo, "checkout", "baseline")
    _advance(repo, {"x.py": "VALUE = 2\n", PIN: baseline_pin + "\n"},
             "baseline adaptation")
    _git(repo, "checkout", "main")
    main_sha = _advance(repo, {"other.py": "OTHER = 2\n",
                               PIN: upstream_pin + "\n"}, "main work")
    _git(repo, "checkout", "baseline")
    return repo, main_sha


def test_upstream_pin_ahead_uses_fresh_mode(tmp_path):
    vllm, pin_a, pin_b, pin_c = _vllm_history(tmp_path)
    repo, main_sha = _pin_sides(tmp_path, pin_a, pin_b, pin_c)

    def boom(_inputs):
        raise AssertionError("adapter must not run when starting from main")

    result = _run(repo, main_sha, tmp_path, vllm_path=vllm, adapter_call=boom)

    assert result.ok, result.detail
    assert result.mode == "main_ahead"
    assert result.use_fresh
    assert _git(repo, "rev-parse", "HEAD") == main_sha
    assert result.resolved_pin == pin_c
    assert not br._rebase_in_progress(repo)


def test_equal_pins_use_fresh_mode(tmp_path):
    vllm, pin_a, pin_b, _pin_c = _vllm_history(tmp_path)
    repo, main_sha = _pin_sides(tmp_path, pin_a, pin_b, pin_b)

    result = _run(repo, main_sha, tmp_path, vllm_path=vllm)

    assert result.ok, result.detail
    assert result.mode == "main_ahead"
    assert result.use_fresh
    assert _git(repo, "rev-parse", "HEAD") == main_sha
    assert result.resolved_pin == pin_b


def test_equal_pins_based_on_main_use_fresh_mode(tmp_path):
    # Run #348 shape: the PR watcher had rebased the accumulated baseline onto
    # current main, so the baseline sat ON main with the same pin.  The
    # ancestry noop check used to short-circuit main_ahead and keep the
    # stacked adaptation layer; identical pins must always start from main.
    vllm, pin_a, pin_b, _pin_c = _vllm_history(tmp_path)
    repo = _make_repo(tmp_path, {"x.py": "VALUE = 1\n"}, pin=pin_a)
    main_sha = _advance(repo, {"other.py": "OTHER = 2\n",
                               PIN: pin_b + "\n"}, "main work")
    _git(repo, "checkout", "-B", "baseline", main_sha)
    baseline_sha = _advance(repo, {"x.py": "VALUE = 9\n"},
                            "baseline adaptation on top of main")
    assert baseline_sha != main_sha

    def boom(_inputs):
        raise AssertionError("adapter must not run when starting from main")

    result = _run(repo, main_sha, tmp_path, vllm_path=vllm, adapter_call=boom)

    assert result.ok, result.detail
    assert result.mode == "main_ahead"
    assert result.use_fresh
    assert _git(repo, "rev-parse", "HEAD") == main_sha
    assert result.resolved_pin == pin_b
    assert _git(repo, "show", "HEAD:x.py").strip() == "VALUE = 1"


def test_pin_behind_on_top_of_main_stays_noop(tmp_path):
    # The pending-PR norm: the baseline pin leads main's and the baseline
    # already sits on current main.  No replay is needed — keep the baseline,
    # its pin and its adaptation commit untouched.
    vllm, pin_a, pin_b, _pin_c = _vllm_history(tmp_path)
    repo = _make_repo(tmp_path, {"x.py": "VALUE = 1\n"}, pin=pin_a)
    main_sha = _advance(repo, {"other.py": "OTHER = 2\n"}, "main work")
    _git(repo, "checkout", "-B", "baseline", main_sha)
    baseline_sha = _advance(repo, {"x.py": "VALUE = 9\n",
                                   PIN: pin_b + "\n"},
                            "baseline adaptation on top of main")

    result = _run(repo, main_sha, tmp_path, vllm_path=vllm)

    assert result.ok, result.detail
    assert result.mode == "noop"
    assert not result.use_fresh
    assert _git(repo, "rev-parse", "HEAD") == baseline_sha
    assert result.resolved_pin == pin_b
    assert "behind the baseline pin" in result.detail


def test_upstream_pin_behind_keeps_the_baseline_pin(tmp_path):
    vllm, pin_a, pin_b, pin_c = _vllm_history(tmp_path)
    repo, main_sha = _pin_sides(tmp_path, pin_a, pin_c, pin_b)

    result = _run(repo, main_sha, tmp_path, vllm_path=vllm)

    assert result.ok, result.detail
    assert result.mode == "clean"
    assert not result.use_fresh
    assert result.resolved_pin == pin_c
    assert "behind the baseline pin" in result.detail


def test_pins_unknown_to_vllm_checkout_fall_back_to_replay(tmp_path):
    vllm, _pin_a, _pin_b, _pin_c = _vllm_history(tmp_path)
    ghost_baseline = "d" * 40
    ghost_main = "e" * 40
    repo, main_sha = _pin_sides(tmp_path, "f" * 40, ghost_baseline, ghost_main)

    result = _run(repo, main_sha, tmp_path, vllm_path=vllm)

    assert result.ok, result.detail
    assert result.mode == "clean"
    assert not result.use_fresh
    assert result.resolved_pin == ghost_baseline
    assert "not in the vLLM checkout" in result.detail


def test_main_ahead_opt_out_replays_the_baseline(tmp_path, monkeypatch):
    vllm, pin_a, pin_b, pin_c = _vllm_history(tmp_path)
    repo, main_sha = _pin_sides(tmp_path, pin_a, pin_b, pin_c)
    monkeypatch.setenv("MAIN2MAIN_BASELINE_MAIN_AHEAD", "0")

    result = _run(repo, main_sha, tmp_path, vllm_path=vllm)

    assert result.ok, result.detail
    assert result.mode == "clean"
    assert not result.use_fresh
    assert _git(repo, "rev-parse", "HEAD") != main_sha
    assert result.resolved_pin == pin_b


def test_rebase_prompt_renders_for_new_role():
    from main2main_flow.scripts.agent import opencode_adapter as oa

    inputs = {
        "role": "adapter-rebase",
        "mode": "rebase",
        "step_id": "baseline-rebase-round-1",
        "step_dir": "/tmp/round-1",
        "repo_path": "/tmp/ascend",
        "ascend_path": "/tmp/ascend",
        "conflict_files": "vllm_ascend/a.py",
        "conflict_patch": "/tmp/round-1/conflict.patch",
        "baseline_patch": "/tmp/round-1/baseline-side.patch",
        "upstream_patch": "/tmp/round-1/upstream-side.patch",
        "upstream_commits": "/tmp/round-1/upstream-commits.txt",
        "baseline_sha": "1" * 40,
        "upstream_sha": "2" * 40,
        "pin_expected": '{"vllm-main-verified": "' + PIN_A + '"}',
        "round": "1",
        "max_rounds": "3",
        "artifacts_dir": "/tmp/round-1",
        "notes_file": "/tmp/round-1/rebase_notes.md",
        "error_logs": "[]",
    }
    prompt, refs = oa._build_prompt(inputs)

    assert "adapter-rebase" in prompt
    assert "vllm_ascend/a.py" in prompt
    assert refs == []
    assert re.search(r"\{(?:round|max_rounds|conflict_files|pin_expected)\}",
                     prompt) is None


# --- Run 52343353979 (2026-12-28) regressions ------------------------------
# The 01:00 run died inside ``Create working branch`` after four minutes: the
# fork's baseline still carried #28862's five commits (sync + 3 review
# feedback + 1 CI fix, all editing the same GDN files), main already held the
# squashed equivalent, and replaying them one by one burned the three-round
# budget on the same files.  The flow step itself never ran, so the run
# produced no adaptation and no PR.


def _review_chain(tmp_path: Path, rounds: int = 3) -> tuple[Path, str]:
    """Baseline with *rounds* commits editing one file, plus a main edit."""
    repo = _make_repo(tmp_path, {"gdn.py": "VALUE = 0\n"})
    _git(repo, "checkout", "baseline")
    for i in range(1, rounds + 1):
        _advance(repo, {"gdn.py": f"VALUE = {i}\n"}, f"review feedback #{i}")
    _git(repo, "checkout", "main")
    main_sha = _advance(repo, {"gdn.py": "VALUE = 100\n"}, "upstream work")
    _git(repo, "checkout", "baseline")
    return repo, main_sha


def test_merged_baseline_pr_starts_from_main_without_replay(
        tmp_path, monkeypatch):
    repo, main_sha = _review_chain(tmp_path)
    monkeypatch.setattr(br, "_pr_state_for_commit",
                        lambda path, sha: ("merged", "#28862 merged at 2026-12-28"))
    calls = {"adapter": 0}

    def adapter(_inputs):
        calls["adapter"] += 1
        return SimpleNamespace(modified_files=[], fatal_reason="",
                               step_summary="", session_id="")

    result = _run(repo, main_sha, tmp_path, adapter_call=adapter)

    assert result.ok, result.detail
    assert result.mode == "pr_merged"
    assert result.use_fresh
    assert result.pr_state == "merged"
    assert result.rounds == 0
    assert calls["adapter"] == 0
    assert _git(repo, "rev-parse", "HEAD") == main_sha


def test_open_baseline_pr_state_is_recorded(tmp_path, monkeypatch):
    repo, main_sha = _review_chain(tmp_path)
    monkeypatch.setattr(br, "_pr_state_for_commit",
                        lambda path, sha: ("open", "#1 still open"))
    adapter = _adapter({"gdn.py": "VALUE = 200\n"})

    result = _run(repo, main_sha, tmp_path, adapter_call=adapter)

    assert result.pr_state == "open"
    assert result.mode in {"adapter", "clean"}
    assert not result.use_fresh


def test_pin_comparison_autodetects_vllm_checkout_in_prestep(
        tmp_path, monkeypatch):
    # ``Create working branch`` calls rebase_baseline() without vllm_path, so
    # the identical-pin decision (main_ahead) used to be skipped there and
    # only taken by the flow 40 minutes later, after a replay that had
    # already resolved conflicts.
    repo, main_sha = _review_chain(tmp_path)
    (repo / "vllm-upstream" / ".git").mkdir(parents=True)
    monkeypatch.setattr(br, "_pr_state_for_commit",
                        lambda path, sha: ("unknown", "no PR found"))
    calls = {"adapter": 0}

    def adapter(_inputs):
        calls["adapter"] += 1
        raise AssertionError("main_ahead must not replay")

    result = br.rebase_baseline(repo, upstream_sha=main_sha,
                                adapter_call=adapter, max_rounds=1,
                                strict=True)

    assert result.ok, result.detail
    assert result.mode == "main_ahead"
    assert result.use_fresh
    assert result.vllm_path.endswith("vllm-upstream")
    assert calls["adapter"] == 0
    assert _git(repo, "rev-parse", "HEAD") == main_sha


def test_review_feedback_chain_conflicts_once_after_squash(tmp_path,
                                                           monkeypatch):
    repo, main_sha = _review_chain(tmp_path, rounds=3)
    monkeypatch.setattr(br, "_pr_state_for_commit",
                        lambda path, sha: ("unknown", "no PR found"))
    adapter = _adapter({"gdn.py": "VALUE = 42\n"})
    calls: list[str] = []

    def counting(inputs):
        calls.append(inputs["conflict_files"])
        return adapter(inputs)

    result = _run(repo, main_sha, tmp_path, adapter_call=counting)

    assert result.ok, result.detail
    assert result.squashed_commits == 3
    assert result.rounds == 1
    assert len(calls) == 1
    assert (repo / "gdn.py").read_text(encoding="utf-8") == "VALUE = 42\n"


def test_squash_disabled_keeps_commit_chain(tmp_path, monkeypatch):
    repo, main_sha = _review_chain(tmp_path, rounds=3)
    monkeypatch.setattr(br, "_pr_state_for_commit",
                        lambda path, sha: ("unknown", "no PR found"))
    adapter = _adapter({"gdn.py": "VALUE = 42\n"})

    result = _run(repo, main_sha, tmp_path, adapter_call=adapter, squash=False)

    assert result.squashed_commits == 0
    assert result.rounds == 1  # budget ran out mid-chain
