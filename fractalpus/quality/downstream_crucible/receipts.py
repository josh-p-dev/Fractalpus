"""Receipt schema, host-leak scanning, and path redaction for the downstream transfer crucible."""

from __future__ import annotations

import json
import os
import re
from collections.abc import Sequence
from dataclasses import asdict, dataclass, field
from pathlib import Path
from typing import Any

SCHEMA_VERSION: str = "1.0"

FORBIDDEN_HOST_TOKENS: tuple[str, ...] = (
    "D:\\Fractalpus",
    "D:/Fractalpus",
    "scripts/org_bus.py",
    "borax_stub_audit.py",
    "anti_theater_guard.py",
)

_HOME_PATH_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z]:\\Users\\[^\\/\s\"'<>|]+"),
    re.compile(r"[A-Za-z]:/Users/[^\\/\s\"'<>|]+"),
    re.compile(r"/Users/[^\\/\s\"'<>|]+"),
    re.compile(r"/home/[^\\/\s\"'<>|]+"),
)


@dataclass
class StageResult:
    stage: str
    ok: bool
    exit_code: int
    duration_ms: float
    detail: str
    leaks: list[str] = field(default_factory=list)
    evidence: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class StackCrucibleResult:
    stack: str
    ok: bool
    stages: list[StageResult] = field(default_factory=list)
    leaks: list[str] = field(default_factory=list)
    starter_label: str = ""
    kept_temp_dir: str | None = None
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "stack": self.stack,
            "ok": self.ok,
            "stages": [stage.to_dict() for stage in self.stages],
            "leaks": list(self.leaks),
            "starter_label": self.starter_label,
            "kept_temp_dir": self.kept_temp_dir,
            "error": self.error,
        }


@dataclass
class DownstreamTransferCrucibleReceiptV1:
    schema_version: str = SCHEMA_VERSION
    ok: bool = False
    generated_at: str = ""
    stacks: list[str] = field(default_factory=list)
    results: list[StackCrucibleResult] = field(default_factory=list)
    total_duration_ms: float = 0.0
    python_version: str = ""
    platform: str = ""
    leaks: list[str] = field(default_factory=list)
    summary: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "ok": self.ok,
            "generated_at": self.generated_at,
            "stacks": list(self.stacks),
            "results": [result.to_dict() for result in self.results],
            "total_duration_ms": self.total_duration_ms,
            "python_version": self.python_version,
            "platform": self.platform,
            "leaks": list(self.leaks),
            "summary": dict(self.summary),
        }

    def to_json(self, indent: int = 2) -> str:
        return json.dumps(self.to_dict(), indent=indent)

    def to_markdown(self) -> str:
        status = "PASS" if self.ok else "FAIL"
        lines: list[str] = [
            f"# Downstream Transfer Crucible Receipt (v{self.schema_version})",
            "",
            f"- **Status:** {status}",
            f"- **Generated At:** {self.generated_at}",
            f"- **Total Duration (ms):** {self.total_duration_ms:.2f}",
            f"- **Python:** {self.python_version}",
            f"- **Platform:** {self.platform}",
            f"- **Stacks:** {', '.join(self.stacks) if self.stacks else 'none'}",
            f"- **Top-Level Leaks:** {len(self.leaks)}",
        ]
        if self.leaks:
            lines.append("")
            lines.append("## Host Leaks")
            for leak in self.leaks:
                lines.append(f"- `{leak}`")

        lines.append("")
        lines.append("## Stack Results")
        for result in self.results:
            stack_status = "PASS" if result.ok else "FAIL"
            label = f" ({result.starter_label})" if result.starter_label else ""
            lines.append(f"### {result.stack}{label} — {stack_status}")
            if result.error:
                lines.append(f"- **Error:** {result.error}")
            if result.kept_temp_dir:
                lines.append(f"- **Kept Temp Dir:** `{result.kept_temp_dir}`")
            if result.leaks:
                lines.append(f"- **Leaks:** {len(result.leaks)}")
                for leak in result.leaks:
                    lines.append(f"  - `{leak}`")
            if result.stages:
                lines.append("")
                lines.append("| Stage | Status | Exit | Duration (ms) | Detail |")
                lines.append("| --- | --- | ---: | ---: | --- |")
                for stage in result.stages:
                    stage_status = "PASS" if stage.ok else "FAIL"
                    safe_detail = stage.detail.replace("|", "\\|").replace("\n", " ")
                    lines.append(
                        f"| {stage.stage} | {stage_status} | {stage.exit_code} | "
                        f"{stage.duration_ms:.2f} | {safe_detail} |"
                    )
            lines.append("")
        return "\n".join(lines).rstrip() + "\n"


def _expand_path_variants(raw: str | Path) -> list[str]:
    text = str(raw).strip()
    if not text:
        return []
    variants = [text]
    fwd = text.replace("\\", "/")
    if fwd != text:
        variants.append(fwd)
    bwd = text.replace("/", "\\")
    if bwd != text and bwd not in variants:
        variants.append(bwd)
    return variants


def scan_for_host_leaks(
    text: str,
    *,
    allow_paths: Sequence[str | Path] = (),
) -> list[str]:
    findings: set[str] = set()

    # Forbidden host tokens are NEVER allowlisted.
    lowered = text.lower()
    for token in FORBIDDEN_HOST_TOKENS:
        if token.lower() in lowered:
            findings.add(token)

    # Strip explicitly allowlisted path variants before scanning for personal home paths.
    scrubbed = text
    variants: list[str] = []
    for raw in allow_paths:
        variants.extend(_expand_path_variants(raw))
    for variant in sorted(set(variants), key=len, reverse=True):
        escaped = re.escape(variant)
        scrubbed = re.sub(
            rf"{escaped}(?=$|[\\/\s\"'<>|:,;)])",
            "",
            scrubbed,
        )

    for pattern in _HOME_PATH_PATTERNS:
        for match in pattern.finditer(scrubbed):
            findings.add(match.group(0))

    return sorted(findings)


def scan_directory_for_host_leaks(
    root: Path,
    *,
    allow_paths: Sequence[str | Path] = (),
    max_file_bytes: int = 512_000,
) -> list[str]:
    findings: set[str] = set()
    root_path = Path(root)

    for dirpath, dirnames, filenames in os.walk(root_path):
        dirnames[:] = [d for d in dirnames if d not in (".git", "__pycache__")]
        for filename in filenames:
            file_path = Path(dirpath) / filename
            rel = file_path.relative_to(root_path).as_posix()

            for token in scan_for_host_leaks(rel, allow_paths=allow_paths):
                findings.add(f"{rel}: {token}")

            try:
                with file_path.open("rb") as fh:
                    raw = fh.read(max_file_bytes)
            except OSError:
                continue

            if b"\x00" in raw:
                continue

            text = raw.decode("utf-8", errors="replace")
            for token in scan_for_host_leaks(text, allow_paths=allow_paths):
                findings.add(f"{rel}: {token}")

    return sorted(findings)


def redact_host_paths(
    value: Any,
    *,
    replacements: Sequence[tuple[str, str]] = (),
) -> Any:
    if isinstance(value, dict):
        return {
            k: redact_host_paths(v, replacements=replacements)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [redact_host_paths(item, replacements=replacements) for item in value]
    if isinstance(value, tuple):
        return tuple(
            redact_host_paths(item, replacements=replacements) for item in value
        )
    if isinstance(value, str):
        expanded: list[tuple[str, str]] = []
        for src, dst in replacements:
            for variant in _expand_path_variants(src):
                expanded.append((variant, dst))
        expanded.sort(key=lambda pair: len(pair[0]), reverse=True)

        result = value
        for src, dst in expanded:
            if src:
                result = result.replace(src, dst)

        for pattern in _HOME_PATH_PATTERNS:
            result = pattern.sub("<HOST_HOME>", result)
        return result
    return value
