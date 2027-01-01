"""Mission-contract scope drift auditor (S0 deterministic + optional S1 hosted Jev).

Compares changed-file paths (or unified diff headers) against the active
``.ops/MISSION.json`` scope contract while enforcing:
- Honest missing/inactive/superseded/malformed/scope-mismatch handling
  (never hallucinating drift when no active mission contract exists).
- Pure stdlib POSIX path normalization rejecting ``..`` traversal and
  absolute host paths.
- Bucket-A secret and local home-path scrubbing via
  :mod:`fractalpus.intent_archaeology.airgap`.
- Honest S1 degradation when hosted Jev is unconfigured (never faking regex as S1).
"""

from __future__ import annotations

import fnmatch
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.intent_archaeology.airgap import (
    scrub_payload_secrets_and_paths,
    scrub_secrets_and_paths,
)

MISSION_REL_PATH = Path(".ops") / "MISSION.json"

_DIFF_GIT_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)\s*$")
_DIFF_PLUS_RE = re.compile(r"^\+\+\+ b/(.+?)\s*$")
_DIFF_MINUS_RE = re.compile(r"^--- a/(.+?)\s*$")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:/")

# Canonical per-file classification labels
CLASS_IN_SCOPE = "in_scope"
CLASS_OUT_OF_SCOPE = "out_of_scope_drift"
CLASS_FORBIDDEN = "forbidden_scope_violation"
CLASS_UNGROUNDED = "ungrounded_no_active_mission"


@dataclass(frozen=True)
class MissionDriftReportV1:
    """Structured result of auditing changed paths against active ``MISSION.json``."""

    drift_detected: bool
    severity: str
    out_of_scope_files: tuple[str, ...] = field(default_factory=tuple)
    forbidden_hits: tuple[str, ...] = field(default_factory=tuple)
    in_scope_files: tuple[str, ...] = field(default_factory=tuple)
    rejected_paths: tuple[str, ...] = field(default_factory=tuple)
    classifications: dict[str, str] = field(default_factory=dict)
    mission_status: str = "missing"
    mission_id: str = ""
    summary: str = ""
    mode: str = "s0_deterministic"
    s1_semantic_result: dict[str, Any] | None = None

    def to_dict(self) -> dict[str, Any]:
        clean_summary, _ = scrub_secrets_and_paths(self.summary)
        clean_s1: dict[str, Any] | None = None
        if self.s1_semantic_result is not None:
            scrubbed, _ = scrub_payload_secrets_and_paths(self.s1_semantic_result)
            clean_s1 = scrubbed if isinstance(scrubbed, dict) else {"value": scrubbed}
        return {
            "schema_version": "MissionDriftReportV1",
            "drift_detected": self.drift_detected,
            "severity": self.severity,
            "out_of_scope_files": list(self.out_of_scope_files),
            "forbidden_hits": list(self.forbidden_hits),
            "in_scope_files": list(self.in_scope_files),
            "rejected_paths": list(self.rejected_paths),
            "classifications": dict(self.classifications),
            "mission_status": self.mission_status,
            "mission_id": self.mission_id,
            "summary": clean_summary,
            "mode": self.mode,
            "s1_semantic_result": clean_s1,
        }


def normalize_and_validate_path(raw_path: str) -> str | None:
    """Normalize a repo-relative path to POSIX form, rejecting escapes and host paths.

    Returns ``None`` if the path is empty, absolute (POSIX, UNC, or Windows drive),
    or contains any ``..`` traversal segment.
    """
    if not isinstance(raw_path, str):
        return None
    cleaned = raw_path.replace("\\", "/").strip()
    if not cleaned:
        return None
    # Strip surrounding quotes if present from git/diff output
    if len(cleaned) >= 2 and cleaned[0] == cleaned[-1] and cleaned[0] in ('"', "'"):
        cleaned = cleaned[1:-1].strip()
    if not cleaned or cleaned == "/dev/null":
        return None
    # Reject absolute POSIX/UNC and Windows drive-letter paths
    if cleaned.startswith("/") or _WIN_DRIVE_RE.match(cleaned):
        return None
    # Strip leading "./" segments
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    parts = [p for p in cleaned.split("/") if p and p != "."]
    if not parts or any(p == ".." for p in parts):
        return None
    return "/".join(parts)


def extract_paths_from_unified_diff(diff_text: str) -> list[str]:
    """Extract unique file paths from unified diff headers (``diff --git``, ``---``, ``+++``)."""
    if not isinstance(diff_text, str) or not diff_text:
        return []
    seen: list[str] = []
    seen_set: set[str] = set()

    def _add(candidate: str) -> None:
        val = candidate.strip()
        if not val or val == "/dev/null":
            return
        if val not in seen_set:
            seen_set.add(val)
            seen.append(val)

    for line in diff_text.splitlines():
        m_git = _DIFF_GIT_RE.match(line)
        if m_git:
            _add(m_git.group(2))
            continue
        m_plus = _DIFF_PLUS_RE.match(line)
        if m_plus:
            _add(m_plus.group(1))
            continue
        m_minus = _DIFF_MINUS_RE.match(line)
        if m_minus:
            _add(m_minus.group(1))
    return seen


def _glob_match(norm_path: str, raw_pattern: str) -> bool:
    """Match a normalized POSIX path against a glob or directory prefix pattern."""
    pat = raw_pattern.replace("\\", "/").strip()
    while pat.startswith("./"):
        pat = pat[2:]
    if not pat:
        return False
    # Directory prefix form: "src/foo/" matches anything under src/foo/
    if pat.endswith("/"):
        return norm_path.startswith(pat) or norm_path == pat.rstrip("/")
    # Direct fnmatch check
    if fnmatch.fnmatchcase(norm_path, pat):
        return True
    # Support "**/" matching zero or more directories in pure stdlib
    if "**/" in pat:
        collapsed = pat.replace("**/", "")
        if fnmatch.fnmatchcase(norm_path, collapsed):
            return True
        # Convert "**/" to regex "(.*/)?"
        regex_parts: list[str] = []
        i = 0
        while i < len(pat):
            if pat.startswith("**/", i):
                regex_parts.append("(?:.*/)?")
                i += 3
            elif pat.startswith("**", i):
                regex_parts.append(".*")
                i += 2
            elif pat[i] == "*":
                regex_parts.append("[^/]*")
                i += 1
            elif pat[i] == "?":
                regex_parts.append("[^/]")
                i += 1
            else:
                regex_parts.append(re.escape(pat[i]))
                i += 1
        return re.fullmatch("".join(regex_parts), norm_path) is not None
    # Exact directory match without trailing slash
    return "*" not in pat and "?" not in pat and norm_path.startswith(pat + "/")


def _extract_str_list(contract: Mapping[str, Any], *keys: str) -> list[str]:
    out: list[str] = []
    for key in keys:
        val = contract.get(key)
        if isinstance(val, Sequence) and not isinstance(val, (str, bytes, bytearray)):
            for item in val:
                s = str(item or "").strip()
                if s and s not in out:
                    out.append(s)
    return out


def load_active_mission_contract(
    repo_root: str | Path,
    *,
    scope_repo: str | None = None,
) -> tuple[str, dict[str, Any] | None, str]:
    """Load and validate ``.ops/MISSION.json`` with honest status reporting.

    Returns ``(mission_status, contract_dict_or_none, mission_id)``.
    """
    mission_path = Path(repo_root).resolve() / MISSION_REL_PATH
    if not mission_path.is_file():
        return "missing", None, ""
    try:
        raw = json.loads(mission_path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return "malformed", None, ""
    if not isinstance(raw, Mapping):
        return "malformed", None, ""

    mission_id = str(raw.get("mission_id") or raw.get("id") or "").strip()
    if raw.get("superseded_by") is not None:
        return "superseded", None, mission_id

    status = str(raw.get("status") or "").strip().lower()
    if status != "active":
        return "inactive", None, mission_id

    if scope_repo is not None:
        contract_repo = str(raw.get("scope_repo") or "").strip()
        if contract_repo and contract_repo.lower() != scope_repo.strip().lower():
            return "scope_mismatch", None, mission_id

    return "active", dict(raw), mission_id


def _run_optional_s1_check(
    *,
    mode: str,
    jev_client: Any,
    contract: Mapping[str, Any],
    out_of_scope_files: Sequence[str],
    forbidden_hits: Sequence[str],
) -> tuple[str, dict[str, Any] | None]:
    """Run optional S1 hosted-Jev semantic drift check; degrade honestly if unconfigured."""
    requested = str(mode or "s0_deterministic").strip().lower()
    if requested != "s1_hosted_jev":
        return "s0_deterministic", None

    if jev_client is None:
        return "s0_deterministic", {
            "ok": False,
            "status": "unconfigured_degraded_to_s0",
            "reason": "hosted_jev_client_not_configured",
        }

    try:
        if callable(jev_client):
            result = jev_client(
                mission_summary=str(contract.get("summary") or contract.get("goal") or ""),
                out_of_scope_files=list(out_of_scope_files),
                forbidden_hits=list(forbidden_hits),
            )
        elif hasattr(jev_client, "evaluate_scope_drift"):
            result = jev_client.evaluate_scope_drift(
                contract=dict(contract),
                out_of_scope_files=list(out_of_scope_files),
                forbidden_hits=list(forbidden_hits),
            )
        else:
            return "s0_deterministic", {
                "ok": False,
                "status": "unconfigured_degraded_to_s0",
                "reason": "hosted_jev_client_missing_interface",
            }
        scrubbed, _ = scrub_payload_secrets_and_paths(
            result if isinstance(result, Mapping) else {"raw_result": str(result)}
        )
        return "s1_hosted_jev", dict(scrubbed) if isinstance(scrubbed, Mapping) else {"result": scrubbed}
    except Exception as exc:  # noqa: BLE001
        err_msg, _ = scrub_secrets_and_paths(str(exc))
        return "s0_deterministic", {
            "ok": False,
            "status": "s1_error_degraded_to_s0",
            "error": err_msg,
        }


def audit_mission_scope_drift(
    repo_root: str | Path,
    *,
    changed_files: Sequence[str] | None = None,
    diff_text: str | None = None,
    scope_repo: str | None = None,
    mode: str = "s0_deterministic",
    jev_client: Any = None,
) -> MissionDriftReportV1:
    """Audit changed file paths (or unified diff headers) against ``.ops/MISSION.json``."""
    raw_candidates: list[str] = []
    if changed_files is not None:
        raw_candidates.extend(str(p) for p in changed_files)
    if diff_text is not None:
        raw_candidates.extend(extract_paths_from_unified_diff(diff_text))

    valid_paths: list[str] = []
    rejected_paths: list[str] = []
    seen_valid: set[str] = set()
    for raw in raw_candidates:
        norm = normalize_and_validate_path(raw)
        if norm is None:
            scrubbed_raw, _ = scrub_secrets_and_paths(str(raw))
            if scrubbed_raw not in rejected_paths:
                rejected_paths.append(scrubbed_raw)
            continue
        if norm not in seen_valid:
            seen_valid.add(norm)
            valid_paths.append(norm)

    mission_status, contract, mission_id = load_active_mission_contract(
        repo_root,
        scope_repo=scope_repo,
    )

    # Honest no-active-mission path: never hallucinate drift
    if mission_status != "active" or contract is None:
        classifications = {p: CLASS_UNGROUNDED for p in valid_paths}
        summary = (
            f"Mission status is '{mission_status}'; skipping drift classification "
            f"({len(valid_paths)} valid path(s) marked {CLASS_UNGROUNDED}, "
            f"{len(rejected_paths)} rejected path(s))."
        )
        scrubbed_summary, _ = scrub_secrets_and_paths(summary)
        return MissionDriftReportV1(
            drift_detected=False,
            severity="none",
            out_of_scope_files=(),
            forbidden_hits=(),
            in_scope_files=(),
            rejected_paths=tuple(rejected_paths),
            classifications=classifications,
            mission_status=mission_status,
            mission_id=mission_id,
            summary=scrubbed_summary,
            mode="s0_deterministic",
            s1_semantic_result=None,
        )

    allowed_patterns = _extract_str_list(
        contract, "allowed_globs", "owned_globs", "target_paths"
    )
    forbidden_patterns = _extract_str_list(
        contract, "forbidden_globs", "non_goals"
    )

    in_scope: list[str] = []
    out_of_scope: list[str] = []
    forbidden_hits: list[str] = []
    classifications: dict[str, str] = {}

    for path in valid_paths:
        if any(_glob_match(path, pat) for pat in forbidden_patterns):
            forbidden_hits.append(path)
            classifications[path] = CLASS_FORBIDDEN
        elif allowed_patterns and not any(_glob_match(path, pat) for pat in allowed_patterns):
            out_of_scope.append(path)
            classifications[path] = CLASS_OUT_OF_SCOPE
        else:
            in_scope.append(path)
            classifications[path] = CLASS_IN_SCOPE

    drift_detected = bool(out_of_scope or forbidden_hits)
    if forbidden_hits:
        severity = "critical"
    elif out_of_scope:
        severity = "medium"
    else:
        severity = "none"

    final_mode, s1_result = _run_optional_s1_check(
        mode=mode,
        jev_client=jev_client,
        contract=contract,
        out_of_scope_files=out_of_scope,
        forbidden_hits=forbidden_hits,
    )

    summary = (
        f"Mission '{mission_id or 'active'}' drift audit ({final_mode}): "
        f"{len(in_scope)} in_scope, {len(out_of_scope)} out_of_scope_drift, "
        f"{len(forbidden_hits)} forbidden_scope_violation, {len(rejected_paths)} rejected."
    )
    scrubbed_summary, _ = scrub_secrets_and_paths(summary)

    return MissionDriftReportV1(
        drift_detected=drift_detected,
        severity=severity,
        out_of_scope_files=tuple(out_of_scope),
        forbidden_hits=tuple(forbidden_hits),
        in_scope_files=tuple(in_scope),
        rejected_paths=tuple(rejected_paths),
        classifications=classifications,
        mission_status=mission_status,
        mission_id=mission_id,
        summary=scrubbed_summary,
        mode=final_mode,
        s1_semantic_result=s1_result,
    )


__all__ = [
    "CLASS_FORBIDDEN",
    "CLASS_IN_SCOPE",
    "CLASS_OUT_OF_SCOPE",
    "CLASS_UNGROUNDED",
    "MISSION_REL_PATH",
    "MissionDriftReportV1",
    "audit_mission_scope_drift",
    "extract_paths_from_unified_diff",
    "load_active_mission_contract",
    "normalize_and_validate_path",
]
