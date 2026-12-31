# cli-only-intentional: reason=p0-zero-flash-touched-legacy expiry=2027-06-30
"""Fail-closed clean-room acceptance gate for the release train."""

from __future__ import annotations

import json
import subprocess
import sys
import tempfile
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_PASSING_STATUS_VALUES = frozenset({"pass", "passed", "ok"})
_BOOL_PASS_KEYS = ("ok", "passed", "overall_pass", "gate_passed")


@dataclass
class CleanRoomGateResult:
    """Structured result from invoking ``scripts/clean_room_acceptance.py``."""

    ok: bool
    reason: str
    returncode: int
    receipt_path: str | None
    receipt: dict[str, Any]
    stdout: str
    stderr: str
    command: list[str]

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "reason": self.reason,
            "returncode": self.returncode,
            "receipt_path": self.receipt_path,
            "receipt": self.receipt,
            "stdout": self.stdout,
            "stderr": self.stderr,
            "command": list(self.command),
        }


def _extract_flag_value(args: Sequence[str], flag: str) -> str | None:
    """Return the value passed to ``flag`` in ``args``, if present."""
    for idx, token in enumerate(args):
        if token == flag and idx + 1 < len(args):
            return str(args[idx + 1])
        if token.startswith(f"{flag}="):
            return token.split("=", 1)[1]
    return None


def _has_flag(args: Sequence[str], flag: str) -> bool:
    return any(tok == flag or tok.startswith(f"{flag}=") for tok in args)


def _invoke_runner(
    runner: Callable[..., Any],
    command: list[str],
    *,
    cwd: Path,
    timeout: int,
) -> Any:
    try:
        return runner(command, cwd=cwd, timeout=timeout)
    except TypeError:
        return runner(command)


def _read_receipt(receipt_path: Path | None) -> tuple[dict[str, Any], str | None]:
    """Read and validate a JSON object receipt from ``receipt_path``."""
    if receipt_path is None:
        return {}, "clean_room_missing_receipt"
    if not receipt_path.is_file():
        return {}, "clean_room_missing_receipt"
    try:
        raw = receipt_path.read_text(encoding="utf-8")
        parsed = json.loads(raw)
    except (OSError, json.JSONDecodeError, ValueError):
        return {}, "clean_room_invalid_receipt"
    if not isinstance(parsed, dict):
        return {}, "clean_room_invalid_receipt"
    return parsed, None


def _receipt_passed(receipt: dict[str, Any]) -> bool:
    for key in _BOOL_PASS_KEYS:
        if key in receipt and receipt[key] is not True:
            return False
    return (
        "status" not in receipt
        or str(receipt["status"]).strip().lower() in _PASSING_STATUS_VALUES
    )


def run_clean_room_gate(
    repo_root: Path,
    *,
    script_path: Path | None = None,
    runner: Callable[..., Any] | None = None,
    timeout_seconds: int = 300,
    extra_args: Sequence[str] | None = None,
    output_dir: Path | None = None,
) -> CleanRoomGateResult:
    """Run ``scripts/clean_room_acceptance.py`` and fail closed on any error."""
    root = Path(repo_root).resolve()
    resolved_script = (
        Path(script_path).resolve()
        if script_path is not None
        else root / "scripts" / "clean_room_acceptance.py"
    )
    if not resolved_script.is_file():
        return CleanRoomGateResult(
            ok=False,
            reason="missing_clean_room_script",
            returncode=127,
            receipt_path=None,
            receipt={},
            stdout="",
            stderr=f"Clean-room script not found: {resolved_script}",
            command=[],
        )

    extra = list(extra_args or ())
    temp_dir_ctx: tempfile.TemporaryDirectory[str] | None = None
    explicit_out = _extract_flag_value(extra, "--out")

    try:
        if explicit_out is not None:
            receipt_path = Path(explicit_out)
        elif output_dir is not None:
            out_dir = Path(output_dir)
            out_dir.mkdir(parents=True, exist_ok=True)
            receipt_path = out_dir / "clean_room_acceptance_receipt.json"
        else:
            temp_dir_ctx = tempfile.TemporaryDirectory(prefix="fractalpus_clean_room_gate_")
            receipt_path = Path(temp_dir_ctx.name) / "clean_room_acceptance_receipt.json"

        command: list[str] = [sys.executable, str(resolved_script)]
        if not (_has_flag(extra, "--source-dir") or _has_flag(extra, "--wheel")):
            command.extend(["--source-dir", str(root)])
        if not _has_flag(extra, "--out"):
            command.extend(["--out", str(receipt_path)])
        command.extend(extra)

        try:
            if runner is not None:
                proc = _invoke_runner(runner, command, cwd=root, timeout=timeout_seconds)
            else:
                proc = subprocess.run(
                    command,
                    cwd=str(root),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=timeout_seconds,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
        except subprocess.TimeoutExpired as exc:
            stdout = exc.stdout if isinstance(exc.stdout, str) else ""
            stderr = exc.stderr if isinstance(exc.stderr, str) else str(exc)
            return CleanRoomGateResult(
                ok=False,
                reason="clean_room_timeout",
                returncode=-1,
                receipt_path=str(receipt_path),
                receipt={},
                stdout=stdout,
                stderr=stderr,
                command=command,
            )
        except Exception as exc:  # noqa: BLE001 - fail closed on runner errors
            return CleanRoomGateResult(
                ok=False,
                reason="clean_room_runner_exception",
                returncode=-1,
                receipt_path=str(receipt_path),
                receipt={},
                stdout="",
                stderr=str(exc),
                command=command,
            )

        returncode = int(getattr(proc, "returncode", -1))
        stdout = str(getattr(proc, "stdout", "") or "")
        stderr = str(getattr(proc, "stderr", "") or "")

        receipt, receipt_err = _read_receipt(receipt_path)

        if returncode != 0:
            return CleanRoomGateResult(
                ok=False,
                reason="clean_room_nonzero_exit",
                returncode=returncode,
                receipt_path=str(receipt_path),
                receipt=receipt,
                stdout=stdout,
                stderr=stderr,
                command=command,
            )

        if receipt_err is not None:
            return CleanRoomGateResult(
                ok=False,
                reason=receipt_err,
                returncode=returncode,
                receipt_path=str(receipt_path),
                receipt={},
                stdout=stdout,
                stderr=stderr,
                command=command,
            )

        if not _receipt_passed(receipt):
            return CleanRoomGateResult(
                ok=False,
                reason="clean_room_receipt_failed",
                returncode=returncode,
                receipt_path=str(receipt_path),
                receipt=receipt,
                stdout=stdout,
                stderr=stderr,
                command=command,
            )

        return CleanRoomGateResult(
            ok=True,
            reason="passed",
            returncode=returncode,
            receipt_path=str(receipt_path),
            receipt=receipt,
            stdout=stdout,
            stderr=stderr,
            command=command,
        )
    finally:
        if temp_dir_ctx is not None:
            temp_dir_ctx.cleanup()
