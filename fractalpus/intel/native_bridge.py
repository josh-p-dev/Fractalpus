"""Razor-thin (<=50 LOC) default-ON native Blood `intel` bridge with circuit-breaker fallback."""

from __future__ import annotations

import json, os, shutil, subprocess
from typing import Any


def _find_native_bin() -> str | None:
    if os.environ.get("FRACTALPUS_INTEL_DISABLE_NATIVE", "").strip() in {"1", "true", "yes"}:
        return None
    env_bin = os.environ.get("FRACTALPUS_NATIVE_BIN", "").strip()
    return env_bin if env_bin and os.path.isfile(env_bin) else shutil.which("fractalpus-native")


def _run_native(args: list[str], *, stdin_text: str | None = None, timeout: float = 5.0) -> dict[str, Any] | None:
    exe = _find_native_bin()
    if not exe:
        return None
    try:
        proc = subprocess.run(
            [exe, "intel", *args, "--json"],
            input=stdin_text, capture_output=True, text=True,
            encoding="utf-8", errors="replace", timeout=timeout, check=False,
        )
        if proc.returncode != 0 or not proc.stdout.strip():
            return None
        data = json.loads(proc.stdout.strip().splitlines()[-1])
        return data if isinstance(data, dict) and data.get("ok") is True else None
    except (OSError, subprocess.SubprocessError, json.JSONDecodeError, ValueError):
        return None


def native_redact_egress(text: str) -> str | None:
    res = _run_native(["redact", "--input", "-"], stdin_text=text)
    return str(res["redacted_text"]) if res and isinstance(res.get("redacted_text"), str) else None


def native_route_cascade(
    *, files_touched: int = 1, tokens_in: int = 1000, tokens_out: int = 250,
    deterministic: bool = False, shortlist: bool = False, semantic: bool = True,
    nouls: str = "", confidence_bps: int = 9000,
) -> dict[str, Any] | None:
    args = ["route", "--files", str(files_touched), "--tokens-in", str(tokens_in), "--tokens-out", str(tokens_out), "--confidence-bps", str(confidence_bps)]
    for flag, on in (("--deterministic", deterministic), ("--shortlist", shortlist), ("--semantic", semantic)):
        if on:
            args.append(flag)
    if nouls:
        args.extend(["--nouls", nouls])
    return _run_native(args)
