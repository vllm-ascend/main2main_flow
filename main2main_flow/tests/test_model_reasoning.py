# SPDX-License-Identifier: Apache-2.0
"""Check the actual OpenCode arguments without invoking a model."""

import json
import subprocess
from types import SimpleNamespace

import pytest

from main2main_flow.scripts.agent import opencode_adapter as adapter
from main2main_flow.scripts.agent import reasoning


MODEL = "deepseek/deepseek-v4.1-flash"
HELP = "--auto --model provider/model#variant"


@pytest.fixture(autouse=True)
def clean(monkeypatch):
    reasoning._catalog.cache_clear()
    for name in ("MAIN2MAIN_REASONING_EFFORT", "SKIP_AI_ANALYSIS",
                 *adapter._ROLE_MODEL_ENVS.values(), "MAIN2MAIN_MODEL_REVIEW"):
        monkeypatch.delenv(name, raising=False)
    yield
    reasoning._catalog.cache_clear()


def _mock_cli(monkeypatch, records):
    calls = []

    def run(cmd, **kwargs):
        calls.append(cmd)
        if cmd[1:] == ["run", "--help"]:
            output = HELP
        elif cmd[1:] == ["models"]:
            output = MODEL
        else:
            assert cmd[1:5] == ["api", "GET", "/api/model", "--header"]
            assert cmd[5] == f"x-opencode-directory:{kwargs['cwd']}"
            output = json.dumps({"data": records})
        return subprocess.CompletedProcess(cmd, 0, output, "")

    monkeypatch.setattr(reasoning.subprocess, "run", run)
    return calls


def test_startup_and_launch_use_the_same_project_catalog(monkeypatch, capsys):
    monkeypatch.setattr(adapter, "_DEFAULT_MODEL", MODEL)
    monkeypatch.setenv("MAIN2MAIN_MODEL_FIX", "gateway/acme/chat")
    monkeypatch.setenv("MAIN2MAIN_MODEL_REVIEW", MODEL)
    calls = _mock_cli(monkeypatch, [
        {"providerID": "deepseek", "id": MODEL.split("/")[1],
         "variants": [{"id": "high"}, {"id": "max"}, {"id": "low"}]},
        {"providerID": "gateway", "id": "acme/chat",
         "variants": [{"id": "xhigh"}, {"id": "max", "disabled": True}]},
    ])
    adapter.prepare_reasoning()
    log = capsys.readouterr().err
    assert f"{MODEL} reasoning=max" in log
    assert "gateway/acme/chat reasoning=xhigh" in log
    started = []

    def popen(cmd, **kwargs):
        started.append(cmd)
        return SimpleNamespace(stdout=iter(()), returncode=0, wait=lambda **kw: 0)

    monkeypatch.setattr(adapter.subprocess, "Popen", popen)
    adapter._run_once("test", None, None, None, "session", model=MODEL)
    assert started[0][4:] == ["--model", MODEL + "#max", "--auto", "--session", "session", "--", "test"]
    assert reasoning.model_args("gateway/acme/chat", HELP) == ["--model", "gateway/acme/chat#xhigh"]
    assert sum(cmd[1] == "api" for cmd in calls) == 1
    assert sum(cmd[1] == "models" for cmd in calls) == 1


def test_v1_uses_variant_flag(monkeypatch):
    data = {"variants": {"max": {"disabled": True}, "xhigh": {"enabled": False},
                         "low": {}, "high": {}, "fast": {}}}
    output = "irrelevant/other\n{}\n" + MODEL + "\n" + json.dumps(data, indent=2) + "\n"

    def run(cmd, **kw):
        assert cmd == ["opencode", "models", "--verbose"]
        return subprocess.CompletedProcess(cmd, 0, output)

    monkeypatch.setattr(reasoning.subprocess, "run", run)
    assert reasoning.model_args(MODEL, "--variant") == ["--model", MODEL, "--variant", "high"]


def test_unlisted_wrong_provider_and_disabled_models_keep_default(monkeypatch):
    _mock_cli(monkeypatch, [
        {"providerID": "gateway", "id": MODEL.split("/")[1], "variants": [{"id": "max"}]},
        {"providerID": "a", "id": "b", "enabled": False, "variants": [{"id": "high"}]},
        {"providerID": "a", "id": "c", "variants": [{"id": "fast"}, {"id": "none"}]},
    ])
    for name in (MODEL, "a/b", "a/c"):
        assert reasoning.model_args(name, HELP) == ["--model", name]


def test_pinned_model_and_defaults(monkeypatch):
    calls = _mock_cli(monkeypatch, [])
    assert reasoning.model_args(MODEL + "#low", HELP) == ["--model", MODEL + "#low"]
    assert reasoning.model_args(MODEL, "--auto") == ["--model", MODEL]
    monkeypatch.setenv("MAIN2MAIN_REASONING_EFFORT", "default")
    assert reasoning.model_args(MODEL, HELP) == ["--model", MODEL]
    monkeypatch.setenv("SKIP_AI_ANALYSIS", "true")
    adapter.prepare_reasoning()
    assert not calls


def test_explicit_preference_never_silently_increases(monkeypatch):
    _mock_cli(monkeypatch, [{"providerID": "deepseek", "id": MODEL.split("/")[1],
                            "variants": [{"id": "low"}, {"id": "max"}]}])
    monkeypatch.setenv("MAIN2MAIN_REASONING_EFFORT", "low")
    assert reasoning.model_args(MODEL, HELP) == ["--model", MODEL + "#low"]
    monkeypatch.setenv("MAIN2MAIN_REASONING_EFFORT", "medium")
    assert reasoning.model_args(MODEL, HELP) == ["--model", MODEL]


@pytest.mark.parametrize("failure", ["timeout", "invalid", "error"])
def test_unavailable_metadata_is_nonfatal_and_private(monkeypatch, capsys, failure):
    def run(cmd, **kwargs):
        if failure == "timeout":
            raise subprocess.TimeoutExpired(cmd, 15, output="private")
        if failure == "error":
            raise subprocess.CalledProcessError(1, cmd, stderr="private")
        return subprocess.CompletedProcess(cmd, 0, "private")

    monkeypatch.setattr(reasoning.subprocess, "run", run)
    assert reasoning.model_args(MODEL, HELP) == ["--model", MODEL]
    assert "private" not in capsys.readouterr().err
