# Copyright (c) 2026 vLLM Ascend contributors. Apache-2.0.
"""Fix-chain tests for the main2main PR maintenance commands."""

import json
import subprocess

import pytest

import main2main_flow.scripts.utils.pr_ci_monitor as monitor
from main2main_flow.pr_maintenance import agent, fix


def pull(**changes):
    payload = {
        "state": "open",
        "labels": [{"name": "main2main"}],
        "user": {"login": "submitter-dev"},
        "head": {"repo": {"full_name": "submitter-dev/vllm-ascend"}, "ref": "main2main_auto", "sha": "abc"},
        "draft": True,
        "mergeable": False,
        "mergeable_state": "dirty",
    }
    return payload | changes


class _AgentResult:
    returncode = 0
    stdout = ""
    stderr = ""


@pytest.fixture(autouse=True)
def _clean_pre_rebase(monkeypatch):
    """Default every apply-stage test to a clean, unmoved pre-rebase.

    The real pre-rebase is network git; the tests that care about it replace
    this stub with their own ``monkeypatch.setattr`` (a test's own patch is
    applied later and wins).
    """
    monkeypatch.setattr(
        fix, "pre_rebase",
        lambda ws: {"ok": True, "mode": "clean", "moved": False,
                    "base_sha": "f" * 40, "conflicts": [], "rounds": 0,
                    "head": "n" * 40},
    )


def check(name, conclusion, run_id, job_id, status="completed"):
    return {
        "name": name,
        "status": status,
        "conclusion": conclusion,
        "details_url": f"https://github.com/vllm-project/vllm-ascend/actions/runs/{run_id}/job/{job_id}",
    }


PRECOMMIT_LOG = "feature.py:1:8: F401 [*] unused import\n- Hook id: ruff\n"
E2E_LOG = (
    "From https://github.com/vllm-project/vllm\n"
    " * tag v0.34.0 -> FETCH_HEAD\n"
    "=== TEST SUMMARY ===\n"
    "  FAILED: tests/e2e/foo.py::test_bar\n"
    "    log: /tmp/selected-tests-910b4-2card/1-e2e_foo.py__test_bar.log\n"
    "  FAILED: tests/ut/test_baz.py\n"
    "  PASSED: tests/e2e/other.py\n"
    "1 failed, 2 passed\n"
    "FAILED tests/e2e/foo.py::test_bar - assert False\n"
)
# The real selected-tests log: `run_selected_tests.sh` runs
# `pytest -sv --color=yes`, so every marker is wrapped in ANSI SGR sequences.
ANSI_FAILED_LOG = (
    "From https://github.com/vllm-project/vllm\n"
    " * commit 978ffa43bafcb845155318edb792259d56d09106 -> FETCH_HEAD\n"
    "\x1b[36m\x1b[1m==================== short test summary info ====================\x1b[0m\n"
    "\x1b[31mFAILED\x1b[0m tests/ut/models/test_hybrid_block_size_contract.py::"
    "\x1b[1mtest_qwen38_27b_mamba_state_page_size[1-3207168]\x1b[0m - "
    "AttributeError: 'types.SimpleNamespace' object has no attribute 'use_replayssm'\n"
    "\x1b[31m==== \x1b[31m\x1b[1m1 failed\x1b[0m, \x1b[32m28178 passed\x1b[0m"
    "\x1b[31m in 593.02s\x1b[0m\x1b[31m ====\x1b[0m\n"
)


# --- Pure helpers ---


def test_parse_details_url():
    url = "https://github.com/vllm-project/vllm-ascend/actions/runs/47506224546/job/135641197647"
    assert fix._parse_details_url(url) == ("47506224546", "135641197647")
    assert fix._parse_details_url("") == ("", "")
    assert fix._parse_details_url(None) == ("", "")


def test_sanitize_target_mirrors_run_selected_tests_sh():
    # run_selected_tests.sh: strip "tests/", strip a trailing ".py", then
    # every character outside [a-zA-Z0-9_.-] — including "/" — becomes one
    # underscore, so the log name is always a flat file name.
    assert fix._sanitize_target("tests/e2e/foo.py::test_bar") == "e2e_foo.py__test_bar"
    assert fix._sanitize_target("tests/ut/test_baz.py") == "ut_test_baz"
    assert fix._sanitize_target("tests/e2e/foo.py") == "e2e_foo"


def test_extract_failed_targets_reads_both_channels_and_dedups():
    text = E2E_LOG + "FAILED tests/ut/test_qux.py::test_n\nFAILED some/other/target.py\n"
    assert fix._extract_failed_targets(text) == [
        "tests/e2e/foo.py::test_bar",
        "tests/ut/test_baz.py",
        "tests/ut/test_qux.py::test_n",
    ]


def test_extract_failed_targets_reads_collection_errors_as_file_targets():
    # PR 25714: 17 files died at import (23 ERROR lines, no FAILED lines of
    # their own), so the scan routed zero targets for them.  The fix then
    # restored the imports and 7 previously-unrun tests went red only in
    # the pushed head's full batch — the round had "completed" verified.
    # A nodeless ERROR line has no case granularity: the FILE is the
    # target, and a node-bearing ERROR (setup/teardown) keeps its node.
    text = (
        "=== short test summary info ===\n"
        "FAILED tests/ut/models/test_qwen4_exp_cache_config.py::test_layers - assert False\n"
        "ERROR tests/ut/models/test_qwen4_exp_cache_config.py"
        " - ImportError: cannot import name 'HISPARSE_RESIDENT_SUFFIX'\n"
        "ERROR tests/ut/worker/test_attn_utils_v2.py\n"
        "ERROR tests/ut/core/test_a.py::test_setup_died - Exception: boom\n"
        "ERROR some/other/thing.py - whatever\n"
    )
    assert fix._extract_failed_targets(text) == [
        "tests/ut/models/test_qwen4_exp_cache_config.py::test_layers",
        "tests/ut/models/test_qwen4_exp_cache_config.py",
        "tests/ut/worker/test_attn_utils_v2.py",
        "tests/ut/core/test_a.py::test_setup_died",
    ]


def test_extract_failed_targets_routes_new_codeql_findings_as_file_targets():
    # PR 26608: the CodeQL gate failed on ONE new finding; the log matched
    # neither a pytest nor a mypy signature, so the scan read zero targets
    # and the (deterministic) failure was classified infra and "repaired"
    # with a rerun that reproduced it byte-identically.  Only NEW findings
    # block the gate, so only their files become targets — pre-existing
    # ones are the base's, tolerated by the gate itself.
    text = (
        "Run gate=base-scripts/.github/workflows/scripts/codeql_gate.py\n"
        "CodeQL finding (pre-existing on base): py/bind-socket-all-network-interfaces"
        " at vllm_ascend/distributed/eplb/placement.py:233 - Binding a socket to all interfaces\n"
        "CodeQL finding (new): py/bind-socket-all-network-interfaces at"
        " tests/ut/distributed/ascend_store/test_request_lifecycle.py:730 -"
        " Binding a socket to all interfaces (using [''](1)) is a security risk.\n"
        "CodeQL finding (pre-existing on base): py/full-ssrf at tests/ut/x.py:736 - ...\n"
        "Error: CodeQL alert introduced by this PR: Binding a socket to all interfaces\n"
        "Error: 1 new CodeQL alert(s) introduced by this PR; fix the flagged code or suppress with justification.\n"
    )
    assert fix._extract_failed_targets(text) == [
        "tests/ut/distributed/ascend_store/test_request_lifecycle.py"]


def test_extract_failed_targets_survives_the_colored_collection_error():
    # The real a9450873 cpu-ut log: the runner prints the colored short
    # summary with possible leading whitespace, and a job whose ONLY
    # failures are collection errors must still yield targets — otherwise
    # the blind-content refusal fires on evidence the fix could verify.
    text = (
        "\x1b[36m\x1b[1m==================== short test summary info ====================\x1b[0m\n"
        "  \x1b[31mERROR\x1b[0m tests/ut/models/test_qwen4_exp_cache_config.py"
        " - ImportError: cannot import name 'HISPARSE_RESIDENT_SUFFIX'\n"
        "  \x1b[31m==== \x1b[31m\x1b[1m0 failed\x1b[0m, \x1b[32m25565 passed\x1b[0m,"
        " \x1b[31m\x1b[1m23 errors\x1b[0m\x1b[31m in 351.28s\x1b[0m\x1b[31m ====\x1b[0m\n"
    )
    assert fix._extract_failed_targets(text) == ["tests/ut/models/test_qwen4_exp_cache_config.py"]


def test_extract_failed_targets_survives_the_colored_ci_log():
    # PR 24841: pytest runs with --color=yes, so `^FAILED` never matched and
    # the round produced zero targets -> verify skipped -> unverified push.
    assert fix._extract_failed_targets(ANSI_FAILED_LOG) == [
        "tests/ut/models/test_hybrid_block_size_contract.py::test_qwen38_27b_mamba_state_page_size[1-3207168]"
    ]


def test_extract_failed_targets_survives_the_gh_line_prefix():
    # The proxied log download falls back to `gh run view --job --log`, which
    # prefixes every line with "<job>\t<step>\t<timestamp> " (cli/cli#13687).
    # That is what round 1 of PR 24841 actually read: 15.5 MB, three FAILED
    # lines, zero parsed targets -> the scan refused its own evidence.
    prefixed = "".join(
        f"cpu-ut (vllm@978ffa43) / cpu-ut card-(part 1-1)\trun-selected-tests\t2026-12-07T16:20:00.1234567Z {line}\n"
        for line in ANSI_FAILED_LOG.splitlines()
    )
    assert fix._extract_failed_targets(prefixed) == [
        "tests/ut/models/test_hybrid_block_size_contract.py::test_qwen38_27b_mamba_state_page_size[1-3207168]"
    ]
    checkout = (
        "cpu-ut\tCheckout vllm\t2026-12-07T16:20:00Z From https://github.com/vllm-project/vllm\n"
        "cpu-ut\tCheckout vllm\t2026-12-07T16:20:00Z  * commit 978ffa43bafcb845155318edb792259d56d09106"
        " -> FETCH_HEAD\n"
    )
    assert fix._extract_vllm_ref(checkout) == "978ffa43bafcb845155318edb792259d56d09106"


def test_extract_failed_targets_parses_the_rs_collection_error_header():
    # Run 49774384996 / PR 26556: the cpu-ut batch runs `pytest -n 8 -q
    # -rs`, and `-rs` narrows the short summary to SKIPPED — the
    # `ERROR tests/...` line PR 25714 parsed is never printed there.  One
    # import error at collection failed the whole 897-target batch
    # ("27908 passed, 28 skipped, 1 xfailed, 1 error") and the scan read 0
    # targets from a log whose only per-file trace is the ERRORS section
    # header.
    text = (
        "\x1b[36m\x1b[1m=========================== ERRORS ============================\x1b[0m\n"
        "\x1b[31m_______ ERROR collecting tests/ut/worker/test_minimax_m3_kv_cache.py _______\x1b[0m\n"
        "Traceback:\n"
        "tests/ut/worker/test_minimax_m3_kv_cache.py:11: in <module>\n"
        "    from vllm.v1.core.kv_cache_utils import generate_scheduler_kv_cache_config\n"
        "E   ImportError: cannot import name 'generate_scheduler_kv_cache_config'\n"
        "\x1b[36m\x1b[1m=========================== short test summary info ===========================\x1b[0m\n"
        "\x1b[33mSKIPPED\x1b[0m [4] tests/ut/attention/test_cache_store.py:252: needs A5\n"
        "\x1b[32m27908 passed\x1b[0m, \x1b[33m28 skipped\x1b[0m, 1 xfailed, "
        "\x1b[31m\x1b[1m1 error\x1b[0m\x1b[31m in 504.60s (0:08:24)\x1b[0m\n"
    )
    assert fix._extract_failed_targets(text) == [
        "tests/ut/worker/test_minimax_m3_kv_cache.py"
    ]


def test_extract_failed_targets_survives_caret_escaped_color():
    # A newer gh CLI does not emit raw escapes from `gh run view --job
    # --log` (the fix chain's fallback download path): ESC arrives as the
    # two literal characters "^[", so a colored marker escaped every
    # line-anchored parser.  Run 49774384996 printed
    # "^[[1;31m=== FAILED TEST LOGS ===^[[0m" through normalize_log — the
    # evidence was there and no regex could read it.
    text = (
        "^[[36m^[[1m=========================== ERRORS ============================^[[0m\n"
        "^[[31m____ ERROR collecting tests/ut/worker/test_minimax_m3_kv_cache.py ____^[[0m\n"
        "^[[31mFAILED^[[0m tests/ut/models/test_hybrid.py::test_page_size[1-2]\n"
    )
    assert fix._extract_failed_targets(text) == [
        "tests/ut/models/test_hybrid.py::test_page_size[1-2]",
        "tests/ut/worker/test_minimax_m3_kv_cache.py",
    ]


def test_download_job_log_asks_gh_api_to_allow_escape_sequences(monkeypatch, tmp_path):
    # The new gh CLI refuses to print a colored log ("the response contains
    # terminal escape sequences; pass --allow-escape-sequences"), which
    # routed every colored job log onto the caret-mangling gh-run-view
    # fallback.  The primary attempt must opt in explicitly.
    commands = []

    class _Result:
        returncode = 0
        stdout = "FAILED tests/ut/a.py\n"
        stderr = ""

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        return _Result()

    monkeypatch.setattr(fix.subprocess, "run", fake_run)
    text, detail = fix._download_job_log(
        "vllm-project/vllm-ascend", "42", tmp_path / "j.log")
    assert text == "FAILED tests/ut/a.py\n"
    assert detail == ""
    assert commands[0][:1] == ["gh"]
    assert "--allow-escape-sequences" in commands[0]
    assert "repos/vllm-project/vllm-ascend/actions/jobs/42/logs" in commands[0]


def test_download_job_log_falls_back_when_the_flag_is_unknown(monkeypatch, tmp_path):
    # An older gh does not know --allow-escape-sequences: the attempt fails,
    # the gh-run-view fallback runs, and its caret-escaped output is still
    # parsable (strip_ansi handles both spellings).
    class _Refused:
        returncode = 1
        stdout = ""
        stderr = "unknown flag: --allow-escape-sequences"

    class _Recovered:
        returncode = 1
        stdout = "^[[31mFAILED^[[0m tests/ut/a.py\n"
        stderr = ""

    commands = []

    def fake_run(cmd, **kwargs):
        commands.append(cmd)
        return _Refused() if len(commands) == 1 else _Recovered()

    monkeypatch.setattr(fix.subprocess, "run", fake_run)
    text, detail = fix._download_job_log(
        "vllm-project/vllm-ascend", "42", tmp_path / "j.log")
    assert text == "^[[31mFAILED^[[0m tests/ut/a.py\n"
    assert "recovered on attempt 2" in detail
    assert fix._extract_failed_targets(text) == ["tests/ut/a.py"]


def test_extract_vllm_ref_accepts_tag_branch_and_commit():
    assert (
        fix._extract_vllm_ref("From https://github.com/vllm-project/vllm\n * tag v0.34.0 -> FETCH_HEAD\n") == "v0.34.0"
    )
    assert fix._extract_vllm_ref("From https://github.com/vllm-project/vllm\n * branch main -> FETCH_HEAD\n") == "main"
    assert (
        fix._extract_vllm_ref("From https://github.com/vllm-project/vllm\n * commit 9cff0f6 -> FETCH_HEAD\n")
        == "9cff0f6"
    )
    assert fix._extract_vllm_ref("no checkout here") == ""


def test_failed_from_checks_keeps_completed_failures_only():
    checks = [
        check("ci-gate", "failure", "1", "1"),
        check("pre-commit", "success", "1", "2"),
        check("build", "failure", "1", "3", status="in_progress"),
        check("310p-2 card-(part 1-1)", "failure", "12", "22"),
        check("skippable", "skipped", "1", "4"),
    ]
    assert fix._failed_from_checks(checks) == [
        {"name": "310p-2 card-(part 1-1)", "run_id": "12", "job_id": "22", "conclusion": "failure"}
    ]


def test_failed_from_run_reads_the_run_jobs_api(monkeypatch):
    def fake_gh(args, payload=None):
        assert args[0] == (
            "repos/vllm-project/vllm-ascend/actions/runs/42/jobs?per_page=100"
        )
        assert args[1:] == ["--paginate", "--slurp"]
        return [
            {
                "jobs": [
                    {
                        "name": "main2main fix: write-back",
                        "status": "completed",
                        "conclusion": "failure",
                        "id": 10,
                        "run_id": 42,
                    },
                    {
                        "name": "main2main fix: write-back",
                        "status": "in_progress",
                        "conclusion": None,
                        "id": 11,
                        "run_id": 42,
                    },
                    {
                        "name": "Publish suite status",
                        "status": "completed",
                        "conclusion": "failure",
                        "id": 12,
                        "run_id": 42,
                    },
                    {
                        "name": "pre-commit",
                        "status": "completed",
                        "conclusion": "failure",
                        "id": 13,
                        "run_id": 42,
                    },
                    {
                        "name": "codeql (python)",
                        "status": "completed",
                        "conclusion": "failure",
                        "id": 14,
                        "run_id": 42,
                    },
                    {
                        "name": "910b-2 card-(part 1-1)",
                        "status": "completed",
                        "conclusion": "failure",
                        "id": 22,
                        "run_id": 42,
                    },
                    {
                        "name": "cpu (part 1-1)",
                        "status": "completed",
                        "conclusion": "success",
                        "id": 23,
                        "run_id": 42,
                    },
                ]
            }
        ]

    monkeypatch.setattr(fix, "gh_json", fake_gh)
    assert fix._failed_from_run("vllm-project/vllm-ascend", "42") == [
        {"name": "pre-commit", "run_id": "42", "job_id": "13", "conclusion": "failure"},
        {"name": "codeql (python)", "run_id": "42", "job_id": "14", "conclusion": "failure"},
        {"name": "910b-2 card-(part 1-1)", "run_id": "42", "job_id": "22", "conclusion": "failure"},
    ]


def _run_ids(checks):
    return [fix._parse_details_url(check["details_url"])[0] for check in checks]


def test_split_failures_collapses_a_superseded_failure():
    # A newer run of the same check supersedes the failure: nothing to fix.
    checks = [
        check("cpu-ut (vllm@new)", "failure", "10", "100"),
        check("cpu-ut (vllm@new)", "success", "20", "200"),
    ]
    failed, superseded, cancelled = fix._split_failures(checks)
    assert failed == []
    assert _run_ids(superseded) == ["10"]
    assert cancelled == []


def test_split_failures_keeps_the_failure_a_cancelled_attempt_replaced():
    # PR 24841 shape: the automatic run failed, the /run dispatch was
    # cancelled mid-flight.  The cancelled attempt must not hide the failure.
    checks = [
        check("cpu-ut (vllm@new)", "failure", "10", "100"),
        check("cpu-ut (vllm@new)", "cancelled", "20", "200"),
    ]
    failed, superseded, cancelled = fix._split_failures(checks)
    assert [c["run_id"] for c in failed] == ["10"]
    assert _run_ids(superseded) == ["20"]
    assert cancelled == []


def test_split_failures_reports_a_cancelled_only_check():
    checks = [check("e2e", "cancelled", "30", "300")]
    failed, superseded, cancelled = fix._split_failures(checks)
    assert failed == [] and superseded == []
    assert _run_ids(cancelled) == ["30"]


# --- Routing guard ---


def test_assert_targets_routed_accepts_string_tests_and_deleted_files(tmp_path):
    groups = [{"runner": "cpu", "tests": "tests/ut/a.py::test_x tests/e2e/b.py"}]
    fix._assert_targets_routed(tmp_path, ["tests/ut/a.py::test_x", "tests/e2e/b.py"], groups)

    # A fix that deleted the broken test needs no verification of it.
    fix._assert_targets_routed(tmp_path, ["tests/e2e/gone.py"], groups)


def test_assert_targets_routed_rejects_an_unrouted_live_target(tmp_path):
    (tmp_path / "tests" / "e2e").mkdir(parents=True)
    (tmp_path / "tests" / "e2e" / "c.py").write_text("def test_c(): pass\n", encoding="utf-8")

    with pytest.raises(RuntimeError, match="tests/e2e/c.py"):
        fix._assert_targets_routed(tmp_path, ["tests/e2e/c.py"], [{"tests": ""}])


# --- Prompt ---


def test_build_fix_prompt_carries_the_digest_and_round():
    prompt = agent.build_fix_prompt({"digest": "## Failing checks to repair\n- pre-commit"}, 1)
    assert "Failing checks" in prompt
    assert "round 1" in prompt
    assert "fix-summary.json" in prompt

    retry = agent.build_fix_prompt({"digest": "d"}, 2)
    assert "previous fix round" in retry
    assert "do not repeat the same fix" in retry

    gated = agent.build_fix_prompt({"digest": "d"}, 1, gate_retry="- Hook id: ruff\nF401 unused import")
    assert "F401 unused import" in gated


def test_build_fix_prompt_warns_about_previous_head_evidence():
    prompt = agent.build_fix_prompt(
        {
            "digest": "d",
            "head_sha": "b" * 40,
            "evidence_head_sha": "a" * 40,
        },
        1,
    )
    assert "previous head `aaaaaaaaaaaa`" in prompt
    assert "current head `bbbbbbbbbbbb`" in prompt
    assert "do not revert or" in prompt

    plain = agent.build_fix_prompt({"digest": "d", "head_sha": "b" * 40}, 1)
    assert "previous head" not in plain


def test_build_fix_prompt_demands_per_check_lane_coverage():
    # PR 25714: round 1 fixed only the main-lane failure, so the prompt now
    # makes per-check coverage and the lane-scoped `vllm_version_is` shape
    # explicit, and the summary schema carries one item per failing check.
    prompt = agent.build_fix_prompt({"digest": "## Failing checks to repair"}, 1)
    assert "vLLM lane" in prompt
    assert " EACH" in prompt
    assert "vllm_version_is" in prompt
    assert '"items"' in prompt
    assert '"disposition"' in prompt
    assert "exactly one item per failing check" in prompt


def test_build_fix_prompt_names_the_uncovered_checks():
    prompt = agent.build_fix_prompt(
        {"digest": "d"},
        1,
        coverage_retry="- run-selected-tests (vllm@v0.34.0) / a3-2 card-(part 1-1)",
    )
    assert "did not account for every failing check" in prompt
    assert "- run-selected-tests (vllm@v0.34.0) / a3-2 card-(part 1-1)" in prompt
    assert "no-op for these failures" in prompt


CI_GATE_REPORT = """<!-- vllm-ascend-ci-gate-report -->
***
> [!CAUTION]
> **🤖 vLLM Ascend Bot** · ci-gate: **failure** - 2 problems listed below
>
> commit `9f564a101880` · evaluated 2026-12-23 15:12 UTC+8
>
| Suite | Status |
| --- | --- |
| `ci-basic` | [success](https://github.com/vllm-project/vllm-ascend/actions/runs/51256525443) |
| `ci-e2e-main2main` | [failure](https://github.com/vllm-project/vllm-ascend/actions/runs/51257605951) |
>
**Problems:**
"""


def test_parse_ci_gate_report_extracts_commit_and_suites(monkeypatch):
    pages = [[{"body": "unrelated comment"}, {"body": CI_GATE_REPORT}]]
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pages)

    report = fix._latest_ci_gate_report(7)

    assert report["state"] == "failure"
    assert report["sha"] == "9f564a101880"
    assert report["suites"]["ci-basic"]["state"] == "success"
    assert report["suites"]["ci-basic"]["run_id"] == "51256525443"
    assert report["suites"]["ci-e2e-main2main"]["state"] == "failure"
    assert report["suites"]["ci-e2e-main2main"]["run_id"] == "51257605951"


def test_latest_ci_failure_evidence_uses_the_failed_suite_run(monkeypatch):
    monkeypatch.setattr(
        fix,
        "_latest_ci_gate_report",
        lambda pr: {
            "state": "failure",
            "sha": "9f564a101880",
            "suites": {
                "ci-basic": {
                    "state": "success",
                    "target_url": "https://x/actions/runs/1",
                    "run_id": "1",
                },
                "ci-e2e-main2main": {
                    "state": "failure",
                    "target_url": "https://x/actions/runs/2",
                    "run_id": "2",
                },
            },
        },
    )
    monkeypatch.setattr(fix, "_expand_commit_sha", lambda sha: "9f564a101880" + "0" * 28)
    monkeypatch.setattr(
        fix,
        "_failed_from_run",
        lambda repo, run_id: [
            {
                "name": "end-to-end-test (vllm@main) / a2-1",
                "run_id": run_id,
                "job_id": "77",
                "conclusion": "failure",
            }
        ],
    )

    evidence = fix._latest_ci_failure_evidence(7, "current-head")

    assert evidence["evidence_head_sha"] == "9f564a101880" + "0" * 28
    assert evidence["run_ids"] == ["2"]
    assert evidence["failed_suites"] == ["ci-e2e-main2main"]
    assert evidence["failed_jobs"][0]["job_id"] == "77"
    assert evidence["evidence_source"] == "ci_gate_report"


def test_latest_ci_failure_evidence_ignores_non_failure_reports(monkeypatch):
    monkeypatch.setattr(
        fix,
        "_latest_ci_gate_report",
        lambda pr: {
            "state": "success",
            "sha": "aaa",
            "suites": {"ci-basic": {"state": "success", "target_url": "", "run_id": ""}},
        },
    )
    assert fix._ci_failure_evidence_from_report(7) is None


def test_fixable_ci_job_whitelist():
    assert fix._is_fixable_ci_failure_job("pre-commit")
    assert fix._is_fixable_ci_failure_job("unit-test (vllm@1d225020)")
    assert fix._is_fixable_ci_failure_job("cpu-ut (vllm@v0.35.0) / a3-2 card-(part 1-5)")
    assert fix._is_fixable_ci_failure_job("end-to-end-test (vllm@main) / a2-1 card-(part 1-7)")
    assert fix._is_fixable_ci_failure_job("end-to-end-test-upstream (vllm@v0.35.0) / a3-2")
    assert not fix._is_fixable_ci_failure_job("codeql (python)")
    assert not fix._is_fixable_ci_failure_job("prepare")
    assert not fix._is_fixable_ci_failure_job("prepare-csrc-cache / Prepare csrc cache checks")
    assert not fix._is_fixable_ci_failure_job("select-tests")
    assert not fix._is_fixable_ci_failure_job("publish suite status")
    assert not fix._is_fixable_ci_failure_job("main2main fix: verify (vllm@v0.35.0)")


def test_ci_failure_evidence_from_report_skips_non_fixable_jobs(monkeypatch, capsys):
    monkeypatch.setattr(
        fix,
        "_latest_ci_gate_report",
        lambda pr: {
            "state": "failure",
            "sha": "9f564a101880",
            "suites": {
                "ci-basic": {
                    "state": "failure",
                    "target_url": "https://x/actions/runs/2",
                    "run_id": "2",
                },
            },
        },
    )
    monkeypatch.setattr(fix, "_expand_commit_sha", lambda sha: "9f564a101880" + "0" * 28)
    monkeypatch.setattr(
        fix,
        "_failed_from_run",
        lambda repo, run_id: [
            {"name": "codeql (python)", "run_id": run_id, "job_id": "5", "conclusion": "failure"}
        ],
    )

    assert fix._ci_failure_evidence_from_report(7) is None
    assert "no pre-commit/unit-test/e2e-main2main failed job" in capsys.readouterr().err


def test_latest_ci_failure_evidence_walks_previous_heads_when_report_skipped(monkeypatch):
    monkeypatch.setattr(fix, "_ci_failure_evidence_from_report", lambda pr: None)
    monkeypatch.setattr(fix, "_previous_ci_run_heads", lambda pr, current: ["old1", "old2"])
    jobs = {
        "55": [{"name": "codeql (python)", "run_id": "55", "job_id": "1", "conclusion": "failure"}],
        "66": [
            {
                "name": "unit-test (vllm@main)",
                "run_id": "66",
                "job_id": "2",
                "conclusion": "failure",
            }
        ],
    }
    monkeypatch.setattr(
        fix,
        "_commit_statuses",
        lambda repo, sha: [
            {
                "context": "ci-basic" if sha == "old1" else "ci-e2e-main2main",
                "state": "failure",
                "target_url": f"https://x/actions/runs/{55 if sha == 'old1' else 66}",
            }
        ],
    )
    monkeypatch.setattr(fix, "_failed_from_run", lambda repo, run_id: jobs[run_id])

    evidence = fix._latest_ci_failure_evidence(7, "current-head")

    assert evidence["evidence_head_sha"] == "old2"
    assert evidence["evidence_source"] == "previous_ci_run"
    assert evidence["run_ids"] == ["66"]
    assert evidence["failed_suites"] == ["ci-e2e-main2main"]
    assert evidence["failed_jobs"][0]["job_id"] == "2"


def test_previous_ci_run_heads_reads_accepted_comments(monkeypatch):
    a, b, c = "a" * 40, "b" * 40, "c" * 40
    comments = [
        {"body": "old command"},
        {"body": f"`/ci run` accepted\n- **Commit**: `{a}`\n- **Scopes**: x"},
        {"body": f"`/ci run` accepted\n- **Commit**: `{b}`\n- **Scopes**: x"},
        {"body": f"`/ci run` accepted\n- **Commit**: `{b}`\n- **Scopes**: x"},
        {"body": f"`/ci run` accepted\n- **Commit**: `{c}`"},
    ]
    monkeypatch.setattr(fix, "_pr_comments", lambda pr: comments)

    assert fix._previous_ci_run_heads(7, c) == [b, a]


# --- Scan stage ---


def test_scan_refuses_a_personal_pr(monkeypatch):
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull(user={"login": "alice"}))
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))

    assert fix.scan_stage(7, 1, "", 10) == 1
    assert comments and "refused" in comments[0]


def test_scan_rejects_a_round_outside_the_budget(monkeypatch):
    comments = []
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))

    assert fix.scan_stage(7, 3, "", 10) == 1
    assert comments and "retry budget" in comments[0]


def test_scan_falls_back_to_latest_ci_failure_when_head_has_no_ci(monkeypatch, tmp_path, capsys):
    # PR 27819: --resolve-review pushed a new head, no CI verdict exists on it
    # yet; --fix must repair the latest ci-gate failure from the previous head
    # instead of waiting for a CI run that was never armed.
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(fix, "_await_ci", lambda repo, sha, minutes: None)
    monkeypatch.setattr(fix, "_commit_statuses", lambda repo, sha: [])
    old_sha = "9f564a101880" + "0" * 28
    monkeypatch.setattr(
        fix,
        "_latest_ci_failure_evidence",
        lambda pr, current: {
            "evidence_head_sha": old_sha,
            "failed_jobs": [
                {
                    "name": "end-to-end-test (vllm@main) / a2-1",
                    "run_id": "51257605951",
                    "job_id": "77",
                    "conclusion": "failure",
                }
            ],
            "run_ids": ["51257605951"],
            "failed_suites": ["ci-e2e-main2main"],
            "evidence_source": "ci_gate_report",
        },
    )
    monkeypatch.setattr(fix, "_list_artifacts", lambda repo, run_id: [])
    monkeypatch.setattr(monitor, "classify_log", lambda text: "content")
    monkeypatch.setattr(fix, "_download_job_log", lambda repo, job_id, dest: (E2E_LOG, ""))

    assert fix.scan_stage(7, 1, "", 10) == 0

    assert any("most recent usable CI failure from previous head" in body for body in comments)
    assert any("failing check(s) to repair" in body for body in comments)
    out = json.loads(capsys.readouterr().out)
    assert out == {"ok": True, "has_fixables": True, "head_sha": "abc"}
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["head_sha"] == "abc"
    assert scan["evidence_head_sha"] == old_sha
    assert scan["evidence_source"] == "ci_gate_report"
    assert scan["evidence_run_ids"] == ["51257605951"]
    assert scan["has_fixables"] is True
    assert old_sha in (tmp_path / "summary.md").read_text(encoding="utf-8")


def test_scan_does_not_fall_back_when_current_head_ci_is_pending(monkeypatch):
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(fix, "_await_ci", lambda repo, sha, minutes: None)
    monkeypatch.setattr(
        fix,
        "_commit_statuses",
        lambda repo, sha: [{"context": "ci-basic", "state": "pending", "target_url": "https://x"}],
    )
    called = []
    monkeypatch.setattr(
        fix,
        "_latest_ci_failure_evidence",
        lambda pr, current: called.append(current) or {},
    )

    assert fix.scan_stage(7, 1, "", 10) == 0
    assert called == []
    assert comments and "has not finished" in comments[0]


def test_scan_waits_and_reports_when_ci_is_still_running(monkeypatch, capsys):
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(fix, "_await_ci", lambda repo, sha, minutes: None)

    assert fix.scan_stage(7, 1, "", 10) == 0
    assert comments and "has not finished" in comments[0]
    assert json.loads(capsys.readouterr().out) == {"ok": True, "has_fixables": False, "head_sha": "abc"}


def test_scan_redirects_rebase_signatures(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(
        fix, "_await_ci", lambda repo, sha, minutes: ([check("prepare-csrc-cache", "failure", "1", "5")], []))
    monkeypatch.setattr(fix, "_list_artifacts", lambda repo, run_id: [])
    monkeypatch.setattr(monitor, "classify_log", lambda text: "rebase")
    monkeypatch.setattr(fix, "_download_job_log", lambda repo, job_id, dest: ("CONFLICT (content): merge conflict", ""))

    assert fix.scan_stage(7, 1, "", 10) == 0
    assert comments and "--rebase" in comments[0]
    assert json.loads(capsys.readouterr().out)["has_fixables"] is False


def test_scan_reports_infra_only_failures(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(fix, "_await_ci", lambda repo, sha, minutes: ([check("runner-reset", "failure", "1", "6")], []))
    monkeypatch.setattr(fix, "_list_artifacts", lambda repo, run_id: [])
    monkeypatch.setattr(monitor, "classify_log", lambda text: "infra")
    monkeypatch.setattr(fix, "_download_job_log", lambda repo, job_id, dest: ("lost contact with the runner", ""))

    assert fix.scan_stage(7, 1, "", 10) == 0
    assert comments and "environmental" in comments[0]
    assert json.loads(capsys.readouterr().out)["has_fixables"] is False
    # The negative path leaves evidence behind now.
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["has_fixables"] is False
    assert scan["jobs"][0]["classification"] == "infra"
    assert (tmp_path / "summary.md").is_file()


def test_scan_reports_an_unreadable_log_as_unknown(monkeypatch, tmp_path, capsys):
    # PR 24841: the job-log download failed silently, `classify_log("")`
    # said "infra", and the round told the user everything was environmental.
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: ([check("cpu-ut (vllm@978ffa4)", "failure", "47834326521", "146708240393")], []))
    monkeypatch.setattr(fix, "_list_artifacts", lambda repo, run_id: [])
    monkeypatch.setattr(fix, "_download_job_log", lambda repo, job_id, dest: ("", "attempt 1: exit 1: proxy refused"))

    # An unreadable log is a hard failure of the scan, not a no-op.
    assert fix.scan_stage(7, 1, "", 10) == 1
    assert comments and "could not be read" in comments[0]
    assert "NOT an environment verdict" in comments[0]
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["jobs"][0]["classification"] == "unknown"
    assert scan["jobs"][0]["bytes"] == 0
    assert "proxy refused" in scan["jobs"][0]["fetch_error"]
    assert json.loads(capsys.readouterr().out)["has_fixables"] is False


def test_scan_upgrades_an_unreadable_log_from_the_artifact(monkeypatch, tmp_path, capsys):
    # The end-to-end PR 24841 shape: empty job log, a colored pytest bundle
    # that carries the failure.  The bundle wins, and it is fetched because
    # artifacts come before the verdict.
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: ([
            check(
                "cpu-ut (vllm@978ffa43bafcb845155318edb792259d56d09106) / cpu-ut card-(part 1-1)",
                "failure",
                "47834326521",
                "146708240393",
            )
        ], []))
    monkeypatch.setattr(fix, "_download_job_log", lambda repo, job_id, dest: ("", "proxy refused the redirect"))
    monkeypatch.setattr(
        fix,
        "_list_artifacts",
        lambda repo, run_id: [
            {
                "name": "selected-test-logs-vllm-978ffa43bafcb845155318edb792259d56d09106-cpu-0card-1-1",
                "id": 7,
                "size_in_bytes": 7504861,
            }
        ]
        if run_id == "47834326521"
        else [],
    )

    def fake_artifact(repo, artifact_id, dest_dir):
        inner = dest_dir / "selected-tests-cpu-0card"
        inner.mkdir(parents=True)
        (inner / "1-cpu-ut.log").write_text(ANSI_FAILED_LOG, encoding="utf-8")

    monkeypatch.setattr(fix, "_download_artifact", fake_artifact)

    assert fix.scan_stage(7, 1, "", 10) == 0
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["has_fixables"] is True
    assert scan["targets"] == [
        "tests/ut/models/test_hybrid_block_size_contract.py::test_qwen38_27b_mamba_state_page_size[1-3207168]"
    ]
    assert scan["vllm_versions"] == ["978ffa43bafcb845155318edb792259d56d09106"]
    assert scan["jobs"][0]["classification"] == "content"
    assert scan["jobs"][0]["source"] == "artifact"
    assert scan["jobs"][0]["targets"] == 1
    assert scan["jobs"][0]["artifact_logs"] == 1
    assert "job log unavailable: proxy refused the redirect" in scan["digest"]
    assert "run log (pytest): evidence/artifacts/run-47834326521/" in scan["digest"]
    assert json.loads(capsys.readouterr().out)["has_fixables"] is True


def test_scan_parses_targets_from_the_artifact_of_a_content_job(monkeypatch, tmp_path, capsys):
    # The exact round-1 shape: the job log is readable enough to be classified
    # content (a stray AssertionError) but carries no FAILED line, while the
    # bundle holds the three real ones.  The artifact must be parsed, not just
    # listed — otherwise "content with 0 targets" refuses the round again.
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: None)
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: ([
            check(
                "cpu-ut (vllm@978ffa43bafcb845155318edb792259d56d09106) / cpu-ut card-(part 1-1)",
                "failure",
                "47834326521",
                "146708240393",
            )
        ], []))
    monkeypatch.setattr(
        fix,
        "_download_job_log",
        lambda repo, job_id, dest: (
            "cpu-ut (vllm@978ffa43) / cpu-ut card-(part 1-1)\trun-selected-tests\t"
            "2026-12-07T16:20:00Z AssertionError: setup probe failed\n",
            "",
        ),
    )
    monkeypatch.setattr(
        fix,
        "_list_artifacts",
        lambda repo, run_id: [
            {
                "name": "selected-test-logs-vllm-978ffa43bafcb845155318edb792259d56d09106-cpu-0card-1-1",
                "id": 7,
                "size_in_bytes": 7504861,
            }
        ],
    )

    def fake_artifact(repo, artifact_id, dest_dir):
        inner = dest_dir / "selected-tests-cpu-0card"
        inner.mkdir(parents=True)
        (inner / "1-cpu-ut.log").write_text(ANSI_FAILED_LOG, encoding="utf-8")

    monkeypatch.setattr(fix, "_download_artifact", fake_artifact)

    assert fix.scan_stage(7, 1, "", 10) == 0
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["has_fixables"] is True
    assert scan["targets"] == [
        "tests/ut/models/test_hybrid_block_size_contract.py::test_qwen38_27b_mamba_state_page_size[1-3207168]"
    ]
    assert scan["jobs"][0]["classification"] == "content"
    assert scan["jobs"][0]["source"] == "job-log"
    assert scan["jobs"][0]["targets"] == 1
    assert json.loads(capsys.readouterr().out)["has_fixables"] is True


def test_scan_reports_why_a_content_job_has_no_targets(monkeypatch, tmp_path, capsys):
    # The blind check is flagged for the apply stage's agent instead of
    # refusing, and the stderr diagnostics still name what the deterministic
    # parser saw — "FAILED to fetch the runner cache" is exactly the
    # infra-disguised-as-content shape the agent dispositions as infra there.
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: None)
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: ([check("cpu-ut (vllm@abc) / cpu-ut card-(part 1-1)", "failure", "10", "100")], []))
    monkeypatch.setattr(fix, "_list_artifacts", lambda repo, run_id: [])
    monkeypatch.setattr(
        fix,
        "_download_job_log",
        lambda repo, job_id, dest: ("weird\tstep\t2026-12-07T16:20:00Z FAILED to fetch the runner cache\n", ""),
    )

    assert fix.scan_stage(7, 1, "", 10) == 0
    stderr = capsys.readouterr().err
    assert "evidence line(s) carry FAILED but none parsed as a target" in stderr
    assert "FAILED to fetch the runner cache" in stderr
    assert "cpu-ut (vllm@abc) / cpu-ut card-(part 1-1): content" in stderr
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["needs_target_extraction"] == ["cpu-ut (vllm@abc) / cpu-ut card-(part 1-1)"]


def test_scan_keeps_artifact_bundles_of_different_runs_apart(monkeypatch, tmp_path):
    # The artifact name repeats across runs; a flat directory silently
    # overwrote one run's logs with another's.
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: None)
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: ([
            check("cpu-ut (vllm@aaa)", "failure", "10", "100"),
            check("cpu-ut (vllm@bbb)", "failure", "20", "200"),
        ], []))
    logs = {"100": "FAILED tests/ut/one.py\n", "200": "FAILED tests/ut/two.py\n"}
    monkeypatch.setattr(fix, "_download_job_log", lambda repo, job_id, dest: (logs[job_id], ""))
    monkeypatch.setattr(
        fix,
        "_list_artifacts",
        lambda repo, run_id: [
            {"name": "selected-test-logs-vllm-x-cpu-0card-1-1", "id": int(run_id), "size_in_bytes": 8}
        ],
    )

    def fake_artifact(repo, artifact_id, dest_dir):
        dest_dir.mkdir(parents=True)
        (dest_dir / "1-cpu-ut.log").write_text(f"run {artifact_id}\n", encoding="utf-8")

    monkeypatch.setattr(fix, "_download_artifact", fake_artifact)

    assert fix.scan_stage(7, 1, "", 10) == 0
    bundle = "selected-test-logs-vllm-x-cpu-0card-1-1"
    assert (tmp_path / "artifacts" / "run-10" / bundle / "1-cpu-ut.log").read_text(encoding="utf-8") == "run 10\n"
    assert (tmp_path / "artifacts" / "run-20" / bundle / "1-cpu-ut.log").read_text(encoding="utf-8") == "run 20\n"


def test_record_artifact_dirs_prefers_the_matching_version_and_partition(tmp_path):
    root = tmp_path / "artifacts" / "run-7"
    for name in (
        "selected-test-logs-vllm-main-cpu-0card-1-1",
        "selected-test-logs-vllm-v0.34.0-cpu-0card-1-1",
        "selected-test-logs-vllm-main-cpu-0card-2-2",
    ):
        (root / name).mkdir(parents=True)
    record = {"run_id": "7", "name": "cpu-ut (vllm@v0.34.0) / cpu-ut card-(part 1-1)"}
    dirs = fix._record_artifact_dirs(record, tmp_path / "artifacts")
    assert [path.name for path in dirs] == ["selected-test-logs-vllm-v0.34.0-cpu-0card-1-1"]


def test_artifact_text_keeps_the_tail_of_an_oversized_batch_log(monkeypatch, tmp_path):
    # The pytest summary naming the failed tests is at the END of a 7.5 MB
    # batch log; head-only truncation would drop it.
    monkeypatch.setattr(fix, "_ARTIFACT_TEXT_LIMIT", 100)
    bundle = tmp_path / "run-1" / "bundle"
    bundle.mkdir(parents=True)
    (bundle / "1-cpu-ut.log").write_text("A" * 200 + "FAILED tests/ut/end.py\n", encoding="utf-8")
    text = fix._artifact_text([bundle])
    assert "FAILED tests/ut/end.py" in text
    assert len(text) < 300


def _blind_check_scan(monkeypatch, tmp_path, comments, name="cpu-ut (vllm@abc) / cpu-ut card-(part 1-1)"):
    """One content-classified cpu-ut failure whose log yields no target."""
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: ([check(name, "failure", "10", "100")], []))
    monkeypatch.setattr(fix, "_list_artifacts", lambda repo, run_id: [])
    monkeypatch.setattr(
        fix,
        "_download_job_log",
        lambda repo, job_id, dest: ("something failed\nProcess completed with exit code 1", ""),
    )
    monkeypatch.setattr(monitor, "classify_log", lambda text: "content")


def test_scan_flags_an_unparsable_test_failure_for_agent_extraction(monkeypatch, tmp_path, capsys):
    # PR 26608's refusing run: a cpu-ut log whose `-q -rs` summary prints only
    # SKIPPED lines — the FAILURES section carries the failed tests but
    # matches no signature.  The scan no longer refuses: the blind check is
    # flagged for the apply stage's fix agent, which reads the raw log and
    # names the failed tests itself (validated against the worktree there).
    comments = []
    _blind_check_scan(monkeypatch, tmp_path, comments)

    assert fix.scan_stage(7, 1, "", 10) == 0

    assert json.loads(capsys.readouterr().out)["has_fixables"] is True
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["has_fixables"] is True
    assert scan["needs_target_extraction"] == ["cpu-ut (vllm@abc) / cpu-ut card-(part 1-1)"]
    assert scan["targets"] == []
    assert comments and "fix agent reads their raw logs" in comments[0]


def test_scan_agent_extraction_can_be_disabled(monkeypatch, tmp_path, capsys):
    # MAIN2MAIN_FIX_AGENT_TARGETS=0 restores the scan-time refusal for a
    # content test job with no parsable pytest target.
    monkeypatch.setenv("MAIN2MAIN_FIX_AGENT_TARGETS", "0")
    comments = []
    _blind_check_scan(monkeypatch, tmp_path, comments)

    assert fix.scan_stage(7, 1, "", 10) == 1

    assert comments and "no pytest target could be parsed" in comments[0]
    assert "Nothing was pushed" in comments[0]
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["has_fixables"] is False
    assert json.loads(capsys.readouterr().out)["has_fixables"] is False


def test_scan_still_refuses_content_without_targets_precommit_or_agent_extractable_evidence(
    monkeypatch, tmp_path, capsys
):
    # A content failure in a NON-test job: there are no pytest node ids for
    # the agent to extract and no local gate either, so the refusal stays.
    comments = []
    _blind_check_scan(monkeypatch, tmp_path, comments, name="docs-build")

    assert fix.scan_stage(7, 1, "", 10) == 1

    assert comments and "no pytest target could be parsed" in comments[0]
    assert json.loads(capsys.readouterr().out)["has_fixables"] is False


def test_scan_collects_jobs_from_suite_status_runs_alongside_head_checks(monkeypatch, tmp_path, capsys):
    # Refactored vllm-ascend CI: PR CI runs are repository_dispatch runs on the
    # default branch SHA; the PR head only carries commit statuses whose
    # target_url points at the run.  Both the e2e tier run (pre-commit/codeql)
    # and the main2main run (ut/e2e) must be scanned together.
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: (
            [check("ci-gate", "failure", "1", "1")],
            [
                {
                    "context": "ci-basic",
                    "state": "success",
                    "target_url": "https://github.com/o/r/actions/runs/50339846173",
                },
                {
                    "context": "ci-e2e-main2main",
                    "state": "failure",
                    "target_url": "https://github.com/o/r/actions/runs/50340694137",
                },
            ],
        ),
    )
    jobs = {
        "50339846173": [
            {"name": "pre-commit", "run_id": "50339846173", "job_id": "11", "conclusion": "failure"},
            {"name": "codeql (python)", "run_id": "50339846173", "job_id": "12", "conclusion": "failure"},
        ],
        "50340694137": [
            {
                "name": "unit-test (vllm@99330f37) / cpu-ut card-(part 1-1)",
                "run_id": "50340694137",
                "job_id": "21",
                "conclusion": "failure",
            },
            {
                "name": "end-to-end-test (vllm@99330f37) / a3-4 card-(part 2-5)",
                "run_id": "50340694137",
                "job_id": "22",
                "conclusion": "failure",
            },
        ],
    }
    monkeypatch.setattr(fix, "_failed_from_run", lambda repo, run_id: jobs.get(run_id, []))
    logs = {
        "11": "tests/ut/x.py:8: error: bad type  [arg-type]\n",
        "12": "CodeQL finding (new): py/bind at vllm_ascend/foo.py:10 - bad\n",
        "21": "FAILED tests/ut/test_x.py::test_a\n",
        "22": "FAILED tests/e2e/foo.py::test_bar\n",
    }
    monkeypatch.setattr(fix, "_download_job_log", lambda repo, job_id, dest: (logs.get(job_id, ""), ""))
    monkeypatch.setattr(fix, "_list_artifacts", lambda repo, run_id: [])

    assert fix.scan_stage(7, 1, "", 10) == 0
    assert json.loads(capsys.readouterr().out)["has_fixables"] is True
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["status_runs"] == ["50339846173", "50340694137"]
    assert [status["context"] for status in scan["suite_statuses"]] == [
        "ci-basic",
        "ci-e2e-main2main",
    ]
    assert scan["precommit_failed"] is True
    assert scan["codeql_failed"] is True
    assert scan["targets"] == ["tests/ut/test_x.py::test_a", "tests/e2e/foo.py::test_bar"]
    assert "codeql findings: vllm_ascend/foo.py" in scan["digest"]
    assert comments and "4 failing check(s) to repair" in comments[0]
    assert "pre-commit" in comments[0] and "codeql" in comments[0]


def test_scan_does_not_call_a_failed_status_without_a_failed_job_green(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: (
            [check("ci-gate", "failure", "1", "1")],
            [
                {
                    "context": "ci-e2e-main2main",
                    "state": "failure",
                    "target_url": "https://github.com/o/r/actions/runs/99",
                }
            ],
        ),
    )
    monkeypatch.setattr(fix, "_failed_from_run", lambda repo, run_id: [])

    assert fix.scan_stage(7, 1, "", 10) == 0
    assert comments and "not a green verdict" in comments[0]
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["has_fixables"] is False


def test_scan_does_not_call_a_failed_ci_gate_with_green_suites_green(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    gate = check("ci-gate", "failure", "1", "1")
    gate["output"] = {"title": "CODEOWNERS approval gate failed", "summary": "missing approval"}
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: (
            [gate],
            [
                {
                    "context": "ci-basic",
                    "state": "success",
                    "target_url": "https://github.com/o/r/actions/runs/1",
                }
            ],
        ),
    )
    monkeypatch.setattr(fix, "_failed_from_run", lambda repo, run_id: [])

    assert fix.scan_stage(7, 1, "", 10) == 0
    assert comments and "ci-gate" in comments[0]
    assert "CODEOWNERS approval gate failed" in comments[0]
    assert "green" not in comments[0]
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["has_fixables"] is False


def test_scan_allows_a_codeql_source_finding_without_a_pytest_target(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: None)
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: ([check("codeql (python)", "failure", "10", "100")], []),
    )
    monkeypatch.setattr(fix, "_list_artifacts", lambda repo, run_id: [])
    monkeypatch.setattr(
        fix,
        "_download_job_log",
        lambda repo, job_id, dest: (
            "CodeQL finding (new): py/x at vllm_ascend/foo.py:12 - bad\n",
            "",
        ),
    )

    assert fix.scan_stage(7, 1, "", 10) == 0
    assert json.loads(capsys.readouterr().out)["has_fixables"] is True
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["codeql_failed"] is True
    assert scan["targets"] == []
    assert "codeql findings: vllm_ascend/foo.py" in scan["digest"]


def test_await_ci_waits_for_pending_suite_statuses(monkeypatch):
    checks = [check("ci-gate", "success", "1", "1")]
    states = [{"state": "pending", "context": "ci-basic", "target_url": "https://x/actions/runs/10"}]
    completed = [{"state": "success", "context": "ci-basic", "target_url": "https://x/actions/runs/10"}]
    run_statuses = [{"status": "in_progress", "conclusion": None}, {"status": "completed", "conclusion": "success"}]
    calls = {"statuses": 0, "run": 0}

    monkeypatch.setattr(fix, "_check_runs", lambda repo, sha: checks)
    def fake_statuses(repo, sha):
        calls["statuses"] += 1
        return states if calls["run"] == 0 else completed
    monkeypatch.setattr(fix, "_commit_statuses", fake_statuses)
    def fake_gh(args, payload=None):
        calls["run"] += 1
        return run_statuses.pop(0)
    monkeypatch.setattr(fix, "gh_json", fake_gh)
    monkeypatch.setattr(fix, "SCAN_POLL_SECONDS", 0)

    result = fix._await_ci("repo", "abc", 1)
    assert result == (checks, completed)


def test_discover_pr_run_ids_falls_back_to_titled_runs(monkeypatch):
    monkeypatch.setattr(
        fix,
        "gh_json",
        lambda args, payload=None: {
            "workflow_runs": [
                {"id": 1, "display_title": "PR CI · main2main · PR #7", "head_sha": "mainsha"},
                {"id": 2, "display_title": "PR CI · e2e · PR #8", "head_sha": "other"},
                {"id": 3, "display_title": "unrelated", "head_sha": "abc"},
            ]
        },
    )
    monkeypatch.setattr(fix, "_artifact_head_sha", lambda repo, run_id: "abc" if run_id == "1" else "")

    assert fix._discover_pr_run_ids("repo", 7, "abc") == ["1", "3"]


def test_scan_routes_a_codeql_gate_failure_as_a_fixable_target(monkeypatch, tmp_path, capsys):
    # PR 26608's shape: the CodeQL gate is the ONLY failing check.  Its log
    # yields the flagged test file as a target, so the round is fixable and
    # verified by that test — instead of classified infra (report only,
    # plus a rerun that reproduces the deterministic finding identically).
    # The REAL classify_log runs here: this test is the proof it no longer
    # calls the CodeQL gate's finding "infra".
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: ([check("CodeQL gate", "failure", "10", "100")], []))
    monkeypatch.setattr(fix, "_list_artifacts", lambda repo, run_id: [])
    monkeypatch.setattr(
        fix,
        "_download_job_log",
        lambda repo, job_id, dest: (
            "CodeQL finding (new): py/bind-socket-all-network-interfaces at"
            " tests/ut/distributed/ascend_store/test_request_lifecycle.py:730 -"
            " Binding a socket to all interfaces (using [''](1)) is a security risk.\n"
            "Error: CodeQL alert introduced by this PR; fix the flagged code or"
            " suppress with justification.\n",
            "",
        ),
    )

    assert fix.scan_stage(7, 1, "", 10) == 0

    assert json.loads(capsys.readouterr().out)["has_fixables"] is True
    document = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert document["targets"] == [
        "tests/ut/distributed/ascend_store/test_request_lifecycle.py"]
    assert comments and "1 failing check(s) to repair" in comments[0]


def test_scan_does_not_call_a_cancelled_only_head_green(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(fix, "_await_ci", lambda repo, sha, minutes: ([check("e2e", "cancelled", "30", "300")], []))

    assert fix.scan_stage(7, 1, "", 10) == 0
    assert comments and "not a green verdict" in comments[0]
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["has_fixables"] is False
    assert scan["cancelled"] == ["e2e"]


def test_scan_reports_a_superseded_failure_without_calling_it_green(monkeypatch, tmp_path):
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: ([check("e2e", "failure", "10", "100"), check("e2e", "success", "20", "200")], []))

    assert fix.scan_stage(7, 1, "", 10) == 0
    assert comments and "replaced by a newer run" in comments[0]
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["superseded"][0]["conclusion"] == "failure"


def test_scan_allows_a_precommit_only_fix_without_targets(monkeypatch, tmp_path, capsys):
    # The lint path has no pytest target by design: the local ruff +
    # pre-commit gate is its verification, so it must not be refused.
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: None)
    monkeypatch.setattr(
        fix, "_await_ci", lambda repo, sha, minutes: ([check("E2E / pre-commit", "failure", "11", "21")], []))
    monkeypatch.setattr(fix, "_list_artifacts", lambda repo, run_id: [])
    monkeypatch.setattr(
        fix, "_download_job_log", lambda repo, job_id, dest: ("tests/ut/x.py:8: error: bad type  [arg-type]\n", "")
    )
    monkeypatch.setattr(monitor, "classify_log", lambda text: "content")

    assert fix.scan_stage(7, 1, "", 10) == 0
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["has_fixables"] is True
    assert scan["targets"] == []
    assert scan["precommit_failed"] is True
    assert json.loads(capsys.readouterr().out)["has_fixables"] is True


def test_is_test_job_ignores_the_lint_and_review_legs():
    assert fix._is_test_job("E2E / cpu-ut (vllm@abc)") is True
    assert fix._is_test_job("E2E / cpu-ut / cpu-ut card-(part 1-1)") is True
    assert fix._is_test_job("E2E / run-selected-tests (vllm@abc)") is True
    assert fix._is_test_job("E2E / pre-commit") is False
    assert fix._is_test_job("E2E / review") is False


def test_scan_declares_green_ci(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(fix, "_await_ci", lambda repo, sha, minutes: ([check("pre-commit", "success", "1", "7")], []))

    assert fix.scan_stage(7, 1, "", 10) == 0
    assert comments and "green" in comments[0]
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["has_fixables"] is False and scan["jobs"] == []


def test_scan_collects_targets_versions_and_per_target_logs(monkeypatch, tmp_path, capsys):
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    comments = []
    logs = {
        "21": PRECOMMIT_LOG,
        "22": E2E_LOG,
    }

    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(
        fix,
        "_await_ci",
        lambda repo, sha, minutes: ([
            check("ci-gate", "failure", "1", "1"),
            check("pre-commit", "failure", "11", "21"),
            check("310p-2 card-(part 1-1)", "failure", "12", "22"),
            check("still-running", "failure", "12", "23", status="in_progress"),
        ], []))
    monkeypatch.setattr(monitor, "classify_log", lambda text: "content")
    monkeypatch.setattr(fix, "_download_job_log", lambda repo, job_id, dest: (logs.get(job_id, ""), ""))

    def fake_artifact(repo, artifact_id, dest_dir):
        inner = dest_dir / "selected-tests-910b4-2card"
        inner.mkdir(parents=True)
        (inner / "1-e2e_foo.py__test_bar.log").write_text("assert False\n", encoding="utf-8")

    monkeypatch.setattr(
        fix,
        "_list_artifacts",
        lambda repo, run_id: [{"name": "selected-test-logs-vllm-v0.34.0-910b4-2card-0", "id": 55}]
        if run_id == "12"
        else [],
    )
    monkeypatch.setattr(fix, "_download_artifact", fake_artifact)

    assert fix.scan_stage(7, 1, "", 10) == 0

    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["targets"] == ["tests/e2e/foo.py::test_bar", "tests/ut/test_baz.py"]
    assert scan["vllm_versions"] == ["v0.34.0"]
    assert scan["precommit_failed"] is True
    assert scan["round"] == 1
    # The digest opens with the per-lane grouping the coverage discipline is
    # built on (PR 25714: a round that only fixes one lane ships a no-op).
    assert "## Failed targets by vLLM lane" in scan["digest"]
    assert (
        "- vllm@v0.34.0: 2 target(s): tests/e2e/foo.py::test_bar, tests/ut/test_baz.py"
        in scan["digest"]
    )
    # Machine-readable per-check view for the apply stage's coverage check.
    checks = {entry["name"]: entry for entry in scan["checks"]}
    assert set(checks) == {"pre-commit", "310p-2 card-(part 1-1)"}
    assert checks["pre-commit"] == {"name": "pre-commit", "vllm_ref": "", "targets": []}
    assert checks["310p-2 card-(part 1-1)"] == {
        "name": "310p-2 card-(part 1-1)",
        "vllm_ref": "v0.34.0",
        "targets": ["tests/e2e/foo.py::test_bar", "tests/ut/test_baz.py"],
    }
    # Both evidence channels are referenced from the digest.
    assert "full log: evidence/logs/" in scan["digest"]
    assert "per-target log (tests/e2e/foo.py::test_bar)" in scan["digest"]
    assert "e2e_foo.py__test_bar.log" in scan["digest"]
    assert json.loads(capsys.readouterr().out) == {"ok": True, "has_fixables": True, "head_sha": "abc"}
    assert comments and "2 failing check(s)" in comments[0]
    assert "verification branch" in comments[0]


def test_scan_records_no_version_when_no_channel_names_one(monkeypatch, tmp_path):
    monkeypatch.setattr(fix, "EVIDENCE_DIR", tmp_path)
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: None)
    monkeypatch.setattr(
        fix,
        "_failed_from_run",
        lambda repo, run_id: [{"name": "cpu (part 1-1)", "run_id": "99", "job_id": "31", "conclusion": "failure"}],
    )
    monkeypatch.setattr(monitor, "classify_log", lambda text: "content")
    monkeypatch.setattr(fix, "_download_job_log", lambda repo, job_id, dest: ("FAILED tests/ut/no_version.py\n", ""))
    monkeypatch.setattr(fix, "_list_artifacts", lambda repo, run_id: [])

    assert fix.scan_stage(7, 2, "99", 0) == 0
    scan = json.loads((tmp_path / "scan.json").read_text(encoding="utf-8"))
    assert scan["targets"] == ["tests/ut/no_version.py"]
    assert scan["vllm_versions"] == []


# --- Apply stage ---


def _lane_scan():
    """The PR 25714 shape: one main-lane check and one release-lane check."""
    return {
        "checks": [
            {
                "name": "run-selected-tests (vllm@98477bfe) / a2-1 card-(part 7-7)",
                "vllm_ref": "98477bfe",
                "targets": ["tests/e2e/a.py::test_a"],
            },
            {
                "name": "run-selected-tests (vllm@v0.34.0) / a2-1 card-(part 4-7)",
                "vllm_ref": "v0.34.0",
                "targets": ["tests/e2e/b.py::test_b"],
            },
        ]
    }


def test_uncovered_checks_accepts_one_item_per_check():
    scan = _lane_scan()
    summary = {
        "items": [
            {"check": "run-selected-tests (vllm@98477bfe) / a2-1 card-(part 7-7)", "disposition": "fixed"},
            {"check": "run-selected-tests (vllm@v0.34.0) / a2-1 card-(part 4-7)", "disposition": "not-fixable"},
        ]
    }
    assert fix._uncovered_checks(scan, summary) == []


def test_uncovered_checks_accepts_a_shortened_check_name():
    scan = _lane_scan()
    summary = {"items": [{"check": "a2-1 card-(part 4-7)", "disposition": "fixed"}]}
    # The main-lane check (part 7-7) is still uncovered — the substring
    # match must not let one item cover every check of the round.
    assert fix._uncovered_checks(scan, summary) == [
        "run-selected-tests (vllm@98477bfe) / a2-1 card-(part 7-7)"
    ]


def test_uncovered_checks_flags_the_lane_the_agent_stayed_silent_about():
    scan = _lane_scan()
    summary = {
        "items": [
            {"check": "run-selected-tests (vllm@98477bfe) / a2-1 card-(part 7-7)", "disposition": "fixed"},
        ]
    }
    assert fix._uncovered_checks(scan, summary) == [
        "run-selected-tests (vllm@v0.34.0) / a2-1 card-(part 4-7)"
    ]


def test_uncovered_checks_degrades_to_the_legacy_text_match():
    scan = _lane_scan()
    summary = {
        "summary": "fixed the encoder contract and the release warmup",
        "targets_fixed": ["tests/e2e/a.py::test_a", "tests/e2e/b.py::test_b"],
    }
    assert fix._uncovered_checks(scan, summary) == []


def test_uncovered_checks_without_any_summary_names_every_check():
    scan = _lane_scan()
    assert fix._uncovered_checks(scan, {}) == [entry["name"] for entry in scan["checks"]]


def test_uncovered_checks_ignores_a_scan_without_check_details():
    # Older rounds wrote no `checks` list; coverage is enforced only when the
    # scan document carries it.
    assert fix._uncovered_checks({"targets": ["tests/e2e/a.py::test_a"]}, {}) == []


def scan_file(tmp_path, **overrides):
    scan = {
        "pr": 7,
        "round": 1,
        "head_sha": "abc",
        "digest": "## Failing checks to repair",
        "targets": ["tests/e2e/foo.py::test_bar"],
        "precommit_failed": True,
        "vllm_versions": ["v0.34.0"],
    }
    scan.update(overrides)
    evidence = tmp_path / "evidence"
    evidence.mkdir(parents=True, exist_ok=True)
    (evidence / "scan.json").write_text(json.dumps(scan), encoding="utf-8")
    return evidence


def test_apply_requires_scan_evidence(monkeypatch, tmp_path):
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    empty = tmp_path / "empty"
    empty.mkdir()

    assert fix.apply_stage(7, 1, tmp_path / "ws", empty) == 1
    assert comments and "no scan evidence" in comments[0]


def test_apply_fixes_and_publishes_the_verification_branch(monkeypatch, tmp_path, capsys):
    order = {}
    evidence = scan_file(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    summary_path = tmp_path / "fix-summary.json"
    summary_path.write_text(json.dumps({"summary": "fixed the flaky retry"}), encoding="utf-8")

    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())

    def fake_prepare(ws, payload, ref=None):
        order["ref"] = ref
        return ""

    def fake_commit(ws, message):
        order["message"] = message
        return "newsha"

    def fake_route(ws, targets):
        order["targets"] = targets
        return [{"runner": "linux-amd64-cpu-2-hk", "tests": " ".join(targets)}]

    def fake_sync(ws):
        order["fork-main"] = True
        return "basesha"

    def fake_git(ws, *args, **kwargs):
        order["push"] = args
        return ""

    monkeypatch.setattr(fix, "prepare_workspace", fake_prepare)
    monkeypatch.setattr(fix, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(fix, "run_agent", lambda prompt, ws, model: _AgentResult())
    monkeypatch.setattr(fix, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(fix, "lint_gate", lambda ws: (True, "ruff 0.14.0"))
    monkeypatch.setattr(fix, "verify_precommit", lambda ws: (True, "pre-commit passed"))
    monkeypatch.setattr(fix, "changed_paths", lambda ws: ["feature.py"])
    monkeypatch.setattr(fix, "commit_changes", fake_commit)
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {"summary": "fixed the flaky retry"})
    monkeypatch.setattr(fix, "_route_targets", fake_route)
    monkeypatch.setattr(fix, "_sync_fork_main", fake_sync)
    monkeypatch.setattr(fix, "git", fake_git)
    monkeypatch.setattr(fix, "git_net", fake_git)
    monkeypatch.setattr(fix, "FIX_SUMMARY_FILE", summary_path)

    assert fix.apply_stage(7, 1, workspace, evidence) == 0

    assert order["ref"] is None
    assert order["message"] == "fix: repair main2main CI failures (round 1)"
    assert order["targets"] == ["tests/e2e/foo.py::test_bar"]
    assert order["push"][0] == "push"
    result = json.loads(capsys.readouterr().out)
    assert result["verify_branch"] == "main2main/fix/7/r1"
    assert result["verify_sha"] == "newsha"
    assert result["base_sha"] == "basesha"
    assert result["has_targets"] is True
    assert json.loads(result["vllm_versions"]) == ["v0.34.0"]
    assert json.loads(result["test_groups"])[0]["tests"] == "tests/e2e/foo.py::test_bar"
    # The evidence copy never reaches the committed tree.
    assert not (workspace / "evidence").exists()


def test_apply_stdout_carries_only_the_json_contract(monkeypatch, tmp_path, capsys):
    # Run 49248150745 (PR 25909): the pre-rebase's ts_print chatter landed on
    # stdout ahead of the JSON, so the workflow's jq read every output as the
    # empty string — the verify job skipped on has-targets == '' and the
    # write-back cloned --branch "".  Whatever a sub-chain prints now must
    # land on stderr; stdout stays a single JSON document.
    evidence = scan_file(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    summary_path = tmp_path / "fix-summary.json"
    summary_path.write_text(json.dumps({"summary": "fixed the flaky retry"}), encoding="utf-8")

    def chatty_pre_rebase(ws):
        print("[00:00:00.000] [baseline-rebase] replaying baseline aaa onto bbb")
        return {"ok": True, "mode": "clean", "moved": False, "base_sha": "f" * 40,
                "conflicts": [], "rounds": 0, "head": "n" * 40}

    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "pre_rebase", chatty_pre_rebase)
    monkeypatch.setattr(fix, "prepare_workspace", lambda ws, payload, ref=None: "")
    monkeypatch.setattr(fix, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(fix, "run_agent", lambda prompt, ws, model: _AgentResult())
    monkeypatch.setattr(fix, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(fix, "lint_gate", lambda ws: (True, "ruff 0.14.0"))
    monkeypatch.setattr(fix, "verify_precommit", lambda ws: (True, "pre-commit passed"))
    monkeypatch.setattr(fix, "changed_paths", lambda ws: ["feature.py"])
    monkeypatch.setattr(fix, "commit_changes", lambda ws, message: "newsha")
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {"summary": "fixed the flaky retry"})
    monkeypatch.setattr(
        fix, "_route_targets", lambda ws, targets: [{"runner": "linux-amd64-cpu-2-hk", "tests": " ".join(targets)}]
    )
    monkeypatch.setattr(fix, "_sync_fork_main", lambda ws: "basesha")
    monkeypatch.setattr(fix, "git", lambda ws, *args, **kwargs: "")
    monkeypatch.setattr(fix, "git_net", lambda ws, *args, **kwargs: "")
    monkeypatch.setattr(fix, "FIX_SUMMARY_FILE", summary_path)

    assert fix.apply_stage(7, 1, workspace, evidence) == 0

    captured = capsys.readouterr()
    # The rebase chatter was mirrored to stderr, never to the JSON stream.
    assert "[baseline-rebase]" in captured.err
    # A polluted stdout would make the workflow's jq read every field as "".
    result = json.loads(captured.out)
    assert result["verify_branch"] == "main2main/fix/7/r1"


def _apply_harness(monkeypatch, tmp_path, calls):
    """Common monkeypatching for the apply-stage coverage tests."""

    def fake_agent(prompt, ws, model):
        result = _AgentResult()
        result.stdout = '{"type":"assistant"}'
        calls.append(prompt)
        return result

    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "prepare_workspace", lambda ws, payload, ref=None: "")
    monkeypatch.setattr(fix, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(fix, "run_agent", fake_agent)
    monkeypatch.setattr(fix, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(fix, "lint_gate", lambda ws: (True, "ruff ok"))
    monkeypatch.setattr(fix, "verify_precommit", lambda ws: (True, "ok"))
    monkeypatch.setattr(fix, "changed_paths", lambda ws: ["feature.py"])
    monkeypatch.setattr(fix, "commit_changes", lambda ws, message: "newsha")
    monkeypatch.setattr(fix, "_route_targets", lambda ws, targets: [])
    monkeypatch.setattr(fix, "_sync_fork_main", lambda ws: "basesha")
    monkeypatch.setattr(fix, "git", lambda ws, *args, **kwargs: "")
    monkeypatch.setattr(fix, "git_net", lambda ws, *args, **kwargs: "")
    monkeypatch.setattr(fix, "FIX_SUMMARY_FILE", tmp_path / "fix-summary.json")


def test_apply_runs_one_coverage_retry_for_the_unaccounted_check(monkeypatch, tmp_path):
    # PR 25714: the round-1 agent fixed only the main-lane failure; the
    # release-lane check stayed unaccounted for and the verification had to
    # reject the push. The coverage retry hands exactly that check back.
    calls = []
    evidence = scan_file(tmp_path, checks=_lane_scan()["checks"])
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(
        fix,
        "load_fix_summary",
        lambda: {
            "items": [
                {
                    "check": "run-selected-tests (vllm@98477bfe) / a2-1 card-(part 7-7)",
                    "disposition": "fixed",
                }
            ]
        },
    )

    assert fix.apply_stage(7, 1, workspace, evidence) == 0

    assert len(calls) == 2
    assert "did not account for every failing check" in calls[1]
    assert "- run-selected-tests (vllm@v0.34.0) / a2-1 card-(part 4-7)" in calls[1]
    assert (evidence / "agent-trace-r1-coverage.jsonl").exists()


def test_apply_skips_the_coverage_retry_when_the_summary_covers_every_check(
    monkeypatch, tmp_path
):
    calls = []
    evidence = scan_file(tmp_path, checks=_lane_scan()["checks"])
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(
        fix,
        "load_fix_summary",
        lambda: {
            "items": [
                {"check": "run-selected-tests (vllm@98477bfe) / a2-1 card-(part 7-7)", "disposition": "fixed"},
                {"check": "run-selected-tests (vllm@v0.34.0) / a2-1 card-(part 4-7)", "disposition": "fixed"},
            ]
        },
    )

    assert fix.apply_stage(7, 1, workspace, evidence) == 0
    assert len(calls) == 1
    assert not (evidence / "agent-trace-r1-coverage.jsonl").exists()


def test_apply_coverage_retry_can_be_disabled(monkeypatch, tmp_path):
    calls = []
    evidence = scan_file(tmp_path, checks=_lane_scan()["checks"])
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {})
    monkeypatch.setenv("MAIN2MAIN_FIX_COVERAGE_CHECK", "0")

    assert fix.apply_stage(7, 1, workspace, evidence) == 0
    assert len(calls) == 1


BLIND_CHECK = "cpu-ut (vllm@v0.34.0) / cpu-ut card-(part 1-1)"


def _blind_evidence(tmp_path, **overrides):
    """A scan flagging one content test job the parser could not route."""
    return scan_file(
        tmp_path,
        targets=[],
        needs_target_extraction=[BLIND_CHECK],
        checks=[{"name": BLIND_CHECK, "vllm_ref": "v0.34.0", "targets": []}],
        vllm_versions=["v0.34.0"],
        **overrides,
    )


def test_apply_merges_agent_extracted_targets(monkeypatch, tmp_path, capsys):
    # PR 26608's refusing shape: the cpu-ut log only carries a FAILURES
    # section, so the scan flags it; the fix agent reads the raw log and
    # reports the failed node ids in check_targets.  They are validated
    # against the worktree and routed exactly like parser-extracted ones.
    calls = []
    evidence = _blind_evidence(tmp_path)
    workspace = tmp_path / "ws"
    (workspace / "tests" / "ut").mkdir(parents=True)
    (workspace / "tests" / "ut" / "foo.py").write_text("def test_x():\n    pass\n", encoding="utf-8")
    _apply_harness(monkeypatch, tmp_path, calls)
    routed = {}

    def fake_route(ws, targets, list_name="failed-targets.txt"):
        routed["targets"] = list(targets)
        return [{"runner": "linux-amd64-cpu-2-hk", "tests": " ".join(targets)}]

    monkeypatch.setattr(fix, "_route_targets", fake_route)
    monkeypatch.setattr(
        fix,
        "load_fix_summary",
        lambda: {
            "items": [{"check": BLIND_CHECK, "disposition": "fixed"}],
            "check_targets": {BLIND_CHECK: ["tests/ut/foo.py::test_x[param]"]},
        },
    )

    assert fix.apply_stage(7, 1, workspace, evidence) == 0

    assert routed["targets"] == ["tests/ut/foo.py::test_x[param]"]
    result = json.loads(capsys.readouterr().out)
    assert result["has_targets"] is True
    assert "tests/ut/foo.py::test_x[param]" in result["targets"]
    report = json.loads((evidence / "agent-analysis.json").read_text(encoding="utf-8"))
    assert report["unresolved"] == []
    assert report["checks"][BLIND_CHECK]["targets"] == ["tests/ut/foo.py::test_x[param]"]


def test_apply_refuses_when_the_agent_cannot_name_a_target(monkeypatch, tmp_path):
    # The blind check survives the agent round without a resolvable target:
    # the old scan-time refusal moved here, with the agent's analysis as
    # evidence instead of a bare "no pytest target could be parsed".
    calls = []
    comments = []
    evidence = _blind_evidence(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(
        fix,
        "load_fix_summary",
        lambda: {"items": [{"check": BLIND_CHECK, "disposition": "fixed"}]},
    )

    assert fix.apply_stage(7, 1, workspace, evidence) == 1

    assert comments and "no pytest target could be parsed" in comments[0]
    assert "could not name a failed test" in comments[0]
    report = json.loads((evidence / "agent-analysis.json").read_text(encoding="utf-8"))
    assert report["unresolved"] == [BLIND_CHECK]


def test_apply_drops_agent_targets_not_in_the_workspace(monkeypatch, tmp_path):
    # A hallucinated node id must not steer the verification: the file part
    # does not exist in the worktree, so it is dropped and — nothing valid
    # remaining — the round refuses with the reason recorded.
    calls = []
    comments = []
    evidence = _blind_evidence(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(
        fix,
        "load_fix_summary",
        lambda: {
            "items": [{"check": BLIND_CHECK, "disposition": "fixed"}],
            "check_targets": {BLIND_CHECK: ["tests/ut/ghost.py::test_x"]},
        },
    )

    assert fix.apply_stage(7, 1, workspace, evidence) == 1

    report = json.loads((evidence / "agent-analysis.json").read_text(encoding="utf-8"))
    assert report["unresolved"] == [BLIND_CHECK]
    dropped = report["checks"][BLIND_CHECK]["dropped"]
    assert dropped and "not present" in dropped[0]["reason"]


def test_apply_accepts_an_agent_infra_disposition_for_a_blind_check(monkeypatch, tmp_path, capsys):
    # A blind check whose log carries only runner/container errors
    # (execCpToPod & co): the agent dispositions it "infra", so the round
    # proceeds on the OTHER check's targets and the infra one is reported,
    # not fixed — it needs a rerun, not a code change.
    other = "run-selected-tests (vllm@v0.34.0) / a2-1 card-(part 1-1)"
    calls = []
    comments = []
    evidence = scan_file(
        tmp_path,
        targets=["tests/e2e/foo.py::test_bar"],
        needs_target_extraction=[BLIND_CHECK],
        checks=[
            {"name": BLIND_CHECK, "vllm_ref": "v0.34.0", "targets": []},
            {"name": other, "vllm_ref": "v0.34.0", "targets": ["tests/e2e/foo.py::test_bar"]},
        ],
        vllm_versions=["v0.34.0"],
        version_targets={"v0.34.0": ["tests/e2e/foo.py::test_bar"]},
    )
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(
        fix, "_route_targets", lambda ws, targets, list_name="failed-targets.txt": []
    )
    monkeypatch.setattr(
        fix,
        "load_fix_summary",
        lambda: {
            "items": [
                {"check": BLIND_CHECK, "disposition": "infra"},
                {"check": other, "disposition": "fixed"},
            ]
        },
    )

    assert fix.apply_stage(7, 1, workspace, evidence) == 0

    assert any("environmental" in body and BLIND_CHECK in body for body in comments)
    report = json.loads((evidence / "agent-analysis.json").read_text(encoding="utf-8"))
    assert report["infra_checks"] == [BLIND_CHECK]
    assert report["unresolved"] == []


def test_merge_agent_targets_flat_fallback_joins_every_version(tmp_path):
    # Targets reported without a check mapping are unattributable, so they
    # verify on EVERY version — the conservative rule an unresolvable vllm
    # ref already gets in the scan.
    (tmp_path / "tests" / "ut").mkdir(parents=True)
    (tmp_path / "tests" / "ut" / "foo.py").write_text("x", encoding="utf-8")
    scan = {
        "targets": [],
        "vllm_versions": ["aaa", "v0.34.0"],
        "version_targets": {"aaa": [], "v0.34.0": []},
        "needs_target_extraction": ["cpu-ut (vllm@aaa)", "cpu-ut (vllm@v0.34.0)"],
        "checks": [
            {"name": "cpu-ut (vllm@aaa)", "vllm_ref": "aaa", "targets": []},
            {"name": "cpu-ut (vllm@v0.34.0)", "vllm_ref": "v0.34.0", "targets": []},
        ],
    }
    report = fix._merge_agent_targets(tmp_path, scan, {"targets": ["tests/ut/foo.py::test_x"]})
    assert report["unresolved"] == []
    assert scan["targets"] == ["tests/ut/foo.py::test_x"]
    assert scan["version_targets"]["aaa"] == ["tests/ut/foo.py::test_x"]
    assert scan["version_targets"]["v0.34.0"] == ["tests/ut/foo.py::test_x"]
    assert report["checks"]["cpu-ut (vllm@aaa)"]["source"] == "flat"


def test_build_fix_prompt_instructs_check_target_extraction():
    prompt = agent.build_fix_prompt(
        {"digest": "## Failing checks", "targets": [], "needs_target_extraction": [BLIND_CHECK]},
        1,
    )
    assert "check_targets" in prompt
    assert BLIND_CHECK in prompt
    assert "execCpToPod" in prompt
    # The no-target warning contradicts extraction; it must not fire here.
    assert "NO test targets" not in prompt


def test_apply_round_two_continues_from_the_previous_branch(monkeypatch, tmp_path, capsys):
    refs = []
    evidence = scan_file(tmp_path, round=2)
    workspace = tmp_path / "ws"
    workspace.mkdir()

    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "prepare_workspace", lambda ws, payload, ref=None: refs.append(ref) or "")
    monkeypatch.setattr(fix, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(fix, "run_agent", lambda prompt, ws, model: _AgentResult())
    monkeypatch.setattr(fix, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(fix, "lint_gate", lambda ws: (True, "ruff 0.14.0"))
    monkeypatch.setattr(fix, "verify_precommit", lambda ws: (True, "pre-commit passed"))
    monkeypatch.setattr(fix, "changed_paths", lambda ws: ["feature.py"])
    monkeypatch.setattr(fix, "commit_changes", lambda ws, message: "newsha")
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {})
    monkeypatch.setattr(fix, "_route_targets", lambda ws, targets: [])
    monkeypatch.setattr(fix, "_sync_fork_main", lambda ws: "basesha")
    monkeypatch.setattr(fix, "git", lambda ws, *args, **kwargs: "")
    monkeypatch.setattr(fix, "git_net", lambda ws, *args, **kwargs: "")
    monkeypatch.setattr(fix, "FIX_SUMMARY_FILE", tmp_path / "fix-summary.json")

    assert fix.apply_stage(7, 2, workspace, evidence) == 0
    assert refs == ["main2main/fix/7/r1"]
    result = json.loads(capsys.readouterr().out)
    assert result["verify_branch"] == "main2main/fix/7/r2"
    assert result["has_targets"] is False


def test_apply_stops_when_the_lint_gate_fails(monkeypatch, tmp_path):
    comments = []
    pushed = []
    prompts = []
    evidence = scan_file(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()

    def fake_agent(prompt, ws, model):
        prompts.append(prompt)
        return _AgentResult()

    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "prepare_workspace", lambda ws, payload, ref=None: "")
    monkeypatch.setattr(fix, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(fix, "run_agent", fake_agent)
    monkeypatch.setattr(fix, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(fix, "lint_gate", lambda ws: (False, "ruff 0.14.0: errors remained\nF401 feature.py:1"))
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(fix, "git", lambda ws, *args, **kwargs: pushed.append(args) or "")

    assert fix.apply_stage(7, 1, workspace, evidence) == 1

    # The ruff verdict got ONE bounded retry round carrying the gate output ...
    assert len(prompts) == 2
    assert "F401 feature.py:1" in prompts[1]
    assert "ruff gate rejected" in prompts[1]
    # ... and the ladder failure names the retry instead of failing fast.
    assert comments and "local gates still fail" in comments[0]
    assert "(ruff)" in comments[0]
    assert "nothing was pushed" in comments[0]
    assert not any(args[0] == "push" for args in pushed)


def test_apply_stops_when_the_agent_changes_nothing(monkeypatch, tmp_path):
    comments = []
    evidence = scan_file(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()

    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "prepare_workspace", lambda ws, payload, ref=None: "")
    monkeypatch.setattr(fix, "snapshot_ci_config", lambda ws: {})
    monkeypatch.setattr(fix, "run_agent", lambda prompt, ws, model: _AgentResult())
    monkeypatch.setattr(fix, "drop_ci_changes", lambda ws, snap: [])
    monkeypatch.setattr(fix, "lint_gate", lambda ws: (True, "ruff 0.14.0"))
    monkeypatch.setattr(fix, "verify_precommit", lambda ws: (True, "pre-commit passed"))
    monkeypatch.setattr(fix, "changed_paths", lambda ws: [])
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {"summary": "everything was upstream-inherited"})
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(fix, "FIX_SUMMARY_FILE", tmp_path / "fix-summary.json")

    assert fix.apply_stage(7, 1, workspace, evidence) == 1
    assert comments and "no code changes" in comments[0]
    assert "upstream-inherited" in comments[0]
    # The comment must carry evidence of its own, not just the agent's story.
    assert "Diagnostics" in comments[0]
    assert (evidence / "no-changes.md").exists()


STUB_SELECT_TESTS = '''
import json, os, sys
targets = [line.strip() for line in open(sys.argv[-1], encoding="utf-8") if line.strip()]
outputs = {
    "test_groups": json.dumps([{
        "num_npus": 1, "npu_type": "cpu", "runner": "linux-amd64-cpu-2",
        "tests": " ".join(targets), "partition_name": "cpu-0", "partition": "1-1",
    }]),
    "has_tests": "true",
    "csrc_cache_target_ids": "[]",
    "matched_modules": "",
}
# The real script's contract: $GITHUB_OUTPUT when set, stdout otherwise.
step_output = os.environ.get("GITHUB_OUTPUT")
if step_output:
    with open(step_output, "a") as handle:
        for key, value in outputs.items():
            handle.write(f"{key}={value}\\n")
else:
    for key, value in outputs.items():
        print(f"{key}={value}")
print("Selective Test Scope Summary", file=sys.stderr)
'''


def _stub_workspace(tmp_path, script_body=STUB_SELECT_TESTS):
    workspace = tmp_path / "ws"
    script = workspace / fix.SELECT_TESTS
    script.parent.mkdir(parents=True)
    script.write_text(script_body, encoding="utf-8")
    (workspace / "tests" / "ut").mkdir(parents=True)
    (workspace / "tests" / "ut" / "test_a.py").write_text("def test_a():\n    pass\n")
    return workspace


def test_route_targets_reads_output_inside_a_workflow_step(monkeypatch, tmp_path):
    """select_tests.py writes to $GITHUB_OUTPUT in a step; we must still parse it.

    The fix chain runs inside ``actions`` steps, so the child inherited
    ``GITHUB_OUTPUT`` and the real script wrote ``test_groups`` there instead of
    stdout — the round then died with "printed no test_groups output" after the
    agent had already fixed the tree (PR 24841 round 1).
    """
    workspace = _stub_workspace(tmp_path)
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    step_output = tmp_path / "github_output"
    monkeypatch.setenv("GITHUB_OUTPUT", str(step_output))

    groups = fix._route_targets(workspace, ["tests/ut/test_a.py"])

    assert groups and groups[0]["tests"] == "tests/ut/test_a.py"
    # A helper script must never append to the workflow's own output file.
    assert not step_output.exists()


def test_route_targets_reports_what_the_script_printed(monkeypatch, tmp_path):
    stub = "import sys\nprint('Selective Test Scope Summary', file=sys.stderr)\n"
    workspace = _stub_workspace(tmp_path, script_body=stub)
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)

    with pytest.raises(RuntimeError) as excinfo:
        fix._route_targets(workspace, ["tests/ut/test_a.py"])

    message = str(excinfo.value)
    assert "no test_groups output" in message
    assert "Selective Test Scope Summary" in message


MULTI_BUCKET_SELECT_TESTS = '''
import json, sys
targets = [line.strip() for line in open(sys.argv[-1], encoding="utf-8") if line.strip()]
a2 = [t for t in targets if t.startswith("tests/e2e/pull_request/one_card/")]
a3 = [t for t in targets if t.startswith("tests/e2e/pull_request/two_card/")]
groups = []
for i, t in enumerate(a2):
    groups.append({"num_npus": 1, "npu_type": "a2", "runner": "linux-aarch64-a2b1b3-1-hk-001",
                   "tests": t, "partition_name": "a2-1", "partition": f"{i + 1}-{len(a2)}"})
for i, t in enumerate(a3):
    groups.append({"num_npus": 2, "npu_type": "a3", "runner": "linux-aarch64-a3-800i-2",
                   "tests": t, "partition_name": "a3-2", "partition": f"{i + 1}-{len(a3)}"})
print("test_groups=" + json.dumps(groups))
'''


def _multi_bucket_workspace(tmp_path):
    workspace = _stub_workspace(tmp_path, script_body=MULTI_BUCKET_SELECT_TESTS)
    for name, sub in (("t1", "one_card"), ("t2", "one_card"), ("t3", "one_card"), ("t4", "two_card")):
        path = workspace / "tests/e2e/pull_request" / sub / f"test_{name}.py"
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_x():\n    pass\n")
    return workspace


_TARGETS = [
    "tests/e2e/pull_request/one_card/test_t1.py",
    "tests/e2e/pull_request/one_card/test_t2.py",
    "tests/e2e/pull_request/one_card/test_t3.py",
    "tests/e2e/pull_request/two_card/test_t4.py",
]


def test_route_targets_collapses_buckets_into_one_group_per_card_family(monkeypatch, tmp_path):
    """The bucket fan-out is full-PR-CI parallelism, not fix-round sizing.

    PR 24841 run 48033319467: 15 failed targets became 7 a2-1 + 5 a3-2
    load-balanced buckets, times two vLLM versions — 24 runner jobs for 15
    test cases.  One group per card-type family runs the identical set, and
    a family that arrives as a single group (the lone a3-2 here) keeps its
    own runner instead of occupying a scarcer 4-card machine.
    """
    workspace = _multi_bucket_workspace(tmp_path)
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("MAIN2MAIN_FIX_COLLAPSE_GROUPS", raising=False)

    groups = fix._route_targets(workspace, _TARGETS)

    assert [g["runner"] for g in groups] == [
        "linux-aarch64-a2b1b3-1-hk-001",
        "linux-aarch64-a3-800i-2",
    ]
    a2, a3 = groups
    assert a2["tests"].split() == sorted(t for t in _TARGETS if "one_card" in t)
    assert a3["tests"] == "tests/e2e/pull_request/two_card/test_t4.py"
    assert all(g["partition"] == "1-1" for g in groups)
    # The runner identity the matrix schedules on survives the merge.
    assert (a2["num_npus"], a2["npu_type"]) == (1, "a2")
    assert (a3["num_npus"], a3["npu_type"]) == (2, "a3")


def test_route_targets_can_restore_the_bucket_fanout(monkeypatch, tmp_path):
    workspace = _multi_bucket_workspace(tmp_path)
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setenv("MAIN2MAIN_FIX_COLLAPSE_GROUPS", "0")

    groups = fix._route_targets(workspace, _TARGETS)

    assert len(groups) == 4
    assert {g["partition"] for g in groups} == {"1-3", "2-3", "3-3", "1-1"}
    assert all(g["tests"] in _TARGETS for g in groups)


FAMILY_BUCKET_SELECT_TESTS = '''
import json, sys
targets = [line.strip() for line in open(sys.argv[-1], encoding="utf-8") if line.strip()]
ROUTES = {
    "tests/e2e/pull_request/two_card/": ("a3-2", 2, "a3", "linux-aarch64-a3-800i-2"),
    "tests/e2e/pull_request/four_card/": ("a3-4", 4, "a3", "linux-aarch64-a3-800i-4"),
    "tests/e2e/pull_request/310p_one/": ("310p-1", 1, "310p", "linux-aarch64-310p-1"),
    "tests/e2e/pull_request/310p_four/": ("310p-4", 4, "310p", "linux-aarch64-310p-4"),
}
groups = []
for t in targets:
    for prefix, (name, npus, npu_type, runner) in ROUTES.items():
        if t.startswith(prefix):
            groups.append({"num_npus": npus, "npu_type": npu_type, "runner": runner,
                           "tests": t, "partition_name": name, "partition": "1-1"})
            break
print("test_groups=" + json.dumps(groups))
'''

_FAMILY_TARGETS = [
    "tests/e2e/pull_request/two_card/test_t5.py",
    "tests/e2e/pull_request/four_card/test_t6.py",
    "tests/e2e/pull_request/310p_one/test_t7.py",
    "tests/e2e/pull_request/310p_four/test_t8.py",
]


def _family_bucket_workspace(tmp_path):
    workspace = _stub_workspace(tmp_path, script_body=FAMILY_BUCKET_SELECT_TESTS)
    for target in _FAMILY_TARGETS:
        path = workspace / target
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text("def test_x():\n    pass\n")
    return workspace


def test_route_targets_folds_a_family_onto_its_largest_runner(monkeypatch, tmp_path):
    """a3-2 + a3-4 fold onto one a3-4 job, 310p-1 + 310p-4 onto one 310p-4.

    The family key is the partition name minus its card count, so future
    labels (a3-8, a5-2, a5-8, ...) fold the same way with no registration,
    while distinct machine classes (a3-800i vs a3-800t) stay distinct
    partitions and never cross-merge.  run_selected_tests.sh reads the card
    count only for log/cache naming — each target drives its own world size
    — and the labels of one family share image tag and csrc cache target.
    """
    workspace = _family_bucket_workspace(tmp_path)
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("MAIN2MAIN_FIX_COLLAPSE_GROUPS", raising=False)

    groups = fix._route_targets(workspace, _FAMILY_TARGETS)

    # First-seen family order survives; each family is its largest runner.
    assert [(g["runner"], g["num_npus"]) for g in groups] == [
        ("linux-aarch64-a3-800i-4", 4),
        ("linux-aarch64-310p-4", 4),
    ]
    a3, p310 = groups
    assert a3["tests"].split() == [
        "tests/e2e/pull_request/four_card/test_t6.py",
        "tests/e2e/pull_request/two_card/test_t5.py",
    ]
    assert p310["tests"].split() == [
        "tests/e2e/pull_request/310p_four/test_t8.py",
        "tests/e2e/pull_request/310p_one/test_t7.py",
    ]
    assert all(g["partition"] == "1-1" for g in groups)


def test_route_targets_keeps_a_lone_family_group_on_its_own_runner(monkeypatch, tmp_path):
    """A single-group family must not occupy a scarcer larger machine."""
    workspace = _family_bucket_workspace(tmp_path)
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("MAIN2MAIN_FIX_COLLAPSE_GROUPS", raising=False)

    targets = ["tests/e2e/pull_request/two_card/test_t5.py"]
    groups = fix._route_targets(workspace, targets)

    assert len(groups) == 1
    assert groups[0]["runner"] == "linux-aarch64-a3-800i-2"
    assert groups[0]["num_npus"] == 2
    assert groups[0]["tests"] == targets[0]


def test_version_targets_from_records_splits_by_version():
    """Each failed target is attributed to the vLLM version it failed on.

    A record whose version could not be resolved keeps the conservative
    cross-version verification: its targets join every known version,
    which is what the flat cross product ran.
    """
    records = [
        {"name": "job (vllm@main)", "targets": ["t1", "t2", "t2"], "vllm_ref": "main"},
        {"name": "job (vllm@v0.34.0)", "targets": ["t3"], "vllm_ref": "v0.34.0"},
        {"name": "job without a version", "targets": ["t4"]},
    ]

    mapping = fix._version_targets_from_records(records, ["main", "v0.34.0"])

    assert mapping == {"main": ["t1", "t2", "t4"], "v0.34.0": ["t3", "t4"]}


def test_build_digest_groups_failed_targets_by_lane(tmp_path):
    digest = fix._build_digest(
        [],
        [],
        [],
        tmp_path,
        {
            "v0.34.0": ["tests/e2e/a.py::test_a", "tests/e2e/b.py::test_b"],
            "98477bfe": [],  # an empty lane bucket is skipped, not rendered
        },
    )
    assert "## Failed targets by vLLM lane" in digest
    assert "- vllm@v0.34.0: 2 target(s): tests/e2e/a.py::test_a, tests/e2e/b.py::test_b" in digest
    assert "verified independently" in digest
    assert "98477bfe" not in digest
    assert "## Failing checks to repair" in digest


def test_build_digest_without_lanes_stays_unchanged(tmp_path):
    digest = fix._build_digest([], [], [], tmp_path)
    assert digest.startswith("## Failing checks to repair")
    assert "vLLM lane" not in digest


def test_version_target_map_requires_full_coverage():
    """A partial or absent map falls back to the cross-version verification."""
    full = {"targets": ["t1", "t2"], "version_targets": {"a": ["t1"], "b": ["t2"]}}
    assert fix._version_target_map(full) == {"a": ["t1"], "b": ["t2"]}

    partial = {"targets": ["t1", "t2", "t3"], "version_targets": {"a": ["t1"]}}
    assert fix._version_target_map(partial) is None

    assert fix._version_target_map({"targets": ["t1"]}) is None
    assert fix._version_target_map({"targets": ["t1"], "version_targets": {}}) is None


def _scoped_scan():
    return {
        "targets": list(_TARGETS),
        "vllm_versions": ["978ffa43", "v0.34.0"],
        "version_targets": {
            "978ffa43": [
                "tests/e2e/pull_request/one_card/test_t1.py",
                "tests/e2e/pull_request/two_card/test_t4.py",
            ],
            "v0.34.0": [
                "tests/e2e/pull_request/one_card/test_t2.py",
                "tests/e2e/pull_request/one_card/test_t3.py",
            ],
        },
    }


def test_route_for_verification_scopes_groups_per_version(monkeypatch, tmp_path):
    """Each version leg only verifies the targets that failed on it.

    PR 24841's shape: an a2-1 + a3-2 split on main and a lone a2-1 target on
    the release lane needs three verify jobs, not the four of a cross
    product.  The legacy ``test_groups`` output stays the collapsed union
    so the pre-matrix workflow yaml behaves exactly as before.
    """
    workspace = _multi_bucket_workspace(tmp_path)
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("MAIN2MAIN_FIX_SCOPED_VERSIONS", raising=False)

    groups, matrix, versions = fix._route_for_verification(workspace, _scoped_scan())

    assert [entry["vllm_version"] for entry in matrix] == ["978ffa43", "v0.34.0"]
    main_groups = json.loads(matrix[0]["test_groups"])
    release_groups = json.loads(matrix[1]["test_groups"])
    assert [g["tests"].split() for g in main_groups] == [
        ["tests/e2e/pull_request/one_card/test_t1.py"],
        ["tests/e2e/pull_request/two_card/test_t4.py"],
    ]
    assert [g["tests"].split() for g in release_groups] == [
        ["tests/e2e/pull_request/one_card/test_t2.py", "tests/e2e/pull_request/one_card/test_t3.py"],
    ]
    # The legacy output is the collapsed union, not one group per (family,
    # version): the old yaml's cross product must not double the runners.
    assert [g["tests"].split() for g in groups] == [
        [
            "tests/e2e/pull_request/one_card/test_t1.py",
            "tests/e2e/pull_request/one_card/test_t2.py",
            "tests/e2e/pull_request/one_card/test_t3.py",
        ],
        ["tests/e2e/pull_request/two_card/test_t4.py"],
    ]
    assert versions == ["978ffa43", "v0.34.0"]
    # Each version's routing input is a distinct evidence file.
    assert (tmp_path / "fix" / "failed-targets-978ffa43.txt").exists()
    assert (tmp_path / "fix" / "failed-targets-v0.34.0.txt").exists()


def test_route_for_verification_falls_back_without_a_map(monkeypatch, tmp_path):
    """No per-version association: every version leg verifies the union."""
    workspace = _multi_bucket_workspace(tmp_path)
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.delenv("MAIN2MAIN_FIX_SCOPED_VERSIONS", raising=False)
    scan = {"targets": list(_TARGETS), "vllm_versions": ["978ffa43", "v0.34.0"]}

    groups, matrix, versions = fix._route_for_verification(workspace, scan)

    assert len(groups) == 2
    assert [entry["vllm_version"] for entry in matrix] == ["978ffa43", "v0.34.0"]
    for entry in matrix:
        assert json.loads(entry["test_groups"]) == groups
    assert versions == ["978ffa43", "v0.34.0"]


def test_route_for_verification_can_restore_the_cross_product(monkeypatch, tmp_path):
    """MAIN2MAIN_FIX_SCOPED_VERSIONS=0 ignores the association."""
    workspace = _multi_bucket_workspace(tmp_path)
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    monkeypatch.setenv("MAIN2MAIN_FIX_SCOPED_VERSIONS", "0")

    groups, matrix, versions = fix._route_for_verification(workspace, _scoped_scan())

    assert len(groups) == 2
    for entry in matrix:
        assert json.loads(entry["test_groups"]) == groups
    assert versions == ["978ffa43", "v0.34.0"]


def test_sync_fork_main_leases_the_tip_it_read(monkeypatch, tmp_path):
    pushes = []
    monkeypatch.setattr(fix, "fetch_upstream", lambda ws: "a" * 40)
    monkeypatch.setattr(fix, "ls_remote", lambda ws, ref: "b" * 40)
    monkeypatch.setattr(fix, "git_net", lambda ws, *args, **kwargs: pushes.append(args) or "")

    assert fix._sync_fork_main(tmp_path) == "a" * 40
    assert f"--force-with-lease=refs/heads/main:{'b' * 40}" in pushes[0]
    assert pushes[0][-1] == f"{'a' * 40}:refs/heads/main"


def test_sync_fork_main_creates_main_when_the_fork_has_none(monkeypatch, tmp_path):
    pushes = []
    monkeypatch.setattr(fix, "fetch_upstream", lambda ws: "a" * 40)
    monkeypatch.setattr(fix, "ls_remote", lambda ws, ref: "")
    monkeypatch.setattr(fix, "git_net", lambda ws, *args, **kwargs: pushes.append(args) or "")

    fix._sync_fork_main(tmp_path)

    assert not any(str(arg).startswith("--force-with-lease") for arg in pushes[0])


def test_apply_folds_back_a_commit_the_agent_made_itself(tmp_path):
    """A self-committed fix must not be reported as "no code changes"."""
    workspace = tmp_path / "ws"
    workspace.mkdir()

    def git(*args):
        return subprocess.check_output(["git", "-C", str(workspace), *args], text=True).strip()

    git("init", "-q", "-b", "main")
    git("config", "user.name", "Local Test")
    git("config", "user.email", "test@example.invalid")
    (workspace / "feature.py").write_text("value = 1\n")
    git("add", "feature.py")
    git("commit", "-qm", "initial")
    entry = git("rev-parse", "HEAD")

    # The prompt forbids it, models still do it.
    (workspace / "feature.py").write_text("value = 2\n")
    git("commit", "-qam", "fix: agent commit")

    recovered = fix.recover_agent_commit(workspace, entry)

    assert "1 agent commit" in recovered
    assert git("rev-parse", "HEAD") == entry
    assert fix.changed_paths(workspace) == ["feature.py"]


def test_no_changes_report_persists_the_diagnostics(tmp_path):
    evidence = tmp_path / "evidence"
    evidence.mkdir()
    workspace = tmp_path / "ws"
    workspace.mkdir()
    result = _AgentResult()
    result.stdout = '{"type":"tool","name":"write","state":{"error":"no such file"}}\n'

    text = fix.no_changes_report(workspace, "", result, evidence)

    assert "Diagnostics" in text
    report = (evidence / "no-changes.md").read_text(encoding="utf-8")
    assert "agent transcript" in report
    assert "no such file" in report


def test_fix_prompt_names_the_workspace_and_its_self_check(tmp_path):
    prompt = agent.build_fix_prompt({"digest": "d"}, 1, workspace=tmp_path)
    assert str(tmp_path) in prompt
    assert "status --porcelain" in prompt


def test_fix_prompt_without_a_workspace_stays_short():
    prompt = agent.build_fix_prompt({"digest": "d"}, 1)
    assert "status --porcelain" not in prompt


def test_write_trace_is_capped(tmp_path):
    path = tmp_path / "agent-trace.jsonl"

    agent.write_trace("x" * (agent.TRACE_LIMIT + 100), path)

    text = path.read_text(encoding="utf-8")
    assert "trace truncated" in text
    assert len(text) < agent.TRACE_LIMIT + 200


# --- Write-back stage ---


def test_writeback_dispatches_round_two_with_the_run_id(monkeypatch):
    dispatches = []
    comments = []

    def fake_gh(args, payload=None):
        if "dispatches" in args[0]:
            dispatches.append(payload)
            return {}
        return pull()

    monkeypatch.setattr(fix, "gh_json", fake_gh)
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(fix, "_failed_from_run", lambda repo, run_id: [{"name": "910b-2 card-(part 1-1)"}])

    assert fix.writeback_stage(7, 1, "failure", "abc", "main2main/fix/7/r1", "def", "42") == 1
    assert dispatches == [{"ref": "main", "inputs": {"pr": "7", "round": "2", "source-run-id": "42"}}]
    assert comments and "verification failed" in comments[0]
    assert "Starting round 2" in comments[0]


def test_writeback_reports_an_exhausted_budget(monkeypatch):
    dispatches = []
    comments = []
    monkeypatch.setattr(
        fix, "gh_json", lambda args, payload=None: dispatches.append(payload) if "dispatches" in args[0] else pull()
    )
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(fix, "_failed_from_run", lambda repo, run_id: [])

    assert fix.writeback_stage(7, 2, "failure", "abc", "main2main/fix/7/r2", "def", "42") == 1
    assert dispatches == []
    assert comments and "budget is exhausted" in comments[0]
    assert "PR head was left untouched" in comments[0]


@pytest.mark.parametrize("verify_result", ["success", "skipped"])
def test_writeback_pushes_the_verified_branch_and_rearms(monkeypatch, verify_result):
    order = []
    comments = []
    refs = []

    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "prepare_workspace", lambda ws, payload, ref=None: refs.append(ref) or "")
    monkeypatch.setattr(fix, "git", lambda ws, *args, **kwargs: "def")
    monkeypatch.setattr(fix, "push_with_lease", lambda ws, ref, sha: order.append(("push", ref, sha)))
    monkeypatch.setattr(
        fix, "update_baseline_if_current", lambda ws: order.append("baseline") or (True, "updated to `def`; inherited")
    )
    monkeypatch.setattr(fix, "rearm_ci", lambda pr: order.append("rearm"))
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))

    assert fix.writeback_stage(7, 1, verify_result, "abc", "main2main/fix/7/r1", "def", "42") == 0
    assert refs == ["main2main/fix/7/r1"]
    assert ("push", "main2main_auto", "abc") in order
    assert order[-2:] == ["baseline", "rearm"]
    assert comments and "completed" in comments[0]
    assert "re-armed" in comments[0]


def test_writeback_reports_a_rejected_lease(monkeypatch):
    comments = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "prepare_workspace", lambda ws, payload, ref=None: "")
    monkeypatch.setattr(fix, "git", lambda ws, *args, **kwargs: "def")

    def rejected(ws, ref, sha):
        raise RuntimeError("push --force-with-lease failed: stale info")

    monkeypatch.setattr(fix, "push_with_lease", rejected)
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))

    assert fix.writeback_stage(7, 1, "success", "abc", "main2main/fix/7/r1", "def", "42") == 1
    assert comments and "could not write the verified branch back" in comments[0]


def test_writeback_refuses_an_empty_verify_branch(monkeypatch):
    # Run 49248150745 (PR 25909): the apply outputs all arrived empty (a
    # polluted stdout broke the workflow's jq extraction), the verify job
    # had been skipped on an empty has-targets, and the write-back cloned
    # --branch "" on every route.  An empty branch must now fail loudly
    # before anything is pushed instead.
    comments = []
    prepared = []
    monkeypatch.setattr(fix, "gh_json", lambda args, payload=None: pull())
    monkeypatch.setattr(fix, "prepare_workspace", lambda ws, payload, ref=None: prepared.append(ref) or "")
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))

    assert fix.writeback_stage(7, 1, "skipped", "abc", "", "def", "42") == 1
    assert prepared == []
    assert comments and "output contract is broken" in comments[0]
    assert "Nothing was pushed" in comments[0]


# --- Local mypy gate + runtime guard (PR 25740) ---
#
# PR 25740 ping-ponged because the two verification axes were each only
# visible in CI: the agent deleted a runtime compat shim to silence mypy
# (pre-commit-only round, verification skipped, cpu-ut broke), then restored
# it byte-identically (cpu-ut round, mypy invisible locally, CI red again).
# The local mypy gate makes the type axis visible before the push; the
# runtime guard refuses semantic runtime edits in target-less rounds.


def test_build_fix_prompt_carries_the_mypy_durable_shapes():
    prompt = agent.build_fix_prompt({"digest": "d"}, 1)
    assert "mypy runs in CI" in prompt
    assert "load-bearing" in prompt
    assert "NEVER" in prompt
    assert "type: ignore[attr-defined]" in prompt
    assert '__dict__["X"] = module.Y' in prompt


def test_build_fix_prompt_warns_a_target_less_round_to_stay_comment_only():
    prompt = agent.build_fix_prompt({"digest": "d", "targets": []}, 1)
    assert "NO test targets" in prompt
    assert "refused" in prompt
    assert "behaviour-preserving" in prompt

    targeted = agent.build_fix_prompt({"digest": "d", "targets": ["tests/e2e/a.py"]}, 1)
    assert "NO test targets" not in targeted


def test_build_fix_prompt_names_the_gate_that_rejected_the_tree():
    prompt = agent.build_fix_prompt({"digest": "d"}, 1, gate_retry="attr-defined", gate_kind="mypy")
    assert "mypy gate rejected" in prompt

    default = agent.build_fix_prompt({"digest": "d"}, 1, gate_retry="F401 unused import")
    assert "ruff/pre-commit gate rejected" in default


def test_build_fix_prompt_names_the_duplicate_shape_for_ruff_retries():
    # PR 26608: a duplicate keyword argument after the pre-rebase is the
    # same adaptation auto-merged from both sides — the retry prompt must
    # say to delete ONE copy instead of inventing a new shape.
    prompt = agent.build_fix_prompt(
        {"digest": "d"},
        1,
        gate_retry='invalid-syntax: Duplicate keyword argument "sliding_window_cache_dtype"',
    )
    assert "Delete ONE copy" in prompt
    assert "NEVER keep both copies" in prompt

    # The mypy gate never reports that shape, so its retry prompt stays lean.
    mypy = agent.build_fix_prompt({"digest": "d"}, 1, gate_retry="attr-defined", gate_kind="mypy")
    assert "Delete ONE copy" not in mypy


def test_build_fix_prompt_carries_the_codeql_rule():
    # The CodeQL gate's own error already says "fix the flagged code or
    # suppress with justification" — the prompt must translate that into
    # the concrete fix shapes (loopback bind first, annotated suppression
    # as the gated fallback) instead of leaving the agent to guess.
    prompt = agent.build_fix_prompt({"digest": "d"}, 1)
    assert "CodeQL gate finding" in prompt
    assert "'127.0.0.1'" in prompt
    assert "annotation" in prompt


def test_is_runtime_path_mirrors_the_e2e_runtime_slice():
    assert fix._is_runtime_path("vllm_ascend/hisparse/__init__.py")
    assert fix._is_runtime_path("tests/e2e/foo.py")
    assert fix._is_runtime_path("examples/run.py")
    assert fix._is_runtime_path("conftest.py")
    assert not fix._is_runtime_path("tests/ut/core/test_a.py")
    assert not fix._is_runtime_path("docs/a.md")
    assert not fix._is_runtime_path(".github/workflows/pr_test.yaml")
    assert not fix._is_runtime_path("README.md")


def test_code_tokens_ignores_comments_and_blank_lines_only():
    before = "x = 1\ny = 2\n"
    comment_only = "x = 1  # main2main: keep\ny = 2\n\n# new note\n"
    assert fix._code_tokens(before) == fix._code_tokens(comment_only)

    # The sanctioned shape for a target-less mypy round: the ignore comment
    # cannot change runtime behaviour, so the token signature is unchanged.
    bare = "m.attr = m.other\n"
    ignored = "m.attr = m.other  # type: ignore[attr-defined]\n"
    assert fix._code_tokens(bare) == fix._code_tokens(ignored)

    assert fix._code_tokens(before) != fix._code_tokens("x = 1\ny = 3\n")
    assert fix._code_tokens("def broken(:\n") is None


def _runtime_repo(tmp_path):
    """A real git repo with one runtime and one tests/ut file committed."""
    repo = tmp_path / "repo"
    (repo / "vllm_ascend").mkdir(parents=True)
    (repo / "tests" / "ut").mkdir(parents=True)
    (repo / "vllm_ascend" / "shim.py").write_text("a = 1\n", encoding="utf-8")
    (repo / "tests" / "ut" / "t.py").write_text("b = 2\n", encoding="utf-8")
    author = ("-c", "user.name=test", "-c", "user.email=test@example.com")
    fix.git(repo, "init", "-q")
    fix.git(repo, *author, "add", "-A")
    fix.git(repo, *author, "commit", "-q", "-m", "init")
    return repo


def test_runtime_semantic_changes_skips_comment_only_edits(tmp_path):
    repo = _runtime_repo(tmp_path)
    (repo / "vllm_ascend" / "shim.py").write_text("a = 1  # type: ignore[attr-defined]\n", encoding="utf-8")
    (repo / "tests" / "ut" / "t.py").write_text("b = 3\n", encoding="utf-8")

    # The tests/ut edit is outside the runtime slice; the comment-only
    # runtime edit is behaviour-preserving.
    assert fix._runtime_semantic_changes(repo) == []


def test_runtime_semantic_changes_flags_code_new_and_deleted_files(tmp_path):
    repo = _runtime_repo(tmp_path)
    (repo / "vllm_ascend" / "shim.py").write_text("a = 2\n", encoding="utf-8")
    (repo / "vllm_ascend" / "new.py").write_text("c = 3\n", encoding="utf-8")
    (repo / "tests" / "ut" / "t.py").unlink()
    assert "tests/ut/t.py" not in fix._runtime_semantic_changes(repo)

    findings = fix._runtime_semantic_changes(repo)
    assert "vllm_ascend/shim.py" in findings
    assert "vllm_ascend/new.py" in findings


def test_runtime_semantic_changes_counts_docstring_edits(tmp_path):
    # A STRING token is not a comment: docstring edits stay semantic on
    # purpose (conservative; the refusal comment names the file anyway).
    repo = _runtime_repo(tmp_path)
    (repo / "vllm_ascend" / "shim.py").write_text('"""doc"""\na = 1\n', encoding="utf-8")
    assert fix._runtime_semantic_changes(repo) == ["vllm_ascend/shim.py"]


def test_mypy_targets_filters_to_the_ci_mypy_roots(monkeypatch, tmp_path):
    monkeypatch.setattr(
        fix,
        "changed_paths",
        lambda ws: [
            "vllm_ascend/hisparse/__init__.py",
            "tests/ut/models/test_a.py",
            "examples/run.py",
            "docs/gone.md",
            "tools/format.sh",
            ".github/workflows/x.yaml",
        ],
    )
    # CI's tools/mypy.sh type-checks vllm_ascend, examples AND the whole
    # tests tree — tests/ut included.
    assert fix._mypy_targets(tmp_path) == [
        "vllm_ascend/hisparse/__init__.py",
        "tests/ut/models/test_a.py",
        "examples/run.py",
    ]


def _mypy_harness(monkeypatch, tmp_path, returncode, stdout=""):
    """A workspace with a pinned vllm commit and a fake mypy run."""
    workspace = tmp_path / "ws"
    (workspace / ".github").mkdir(parents=True)
    (workspace / ".github" / "vllm-main-verified.commit").write_text(
        "1bafc737293f1bc52ae1240cf8eb6cc93c986138", encoding="utf-8"
    )
    monkeypatch.setattr(fix, "changed_paths", lambda ws: ["vllm_ascend/hisparse/__init__.py"])
    monkeypatch.setattr(fix, "_download_vllm_source", lambda pin: tmp_path / "vllm-src")
    # mypy may not be importable in the test env; the fake run below is the
    # thing under test, so an "install" must never reach the network.
    monkeypatch.setattr(fix, "pip_install", lambda *pkgs: True)

    class _Result:
        pass

    result = _Result()
    result.returncode = returncode
    result.stdout = stdout
    result.stderr = ""
    monkeypatch.setattr(
        fix.subprocess,
        "run",
        lambda *args, **kwargs: result,
    )
    return workspace


def test_verify_mypy_blocks_on_real_findings(monkeypatch, tmp_path):
    workspace = _mypy_harness(
        monkeypatch,
        tmp_path,
        1,
        "vllm_ascend/hisparse/__init__.py:20: error: Module has no attribute "
        '"HISPARSE_RESIDENT_SUFFIX"  [attr-defined]',
    )
    ok, note = fix.verify_mypy(workspace)
    assert not ok
    assert "attr-defined" in note


def test_verify_mypy_passes_a_clean_tree(monkeypatch, tmp_path):
    workspace = _mypy_harness(monkeypatch, tmp_path, 0, "Success: no issues found")
    ok, note = fix.verify_mypy(workspace)
    assert ok
    assert "mypy clean" in note


def test_verify_mypy_fails_open_on_tooling_errors(monkeypatch, tmp_path):
    workspace = _mypy_harness(monkeypatch, tmp_path, 2, "fatal error")
    ok, note = fix.verify_mypy(workspace)
    assert ok and "skipped" in note

    # mypy itself not installable: CI stays the gate.
    monkeypatch.setattr(fix, "pip_install", lambda *pkgs: False)
    import builtins

    real_import = builtins.__import__

    def no_mypy(name, *args, **kwargs):
        if name == "mypy":
            raise ImportError(name)
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", no_mypy)
    ok, note = fix.verify_mypy(workspace)
    assert ok and "not installable" in note


def test_verify_mypy_fails_open_without_a_pinned_commit(monkeypatch, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(fix, "changed_paths", lambda ws: ["vllm_ascend/x.py"])
    ok, note = fix.verify_mypy(workspace)
    assert ok and "no pinned vllm commit" in note


def test_verify_mypy_can_be_disabled(monkeypatch, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setenv(fix.MYPY_GATE_ENV, "0")
    ok, note = fix.verify_mypy(workspace)
    assert ok and "disabled" in note


def test_verify_mypy_skips_when_no_python_files_changed(monkeypatch, tmp_path):
    workspace = tmp_path / "ws"
    workspace.mkdir()
    monkeypatch.setattr(fix, "changed_paths", lambda ws: ["docs/a.md"])
    ok, note = fix.verify_mypy(workspace)
    assert ok and "no changed python files" in note


def test_apply_runs_one_mypy_gate_retry_and_pushes(monkeypatch, tmp_path):
    # PR 25740's restore round: ruff and the targeted UT verification were
    # green while CI mypy rejected the shim. The local mypy gate now hands
    # its output to one bounded agent retry before the push.
    calls = []
    evidence = scan_file(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {})

    state = {"mypy_calls": 0}

    def flaky_mypy(ws):
        state["mypy_calls"] += 1
        if state["mypy_calls"] == 1:
            return False, 'vllm_ascend/hisparse/__init__.py:20: error: Module has no attribute "X"  [attr-defined]'
        return True, "mypy clean"

    monkeypatch.setattr(fix, "verify_mypy", flaky_mypy)

    assert fix.apply_stage(7, 1, workspace, evidence) == 0

    assert state["mypy_calls"] == 2
    assert len(calls) == 2
    assert "mypy gate rejected" in calls[1]
    assert "attr-defined" in calls[1]
    assert (evidence / "agent-trace-r1-retry.jsonl").exists()


def test_apply_runs_one_ruff_gate_retry_and_pushes(monkeypatch, tmp_path):
    # PR 26608: the pre-rebase auto-merged the same adaptation onto both
    # sides, the duplicate keyword arguments surfaced at the ruff gate, and
    # the old fail-fast path burned the round's agent work with no retry.
    calls = []
    evidence = scan_file(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {})

    state = {"lint_calls": 0}

    def flaky_lint(ws):
        state["lint_calls"] += 1
        if state["lint_calls"] == 1:
            return False, 'ruff 0.14.0: invalid-syntax: Duplicate keyword argument "sliding_window_cache_dtype"'
        return True, "ruff clean"

    monkeypatch.setattr(fix, "lint_gate", flaky_lint)

    assert fix.apply_stage(7, 1, workspace, evidence) == 0

    assert state["lint_calls"] == 2
    assert len(calls) == 2
    assert "ruff gate rejected" in calls[1]
    # The retry prompt names the duplicate shape and how to resolve it.
    assert "Duplicate keyword argument" in calls[1]
    assert "Delete ONE copy" in calls[1]
    assert (evidence / "agent-trace-r1-retry.jsonl").exists()


def test_apply_blocks_the_push_when_mypy_stays_red(monkeypatch, tmp_path):
    calls = []
    comments = []
    pushed = []
    evidence = scan_file(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {})
    monkeypatch.setattr(
        fix,
        "verify_mypy",
        lambda ws: (False, 'x.py:1: error: Module has no attribute "X"  [attr-defined]'),
    )
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(fix, "git_net", lambda ws, *args, **kwargs: pushed.append(args) or "")

    assert fix.apply_stage(7, 1, workspace, evidence) == 1
    assert comments and "mypy" in comments[0]
    assert "nothing was pushed" in comments[0]
    assert not any(args[0] == "push" for args in pushed)


def test_apply_refuses_runtime_changes_in_a_target_less_round(monkeypatch, tmp_path):
    # PR 25740's deletion round: a pre-commit-only scan has no targets, so
    # nothing would verify the fix, and the agent deleted a runtime shim.
    calls = []
    comments = []
    pushed = []
    evidence = scan_file(tmp_path, targets=[], precommit_failed=True)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {})
    monkeypatch.setattr(
        fix,
        "_runtime_semantic_changes",
        lambda ws: ["vllm_ascend/hisparse/__init__.py"],
    )
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))
    monkeypatch.setattr(fix, "git", lambda ws, *args, **kwargs: pushed.append(args) or "")

    assert fix.apply_stage(7, 1, workspace, evidence) == 1
    assert comments and "refused to push" in comments[0]
    assert "vllm_ascend/hisparse/__init__.py" in comments[0]
    assert "type: ignore[attr-defined]" in comments[0]
    assert (evidence / "runtime-guard.md").exists()
    assert not any(args[0] == "push" for args in pushed)


def test_apply_allows_comment_only_runtime_edits_in_a_target_less_round(monkeypatch, tmp_path):
    calls = []
    evidence = scan_file(tmp_path, targets=[], precommit_failed=True)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {})
    monkeypatch.setattr(fix, "_runtime_semantic_changes", lambda ws: [])

    assert fix.apply_stage(7, 1, workspace, evidence) == 0
    assert not (evidence / "runtime-guard.md").exists()


def test_apply_runtime_guard_can_be_disabled(monkeypatch, tmp_path):
    calls = []
    evidence = scan_file(tmp_path, targets=[], precommit_failed=True)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {})
    monkeypatch.setattr(
        fix,
        "_runtime_semantic_changes",
        lambda ws: ["vllm_ascend/hisparse/__init__.py"],
    )
    monkeypatch.setenv(fix.RUNTIME_GUARD_ENV, "0")

    assert fix.apply_stage(7, 1, workspace, evidence) == 0


# --- Guard set: verify the UTs importing the changed runtime modules (PR 25714) ---


def _guard_workspace(tmp_path):
    workspace = tmp_path / "ws"
    (workspace / "tests" / "ut" / "hisparse").mkdir(parents=True)
    (workspace / "tests" / "ut" / "ops").mkdir(parents=True)
    (workspace / "tests" / "ut" / "hisparse" / "test_values.py").write_text(
        "from vllm_ascend import hisparse\n\n\ndef test_device():\n    assert hisparse.DEVICE\n",
        encoding="utf-8",
    )
    (workspace / "tests" / "ut" / "hisparse" / "test_submodule.py").write_text(
        "import vllm_ascend.hisparse.submodule as sub\n", encoding="utf-8"
    )
    (workspace / "tests" / "ut" / "ops" / "test_ops.py").write_text("from vllm_ascend.ops import x\n", encoding="utf-8")
    (workspace / "tests" / "ut" / "ops" / "test_sibling.py").write_text(
        "from vllm_ascend.ops import y\n", encoding="utf-8"
    )
    (workspace / "tests" / "ut" / "test_unrelated.py").write_text("import json\n", encoding="utf-8")
    return workspace


def test_guard_set_matches_both_import_shapes(tmp_path):
    """A package __init__ change reaches dotted, short-name and submodule imports."""
    workspace = _guard_workspace(tmp_path)

    guard = fix._guard_set_targets(workspace, ["vllm_ascend/hisparse/__init__.py"], {})

    assert sorted(guard) == [
        "tests/ut/hisparse/test_submodule.py",
        "tests/ut/hisparse/test_values.py",
    ]
    # A leaf module only reaches its own dotted name and its short-name import.
    assert fix._guard_set_targets(workspace, ["vllm_ascend/ops/x.py"], {}) == ["tests/ut/ops/test_ops.py"]
    both = fix._guard_set_targets(workspace, ["vllm_ascend/hisparse/__init__.py", "vllm_ascend/ops/x.py"], {})
    assert set(both) == {
        "tests/ut/hisparse/test_submodule.py",
        "tests/ut/hisparse/test_values.py",
        "tests/ut/ops/test_ops.py",
    }


def test_guard_set_skips_non_runtime_and_root_package_changes(tmp_path):
    workspace = _guard_workspace(tmp_path)
    assert fix._guard_set_targets(workspace, ["tests/ut/ops/test_ops.py", "docs/x.md"], {}) == []
    # The root package's __init__ matches every test; the full cpu-ut batch
    # is the only meaningful verification for it.
    assert fix._guard_set_targets(workspace, ["vllm_ascend/__init__.py"], {}) == []
    assert fix._guard_set_targets(workspace, [], {}) == []


def test_guard_set_excludes_files_that_already_carry_a_failed_target(tmp_path):
    workspace = _guard_workspace(tmp_path)
    scan = {"targets": ["tests/ut/hisparse/test_values.py::test_device"]}

    guard = fix._guard_set_targets(workspace, ["vllm_ascend/hisparse/__init__.py"], scan)

    assert guard == ["tests/ut/hisparse/test_submodule.py"]


def test_guard_set_can_be_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv(fix.GUARD_SET_ENV, "0")
    assert fix._guard_set_targets(_guard_workspace(tmp_path), ["vllm_ascend/hisparse/__init__.py"], {}) == []


def test_guard_set_caps_the_broadest_import_at_the_most_related_files(tmp_path, capsys):
    workspace = tmp_path / "ws"
    ut = workspace / "tests" / "ut"
    ut.mkdir(parents=True)
    (ut / "test_hisparse.py").write_text("from vllm_ascend import hisparse\n", encoding="utf-8")
    for i in range(fix.GUARD_SET_MAX_FILES + 3):
        (ut / f"test_generic_{i:02d}.py").write_text("import vllm_ascend.hisparse\n", encoding="utf-8")

    guard = fix._guard_set_targets(workspace, ["vllm_ascend/hisparse/__init__.py"], {})

    assert len(guard) == fix.GUARD_SET_MAX_FILES
    # The directly related file survives the cap; the alphabetical tail drops.
    assert "tests/ut/test_hisparse.py" in guard
    assert "tests/ut/test_generic_14.py" not in guard
    assert "capped" in capsys.readouterr().err


def test_route_for_verification_adds_the_guard_set_to_every_version_leg(monkeypatch, tmp_path):
    """Guard files have no failing version, so they ride on every leg."""
    workspace = _stub_workspace(tmp_path)
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    routed = []

    def fake_route(ws, targets, list_name="failed-targets.txt"):
        routed.append((list_name, list(targets)))
        return [
            {
                "runner": "cpu",
                "tests": " ".join(sorted(targets)),
                "num_npus": 1,
                "npu_type": "cpu",
                "partition_name": "cpu-0",
                "partition": "1-1",
            }
        ]

    monkeypatch.setattr(fix, "_route_targets", fake_route)
    guard = ["tests/ut/hisparse/test_values.py", "tests/ut/ops/test_x.py"]

    groups, matrix, versions = fix._route_for_verification(workspace, _scoped_scan(), guard=guard)

    assert [entry["vllm_version"] for entry in matrix] == ["978ffa43", "v0.34.0"]
    for entry in matrix:
        assert set(guard) <= set(json.loads(entry["test_groups"])[0]["tests"].split())
    # Each version's routing input carries its own failed targets plus the guard.
    assert routed[0][0] == "failed-targets-978ffa43.txt"
    assert routed[0][1] == [
        "tests/e2e/pull_request/one_card/test_t1.py",
        "tests/e2e/pull_request/two_card/test_t4.py",
        "tests/ut/hisparse/test_values.py",
        "tests/ut/ops/test_x.py",
    ]
    assert routed[1][0] == "failed-targets-v0.34.0.txt"
    # The legacy union output and the routing evidence both carry the guard.
    assert set(guard) <= set(groups[0]["tests"].split())
    assert (tmp_path / "fix" / "guard-set.txt").read_text(encoding="utf-8").splitlines() == guard
    assert versions == ["978ffa43", "v0.34.0"]


def test_route_for_verification_merges_the_guard_set_without_a_map(monkeypatch, tmp_path):
    workspace = _stub_workspace(tmp_path)
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    (workspace / "tests" / "ut" / "hisparse").mkdir(parents=True)
    (workspace / "tests" / "ut" / "hisparse" / "test_values.py").write_text(
        "from vllm_ascend import hisparse\n", encoding="utf-8"
    )
    scan = {"targets": ["tests/ut/test_a.py"], "vllm_versions": ["978ffa43", "v0.34.0"]}
    guard = ["tests/ut/hisparse/test_values.py"]

    groups, matrix, versions = fix._route_for_verification(workspace, scan, guard=guard)

    assert set(groups[0]["tests"].split()) == {"tests/ut/test_a.py", "tests/ut/hisparse/test_values.py"}
    for entry in matrix:
        assert json.loads(entry["test_groups"]) == groups
    assert versions == ["978ffa43", "v0.34.0"]


def test_route_for_verification_without_a_guard_set_stays_byte_compatible(monkeypatch, tmp_path):
    workspace = _stub_workspace(tmp_path)
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.delenv("GITHUB_OUTPUT", raising=False)
    scan = {"targets": ["tests/ut/test_a.py"], "vllm_versions": ["v0.34.0"]}

    groups, matrix, versions = fix._route_for_verification(workspace, scan)

    assert groups[0]["tests"] == "tests/ut/test_a.py"
    assert not (tmp_path / "fix" / "guard-set.txt").exists()


def test_apply_verifies_the_guard_set_in_a_target_less_round(monkeypatch, tmp_path, capsys):
    """A target-less round with runtime edits is verified, not refused, when
    tests/ut files import the changed modules ? the related UTs become the
    verification targets (PR 25714's stale-assertion shape never reaches the
    push unverified)."""
    calls = []
    evidence = scan_file(tmp_path, targets=[], precommit_failed=True)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {})
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.setattr(fix, "_runtime_semantic_changes", lambda ws: ["vllm_ascend/hisparse/__init__.py"])
    monkeypatch.setattr(
        fix,
        "_guard_set_targets",
        lambda ws, changed, scan: ["tests/ut/hisparse/test_values.py"],
    )
    routed = []

    def fake_route(ws, targets, list_name="failed-targets.txt"):
        routed.append(list(targets))
        return [
            {
                "runner": "linux-amd64-cpu-2-hk",
                "tests": " ".join(targets),
                "num_npus": 1,
                "npu_type": "cpu",
                "partition_name": "cpu-0",
                "partition": "1-1",
            }
        ]

    monkeypatch.setattr(fix, "_route_targets", fake_route)

    assert fix.apply_stage(7, 1, workspace, evidence) == 0

    assert routed == [["tests/ut/hisparse/test_values.py"]]
    result = json.loads(capsys.readouterr().out)
    assert result["has_targets"] is True
    assert result["guard_set"] == "tests/ut/hisparse/test_values.py"
    assert not (evidence / "runtime-guard.md").exists()


def test_apply_coverage_retry_names_the_guard_set_files(monkeypatch, tmp_path):
    """The retry agent sees which previously-green tests import the modules it
    changed, so it can update their assertions in the same round."""
    calls = []
    evidence = scan_file(tmp_path, checks=_lane_scan()["checks"])
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {})
    monkeypatch.setattr(fix, "FIX_DIR", tmp_path / "fix")
    monkeypatch.setattr(fix, "_runtime_semantic_changes", lambda ws: ["vllm_ascend/hisparse/__init__.py"])
    monkeypatch.setattr(
        fix,
        "_guard_set_targets",
        lambda ws, changed, scan: ["tests/ut/hisparse/test_values.py"],
    )

    assert fix.apply_stage(7, 1, workspace, evidence) == 0

    assert len(calls) == 2
    assert "tests/ut/hisparse/test_values.py" in calls[1]
    assert "previously-green" in calls[1]


def test_apply_leaves_the_guard_set_out_when_no_runtime_module_changed(monkeypatch, tmp_path):
    """A comment-only or test-only fix adds no guard targets to the routing."""
    calls = []
    evidence = scan_file(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(fix, "load_fix_summary", lambda: {})
    routed = []

    def fake_route(ws, targets, list_name="failed-targets.txt"):
        routed.append(list(targets))
        return [
            {
                "runner": "linux-amd64-cpu-2-hk",
                "tests": " ".join(targets),
                "num_npus": 1,
                "npu_type": "cpu",
                "partition_name": "cpu-0",
                "partition": "1-1",
            }
        ]

    monkeypatch.setattr(fix, "_route_targets", fake_route)

    assert fix.apply_stage(7, 1, workspace, evidence) == 0

    assert routed == [["tests/e2e/foo.py::test_bar"]]


def test_build_fix_prompt_carries_the_guard_set_rule():
    prompt = agent.build_fix_prompt({"digest": "d"}, 1)
    assert "previously-green" in prompt
    assert "tests/ut" in prompt


# --- Pre-rebase (PR 25909: the verify legs rebase onto a main snapshot, so a
# --- stale branch is a guaranteed late failure past every agent round) ---


def test_apply_pre_rebases_the_workspace_before_the_agent(monkeypatch, tmp_path):
    calls = []
    evidence = scan_file(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(
        fix, "pre_rebase",
        lambda ws: calls.append("rebase") or {
            "ok": True, "mode": "rebased", "moved": True, "base_sha": "f" * 40,
            "conflicts": ["tests/ut/models/qwen4_exp/test_hisparse.py"], "rounds": 1,
            "head": "n" * 40,
        },
    )

    assert fix.apply_stage(7, 1, workspace, evidence) == 0
    # The agent works on the rebased tree, never before it.
    assert calls[0] == "rebase"
    assert calls[1]  # the agent prompt


def test_apply_stops_when_the_pre_rebase_cannot_be_resolved(monkeypatch, tmp_path):
    comments = []
    calls = []
    evidence = scan_file(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(
        fix, "pre_rebase",
        lambda ws: {"ok": False, "mode": "conflict", "detail": "unresolvable",
                   "base_sha": "f" * 40, "moved": False})
    monkeypatch.setattr(fix, "comment", lambda pr, body: comments.append(body))

    assert fix.apply_stage(7, 1, workspace, evidence) == 1
    # The agent round is never burned on a branch that cannot verify.
    assert calls == []
    assert comments and "Run `/main2main --rebase` first" in comments[0]


def test_apply_round_two_also_pre_rebases(monkeypatch, tmp_path):
    calls = []
    evidence = scan_file(tmp_path, round=2)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(
        fix, "pre_rebase",
        lambda ws: calls.append("rebase") or {
            "ok": True, "mode": "clean", "moved": False, "base_sha": "f" * 40,
            "conflicts": [], "rounds": 0, "head": "n" * 40,
        },
    )

    assert fix.apply_stage(7, 2, workspace, evidence) == 0
    # Round 2 continues from the previous verify branch, and that branch is
    # pre-rebased the same way — main may have moved during round 1.
    assert calls[0] == "rebase"


def test_apply_pre_rebase_can_be_disabled(monkeypatch, tmp_path):
    monkeypatch.setenv("MAIN2MAIN_FIX_PRE_REBASE", "0")
    calls = []
    evidence = scan_file(tmp_path)
    workspace = tmp_path / "ws"
    workspace.mkdir()
    _apply_harness(monkeypatch, tmp_path, calls)
    monkeypatch.setattr(
        fix, "pre_rebase",
        lambda ws: calls.append("rebase") or {"ok": True, "moved": False})

    assert fix.apply_stage(7, 1, workspace, evidence) == 0
    assert "rebase" not in calls
