"""No-op fix-loop detection in process_steps (run 33406387872 round 3).

A fix round that reproduces the exact diff the previous e2e round already
failed must not burn another e2e round: first occurrence warns the adapter
and re-analyzes, second occurrence fails the step immediately.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path

from main2main_flow import flow as flow_mod


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "ascend"
    repo.mkdir()
    for args in (["git", "init", "-q"],
                 ["git", "config", "user.email", "t@t"],
                 ["git", "config", "user.name", "t"]):
        subprocess.run(args, cwd=repo, check=True)
    (repo / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


def _flow(repo: Path, tmp_path: Path, monkeypatch) -> flow_mod.Main2MainFlow:
    monkeypatch.setattr(flow_mod, "WORKSPACE_DIR", tmp_path / "ws")
    f = flow_mod.Main2MainFlow()
    f.state.vllm_ascend_path = str(repo)
    f.state.steps = [{"id": "step-1", "end_commit": "a" * 8,
                      "upstream_patch": "", "changed_files": ""}]
    f.state.total_steps = 1
    f.state.current_step = 0
    return f


def _adapt_file(repo: Path, name: str = "patched.py") -> None:
    (repo / name).write_text("y = 2\n")


def test_zero_diff_fix_loop_warns_then_fails_fast(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    f = _flow(repo, tmp_path, monkeypatch)

    e2e_calls: list[int] = []
    reverts: list[str] = []
    analysis_calls = {"n": 0}

    def fake_analysis():
        analysis_calls["n"] += 1
        if analysis_calls["n"] == 1:
            _adapt_file(repo)  # initial adaptation
        return True  # later attempts change nothing

    monkeypatch.setattr(f, "_ai_analysis", fake_analysis)
    monkeypatch.setattr(f, "_run_e2e_test",
                        lambda: e2e_calls.append(f.state.retry_count) or False)
    monkeypatch.setattr(f, "_revert_working_tree",
                        lambda reason: reverts.append(reason))

    f.process_steps()

    assert len(e2e_calls) == 1  # zero-diff rounds never re-run e2e
    assert len(reverts) == 1
    # Exhaustion now marks PARTIAL success (prior steps stay shippable
    # through the gate) rather than wholesale failure.
    assert f.state.final_status == flow_mod.UpgradePartial
    warn = tmp_path / "ws" / "steps" / "step-1" / "zero-progress-fix-warning.txt"
    assert warn.exists()
    assert f.state.test_errors[0] == str(warn)
    assert analysis_calls["n"] == 3  # warned attempt got one re-analysis


def test_zero_diff_warning_then_real_fix_reruns_e2e(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    f = _flow(repo, tmp_path, monkeypatch)

    e2e_calls: list[int] = []
    commits: list[list[str]] = []
    analysis_calls = {"n": 0}

    def fake_analysis():
        analysis_calls["n"] += 1
        if analysis_calls["n"] == 1:
            _adapt_file(repo)      # initial adaptation
        if analysis_calls["n"] == 3:
            _adapt_file(repo, "b.py")  # real fix after the warning
        return True

    monkeypatch.setattr(f, "_ai_analysis", fake_analysis)
    monkeypatch.setattr(f, "_run_e2e_test",
                        lambda: e2e_calls.append(f.state.retry_count)
                        or len(e2e_calls) >= 2)  # 2nd e2e passes
    # Real git must still run: the zero-diff check hashes `git diff HEAD`
    # through flow_mod.run_git_bytes, so only swallow its errors, don't
    # stub it.
    def fake_git(repo, *args):
        r = real_run(["git", *args], cwd=str(repo),
                     capture_output=True, text=True)
        return r.stdout

    def fake_git_bytes(repo, *args):
        r = real_run(["git", *args], cwd=str(repo), capture_output=True)
        return r.stdout

    monkeypatch.setattr(flow_mod, "run_git", fake_git)
    monkeypatch.setattr(flow_mod, "run_git_bytes", fake_git_bytes)
    monkeypatch.setattr(flow_mod, "submit_step_lesson", lambda *a, **k: None)
    real_run = subprocess.run

    def fake_run(cmd, **kw):
        if cmd[:2] == ["git", "commit"]:
            commits.append(cmd)
            return subprocess.CompletedProcess(cmd, 0, "", "")
        return real_run(cmd, **kw)

    monkeypatch.setattr(flow_mod.subprocess, "run", fake_run)

    f.process_steps()

    assert e2e_calls == [0, 1]  # initial round + post-warning fix round
    assert analysis_calls["n"] == 3
    assert f.state.final_status == flow_mod.UpgradeCompleted
    assert commits  # the step was committed
    assert f.state.retry_count == 0


def test_zero_diff_sha_tracks_working_tree(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    f = _flow(repo, tmp_path, monkeypatch)
    s0 = f._working_tree_diff_sha(str(repo))
    (repo / "a.py").write_text("x = 2\n")
    s1 = f._working_tree_diff_sha(str(repo))
    (repo / "a.py").write_text("x = 1\n")
    s2 = f._working_tree_diff_sha(str(repo))
    assert s0 and s1 and s2
    assert s0 != s1
    assert s2 == s0


def test_zero_diff_sha_empty_on_git_failure(tmp_path):
    f = flow_mod.Main2MainFlow()
    # Not a git repository (and nothing above it is either) — helper must
    # degrade to "" so the zero-diff check never acts on unknown state.
    assert f._working_tree_diff_sha(str(tmp_path)) == ""


def test_crash_fallback_writes_final_status(monkeypatch, tmp_path):
    """An unhandled crash after the gate must still leave final_status.json."""
    monkeypatch.setattr(flow_mod, "WORKSPACE_DIR", tmp_path / "ws")
    f = flow_mod.Main2MainFlow()
    f.state.steps = [{"id": "step-1", "start_commit": "a" * 8,
                      "end_commit": "b" * 8}]
    f.state.total_steps = 5
    f.state.current_step = 1
    f.state.last_verified_commit = "c" * 40
    f.state.base_commit = "d" * 40
    f.state.target_commit = "e" * 40
    f.state.final_status = flow_mod.UpgradePartial
    f._ensure_final_status_on_crash("SystemExit: 1")
    status = json.loads(
        (tmp_path / "ws" / "final_status.json").read_text(encoding="utf-8"))
    assert status["status"] == "partial"
    assert status["steps_completed"] == 1
    assert status["steps_total"] == 5
    assert status["reached_commit"] == "c" * 40
    assert "SystemExit" in status["error"]
    assert (tmp_path / "ws" / "final_summary.md").exists()


def test_run_e2e_cases_converts_preflight_error(monkeypatch, tmp_path):
    """A run_tests preflight failure becomes a harness_error result dict."""
    from main2main_flow.scripts.utils.run_tests import RunTestsError
    monkeypatch.setattr(flow_mod, "WORKSPACE_DIR", tmp_path / "ws")
    f = flow_mod.Main2MainFlow()
    f.state.vllm_path = str(tmp_path / "vllm")
    f.state.vllm_ascend_path = str(tmp_path / "ascend")
    f.state.cur_vllm_commit = "a" * 40
    f.state.cur_ascend_commit = "b" * 40
    f.state.cur_patch_path = ""
    f.state.retry_count = 1
    monkeypatch.setattr(flow_mod, "run_tests",
                        lambda **kw: (_ for _ in ()).throw(
                            RunTestsError("import probe failed")))
    result = f._run_e2e_cases("step-1", ["tests/e2e/a.py"])
    assert result["can_commit"] is False
    assert result["ci_result"] == "harness_error"
    assert "import probe failed" in result["error"]
