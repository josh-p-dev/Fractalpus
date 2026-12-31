"""Native Blood S0 bus directory listing with graceful Python fallback."""
from __future__ import annotations

import json
import os
import pathlib
import subprocess
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


def _silent_subprocess_kwargs() -> dict[str, Any]:
    if os.name == "nt":
        return {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0)}
    return {}


def find_bus_status_fast_binary(
    repo_root: pathlib.Path | str | None = None,
) -> pathlib.Path | None:
    """Locate the native ``bus_status_fast`` Blood S0 binary if built."""
    root = (
        pathlib.Path(repo_root).resolve()
        if repo_root is not None
        else pathlib.Path(__file__).resolve().parents[2]
    )
    target_dir = root / "fractalpus-native" / "bus_status_fast" / "target"
    for name in ("bus_status_fast.exe", "bus_status_fast"):
        candidate = target_dir / name
        if candidate.is_file():
            return candidate
    return None


def list_bus_directory(
    shifts_dir: pathlib.Path | str,
    *,
    binary_path: pathlib.Path | str | None = None,
) -> dict[str, Any]:
    """List shift-card ``.json`` files in ``shifts_dir``.

    Uses the native ``bus_status_fast`` Blood S0 binary when available and
    gracefully falls back to pure Python ``iterdir()`` otherwise.
    """
    shifts_path = pathlib.Path(shifts_dir)
    bin_path: pathlib.Path | None = (
        pathlib.Path(binary_path)
        if binary_path is not None
        else find_bus_status_fast_binary()
    )
    if bin_path is not None and bin_path.is_file():
        try:
            proc = subprocess.run(
                [str(bin_path), "directory", str(shifts_path)],
                check=False,
                capture_output=True,
                text=True,
                timeout=5.0,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                data = json.loads(proc.stdout.lstrip("\ufeff"))
                if isinstance(data, dict) and data.get("ok") is True:
                    result = dict(data)
                    raw_entries = result.get("entries")
                    if isinstance(raw_entries, list):
                        filtered = [
                            name
                            for name in raw_entries
                            if isinstance(name, str)
                            and not name.lower().endswith((".staleness", ".staleness.json"))
                        ]
                        result["entries"] = filtered
                        result["count"] = len(filtered)
                    result["used_native"] = True
                    result["engine"] = "blood_s0"
                    result["binary_path"] = str(bin_path)
                    return result
        except (OSError, subprocess.SubprocessError, ValueError):
            pass

    exists = shifts_path.exists() and shifts_path.is_dir()
    entries: list[str] = []
    if exists:
        entries = sorted(
            p.name
            for p in shifts_path.iterdir()
            if p.is_file()
            and p.name.endswith(".json")
            and p.name != "DONE.json"
            and not p.name.startswith(".")
            and not p.name.lower().endswith((".staleness", ".staleness.json"))
        )
    return {
        "ok": True,
        "engine": "python_fallback",
        "used_native": False,
        "exists": shifts_path.exists(),
        "entries": entries,
        "count": len(entries),
    }


__all__ = [
    "find_bus_status_fast_binary",
    "list_bus_directory",
]
