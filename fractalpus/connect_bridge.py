from __future__ import annotations

import json
import os
import shutil
import subprocess
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.scale_ops.provider_backoff import ProviderBackoffManager

SUPPORTED_HARNESSES: tuple[str, ...] = (
    "antigravity",
    "codex",
    "claude-code",
    "cursor",
    "windsurf",
    "gemini-cli",
)


@dataclass(frozen=True)
class HarnessDetection:
    """Detection result for a single CLI harness."""

    harness: str
    binary: str
    available: bool
    executable_path: str | None
    env_hints: dict[str, bool]
    notes: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "harness": self.harness,
            "binary": self.binary,
            "available": self.available,
            "executable_path": self.executable_path,
            "env_hints": dict(self.env_hints),
            "notes": self.notes,
        }


class HarnessAdapter(ABC):
    """Base adapter for dispatching prompts to an external CLI harness."""

    name: str
    binary_candidates: tuple[str, ...]
    env_hint_keys: tuple[str, ...]

    def detect(
        self,
        *,
        which_fn: Callable[[str], str | None] | None = None,
        env: Mapping[str, str] | None = None,
    ) -> HarnessDetection:
        resolved_which = which_fn or shutil.which
        resolved_env: Mapping[str, str] = os.environ if env is None else env

        executable_path: str | None = None
        selected_binary = self.binary_candidates[0]
        for candidate in self.binary_candidates:
            found = resolved_which(candidate)
            if found:
                executable_path = found
                selected_binary = candidate
                break

        env_hints = {key: bool(resolved_env.get(key)) for key in self.env_hint_keys}
        available = executable_path is not None
        notes = "" if available else f"Binary not found on PATH: {', '.join(self.binary_candidates)}"

        return HarnessDetection(
            harness=self.name,
            binary=selected_binary,
            available=available,
            executable_path=executable_path,
            env_hints=env_hints,
            notes=notes,
        )

    @abstractmethod
    def build_command(
        self,
        task_prompt: str,
        *,
        slot: str | None = None,
        epic: str | int | None = None,
        issue: str | int | None = None,
        output_dir: Path | None = None,
        executable_path: str | None = None,
    ) -> list[str]:
        """Build a non-interactive CLI invocation for this harness."""


class AntigravityAdapter(HarnessAdapter):
    name = "antigravity"
    binary_candidates = ("antigravity", "agy", "fractalpus")
    env_hint_keys = ("ANTIGRAVITY_CLI", "GEMINI_API_KEY")

    def build_command(
        self,
        task_prompt: str,
        *,
        slot: str | None = None,
        epic: str | int | None = None,
        issue: str | int | None = None,
        output_dir: Path | None = None,
        executable_path: str | None = None,
    ) -> list[str]:
        exe = executable_path or self.binary_candidates[0]
        cmd = [exe, "bus", "launch-one", "--prompt", task_prompt]
        if slot is not None:
            cmd.extend(["--slot", str(slot)])
        if epic is not None:
            cmd.extend(["--epic", str(epic)])
        if issue is not None:
            cmd.extend(["--issue", str(issue)])
        return cmd


class CodexAdapter(HarnessAdapter):
    name = "codex"
    binary_candidates = ("codex",)
    env_hint_keys = ("OPENAI_API_KEY", "CODEX_HOME")

    def build_command(
        self,
        task_prompt: str,
        *,
        slot: str | None = None,
        epic: str | int | None = None,
        issue: str | int | None = None,
        output_dir: Path | None = None,
        executable_path: str | None = None,
    ) -> list[str]:
        exe = executable_path or self.binary_candidates[0]
        return [exe, "exec", "--full-auto", task_prompt]


class ClaudeCodeAdapter(HarnessAdapter):
    name = "claude-code"
    binary_candidates = ("claude", "claude-code")
    env_hint_keys = ("ANTHROPIC_API_KEY", "CLAUDE_CODE_USE_BEDROCK")

    def build_command(
        self,
        task_prompt: str,
        *,
        slot: str | None = None,
        epic: str | int | None = None,
        issue: str | int | None = None,
        output_dir: Path | None = None,
        executable_path: str | None = None,
    ) -> list[str]:
        exe = executable_path or self.binary_candidates[0]
        return [exe, "-p", task_prompt, "--output-format", "text"]


class CursorAdapter(HarnessAdapter):
    name = "cursor"
    binary_candidates = ("cursor", "cursor-agent")
    env_hint_keys = ("CURSOR_API_KEY",)

    def build_command(
        self,
        task_prompt: str,
        *,
        slot: str | None = None,
        epic: str | int | None = None,
        issue: str | int | None = None,
        output_dir: Path | None = None,
        executable_path: str | None = None,
    ) -> list[str]:
        exe = executable_path or self.binary_candidates[0]
        return [exe, "--print", task_prompt]


class WindsurfAdapter(HarnessAdapter):
    name = "windsurf"
    binary_candidates = ("windsurf",)
    env_hint_keys = ("WINDSURF_API_KEY",)

    def build_command(
        self,
        task_prompt: str,
        *,
        slot: str | None = None,
        epic: str | int | None = None,
        issue: str | int | None = None,
        output_dir: Path | None = None,
        executable_path: str | None = None,
    ) -> list[str]:
        exe = executable_path or self.binary_candidates[0]
        return [exe, "--print", task_prompt]


class GeminiCliAdapter(HarnessAdapter):
    name = "gemini-cli"
    binary_candidates = ("gemini", "gemini-cli")
    env_hint_keys = ("GEMINI_API_KEY", "GOOGLE_API_KEY")

    def build_command(
        self,
        task_prompt: str,
        *,
        slot: str | None = None,
        epic: str | int | None = None,
        issue: str | int | None = None,
        output_dir: Path | None = None,
        executable_path: str | None = None,
    ) -> list[str]:
        exe = executable_path or self.binary_candidates[0]
        return [exe, "-p", task_prompt]


_ADAPTERS: dict[str, HarnessAdapter] = {
    "antigravity": AntigravityAdapter(),
    "codex": CodexAdapter(),
    "claude-code": ClaudeCodeAdapter(),
    "cursor": CursorAdapter(),
    "windsurf": WindsurfAdapter(),
    "gemini-cli": GeminiCliAdapter(),
}


def get_adapter(harness: str) -> HarnessAdapter:
    """Return the adapter for ``harness`` (case-insensitive, whitespace-trimmed)."""
    key = harness.strip().lower()
    adapter = _ADAPTERS.get(key)
    if adapter is None:
        supported = ", ".join(SUPPORTED_HARNESSES)
        raise ValueError(f"Unknown harness {harness!r}. Supported harnesses: {supported}")
    return adapter


def detect_harnesses(
    *,
    which_fn: Callable[[str], str | None] | None = None,
    env: Mapping[str, str] | None = None,
) -> list[HarnessDetection]:
    """Detect all supported harnesses in ``SUPPORTED_HARNESSES`` order."""
    return [
        _ADAPTERS[name].detect(which_fn=which_fn, env=env)
        for name in SUPPORTED_HARNESSES
    ]


def get_bridge_status(
    *,
    output_dir: str | Path | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    env: Mapping[str, str] | None = None,
) -> dict[str, Any]:
    """Return harness detection summary and optional ``DONE.json`` receipt status."""
    detections = detect_harnesses(which_fn=which_fn, env=env)
    available_harnesses = [item.harness for item in detections if item.available]

    out_path = Path(output_dir) if output_dir is not None else None
    receipt_exists = False
    receipt: dict[str, Any] | None = None
    receipt_error: str | None = None

    if out_path is not None:
        receipt_path = out_path / "DONE.json"
        if receipt_path.is_file():
            receipt_exists = True
            try:
                parsed = json.loads(receipt_path.read_text(encoding="utf-8"))
                if isinstance(parsed, dict):
                    receipt = parsed
                else:
                    receipt_error = "DONE.json root value is not a JSON object"
            except (OSError, json.JSONDecodeError) as exc:
                receipt_error = str(exc)

    status: dict[str, Any] = {
        "schema_version": "1.0",
        "supported_harnesses": list(SUPPORTED_HARNESSES),
        "detected_harnesses": [item.to_dict() for item in detections],
        "available_harnesses": available_harnesses,
        "available_count": len(available_harnesses),
        "output_dir": str(out_path) if out_path is not None else None,
        "receipt_exists": receipt_exists,
        "receipt": receipt,
    }
    if receipt_error is not None:
        status["receipt_error"] = receipt_error
    return status


def bridge_dispatch(
    harness: str,
    task_prompt: str,
    *,
    output_dir: str | Path,
    slot: str | None = None,
    epic: str | int | None = None,
    issue: str | int | None = None,
    dry_run: bool = False,
    runner_fn: Callable[..., Any] | None = None,
    which_fn: Callable[[str], str | None] | None = None,
    env: Mapping[str, str] | None = None,
    backoff_manager: ProviderBackoffManager | None = None,
) -> dict[str, Any]:
    """Dispatch a prompt through the selected harness adapter and write ``DONE.json``."""
    if not isinstance(task_prompt, str) or not task_prompt.strip():
        raise ValueError("task_prompt must be a non-empty string")

    adapter = get_adapter(harness)
    detection = adapter.detect(which_fn=which_fn, env=env)
    out_path = Path(output_dir)
    cmd = adapter.build_command(
        task_prompt,
        slot=slot,
        epic=epic,
        issue=issue,
        output_dir=out_path,
        executable_path=detection.executable_path,
    )

    if dry_run:
        status = "dry_run"
        exit_code = 0
        stdout = ""
        stderr = ""
    else:
        runner = runner_fn or subprocess.run
        try:
            if backoff_manager is not None:
                result, _backoff_receipt = backoff_manager.execute_with_backoff(
                    adapter.name,
                    lambda: runner(cmd, capture_output=True, text=True, check=False),
                )
            else:
                result = runner(cmd, capture_output=True, text=True, check=False)
            if isinstance(result, dict):
                exit_code = int(result.get("returncode", result.get("exit_code", 0)))
                stdout = str(result.get("stdout", "") or "")
                stderr = str(result.get("stderr", "") or "")
            else:
                exit_code = int(getattr(result, "returncode", 0))
                stdout = str(getattr(result, "stdout", "") or "")
                stderr = str(getattr(result, "stderr", "") or "")
            status = "completed" if exit_code == 0 else "failed"
        except FileNotFoundError as exc:
            status = "failed"
            exit_code = 127
            stdout = ""
            stderr = str(exc)
        except Exception as exc:  # noqa: BLE001
            status = "failed"
            exit_code = 1
            stdout = ""
            stderr = str(exc)

    out_path.mkdir(parents=True, exist_ok=True)
    receipt_path = out_path / "DONE.json"
    timestamp_utc = datetime.now(timezone.utc).isoformat()

    receipt: dict[str, Any] = {
        "schema_version": "1.0",
        "harness": adapter.name,
        "slot": slot,
        "epic": epic,
        "issue": issue,
        "status": status,
        "exit_code": exit_code,
        "command": cmd,
        "stdout": stdout,
        "stderr": stderr,
        "timestamp_utc": timestamp_utc,
        "dry_run": dry_run,
        "executable_path": detection.executable_path,
        "output_dir": str(out_path),
        "receipt_path": str(receipt_path),
    }
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")
    return receipt


__all__ = [
    "SUPPORTED_HARNESSES",
    "AntigravityAdapter",
    "ClaudeCodeAdapter",
    "CodexAdapter",
    "CursorAdapter",
    "GeminiCliAdapter",
    "HarnessAdapter",
    "HarnessDetection",
    "WindsurfAdapter",
    "bridge_dispatch",
    "detect_harnesses",
    "get_adapter",
    "get_bridge_status",
]
