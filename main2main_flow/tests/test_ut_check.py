"""Persistent UT venv, shared env construction, and full-log persistence
(the adapter's closed verify loop — run 33976675052 step-1 died editing
blind because the venv was destroyed and stdout never persisted)."""
from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from types import SimpleNamespace

from main2main_flow.scripts.utils import ut_check
from main2main_flow.scripts.utils.ut_check import (
    _build_ut_env,
    _ensure_ut_venv,
    check_ut,
    compute_base_ut_baseline,
)


def _flow_root() -> str:
    return str(Path(ut_check.__file__).resolve().parents[3])


def test_build_ut_env_pure_cpu_and_paths(tmp_path):
    repo = tmp_path / "ascend"
    vllm = tmp_path / "vllm"
    fake_bin = tmp_path / "fakebin"
    for d in (repo, vllm, fake_bin):
        d.mkdir()
    env = _build_ut_env(repo, vllm, fake_bin)
    assert env["PYTHONPATH"].split(":")[:2] == [str(repo), str(vllm)]
    # `python -m pytest` prepends the graded tree (cwd) ahead of
    # PYTHONPATH; PYTHONSAFEPATH gives -m the console-script sys.path
    # semantics so the pure-CPU view cannot be shadowed by the tree's
    # own _build_info (run 38421012498).
    assert env["PYTHONSAFEPATH"] == "1"
    assert env["PYTHONPATH"].endswith(_flow_root())
    assert env["HF_HUB_OFFLINE"] == "1"
    assert env["ASCEND_RT_VISIBLE_DEVICES"] == ""
    assert "CUDA_VISIBLE_DEVICES" not in env
    assert env["TORCH_DEVICE_BACKEND_AUTOLOAD"] == "0"
    assert env["VLLM_WORKER_MULTIPROC_METHOD"] == "spawn"
    assert env["PATH"].startswith(str(fake_bin))


def test_build_ut_env_scrubs_production_csrc_cache_leak(
        tmp_path, monkeypatch):
    # Production main2main's csrc-l1-restore exports these into GITHUB_ENV;
    # upstream cpu-UT never sees them (all csrc steps gated npu != cpu) and
    # VLLM_ASCEND_BUILD_CACHE_DIR defeats the CMake default that
    # test_build_cache asserts (run 38383045302 step-1).
    repo = tmp_path / "ascend"
    repo.mkdir()
    monkeypatch.setenv("VLLM_ASCEND_BUILD_CACHE_DIR",
                       str(tmp_path / "vllm-ascend-incremental-build-cache"))
    monkeypatch.setenv("VLLM_ASCEND_BUILD_CACHE_EVENT_LOG",
                       str(tmp_path / "csrc-l1-job.jsonl"))
    env = _build_ut_env(repo, tmp_path / "vllm", tmp_path / "fakebin")
    assert "VLLM_ASCEND_BUILD_CACHE_DIR" not in env
    assert "VLLM_ASCEND_BUILD_CACHE_EVENT_LOG" not in env


def test_ensure_ut_venv_reuses_matching_marker(tmp_path, monkeypatch):
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("")
    (venv / "m2m_meta.json").write_text(json.dumps({"numpy_spec": "==1.26.4"}))

    # reuse still probes the actual numpy (run 38220121641: marker stayed
    # healthy while system numpy drifted under the venv) — but must NOT
    # recreate
    calls = []

    def _fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "import numpy" in str(cmd[-1]):
            return SimpleNamespace(returncode=0, stdout="1.26.4\n", stderr="")
        raise AssertionError("venv creation on the reuse path")

    monkeypatch.setattr(ut_check.subprocess, "run", _fake_run)
    monkeypatch.setenv("MAIN2MAIN_UT_VENV", str(venv))
    got_dir, got_py = _ensure_ut_venv("==1.26.4")
    assert got_dir == venv
    assert got_py == str(py)
    assert calls


def test_ensure_ut_venv_recreates_when_numpy_drifted(tmp_path, monkeypatch):
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("")
    (venv / "m2m_meta.json").write_text(json.dumps({"numpy_spec": "==1.26.4"}))

    calls = []
    probes = ["2.3.5", "1.26.4"]  # reuse probe drifted, post-install healthy

    def _fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "import numpy" in str(cmd[-1]):
            v = probes.pop(0) if len(probes) > 1 else probes[0]
            return SimpleNamespace(returncode=0, stdout=f"{v}\n", stderr="")
        return SimpleNamespace(returncode=0, stdout="", stderr="")

    ok = SimpleNamespace(returncode=0, stdout="", stderr="")
    monkeypatch.setattr(ut_check.subprocess, "run", _fake_run)
    pip_args = []
    monkeypatch.setattr(ut_check, "pip_install_with_fallback",
                        lambda py, args: pip_args.append(args) or ok)
    monkeypatch.setenv("MAIN2MAIN_UT_VENV", str(venv))
    got_dir, got_py = _ensure_ut_venv("==1.26.4")
    assert got_dir == venv
    assert got_py == str(venv / "bin" / "python")
    assert any("venv" in str(c) for c in calls)  # recreated, not reused
    assert any("--ignore-installed" in a for a in pip_args)
    assert json.loads((venv / "m2m_meta.json").read_text())["numpy_spec"] \
        == "==1.26.4"


def test_ensure_ut_venv_recreates_on_spec_mismatch(tmp_path, monkeypatch):
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("")
    (venv / "m2m_meta.json").write_text(json.dumps({"numpy_spec": "==1.24.0"}))

    ok = SimpleNamespace(returncode=0, stdout="", stderr="")
    calls = []

    def _fake_run(cmd, **kwargs):
        calls.append(cmd)
        if "import numpy" in str(cmd[-1]):
            return SimpleNamespace(returncode=0, stdout="1.26.4\n", stderr="")
        return ok

    monkeypatch.setattr(ut_check.subprocess, "run", _fake_run)
    monkeypatch.setattr(ut_check, "pip_install_with_fallback",
                        lambda *a, **k: ok)
    monkeypatch.setenv("MAIN2MAIN_UT_VENV", str(venv))
    got_dir, got_py = _ensure_ut_venv("==1.26.4")
    assert got_dir == venv
    assert got_py == str(venv / "bin" / "python")
    assert any("venv" in str(c) for c in calls)  # recreated, not reused
    assert json.loads((venv / "m2m_meta.json").read_text())["numpy_spec"] \
        == "==1.26.4"


def test_check_ut_persists_full_log_and_returns_keys(tmp_path, monkeypatch):
    repo = tmp_path / "ascend"
    repo.mkdir()
    vllm = tmp_path / "vllm"
    vllm.mkdir()
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("")

    monkeypatch.setattr(ut_check, "_collect_cpu_ut_files",
                        lambda repo: ["tests/ut/test_a.py"])
    monkeypatch.setattr(ut_check, "_ensure_ut_venv",
                        lambda spec: (venv, str(py)))
    seen_cmds = []

    def _fake_process(cmd, **kwargs):
        seen_cmds.append((cmd, kwargs))
        return 0, False, "1 passed in 0.01s\n"

    monkeypatch.setattr(ut_check, "_run_batch_process", _fake_process)

    result = check_ut(repo, vllm_path=vllm)
    assert result["violations"] == []
    assert result["log_path"] == str(venv / "ut_full.log")
    assert result["venv_python"] == str(py)
    log_text = Path(result["log_path"]).read_text()
    assert "1 passed in 0.01s" in log_text
    assert log_text.startswith("# pre_ci UT full log")
    # the batch runs through the venv python with the namespace plugin
    cmd = seen_cmds[0][0]
    assert cmd[:3] == [str(py), "-m", "pytest"]
    assert "main2main_flow.scripts.utils.ut_namespace" in cmd


def test_check_ut_venv_python_empty_on_system_fallback(tmp_path, monkeypatch):
    repo = tmp_path / "ascend"
    repo.mkdir()
    vllm = tmp_path / "vllm"
    vllm.mkdir()
    monkeypatch.setattr(ut_check, "_collect_cpu_ut_files",
                        lambda repo: ["tests/ut/test_a.py"])
    monkeypatch.setattr(ut_check, "_ensure_ut_venv", lambda spec: (None, ""))
    monkeypatch.setattr(
        ut_check, "_run_batch_process",
        lambda cmd, **k: (0, False, "1 passed in 0.01s\n"))
    result = check_ut(repo, vllm_path=vllm)
    assert result["log_path"]  # still persisted (workspace dir)
    assert result["venv_python"] == ""


def test_check_ut_dual_version_signature() -> None:
    import inspect
    params = inspect.signature(check_ut).parameters
    assert "vllm_release_path" in params
    assert "release_tag" in params


def _dual_lane_setup(tmp_path: Path, monkeypatch, outs_by_lane: dict):
    """Two-batch rig: per-lane stdout keyed on VLLM_VERSION presence."""
    repo = tmp_path / "ascend"
    repo.mkdir()
    vllm = tmp_path / "vllm"
    vllm.mkdir()
    release = tmp_path / "vllm-release"
    release.mkdir()
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("")

    monkeypatch.setattr(ut_check, "_collect_cpu_ut_files",
                        lambda repo: ["tests/ut/test_a.py"])
    monkeypatch.setattr(ut_check, "_ensure_ut_venv",
                        lambda spec: (venv, str(py)))
    # Deterministic call order: these assertions read seen[0]/seen[1] as
    # main/release.  Concurrent lanes have their own test below.
    monkeypatch.setenv("MAIN2MAIN_UT_LANES_PARALLEL", "0")
    seen: list[tuple[list, dict]] = []

    def _fake_process(cmd, **kwargs):
        seen.append((cmd, kwargs))
        env = kwargs.get("env", {})
        is_release = bool(env.get("VLLM_VERSION"))
        out = outs_by_lane["release"] if is_release else outs_by_lane["main"]
        rc_key = "release_rc" if is_release else "main_rc"
        default_rc = 0 if out.endswith("passed in 0.01s\n") else 1
        return outs_by_lane.get(rc_key, default_rc), False, out

    monkeypatch.setattr(ut_check, "_run_batch_process", _fake_process)
    return repo, vllm, release, seen


def test_check_ut_release_batch_env_and_exclude(tmp_path, monkeypatch):
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": "1 passed in 0.01s\n", "release": "1 passed in 0.01s\n",
         "rc": 0})
    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="v0.28.0")
    assert result["violations"] == []
    assert len(seen) == 2  # main batch + release batch, no isolated files
    main_env = seen[0][1]["env"]
    release_env = seen[1][1]["env"]
    assert "VLLM_VERSION" not in main_env
    assert release_env["VLLM_VERSION"] == "0.28.0"  # v-prefix stripped
    main_k = seen[0][0][seen[0][0].index("-k") + 1]
    release_k = seen[1][0][seen[1][0].index("-k") + 1]
    assert "test_vllm_version_is" not in main_k
    assert "and not test_vllm_version_is" in release_k
    # Both lanes land in ONE log; release section is labeled.
    log_text = Path(result["log_path"]).read_text()
    assert "release-lane batch" in log_text
    assert "VLLM_VERSION=0.28.0" in log_text


def test_check_ut_release_baseline_filters_violations(tmp_path, monkeypatch):
    fail_out = ("1 failed, 0 passed in 0.01s\n"
                "FAILED tests/ut/test_a.py::test_b - AssertionError\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": "1 passed in 0.01s\n", "release": fail_out,
         "release_rc": 1})
    monkeypatch.setattr(ut_check, "_load_release_baseline",
                        lambda: {"tests/ut/test_a.py::test_b"})
    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="0.28.0")
    # Baseline-matched: reported in detail + log, never blocks.
    assert result["violations"] == []
    assert "matched the known baseline" in result["detail"]
    log_text = Path(result["log_path"]).read_text()
    assert "FAILED tests/ut/test_a.py::test_b" in log_text


def test_check_ut_release_baseline_disabled_blocks(tmp_path, monkeypatch):
    fail_out = ("1 failed, 0 passed in 0.01s\n"
                "FAILED tests/ut/test_a.py::test_b - AssertionError\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": "1 passed in 0.01s\n", "release": fail_out,
         "release_rc": 1})
    baseline_file = tmp_path / "baseline.json"
    baseline_file.write_text(
        json.dumps({"excluded": ["tests/ut/test_a.py::test_b"]}))
    monkeypatch.setattr(ut_check, "_RELEASE_UT_BASELINE_FILE", baseline_file)
    monkeypatch.setenv("MAIN2MAIN_RELEASE_UT_BASELINE", "0")
    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="0.28.0")
    assert any("test_a.py::test_b" in v for v in result["violations"])


def test_failure_kind_names_the_exception():
    assert (ut_check._failure_kind(
        "FAILED tests/ut/x.py::t - FileNotFoundError: [Errno 2] gone")
        == "FileNotFoundError")
    assert (ut_check._failure_kind(
        "ERROR tests/ut/x.py - ModuleNotFoundError: No module named 'y'")
        == "ModuleNotFoundError")
    assert (ut_check._failure_kind(
        "FAILED tests/ut/x.py::t - assert b'done' in b''")
        == "AssertionError")
    assert ut_check._failure_kind("FAILED tests/ut/x.py::t") == "unknown"
    assert ut_check._failure_kind(
        "FAILED tests/ut/x.py::t - 3 != 4") == "unknown"


def test_check_ut_release_lane_inherits_main_snapshot(tmp_path, monkeypatch):
    """Run 48709591650: the release lane re-reported the main lane's own
    base-tree failures (same node, same FileNotFoundError) as NEW — the gate
    burned all 5 fix rounds on tests/ut and shipped no PR."""
    fail_out = ("1 failed, 0 passed in 0.01s\n"
                "FAILED tests/ut/test_a.py::test_b - FileNotFoundError: "
                "[Errno 2] gone\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": fail_out, "main_rc": 1, "release": fail_out,
         "release_rc": 1})
    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="0.28.0",
                      known_failures={"tests/ut/test_a.py::test_b"})
    assert result["violations"] == []
    assert "main snapshot" in result["detail"]
    # Still reported as a main-lane failure (the reduced scope needs it).
    assert result["failed_nodes"] == ["tests/ut/test_a.py::test_b"]


def test_check_ut_release_lane_different_failure_kind_blocks(tmp_path,
                                                             monkeypatch):
    """Inheritance must not mask a release-only contract break on a node the
    base tree already fails for an environment reason."""
    main_out = ("1 failed, 0 passed in 0.01s\n"
                "FAILED tests/ut/test_a.py::test_b - FileNotFoundError: "
                "[Errno 2] gone\n")
    release_out = ("1 failed, 0 passed in 0.01s\n"
                   "FAILED tests/ut/test_a.py::test_b - TypeError: "
                   "unsupported operand\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": main_out, "main_rc": 1, "release": release_out,
         "release_rc": 1})
    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="0.28.0",
                      known_failures={"tests/ut/test_a.py::test_b"})
    assert len(result["violations"]) == 1
    assert "TypeError" in result["violations"][0]
    assert "[0.28.0]" in result["violations"][0]


def test_check_ut_release_inheritance_switch_restores_strict_lane(tmp_path,
                                                                  monkeypatch):
    fail_out = ("1 failed, 0 passed in 0.01s\n"
                "FAILED tests/ut/test_a.py::test_b - FileNotFoundError\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": fail_out, "main_rc": 1, "release": fail_out,
         "release_rc": 1})
    monkeypatch.setenv("MAIN2MAIN_UT_RELEASE_INHERIT_MAIN", "0")
    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="0.28.0",
                      known_failures={"tests/ut/test_a.py::test_b"})
    assert any("test_a.py::test_b" in v for v in result["violations"])


def test_check_ut_no_release_path_single_batch(tmp_path, monkeypatch):
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": "1 passed in 0.01s\n", "release": "1 passed in 0.01s\n",
         "rc": 0})
    result = check_ut(repo, vllm_path=vllm)
    assert result["violations"] == []
    assert len(seen) == 1  # main batch only


def test_check_ut_reduced_targets_nodes_and_keeps_log(tmp_path, monkeypatch):
    """The gate's fix round: only the failed node IDs, own transcript."""
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": "1 passed in 0.01s\n", "release": "1 passed in 0.01s\n",
         "rc": 0})
    own_log = tmp_path / "ut_gate_reduced.log"
    result = check_ut(repo, vllm_path=vllm,
                      node_ids=["tests/ut/test_a.py::test_b"],
                      log_path=own_log)

    assert result["violations"] == []
    assert result["reduced"] is True
    assert result["log_path"] == str(own_log)
    cmd = seen[0][0]
    assert "tests/ut/test_a.py::test_b" in cmd
    # The whole-file target list is replaced, and the -k exclusions stay.
    assert "tests/ut/test_a.py" not in cmd
    assert "-k" in cmd
    assert seen[0][1]["timeout"] == 600        # reduced budget, not 1200
    log_text = own_log.read_text(encoding="utf-8")
    assert "run: batch" in log_text and "# pytest cmd" in log_text
    assert "re-run node/file target(s)" in result["detail"]


def test_check_ut_full_batch_keeps_20min_budget(tmp_path, monkeypatch):
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": "1 passed in 0.01s\n", "release": "1 passed in 0.01s\n",
         "rc": 0})
    result = check_ut(repo, vllm_path=vllm)
    assert result["reduced"] is False
    assert seen[0][1]["timeout"] == 1200


def test_check_ut_reduced_nodeless_failure_degrades_to_full(tmp_path,
                                                            monkeypatch):
    """A renamed/absent node ID reports no failed nodes -> caller re-runs all."""
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": "no tests ran in 0.01s\n", "main_rc": 5})
    result = check_ut(repo, vllm_path=vllm,
                      node_ids=["tests/ut/test_a.py::test_gone"],
                      log_path=tmp_path / "reduced.log")
    assert result["violations"]                # reported, not silently green
    assert result["failed_nodes"] == []        # nothing to narrow the next round


def test_check_ut_release_collection_error_parsed(tmp_path, monkeypatch):
    """Nodeless `ERROR <file>.py` (collection error, no ::node) must parse
    into a blocking violation — run 34583706211's invisible final blocker."""
    fail_out = ("1 error in 0.01s\n"
                "ERROR tests/ut/test_a.py - ModuleNotFoundError: "
                "No module named 'vllm.foo'\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": "1 passed in 0.01s\n", "release": fail_out,
         "release_rc": 1})
    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="0.28.0")
    assert len(result["violations"]) == 1
    v = result["violations"][0]
    assert v.startswith("[0.28.0] ERROR tests/ut/test_a.py")
    assert "ModuleNotFoundError" in v
    # Excerpt carries the traceback context, not just the summary line.
    assert "No module named 'vllm.foo'" in v


def test_check_ut_ignores_failure_shaped_log_prose(tmp_path, monkeypatch):
    """Run 48621545587: a caplog line was parsed as a node, the gate narrowed
    the next UT round onto it, pytest collected nothing (exit 4) and the round
    after fell back to the FULL 28-min batch."""
    fail_out = ("1 failed, 0 passed in 0.01s\n"
                "FAILED tests/ut/test_a.py::test_b - AssertionError\n"
                "FAILED vllm.logger:kv_transfer.py - logged during teardown\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch, {"main": fail_out, "main_rc": 1})
    result = check_ut(repo, vllm_path=vllm)
    assert result["failed_nodes"] == ["tests/ut/test_a.py::test_b"]
    assert len(result["violations"]) == 1
    # The prose line may still appear in the excerpt (context), but it is not
    # the failure being reported.
    assert result["violations"][0].splitlines()[0] == (
        "[main] FAILED tests/ut/test_a.py::test_b - AssertionError")


def test_check_ut_ignores_failures_from_files_it_did_not_run(tmp_path,
                                                             monkeypatch):
    """Provenance is the requested target list: a FAILED line naming a file
    outside the batch is log prose, not a result of this run."""
    fail_out = ("1 failed, 0 passed in 0.01s\n"
                "FAILED tests/ut/test_other.py::test_x - AssertionError\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch, {"main": fail_out, "main_rc": 1})
    result = check_ut(repo, vllm_path=vllm)
    assert result["failed_nodes"] == []
    # Never silently green: the non-zero exit is still reported as evidence.
    assert result["violations"]
    assert "test_other" in str(result["violations"])


def test_check_ut_unparseable_fallback_prefers_exception_lines(
        tmp_path, monkeypatch):
    """No parseable lines at all → the fallback excerpt must come from the
    pytest `E   ...` exception lines, not the stdout (warnings-summary)
    tail that blinded run 34583706211's final gate round."""
    fail_out = ("2 warnings in 0.01s\n"
                "Traceback (most recent call last):\n"
                "  File \"conftest.py\", line 3, in <module>\n"
                "E   ModuleNotFoundError: No module named 'vllm.foo'\n"
                "  warning: asyncio_default_fixture_loop_scope\" is unset.\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": "1 passed in 0.01s\n", "release": fail_out,
         "release_rc": 1})
    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="0.28.0")
    assert len(result["violations"]) == 1
    v = result["violations"][0]
    assert v.startswith("[0.28.0] batch: exit=1")
    assert "ModuleNotFoundError: No module named 'vllm.foo'" in v
    assert "fixture_loop_scope" not in v


def test_unparseable_evidence_tail_fallback():
    # No E-lines, no traceback → degrades to the raw tail.
    out = "nothing useful here\njust a tail\n"
    assert ut_check._unparseable_evidence(out) == out[-500:]
    # An E-line anchor wins over the tail.
    out2 = ("warnings summary\n"
            "E   OSError: died at startup\n"
            "more tail text that should not appear\n")
    ev = ut_check._unparseable_evidence(out2)
    assert "OSError: died at startup" in ev
    assert "more tail text" not in ev


def test_load_release_baseline_from_file(tmp_path, monkeypatch):
    baseline_file = tmp_path / "baseline.json"
    baseline_file.write_text(json.dumps(
        {"excluded": ["tests/ut/x.py::test_a", "tests/ut/y.py::test_b"]}))
    monkeypatch.setattr(ut_check, "_RELEASE_UT_BASELINE_FILE", baseline_file)
    assert ut_check._load_release_baseline() == {
        "tests/ut/x.py::test_a", "tests/ut/y.py::test_b"}
    # Missing file → empty baseline, never an exception.
    monkeypatch.setattr(ut_check, "_RELEASE_UT_BASELINE_FILE",
                        tmp_path / "nope.json")
    assert ut_check._load_release_baseline() == set()


# --- main-lane base-tree baseline (run 38383045302) -------------------------
# A fresh-mode step can start from a vllm base whose CPU-UT batch already
# fails; step-1 burned all 5 attempts on failures the adapter proved
# pre-existing.  compute_base_ut_baseline snapshots those node IDs at
# kickoff (vllm@base + ascend@kickoff); check_ut then reports them but
# never blocks on them.

_MAIN_FAIL_OUT = ("1 failed, 0 passed in 0.01s\n"
                  "FAILED tests/ut/test_a.py::test_b - AssertionError\n")


def test_check_ut_main_baseline_exempts(tmp_path, monkeypatch):
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": _MAIN_FAIL_OUT, "release": "1 passed in 0.01s\n"})
    baseline_file = tmp_path / "base_ut_failures.json"
    baseline_file.write_text(
        json.dumps({"excluded": ["tests/ut/test_a.py::test_b"]}))
    monkeypatch.setattr(ut_check, "_MAIN_UT_BASELINE_FILE", baseline_file)
    result = check_ut(repo, vllm_path=vllm)
    # Baseline-matched: reported in detail + log, never blocks.
    assert result["violations"] == []
    assert "matched the known baseline" in result["detail"]
    # ... but still reported as a failed node (the snapshot's raw truth).
    assert result["failed_nodes"] == ["tests/ut/test_a.py::test_b"]
    log_text = Path(result["log_path"]).read_text()
    assert "FAILED tests/ut/test_a.py::test_b" in log_text


def test_check_ut_main_baseline_whole_file_match(tmp_path, monkeypatch):
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": _MAIN_FAIL_OUT, "release": "1 passed in 0.01s\n"})
    baseline_file = tmp_path / "base_ut_failures.json"
    baseline_file.write_text(json.dumps({"excluded": ["tests/ut/test_a.py"]}))
    monkeypatch.setattr(ut_check, "_MAIN_UT_BASELINE_FILE", baseline_file)
    result = check_ut(repo, vllm_path=vllm)
    assert result["violations"] == []
    assert "matched the known baseline" in result["detail"]


def test_check_ut_main_baseline_disabled_blocks(tmp_path, monkeypatch):
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": _MAIN_FAIL_OUT, "release": "1 passed in 0.01s\n"})
    baseline_file = tmp_path / "base_ut_failures.json"
    baseline_file.write_text(
        json.dumps({"excluded": ["tests/ut/test_a.py::test_b"]}))
    monkeypatch.setattr(ut_check, "_MAIN_UT_BASELINE_FILE", baseline_file)
    monkeypatch.setenv("MAIN2MAIN_BASE_UT_BASELINE", "0")
    result = check_ut(repo, vllm_path=vllm)
    assert any("test_a.py::test_b" in v for v in result["violations"])


def test_check_ut_snapshot_mode_overrides_file(tmp_path, monkeypatch):
    # explicit known_failures=set() must win over the workspace file —
    # that is exactly how compute_base_ut_baseline takes the snapshot.
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": _MAIN_FAIL_OUT, "release": "1 passed in 0.01s\n"})
    baseline_file = tmp_path / "base_ut_failures.json"
    baseline_file.write_text(
        json.dumps({"excluded": ["tests/ut/test_a.py::test_b"]}))
    monkeypatch.setattr(ut_check, "_MAIN_UT_BASELINE_FILE", baseline_file)
    result = check_ut(repo, vllm_path=vllm, known_failures=set())
    assert any("test_a.py::test_b" in v for v in result["violations"])
    assert result["failed_nodes"] == ["tests/ut/test_a.py::test_b"]


def test_compute_base_ut_baseline_writes_and_exempts(tmp_path, monkeypatch):
    repo = tmp_path / "ascend"
    repo.mkdir()
    vllm = tmp_path / "vllm"
    (vllm / ".git").mkdir(parents=True)
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("")
    baseline_file = tmp_path / "base_ut_failures.json"
    monkeypatch.setattr(ut_check, "_MAIN_UT_BASELINE_FILE", baseline_file)
    monkeypatch.setattr(ut_check, "_collect_cpu_ut_files",
                        lambda r: ["tests/ut/test_a.py"])
    monkeypatch.setattr(ut_check, "_ensure_ut_venv",
                        lambda spec: (venv, str(py)))

    head = SimpleNamespace(returncode=0, stdout="abc123def456\n", stderr="")

    def _fake_git(cmd, **kwargs):
        assert cmd[0] == "git"
        return head

    monkeypatch.setattr(ut_check.subprocess, "run", _fake_git)
    monkeypatch.setattr(
        ut_check, "_run_batch_process",
        lambda cmd, **k: (1, False, _MAIN_FAIL_OUT))

    record = compute_base_ut_baseline(repo, vllm)
    assert record["excluded"] == ["tests/ut/test_a.py::test_b"]
    assert record["recorded_head"] == "abc123def456"
    on_disk = json.loads(baseline_file.read_text())
    assert on_disk["excluded"] == ["tests/ut/test_a.py::test_b"]
    # end-to-end: the run's later check_ut calls now exempt via the file
    result = check_ut(repo, vllm_path=vllm)
    assert result["violations"] == []
    assert "matched the known baseline" in result["detail"]


def test_compute_base_ut_baseline_env_disabled(tmp_path, monkeypatch):
    repo = tmp_path / "ascend"
    repo.mkdir()
    vllm = tmp_path / "vllm"
    (vllm / ".git").mkdir(parents=True)
    baseline_file = tmp_path / "base_ut_failures.json"
    monkeypatch.setattr(ut_check, "_MAIN_UT_BASELINE_FILE", baseline_file)
    monkeypatch.setenv("MAIN2MAIN_BASE_UT_BASELINE", "0")
    assert compute_base_ut_baseline(repo, vllm) is None
    assert not baseline_file.exists()


def test_compute_base_ut_baseline_no_checkout_skips(tmp_path, monkeypatch):
    repo = tmp_path / "ascend"
    repo.mkdir()
    baseline_file = tmp_path / "base_ut_failures.json"
    monkeypatch.setattr(ut_check, "_MAIN_UT_BASELINE_FILE", baseline_file)
    assert compute_base_ut_baseline(repo, tmp_path / "missing") is None
    assert not baseline_file.exists()


def test_compute_base_ut_baseline_snapshot_failure_writes_nothing(
        tmp_path, monkeypatch):
    repo = tmp_path / "ascend"
    repo.mkdir()
    vllm = tmp_path / "vllm"
    (vllm / ".git").mkdir(parents=True)
    baseline_file = tmp_path / "base_ut_failures.json"
    monkeypatch.setattr(ut_check, "_MAIN_UT_BASELINE_FILE", baseline_file)
    monkeypatch.setattr(ut_check, "_collect_cpu_ut_files",
                        lambda r: ["tests/ut/test_a.py"])
    monkeypatch.setattr(ut_check, "_ensure_ut_venv",
                        lambda spec: (None, ""))  # no venv, no pytest
    monkeypatch.setattr(ut_check.shutil, "which", lambda name: None)
    assert compute_base_ut_baseline(repo, vllm) is None
    assert not baseline_file.exists()


def test_failure_excerpt_anchors_to_own_section():
    """Two tests raising the same error must not share an excerpt.

    clean.find(needle) returns the FIRST occurrence of the error text in
    the whole run — run 38405850804's request_lifecycle violations
    carried a build_cache test's traceback, sending the root-cause
    analysis to the wrong file.  The excerpt must anchor at the failing
    test's own `_____ name _____` section header.
    """
    early_err = "FileNotFoundError: [Errno 2] /tmp/zz_dead_dir/vllm_ascend_1.log"
    clean = (
        "_________________________ test_build_cache_env _________________________\n"
        f"E   {early_err}\n"
        "E   assert csrc default\n"
        "\n"
        "_________________________ test_request_lifecycle ________________________\n"
        f"E   {early_err}\n"
        "E   assert emit re-opened the dead stream\n"
    )
    line = ("FAILED tests/ut/x/test_request_lifecycle.py::test_request_lifecycle"
            f" - {early_err}")

    ex = ut_check._failure_excerpt(clean, line)

    assert "test_request_lifecycle" in ex
    assert "dead stream" in ex
    assert "csrc default" not in ex


def test_failure_excerpt_falls_back_to_first_occurrence():
    """Without a matching section header, the excerpt degrades to the
    first needle occurrence instead of returning nothing."""
    err = "ValueError: bad config"
    clean = (
        f"E   {err}\n"
        "E   more detail\n"
    )
    line = f"FAILED tests/ut/x/test_cfg.py::test_cfg - {err}"

    ex = ut_check._failure_excerpt(clean, line)

    assert "bad config" in ex


def _make_built_ascend_tree(tmp_path):
    """A minimal built ascend tree: vllm_ascend package with an a3 profile."""
    repo = tmp_path / "ascend"
    pkg = repo / "vllm_ascend"
    pkg.mkdir(parents=True)
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "device_config.py").write_text("VALUE = 'real-tree'\n",
                                          encoding="utf-8")
    (pkg / "_build_info.py").write_text(
        "# Auto-generated file\n__device_type__ = 'A3'\n", encoding="utf-8")
    return repo


def test_pure_cpu_swap_rewrites_device_type_in_place(tmp_path):
    repo = _make_built_ascend_tree(tmp_path)

    info, original = ut_check._swap_pure_cpu_build_info(repo)

    assert info is not None and original is not None
    # Upstream's SOC-less cpu-ut build writes exactly this device family;
    # the rest of the generated file must survive byte-for-byte.
    swapped = info.read_text()
    assert "__device_type__ = 'A2'" in swapped
    assert "# Auto-generated file" in swapped
    assert "__device_type__ = 'A3'" not in swapped
    assert swapped.replace("A2", "A3") == original


def test_pure_cpu_swap_restore_round_trip(tmp_path):
    repo = _make_built_ascend_tree(tmp_path)

    info, original = ut_check._swap_pure_cpu_build_info(repo)
    ut_check._restore_build_info(info, original)

    assert info.read_text() == \
        "# Auto-generated file\n__device_type__ = 'A3'\n"


def test_pure_cpu_swap_double_quoted_value(tmp_path):
    """Installs that quote with double quotes swap just as cleanly."""
    repo = _make_built_ascend_tree(tmp_path)
    info = repo / "vllm_ascend" / "_build_info.py"
    info.write_text('__device_type__ = "A3"\n', encoding="utf-8")

    swapped, original = ut_check._swap_pure_cpu_build_info(repo)

    assert swapped is not None and original is not None
    assert "__device_type__ = 'A2'" in swapped.read_text()
    ut_check._restore_build_info(swapped, original)
    assert swapped.read_text() == '__device_type__ = "A3"\n'


def test_pure_cpu_swap_env_override_disables(tmp_path, monkeypatch):
    repo = _make_built_ascend_tree(tmp_path)
    monkeypatch.setenv("MAIN2MAIN_UT_PURE_CPU", "0")

    assert ut_check._swap_pure_cpu_build_info(repo) == (None, None)
    assert "__device_type__ = 'A3'" in \
        (repo / "vllm_ascend" / "_build_info.py").read_text()


def test_pure_cpu_swap_missing_or_malformed_is_noop(tmp_path, capsys):
    missing = tmp_path / "ascend"
    missing.mkdir()

    assert ut_check._swap_pure_cpu_build_info(missing) == (None, None)

    malformed = tmp_path / "ascend2"
    pkg = malformed / "vllm_ascend"
    pkg.mkdir(parents=True)
    (pkg / "_build_info.py").write_text("# no device type here\n",
                                        encoding="utf-8")

    assert ut_check._swap_pure_cpu_build_info(malformed) == (None, None)
    assert (pkg / "_build_info.py").read_text() == "# no device type here\n"
    # The skip is loud, not silent — an operator must be able to see why
    # the batch graded the tree's own build profile.
    assert "no __device_type__ line" in capsys.readouterr().out


def test_restore_build_info_noop_without_swap(capsys):
    ut_check._restore_build_info(None, None)

    assert "restored" not in capsys.readouterr().out


def test_build_ut_env_paths_and_safepath(tmp_path):
    repo = _make_built_ascend_tree(tmp_path)
    vllm = tmp_path / "vllm"
    vllm.mkdir()
    fake_bin = tmp_path / "fakebin"
    fake_bin.mkdir()

    env = ut_check._build_ut_env(repo, vllm, fake_bin)

    parts = env["PYTHONPATH"].split(":")
    assert parts[0] == str(repo.resolve())
    assert parts[1] == str(vllm.resolve())
    # `python -m pytest` prepends the graded tree (cwd) ahead of
    # PYTHONPATH; PYTHONSAFEPATH gives -m the console-script sys.path
    # semantics so the invocation matches upstream CI on both paths
    # (run 38421012498).
    assert env["PYTHONSAFEPATH"] == "1"


def test_check_ut_uses_venv_pytest_script(tmp_path, monkeypatch):
    """Upstream CI invokes the pytest console script.  `python -m pytest`
    instead prepends the repo cwd to sys.path AHEAD of PYTHONPATH — the
    batch prefers the console-script form and sets PYTHONSAFEPATH for the
    -m fallback (invocation parity with upstream CI)."""
    repo = tmp_path / "ascend"
    repo.mkdir()
    vllm = tmp_path / "vllm"
    vllm.mkdir()
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("")
    script = venv / "bin" / "pytest"
    script.write_text("")

    monkeypatch.setattr(ut_check, "_collect_cpu_ut_files",
                        lambda repo: ["tests/ut/test_a.py"])
    monkeypatch.setattr(ut_check, "_ensure_ut_venv",
                        lambda spec: (venv, str(py)))
    seen_cmds = []

    def _fake_process(cmd, **kwargs):
        seen_cmds.append((cmd, kwargs))
        return 0, False, "1 passed in 0.01s\n"

    monkeypatch.setattr(ut_check, "_run_batch_process", _fake_process)

    result = check_ut(repo, vllm_path=vllm)

    cmd = seen_cmds[0][0]
    assert cmd[0] == str(script)
    assert "main2main_flow.scripts.utils.ut_namespace" in cmd
    assert result["violations"] == []


# --- contiguous sharding + concurrent lanes (run 48621545587) ---------------
# A full lane is 822.85s (main) + 839.26s (release) at a uniform ~27.6 ms/test,
# so the serial batch burned ~28 min per gate round with idle cores.  Shards
# are CONTIGUOUS slices of the collection-ordered file list: a shard only ever
# removes predecessors, so no test gains module state it does not see today.

def test_split_targets_contiguous_and_complete():
    targets = [f"tests/ut/t{i}.py" for i in range(7)]

    chunks = ut_check._split_targets(targets, 3)

    assert [len(c) for c in chunks] == [3, 2, 2]
    assert [t for c in chunks for t in c] == targets   # order preserved
    assert len({t for c in chunks for t in c}) == 7


def test_split_targets_never_exceeds_target_count():
    chunks = ut_check._split_targets(["a.py", "b.py"], 8)
    assert chunks == [["a.py"], ["b.py"]]
    assert ut_check._split_targets(["a.py"], 4) == [["a.py"]]
    assert ut_check._split_targets([], 4) == [[]]


def test_split_targets_single_shard_is_identity():
    targets = ["tests/ut/a.py", "tests/ut/b.py"]
    assert ut_check._split_targets(targets, 1) == [targets]


def test_ut_shards_env_parsing(monkeypatch):
    for raw, want in (("4", 4), ("0", 1), ("-2", 1), ("junk", 1)):
        monkeypatch.setenv("MAIN2MAIN_UT_SHARDS", raw)
        assert ut_check._ut_shards() == want
    monkeypatch.delenv("MAIN2MAIN_UT_SHARDS")
    assert ut_check._ut_shards() == 1


def test_ut_job_workers_never_oversubscribes(monkeypatch):
    monkeypatch.setattr(ut_check.os, "cpu_count", lambda: 4)
    assert ut_check._ut_job_workers(8) == 3
    assert ut_check._ut_job_workers(2) == 2
    monkeypatch.setattr(ut_check.os, "cpu_count", lambda: 1)
    assert ut_check._ut_job_workers(8) == 1


def test_summarize_shards_sums_pytest_tallies():
    got = ut_check._summarize_shards([
        "7450 passed, 2 failed, 10 skipped in 400.00s",
        "7449 passed, 1 failed, 5 skipped in 401.00s",
    ])
    assert got == "14899 passed, 3 failed, 15 skipped"


def _shard_setup(tmp_path, monkeypatch, files, per_file,
                 rc_by_file=None, timeout_files=None, shards=None,
                 lanes_parallel="0"):
    """Rig for the (lane, shard) fan-out: one fake pytest per shard."""
    repo = tmp_path / "ascend"
    repo.mkdir()
    vllm = tmp_path / "vllm"
    vllm.mkdir()
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("")

    monkeypatch.setattr(ut_check, "_collect_cpu_ut_files", lambda r: list(files))
    monkeypatch.setattr(ut_check, "_ensure_ut_venv",
                        lambda spec: (venv, str(py)))
    # Concurrency is the point; do not let a small CI box serialize it.
    monkeypatch.setattr(ut_check, "_ut_job_workers", lambda n: max(1, n))
    monkeypatch.setenv("MAIN2MAIN_UT_LANES_PARALLEL", lanes_parallel)
    if shards is None:
        monkeypatch.delenv("MAIN2MAIN_UT_SHARDS", raising=False)
    else:
        monkeypatch.setenv("MAIN2MAIN_UT_SHARDS", str(shards))

    seen: list[dict] = []

    def _fake_process(cmd, **kwargs):
        targets = [c for c in cmd if c.endswith(".py")]
        if timeout_files and any(t in timeout_files for t in targets):
            return -9, True, "partial\n"
        seen.append({"targets": targets, "cmd": cmd,
                     "timeout": kwargs.get("timeout"),
                     "env": kwargs.get("env", {})})
        out = "".join(per_file.get(t, "") for t in targets)
        rc = 1 if any((rc_by_file or {}).get(t) for t in targets) else 0
        return rc, False, out

    monkeypatch.setattr(ut_check, "_run_batch_process", _fake_process)
    return repo, vllm, venv, seen


def test_check_ut_shards_split_contiguously_and_splice_log(tmp_path,
                                                            monkeypatch):
    files = [f"tests/ut/test_{c}.py" for c in "abcd"]
    repo, vllm, venv, seen = _shard_setup(
        tmp_path, monkeypatch, files,
        {f: "1 passed in 0.01s\n" for f in files}, shards=2)

    result = check_ut(repo, vllm_path=vllm)

    assert result["violations"] == []
    assert len(seen) == 2
    assert seen[0]["targets"] == files[:2]
    assert seen[1]["targets"] == files[2:]
    assert "main: 2 passed across 2 shards" in result["detail"]
    assert "2-process batch, contiguous shards" in result["detail"]

    log_text = Path(result["log_path"]).read_text(encoding="utf-8")
    assert log_text.startswith("# pre_ci UT full log")
    # Deterministic splice: shard blocks in index order, never completion
    # order (a thread pool finishes them in any order).
    assert log_text.index("run: batch[s1/2]") < log_text.index(
        "run: batch[s2/2]")
    assert "##### [main] shard 2/2 #####" in log_text


def test_check_ut_shard_provenance_is_per_shard(tmp_path, monkeypatch):
    """A FAILED line naming ANOTHER shard's file is log prose, not a result.

    The mirror image of the phantom-node bug: validating against the whole
    batch's file list would let shard 2 re-report (or mis-attribute) a
    failure that only shard 1 ran.
    """
    files = ["tests/ut/test_a.py", "tests/ut/test_b.py",
             "tests/ut/test_c.py", "tests/ut/test_d.py"]
    repo, vllm, venv, seen = _shard_setup(
        tmp_path, monkeypatch, files,
        {f: "1 passed in 0.01s\n" for f in files}, shards=2)
    # Shard 2 (c, d) prints a failure line for shard 1's file.
    def _fake_process(cmd, **kwargs):
        targets = [c for c in cmd if c.endswith(".py")]
        seen.append({"targets": targets})
        if "tests/ut/test_c.py" in targets:
            return (0, False,
                    "1 passed in 0.01s\n"
                    "FAILED tests/ut/test_a.py::test_a - teardown log\n")
        return 0, False, "1 passed in 0.01s\n"
    monkeypatch.setattr(ut_check, "_run_batch_process", _fake_process)

    result = check_ut(repo, vllm_path=vllm)

    assert result["violations"] == []
    assert result["failed_nodes"] == []


def test_check_ut_one_red_shard_fails_the_batch(tmp_path, monkeypatch):
    files = ["tests/ut/test_a.py", "tests/ut/test_b.py",
             "tests/ut/test_c.py", "tests/ut/test_d.py"]
    outs = {f: "1 passed in 0.01s\n" for f in files}
    outs["tests/ut/test_c.py"] = (
        "0 passed, 1 failed in 0.9s\n"
        "FAILED tests/ut/test_c.py::test_c - AssertionError: boom\n")
    repo, vllm, venv, seen = _shard_setup(
        tmp_path, monkeypatch, files, outs,
        rc_by_file={"tests/ut/test_c.py": 1}, shards=2)

    result = check_ut(repo, vllm_path=vllm)

    assert len(result["violations"]) == 1
    assert result["violations"][0].splitlines()[0] == (
        "[main] FAILED tests/ut/test_c.py::test_c - AssertionError: boom")
    assert result["failed_nodes"] == ["tests/ut/test_c.py::test_c"]


def test_check_ut_timed_out_shard_blocks_but_does_not_stop_others(
        tmp_path, monkeypatch):
    files = ["tests/ut/test_a.py", "tests/ut/test_b.py",
             "tests/ut/test_c.py", "tests/ut/test_d.py"]
    repo, vllm, venv, seen = _shard_setup(
        tmp_path, monkeypatch, files,
        {f: "1 passed in 0.01s\n" for f in files},
        timeout_files={"tests/ut/test_c.py"}, shards=2)

    result = check_ut(repo, vllm_path=vllm)

    # The hung shard is blocking evidence, not silence (the old serial code
    # appended a detail line but returned violations=[] -> a green gate).
    assert any("TIMEOUT(1200s)" in v for v in result["violations"])
    # ... and the healthy shard still reported its tests.
    assert "main/batch[s1/2]: 1 passed in 0.01s" in result["detail"]


def test_check_ut_single_shard_log_is_legacy_shaped(tmp_path, monkeypatch):
    repo, vllm, venv, seen = _shard_setup(
        tmp_path, monkeypatch, ["tests/ut/test_a.py"],
        {"tests/ut/test_a.py": "1 passed in 0.01s\n"})

    result = check_ut(repo, vllm_path=vllm)

    log_text = Path(result["log_path"]).read_text(encoding="utf-8")
    assert log_text.startswith("# pre_ci UT full log\n# pytest cmd: ")
    assert "===== run: batch (exit=0) =====" in log_text
    assert "batch[s" not in log_text
    assert "[main] shard" not in log_text
    assert result["detail"].startswith(
        "UT clean (1 files, single-process batch)")


def test_check_ut_lanes_run_concurrently(tmp_path, monkeypatch):
    """Default: the main and release batches overlap.

    A barrier is the only positive proof of concurrency — serial execution
    breaks it after the timeout and every shard reports a harness error.
    """
    import threading

    repo = tmp_path / "ascend"
    repo.mkdir()
    vllm = tmp_path / "vllm"
    vllm.mkdir()
    release = tmp_path / "vllm-release"
    release.mkdir()
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("")

    monkeypatch.setattr(ut_check, "_collect_cpu_ut_files",
                        lambda r: ["tests/ut/test_a.py"])
    monkeypatch.setattr(ut_check, "_ensure_ut_venv",
                        lambda spec: (venv, str(py)))
    monkeypatch.setattr(ut_check, "_ut_job_workers", lambda n: max(1, n))
    monkeypatch.delenv("MAIN2MAIN_UT_LANES_PARALLEL", raising=False)
    monkeypatch.delenv("MAIN2MAIN_UT_SHARDS", raising=False)
    barrier = threading.Barrier(2)

    def _fake_process(cmd, **kwargs):
        barrier.wait(timeout=5)
        return 0, False, "1 passed in 0.01s\n"

    monkeypatch.setattr(ut_check, "_run_batch_process", _fake_process)

    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="0.28.0")

    assert result["violations"] == []
    log_text = Path(result["log_path"]).read_text(encoding="utf-8")
    assert "release-lane batch (VLLM_VERSION=0.28.0)" in log_text


def test_ut_lanes_parallel_switch(monkeypatch):
    monkeypatch.delenv("MAIN2MAIN_UT_LANES_PARALLEL", raising=False)
    assert ut_check._ut_lanes_parallel() is True
    monkeypatch.setenv("MAIN2MAIN_UT_LANES_PARALLEL", "0")
    assert ut_check._ut_lanes_parallel() is False


def test_check_ut_lanes_parallel_false_runs_serially(tmp_path, monkeypatch):
    """An explicit lanes_parallel=False overrides the env default and keeps
    the lanes one-at-a-time (the gate's serial confirmation path)."""
    import threading
    import time

    repo = tmp_path / "ascend"
    repo.mkdir()
    vllm = tmp_path / "vllm"
    vllm.mkdir()
    release = tmp_path / "vllm-release"
    release.mkdir()
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    py = venv / "bin" / "python"
    py.write_text("")

    monkeypatch.setattr(ut_check, "_collect_cpu_ut_files",
                        lambda r: ["tests/ut/test_a.py"])
    monkeypatch.setattr(ut_check, "_ensure_ut_venv",
                        lambda spec: (venv, str(py)))
    monkeypatch.setenv("MAIN2MAIN_UT_LANES_PARALLEL", "1")
    monkeypatch.delenv("MAIN2MAIN_UT_SHARDS", raising=False)
    lock = threading.Lock()
    state = {"active": 0, "peak": 0}

    def _fake_process(cmd, **kwargs):
        with lock:
            state["active"] += 1
            state["peak"] = max(state["peak"], state["active"])
        time.sleep(0.05)
        with lock:
            state["active"] -= 1
        return 0, False, "1 passed in 0.01s\n"

    monkeypatch.setattr(ut_check, "_run_batch_process", _fake_process)

    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="0.28.0", lanes_parallel=False)

    assert result["violations"] == []
    assert state["peak"] == 1
    assert result["lanes_parallel"] is False


def test_check_ut_blocking_nodes_union_both_lanes(tmp_path, monkeypatch):
    main_out = ("1 failed, 0 passed in 0.01s\n"
                "FAILED tests/ut/test_a.py::test_b - AssertionError: boom\n")
    release_out = ("1 failed, 0 passed in 0.01s\n"
                   "FAILED tests/ut/test_a.py::test_c - AssertionError: bang\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": main_out, "main_rc": 1,
         "release": release_out, "release_rc": 1})

    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="0.28.0")

    # failed_nodes stays main-only (existing contract); blocking_nodes is the
    # cross-lane union the gate's serial confirmation re-runs.
    assert result["failed_nodes"] == ["tests/ut/test_a.py::test_b"]
    assert result["blocking_nodes"] == [
        "tests/ut/test_a.py::test_b", "tests/ut/test_a.py::test_c"]
    assert result["blocking_unparsed"] == 0
    assert result["lanes_parallel"] is False


# --- release-lane requirements install (PR #22 hardening) -------------------
# Run 48621545587's last gate pass blocked on three structured-output nodes
# whose only defect was ``ModuleNotFoundError: lmformatenforcer``: the release
# lane imports the release tree's own deps, but the venv was built from the
# main tree.  The venv is --system-site-packages and shared by BOTH lanes, so
# the install has to be absent-only by default and must never downgrade a pin
# the main tree needs (v0.34.0 pins compressed-tensors==0.17.0 /
# xgrammar==0.2.8 / transformers<5.23.0 while main wants 0.20.1/0.2.9/<5.28.0).


def _release_req_rig(tmp_path, monkeypatch, common_txt, installed,
                     mode=None, rc=0, stderr=""):
    """Rig for the release-requirements installer: fake venv + fake pip."""
    venv = tmp_path / "venv"
    (venv / "bin").mkdir(parents=True)
    (venv / "bin" / "python").write_text("")
    release = tmp_path / "vllm-release"
    (release / "requirements").mkdir(parents=True)
    (release / "requirements" / "common.txt").write_text(
        common_txt, encoding="utf-8")
    monkeypatch.setattr(ut_check, "_installed_distributions",
                        lambda _p: dict(installed))
    if mode is None:
        monkeypatch.delenv("MAIN2MAIN_UT_RELEASE_INSTALL", raising=False)
    else:
        monkeypatch.setenv("MAIN2MAIN_UT_RELEASE_INSTALL", mode)
    calls: list[list[str]] = []

    def _fake_pip(_python, args):
        calls.append(list(args))
        return SimpleNamespace(returncode=rc, stdout="", stderr=stderr)

    monkeypatch.setattr(ut_check, "pip_install_with_fallback", _fake_pip)
    return venv, release, calls


def test_release_requirements_install_only_absent(tmp_path, monkeypatch):
    common = ("\n# release vllm common.txt\n"
              "lm-format-enforcer == 0.11.3\n"
              "outlines_core == 0.2.14\n"
              "typing_extensions >= 4.10\n"
              "mistral_common[image] >= 1.13.0\n"
              "transformers >= 5.16.1, < 5.23.0\n"
              "-r cuda.txt\n")
    venv, release, calls = _release_req_rig(
        tmp_path, monkeypatch, common,
        {"outlines-core": "0.2.14", "typing-extensions": "4.15.0",
         "mistral-common": "1.14.0", "transformers": "5.25.0"})

    summary = ut_check._install_missing_release_requirements(venv, release)

    # ONE pip call, for the one truly absent wheel.  The underscore-named
    # packages are satisfied: the probe keys are canonical, so the lookup must
    # canonicalize too (otherwise four satisfied packages re-pip every round,
    # and a network-less runner pays 2x180s for the privilege).  The default
    # mode leaves the installed transformers alone.
    assert calls == [["lm-format-enforcer==0.11.3"]]
    assert summary["installed"] == ["lm-format-enforcer==0.11.3"]
    assert summary["mode"] == "missing"
    assert summary["error"] == ""


def test_release_requirements_probe_failure_installs_nothing(
        tmp_path, monkeypatch):
    """``{}`` is a broken probe, not an empty venv."""
    venv, release, calls = _release_req_rig(
        tmp_path, monkeypatch, "lm-format-enforcer == 0.11.3\n", {})

    summary = ut_check._install_missing_release_requirements(venv, release)

    # Fail CLOSED: reading {} as "everything is missing" would install all
    # ~60 requirements — older pins included — into the shared venv.
    assert calls == []
    assert "probe returned nothing" in summary["error"]


def test_release_requirements_versions_mode_refuses_downgrades(
        tmp_path, monkeypatch):
    common = ("lm-format-enforcer == 0.11.3\n"
              "compressed-tensors == 0.17.0\n"
              "xgrammar == 0.2.8\n"
              "transformers >= 5.16.1, < 5.23.0\n"
              "setuptools >= 78.1.1, < 81.0.0\n"
              "typing_extensions >= 4.10\n")
    venv, release, calls = _release_req_rig(
        tmp_path, monkeypatch, common,
        {"lm-format-enforcer": "0.10.6", "compressed-tensors": "0.20.1",
         "xgrammar": "0.2.9", "transformers": "5.25.0",
         "setuptools": "82.0.0", "typing-extensions": "4.15.0"},
        mode="versions")

    summary = ut_check._install_missing_release_requirements(venv, release)

    # The legitimate upgrade (non-shared, release pin newer) is installed;
    # every main-lane pin the older release tree disagrees with is held back.
    assert calls == [["lm-format-enforcer==0.11.3"]]
    assert summary["installed"] == ["lm-format-enforcer==0.11.3"]
    held = " ".join(summary["skipped"])
    for name in ("compressed-tensors", "xgrammar", "transformers",
                 "setuptools"):
        assert name in held
    # ... and nothing was held back for a package the venv already satisfies.
    assert "typing-extensions" not in held


def test_release_requirements_off_and_mode_parsing(tmp_path, monkeypatch):
    for raw, want in (("0", "off"), ("off", "off"), ("no", "off"),
                      ("1", "versions"), ("versions", "versions"),
                      ("all", "versions"), ("junk", "missing")):
        monkeypatch.setenv("MAIN2MAIN_UT_RELEASE_INSTALL", raw)
        assert ut_check._ut_release_install_mode() == want
    monkeypatch.delenv("MAIN2MAIN_UT_RELEASE_INSTALL", raising=False)
    assert ut_check._ut_release_install_mode() == "missing"

    venv, release, calls = _release_req_rig(
        tmp_path, monkeypatch, "lm-format-enforcer == 0.11.3\n", {}, mode="0")
    summary = ut_check._install_missing_release_requirements(venv, release)
    assert calls == []
    assert summary["installed"] == []
    assert summary["error"] == ""


def test_release_requirements_pip_failure_is_reported(tmp_path, monkeypatch):
    venv, release, calls = _release_req_rig(
        tmp_path, monkeypatch, "lm-format-enforcer == 0.11.3\n",
        {"tqdm": "4.67.0"}, rc=1,
        stderr="ERROR: No matching distribution found for lm-format-enforcer")

    summary = ut_check._install_missing_release_requirements(venv, release)

    assert len(calls) == 1
    # Never raised, and never silent: the failure is evidence, not a bare
    # ModuleNotFoundError two lanes later.
    assert "rc=1" in summary["error"]
    assert "No matching distribution" in summary["error"]
    assert summary["installed"] == []


def test_release_requirements_timeout_is_reported(tmp_path, monkeypatch):
    venv, release, _calls = _release_req_rig(
        tmp_path, monkeypatch, "lm-format-enforcer == 0.11.3\n",
        {"tqdm": "4.67.0"})

    def _boom(*_a, **_k):
        raise ut_check.subprocess.TimeoutExpired("pip", 180)

    monkeypatch.setattr(ut_check, "pip_install_with_fallback", _boom)

    summary = ut_check._install_missing_release_requirements(venv, release)

    assert "timed out" in summary["error"]


def test_check_ut_surfaces_release_install_in_detail(tmp_path, monkeypatch):
    repo, vllm, release, _seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": "1 passed in 0.01s\n", "release": "1 passed in 0.01s\n"})
    monkeypatch.setattr(
        ut_check, "_install_missing_release_requirements",
        lambda _py, _rel: {"mode": "missing",
                           "installed": ["lm-format-enforcer==0.11.3"],
                           "skipped": [], "error": ""})

    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="v0.34.0")

    assert result["release_install"]["installed"] == [
        "lm-format-enforcer==0.11.3"]
    assert "release deps installed: lm-format-enforcer==0.11.3" in (
        result["detail"])


def test_check_ut_reports_failed_release_install(tmp_path, monkeypatch):
    repo, vllm, release, _seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": "1 passed in 0.01s\n", "release": "1 passed in 0.01s\n"})
    monkeypatch.setattr(
        ut_check, "_install_missing_release_requirements",
        lambda _py, _rel: {"mode": "missing", "installed": [], "skipped": [],
                           "error": "pip install failed (rc=1): offline"})

    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="v0.34.0")

    assert "release deps NOT installed" in result["detail"]
    assert "rc=1" in result["detail"]


# --- cross-run environment-shaped baseline (2026-12-15) ----------------------
# The per-run snapshot (base_ut_failures.json) only knows what reproduced at
# kickoff; a flaky env failure (proxy `probe` import, engram MagicMock dtype)
# flips between "baseline-matched" and "new" from run to run.  The checked-in
# env baseline pins node/file + kind + SIGNATURE so the same shape stays
# exempt across runs while a different message on the same node still blocks.

def test_load_main_env_baseline_from_file(tmp_path, monkeypatch):
    env_file = tmp_path / "env.json"
    env_file.write_text(json.dumps({"excluded": [
        {"node": "tests/ut/a.py", "kind": "TypeError",
         "signature": "'MagicMock' and 'int'"}]}))
    monkeypatch.setattr(ut_check, "_MAIN_UT_ENV_BASELINE_FILE", env_file)
    assert ut_check._main_env_baseline_entries() == [
        {"node": "tests/ut/a.py", "kind": "TypeError",
         "signature": "'MagicMock' and 'int'"}]
    # Missing/unreadable → empty, never an exception.
    monkeypatch.setattr(ut_check, "_MAIN_UT_ENV_BASELINE_FILE",
                        tmp_path / "nope.json")
    assert ut_check._main_env_baseline_entries() == []
    # Env kill switch.
    monkeypatch.setenv("MAIN2MAIN_UT_ENV_BASELINE", "0")
    assert ut_check._main_env_baseline_entries() == []


def test_env_baseline_matches_signature_and_kind():
    entries = [{"node": "tests/ut/proxy/test_proxy.py",
                "kind": "AssertionError",
                "signature": "Could not import module \"probe\""}]
    blob = ('FAILED tests/ut/proxy/test_proxy.py::test_restart - '
            'AssertionError: first line\n'
            'ERROR: Error loading ASGI app. Could not import module "probe".')
    assert ut_check._env_baseline_matches(
        "tests/ut/proxy/test_proxy.py::test_restart", blob, entries)
    # Whole-file key matches any node of that file.
    assert ut_check._env_baseline_matches(
        "tests/ut/proxy/test_proxy.py::test_other", blob, entries)


def test_env_baseline_signature_mismatch_blocks():
    entries = [{"node": "tests/ut/models/test_engram.py", "kind": "TypeError",
                "signature": "'MagicMock' and 'int'"}]
    blob = ("FAILED tests/ut/models/test_engram.py::test_x - TypeError: "
            "unsupported operand type(s)")
    assert not ut_check._env_baseline_matches(
        "tests/ut/models/test_engram.py::test_x", blob, entries)


def test_env_baseline_kind_mismatch_blocks():
    entries = [{"node": "tests/ut/models/test_engram.py", "kind": "TypeError",
                "signature": "'MagicMock' and 'int'"}]
    blob = ("FAILED tests/ut/models/test_engram.py::test_x - ValueError: "
            "'MagicMock' and 'int'")
    assert not ut_check._env_baseline_matches(
        "tests/ut/models/test_engram.py::test_x", blob, entries)


def test_check_ut_env_baseline_exempts(tmp_path, monkeypatch):
    fail = ("1 failed, 0 passed in 0.01s\n"
            "FAILED tests/ut/test_a.py::test_b - AssertionError: "
            "Could not import module \"probe\".\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": fail, "release": "1 passed in 0.01s\n"})
    env_file = tmp_path / "main_ut_env_baseline.json"
    env_file.write_text(json.dumps({"excluded": [
        {"node": "tests/ut/test_a.py", "kind": "AssertionError",
         "signature": "Could not import module \"probe\""}]}))
    monkeypatch.setattr(ut_check, "_MAIN_UT_ENV_BASELINE_FILE", env_file)
    result = check_ut(repo, vllm_path=vllm)
    # Signature-matched env failure: reported in detail, never blocks.
    assert result["violations"] == []
    assert "baseline-matched" in result["detail"]
    assert result["failed_nodes"] == ["tests/ut/test_a.py::test_b"]


def test_check_ut_env_baseline_signature_mismatch_blocks(
        tmp_path, monkeypatch):
    # Same node, same kind, DIFFERENT message — a real regression must not
    # ride the env baseline.
    fail = ("1 failed, 0 passed in 0.01s\n"
            "FAILED tests/ut/test_a.py::test_b - AssertionError: "
            "worker died on port bind.\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": fail, "release": "1 passed in 0.01s\n"})
    env_file = tmp_path / "main_ut_env_baseline.json"
    env_file.write_text(json.dumps({"excluded": [
        {"node": "tests/ut/test_a.py", "kind": "AssertionError",
         "signature": "Could not import module \"probe\""}]}))
    monkeypatch.setattr(ut_check, "_MAIN_UT_ENV_BASELINE_FILE", env_file)
    result = check_ut(repo, vllm_path=vllm)
    assert any("test_a.py::test_b" in v for v in result["violations"])


def test_check_ut_env_baseline_kind_mismatch_blocks(tmp_path, monkeypatch):
    fail = ("1 failed, 0 passed in 0.01s\n"
            "FAILED tests/ut/test_a.py::test_b - ValueError: "
            "Could not import module \"probe\".\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": fail, "release": "1 passed in 0.01s\n"})
    env_file = tmp_path / "main_ut_env_baseline.json"
    env_file.write_text(json.dumps({"excluded": [
        {"node": "tests/ut/test_a.py", "kind": "AssertionError",
         "signature": "Could not import module \"probe\""}]}))
    monkeypatch.setattr(ut_check, "_MAIN_UT_ENV_BASELINE_FILE", env_file)
    result = check_ut(repo, vllm_path=vllm)
    assert any("test_a.py::test_b" in v for v in result["violations"])


def test_check_ut_env_baseline_disabled_blocks(tmp_path, monkeypatch):
    fail = ("1 failed, 0 passed in 0.01s\n"
            "FAILED tests/ut/test_a.py::test_b - AssertionError: "
            "Could not import module \"probe\".\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": fail, "release": "1 passed in 0.01s\n"})
    env_file = tmp_path / "main_ut_env_baseline.json"
    env_file.write_text(json.dumps({"excluded": [
        {"node": "tests/ut/test_a.py", "kind": "AssertionError",
         "signature": "Could not import module \"probe\""}]}))
    monkeypatch.setattr(ut_check, "_MAIN_UT_ENV_BASELINE_FILE", env_file)
    monkeypatch.setenv("MAIN2MAIN_UT_ENV_BASELINE", "0")
    result = check_ut(repo, vllm_path=vllm)
    assert any("test_a.py::test_b" in v for v in result["violations"])


def test_check_ut_env_baseline_exempts_release_lane(tmp_path, monkeypatch):
    # Main lane green, release lane reproduces the env shape: the release
    # lane must be exempted by the cross-run env baseline even though the
    # main lane never failed (nothing to inherit).
    fail = ("1 failed, 0 passed in 0.01s\n"
            "FAILED tests/ut/test_a.py::test_b - AssertionError: "
            "Could not import module \"probe\".\n")
    repo, vllm, release, seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": "1 passed in 0.01s\n", "release": fail})
    env_file = tmp_path / "main_ut_env_baseline.json"
    env_file.write_text(json.dumps({"excluded": [
        {"node": "tests/ut/test_a.py", "kind": "AssertionError",
         "signature": "Could not import module \"probe\""}]}))
    monkeypatch.setattr(ut_check, "_MAIN_UT_ENV_BASELINE_FILE", env_file)
    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="v0.34.0")
    assert result["violations"] == []
    assert "baseline-matched" in result["detail"]


# --- fixed-port orphan cleanup (run 50227678329) ---------------------------
# The main lane left a uvicorn/proxy worker bound to 127.0.0.1:19181; the
# release lane's 8 layerwise-proxy setups then died with Address already in
# use in both the serial confirmation and the reduced round.  The flow-side
# guards are (1) each pytest batch runs in its own process session and its
# group is killed on every exit path, and (2) the coordinator sweeps the
# fixed proxy ports between lane groups.

def test_in_use_ports_from_text():
    log = ("ERROR: [Errno 98] Address already in use\n"
           "http://127.0.0.1:19181/healthcheck\n")
    assert ut_check._in_use_ports_from_text(log) == {19181}
    assert ut_check._in_use_ports_from_text("1 passed in 0.01s\n") == set()


def test_ut_fixed_ports_env_adds_and_disables(monkeypatch):
    monkeypatch.delenv("MAIN2MAIN_UT_FIXED_PORTS", raising=False)
    assert ut_check._ut_fixed_ports() == list(ut_check._UT_FIXED_PORTS)
    monkeypatch.setenv("MAIN2MAIN_UT_FIXED_PORTS", "19201, 19202")
    assert 19201 in ut_check._ut_fixed_ports()
    assert 19202 in ut_check._ut_fixed_ports()
    assert 19181 in ut_check._ut_fixed_ports()
    monkeypatch.setenv("MAIN2MAIN_UT_FIXED_PORTS", "0")
    assert ut_check._ut_fixed_ports() == []


def test_port_cleanup_kills_matching_owner_and_skips_protected(monkeypatch):
    """The coordinator cleanup only kills matching proxy owners."""
    monkeypatch.setattr(ut_check, "_ut_port_cleanup_enabled", lambda: True)
    monkeypatch.setattr(ut_check, "_port_cleanup_supported", lambda: True)
    monkeypatch.setattr(ut_check, "_listening_inodes_for_ports",
                        lambda ports: {"101": 19181, "102": 19181})
    monkeypatch.setattr(ut_check, "_pids_holding_inodes",
                        lambda inodes: {111: {19181}, 222: {19181}})
    monkeypatch.setattr(ut_check, "_ancestor_pids", lambda: {111})
    monkeypatch.setattr(ut_check, "_ut_port_owner_cmdline",
                        lambda pid, repo: (True, f"python -m uvicorn {pid}"))
    killed = []
    monkeypatch.setattr(ut_check, "_terminate_ut_port_owner",
                        lambda pid: killed.append(pid) or "terminated")
    monkeypatch.setattr(ut_check, "_port_released", lambda port: True)

    records = ut_check._free_fixed_ut_ports(repo=Path("."), phase="after-main")

    assert killed == [222]
    assert any(r["pid"] == 111 and r["action"] == "skipped-protected"
               for r in records)
    assert any(r["pid"] == 222 and r["action"] == "terminated"
               for r in records)


def test_port_cleanup_leaves_unrecognized_process(monkeypatch):
    monkeypatch.setattr(ut_check, "_ut_port_cleanup_enabled", lambda: True)
    monkeypatch.setattr(ut_check, "_port_cleanup_supported", lambda: True)
    monkeypatch.setattr(ut_check, "_listening_inodes_for_ports",
                        lambda ports: {"101": 19181})
    monkeypatch.setattr(ut_check, "_pids_holding_inodes",
                        lambda inodes: {333: {19181}})
    monkeypatch.setattr(ut_check, "_ancestor_pids", lambda: set())
    monkeypatch.setattr(ut_check, "_ut_port_owner_cmdline",
                        lambda pid, repo: (False, "other-daemon --serve"))
    killed = []
    monkeypatch.setattr(ut_check, "_terminate_ut_port_owner",
                        lambda pid: killed.append(pid) or "terminated")

    records = ut_check._free_fixed_ut_ports(repo=None, phase="after-main")

    assert killed == []
    assert records[0]["action"] == "skipped-unrecognized"


def test_port_cleanup_skips_when_disabled_or_unsupported(monkeypatch):
    monkeypatch.setattr(ut_check, "_ut_port_cleanup_enabled", lambda: False)
    assert ut_check._free_fixed_ut_ports() == []
    monkeypatch.setattr(ut_check, "_ut_port_cleanup_enabled", lambda: True)
    monkeypatch.setattr(ut_check, "_port_cleanup_supported", lambda: False)
    assert ut_check._free_fixed_ut_ports() == []


def test_check_ut_cleans_leaked_ports_between_serial_lanes(
        tmp_path, monkeypatch):
    main_out = ("1 passed in 0.01s\n"
                "ERROR: [Errno 98] Address already in use "
                "http://127.0.0.1:19222/health\n")
    repo, vllm, release, _seen = _dual_lane_setup(
        tmp_path, monkeypatch,
        {"main": main_out, "main_rc": 0,
         "release": "1 passed in 0.01s\n"})
    monkeypatch.setattr(ut_check, "_ut_port_cleanup_enabled", lambda: True)
    monkeypatch.setattr(ut_check, "_port_cleanup_supported", lambda: True)
    calls = []

    def _fake_free(repo=None, extra_ports=None, phase=""):
        calls.append((phase, sorted(extra_ports or [])))
        if phase == "after-main":
            return [{"phase": phase, "port": [19181], "pid": 42,
                     "cmdline": "python -m uvicorn", "action": "terminated"}]
        return []

    monkeypatch.setattr(ut_check, "_free_fixed_ut_ports", _fake_free)

    result = check_ut(repo, vllm_path=vllm, vllm_release_path=release,
                      release_tag="v0.35.0")

    assert result["violations"] == []
    # Fan-out pre-sweep, between the serialized lanes, and after the last
    # lane so the orphan cannot leak into the next gate round.
    assert [phase for phase, _ in calls] == [
        "before-fanout", "after-main", "after-0.35.0"]
    # The address-in-use port from main's log is added to the sweep even
    # though it is not in the built-in fixed list.
    assert calls[1] == ("after-main", [19222])
    assert "cleared 1 leftover proxy process(es) on port(s) 19181" \
        in result["detail"]
    assert result["port_cleanup"][0]["pid"] == 42


def test_run_batch_process_captures_output_and_timeout(tmp_path):
    out_p = tmp_path / "out.txt"
    err_p = tmp_path / "err.txt"
    code, timed_out, out = ut_check._run_batch_process(
        [sys.executable, "-c",
         "import sys; print('hello'); print('err', file=sys.stderr)"],
        cwd=str(tmp_path), env=dict(os.environ), timeout=15,
        out_path=out_p, err_path=err_p)
    assert code == 0
    assert timed_out is False
    assert "hello" in out and "err" in out

    code, timed_out, _out = ut_check._run_batch_process(
        [sys.executable, "-c", "import time; time.sleep(30)"],
        cwd=str(tmp_path), env=dict(os.environ), timeout=1.0,
        out_path=out_p, err_path=err_p)
    assert timed_out is True
    assert code != 0
