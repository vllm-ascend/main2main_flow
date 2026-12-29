# SPDX-License-Identifier: Apache-2.0
"""Run-local evidence for avoiding repeated E2E repairs. Never grants a pass."""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
from contextlib import ExitStack
from pathlib import Path

from main2main_flow.scripts.utils.run_tests import PASS_RESULTS, run_tests
from main2main_flow.scripts.utils.utils import run_git, ts_print


def ordinary_failure(suite: dict) -> bool:
    """Only pytest's tests-failed exit qualifies, never a broken runner."""
    return (suite.get("ci_result") == "failed"
            and suite.get("run_suite_exit_code") == 1
            and not suite.get("summary_error"))


_FRAME = re.compile(r'File "(?:[^"]*/)?((?:vllm_ascend|vllm)/[^"]+\.py)", line (\d+), in (\S+)')
_PYTEST_FRAME = re.compile(r"^((?:vllm_ascend|vllm)/[\w./-]+\.py):(\d+): in (\S+)")
_DEVICE_ERROR = re.compile(r"error code(?: is |:\s*)(\d+)|fault kernel_name=([\w.]+)")


def _fingerprint(suite: dict, ascend: Path, vllm: Path) -> str | None:
    """Require the actual nodes, exception, stack and source bytes on both trees."""
    try:
        summary = json.loads(Path(suite["summary_path"]).read_bytes())
        nodes = sorted(set(summary["failed_test_cases"]))
        selector = suite["test"]
        test_file = selector.split("::")[0]
        if (not nodes or any(not n.startswith(test_file + "::")
                             or not (n == selector or n.startswith((selector + "::", selector + "[")))
                             for n in nodes)):
            return None
        errors = []
        covered = set()
        for bug in summary["code_bugs"]:
            message = bug["error_message"].strip()
            if not message or not bug["error_type"]:
                return None
            cases = sorted(bug["failed_test_cases"])
            covered.update(cases)
            errors.append((cases, bug["error_type"], message))
        if covered != set(nodes):
            return None

        # Worker IDs, timestamps and stream numbers vary between executions.
        # The pytest wrapper alone ("Engine core initialization failed") can
        # conceal unrelated device failures, e.g. 107020 vs 507014.
        frames = set()
        devices = set()
        with Path(suite["log_path"]).open(encoding="utf-8", errors="replace") as log:
            for line in log:
                if "File " in line:
                    frames.update(_FRAME.findall(line))
                elif line.startswith(("vllm/", "vllm_ascend/")):
                    frames.update(_PYTEST_FRAME.findall(line))
                if "error code" in line or "fault kernel_name=" in line:
                    devices.update(_DEVICE_ERROR.findall(line))
        if not frames or (not devices and any("Engine core initialization failed" in e[2]
                                             for e in errors)):
            return None

        digest = hashlib.sha256(json.dumps(
            [sorted(errors), sorted(frames), sorted(devices)]).encode())
        for name in sorted({test_file, *(frame[0] for frame in frames)}):
            root = (vllm if name.startswith("vllm/") else ascend).resolve()
            source = (root / name).resolve()
            if not source.is_relative_to(root) or not source.is_file():
                return None
            digest.update(hashlib.sha256(source.read_bytes()).digest())
        return digest.hexdigest()
    except (OSError, ValueError, TypeError, AttributeError, KeyError, RuntimeError):
        return None


def _evidence(suites: dict, ascend: Path, vllm: Path) -> dict[str, str]:
    evidence = {}
    for name, suite in suites.items():
        if suite.get("ci_result") in PASS_RESULTS:
            continue
        if not ordinary_failure(suite) or suite.get("test") != name:
            return {}
        key = _fingerprint(suite, ascend, vllm)
        if not key:
            return {}
        evidence[name] = key
    return evidence


class E2EHistory:
    """A fresh history per process_steps invocation, never read from old artifacts."""

    def __init__(self, ascend: Path, vllm: Path, ascend_ref: str, vllm_ref: str, workspace: Path):
        self.ascend, self.vllm = ascend, vllm
        self.ascend_ref, self.vllm_ref = ascend_ref, vllm_ref
        self.directory = workspace / "base_e2e"
        self.baseline: set[str] = set()
        self.probed: set[str] = set()
        self.previous: dict[str, str] = {}
        self.deferred: dict[str, str] = {}
        self._reports: dict[str, dict] = {}
        self.probes = 0

    def pending_at_gate(self, cases: list[str], limit: int) -> set[str]:
        """Rehash the prior test and traceback sources against today's checkouts.

        Never drop a whole file because a single node in it was deferred.
        Missing evidence or a changed source requires a normal step run.
        """
        if (not self.deferred or len(self.deferred) > limit
                or os.getenv("MAIN2MAIN_RUN_TESTS_REMOTE")
                or os.getenv("MAIN2MAIN_REUSE_DEFERRED_E2E", "1") == "0"):
            return set()
        return {name for name in cases if "::" in name and name in self.deferred and name in self._reports
                and _fingerprint(self._reports[name], self.ascend, self.vllm) == self.deferred[name]}

    def _probe(self, tests: list[str], timeouts: dict[str, int] | None) -> dict[str, str]:
        """Use detached copies of the actual kickoff pair, never reset or pip install."""
        self.probes += 1
        ts_print(f"[base_e2e] checking {tests} on Ascend {self.ascend_ref[:12]} "
                 f"and vLLM {self.vllm_ref[:12]}")
        with tempfile.TemporaryDirectory(prefix="m2m-base-") as tmp, ExitStack() as stack:
            ascend, vllm = Path(tmp) / "ascend", Path(tmp) / "upstream"
            for repo, ref, target in ((self.ascend, self.ascend_ref, ascend),
                                      (self.vllm, self.vllm_ref, vllm)):
                run_git(repo, "worktree", "add", "--detach", str(target), ref)
                stack.callback(run_git, repo, "worktree", "remove", "--force", str(target))
            result = run_tests(
                vllm_path=vllm, vllm_commit=self.vllm_ref,
                ascend_path=ascend, ascend_commit=self.ascend_ref,
                step_id="base_e2e", round_number=self.probes, log_dir=self.directory.parent,
                test_cases=tests, test_timeouts=timeouts, skip_setup=True, use_vllm_source=True)
            suites = result.get("suite_results", {})
            if result.get("ci_result") != "failed" or set(suites) != set(tests):
                return {}
            return _evidence(suites, ascend, vllm)

    def observe(self, step: str, attempt: int, result: dict, limit: int,
                timeouts: dict[str, int] | None) -> str:
        """Return an early deferral reason only for a complete, recurring failure set."""
        suites = result.get("suite_results") or {}
        previous, self.previous = self.previous, {}
        if not isinstance(suites, dict) or os.getenv("MAIN2MAIN_RUN_TESTS_REMOTE"):
            return ""
        for name, row in suites.items():
            if isinstance(row, dict) and row.get("ci_result") in PASS_RESULTS:
                # A green file also supersedes a previously red retry node.
                for selector in list(self.deferred):
                    if selector == name or selector.startswith((name + "::", name + "[")):
                        self.deferred.pop(selector)
        if (limit <= 0 or result.get("ci_result") != "failed"
                or not all(isinstance(row, dict) for row in suites.values())
                or set(result.get("tests") or []) - suites.keys()
                or sum(row.get("ci_result") not in PASS_RESULTS
                       for row in suites.values()) > limit):
            return ""
        current = _evidence(suites, self.ascend, self.vllm)
        if not current:
            return ""
        self.previous = current
        for name in current:
            self._reports[name] = suites[name]
        # A full-file run followed by pytest's exact node selector still
        # describes the same failure. The fingerprint includes every node ID.
        missing = sorted(name for name in current if name not in self.probed
                         and name.split("::")[0] not in self.probed)
        if (missing and self.ascend_ref and self.vllm_ref
                and os.getenv("MAIN2MAIN_E2E_BASELINE", "1") != "0"):
            self.probed.update(missing)
            try:
                self.baseline.update(self._probe(missing, timeouts).values())
            except (Exception, SystemExit) as exc:
                ts_print(f"[base_e2e] probe unavailable ({type(exc).__name__}), "
                         "retaining normal retry policy")

        reason = ""
        signatures = set(current.values())
        if signatures <= self.baseline:
            reason = "reproduced on kickoff baseline"
        elif signatures <= set(self.deferred.values()):
            reason = "same failure as a deferred step"
        elif attempt and sorted(current.values()) == sorted(previous.values()):
            reason = "repeated failure on unchanged traceback sources"
        report = {"step": step, "round": attempt, "ascend_ref": self.ascend_ref,
                  "vllm_ref": self.vllm_ref, "fingerprints": current,
                  "baseline_matches": sorted(k for k in current if current[k] in self.baseline),
                  "defer_reason": reason}
        try:
            self.directory.mkdir(parents=True, exist_ok=True)
            with (self.directory / "comparisons.jsonl").open("a", encoding="utf-8") as out:
                out.write(json.dumps(report) + "\n")
        except OSError as exc:
            ts_print(f"[base_e2e] cannot record comparison: {exc}")
        return reason

    def unconfirmed(self, failing: list[str], suites: dict) -> list[str]:
        """An attempted comparison without a matching failure cannot prove inheritance."""
        return [name for name in failing
                if (name in self.probed or name.split("::")[0] in self.probed)
                and not self.matches_baseline({name: suites[name]}, [name])]

    def matches_baseline(self, suites: dict, failing: list[str]) -> bool:
        if not failing or not self.baseline:
            return False
        evidence = _evidence(suites, self.ascend, self.vllm)
        return set(evidence) == set(failing) and set(evidence.values()) <= self.baseline
