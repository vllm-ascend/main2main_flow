# SPDX-License-Identifier: Apache-2.0
"""Bound feedback after a gate adapter edits unit tests."""

import ast
from pathlib import Path

from main2main_flow.scripts.utils.utils import ts_print


def snapshot_ut(repo: Path) -> dict[str, bytes]:
    """Capture pre-fix worktree bytes, including earlier uncommitted repairs."""
    root = repo.resolve()
    files = {}
    for path in (root / "tests/ut").rglob("*.py"):
        if path.is_file() and path.resolve() == path:
            files[path.relative_to(root).as_posix()] = path.read_bytes()
    return files


def _expectations(data: bytes) -> list[str]:
    """Compare assertions and expected values independent of comments/format."""
    result = []
    for node in ast.walk(ast.parse(data)):
        if isinstance(node, ast.Assert):
            result.append(ast.dump(node))
        elif isinstance(node, ast.Call):
            name = getattr(node.func, "attr", getattr(node.func, "id", ""))
            if name.startswith("assert") or name in {"raises", "fail"}:
                result.append(ast.dump(node))
        elif isinstance(node, (ast.Assign, ast.AnnAssign)) and node.value is not None:
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            for target in targets:
                if isinstance(target, ast.Name) and target.id.startswith("expected"):
                    result.append(target.id + "=" + ast.dump(node.value))
    return result


def check_ut_edits(repo: Path, before: dict[str, bytes], scope: dict) -> None:
    """Guard type-only fixes and run early mypy alongside reduced CPU UT."""
    checks = scope["checks"]
    after = snapshot_ut(repo)
    changed = sorted(name for name in after if before.get(name) != after[name])
    if set(checks) == {"mypy"}:
        for name, original in before.items():
            if after.get(name) == original:
                continue
            try:
                if name in after and _expectations(original) == _expectations(after[name]):
                    continue
            except (SyntaxError, ValueError):
                pass
            path = repo.resolve() / name
            if path.resolve() != path:
                raise ValueError(f"unsafe UT restore path: {name}")
            ts_print(f"[final_quality_gate] restoring {name}: mypy-only repair "
                     "removed the test, changed expectations or broke parsing")
            path.parent.mkdir(parents=True, exist_ok=True)
            path.write_bytes(original)
    elif "ut" in checks and "mypy" not in checks and changed:
        checks.append("mypy")
        scope.update(mypy_targets=changed, mypy_versions=["3.10"], mypy_release=True,
                     note="reduced round: previous failures plus type checks on edited UT files")
        ts_print(f"[final_quality_gate] checking types on {len(changed)} edited "
                 "UT file(s) alongside the focused UT rerun")
