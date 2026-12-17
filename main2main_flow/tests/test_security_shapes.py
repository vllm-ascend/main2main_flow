"""security_shapes: the CI CodeQL gate's blocking literal shapes, offline.

Every semantic in these tests is aligned with codeql_gate.py's own
docstring (verified against the script): only NEW findings block, the
exclusion key is ``(rule, path)`` — line-independent — and an inline
``# codeql[<rule>]`` suppression means the alert is never generated.
"""
import json

from main2main_flow.scripts.utils import security_shapes as shapes_mod

RULE = shapes_mod.RULE_BIND_ALL_INTERFACES


def _repo_with(tmp_path, name, content):
    repo = tmp_path / "ascend"
    repo.mkdir(exist_ok=True)
    target = repo / name
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return repo


def test_flags_an_added_bind_to_all_interfaces(tmp_path):
    # PR 26608's shape: the adapter's new test bound its socket to '' (all
    # interfaces) and the CI CodeQL gate rejected the PR after the push.
    repo = _repo_with(
        tmp_path, "tests/ut/distributed/ascend_store/test_request_lifecycle.py",
        "sock.bind(('', 8080))\n")
    added = [{"file": "tests/ut/distributed/ascend_store/test_request_lifecycle.py",
              "line_no": "1", "text": "sock.bind(('', 8080))"}]

    result = shapes_mod.check_security_shapes(repo, added)

    assert len(result["violations"]) == 1
    violation = result["violations"][0]
    assert violation.startswith(
        f"{RULE} at tests/ut/distributed/ascend_store/"
        "test_request_lifecycle.py:1:")
    # Self-describing: the adapter works from this string alone.
    assert "'127.0.0.1'" in violation
    assert f"# codeql[{RULE}]" in violation
    assert result["detail"].startswith("1 new security-shape violation")


def test_a_shape_pre_existing_outside_the_added_lines_exempts_the_file(tmp_path):
    # codeql_gate's exclusion key is (rule, path) — line-INDEPENDENT: a
    # pre-existing alert is not re-reported and a SECOND instance of the
    # same rule in the same file is not flagged either (the script's own
    # documented trade-off).  The offline approximation: a shape the file
    # already carries outside the added lines exempts the whole file.
    content = ("sock.bind(('0.0.0.0', 8000))\n"
               "sock.bind(('::', 8080))\n")
    repo = _repo_with(tmp_path, "tests/ut/net/test_a.py", content)
    added = [{"file": "tests/ut/net/test_a.py", "line_no": "2",
              "text": "sock.bind(('::', 8080))"}]

    result = shapes_mod.check_security_shapes(repo, added)

    assert result["violations"] == []
    assert "exempt" in result["detail"]


def test_an_edited_pre_existing_call_still_counts_as_new(tmp_path):
    # The whole line range of a pre-existing call is NOT the test — the
    # ADDED lines are: editing only the middle line of a multi-line call
    # (host variable -> '') introduces the shape, and CI would flag it.
    content = ("sock.bind((\n"
               "    '', 8080))\n")
    repo = _repo_with(tmp_path, "tests/ut/net/test_b.py", content)
    added = [{"file": "tests/ut/net/test_b.py", "line_no": "2",
              "text": "    '', 8080))"}]

    result = shapes_mod.check_security_shapes(repo, added)

    assert len(result["violations"]) == 1
    assert ":1:" in result["violations"][0]


def test_codeql_inline_suppression_is_honored(tmp_path):
    # CodeQL's native suppression ('# codeql[<rule>]' — the alert is never
    # generated) must be honored here too, or an adapter that follows the
    # fix prompt's suppression guidance would be re-flagged by this very
    # check and ping-pong the gate.
    content = (f"sock.bind(('', 8080))  # codeql[{RULE}]\n")
    repo = _repo_with(tmp_path, "tests/ut/net/test_c.py", content)
    added = [{"file": "tests/ut/net/test_c.py", "line_no": "1",
              "text": content}]

    result = shapes_mod.check_security_shapes(repo, added)
    assert result["violations"] == []

    # ...and the line ABOVE the call suppresses too (multi-line calls).
    content2 = (f"# codeql[{RULE}]\n"
                "sock.bind(('', 8080))\n")
    repo2 = _repo_with(tmp_path, "tests/ut/net/test_c.py", content2)
    added2 = [{"file": "tests/ut/net/test_c.py", "line_no": "2",
               "text": "sock.bind(('', 8080))"}]

    result2 = shapes_mod.check_security_shapes(repo2, added2)
    assert result2["violations"] == []


def test_literal_shapes_only_safe_and_bare_forms(tmp_path):
    # Data-flow hosts are CodeQL's job, not this check's — a false positive
    # costs an adapter-fix round.  Loopback, variable hosts and non-bind
    # calls never flag; the bare-string bind form ('0.0.0.0') does.
    content = ("sock.bind(('127.0.0.1', 8080))\n"
               "sock.bind((host, 8080))\n"
               "httpd.serve('0.0.0.0', 8080)\n"
               "sock.bind('0.0.0.0')\n")
    repo = _repo_with(tmp_path, "tests/ut/net/test_d.py", content)
    added = [{"file": "tests/ut/net/test_d.py", "line_no": str(n),
              "text": line} for n, line in enumerate(content.splitlines(), 1)]

    result = shapes_mod.check_security_shapes(repo, added)

    assert len(result["violations"]) == 1
    assert ":4:" in result["violations"][0]


def test_disabled_via_env(monkeypatch, tmp_path):
    monkeypatch.setenv("MAIN2MAIN_SECURITY_SHAPES", "0")
    repo = _repo_with(tmp_path, "tests/ut/net/test_e.py", "x\n")
    added = [{"file": "tests/ut/net/test_e.py", "line_no": "1", "text": "x"}]

    result = shapes_mod.check_security_shapes(repo, added)

    assert result["violations"] == []
    assert result["skipped"] is True
    assert "MAIN2MAIN_SECURITY_SHAPES=0" in result["detail"]


def test_non_python_and_unreadable_files_neither_crash_nor_flag(tmp_path):
    repo = _repo_with(tmp_path, "tools/serve.py", "sock.bind(('', 8080))\n")
    # A non-python file is never CodeQL's python lane and never ours.
    added = [
        {"file": "docs/serve.txt", "line_no": "1",
         "text": "sock.bind(('', 8080))"},
        # A .py path that does not exist on disk: recorded as unchecked in
        # the detail instead of crashing the step.
        {"file": "gone/worker.py", "line_no": "1", "text": "x"},
    ]

    result = shapes_mod.check_security_shapes(repo, added)

    assert result["violations"] == []
    assert "unreadable" in result["detail"]


def test_gate_reduced_scope_picks_up_security_shapes(tmp_path):
    # failed_scope_from feeds the check name back into the next gate round
    # automatically — a security-shape failure must re-run exactly itself.
    from main2main_flow.scripts.utils.final_quality_gate import failed_scope_from

    gate = {
        "checks": [{"name": "security-shapes", "passed": False,
                    "violations": ["py/... at tests/ut/x.py:1"],
                    "harness_error": False}],
        "harness_only": False,
        "failed_ut_nodes": [],
    }
    path = tmp_path / "quality_gate.json"
    path.write_text(json.dumps(gate), encoding="utf-8")

    assert failed_scope_from(path)["checks"] == ["security-shapes"]
