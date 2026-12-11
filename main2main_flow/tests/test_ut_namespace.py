"""The UT batch's pytest plugin: namespace shims and the log-handler guard.

Run 48709591650 (no PR): 148 ``FileNotFoundError`` nodes on BOTH UT lanes —
``FileHandler(delay=True)`` opened its file only on the next test's first log
record, by which time the temp directory the handler pointed at was gone.
The main lane's copies were absorbed by the per-run base-tree snapshot; the
release lane's were not, and the gate's post-fix confirmation lost the PR.
"""
from __future__ import annotations

import logging

from main2main_flow.scripts.utils import ut_namespace as plugin


def _emit(handler: logging.FileHandler, message: str = "hello") -> None:
    handler.emit(logging.LogRecord(
        "vllm_ascend", logging.INFO, __file__, 1, message, None, None))


def test_log_handler_guard_recreates_a_removed_log_dir(tmp_path):
    plugin._install_log_handler_guard()
    log_path = tmp_path / "ascend" / "log" / "vllm_ascend" / "run.log"
    handler = logging.FileHandler(log_path, delay=True, encoding="utf-8")
    try:
        # The directory was torn down after the handler was created — the
        # shape that used to raise FileNotFoundError out of FileHandler.emit.
        assert not log_path.parent.exists()
        _emit(handler)
        assert log_path.read_text(encoding="utf-8").strip() == "hello"
    finally:
        handler.close()


def test_log_handler_guard_leaves_a_live_dir_alone(tmp_path):
    plugin._install_log_handler_guard()
    log_path = tmp_path / "logs" / "run.log"
    log_path.parent.mkdir()
    handler = logging.FileHandler(log_path, delay=True, encoding="utf-8")
    try:
        _emit(handler)
        assert handler.baseFilename == str(log_path)
        assert log_path.read_text(encoding="utf-8").strip() == "hello"
    finally:
        handler.close()


def test_log_handler_guard_install_is_idempotent():
    plugin._install_log_handler_guard()
    first = logging.FileHandler._open
    plugin._install_log_handler_guard()
    assert logging.FileHandler._open is first
