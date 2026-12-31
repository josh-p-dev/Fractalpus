# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
"""Release version-parity preflight integration."""

from __future__ import annotations

import json
import subprocess
import sys
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs


@dataclass(frozen=True)
class ParityResult:
    """Structured result from `scripts/check_release_parity.py`."""

    ok: bool
    exit_code: int
    status: str
    expected_version: str
    mismatches: list[dict[str, Any]] = field(default_factory=list)
    advisories: list[dict[str, Any]] = field(default_factory=list)
    missing_files: list[str] = field(default_factory=list)
    raw: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable dictionary representation."""
        return asdict(self)


def _resolve_parity_script(repo_root: Path, script_path: Path | None) -> Path | None:
    if script_path is not None:
        candidate = Path(script_path)
        return candidate if candidate.is_file() else None
    repo_script = repo_root / "scripts" / "check_release_parity.py"
    if repo_script.is_file():
        return repo_script
    plugin_root = Path(__file__).resolve().parents[2]
    fallback = plugin_root / "scripts" / "check_release_parity.py"
    if fallback.is_file():
        return fallback
    return None


def run_parity_check(
    repo_root: Path,
    *,
    expected_version: str | None = None,
    script_path: Path | None = None,
) -> ParityResult:
    """Invoke `check_release_parity.py --repo-root <repo_root> --json` (read-only)."""
    root = Path(repo_root).resolve()
    script = _resolve_parity_script(root, script_path)
    if script is None:
        return ParityResult(
            ok=False,
            exit_code=1,
            status="missing_script",
            expected_version=expected_version or "",
            raw={"error": "check_release_parity.py not found"},
        )

    cmd = [
        sys.executable,
        "-B",
        str(script),
        "--repo-root",
        str(root),
        "--json",
    ]
    if expected_version:
        cmd.extend(["--expected-version", expected_version.lstrip("v")])

    try:
        proc = subprocess.run(
            cmd,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return ParityResult(
            ok=False,
            exit_code=1,
            status="subprocess_error",
            expected_version=expected_version or "",
            raw={"error": f"{type(exc).__name__}: {exc}"},
        )

    parsed: dict[str, Any] = {}
    json_valid = False
    try:
        loaded = json.loads(proc.stdout)
        if isinstance(loaded, dict):
            parsed = loaded
            json_valid = True
        else:
            parsed = {"stdout": proc.stdout, "stderr": proc.stderr, "error": "expected JSON object"}
    except json.JSONDecodeError:
        parsed = {"stdout": proc.stdout, "stderr": proc.stderr, "error": "invalid JSON output"}

    mismatches = parsed.get("mismatches")
    advisories = parsed.get("advisories")
    missing_files = parsed.get("missing_files")
    ok = proc.returncode == 0 and json_valid
    status = str(
        parsed.get("status")
        or ("ok" if ok else ("invalid_json" if not json_valid and proc.returncode == 0 else "failed"))
    )
    return ParityResult(
        ok=ok,
        exit_code=proc.returncode,
        status=status,
        expected_version=str(parsed.get("expected_version") or (expected_version or "")),
        mismatches=mismatches if isinstance(mismatches, list) else [],
        advisories=advisories if isinstance(advisories, list) else [],
        missing_files=missing_files if isinstance(missing_files, list) else [],
        raw=parsed,
    )
