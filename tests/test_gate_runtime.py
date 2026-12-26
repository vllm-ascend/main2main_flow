# SPDX-License-Identifier: Apache-2.0
"""Local E2E must use the verified checkout after a partial rollback."""

import os

import pytest

from main2main_flow.scripts.utils import run_tests as rt


@pytest.fixture
def checkout(tmp_path, monkeypatch):
    source = tmp_path / "verified"
    installed = tmp_path / "other"
    ascend = tmp_path / "ascend"
    ascend.mkdir()
    for root in (source, installed):
        (root / "vllm").mkdir(parents=True)
        (root / "vllm/__init__.py").touch()
    (source / "vllm/example_connector.py").touch()
    # Run 51880470548: upstream's regular tools package hides Ascend's
    # namespace package even if Ascend comes first on sys.path.
    (source / "tools").mkdir()
    (source / "tools/__init__.py").touch()
    (ascend / "tools").mkdir()
    (ascend / "tools/send_mm_request.py").touch()
    (installed / "vllm/connector.py").touch()
    (installed / "inherited_dependency.py").touch()
    monkeypatch.setenv("PYTHONPATH", str(installed))
    monkeypatch.setenv("ASCEND_RT_VISIBLE_DEVICES", "0,1")
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    monkeypatch.delenv("PYTEST_ADDOPTS", raising=False)
    monkeypatch.delenv("MAIN2MAIN_TEST_SCHEDULER", raising=False)
    return dict(vllm_path=source, vllm_commit="verified", ascend_path=ascend,
                ascend_commit="adapted", test_cases=["test_connector.py"],
                log_dir=tmp_path, skip_setup=True)


@pytest.mark.parametrize("scheduler", ["rolling", "rounds"])
def test_local_gate_prefers_verified_checkout(checkout, scheduler):
    original = os.environ["PYTHONPATH"]
    (checkout["ascend_path"] / "test_connector.py").write_text(
        "import inherited_dependency\n"
        "import vllm.example_connector\n"
        "import tools.send_mm_request\n"
        "def test_connector(): pass\n"
    )
    result = rt.run_tests(**checkout, use_vllm_source=True, scheduler=scheduler)
    assert result["suite_results"]["test_connector.py"]["run_suite_exit_code"] == 0
    assert os.environ["PYTHONPATH"] == original


def test_release_smoke_keeps_its_own_pythonpath(checkout):
    (checkout["ascend_path"] / "test_connector.py").write_text(
        "import vllm.connector\n"
        "def test_connector(): pass\n"
    )
    result = rt.run_tests(**checkout)
    assert result["suite_results"]["test_connector.py"]["run_suite_exit_code"] == 0


def test_preflight_rejects_shadowed_checkout(checkout):
    ascend = checkout["ascend_path"]
    (ascend / "test_connector.py").touch()
    (ascend / "vllm.py").touch()  # pytest's cwd takes priority over PYTHONPATH
    with pytest.raises(rt.RunTestsError, match="Expected vLLM"):
        rt.run_tests(**checkout, use_vllm_source=True)
