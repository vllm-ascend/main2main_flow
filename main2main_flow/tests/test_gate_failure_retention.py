"""Gate-failure retention: classify the failure and preserve the adaptation.

Static/UT gate failures keep a draft PR for ``/main2main --fix``; e2e and
release-smoke failures push a branch-only ``main2main_auto_*`` backup.  No path
updates ``main2main_baseline``.
"""
from __future__ import annotations

import json
import subprocess
from pathlib import Path
from types import SimpleNamespace

from main2main_flow import flow as flow_mod
from main2main_flow.scripts.utils import push_to_github


def _init_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "ascend"
    repo.mkdir(parents=True)
    for args in (["git", "init", "-q"],
                 ["git", "config", "user.email", "t@t"],
                 ["git", "config", "user.name", "t"]):
        subprocess.run(args, cwd=repo, check=True)
    (repo / "a.py").write_text("x = 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


def _retention_flow(monkeypatch, tmp_path: Path, kind: str):
    monkeypatch.setattr(flow_mod, "WORKSPACE_DIR", tmp_path / "ws")
    ws = tmp_path / "ws"
    ws.mkdir(parents=True, exist_ok=True)
    (ws / "final_summary.md").write_text("summary\n", encoding="utf-8")
    (ws / "final_target.patch").write_text("diff --git a/a.py b/a.py\n",
                                           encoding="utf-8")
    f = flow_mod.Main2MainFlow()
    f.state.vllm_ascend_path = str(_init_repo(tmp_path))
    f.state.original_ascend_ref = "base-ref"
    f.state.base_commit = "a" * 40
    f.state.last_verified_commit = "b" * 40
    f.state.target_commit = "c" * 40
    f._gate_failure = {"kind": kind, "detail": "boom",
                       "failed_checks": ["ut"],
                       "failed_ut_nodes": ["tests/ut/x.py::t"]}
    monkeypatch.setenv("PUSH_TO_GITHUB", "true")
    monkeypatch.setenv("GITHUB_REPO", "vllm-project/vllm-ascend")
    monkeypatch.setenv("HEAD_FORK", "submitter-dev/vllm-ascend")
    monkeypatch.setenv("PR_LABELS", "main2main")
    return f, ws


def test_static_gate_failure_retains_draft_pr_without_baseline(monkeypatch,
                                                               tmp_path):
    f, ws = _retention_flow(monkeypatch, tmp_path, "static")
    pr_calls: list[dict] = []
    backup_calls: list[dict] = []

    def fake_pr(**kwargs):
        pr_calls.append(kwargs)
        return "https://github.com/vllm-project/vllm-ascend/pull/123"

    def fake_backup(*args, **kwargs):
        backup_calls.append({"args": args, "kwargs": kwargs})
        return "main2main_auto_test"

    monkeypatch.setattr(flow_mod, "push_and_create_pr", fake_pr)
    monkeypatch.setattr(flow_mod, "push_backup_branch", fake_backup)

    url, note = f._retain_gate_failure()

    assert url == "https://github.com/vllm-project/vllm-ascend/pull/123"
    assert "draft PR" in note
    assert backup_calls == []
    assert len(pr_calls) == 1
    call = pr_calls[0]
    assert call["draft"] is True
    assert call["labels"] == ["main2main"]
    assert call["update_baseline"] is False
    assert call["patch_path"] == ws / "final_target.patch"
    assert call["base_ref"] == "base-ref"
    assert call["old_commit"] == "a" * 40
    assert call["new_commit"] == "b" * 40


def test_e2e_gate_failure_pushes_backup_branch_only(monkeypatch, tmp_path):
    f, ws = _retention_flow(monkeypatch, tmp_path, "e2e")
    monkeypatch.setattr(flow_mod, "push_and_create_pr",
                        lambda **kw: (_ for _ in ()).throw(
                            AssertionError("draft PR must not be created")))
    backup_calls: list[dict] = []

    def fake_backup(*args, **kwargs):
        backup_calls.append({"args": args, "kwargs": kwargs})
        return "main2main_auto_test"

    monkeypatch.setattr(flow_mod, "push_backup_branch", fake_backup)

    url, note = f._retain_gate_failure()

    assert url == ""
    assert "backup branch main2main_auto_test" in note
    assert len(backup_calls) == 1
    kwargs = backup_calls[0]["kwargs"]
    assert kwargs["patch_path"] == ws / "final_target.patch"
    assert kwargs["base_ref"] == "base-ref"
    assert kwargs["old_commit"] == "a" * 40
    assert kwargs["new_commit"] == "b" * 40


def test_smoke_gate_failure_pushes_backup_branch_only(monkeypatch, tmp_path):
    f, _ = _retention_flow(monkeypatch, tmp_path, "smoke")
    monkeypatch.setattr(flow_mod, "push_and_create_pr",
                        lambda **kw: (_ for _ in ()).throw(
                            AssertionError("draft PR must not be created")))
    backup = {"called": 0}
    monkeypatch.setattr(flow_mod, "push_backup_branch",
                        lambda *a, **k: backup.__setitem__("called", 1)
                        or "main2main_auto_test")

    url, note = f._retain_gate_failure()

    assert url == ""
    assert backup["called"] == 1
    assert "backup branch main2main_auto_test" in note


def test_static_failure_with_pr_switch_off_uses_backup(monkeypatch, tmp_path):
    f, _ = _retention_flow(monkeypatch, tmp_path, "static")
    monkeypatch.setenv("MAIN2MAIN_GATE_FAILURE_PR", "0")
    monkeypatch.setattr(flow_mod, "push_and_create_pr",
                        lambda **kw: (_ for _ in ()).throw(
                            AssertionError("PR switch is off")))
    backup = {"called": 0}
    monkeypatch.setattr(flow_mod, "push_backup_branch",
                        lambda *a, **k: backup.__setitem__("called", 1)
                        or "main2main_auto_test")

    url, note = f._retain_gate_failure()

    assert url == ""
    assert backup["called"] == 1
    assert "backup branch" in note


def test_backup_switch_off_pushes_nothing(monkeypatch, tmp_path):
    f, _ = _retention_flow(monkeypatch, tmp_path, "e2e")
    monkeypatch.setenv("MAIN2MAIN_GATE_FAILURE_BACKUP", "0")
    monkeypatch.setattr(flow_mod, "push_and_create_pr",
                        lambda **kw: (_ for _ in ()).throw(
                            AssertionError("PR must not be created")))
    monkeypatch.setattr(flow_mod, "push_backup_branch",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("backup switch is off")))

    url, note = f._retain_gate_failure()

    assert url == ""
    assert note == "final quality gate failed"


def test_retention_skips_without_push_to_github(monkeypatch, tmp_path):
    f, _ = _retention_flow(monkeypatch, tmp_path, "static")
    monkeypatch.setenv("PUSH_TO_GITHUB", "false")
    monkeypatch.setattr(flow_mod, "push_and_create_pr",
                        lambda **kw: (_ for _ in ()).throw(
                            AssertionError("push disabled")))
    monkeypatch.setattr(flow_mod, "push_backup_branch",
                        lambda *a, **k: (_ for _ in ()).throw(
                            AssertionError("push disabled")))

    url, note = f._retain_gate_failure()

    assert url == ""
    assert note == "final quality gate failed"


# ---- push_backup_branch tree replay ---------------------------------------

def test_push_backup_branch_applies_patch_on_restored_base(monkeypatch,
                                                          tmp_path):
    repo = _init_repo(tmp_path)
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True,
                          check=True).stdout.strip()
    (repo / "a.py").write_text("x = 2\n")
    patch_text = subprocess.run(["git", "diff"], cwd=repo,
                                capture_output=True, text=True,
                                check=True).stdout
    patch = tmp_path / "final_target.patch"
    patch.write_text(patch_text, encoding="utf-8")
    # generate_final_post restores the base checkout before retention runs.
    subprocess.run(["git", "checkout", "--detach", base], cwd=repo,
                   check=True, capture_output=True)
    (repo / "a.py").write_text("x = 1\n")

    pushes: list[dict] = []

    def fake_push(ascend_path, branch, head_fork, base_ref=""):
        pushes.append({"branch": branch, "head_fork": head_fork,
                       "base_ref": base_ref})
        return f"{head_fork.split('/')[0]}:{branch}"

    monkeypatch.setattr(push_to_github, "_push_branch_to_fork", fake_push)

    branch = push_to_github.push_backup_branch(
        repo, "submitter-dev/vllm-ascend",
        base_ref=base, patch_path=patch,
        old_commit="a" * 40, new_commit="b" * 40)

    assert branch.startswith("main2main_auto_")
    assert (repo / "a.py").read_text() == "x = 2\n"
    assert len(pushes) == 1
    assert pushes[0]["branch"] == branch
    assert pushes[0]["base_ref"] == base
    count = subprocess.run(
        ["git", "rev-list", "--count", f"{base}..HEAD"], cwd=repo,
        capture_output=True, text=True, check=True).stdout.strip()
    assert count == "1"
    msg = subprocess.run(["git", "log", "-1", "--format=%s"], cwd=repo,
                         capture_output=True, text=True,
                         check=True).stdout
    assert "main2main: sync vllm upstream" in msg


def test_push_backup_branch_amends_gate_fixes_on_existing_commit(
        monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True,
                          check=True).stdout.strip()
    (repo / "a.py").write_text("x = 2\n")
    subprocess.run(["git", "commit", "-q", "-am", "adapt"], cwd=repo,
                   check=True)
    # Uncommitted gate fix on top of the step commit.
    (repo / "a.py").write_text("x = 3\n")
    patch = tmp_path / "final_target.patch"
    patch.write_text("not applied when HEAD is already ahead\n", encoding="utf-8")

    pushes: list[dict] = []
    monkeypatch.setattr(push_to_github, "_push_branch_to_fork",
                        lambda path, branch, head_fork, base_ref="":
                        pushes.append({"branch": branch,
                                       "base_ref": base_ref})
                        or f"{head_fork.split('/')[0]}:{branch}")

    branch = push_to_github.push_backup_branch(
        repo, "submitter-dev/vllm-ascend",
        base_ref=base, patch_path=patch)

    assert branch.startswith("main2main_auto_")
    assert (repo / "a.py").read_text() == "x = 3\n"
    count = subprocess.run(
        ["git", "rev-list", "--count", f"{base}..HEAD"], cwd=repo,
        capture_output=True, text=True, check=True).stdout.strip()
    assert count == "1"
    assert len(pushes) == 1


# ---- _final_quality_gate classification -----------------------------------

def _gate_flow(monkeypatch, tmp_path: Path):
    repo = _init_repo(tmp_path)
    monkeypatch.setattr(flow_mod, "WORKSPACE_DIR", tmp_path / "ws")
    (tmp_path / "ws").mkdir(parents=True, exist_ok=True)
    f = flow_mod.Main2MainFlow()
    f.state.vllm_ascend_path = str(repo)
    f.state.original_ascend_ref = "HEAD"
    f.state.last_step_e2e_passed = False
    f.state.steps = [{"id": "step-1", "start_commit": "a" * 8,
                      "end_commit": "b" * 8}]
    f.state.total_steps = 1
    f.state.current_step = 1
    monkeypatch.setattr(f, "_gate_maintainability_review",
                        lambda _d: ([], None))
    monkeypatch.setattr(flow_mod, "submit_gate_lesson",
                        lambda *a, **k: None)
    monkeypatch.setattr(f, "_working_tree_diff_sha", lambda _p=None: "sha-1")
    monkeypatch.setattr(f, "_e2e_coverage_sha", lambda _p=None: "sha-1")
    monkeypatch.setattr(flow_mod, "run_git",
                        lambda *a, **k: "")
    monkeypatch.setattr(flow_mod, "run_git_bytes",
                        lambda *a, **k: b"")
    return f


def test_quality_gate_records_static_failure_status(monkeypatch, tmp_path):
    f = _gate_flow(monkeypatch, tmp_path)
    gate_dir = tmp_path / "ws" / "quality_gate"

    def fake_gate(**kwargs):
        gate_dir.mkdir(parents=True, exist_ok=True)
        (gate_dir / "quality_gate.json").write_text(json.dumps({
            "all_passed": False,
            "failed_checks": ["ut"],
            "failed_ut_nodes": ["tests/ut/x.py::t1"],
        }), encoding="utf-8")
        return False, [str(gate_dir / "quality_gate.json")]

    monkeypatch.setattr(flow_mod, "run_final_quality_gate", fake_gate)
    monkeypatch.setattr(flow_mod, "failed_scope_from", lambda _p: {})

    assert f._final_quality_gate() is False
    assert f._gate_failure["kind"] == "static"
    assert f._gate_failure["failed_checks"] == ["ut"]
    assert f._gate_failure["failed_ut_nodes"] == ["tests/ut/x.py::t1"]
    status = json.loads((gate_dir / "gate_status.json").read_text(
        encoding="utf-8"))
    assert status["kind"] == "static"
    assert status["failed_checks"] == ["ut"]


def test_quality_gate_records_e2e_failure_status(monkeypatch, tmp_path):
    f = _gate_flow(monkeypatch, tmp_path)
    monkeypatch.setattr(flow_mod, "run_final_quality_gate",
                        lambda **kw: (True, []))
    monkeypatch.setattr(f, "_run_gate_e2e",
                        lambda gate_dir: {"status": "exhausted"})
    monkeypatch.setattr(f, "_run_release_smoke",
                        lambda gate_dir: {"skipped": True})

    assert f._final_quality_gate() is False
    assert f._gate_failure["kind"] == "e2e"
    assert "exhausted" in f._gate_failure["detail"]
    status = json.loads(
        (tmp_path / "ws" / "quality_gate" / "gate_status.json").read_text(
            encoding="utf-8"))
    assert status["kind"] == "e2e"


def test_quality_gate_records_smoke_failure_status(monkeypatch, tmp_path):
    f = _gate_flow(monkeypatch, tmp_path)
    monkeypatch.setattr(flow_mod, "run_final_quality_gate",
                        lambda **kw: (True, []))
    monkeypatch.setattr(f, "_run_gate_e2e",
                        lambda gate_dir: {"status": "passed"})
    monkeypatch.setattr(f, "_run_release_smoke", lambda gate_dir: {
        "skipped": False, "passed": False, "detail_files": ["d.json"],
        "result": {}})
    monkeypatch.setattr(f, "_classify_smoke_failure",
                        lambda smoke: ("inherited", ["vllm_ascend/x.py"]))
    monkeypatch.setattr(f, "_record_inherited_smoke",
                        lambda *a, **k: None)

    assert f._final_quality_gate() is False
    assert f._gate_failure["kind"] == "smoke"
    assert "upstream-inherited" in f._gate_failure["detail"]


def test_quality_gate_static_failed_from_e2e_is_static(monkeypatch, tmp_path):
    f = _gate_flow(monkeypatch, tmp_path)
    monkeypatch.setattr(flow_mod, "run_final_quality_gate",
                        lambda **kw: (True, []))
    monkeypatch.setattr(f, "_run_gate_e2e",
                        lambda gate_dir: {"status": "static_failed"})
    monkeypatch.setattr(f, "_run_release_smoke",
                        lambda gate_dir: {"skipped": True})

    assert f._final_quality_gate() is False
    assert f._gate_failure["kind"] == "static"
    assert "statics" in f._gate_failure["detail"]


def test_failed_gate_final_post_captures_cumulative_patch(monkeypatch,
                                                           tmp_path):
    repo = _init_repo(tmp_path)
    base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=repo,
                          capture_output=True, text=True,
                          check=True).stdout.strip()
    (repo / "vllm_ascend").mkdir()
    (repo / "vllm_ascend" / "a.py").write_text("x = 2\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "step commit"], cwd=repo,
                   check=True)
    # Gate fix round leaves uncommitted edits on top of the step commit.
    (repo / "vllm_ascend" / "a.py").write_text("x = 3\n")

    ws = tmp_path / "ws"
    monkeypatch.setattr(flow_mod, "WORKSPACE_DIR", ws)
    ws.mkdir(parents=True, exist_ok=True)
    vllm_repo = _init_repo(tmp_path / "vllm-parent")
    vllm_base = subprocess.run(["git", "rev-parse", "HEAD"], cwd=vllm_repo,
                               capture_output=True, text=True,
                               check=True).stdout.strip()
    f = flow_mod.Main2MainFlow()
    f.state.vllm_path = str(vllm_repo)
    f.state.vllm_ascend_path = str(repo)
    f.state.original_vllm_ref = vllm_base
    f.state.original_ascend_ref = base
    f.state.steps = [{"id": "step-1", "start_commit": "a" * 8,
                      "end_commit": base, "commits": []}]
    f.state.total_steps = 1
    f.state.current_step = 1
    f.state.last_verified_commit = base
    f.state.final_status = flow_mod.UpgradeFailed
    f._gate_failure = {"kind": "static", "detail": "ut failed"}
    monkeypatch.setattr(f, "_fill_unattributed_analysis",
                        lambda *a, **k: [])

    f.generate_final_post()

    patch = (ws / "final_target.patch").read_text(encoding="utf-8")
    assert "diff --git a/vllm_ascend/a.py b/vllm_ascend/a.py" in patch
    assert "+x = 3" in patch
    # generate_final_post restores the baseline checkout after capturing the
    # patch; retention replays that patch later.
    assert not (repo / "vllm_ascend" / "a.py").exists()
