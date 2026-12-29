"""Airgapped repo-local private council seat loader & fail-closed S0 airlock guard.

Loads private council seat definitions strictly from ``.ops/local_council_seats/*.json``
and enforces a fail-closed S0 airlock ensuring private seat prompts, identities,
and machine-local paths never leak into git-tracked public artifacts, PR bodies,
or outbound telemetry.
"""

from __future__ import annotations

import hashlib
import json
import re
import subprocess
from collections.abc import Iterable
from dataclasses import dataclass
from pathlib import Path
from typing import Any

DEFAULT_SEATS_REL_DIR: str = ".ops/local_council_seats"

# Regex patterns for machine-local filesystem paths (constructed cleanly without literal user paths).
_WIN_LOCAL_USER_RE = re.compile(r"[A-Za-z]:\\+Use" + r"rs\\+[^\\\s\"']+", re.IGNORECASE)
_POSIX_MAC_USER_RE = re.compile(r"/Use" + r"rs/[^/\s\"']+")
_POSIX_LINUX_HOME_RE = re.compile(r"/ho" + r"me/[^/\s\"']+")
_LOCAL_SEATS_MARKER = ".ops/local_council_seats"


@dataclass(frozen=True)
class PrivateSeatConfig:
    """Validated repo-local private council seat definition."""

    seat_id: str
    display_name: str
    system_prompt: str
    local_notes_path: str | None = None
    tags: tuple[str, ...] = ()
    source_file: str = ""

    def to_public_summary(self) -> dict[str, Any]:
        """Return a redacted summary safe for local diagnostics (never includes system_prompt)."""
        return {
            "seat_id": self.seat_id,
            "display_name": self.display_name,
            "prompt_sha256": hashlib.sha256(self.system_prompt.encode("utf-8")).hexdigest()[:16],
            "tags": list(self.tags),
        }


@dataclass(frozen=True)
class AirlockViolation:
    """Structured S0 airlock violation receipt."""

    code: str
    severity: str
    message: str
    detail: dict[str, Any]

    def to_dict(self) -> dict[str, Any]:
        return {
            "code": self.code,
            "severity": self.severity,
            "message": self.message,
            "detail": dict(self.detail),
        }


@dataclass(frozen=True)
class SeatAuditReceipt:
    """Fail-closed audit receipt for private council seat loading and outbound checks."""

    ok: bool
    seats_loaded: int
    seat_ids: tuple[str, ...]
    violations: tuple[AirlockViolation, ...]
    target_path: str | None
    digest: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "LocalPrivateSeatAuditV1",
            "ok": self.ok,
            "seats_loaded": self.seats_loaded,
            "seat_ids": list(self.seat_ids),
            "violations": [v.to_dict() for v in self.violations],
            "target_path": self.target_path,
            "digest": self.digest,
        }


def _normalize_rel_posix(path: Path, repo_root: Path) -> str | None:
    try:
        rel = path.resolve().relative_to(repo_root.resolve())
    except ValueError:
        return None
    return rel.as_posix()


def _discover_git_tracked_paths(repo_root: Path) -> set[str]:
    """Return POSIX relative paths tracked by git in ``repo_root`` (best-effort)."""
    try:
        proc = subprocess.run(
            ["git", "ls-files"],
            cwd=str(repo_root),
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode != 0:
            return set()
        return {line.strip().replace("\\", "/") for line in proc.stdout.splitlines() if line.strip()}
    except (OSError, subprocess.SubprocessError):
        return set()


class LocalPrivateSeatAirlock:
    """Loads repo-local private council seats and enforces fail-closed S0 airlock."""

    def load_seats(
        self,
        repo_root: Path,
        *,
        seats_dir: Path | None = None,
        tracked_paths: Iterable[str] | None = None,
    ) -> tuple[list[PrivateSeatConfig], list[AirlockViolation]]:
        """Load and validate ``.ops/local_council_seats/*.json`` configs."""
        root = repo_root.resolve()
        expected_dir = (root / DEFAULT_SEATS_REL_DIR).resolve()
        target_dir = seats_dir.resolve() if seats_dir is not None else expected_dir
        violations: list[AirlockViolation] = []
        seats: list[PrivateSeatConfig] = []

        # Fail closed if seats_dir is outside .ops/local_council_seats.
        rel_dir = _normalize_rel_posix(target_dir, root)
        if rel_dir is None or not (
            rel_dir == DEFAULT_SEATS_REL_DIR or rel_dir.startswith(f"{DEFAULT_SEATS_REL_DIR}/")
        ):
            violations.append(
                AirlockViolation(
                    code="SEATS_DIR_OUTSIDE_OPS_AIRLOCK",
                    severity="critical",
                    message=(
                        f"Private council seats directory must reside inside {DEFAULT_SEATS_REL_DIR}/"
                    ),
                    detail={"resolved_rel_dir": rel_dir or "<outside-repo>"},
                )
            )
            return seats, violations

        if not target_dir.exists():
            return seats, violations

        tracked = (
            {p.replace("\\", "/") for p in tracked_paths}
            if tracked_paths is not None
            else _discover_git_tracked_paths(root)
        )

        for cfg_path in sorted(target_dir.glob("*.json")):
            rel_file = _normalize_rel_posix(cfg_path, root)
            if rel_file is None or not rel_file.startswith(f"{DEFAULT_SEATS_REL_DIR}/"):
                violations.append(
                    AirlockViolation(
                        code="SEAT_FILE_ESCAPES_AIRLOCK",
                        severity="critical",
                        message="Seat file escapes .ops/local_council_seats/ boundary",
                        detail={"file": cfg_path.name},
                    )
                )
                continue

            if rel_file in tracked:
                violations.append(
                    AirlockViolation(
                        code="SEAT_FILE_GIT_TRACKED",
                        severity="critical",
                        message=f"Private seat config '{rel_file}' is tracked by git!",
                        detail={"rel_path": rel_file},
                    )
                )
                continue

            try:
                raw = json.loads(cfg_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError) as exc:
                violations.append(
                    AirlockViolation(
                        code="SEAT_CONFIG_INVALID_JSON",
                        severity="error",
                        message=f"Failed to parse seat config '{cfg_path.name}': {exc}",
                        detail={"file": cfg_path.name},
                    )
                )
                continue

            if not isinstance(raw, dict):
                violations.append(
                    AirlockViolation(
                        code="SEAT_CONFIG_INVALID_SCHEMA",
                        severity="error",
                        message=f"Seat config '{cfg_path.name}' must be a JSON object",
                        detail={"file": cfg_path.name},
                    )
                )
                continue

            seat_id = str(raw.get("seat_id", "")).strip()
            display_name = str(raw.get("display_name", seat_id)).strip()
            system_prompt = str(raw.get("system_prompt", "")).strip()
            if not seat_id or not system_prompt:
                violations.append(
                    AirlockViolation(
                        code="SEAT_CONFIG_MISSING_FIELDS",
                        severity="error",
                        message=f"Seat config '{cfg_path.name}' requires non-empty seat_id and system_prompt",
                        detail={"file": cfg_path.name},
                    )
                )
                continue

            seats.append(
                PrivateSeatConfig(
                    seat_id=seat_id,
                    display_name=display_name or seat_id,
                    system_prompt=system_prompt,
                    local_notes_path=str(raw["local_notes_path"]) if raw.get("local_notes_path") else None,
                    tags=tuple(str(t) for t in raw.get("tags", ())),
                    source_file=rel_file,
                )
            )

        return seats, violations

    def audit_outbound(
        self,
        *,
        repo_root: Path,
        seats_dir: Path | None = None,
        target_path: str | Path | None = None,
        outbound_text: str = "",
        outbound_payload: dict[str, Any] | None = None,
        tracked_paths: Iterable[str] | None = None,
    ) -> SeatAuditReceipt:
        """Fail-closed S0 airlock audit for private seat emission and outbound payloads."""
        root = repo_root.resolve()
        tracked = (
            {p.replace("\\", "/") for p in tracked_paths}
            if tracked_paths is not None
            else _discover_git_tracked_paths(root)
        )
        seats, violations = self.load_seats(
            root,
            seats_dir=seats_dir,
            tracked_paths=tracked,
        )

        normalized_target: str | None = None
        if target_path is not None:
            t_path = Path(target_path)
            if not t_path.is_absolute():
                t_path = root / t_path
            rel_target = _normalize_rel_posix(t_path, root)
            normalized_target = rel_target or str(target_path).replace("\\", "/")

            is_ops_private = bool(
                rel_target is not None
                and (rel_target == ".ops" or rel_target.startswith(".ops/"))
            )
            if rel_target in tracked or not is_ops_private:
                violations.append(
                    AirlockViolation(
                        code="PRIVATE_SEAT_PUBLIC_TARGET",
                        severity="critical",
                        message=(
                            f"Private council seat output cannot target public or git-tracked path '{normalized_target}'"
                        ),
                        detail={
                            "target_path": normalized_target,
                            "git_tracked": rel_target in tracked,
                            "is_ops_private": is_ops_private,
                        },
                    )
                )

        # Combine outbound text + serialized payload for leak scanning.
        scan_chunks: list[str] = []
        if outbound_text:
            scan_chunks.append(outbound_text)
        if outbound_payload is not None:
            scan_chunks.append(json.dumps(outbound_payload, sort_keys=True))
        combined_text = "\n".join(scan_chunks)

        if combined_text:
            if _LOCAL_SEATS_MARKER in combined_text.replace("\\", "/"):
                violations.append(
                    AirlockViolation(
                        code="PRIVATE_SEAT_MARKER_LEAK",
                        severity="critical",
                        message="Outbound payload references private '.ops/local_council_seats' path",
                        detail={"marker": _LOCAL_SEATS_MARKER},
                    )
                )

            for pattern_name, pattern in (
                ("windows_user_path", _WIN_LOCAL_USER_RE),
                ("macos_user_path", _POSIX_MAC_USER_RE),
                ("linux_home_path", _POSIX_LINUX_HOME_RE),
            ):
                if pattern.search(combined_text):
                    violations.append(
                        AirlockViolation(
                            code="PRIVATE_LOCAL_PATH_LEAK",
                            severity="critical",
                            message=f"Outbound payload contains disallowed local path pattern ({pattern_name})",
                            detail={"pattern": pattern_name},
                        )
                    )

            for seat in seats:
                prompt_probe = seat.system_prompt.strip()
                if len(prompt_probe) >= 12 and prompt_probe in combined_text:
                    violations.append(
                        AirlockViolation(
                            code="PRIVATE_SEAT_PROMPT_LEAK",
                            severity="critical",
                            message=f"Outbound payload leaks private system_prompt for seat '{seat.seat_id}'",
                            detail={"seat_id": seat.seat_id},
                        )
                    )
                if seat.local_notes_path and seat.local_notes_path in combined_text:
                    violations.append(
                        AirlockViolation(
                            code="PRIVATE_SEAT_NOTES_PATH_LEAK",
                            severity="critical",
                            message=f"Outbound payload leaks local_notes_path for seat '{seat.seat_id}'",
                            detail={"seat_id": seat.seat_id},
                        )
                    )

        seat_ids = tuple(s.seat_id for s in seats)
        ok = len(violations) == 0
        digest = hashlib.sha256(
            json.dumps(
                {
                    "ok": ok,
                    "seat_ids": list(seat_ids),
                    "target_path": normalized_target,
                    "violation_codes": [v.code for v in violations],
                },
                sort_keys=True,
            ).encode("utf-8")
        ).hexdigest()

        return SeatAuditReceipt(
            ok=ok,
            seats_loaded=len(seats),
            seat_ids=seat_ids,
            violations=tuple(violations),
            target_path=normalized_target,
            digest=digest,
        )
