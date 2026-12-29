"""CPU-UT batch runner for the main2main quality gate.

Standalone module (not embedded in pre_ci_check.py): collects the
CPU-routed ``tests/ut`` files and runs them in a single-process pytest
batch against the target main vllm checkout, mirroring vllm-ascend's
``run_selected_tests.sh`` cpu-ut batch.

Key mechanisms:
- **Fake npu-smi on the PATH**: vllm-ascend's tests/ut/conftest.py checks
  ``npu-smi info`` to decide whether to mock torch_npu.  A fake npu-smi
  (exit 1) forces the mock path even on an NPU runner, exactly like CI's
  CPU runner.
- **Single-process-per-shard batch**: ALL files in one pytest process per
  shard (CI-aligned, fast) in pytest's collection order — no per-file
  isolation list, which would rot as upstream's tests evolve (see the order
  note in _collect_cpu_ut_files and the polluter note in check_ut).  Shards
  are contiguous slices of that order so no test gains a predecessor; the
  per-test cost is uniform, so MAIN2MAIN_UT_SHARDS scales near-linearly.
- **--continue-on-collection-errors**: one file failing to import no
  longer aborts the whole batch and masks every other test.
- **ut_namespace plugin**: PYTHONPATH=<ascend>:<vllm> makes
  vllm's regular ``examples/`` package shadow ascend's namespace
  ``examples/`` — the plugin pre-registers the ascend dir so collection
  matches real CI (vllm installed, no examples/ on sys.path).
"""
from __future__ import annotations

import json
import os
import re
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

from main2main_flow.scripts.utils.utils import (
    WORKSPACE_DIR,
    pip_install_with_fallback,
    ts_print,
)

_BALANCE_TAG_BODY_TEST = "test_schedule_body_matches_pinned_release_tag"

# Fixed ports bound by vllm-ascend's disaggregated_prefill_v1 proxy example
# tests.  A pytest batch that exits can leave a uvicorn/proxy worker behind
# holding one of these, so the next lane (even serialized) dies with
# ``Address already in use`` (run 50227678329: main lane passed, release lane
# failed all 8 layerwise-proxy setups on 19181, in both serial confirmation
# and the reduced round).  ``MAIN2MAIN_UT_FIXED_PORTS`` adds comma/space
# separated ports (``0`` disables the list), ``MAIN2MAIN_UT_PORT_CLEANUP=0``
# disables the cleanup entirely.
_UT_FIXED_PORTS: tuple[int, ...] = (19001, 19002, 19080, 19101, 19102, 19181)
_UT_PORT_OWNER_TOKENS = (
    "uvicorn",
    "load_balance_proxy",
    "proxy_layerwise",
    "disaggregated_prefill",
    "proxy_server",
)
_ADDRESS_IN_USE_RE = re.compile(
    r"(?:127\.0\.0\.1|localhost|0\.0\.0\.0|\[::1\]|\[::\]):(\d{2,5})")

_CPU_UT_A2_RE = re.compile(r"tests/ut/.+/a2(/|$)")
_CPU_UT_A3_2_RE = re.compile(r"tests/ut/.+/a3_2(/|$)")


def _is_npu_convention_ut_path(rel_path: str) -> bool:
    """Mirror select_tests._route_ut_dir — True if path routes to NPU runner."""
    p = rel_path.replace("\\", "/")
    return bool(_CPU_UT_A2_RE.search(p) or _CPU_UT_A3_2_RE.search(p))


def _collect_cpu_ut_files(repo: Path) -> list[str]:
    """Return CPU-routed tests/ut paths (rel to repo).

    Routes from vllm-ascend's OWN ``test_config.yaml`` — the same
    ``runner_mapping`` + ``skip_tests`` CI's select_tests.py reads — so the
    set tracks CI automatically when routing changes (new NPU directories,
    new skip entries).  Reading the config is read-only; vllm-ascend is
    never modified.  Falls back to the convention regexes when the config
    is missing or unparseable (old checkouts).
    """
    skip_tests: set[str] = set()
    npu_patterns: list[re.Pattern] = []
    config_path = repo / ".github/workflows/scripts/test_config.yaml"
    if config_path.exists():
        try:
            import yaml
            docs = list(yaml.safe_load_all(
                config_path.read_text(encoding="utf-8")))
            # Two formats in the wild: OLD = doc0 list-of-module-dicts +
            # doc1 meta dict; NEW (upstream main) = ONE dict doc with
            # top-level skip_tests / runner_mapping / estimated_times.
            meta: dict = {}
            for doc in docs:
                if isinstance(doc, list):
                    for module in doc:
                        if isinstance(module, dict):
                            for s in module.get("skip_tests", []) or []:
                                skip_tests.add(str(s).rstrip("/"))
                elif isinstance(doc, dict):
                    if "runner_mapping" in doc:
                        meta = doc
                    for s in doc.get("skip_tests", []) or []:
                        if isinstance(s, str):
                            skip_tests.add(s.rstrip("/"))
            for pattern_str in (meta.get("runner_mapping", {}) or {}):
                if pattern_str.startswith("tests/ut"):
                    npu_patterns.append(re.compile(pattern_str))
            if npu_patterns:
                ts_print(f"[pre_ci] ut: routing from test_config.yaml "
                         f"({len(npu_patterns)} NPU pattern(s), "
                         f"{len(skip_tests)} skip entry(s))")
        except Exception as e:
            ts_print(f"[pre_ci] ut: failed to parse test_config.yaml ({e}), "
                     "falling back to convention regexes")
            npu_patterns = []

    ut_dir = repo / "tests" / "ut"
    if not ut_dir.exists():
        return []
    files: list[str] = []
    for root, dirs, fnames in os.walk(ut_dir):
        if "__pycache__" in dirs:
            dirs.remove("__pycache__")
        for f in sorted(fnames):
            if f.startswith("test_") and f.endswith(".py"):
                # Routing and skip entries use git/pytest paths on every host.
                rel = (Path(root) / f).relative_to(repo).as_posix()
                if skip_tests and rel in skip_tests:
                    continue
                if npu_patterns:
                    if any(p.search(rel) for p in npu_patterns):
                        continue
                elif _is_npu_convention_ut_path(rel):
                    continue
                files.append(rel)
    # Sort the batch into pytest's collection order (recursively name-sorted
    # with directories interleaved among files).  os.walk hands back
    # root-level files BEFORE subdirectories, which inverts pytest's order:
    # ``test_logger.py`` then runs early in the batch while
    # ``runtime_config/`` runs after it.  That order breaks the batch:
    # test_logger's file-logging test leaks a handler bound to its deleted
    # TemporaryDirectory on the ``vllm_ascend`` logger, and a later
    # ``configure_ascend_file_logging()`` closes the module handler, so
    # every subsequent log emit re-opens the dead stream and raises
    # FileNotFoundError (parity run 38405850804: 371 violations on the
    # os.walk order vs 1 failure in pytest's own order on the SAME tree).
    # Sorting matches upstream CI's single-process order and keeps the
    # polluter-then-reconfigurer inversion out of the batch.
    files.sort()
    return files


_EXCERPT_SIG_RE = re.compile(
    r"Traceback \(most recent call last\)|Traceback:"
    r"|\b(?:ValueError|RuntimeError|TypeError|KeyError|AttributeError|"
    r"AssertionError|ImportError|IndexError|OverflowError|OSError|"
    r"NameError|NotImplementedError|EngineDeadError)\b")


def _failure_excerpt(clean: str, failure_line: str, max_chars: int = 900) -> str:
    """Extract a traceback window around a failing test's error message.

    The gate's violations previously carried only the one-line pytest
    summary ("TypeError: 'NoneType' object is not iterable") — the adapter
    had to guess where and why.  Locate the error message in the full
    pytest output and return the surrounding window (the code line that
    raised, plus the tail of the call stack).
    """
    if " - " in failure_line:
        node_part, err = failure_line.split(" - ", 1)
    else:
        node_part, err = "", failure_line
    needle = err.strip()[:80]
    idx = clean.find(needle)
    # The error text can occur EARLIER in the run than the failing test
    # (two tests raising the same error): clean.find() then quotes another
    # test's traceback — run 38405850804's request_lifecycle violations
    # carried a build_cache test's excerpt, which sent the root-cause
    # analysis to the wrong file.  Anchor the search at the failing
    # test's own pytest failure-section header when it exists.
    section_start = 0
    if idx >= 0 and node_part:
        test_name = node_part.split("::")[-1]
        # pytest renders each failure under a `_____ name _____` header;
        # methods show `Class.name`, parametrized add `[id]` — substring
        # match covers both.
        section_m = None
        for hm in re.finditer(r"^_{5,}.*_{5,}$", clean, re.MULTILINE):
            if test_name in hm.group(0):
                section_m = hm
                break
        if section_m:
            anchored = clean.find(needle, section_m.start())
            if anchored >= 0:
                idx = anchored
                # Keep the context window inside this test's section —
                # a 200-char reach backward must not quote the previous
                # test's traceback.
                section_start = section_m.start()
            # else: needle wording differs between the short summary and
            # the traceback — keep the first-occurrence idx.
    if idx < 0:
        m = _EXCERPT_SIG_RE.search(clean)
        if not m:
            return ""
        idx = m.start()
    start = max(section_start, idx - 200)
    end = min(len(clean), idx + max_chars)
    excerpt = clean[start:end].strip()
    # 截断到下一个测试标题/分隔（pytest 的 ____ name ____ 或 ==== 段）。
    for marker in ("\n____", "\n===", "\n---------"):
        cut = excerpt.find(marker, 1)
        if cut > 0:
            excerpt = excerpt[:cut]
            break
    return excerpt or ""


def _unparseable_evidence(clean: str, max_chars: int = 900) -> str:
    """Extract the actual error from pytest output with no parseable
    FAILED/ERROR line (batch died before the summary — conftest or
    startup crash).  Prefers the traceback block ending at pytest's last
    ``E   ...`` exception line over the stdout tail: the tail is the
    warnings summary, which is how run 34583706211's final blocker
    became information-free."""
    lines = clean.splitlines()
    last_e = max((i for i, ln in enumerate(lines)
                  if ln.startswith("E   ")), default=-1)
    if last_e >= 0:
        start = next((i for i in range(last_e, -1, -1)
                      if lines[i].startswith("Traceback")), last_e - 15)
        return "\n".join(lines[max(0, start):last_e + 1])[-max_chars:].strip()
    m = list(re.finditer(r"^Traceback \(most recent call last\)", clean,
                         re.MULTILINE))
    if m:
        return clean[m[-1].start():][-max_chars:].strip()
    return clean[-500:]


_ANSI_RE = re.compile(r"\x1b\[[0-9;]*m")

UT_FULL_LOG_NAME = "ut_full.log"
_UT_VENV_ENV = "MAIN2MAIN_UT_VENV"
_UT_VENV_MARKER = "m2m_meta.json"


def strip_ansi(text: str) -> str:
    return _ANSI_RE.sub("", text)


def _ut_base_dir() -> Path:
    """Home of the persistent UT venv and its full-run logs."""
    env = os.environ.get(_UT_VENV_ENV, "")
    return Path(env) if env else WORKSPACE_DIR / "ut_venv"


def _triton_numpy_spec(label: str = "ut") -> str:
    """numpy constraint from triton-ascend metadata (pins the UT venv).

    "" when triton-ascend is absent/unparseable — the venv then has no
    numpy pin beyond --system-site-packages.  *label* only names the log
    prefix (pre_ci_check's mypy lint reuses this reader).
    """
    import importlib.metadata as _md
    try:
        from packaging.requirements import Requirement
        reqs = _md.requires("triton-ascend") or []
        for req in reqs:
            if "extra" in req.lower():
                continue
            try:
                r = Requirement(req)
            except Exception:
                continue
            if r.name.lower() == "numpy":
                return ",".join(
                    f"{s.operator}{s.version}" for s in r.specifier)
    except Exception as e:
        ts_print(f"[pre_ci] {label}: failed to read triton-ascend numpy "
                 f"constraint ({e})")
    return ""


def _venv_numpy_version(venv_python: Path | str) -> str:
    """numpy version actually importable inside the venv ("" if none).

    The probe runs the venv python itself, so the resolution it reports
    (--system-site-packages: venv site-packages first, then system) is
    exactly what mypy/pytest will see.
    """
    try:
        r = subprocess.run(
            [str(venv_python), "-c",
             "import numpy; print(numpy.__version__)"],
            capture_output=True, text=True, timeout=30)
        return r.stdout.strip() if r.returncode == 0 else ""
    except (OSError, subprocess.TimeoutExpired):
        return ""


def _numpy_drifted(spec: str, installed: str) -> bool:
    """True when a venv's numpy no longer satisfies its pin.

    The marker records only the *spec*, so a venv whose numpy really
    lives in system site-packages (pip skipped the install as "already
    satisfied" behind --system-site-packages) drifts silently when the
    e2e vllm install upgrades system numpy — run 38220121641 12:02:
    1.26.4 -> 2.3.5, three lint rounds of spurious [var-annotated]
    errors.  Drift here means "recreating can fix it": an unimportable
    numpy, or one outside the spec.  A 2.x the spec admits is NOT drift
    (rebuilding would reinstall the same thing; _check_mypy keeps
    warning about that case instead).
    """
    if not installed:
        return True
    try:
        from packaging.specifiers import SpecifierSet
        return not SpecifierSet(spec).contains(installed)
    except Exception:
        return False


def _installed_distributions(venv_python: str | Path) -> dict[str, str]:
    """Map canonicalized distribution names to installed versions.

    An empty dict means the PROBE failed (venv python unusable, timeout,
    unparseable JSON), not "nothing is installed" — callers must fail
    closed, see _install_missing_release_requirements.
    """
    probe = (
        "import importlib.metadata as m, json, re; "
        "print(json.dumps({re.sub(r'[-_.]+', '-', "
        "(d.metadata.get('Name') or '')).lower(): d.version "
        "for d in m.distributions()}))"
    )
    try:
        r = subprocess.run([str(venv_python), "-c", probe],
                           capture_output=True, text=True, timeout=60)
        return json.loads(r.stdout) if r.returncode == 0 else {}
    except Exception:
        return {}


_UT_RELEASE_INSTALL_ENV = "MAIN2MAIN_UT_RELEASE_INSTALL"

# Distributions whose venv-local copy shadows the image for BOTH lanes.  Their
# versions are never reconciled, even in "versions" mode: v0.34.0's release
# tree pins compressed-tensors == 0.17.0 / xgrammar == 0.2.8 /
# transformers < 5.23.0 while the vllm main tree wants 0.20.1 / 0.2.9 /
# < 5.28.0, and the UT venv is --system-site-packages, so a venv-local
# install silently replaces the image's package for the MAIN batch too.
_SHARED_RUNTIME_PINS = (
    "torch", "torchvision", "torchaudio", "torch-npu", "triton",
    "numpy", "transformers", "tokenizers", "safetensors", "xgrammar",
    "compressed-tensors", "vllm", "setuptools", "wheel", "pip",
)


def _ut_release_install_mode() -> str:
    """How the release tree's requirements are applied to the shared venv.

    ``missing`` (default) installs only distributions the venv does not have
    at all — the lm-format-enforcer shape from run 48621545587, and the one
    direction that cannot downgrade a main-lane pin.  ``versions`` also
    reconciles version mismatches, guarded twice: never a downgrade, and
    never a shared runtime pin.  ``off``/``0`` disables the install.

    ``MAIN2MAIN_UT_RELEASE_INSTALL`` overrides.
    """
    raw = os.environ.get(_UT_RELEASE_INSTALL_ENV, "missing").strip().lower()
    if raw in ("0", "false", "no", "off", "none", "disable", "disabled"):
        return "off"
    if raw in ("1", "true", "yes", "all", "version", "versions"):
        return "versions"
    return "missing"


def _release_pin_is_shared(name: str) -> bool:
    """True when a release-tree pin for this name also feeds the main lane."""
    return any(name == p or name.startswith(p + "-")
               for p in _SHARED_RUNTIME_PINS)


def _would_downgrade(specifier, current: str) -> bool:
    """True when the only way to satisfy ``specifier`` is to LOWER ``current``.

    A release tree older than the image (the common case: main2main upgrades
    the main pin to a *newer* vLLM than the release tag) declares older
    pins.  Installing them into the shared venv turns a healthy main lane
    into a new class of "environment" failures the adapter cannot fix — and
    pip happily does it because the old code treated "venv version is newer"
    as "missing".
    """
    try:
        from packaging.version import Version
        inst = Version(current)
        spec_list = list(specifier)
    except Exception:
        return False
    named = []
    for spec in spec_list:
        try:
            named.append(Version(spec.version))
        except Exception:
            continue            # wildcard (!=6.30.*), unparseable: ignore
    return bool(named) and inst > max(named)


def _install_missing_release_requirements(
        venv_python: str | Path, vllm_release_path: str | Path) -> dict:
    """Install release-tree requirements the shared UT venv lacks.

    Run 48621545587's last gate pass blocked on three
    ``test_patch_structured_output`` nodes whose only defect was
    ``ModuleNotFoundError: lmformatenforcer``: the release lane imports the
    release tree's own dependencies, but the venv was built from the main
    tree.  The release tree's ``requirements/common.txt`` declares
    ``lm-format-enforcer == 0.11.3``, so the missing wheel is the whole
    defect — but the fix has to stay narrow, because this venv is
    ``--system-site-packages`` and shared with the main batch:

    * only ABSENT distributions are installed by default;
    * version reconciliation (``MAIN2MAIN_UT_RELEASE_INSTALL=versions``)
      never downgrades and never touches a shared runtime pin;
    * a failed probe installs NOTHING (``{}`` is an environment failure, not
      "the venv is empty");
    * every outcome is returned as a summary dict and never raised, so a
      failed install is visible in ``quality_gate.json`` instead of turning
      into a bare ModuleNotFoundError two lanes later.
    """
    mode = _ut_release_install_mode()
    summary: dict = {"mode": mode, "installed": [], "skipped": [], "error": ""}
    if mode == "off" or not venv_python:
        return summary
    req_file = Path(vllm_release_path) / "requirements" / "common.txt"
    if not req_file.exists():
        return summary
    from packaging.requirements import InvalidRequirement, Requirement
    from packaging.utils import canonicalize_name
    from packaging.version import InvalidVersion, Version

    installed = _installed_distributions(venv_python)
    if not installed:
        summary["error"] = ("installed-distribution probe returned nothing; "
                            "release requirements not installed")
        ts_print(f"[pre_ci] ut: WARNING — {summary['error']}")
        return summary

    missing: list[str] = []
    seen: set[str] = set()
    for raw in req_file.read_text(encoding="utf-8").splitlines():
        line = raw.split("#", 1)[0].strip()
        if not line:
            continue
        try:
            req = Requirement(line)
        except InvalidRequirement:
            continue        # -r include / URL / option lines: not ours
        if req.marker and not req.marker.evaluate():
            continue
        # The probe keys are canonical ("outlines-core") while
        # Requirement.name keeps the source spelling ("outlines_core"), so an
        # unnormalized lookup reports four SATISFIED packages as missing every
        # round — and re-runs pip for them (2x180s on a network-less runner).
        name = canonicalize_name(req.name)
        if name in seen:
            continue
        current = installed.get(name)
        if current is None:
            seen.add(name)
            missing.append(str(req))
            continue
        if mode != "versions":
            continue
        try:
            satisfied = req.specifier.contains(Version(current),
                                               prereleases=True)
        except InvalidVersion:
            continue        # unparseable installed version: leave it alone
        if satisfied:
            continue
        if _release_pin_is_shared(name):
            summary["skipped"].append(f"{name} {current} (shared runtime pin)")
            ts_print(f"[pre_ci] ut: WARNING — not reconciling {name} "
                     f"{current} to release {req.specifier}: shared with the "
                     f"main lane (the venv shadows the image for both)")
            continue
        if _would_downgrade(req.specifier, current):
            summary["skipped"].append(f"{name} {current} (downgrade)")
            ts_print(f"[pre_ci] ut: WARNING — not downgrading {name} "
                     f"{current} to release {req.specifier}; the main lane "
                     f"needs the newer one")
            continue
        seen.add(name)
        missing.append(str(req))

    if not missing:
        return summary
    ts_print(f"[pre_ci] ut: installing release requirements ({mode}): "
             f"{', '.join(missing)}")
    try:
        r = pip_install_with_fallback(venv_python, list(missing))
    except subprocess.TimeoutExpired:
        summary["error"] = "pip install timed out"
        ts_print("[pre_ci] ut: WARNING — release requirement install TIMED "
                 "OUT; the lanes keep the venv as it is")
        return summary
    except OSError as exc:
        summary["error"] = f"pip install could not start: {exc}"
        ts_print(f"[pre_ci] ut: WARNING — {summary['error']}")
        return summary
    if r.returncode != 0:
        tail = (r.stderr or r.stdout or "").strip().splitlines()[-3:]
        summary["error"] = (f"pip install failed (rc={r.returncode}): "
                            + " / ".join(tail))[:400]
        ts_print(f"[pre_ci] ut: WARNING — {summary['error']}")
        return summary
    summary["installed"] = list(missing)
    ts_print(f"[pre_ci] ut: release requirements installed: "
             f"{', '.join(missing)}")
    return summary


def _ensure_ut_venv(target_numpy_spec: str) -> tuple[Path | None, str]:
    """Create-or-reuse the persistent UT venv; return (venv_dir, venv_python).

    The venv lives across pre_ci attempts and steps (the runner is
    ephemeral, so no end-of-run cleanup is needed).  Reuse requires
    bin/python to exist AND the numpy spec recorded in the marker to
    match what the current triton-ascend metadata asks for AND the
    actually importable numpy to satisfy it — the marker can look
    healthy while the venv never owned its numpy (pip "already
    satisfied" behind --system-site-packages) and drifts with system
    upgrades (run 38220121641).  Any failure falls back to the system
    pytest (returns (None, "")).
    """
    venv_dir = _ut_base_dir()
    venv_python = venv_dir / "bin" / "python"
    if venv_python.exists():
        reason = ""
        try:
            meta = json.loads((venv_dir / _UT_VENV_MARKER).read_text(
                encoding="utf-8"))
            if meta.get("numpy_spec") != target_numpy_spec:
                reason = (f"numpy spec mismatch ({meta.get('numpy_spec')!r} "
                          f"!= {target_numpy_spec!r})")
        except Exception:
            reason = "marker unreadable"
        if not reason and target_numpy_spec:
            # Probe the ACTUAL numpy, not just the marker.
            installed = _venv_numpy_version(venv_python)
            if _numpy_drifted(target_numpy_spec, installed):
                reason = (f"installed numpy {installed or 'MISSING'} "
                          f"violates numpy{target_numpy_spec}")
        if reason:
            ts_print(f"[pre_ci] ut: persistent venv {reason} — recreating")
            shutil.rmtree(venv_dir, ignore_errors=True)
        else:
            ts_print(f"[pre_ci] ut: reusing persistent venv at {venv_dir}")
            return venv_dir, str(venv_python)

    ts_print(f"[pre_ci] ut: creating persistent venv at {venv_dir} "
             f"(numpy{target_numpy_spec} from triton-ascend)")
    try:
        venv_dir.mkdir(parents=True, exist_ok=True)
        r = subprocess.run(
            [sys.executable, "-m", "venv", str(venv_dir),
             "--system-site-packages"],
            capture_output=True, text=True, timeout=180,
        )
        if r.returncode != 0:
            ts_print("[pre_ci] ut: WARNING venv creation FAILED — "
                     "falling back to system pytest")
            return None, ""
        if target_numpy_spec:
            # --ignore-installed: behind --system-site-packages a satisfying
            # system numpy turns this into a pip no-op ("already satisfied")
            # and the venv never owns its pin — the e2e vllm install then
            # upgrades system numpy out from under it (run 38220121641).
            # Forcing the wheel into the venv makes the pin immune to
            # system-side flips.
            try:
                r2 = pip_install_with_fallback(
                    venv_python,
                    ["-q", "--ignore-installed",
                     f"numpy{target_numpy_spec}"])
            except subprocess.TimeoutExpired:
                ts_print("[pre_ci] ut: WARNING numpy install TIMED OUT — "
                         "falling back to system pytest")
                r2 = None
            if r2 is not None and r2.returncode != 0:
                ts_print("[pre_ci] ut: WARNING numpy install FAILED "
                         f"({r2.stderr.strip()[:200]}) — falling back "
                         "to system pytest")
                return None, ""
            # pip exiting 0 is not proof the wheel landed in the venv;
            # the probe catches any remaining silent no-op.
            if _numpy_drifted(target_numpy_spec,
                              _venv_numpy_version(venv_python)):
                ts_print(f"[pre_ci] ut: WARNING post-install numpy probe "
                         f"violates numpy{target_numpy_spec} — falling "
                         "back to system pytest")
                shutil.rmtree(venv_dir, ignore_errors=True)
                return None, ""
        (venv_dir / _UT_VENV_MARKER).write_text(
            json.dumps({"numpy_spec": target_numpy_spec}),
            encoding="utf-8")
        return venv_dir, str(venv_python)
    except subprocess.TimeoutExpired:
        ts_print("[pre_ci] ut: WARNING venv creation TIMED OUT (180s) — "
                 "falling back to system pytest")
        return None, ""


def _make_fake_npu_smi() -> Path:
    """Fake npu-smi (exit 1) so tests/ut/conftest.py takes the mock path
    even on an NPU runner — otherwise CPU UT cases hit real NPU ops."""
    fake_bin_dir = Path(tempfile.mkdtemp(prefix="ut_fake_bin_"))
    npu_smi_fake = fake_bin_dir / "npu-smi"
    try:
        npu_smi_fake.write_text("#!/bin/sh\nexit 1\n", encoding="utf-8")
        npu_smi_fake.chmod(0o755)
    except OSError:
        pass
    return fake_bin_dir


# What upstream's cpu-UT lane gets from a SOC-less build: setup.py's
# gen_build_info() writes the device family resolved from SOC_VERSION, and
# on the CPU runner every SOC step is gated `npu_type != 'cpu'`, so
# _build_info.py carries the no-SOC default — device_config.py maps a
# missing __device_type__/ASCEND910B1 to AscendDeviceType.A2.
_PURE_CPU_DEVICE_TYPE = "A2"
_BUILD_INFO_DEVICE_TYPE_RE = re.compile(
    r"^(__device_type__\s*=\s*)['\"][^'\"]*['\"]", re.MULTILINE)


def _swap_pure_cpu_build_info(repo: Path) -> tuple[Path | None, str | None]:
    """Point the tree's own ``_build_info`` device type at the CPU default.

    The device profile is baked at BUILD time: ``_build_info.py`` is
    generated in-tree by the install (a3 SOC here) and
    ``get_current_hardware_profile()`` reads it at import — no env var can
    change it.  The production a3 install is correct for the e2e lanes,
    but the UT batch must simulate the same pure-CPU environment as
    upstream's cpu-UT lane (device semantics A2), otherwise unpatched
    profile-dependent tests diverge from CI for build reasons that have
    nothing to do with the code under test (run 38412395758: the W4A8
    SiTU fusion path fires on A3 and crashes on its own mock).

    Rewrite the ``__device_type__`` line IN PLACE for the duration of the
    batch; the caller restores the original bytes when it finishes.  A
    PYTHONPATH shadow cannot do this job: pytest resolves each collected
    module's basedir by walking up the ``__init__.py`` chain (tests/ and
    tests/ut/ are packages) and ``sys.path.insert(0, ...)``s the repo root
    in prepend import mode — the graded tree sits AHEAD of any PYTHONPATH
    entry for every ``import vllm_ascend`` (runs 38421012498 and
    38494406932: a shadow view was active at PYTHONPATH[0] with
    PYTHONSAFEPATH=1 and W4A8 still fired).  The resolution target itself
    must say A2.

    ``_build_info.py`` is a gitignored build artifact (generated by
    setup.py at install time, never tracked), so the untouched-tree guard
    is unaffected, and the e2e lanes see the a3 profile again as soon as
    the batch restores it.  A3-specific tests patch the profile in-test
    (as upstream's do), so A3 coverage survives.  Returns
    ``(path, original_text)`` for the restore, or ``(None, None)`` when
    there is nothing to swap (kill switch MAIN2MAIN_UT_PURE_CPU=0, not a
    built tree, or no recognizable device-type line).
    """
    if os.environ.get("MAIN2MAIN_UT_PURE_CPU", "1").lower() in (
            "0", "false", "no", "off"):
        return None, None
    info = repo / "vllm_ascend" / "_build_info.py"
    try:
        original = info.read_text(encoding="utf-8")
    except OSError:
        # Not a built/installed ascend tree — grade the tree as-is rather
        # than failing the check here.
        return None, None
    if not _BUILD_INFO_DEVICE_TYPE_RE.search(original):
        ts_print(f"[pre_ci] ut: {info} has no __device_type__ line — "
                 "grading the tree's own build profile")
        return None, None
    _atomic_write(
        info,
        _BUILD_INFO_DEVICE_TYPE_RE.sub(
            lambda m: m.group(1) + repr(_PURE_CPU_DEVICE_TYPE), original))
    return info, original


def _atomic_write(path: Path, text: str) -> None:
    """Replace ``path`` in one rename so a concurrent reader never sees half.

    The gate runs this swap CONCURRENTLY with mypy / vllm-imports, which read
    the same ``vllm_ascend/_build_info.py``; a plain ``write_text`` truncates
    first, so a reader could parse a torn file and report a syntax error the
    tree does not have.
    """
    tmp = path.with_name(path.name + f".m2m-{os.getpid()}.tmp")
    tmp.write_text(text, encoding="utf-8")
    os.replace(tmp, path)


def _restore_build_info(info: Path | None, original: str | None) -> None:
    """Put back the build profile the install generated (best effort)."""
    if info is None or original is None:
        return
    try:
        _atomic_write(info, original)
        ts_print("[pre_ci] ut: restored the tree's own _build_info "
                 "(e2e lanes keep their build profile)")
    except OSError as exc:
        ts_print(f"[pre_ci] ut: WARNING — could not restore {info}: {exc}")


def _build_ut_env(repo: Path, vllm_path: str | Path,
                  fake_bin_dir: Path) -> dict:
    """Env replicating CI's CPU-UT lane: pure CPU, mocked NPU, offline hub.

    The flow repo root is appended to PYTHONPATH so the ut_namespace
    plugin resolves even when the caller's environment doesn't carry it.
    The pure-CPU device profile itself is NOT an env matter — it is the
    in-tree ``_build_info`` swap in :func:`_swap_pure_cpu_build_info`.
    """
    env = os.environ.copy()
    # Production main2main runs csrc-l1-restore in the SAME job, which
    # exports these into GITHUB_ENV (prepare_csrc_l1_restore.py) — every
    # later step inherits them.  Upstream's cpu-UT lane never sees them
    # (every csrc cache step there is gated `npu_type != 'cpu'`), and
    # VLLM_ASCEND_BUILD_CACHE_DIR defeats the CMake
    # `VLLM_ASCEND_BUILD_CACHE_DIR:-${CURRENT_DIR}/build_cache` default
    # that tests/ut/_tools/test_build_cache.py asserts (run 38383045302
    # step-1).  The UT batch must judge the tree the way upstream CI
    # does, so strip the workflow's own cache plumbing from the env.
    for leaked in ("VLLM_ASCEND_BUILD_CACHE_DIR",
                   "VLLM_ASCEND_BUILD_CACHE_EVENT_LOG"):
        env.pop(leaked, None)
    ascend_abs = str(repo.resolve())
    vllm_abs = str(Path(vllm_path).resolve())
    flow_root = str(Path(__file__).resolve().parents[3])
    existing = env.get("PYTHONPATH", "")
    parts = [ascend_abs, vllm_abs]
    if existing:
        parts.append(existing)
    parts.append(flow_root)
    env["PYTHONPATH"] = ":".join(parts)
    env["TORCH_DEVICE_BACKEND_AUTOLOAD"] = "0"
    env["VLLM_WORKER_MULTIPROC_METHOD"] = "spawn"
    # Upstream CI runs the pytest CONSOLE script, whose sys.path[0] is the
    # script's own directory — the repo cwd is never on sys.path.
    # `python -m pytest` instead prepends the cwd (the graded tree) ahead
    # of PYTHONPATH (run 38421012498: the venv shares the system pytest
    # and has no bin/pytest script, so the -m fallback ran).  PYTHONSAFEPATH
    # (py3.11+) gives -m the console-script sys.path semantics on both
    # invocation paths — invocation parity with upstream, whatever the
    # batch ends up importing.
    env["PYTHONSAFEPATH"] = "1"
    # Match CI: offline mode so get_model_file / hf_hub_download
    # fails immediately (385s→0.5s for test_maybe_update_config_
    # non_directory_raises) instead of retrying network timeouts.
    env["HF_HUB_OFFLINE"] = "1"
    env["VLLM_USE_MODELSCOPE"] = "True"
    env["PATH"] = f"{fake_bin_dir}:{env.get('PATH', '')}"
    # Hide NPU so platform detection sees pure CPU — matches
    # PR CI cpu-0.  fake npu-smi still mocks conftest, but
    # torch_npu's runtime sees no visible devices.
    env["ASCEND_RT_VISIBLE_DEVICES"] = ""
    env.pop("CUDA_VISIBLE_DEVICES", None)
    return env


_RELEASE_UT_BASELINE_FILE = Path(__file__).parent / "release_ut_baseline.json"

# Cross-run main-lane baseline for ENVIRONMENT-shaped failures.  The per-run
# snapshot below only knows what reproduced at kickoff; this file survives
# across runs (see _main_env_baseline_entries / _env_baseline_matches).
_MAIN_UT_ENV_BASELINE_FILE = Path(__file__).parent / "main_ut_env_baseline.json"

# Main-lane base-tree known failures, recorded once per run while the
# ascend tree is still pristine (run 38383045302: step-1 burned all 5
# attempts on 11 failures the adapter proved pre-existing — rope-cache
# batch-order state and a runner-env build-cache assertion — none
# caused by its 20-commit upstream delta).
_MAIN_UT_BASELINE_FILE = WORKSPACE_DIR / "base_ut_failures.json"


def _load_main_baseline() -> set[str]:
    """Known-failing main-lane UT node IDs of this run's base tree.

    Recorded by :func:`compute_base_ut_baseline` at kickoff, before the
    adapter touches anything.  Matching failures are reported in the
    detail and the full log but never block — the same contract as the
    release lane's static ``release_ut_baseline.json``, except the
    snapshot is per-run and per-tree (fresh mode's base = upstream main,
    whose own UT health is upstream's, not the adapter's, to fix).
    MAIN2MAIN_BASE_UT_BASELINE=0 disables the filtering (see everything).
    """
    if os.environ.get("MAIN2MAIN_BASE_UT_BASELINE", "1").lower() in (
            "0", "false", "no", "off"):
        return set()
    try:
        data = json.loads(
            _MAIN_UT_BASELINE_FILE.read_text(encoding="utf-8"))
        return set(data.get("excluded", []))
    except Exception:
        return set()


def _node_matches_baseline(node: str, baseline: set[str]) -> bool:
    """Exact node match, or the node's whole file is baselined.

    ``tests/ut/x.py::test_a`` matches key ``tests/ut/x.py::test_a`` and
    also a whole-file key ``tests/ut/x.py`` (which additionally absorbs
    the file's collection error, whose node id is the bare path).
    """
    return node in baseline or node.split("::")[0] in baseline


def _valid_failure_target(target: str, target_files: set[str]) -> bool:
    """True when a FAILED/ERROR token names a file this batch asked for.

    pytest's ``FAILED``/``ERROR`` lines are the only trustworthy node
    source, but the batch output also carries captured logs (caplog,
    logging handlers, warnings), so prose can reach the parser: run
    48621545587's main batch printed ``FAILED vllm.logger:kv_transfer.py
    ...`` from a log record.  The gate took it as a real node, narrowed the
    next UT round onto that non-existent target, pytest collected nothing
    (exit 4 → unparseable evidence), and the round after fell back to the
    FULL 28-min batch — two wasted rounds for a line no test ever emitted.

    Provenance is the requested target list, not the filesystem: a full
    batch asks for ``tests/ut/**`` files, a reduced round asks for the
    previous round's node IDs, and anything else cannot be a failure of
    this run.
    """
    file_part = target.split("::", 1)[0].removeprefix("./")
    if ":" in file_part:
        # "module:attr.py" shapes come from log text, never from pytest.
        return False
    return file_part in target_files


def _load_release_baseline() -> set[str]:
    """Known-failing release-lane UT node IDs (not adaptation-caused).

    The release-lane UT batch surfaces failures that exist on the release
    lane independent of the current diff — the same "pre-existing noise"
    that got the a2 dual-version UT deleted.  Baseline node IDs are
    reported in the detail and the full log but never block.  A whole
    test-file path (``tests/ut/x.py``, no ``::node``) is also a valid
    key — it absorbs the file's collection error on the release lane.
    MAIN2MAIN_RELEASE_UT_BASELINE=0 disables the filtering (see everything).
    """
    if os.environ.get("MAIN2MAIN_RELEASE_UT_BASELINE", "1").lower() in (
            "0", "false", "no", "off"):
        return set()
    try:
        data = json.loads(
            _RELEASE_UT_BASELINE_FILE.read_text(encoding="utf-8"))
        return set(data.get("excluded", []))
    except Exception:
        return set()


def _release_inherits_main_baseline() -> bool:
    """Whether the release lane may also use this run's main-lane snapshot.

    Default ON.  A node that already fails on the pristine base tree keeps
    failing on the release lane for the same environment reason — run
    48709591650 lost its PR exactly there: the main lane's 158 failures all
    matched ``base_ut_failures.json`` while the release lane's copies of the
    SAME nodes (148 ``FileNotFoundError`` from a log handler whose tmp dir a
    test had deleted, 4 nodeless collection errors) were "new", because the
    snapshot was only consulted for main-lane tokens.  The gate then spent
    all 5 fix rounds on ``tests/ut/**`` and the post-fix full confirmation
    still reported them.

    Inheriting is guarded by the failure KIND (see ``_failure_kind``): the
    exemption only applies while the release lane fails the node the same way
    the main lane did in this round, so a genuine release-only contract break
    on a node the base tree already fails (TypeError/AttributeError/... where
    main saw FileNotFoundError) still blocks.  ``=0`` restores the strict
    lane-scoped rule of ``release_ut_baseline.json``.
    """
    return os.environ.get(
        "MAIN2MAIN_UT_RELEASE_INHERIT_MAIN", "1").lower() not in (
            "0", "false", "no", "off")


def _failure_kind(line: str) -> str:
    """Exception class named by a pytest ``FAILED``/``ERROR`` summary line.

    ``"FAILED x.py::t - FileNotFoundError: [Errno 2] ..."`` →
    ``"FileNotFoundError"``; a bare assertion (pytest's rewritten
    ``assert b'done' in ...``) → ``"AssertionError"``; anything unparseable →
    ``"unknown"``.  Used only to compare the two UT lanes' copies of the same
    node: a differing kind is a signal the release lane hit something the
    base tree did not.
    """
    parts = line.split(" - ", 1)
    if len(parts) < 2:
        return "unknown"
    detail = parts[1].strip()
    if detail.startswith("assert"):
        return "AssertionError"
    m = re.match(r"([A-Za-z_][\w.]*)(?::|$|\s)", detail)
    if not m:
        return "unknown"
    name = m.group(1)
    if name.endswith(("Error", "Exception", "Interrupt", "Warning")):
        return name
    return "unknown"


def _main_env_baseline_entries() -> list[dict]:
    """Known ENVIRONMENT-shaped main-lane UT failures, persisted across runs.

    The per-run snapshot (``base_ut_failures.json``) only exempts failures
    that reproduced at kickoff — a flaky environment failure (the proxy
    ``Could not import module "probe"`` spawn-path shape, or the engram
    ``MagicMock`` dtype cases when no NPU is visible) flips between
    "baseline-matched" and "new" from run to run, and a "new" copy burns
    gate fix rounds.  This file survives across runs; each entry pins a
    node or whole file PLUS the failure kind and a distinctive message
    fragment, so a real regression that breaks the same node differently
    still blocks (fail closed).  ``MAIN2MAIN_UT_ENV_BASELINE=0`` disables.
    """
    if os.environ.get("MAIN2MAIN_UT_ENV_BASELINE", "1").lower() in (
            "0", "false", "no", "off"):
        return []
    try:
        data = json.loads(
            _MAIN_UT_ENV_BASELINE_FILE.read_text(encoding="utf-8"))
        entries = data.get("excluded", [])
    except Exception:
        return []
    if not isinstance(entries, list):
        return []
    return [e for e in entries if isinstance(e, dict)]


def _env_baseline_matches(node: str, blob: str, entries: list[dict]) -> bool:
    """True when a failure reproduces a known environment-shaped one.

    ``node`` is the pytest node id, ``blob`` the summary line plus its
    captured excerpt.  An entry matches when the node/file key matches
    (exact node or whole file, same semantics as the per-run snapshot), the
    failure kind agrees (or is unparseable), and — when the entry carries a
    ``signature`` fragment — that fragment appears in ``blob``.  The
    signature is what keeps a genuine regression visible: a real break on
    the same node with a different message never matches, so this file
    cannot silently exempt new code breakage.
    """
    if not entries:
        return False
    kind = _failure_kind(blob)
    for entry in entries:
        node_key = entry.get("node")
        if not isinstance(node_key, str) or not node_key:
            continue
        if not _node_matches_baseline(node, {node_key}):
            continue
        expected_kind = entry.get("kind")
        if isinstance(expected_kind, str) and expected_kind:
            if kind != "unknown" and kind != expected_kind:
                continue
        signature = entry.get("signature")
        if isinstance(signature, str) and signature:
            if signature in blob:
                return True
            continue
        # No signature fragment: a kind alone is still stricter than the
        # per-run snapshot's node-only match.
        if isinstance(expected_kind, str) and expected_kind:
            return True
    return False


def _ut_shards() -> int:
    """Contiguous shards per lane (``MAIN2MAIN_UT_SHARDS``, default 1).

    Default 1 keeps the certification identical to the pre-2026-12
    single-process batch; raise it after the equivalence run (same tree,
    shards=1 vs shards=N, compare ``failed_nodes``).  A full lane is ~29.8k
    tests at ~27.6 ms/test — a UNIFORM fixed cost, so sharding across idle
    cores scales almost linearly (run 48621545587: 822.85s main + 839.26s
    release).
    """
    raw = os.environ.get("MAIN2MAIN_UT_SHARDS", "1").strip()
    try:
        n = int(raw)
    except ValueError:
        ts_print(f"[pre_ci] ut: ignoring MAIN2MAIN_UT_SHARDS={raw!r} "
                 f"(not an integer)")
        return 1
    return max(1, n)


def _ut_lanes_parallel() -> bool:
    """Whether the main and release batches run at the same time.

    Default ON: they are separate processes over separate vllm trees with
    their own ``VLLM_VERSION``, so serializing them only doubled the wall
    clock.  ``MAIN2MAIN_UT_LANES_PARALLEL=0`` restores the serial order — the
    switch to flip when bisecting a concurrency-shaped failure.
    """
    return os.environ.get(
        "MAIN2MAIN_UT_LANES_PARALLEL", "1").lower() not in (
            "0", "false", "no", "off")


def _split_targets(targets: list[str], shards: int) -> list[list[str]]:
    """Split ``targets`` into ``shards`` CONTIGUOUS chunks.

    Contiguous, never round-robin.  The list is already in pytest's
    collection order, and that order is what keeps the known module-level
    polluters (test_vocab_parallel_embedding.py's parallel_state MagicMocks,
    test_batch_invariant.py's global torch.library.Library, test_logger.py's
    handler bound to a deleted TemporaryDirectory) BEHIND the tests they used
    to break.  A contiguous slice only ever REMOVES predecessors, so every
    test keeps a subset of the state it sees today; round-robin would move a
    polluter ahead of victims in another process (the 371-violation cascade
    of run 38405850804).
    """
    if shards <= 1 or len(targets) <= 1:
        return [list(targets)]
    shards = min(shards, len(targets))
    base, extra = divmod(len(targets), shards)
    chunks: list[list[str]] = []
    start = 0
    for i in range(shards):
        size = base + (1 if i < extra else 0)
        chunks.append(list(targets[start:start + size]))
        start += size
    return chunks


def _ut_job_workers(jobs: int) -> int:
    """Concurrency cap for the fan-out (never oversubscribe the box)."""
    cores = os.cpu_count() or 1
    return max(1, min(jobs, max(1, cores - 1)))


def _summarize_shards(summaries: list[str]) -> str:
    """Sum pytest's per-shard tallies into one lane total.

    Each shard's summary line covers only its own slice ("7450 passed"), so
    the lane would look like it ran a quarter of its 29.8k tests.  Used for
    the log/detail line only — the blocking decision stays per shard.
    """
    totals: dict[str, int] = {}
    for s in summaries:
        for m in re.finditer(
                r"(\d+) (passed|failed|skipped|error|errors|xfailed|xpassed|"
                r"deselected|warning|warnings)", s):
            totals[m.group(2)] = totals.get(m.group(2), 0) + int(m.group(1))
    if not totals:
        return ""
    order = ("passed", "failed", "error", "errors", "skipped", "xfailed",
             "xpassed")
    parts = [f"{totals[k]} {k}" for k in order if totals.get(k)]
    parts += [f"{n} {k}" for k, n in totals.items()
              if k not in order and n]
    return ", ".join(parts)


def _ut_port_cleanup_enabled() -> bool:
    return os.environ.get(
        "MAIN2MAIN_UT_PORT_CLEANUP", "1").lower() not in (
            "0", "false", "no", "off")


def _port_cleanup_supported() -> bool:
    """Linux/proc only: the cleanup is a no-op on Windows/macOS."""
    return os.name == "posix" and Path("/proc/net/tcp").exists()


def _ut_fixed_ports() -> list[int]:
    """Known fixed UT ports plus ``MAIN2MAIN_UT_FIXED_PORTS`` additions."""
    ports = list(_UT_FIXED_PORTS)
    raw = os.environ.get("MAIN2MAIN_UT_FIXED_PORTS")
    if raw is not None:
        stripped = raw.strip()
        if stripped.lower() in ("0", "false", "no", "off", "none"):
            return []
        for tok in re.split(r"[\s,]+", stripped):
            try:
                port = int(tok)
            except ValueError:
                continue
            if 0 < port < 65536 and port not in ports:
                ports.append(port)
    return ports


def _in_use_ports_from_text(text: str) -> set[int]:
    """Extract ``host:port``s from an ``Address already in use`` transcript.

    The fixed list covers the current proxy tests; parsing the failed batch's
    log lets a future test that picks another fixed port still get cleaned up
    before the next lane/round starts.
    """
    if "address already in use" not in text.lower():
        return set()
    return {int(m.group(1))
            for m in _ADDRESS_IN_USE_RE.finditer(text)
            if 0 < int(m.group(1)) < 65536}


def _listening_inodes_for_ports(ports: set[int]) -> dict[str, int]:
    """Map /proc/net/tcp{,6} LISTEN socket inode -> local port."""
    inodes: dict[str, int] = {}
    for name in ("tcp", "tcp6"):
        try:
            lines = Path(f"/proc/net/{name}").read_text(
                encoding="ascii", errors="replace").splitlines()[1:]
        except OSError:
            continue
        for line in lines:
            parts = line.split()
            if len(parts) < 10 or parts[3] != "0A":
                continue
            try:
                port = int(parts[1].rsplit(":", 1)[1], 16)
            except (ValueError, IndexError):
                continue
            if port in ports:
                inodes[parts[9]] = port
    return inodes


def _pids_holding_inodes(inodes: dict[str, int]) -> dict[int, set[int]]:
    """Find PIDs whose fd table owns any of the listening socket inodes."""
    wanted = {f"socket:[{ino}]": port for ino, port in inodes.items()}
    holding: dict[int, set[int]] = {}
    try:
        entries = os.listdir("/proc")
    except OSError:
        return holding
    for entry in entries:
        if not entry.isdigit():
            continue
        pid = int(entry)
        fd_dir = f"/proc/{pid}/fd"
        try:
            fds = os.listdir(fd_dir)
        except OSError:
            continue
        for fd in fds:
            try:
                target = os.readlink(f"{fd_dir}/{fd}")
            except OSError:
                continue
            port = wanted.get(target)
            if port is not None:
                holding.setdefault(pid, set()).add(port)
    return holding


def _ancestor_pids() -> set[int]:
    """Current process and its ancestors — never killed by port cleanup."""
    protected: set[int] = set()
    pid = os.getpid()
    for _ in range(64):
        if pid <= 1 or pid in protected:
            break
        protected.add(pid)
        try:
            stat = Path(f"/proc/{pid}/stat").read_text(
                encoding="ascii", errors="replace")
            ppid = int(stat.rsplit(")", 1)[1].split()[1])
        except (OSError, ValueError, IndexError):
            break
        pid = ppid
    return protected


def _ut_port_owner_cmdline(pid: int, repo: Path | None) -> tuple[bool, str]:
    """Whether ``pid`` looks like a leaked UT proxy/pytest process."""
    try:
        raw = Path(f"/proc/{pid}/cmdline").read_bytes()
    except OSError:
        return False, ""
    cmdline = " ".join(
        chunk.decode("utf-8", "replace") for chunk in raw.split(b"\0")
        if chunk
    ).strip()
    if not cmdline:
        return False, ""
    low = cmdline.lower()
    if any(token in low for token in _UT_PORT_OWNER_TOKENS):
        return True, cmdline
    if "python" in low:
        if repo is not None:
            repo_s = str(Path(repo).resolve())
            if repo_s in cmdline:
                return True, cmdline
            try:
                cwd = os.readlink(f"/proc/{pid}/cwd")
            except OSError:
                cwd = ""
            if cwd == repo_s or cwd.startswith(repo_s + os.sep):
                return True, cmdline
    return False, cmdline


def _pid_alive(pid: int) -> bool:
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    try:
        stat = Path(f"/proc/{pid}/stat").read_text(
            encoding="ascii", errors="replace")
        if stat.rsplit(")", 1)[1].split()[0] == "Z":
            return False  # zombie still answers kill(pid, 0)
    except (OSError, IndexError):
        pass
    return True


def _terminate_ut_port_owner(pid: int) -> str:
    """SIGTERM then SIGKILL a leftover proxy process; returns the action."""
    try:
        os.kill(pid, signal.SIGTERM)
    except ProcessLookupError:
        return "already-gone"
    except PermissionError:
        return "kill-failed"
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return "terminated"
        time.sleep(0.05)
    try:
        os.kill(pid, signal.SIGKILL)
    except ProcessLookupError:
        return "terminated"
    except PermissionError:
        return "kill-failed"
    deadline = time.monotonic() + 1.0
    while time.monotonic() < deadline:
        if not _pid_alive(pid):
            return "killed"
        time.sleep(0.05)
    return "still-alive"


def _port_released(port: int) -> bool:
    """Best-effort bind probe: True when nothing listens on the port."""
    sock = socket.socket(socket.AF_INET, socket.SOCK_STREAM)
    try:
        sock.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        sock.bind(("127.0.0.1", port))
        return True
    except OSError:
        return False
    finally:
        sock.close()


def _free_fixed_ut_ports(repo: Path | None = None,
                         extra_ports: set[int] | None = None,
                         phase: str = "") -> list[dict]:
    """Kill leaked UT proxy workers holding the fixed test ports.

    Must only be called by the coordinator thread between jobs/groups: a
    parallel shard sibling may legitimately own one of these ports while it
    runs, so scanning inside ``_run_batch_job`` would kill live tests.

    Only LISTEN sockets on the configured ports whose owning process matches
    a proxy/uvicorn/repo command line are touched, and the current process
    plus its ancestors are always protected; anything else is recorded as
    skipped so a human can see why the cleanup did not help.  Returns the
    action records (also persisted into quality_gate.json by the gate).
    """
    if not _ut_port_cleanup_enabled() or not _port_cleanup_supported():
        return []
    ports = set(_ut_fixed_ports())
    ports |= {int(p) for p in (extra_ports or [])
              if p and 0 < int(p) < 65536}
    if not ports:
        return []
    listeners = _listening_inodes_for_ports(ports)
    if not listeners:
        return []
    holding = _pids_holding_inodes(listeners)
    if not holding:
        records = [{
            "phase": phase,
            "port": sorted(set(listeners.values())),
            "pid": None,
            "cmdline": "",
            "action": "unowned-listener",
        }]
        ts_print(f"[pre_ci] ut: fixed-port cleanup ({phase or 'cleanup'}): "
                 f"listener(s) on {records[0]['port']} have no visible "
                 f"owning PID")
        return records
    protected = _ancestor_pids()
    records: list[dict] = []
    acted_ports: set[int] = set()
    for pid in sorted(holding):
        port_set = sorted(holding[pid])
        if pid in protected:
            records.append({"phase": phase, "port": port_set, "pid": pid,
                            "cmdline": "", "action": "skipped-protected"})
            continue
        matched, cmdline = _ut_port_owner_cmdline(pid, repo)
        if not matched:
            records.append({"phase": phase, "port": port_set, "pid": pid,
                            "cmdline": cmdline[:240],
                            "action": "skipped-unrecognized"})
            ts_print(f"[pre_ci] ut: fixed-port cleanup ({phase or 'cleanup'}): "
                     f"leaving pid={pid} on port(s) {port_set} — command line "
                     f"does not look like a UT proxy process")
            continue
        action = _terminate_ut_port_owner(pid)
        records.append({"phase": phase, "port": port_set, "pid": pid,
                        "cmdline": cmdline[:240], "action": action})
        acted_ports.update(port_set)
        ts_print(f"[pre_ci] ut: fixed-port cleanup ({phase or 'cleanup'}): "
                 f"pid={pid} port(s)={port_set} action={action} "
                 f"cmd={' '.join(cmdline.split())[:160]}")
    for port in sorted(acted_ports):
        if not _port_released(port):
            records.append({"phase": phase, "port": [port], "pid": None,
                            "cmdline": "", "action": "still-listening"})
            ts_print(f"[pre_ci] ut: fixed-port cleanup ({phase or 'cleanup'}): "
                     f"port {port} still occupied after cleanup")
    return records


def _terminate_batch_process_group(proc: subprocess.Popen) -> None:
    """SIGTERM the batch's process group, then let the caller reap it."""
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGTERM)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    else:
        try:
            proc.terminate()
        except OSError:
            pass
    try:
        proc.wait(timeout=5)
    except subprocess.TimeoutExpired:
        pass


def _reap_batch_process_group(proc: subprocess.Popen) -> None:
    """SIGKILL whatever is left in the batch's process group.

    Called in a ``finally`` even after pytest exited 0: a test can leave a
    uvicorn/proxy worker behind in the same process group, and that worker
    keeps the fixed port bound for the next lane.  Children that escaped the
    group (``start_new_session`` inside a fixture) are handled by
    ``_free_fixed_ut_ports`` between groups.
    """
    if os.name == "posix":
        try:
            os.killpg(proc.pid, signal.SIGKILL)
        except (ProcessLookupError, PermissionError, OSError):
            pass
    try:
        if proc.poll() is None:
            proc.kill()
    except OSError:
        pass
    try:
        proc.wait(timeout=10)
    except (OSError, subprocess.TimeoutExpired):
        pass


def _run_batch_process(cmd: list[str], *, cwd: str, env: dict,
                       timeout: float, out_path: Path,
                       err_path: Path) -> tuple[int, bool, str]:
    """Run one pytest batch in its own process session.

    Returns ``(exit_code, timed_out, combined_output)``.  Output goes to
    files rather than PIPE: a leaked child inheriting the pipe would keep
    ``communicate()`` waiting for EOF even after pytest itself exited, turning
    a clean batch into a timeout.  Every path kills the whole process group
    so a test-spawned uvicorn cannot outlive the batch.
    """
    out_path.parent.mkdir(parents=True, exist_ok=True)
    popen_kwargs: dict = {
        "cwd": cwd,
        "env": env,
        "stdin": subprocess.DEVNULL,
    }
    if os.name == "posix":
        # New session => the child's PID is its process-group ID, so killpg
        # reaches every worker pytest spawned.
        popen_kwargs["start_new_session"] = True
    timed_out = False
    code = -1
    proc: subprocess.Popen | None = None
    try:
        with open(out_path, "w", encoding="utf-8", errors="replace") as out_f, \
                open(err_path, "w", encoding="utf-8", errors="replace") as err_f:
            proc = subprocess.Popen(cmd, stdout=out_f, stderr=err_f,
                                    **popen_kwargs)
            try:
                proc.wait(timeout=timeout)
                code = proc.returncode if proc.returncode is not None else -1
            except subprocess.TimeoutExpired:
                timed_out = True
                _terminate_batch_process_group(proc)
                code = proc.returncode if proc.returncode is not None else -1
            finally:
                _reap_batch_process_group(proc)
    finally:
        if proc is not None and proc.poll() is None:
            try:
                proc.kill()
                proc.wait(timeout=10)
            except (OSError, subprocess.TimeoutExpired):
                pass
    parts = []
    for path in (out_path, err_path):
        try:
            parts.append(path.read_text(encoding="utf-8", errors="replace"))
        except OSError:
            pass
    return code, timed_out, "".join(parts)


def _run_batch_job(job: dict) -> dict:
    """Run ONE (lane, shard) pytest batch.  Never raises.

    Returns the job enriched with the batch output, exit code, timeout flag,
    its OWN ``target_files`` provenance set and the env pieces the log header
    needs.  The provenance set must be per-shard: validating a parsed
    FAILED/ERROR line against the whole batch's files would silently discard
    another shard's genuine failure — the mirror image of the phantom-node
    bug (run 48621545587).
    """
    env = _build_ut_env(job["repo"], Path(job["vllm_tree"]),
                        job["fake_bin_dir"])
    if job["vllm_version"]:
        # A raw git worktree has no installed vllm metadata, so
        # vllm_ascend.utils.vllm_version_is cannot infer the lane from
        # __version__ — VLLM_VERSION forces release guards to resolve the
        # way CI's release leg does.
        env["VLLM_VERSION"] = job["vllm_version"]
    if job["multi"]:
        # N concurrent pytest processes on one box: let each own a single
        # BLAS/OpenMP worker instead of every process spawning cpu_count.
        for key in ("OMP_NUM_THREADS", "MKL_NUM_THREADS",
                    "OPENBLAS_NUM_THREADS", "NUMEXPR_NUM_THREADS"):
            env[key] = "1"
    cmd = [*job["pytest_cmd"], "-q", "--tb=short", "--no-header",
           # --continue-on-collection-errors: a single file that fails to
           # import (e.g. an env-specific ModuleNotFoundError) must NOT abort
           # the batch and mask every other test (run 31563761175: sfa_pd_rd2h
           # collection error hid 8 real regressions that PR CI then exposed).
           # -p ut_namespace: PYTHONPATH=<ascend>:<vllm> makes vllm's regular
           # examples/ package shadow ascend's namespace examples/ —
           # pre-register the ascend dir so the batch matches real CI.
           "--continue-on-collection-errors",
           "-p", "main2main_flow.scripts.utils.ut_namespace",
           *job["targets"], "-k", job["exclude_expr"]]
    out = ""
    code = -1
    timed_out = False
    ts_print(f"\n[pre_ci] ut: === batch [{job['label']}/{job['run_name']}] "
             f"PYTHONPATH={env.get('PYTHONPATH', '')} ===")
    part = Path(job["part_path"])
    out_path = part.with_name(part.name + ".stdout")
    err_path = part.with_name(part.name + ".stderr")
    try:
        code, timed_out, raw = _run_batch_process(
            cmd, cwd=str(job["repo"]), env=env,
            timeout=job["timeout"], out_path=out_path, err_path=err_path,
        )
        out = strip_ansi(raw)
    except Exception as exc:  # noqa: BLE001 — one shard must not kill others
        out = f"harness error: {exc}"
    finally:
        for path in (out_path, err_path):
            try:
                path.unlink(missing_ok=True)
            except OSError:
                pass
    # Each job owns its own log part: concurrent jobs appending to one file
    # would interleave tracebacks, and the spliced log must stay byte-stable
    # regardless of which shard finished first.
    env_header = (
        f"# pytest cmd: {' '.join(cmd)}\n"
        f"# repo: {Path(job['repo']).resolve()}\n"
        f"# vllm: {Path(job['vllm_tree']).resolve()}\n"
        f"# PYTHONPATH: {env.get('PYTHONPATH', '')}\n")
    try:
        part.write_text(
            f"{job['header']}{env_header}"
            f"\n===== run: {job['run_name']} (exit={code}) =====\n{out}",
            encoding="utf-8")
    except OSError as exc:  # noqa: BLE001 — a log write must not gate UT
        ts_print(f"[pre_ci] ut: could not write {part}: {exc}")
    return {
        **job,
        "exit": code,
        "timed_out": timed_out,
        "target_files": {t.split("::", 1)[0].removeprefix("./")
                         for t in job["targets"]},
    }


def check_ut(repo: Path, vllm_path: str | Path | None = None,
             vllm_release_path: str | Path | None = None,
             release_tag: str = "",
             known_failures: set[str] | None = None,
             node_ids: list[str] | None = None,
             log_path: Path | str | None = None,
             lanes_parallel: bool | None = None) -> dict:
    """Run the CPU-UT batch, aligned with CI's single-process execution.

    Runs the same CPU-routed tests/ut/* files as CI's CPU runner
    (linux-amd64-cpu-8-hk), but on whatever machine main2main runs on.
    Mirrors vllm-ascend's ``run_selected_tests.sh`` cpu-ut batch: ALL files
    in ONE pytest process per lane (CI runs 2044 tests in ~44s; per-file
    subprocess isolation cost ~5 min per version).  ``MAIN2MAIN_UT_SHARDS``
    splits a lane into contiguous chunks that run concurrently — same
    collection order, fewer predecessors per test.

    Runs the batch against the target main vllm checkout (``vllm_path``).
    When ``vllm_release_path`` (a worktree of the pinned release tag) and
    ``release_tag`` are also given, a SECOND batch runs against the
    release tree with ``VLLM_VERSION`` set — CI's release leg has no
    cpu-ut, so this is the only UT-level signal for the release lane.
    Release-batch node IDs listed in ``release_ut_baseline.json`` are
    reported but never block (pre-existing release-lane failures are not
    the adaptation's fault), and a release-lane node that this run's
    base-tree snapshot already fails on the main lane is exempted the same
    way while both lanes fail it with the same exception kind (see
    :func:`_release_inherits_main_baseline`).  Main-lane node IDs matching
    this run's base-tree snapshot (``known_failures``, defaulting to the
    workspace ``base_ut_failures.json`` recorded at kickoff by
    :func:`compute_base_ut_baseline`) are reported but never block the
    same way — run 38383045302 burned 5 attempts on failures the adapter
    proved pre-existing on the fresh-mode base tree.  Pass an explicit
    ``set()`` to disable the exemption (that is exactly how the snapshot
    itself is taken).

    ``test_schedule_body_matches_pinned_release_tag`` is excluded on BOTH
    batches — see ``_BALANCE_TAG_BODY_TEST``.

    ``node_ids`` runs a REDUCED batch: the given node IDs (or file paths)
    replace the whole ``tests/ut`` file list.  The gate's fix loop uses it
    to re-run only what failed in the previous round (~seconds instead of
    ~10 min for 27k tests) and then confirms GREEN reduced rounds with one
    full batch on the same tree — a reduced run changes the single-process
    collection order, so it can both hide and manufacture pollution-driven
    failures and must never be the final word.  A reduced round whose
    failures carry no node granularity (collection crash, timeout) reports
    none, which makes the caller fall back to the full batch.

    ``log_path`` overrides where the pytest transcript lands (default
    ``<ut venv>``/ut_full.log).  The gate passes its own path so a reduced
    round never truncates the full-batch log the fix adapter may need.

    ``lanes_parallel`` overrides the ``MAIN2MAIN_UT_LANES_PARALLEL`` env for
    this call (``False`` forces the main and release batches to run one at a
    time).  The gate uses it to serial-confirm failures the parallel lanes
    produced: several CPU-UTs (the disaggregated-prefill proxy examples) bind
    fixed ports or share a ``/tmp`` RPC path, so concurrent lanes can collide
    even when the adapted tree is fine (run 50108541407 lost its PR to that
    cross-lane collision).  The result carries ``blocking_nodes`` (the union
    of unexempted failed node/file tokens across BOTH lanes) and
    ``blocking_unparsed`` (timeout / collection-crash blockers with no node
    granularity), which lets the caller re-run exactly the failures serially.

    Env mirrors CI: venv with --system-site-packages + numpy==1.26.4
    (from triton-ascend metadata) + PYTHONPATH=ascend:vllm.  torch_npu
    is mocked by conftest, so the venv python's C-extension issue that
    broke A2-NPU-UT in PR #13657 does not apply here.

    Returns dict with ``violations`` (failing test node IDs) and
    ``detail``.  Empty violations + non-skipped → pass.
    """
    cpu_files = _collect_cpu_ut_files(repo)
    if not cpu_files:
        ts_print("\n[pre_ci] ut: SKIPPED — tests/ut not found or no CPU tests")
        return {"violations": [], "detail": "tests/ut not found", "skipped": True,
                "log_path": "", "venv_python": ""}

    if not vllm_path:
        ts_print("\n[pre_ci] ut: SKIPPED — no vllm path configured")
        return {"violations": [], "detail": "no vllm path", "skipped": True,
                "log_path": "", "venv_python": ""}

    ts_print(f"\n[pre_ci] ut: collected {len(cpu_files)} CPU test files "
             f"(single process, NPU-convention a2/ and a3_2/ excluded)")

    # Reduced re-run (the gate's fix loop): target only the node IDs the
    # previous round failed.  The batch is one pytest process either way, so
    # this is the same lane shape with a narrower target list — see the
    # ``node_ids`` docstring for why it is never the final word.
    reduced = bool(node_ids)
    pytest_targets = list(node_ids) if node_ids else list(cpu_files)
    if reduced:
        ts_print(f"[pre_ci] ut: REDUCED re-run — {len(pytest_targets)} "
                 f"node/file target(s) from the previous round (full batch "
                 f"is {len(cpu_files)} files)")

    # Read numpy constraint from triton-ascend metadata (mirror _check_mypy).
    target_numpy_spec = _triton_numpy_spec()

    # Persistent venv (created once, reused across attempts and steps) with
    # --system-site-packages + the numpy constraint.
    venv_dir, venv_python = _ensure_ut_venv(target_numpy_spec)
    # Resolve the system pytest only AFTER the venv: the venv runs pytest
    # via `python -m pytest` (system-site-packages), so a missing pytest
    # console script on PATH does not mean UT cannot run.
    pytest_bin = shutil.which("pytest")
    if not venv_dir and not pytest_bin:
        ts_print("\n[pre_ci] ut: SKIPPED — no usable venv and pytest not installed")
        return {"violations": [], "detail": "pytest not installed", "skipped": True,
                "log_path": "", "venv_python": ""}
    # Upstream CI invokes the pytest CONSOLE script (`pytest -sv ...`),
    # whose sys.path[0] is the script's own directory.  `python -m pytest`
    # instead prepends the cwd — the graded tree — AHEAD of PYTHONPATH.
    # The pure-CPU profile no longer depends on sys.path order (the
    # in-tree _build_info swap above), so this is invocation parity with
    # upstream, not a correctness knob.  Prefer the venv's pytest script;
    # fall back loudly if it is missing.
    pytest_cmd = [pytest_bin]
    if venv_dir:
        venv_pytest = Path(venv_python).parent / "pytest"
        if venv_pytest.exists():
            pytest_cmd = [str(venv_pytest)]
            ts_print(f"[pre_ci] ut: using venv pytest script {venv_pytest}")
        else:
            # No venv-local pytest (shared system site-packages): -m with
            # PYTHONSAFEPATH (see _build_ut_env) matches upstream's
            # console-script sys.path semantics.
            ts_print("[pre_ci] ut: venv has no pytest script — using "
                     f"{venv_python} -m pytest (PYTHONSAFEPATH keeps the "
                     "cwd off sys.path)")
            pytest_cmd = [str(venv_python), "-m", "pytest"]

    # Full pytest stdout is persisted here so the adapter (fix mode) can
    # grep complete tracebacks when a violation's excerpt was truncated.
    # Callers that run several flag-scoped batches (the gate: full, then
    # reduced rounds) pass their own path so the full log survives.
    if log_path is None:
        log_path = (venv_dir or WORKSPACE_DIR) / UT_FULL_LOG_NAME
    else:
        log_path = Path(log_path)

    fake_bin_dir = _make_fake_npu_smi()
    # Defined before the try so the finally below can always restore, even
    # if the swap itself never ran (kill switch, missing/malformed file).
    build_info: Path | None = None
    build_info_original: str | None = None

    all_violations: list[str] = []
    baseline_violations: list[str] = []
    main_failed_nodes: list[str] = []
    # Union of unexempted failed tokens across both lanes (the gate's serial
    # confirmation re-runs exactly these) plus blockers without a token.
    blocking_nodes: set[str] = set()
    blocking_unparsed = 0
    # Exception class per node as the MAIN lane reported it this round, used
    # to decide whether a release-lane copy of the same (base-tree-known)
    # node is the same failure or a new, release-only break.
    main_failure_kinds: dict[str, set[str]] = {}
    # Release-lane nodes exempted by the main snapshot (not by the release
    # file) — counted in the detail so the reader can tell the two apart.
    release_inherited: set[str] = set()
    # Failure-shaped tokens that were NOT one of this batch's targets (log
    # prose).  Reported once each; never a node, never a violation.
    ignored_targets: set[str] = set()
    all_files_clean = True
    details: list[str] = []
    # Nodeless ERROR lines are collection errors ("ERROR tests/ut/x.py -
    # ImportError: ...", no ::node): run 34583706211 died on one — with
    # parsed failures present it stayed invisible, and once alone it
    # degraded to a warnings-summary tail the adapter couldn't act on.
    failed_re = re.compile(r"^(FAILED|ERROR)\s+(\S+\.py(?:::\S+)?)")

    # Release-lane batches only: node IDs known to fail on the release
    # lane independent of the current adaptation (never block).
    baseline = _load_release_baseline() if vllm_release_path else set()
    # Main lane: node IDs this run's pristine base tree already failed
    # (see _load_main_baseline).  known_failures=None → load the snapshot;
    # an explicit set() disables the exemption (snapshot mode).
    main_baseline = (known_failures if known_failures is not None
                     else _load_main_baseline())
    # Cross-run environment-shaped failures (probe import / MagicMock dtype
    # shapes) that the per-run snapshot may have missed at kickoff.
    env_baseline = _main_env_baseline_entries()
    if env_baseline:
        ts_print(f"[pre_ci] ut: {len(env_baseline)} known environment-shaped "
                 f"failure(s) loaded from the cross-run baseline "
                 f"(MAIN2MAIN_UT_ENV_BASELINE=0 disables)")

    # One pytest process PER SHARD over the CPU-UT files — upstream's cpu-UT
    # lane shape, so no per-file list can rot as upstream's tests evolve.
    # In pytest's collection order the known module-level polluters cannot
    # bite their victims: test_vocab_parallel_embedding.py leaks
    # parallel_state MagicMocks at module scope and test_batch_invariant.py a
    # global torch.library.Library, but both sort AFTER the ops/ files they
    # used to break (test_gdn_layerwise_kv / test_linear), and the
    # upstream-recipe control lane has been single-process green on the same
    # trees (parity runs 38416535777 / 38497619728: only W4A8, a
    # build-profile artifact, ever failed there).  The per-file isolation
    # this replaced was an os.walk-order-era guard (root files ran before
    # subdirs, polluters before victims — run 38405850804's 371-violation
    # cascade); the order fix removed its reason, and a hardcoded filename
    # list is a maintenance trap.
    #
    # Sharding keeps that reasoning intact: _split_targets cuts CONTIGUOUS
    # slices, so a shard only ever REMOVES predecessors — every test sees a
    # subset of the module state it sees today (round-robin would move a
    # polluter ahead of its victims in another process).  The per-test cost
    # is uniform (~27.6 ms; run 48621545587: 822.85 s main + 839.26 s
    # release), so the fan-out scales near-linearly on idle cores.

    # (label, vllm tree for this batch, VLLM_VERSION value or "").  The
    # release tuple is appended only when both the worktree and the tag
    # are available — otherwise the run degrades to main-only.
    versions: list[tuple[str, Path, str]] = [("main", Path(vllm_path), "")]
    # Release-tree requirements the shared venv lacks (lmformatenforcer, run
    # 48621545587).  Called ONCE, before the fan-out: the venv is shared, so
    # installing from inside a shard job would mutate the environment the
    # sibling jobs are importing.
    release_install: dict = {}
    if vllm_release_path and release_tag:
        rel_ver = release_tag.lstrip("v")
        versions.append((rel_ver, Path(vllm_release_path), rel_ver))
        release_install = _install_missing_release_requirements(
            venv_python, Path(vllm_release_path))

    # A reduced run is a handful of node IDs: splitting it would only add
    # process startups and re-imports.
    chunks = _split_targets(pytest_targets, 1 if reduced else _ut_shards())
    shard_count = len(chunks)
    # A reduced run's budget is 10 min (a hung import must not burn the
    # gate); a FULL shard keeps the batch's 20 min — the shards run
    # concurrently, so one slow shard must not be cut short by its siblings.
    ut_timeout = 600 if reduced else 1200
    log_path.parent.mkdir(parents=True, exist_ok=True)

    jobs: list[dict] = []
    for label, batch_vllm, vllm_version in versions:
        lane_exclude = f"not {_BALANCE_TAG_BODY_TEST}"
        if vllm_version:
            # test_vllm_version_is unit-tests the VLLM_VERSION env fallback
            # with a mocked env; the release batch sets VLLM_VERSION for
            # real, so the fallback path is unreachable and the test fails
            # for env reasons only.
            lane_exclude += " and not test_vllm_version_is"
        for idx, chunk in enumerate(chunks):
            run_name = ("batch" if shard_count == 1
                        else f"batch[s{idx + 1}/{shard_count}]")
            if vllm_version:
                # Both lanes land in the SAME ut_full.log under labeled
                # headers — fix mode greps one file for either lane.
                tag = (f"[{label}] release-lane batch "
                       f"(VLLM_VERSION={vllm_version})")
                if shard_count > 1:
                    tag += f" shard {idx + 1}/{shard_count}"
                header = f"\n##### {tag} #####\n"
            elif idx == 0:
                # First main-lane block keeps the file banner the
                # single-process batch wrote.
                header = "# pre_ci UT full log\n"
            else:
                header = (f"\n##### [main] shard {idx + 1}/{shard_count} "
                          f"#####\n")
            jobs.append({
                "label": label,
                "shard": idx,
                "run_name": run_name,
                "repo": repo,
                "vllm_tree": batch_vllm,
                "vllm_version": vllm_version,
                "fake_bin_dir": fake_bin_dir,
                "pytest_cmd": pytest_cmd,
                "targets": chunk,
                "exclude_expr": lane_exclude,
                "timeout": ut_timeout,
                "multi": False,       # set once the concurrency is known
                "header": header,
                # Per-job log part, spliced in (lane, shard) order after the
                # fan-out so the final log never depends on completion order.
                "part_path": log_path.parent / (
                    f".{log_path.name}."
                    f"{re.sub(r'[^0-9A-Za-z_.-]', '_', label)}.{idx}.part"),
            })

    port_cleanup: list[dict] = []

    def _cleanup_fixed_ports(phase: str,
                             extra_ports: set[int] | None = None) -> None:
        # Coordinator-only: never call from inside a batch worker (a
        # parallel sibling may legitimately own one of the fixed ports).
        if not _ut_port_cleanup_enabled() or not _port_cleanup_supported():
            return
        records = _free_fixed_ut_ports(
            repo=repo, extra_ports=extra_ports, phase=phase)
        if records:
            port_cleanup.extend(records)

    try:
        # Swap INSIDE the try: any raise between here and the fan-out (or in
        # it) still reaches the finally and restores the install's bytes.
        build_info, build_info_original = _swap_pure_cpu_build_info(repo)
        if build_info is not None:
            ts_print(f"[pre_ci] ut: pure-CPU device profile active "
                     f"({build_info} __device_type__ -> "
                     f"{_PURE_CPU_DEVICE_TYPE}, upstream's SOC-less cpu-ut "
                     f"default; restored after the batch); set "
                     f"MAIN2MAIN_UT_PURE_CPU=0 to grade the tree's own "
                     f"profile")
        for label, _batch_vllm, _ver in versions:
            ts_print(f"[pre_ci] ut: [{label}] pure-CPU env "
                     f"(ASCEND_RT_VISIBLE_DEVICES='')")
        if len(jobs) > 1:
            ts_print(f"[pre_ci] ut: {len(jobs)} pytest job(s) — "
                     f"{len(versions)} lane(s) x {shard_count} shard(s)")

        # Lanes are independent processes over different vllm trees; only
        # MAIN2MAIN_UT_LANES_PARALLEL=0 (or an explicit lanes_parallel=False
        # from the gate's serial confirmation) keeps them strictly serialized.
        parallel_mode = (_ut_lanes_parallel()
                         if lanes_parallel is None else bool(lanes_parallel))
        lanes_ran_parallel = parallel_mode and len(versions) > 1
        if parallel_mode:
            groups = [jobs]
        else:
            groups = [[j for j in jobs if j["label"] == label]
                      for label, _v, _ver in versions]
        _cleanup_fixed_ports("before-fanout")
        results: list[dict] = []
        for group in groups:
            if not group:
                continue
            workers = _ut_job_workers(len(group))
            if workers > 1:
                # N pytest processes on one box: let each own a single
                # BLAS/OpenMP worker instead of every process spawning
                # cpu_count threads.
                for j in group:
                    j["multi"] = True
                with ThreadPoolExecutor(max_workers=workers) as pool:
                    group_results = list(pool.map(_run_batch_job, group))
            else:
                group_results = [_run_batch_job(j) for j in group]
            results.extend(group_results)
            # Between serial groups this is what clears a proxy worker the
            # just-finished lane leaked on a fixed port; after the final
            # group it keeps the orphan from leaking into the next gate
            # round / e2e lane.  Any port named by an Address-already-in-use
            # log is added to the fixed list for this sweep.
            extra_ports: set[int] = set()
            if _ut_port_cleanup_enabled() and _port_cleanup_supported():
                for res in group_results:
                    try:
                        txt = Path(res["part_path"]).read_text(
                            encoding="utf-8", errors="replace")
                    except OSError:
                        continue
                    extra_ports |= _in_use_ports_from_text(txt)
            phase = ("after-parallel" if parallel_mode
                     else f"after-{group[0]['label']}")
            _cleanup_fixed_ports(phase, extra_ports)

        # Deterministic log: concatenate the per-job parts in (lane, shard)
        # order, NOT in completion order.
        lane_order = {label: i for i, (label, _v, _ver) in enumerate(versions)}
        results.sort(key=lambda r: (lane_order[r["label"]], r["shard"]))
        lane_summaries: dict[str, list[str]] = {}

        def _consume(res: dict, clean: str) -> None:
            nonlocal all_files_clean, blocking_unparsed
            label = res["label"]
            name = res["run_name"]
            vllm_version = res["vllm_version"]
            target_files = res["target_files"]
            if res["timed_out"]:
                # A batch that never finished is not certified — silence was
                # the old behaviour and it let a hung shard read as clean.
                all_files_clean = False
                details.append(f"{label}/{name}: TIMEOUT({ut_timeout}s)")
                blocking_unparsed += 1
                all_violations.append(
                    f"[{label}] {name}: TIMEOUT({ut_timeout}s) — the shard "
                    f"did not finish, so its tests are unverified")
                ts_print(f"[pre_ci] ut: [{label}/{name}] batch "
                         f"TIMEOUT({ut_timeout}s)")
            seen: set[str] = set()
            run_blocking = 0
            for line in clean.splitlines():
                m = failed_re.search(line.strip())
                if not m:
                    continue
                token = m.group(2)
                if not _valid_failure_target(token, target_files):
                    if token not in ignored_targets:
                        ignored_targets.add(token)
                        ts_print(
                            f"[pre_ci] ut: [{label}] ignoring a "
                            f"failure-shaped line that is not one of this "
                            f"batch's targets: {token}")
                    continue
                if token in seen:
                    continue
                seen.add(token)
                v = f"[{label}] {line.strip()}"
                ex = _failure_excerpt(clean, line.strip())
                if ex:
                    v += "\n" + ex
                # Signature-guarded match against the cross-run env baseline
                # needs the captured excerpt too (the proxy probe import only
                # shows there, not in the pytest summary line).
                blob = line.strip() + ("\n" + ex if ex else "")
                if vllm_version and token in baseline:
                    baseline_violations.append(v)
                    continue
                if not vllm_version:
                    main_failed_nodes.append(token)
                    main_failure_kinds.setdefault(token, set()).add(
                        _failure_kind(line.strip()))
                    if _node_matches_baseline(token, main_baseline):
                        baseline_violations.append(v)
                        continue
                    if _env_baseline_matches(token, blob, env_baseline):
                        baseline_violations.append(v)
                        ts_print(
                            f"[pre_ci] ut: [{label}] {token} reproduced a "
                            f"known environment-shaped failure (kind="
                            f"{_failure_kind(line.strip())}) — exempt "
                            f"(MAIN2MAIN_UT_ENV_BASELINE=0 disables)")
                        continue
                elif (_release_inherits_main_baseline()
                        and _node_matches_baseline(token, main_baseline)):
                    # The base tree already fails this node on the main
                    # lane.  Same failure kind (or an unparseable one) →
                    # the release lane is re-reporting the same pre-existing
                    # failure, not a release-only break.
                    known = {k for k in (main_failure_kinds.get(token) or set())
                             if k != "unknown"}
                    kind = _failure_kind(line.strip())
                    if not known or kind == "unknown" or kind in known:
                        baseline_violations.append(v)
                        release_inherited.add(token)
                        continue
                    ts_print(
                        f"[pre_ci] ut: [{label}] {token} is in the base-tree "
                        f"snapshot but fails differently here "
                        f"({kind} vs {'/'.join(sorted(known))}) — blocking")
                elif _env_baseline_matches(token, blob, env_baseline):
                    # Release-lane copy of the same environment-shaped
                    # failure — exempted here too (the release static file's
                    # paths can drift: the proxy test moved out of
                    # tests/ut/proxy/), so the gate sees one verdict per lane.
                    baseline_violations.append(v)
                    ts_print(
                        f"[pre_ci] ut: [{label}] {token} reproduced a known "
                        f"environment-shaped failure — exempt "
                        f"(MAIN2MAIN_UT_ENV_BASELINE=0 disables)")
                    continue
                all_violations.append(v)
                blocking_nodes.add(token)
                run_blocking += 1
            if res["exit"] != 0 and not res["timed_out"]:
                if not seen:
                    all_files_clean = False
                    blocking_unparsed += 1
                    all_violations.append(
                        f"[{label}] {name}: exit={res['exit']} — "
                        f"{_unparseable_evidence(clean)}")
                elif run_blocking:
                    all_files_clean = False
                # else: every parsed failure baseline-matched (release
                # lane, pre-existing) — reported above, never blocks.
            summary_m = re.search(
                r"((?:\d+ failed, )?\d+ passed[^\n]*)", clean)
            summary = (summary_m.group(1) if summary_m
                       else f"exit={res['exit']}")
            lane_summaries.setdefault(label, []).append(summary)
            details.append(f"{label}/{name}: {summary}")
            ts_print(f"[pre_ci] ut: [{label}/{name}] {summary}")

        with log_path.open("w", encoding="utf-8") as lf:
            for res in results:
                part = Path(res["part_path"])
                try:
                    text = part.read_text(encoding="utf-8",
                                          errors="replace")
                except OSError:
                    text = ""
                finally:
                    part.unlink(missing_ok=True)
                lf.write(text)
                _consume(res, text)
        agg_lines: list[str] = []
        if shard_count > 1:
            for label, _v, _ver in versions:
                agg = _summarize_shards(lane_summaries.get(label, []))
                if agg:
                    agg_lines.append(f"{label}: {agg} across "
                                     f"{shard_count} shards")
                    details.append(f"{label}/total: {agg}")
                    ts_print(f"[pre_ci] ut: [{label}] TOTAL across "
                             f"{shard_count} shards: {agg}")
        aggregate_note = ("; " + "; ".join(agg_lines)) if agg_lines else ""

        # What the release-lane install did, in the detail string the fix
        # adapter and quality_gate.json read (a silent pip failure used to
        # surface only as a ModuleNotFoundError two lanes later).
        install_note = ""
        if release_install.get("installed"):
            install_note = ("; release deps installed: "
                            + ", ".join(release_install["installed"]))
        elif release_install.get("error"):
            install_note = ("; release deps NOT installed: "
                            + release_install["error"][:200])
        elif release_install.get("skipped"):
            names = ", ".join(s.split(" (")[0]
                              for s in release_install["skipped"])
            install_note = f"; release deps held back: {names}"

        baseline_note = ""
        if baseline_violations:
            # Print the baseline-matched failures as their OWN list with a
            # distinct tag.  The old one-line count buried them: a step whose
            # real failures happened to be on the base-tree snapshot looked
            # like "nothing to fix", and the blocking list was the only thing
            # anyone read (run 46793333353's engram failures were misread as
            # "known baseline, not ours").
            baseline_note = (f"; {len(baseline_violations)} baseline-matched "
                             f"(not blocking)")
            if release_inherited:
                baseline_note = (
                    f"; {len(baseline_violations)} baseline-matched "
                    f"(not blocking; {len(release_inherited)} release-lane "
                    f"failure(s) matched this run's main snapshot)")
            ts_print(f"\n[pre_ci] ut: {len(baseline_violations)} failure(s) "
                     f"matched the known baseline (not blocking):")
            for v in baseline_violations[:20]:
                ts_print(f"  [baseline] {v.splitlines()[0]}")
            if len(baseline_violations) > 20:
                ts_print(f"  ... and {len(baseline_violations) - 20} more "
                         f"baseline-matched")

        failed_nodes = sorted(set(main_failed_nodes))
        scope_note = (f"{len(pytest_targets)} re-run node/file target(s)"
                      if reduced else f"{len(cpu_files)} files")
        batch_note = ("single-process batch" if shard_count == 1
                      else f"{len(jobs)}-process batch, contiguous shards")
        cleanup_note = ""
        acted = [r for r in port_cleanup
                 if r.get("action") in ("terminated", "killed")]
        if acted:
            ports = sorted({p for r in acted for p in r.get("port", [])})
            cleanup_note = (
                f"; cleared {len(acted)} leftover proxy process(es) on "
                f"port(s) {', '.join(map(str, ports))}")
        if all_files_clean:
            ts_print(f"\n[pre_ci] ut: OK — {scope_note} clean")
            return {"violations": [],
                    "detail": f"UT clean ({scope_note}, "
                              f"{batch_note})" + aggregate_note
                    + baseline_note + install_note + cleanup_note,
                    "log_path": str(log_path),
                    "venv_python": str(venv_python) if venv_dir else "",
                    "failed_nodes": failed_nodes,
                    "blocking_nodes": sorted(blocking_nodes),
                    "blocking_unparsed": blocking_unparsed,
                    "lanes_parallel": lanes_ran_parallel,
                    "release_install": release_install,
                    "port_cleanup": port_cleanup,
                    "reduced": reduced}
        ts_print(f"\n[pre_ci] ut: {len(all_violations)} NEW failure(s) "
                 f"(blocking):")
        for v in all_violations[:20]:
            ts_print(f"  {v}")
        if len(all_violations) > 20:
            ts_print(f"  ... and {len(all_violations) - 20} more")
        return {"violations": all_violations,
                "detail": f"{len(all_violations)} new UT failure(s): "
                          + "; ".join(details) + baseline_note + install_note
                          + cleanup_note,
                "log_path": str(log_path),
                "venv_python": str(venv_python) if venv_dir else "",
                "failed_nodes": failed_nodes,
                "blocking_nodes": sorted(blocking_nodes),
                "blocking_unparsed": blocking_unparsed,
                "lanes_parallel": lanes_ran_parallel,
                "release_install": release_install,
                "port_cleanup": port_cleanup,
                "reduced": reduced}
    finally:
        # The venv persists across attempts/steps (recreated only on numpy
        # spec mismatch) — only the throwaway fake-bin dir is deleted here.
        if fake_bin_dir.exists():
            shutil.rmtree(fake_bin_dir, ignore_errors=True)
        # Restore the build profile the install generated, whatever the
        # batch outcome — the e2e lanes grade the same tree afterwards.
        _restore_build_info(build_info, build_info_original)


def compute_base_ut_baseline(repo: Path, vllm_path: str | Path) -> dict | None:
    """Snapshot the base tree's known-failing main-lane UT node IDs.

    Called by the flow ONCE per run, at kickoff, while the vllm tree is
    still pristine at the base commit (before any pointer bump).  Runs the
    same batch check_ut runs, but with the exemption disabled
    (``known_failures=set()``) so every real failure is captured, then
    writes :data:`_MAIN_UT_BASELINE_FILE` so later ``check_ut`` calls in
    this run treat those node IDs (or their whole file) as non-blocking.

    Returns the written record, or None on any failure (missing vllm
    checkout, empty repo) — a failed snapshot simply means the run has no
    baseline and the gate stays as strict as before.  Set
    ``MAIN2MAIN_BASE_UT_BASELINE=0`` to skip entirely.
    """
    if os.environ.get("MAIN2MAIN_BASE_UT_BASELINE", "1").lower() in (
            "0", "false", "no", "off"):
        ts_print("[pre_ci] ut: base-tree baseline disabled by env, skipping")
        return None
    env_entries = _main_env_baseline_entries()
    if env_entries:
        ts_print(f"[pre_ci] ut: cross-run env baseline active with "
                 f"{len(env_entries)} known environment-shaped failure(s) "
                 f"({_MAIN_UT_ENV_BASELINE_FILE.name})")
    vllm_path = Path(vllm_path)
    if not (vllm_path / ".git").exists():
        ts_print(f"[pre_ci] ut: no vllm checkout at {vllm_path}, "
                 f"base-tree baseline skipped")
        return None
    try:
        head = subprocess.run(
            ["git", "rev-parse", "HEAD"], cwd=str(vllm_path),
            capture_output=True, text=True, timeout=30,
        )
        recorded_head = head.stdout.strip() if head.returncode == 0 else ""
        ts_print(f"[pre_ci] ut: snapshotting base-tree UT baseline "
                 f"@ {recorded_head[:12] or 'unknown'} ...")
        result = check_ut(repo, vllm_path=vllm_path, known_failures=set())
    except Exception as exc:  # noqa: BLE001 — snapshot must never kill a run
        ts_print(f"[pre_ci] ut: base-tree baseline snapshot failed: {exc}")
        return None
    failed_nodes = sorted(set(result.get("failed_nodes", [])))
    if result.get("skipped"):
        # Nothing ran (broken venv, no pytest) — a written record would
        # falsely certify the base tree as clean.
        ts_print("[pre_ci] ut: base-tree baseline snapshot skipped "
                 f"({result.get('detail', '')}), no record written")
        return None
    record = {
        "excluded": failed_nodes,
        "recorded_head": recorded_head,
        "recorded_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"),
        "detail": result.get("detail", ""),
    }
    try:
        _MAIN_UT_BASELINE_FILE.write_text(
            json.dumps(record, indent=2) + "\n", encoding="utf-8")
    except Exception as exc:  # noqa: BLE001
        ts_print(f"[pre_ci] ut: failed to write base-tree baseline: {exc}")
        return None
    ts_print(f"[pre_ci] ut: base-tree baseline written "
             f"({len(failed_nodes)} node(s)) -> {_MAIN_UT_BASELINE_FILE}")
    return record
