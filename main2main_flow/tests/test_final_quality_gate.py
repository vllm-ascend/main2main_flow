"""Final quality gate: runtime-scoped e2e re-arm + concurrent statics.

Two behaviours pinned here:

* **Runtime-scoped e2e re-arm** (run 48621545587).  Five static fix rounds
  edited 18 ``tests/ut`` files; every one of them re-armed the 32-case wide
  e2e, which is 20-40 minutes of NPU.  A fix that cannot change engine
  behaviour must not invalidate an e2e verdict, so the gate keys both the
  re-arm decision and the e2e memo on the RUNTIME slice of the working-tree
  diff (``MAIN2MAIN_E2E_RUNTIME_SCOPE=0`` restores the old rule).
* **Concurrent statics**: format must stay first (its ``--fix`` hooks edit
  the tree) and the four read-only checks then run at the same time.
"""
from __future__ import annotations

import subprocess
import types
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
    (repo / "tests" / "ut").mkdir(parents=True)
    (repo / "tests" / "ut" / "test_a.py").write_text("def test_a():\n    pass\n")
    (repo / "vllm_ascend").mkdir()
    (repo / "vllm_ascend" / "a.py").write_text("y = 1\n")
    subprocess.run(["git", "add", "-A"], cwd=repo, check=True)
    subprocess.run(["git", "commit", "-q", "-m", "init"], cwd=repo, check=True)
    return repo


def _flow(repo: Path, tmp_path: Path, monkeypatch) -> flow_mod.Main2MainFlow:
    monkeypatch.setattr(flow_mod, "WORKSPACE_DIR", tmp_path / "ws")
    f = flow_mod.Main2MainFlow()
    f.state.vllm_ascend_path = str(repo)
    f.state.original_ascend_ref = "HEAD"
    f.state.last_step_e2e_passed = True
    return f


# ---- the sha helpers -------------------------------------------------------

def test_runtime_sha_ignores_ut_edits(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    f = _flow(repo, tmp_path, monkeypatch)

    base = f._runtime_diff_sha(str(repo))
    (repo / "tests" / "ut" / "test_a.py").write_text(
        "def test_a():\n    assert True\n")
    assert f._runtime_diff_sha(str(repo)) == base

    (repo / "vllm_ascend" / "a.py").write_text("y = 2\n")
    assert f._runtime_diff_sha(str(repo)) != base


def test_runtime_sha_failure_is_empty(tmp_path):
    f = flow_mod.Main2MainFlow()
    assert f._runtime_diff_sha(str(tmp_path)) == ""


def test_coverage_sha_switch(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    f = _flow(repo, tmp_path, monkeypatch)
    (repo / "tests" / "ut" / "test_a.py").write_text(
        "def test_a():\n    assert True\n")

    monkeypatch.delenv("MAIN2MAIN_E2E_RUNTIME_SCOPE", raising=False)
    base = f._e2e_coverage_sha(str(repo))
    (repo / "vllm_ascend" / "a.py").write_text("y = 2\n")
    assert f._e2e_coverage_sha(str(repo)) != base

    # =0 restores the full-tree sha: a tests/ut edit now moves it.
    monkeypatch.setenv("MAIN2MAIN_E2E_RUNTIME_SCOPE", "0")
    before = f._e2e_coverage_sha(str(repo))
    (repo / "tests" / "ut" / "test_a.py").write_text(
        "def test_a():\n    assert 1\n")
    assert f._e2e_coverage_sha(str(repo)) != before


# ---- the gate loop ---------------------------------------------------------

def _gate_harness(monkeypatch, tmp_path, repo: Path, fix_writes: list[str]):
    """Drive _final_quality_gate: statics fail once, then pass."""
    f = _flow(repo, tmp_path, monkeypatch)

    calls = {"statics": 0, "e2e": 0, "lesson": 0}

    def fake_gate(**kwargs):
        calls["statics"] += 1
        return (calls["statics"] > 1), []

    def fake_fix(role, error_logs, gate_dir):
        for rel in fix_writes:
            p = repo / rel
            p.parent.mkdir(parents=True, exist_ok=True)
            p.write_text("# fixed\n")
        return types.SimpleNamespace(fatal_reason="")

    def fake_e2e(gate_dir):
        calls["e2e"] += 1
        return {"status": "passed"}

    monkeypatch.setattr(flow_mod, "run_final_quality_gate", fake_gate)
    monkeypatch.setattr(flow_mod, "failed_scope_from",
                        lambda _p: {"checks": ["ut"]})
    monkeypatch.setattr(flow_mod, "submit_gate_lesson",
                        lambda *a, **k: calls.__setitem__(
                            "lesson", calls["lesson"] + 1))
    monkeypatch.setattr(f, "_gate_maintainability_review",
                        lambda _d: ([], None))
    monkeypatch.setattr(f, "_gate_adapter_fix", fake_fix)
    monkeypatch.setattr(f, "_run_gate_e2e", fake_e2e)
    monkeypatch.setattr(f, "_run_release_smoke",
                        lambda _d: {"skipped": True})
    return f, calls


def test_ut_only_fix_does_not_rearm_e2e(monkeypatch, tmp_path, capsys):
    repo = _init_repo(tmp_path)
    f, calls = _gate_harness(monkeypatch, tmp_path, repo,
                             ["tests/ut/test_new.py"])

    assert f._final_quality_gate() is True
    # round 1 red -> fix; round 2 (reduced) green -> full confirmation pass.
    assert calls["statics"] >= 2          # the fix was re-verified
    assert calls["e2e"] == 0              # but the e2e verdict still held
    out = capsys.readouterr().out
    assert "touched only non-runtime files" in out
    assert "MAIN2MAIN_E2E_RUNTIME_SCOPE=0" in out


def test_runtime_fix_rearms_e2e(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    f, calls = _gate_harness(monkeypatch, tmp_path, repo,
                             ["vllm_ascend/new_module.py"])

    assert f._final_quality_gate() is True
    assert calls["e2e"] == 1


def test_runtime_scope_off_restores_old_rule(monkeypatch, tmp_path):
    repo = _init_repo(tmp_path)
    monkeypatch.setenv("MAIN2MAIN_E2E_RUNTIME_SCOPE", "0")
    f, calls = _gate_harness(monkeypatch, tmp_path, repo,
                             ["tests/ut/test_new.py"])

    assert f._final_quality_gate() is True
    assert calls["e2e"] == 1


# ---- concurrent gate statics ----------------------------------------------

def _statics_harness(monkeypatch, tmp_path, order: list[str],
                     barrier=None, mypy_harness=False):
    """Replace every gate check with a recorder."""
    import threading

    from main2main_flow.scripts.utils import final_quality_gate as fqg

    monkeypatch.delenv("MAIN2MAIN_UT_GATE", raising=False)
    monkeypatch.setattr(fqg, "_warm_mypy_venv", lambda needed: None)
    (tmp_path / "ascend").mkdir(exist_ok=True)
    (tmp_path / "vllm").mkdir(exist_ok=True)

    def _enter(name, wait=True):
        order.append(name)
        if barrier is not None and wait:
            barrier.wait(timeout=5)

    def ok(name):
        return {"violations": [], "detail": f"{name} ok",
                "skipped": False, "harness_error": False}

    def fake_format(repo, artifact_dir=None):
        # format is sequential by design — it must not join the barrier.
        _enter("format", wait=False)
        return {**ok("format"), "autofix": None}

    def fake_mypy(repo, vllm_path, vllm_release_path=None, **kw):
        name = ("mypy-tests-imports" if kw.get("targets") else "mypy")
        _enter(name)
        base = ok(name)
        if name == "mypy" and mypy_harness:
            return {**base, "violations": ["unreadable target"],
                    "harness_error": True}
        return base

    def fake_scan(repo, vllm_path, vllm_release_path=None):
        _enter("vllm-imports")
        return ok("vllm-imports")

    def fake_shapes(repo):
        _enter("security-shapes")
        return ok("security-shapes")

    def fake_ut(repo, vllm_path, **kw):
        _enter("ut")
        return {**ok("ut"), "log_path": "", "venv_python": "",
                "failed_nodes": [], "reduced": False}

    monkeypatch.setattr(fqg, "_check_format", fake_format)
    monkeypatch.setattr(fqg, "_check_mypy", fake_mypy)
    monkeypatch.setattr(fqg, "_check_vllm_imports", fake_scan)
    monkeypatch.setattr(fqg, "gate_security_shapes", fake_shapes)
    monkeypatch.setattr(fqg, "_check_ut", fake_ut)
    return fqg


def test_gate_statics_run_concurrently(monkeypatch, tmp_path):
    import threading

    order: list[str] = []
    barrier = threading.Barrier(5)   # serial execution would time out here
    fqg = _statics_harness(monkeypatch, tmp_path, order, barrier=barrier)

    passed, logs = fqg.run_final_quality_gate(
        tmp_path / "ascend", tmp_path / "vllm", tmp_path / "logs")

    assert passed is True
    assert sorted(order[1:]) == ["mypy", "mypy-tests-imports",
                                 "security-shapes", "ut", "vllm-imports"]
    assert order[0] == "format"      # --fix hooks must finish first
    assert logs == []


def test_gate_statics_report_order_is_stable(monkeypatch, tmp_path):
    order: list[str] = []
    fqg = _statics_harness(monkeypatch, tmp_path, order)

    fqg.run_final_quality_gate(
        tmp_path / "ascend", tmp_path / "vllm", tmp_path / "logs")

    import json
    data = json.loads((tmp_path / "logs" / "quality_gate.json").read_text(
        encoding="utf-8"))
    assert [c["name"] for c in data["checks"]] == [
        "format", "mypy", "mypy-tests-imports", "vllm-imports",
        "security-shapes", "ut"]


def test_gate_statics_serial_switch(monkeypatch, tmp_path):
    order: list[str] = []
    monkeypatch.setenv("MAIN2MAIN_GATE_PARALLEL_STATICS", "0")
    fqg = _statics_harness(monkeypatch, tmp_path, order)

    passed, _ = fqg.run_final_quality_gate(
        tmp_path / "ascend", tmp_path / "vllm", tmp_path / "logs")

    assert passed is True
    assert order == ["format", "mypy", "mypy-tests-imports",
                     "vllm-imports", "security-shapes", "ut"]


def test_gate_statics_harness_error_does_not_mask_others(monkeypatch, tmp_path):
    order: list[str] = []
    fqg = _statics_harness(monkeypatch, tmp_path, order, mypy_harness=True)

    passed, _ = fqg.run_final_quality_gate(
        tmp_path / "ascend", tmp_path / "vllm", tmp_path / "logs")

    assert passed is False
    import json
    data = json.loads((tmp_path / "logs" / "quality_gate.json").read_text(
        encoding="utf-8"))
    assert data["failed_checks"] == ["mypy"]
    assert data["harness_only"] is True
    # The other three still ran and reported green.
    greens = [c["name"] for c in data["checks"] if c["passed"]]
    assert greens == ["format", "mypy-tests-imports", "vllm-imports",
                      "security-shapes", "ut"]


# ---- reserved full-certification fix round (2026-12-15) --------------------
# The shared 5-round budget can be spent by REDUCED re-runs exactly when the
# FULL certification pass that follows them surfaces failures they never
# targeted (2026-12-14: reduced 436→1, full pass 162, zero rounds left).
# One round is reserved for a full-cert failure; it is never spent on a
# reduced re-run.

def _fullcert_harness(monkeypatch, tmp_path, full_red: bool,
                      reduced_green: bool) -> tuple:
    """Drive _final_quality_gate with a configurable fake gate.

    ``full_red``: full certification passes are always red; ``reduced_green``:
    reduced re-runs (scope set) are green.  Runtime edits on every fix, so the
    gate e2e re-arms each round.
    """
    repo = _init_repo(tmp_path)
    f = _flow(repo, tmp_path, monkeypatch)
    calls = {"statics": 0, "fix": 0}

    def fake_gate(**kwargs):
        calls["statics"] += 1
        if kwargs.get("scope") is None:      # full certification pass
            return (not full_red), []
        return reduced_green, []             # reduced re-run

    def fake_fix(role, error_logs, gate_dir):
        calls["fix"] += 1
        (repo / "vllm_ascend" / "a.py").write_text(
            f"y = {calls['fix']}\n")
        return types.SimpleNamespace(fatal_reason="")

    def fake_e2e(gate_dir):
        return {"status": "passed"}

    monkeypatch.setattr(flow_mod, "run_final_quality_gate", fake_gate)
    monkeypatch.setattr(flow_mod, "failed_scope_from",
                        lambda _p: {"checks": ["ut"]})
    monkeypatch.setattr(flow_mod, "submit_gate_lesson",
                        lambda *a, **k: None)
    monkeypatch.setattr(f, "_gate_maintainability_review",
                        lambda _d: ([], None))
    monkeypatch.setattr(f, "_gate_adapter_fix", fake_fix)
    monkeypatch.setattr(f, "_run_gate_e2e", fake_e2e)
    monkeypatch.setattr(f, "_run_release_smoke",
                        lambda _d: {"skipped": True})
    return f, calls


def test_full_cert_failure_gets_reserved_round(monkeypatch, tmp_path,
                                               capsys):
    f, calls = _fullcert_harness(monkeypatch, tmp_path,
                                 full_red=True, reduced_green=True)
    assert f._final_quality_gate() is False
    # 5 shared rounds + 1 reserved full-certification round.
    assert calls["fix"] == 6
    out = capsys.readouterr().out
    assert "spent the reserved full-certification fix round" in out
    assert "fix attempt 6" in out


def test_reserved_round_not_spent_on_reduced_set(monkeypatch, tmp_path,
                                                 capsys):
    # Reduced re-runs stay red forever: the shared budget dies and the
    # reserved round must NOT be burned on a reduced subset.
    f, calls = _fullcert_harness(monkeypatch, tmp_path,
                                 full_red=True, reduced_green=False)
    assert f._final_quality_gate() is False
    assert calls["fix"] == 5
    out = capsys.readouterr().out
    assert "reserved round is kept for the full certification" in out


def test_reserve_off_restores_single_budget(monkeypatch, tmp_path):
    monkeypatch.setenv("MAIN2MAIN_GATE_FULL_CERT_FIX_ROUNDS", "0")
    f, calls = _fullcert_harness(monkeypatch, tmp_path,
                                 full_red=True, reduced_green=True)
    assert f._final_quality_gate() is False
    assert calls["fix"] == 5

