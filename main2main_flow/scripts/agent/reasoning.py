# SPDX-License-Identifier: Apache-2.0
"""Resolve OpenCode reasoning variants from the current project's catalog."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from functools import lru_cache
from pathlib import Path
from urllib.parse import quote

from main2main_flow.scripts.utils.utils import ts_print


# Only rank known reasoning levels. Custom variants can change unrelated
# settings (e.g. price or context size), and their order has no meaning.
_LEVELS = ("max", "ultra", "xhigh", "high", "medium", "low", "minimal", "thinking")


def _variants(record: dict) -> set[str]:
    if record.get("disabled") or record.get("enabled") is False:
        return set()
    variants = record.get("variants")
    if isinstance(variants, dict):
        return {name for name, options in variants.items()
                if isinstance(options, dict) and not options.get("disabled")
                and options.get("enabled") is not False}
    if isinstance(variants, list):
        return {item["id"] for item in variants
                if isinstance(item, dict) and isinstance(item.get("id"), str)
                and not item.get("disabled") and item.get("enabled") is not False}
    return set()


def _legacy_catalog(output: str) -> dict[str, set[str]]:
    # v1 models --verbose prints one provider/model line followed by a
    # pretty-printed JSON object. Model ids can themselves contain slashes.
    decoder = json.JSONDecoder()
    catalog = {}
    pos = 0
    while pos < len(output):
        end = output.find("\n", pos)
        if end < 0:
            break
        name = output[pos:end].strip()
        pos = end + 1
        if "/" not in name or not output.startswith("{", pos):
            continue
        try:
            info, pos = decoder.raw_decode(output, pos)
        except ValueError:
            continue
        catalog[name] = _variants(info)
    return catalog


@lru_cache(maxsize=8)
def _catalog(directory: str, config: str, modern: bool) -> dict[str, set[str]]:
    """Cache only names and variants. Provider settings can contain secrets."""
    def probe(*args: str) -> str:
        return subprocess.run(
            ["opencode", *args], cwd=directory, stdin=subprocess.DEVNULL,
            capture_output=True, encoding="utf-8", errors="replace",
            timeout=15, check=True,
        ).stdout

    try:
        if not modern:
            return _legacy_catalog(probe("models", "--verbose"))
        # The shared server loads a project's providers on first use.
        # Without the directory header /api/model returns the home catalog.
        probe("models")
        location = directory if directory.isascii() else quote(directory)
        response = json.loads(probe("api", "GET", "/api/model", "--header",
                                    f"x-opencode-directory:{location}"))
        if not isinstance(response, dict) or not isinstance(response.get("data"), list):
            raise ValueError("missing model list")
        return {f"{m['providerID']}/{m['id']}": _variants(m)
                for m in response["data"] if isinstance(m, dict)
                and m.get("providerID") and m.get("id")}
    except (OSError, subprocess.SubprocessError, ValueError) as exc:
        ts_print(f"[opencode] model catalog unavailable ({type(exc).__name__}), "
                 "keeping provider defaults", file=sys.stderr)
        return {}


def model_args(model: str, help_text: str, cwd: Path | None = None) -> list[str]:
    """Build model arguments without overriding an explicitly pinned variant."""
    args = ["--model", model]
    preference = os.getenv("MAIN2MAIN_REASONING_EFFORT", "max").strip().lower() or "max"
    if "#" in model or preference == "default":
        return args
    modern = "#variant" in help_text
    if not modern and "--variant" not in help_text:
        ts_print(f"[opencode] {model}: CLI has no variant selector, keeping default", file=sys.stderr)
        return args
    catalog = _catalog(str((cwd or Path.cwd()).resolve()), os.getenv("OPENCODE_CONFIG", ""), modern)
    offered = catalog.get(model, set())
    priorities = _LEVELS if preference in ("auto", "max") else (preference,)
    chosen = next((name for name in priorities if name in offered and name in _LEVELS), None)
    if not chosen:
        reason = "model not in catalog" if model not in catalog else "no matching reasoning variant"
        ts_print(f"[opencode] {model}: {reason}, keeping default", file=sys.stderr)
        return args
    ts_print(f"[opencode] {model} reasoning={chosen} "
             f"available={','.join(v for v in _LEVELS if v in offered)}", file=sys.stderr)
    return ["--model", f"{model}#{chosen}"] if modern else [*args, "--variant", chosen]
