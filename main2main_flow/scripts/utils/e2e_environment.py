# SPDX-License-Identifier: Apache-2.0
"""Evidence for serial retries and explicit port collisions in main E2E."""

import re
from pathlib import Path

from main2main_flow.scripts.utils.ci_log_summary import clean_line


_BIND = re.compile(
    r"\bEADDRINUSE\b|\bAddress already in use\b|"
    r"Communication_Error_Bind_IP_Port\(EI0019\).*already (?:been )?bound",
    re.I)
_DEVICE = re.compile(
    r"error code(?: is |:\s*)(?:107020|507014)\b|notify wait timeout|"
    r"event wait timeout|aicore (?:execution times out|timeout)|fault kernel_name=",
    re.I)
_OTHER_FAILURE = re.compile(
    r"\b(?:AssertionError|TypeError|ValueError|ImportError|ModuleNotFoundError|"
    r"AttributeError|IndexError|KeyError|NotImplementedError|SyntaxError|"
    r"ZeroDivisionError|OutOfMemoryError):|^E\s+assert |^ERROR (?:collecting |tests/)"
    r"|\b[1-9]\d* errors?\b", re.I)
_EXCEPTION = re.compile(r"\b(?:[\w.]+Error|[\w.]*Exception):\s+(.+)")
_FAILED = re.compile(r"^FAILED (tests/\S+)\s+-\s+(.+)")


def contention(suite: dict) -> str:
    """Only a complete, unambiguous bind failure can earn an exemption.

    EI0019 can be historical context printed alongside a real kernel error.
    Such mixed logs and standalone device timeouts only warrant isolation.
    """
    if (suite.get("ci_result") != "failed" or suite.get("run_suite_exit_code") != 1
            or suite.get("summary_error")):
        return ""
    bind = device = mixed = False
    failures = {}
    try:
        with Path(suite.get("log_path") or "").open(encoding="utf-8", errors="replace") as log:
            for raw in log:
                line = clean_line(raw).strip()
                has_bind = bool(_BIND.search(line))
                bind |= has_bind
                device |= bool(_DEVICE.search(line))
                mixed |= bool(_OTHER_FAILURE.search(line))
                if not has_bind and (error := _EXCEPTION.search(line)):
                    if not error[1].startswith("Engine core initialization failed"):
                        mixed = True
                if match := _FAILED.match(line):
                    if match[1] in failures and failures[match[1]] != match[2]:
                        mixed = True
                    failures[match[1]] = match[2]
                elif line.startswith("FAILED tests/"):
                    mixed = True
    except OSError:
        return ""
    if device:
        return "device_timeout"
    if not bind:
        return ""
    if mixed or not failures or len(failures) != suite.get("failed_test_cases_count"):
        return "possible_contention"
    for message in failures.values():
        wrapper = len(failures) == 1 and message.startswith("RuntimeError: Engine core initialization failed")
        if not _BIND.search(message) and not wrapper:
            return "possible_contention"
    return "port_conflict"


def confirm_port_conflict(first: str, retry: dict) -> bool:
    """Keep the raw exit code/log, and use the runner's existing environment verdict."""
    if first != "port_conflict" or contention(retry) != first:
        return False
    retry.update(ci_result="env_flake_pass", environment_reason=first,
                 code_bugs_count=0, env_flakes_count=retry["failed_test_cases_count"])
    return True
