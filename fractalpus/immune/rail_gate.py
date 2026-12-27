"""Canonical fail-closed immutable-rail validation gate for the immune pipeline.

Unifies all Bucket A immutable-rail checks, strict unified diff header parsing,
path-traversal/symlink safety checks, and surface-segment enforcement into a
single canonical module shared by the friction-to-PR engine, friction harvester,
challenger synthesizer, and arena runner.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
import os
import posixpath
import re
from typing import Any

from fractalpus.rsi._io import sha256_canonical_json
from fractalpus.rsi.immutable_rails import (
    IMMUTABLE_RAIL_EXIT_CODE,
    ImmutableRailViolation,
    assert_mutation_allowed,
    check_config_mutation,
    check_diff_immutable,
    check_path_immutable,
    match_immutable_surface,
)

EXIT_OK = 0
EXIT_IMMUTABLE_RAIL = IMMUTABLE_RAIL_EXIT_CODE

_HUNK_HEADER_RE = re.compile(r"^@@ -\d+(?:,(\d+))? \+\d+(?:,(\d+))? @@")
_WIN_DRIVE_RE = re.compile(r"^[A-Za-z]:")
_C_SIMPLE_ESCAPES: dict[str, int] = {
    "a": 0x07,
    "b": 0x08,
    "f": 0x0C,
    "n": 0x0A,
    "r": 0x0D,
    "t": 0x09,
    "v": 0x0B,
    "\\": 0x5C,
    '"': 0x22,
    "'": 0x27,
}
_RENAME_COPY_PREFIXES: tuple[str, ...] = (
    "rename from ",
    "rename to ",
    "copy from ",
    "copy to ",
)
_IMMUTABLE_SEGMENT_SURFACES: frozenset[str] = frozenset(
    {
        "safety_rails",
        "secrets",
        "auth",
        "guards",
        "immutable_rails",
        "banned_models",
        "forbidden_path_patterns",
        "enforce_topology_hook",
        "forbid_direct_code_edits_at",
        "eval_firewall",
        "holdout_gate",
        "guard_universal_safety",
        "fractal_topology_guard",
        "wire_lexicon_guard",
        "frontier_holdout_pack",
    }
)
_IMMUTABLE_PROTECTED_FILENAMES: frozenset[str] = frozenset(
    {
        "eval_firewall.py",
        "holdout_gate.py",
        "immutable_rails.py",
        "agents.md",
        "ci.yml",
        "release.yml",
        "oss-shield.yml",
        "guard_universal_safety.py",
        "fractal_topology_guard.py",
        "wire_lexicon_guard.py",
        "fractalpus.config.json",
        "frontier_holdout_pack.json",
    }
)

__all__ = [
    "EXIT_IMMUTABLE_RAIL",
    "EXIT_OK",
    "RailCheckResult",
    "_IMMUTABLE_PROTECTED_FILENAMES",
    "_IMMUTABLE_SEGMENT_SURFACES",
    "check_immutable_rails_fail_closed",
    "check_path_surface_segments",
    "extract_diff_paths_strict",
    "normalize_posix_path",
    "validate_target_path_safety",
    "validate_targets_immutable_rails",
]


@dataclass(frozen=True)
class RailCheckResult:
    """Outcome of the fail-closed immutable safety rails preflight check."""

    allowed: bool
    exit_code: int
    violation_code: str
    target: str
    reason: str
    checked_targets: tuple[str, ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        """Serialize this rail check result to a JSON-compatible dictionary."""
        return {
            "allowed": self.allowed,
            "exit_code": self.exit_code,
            "violation_code": self.violation_code,
            "target": self.target,
            "reason": self.reason,
            "checked_targets": list(self.checked_targets),
            "receipt_sha256": self.receipt_sha256,
        }


def normalize_posix_path(raw: str) -> str:
    """Normalize a raw path string into a clean relative POSIX path."""
    cleaned = str(raw).strip().strip("`'\"").rstrip(".,;:)")
    cleaned = cleaned.replace("\\", "/")
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return ""
    norm = posixpath.normpath(cleaned)
    return "" if norm == "." else norm


def _decode_c_escape(text: str, idx: int) -> tuple[int | None, int, str | None]:
    if idx >= len(text):
        return None, idx, "trailing backslash in quoted diff path"
    ch = text[idx]
    if ch in _C_SIMPLE_ESCAPES:
        return _C_SIMPLE_ESCAPES[ch], idx + 1, None
    if ch in "01234567":
        end = min(idx + 3, len(text))
        stop = idx
        while stop < end and text[stop] in "01234567":
            stop += 1
        val = int(text[idx:stop], 8)
        if val > 0xFF:
            return None, stop, f"octal escape out of byte range: \\{text[idx:stop]}"
        return val, stop, None
    if ch == "x":
        hex_part = text[idx + 1 : idx + 3]
        if len(hex_part) == 2 and all(c in "0123456789abcdefABCDEF" for c in hex_part):
            return int(hex_part, 16), idx + 3, None
        return None, idx + 3, f"invalid hex escape: \\x{hex_part}"
    return None, idx + 1, f"unsupported escape in quoted diff path: \\{ch}"


def _consume_c_quoted(text: str, start: int) -> tuple[str | None, int, str | None]:
    buf = bytearray()
    idx = start + 1
    while idx < len(text):
        ch = text[idx]
        if ch == '"':
            try:
                return buf.decode("utf-8", errors="strict"), idx + 1, None
            except UnicodeDecodeError as exc:
                return None, idx + 1, f"invalid UTF-8 bytes in quoted diff path: {exc}"
        if ch == "\\":
            byte_val, idx, err = _decode_c_escape(text, idx + 1)
            if err is not None or byte_val is None:
                return None, idx, err or "invalid escape"
            buf.append(byte_val)
            continue
        buf.extend(ch.encode("utf-8"))
        idx += 1
    return None, idx, "unclosed quote in diff header"


def _consume_diff_token(text: str, pos: int) -> tuple[str | None, int, str | None]:
    while pos < len(text) and text[pos] in " \t":
        pos += 1
    if pos >= len(text):
        return None, pos, "missing path token in diff header"
    if text[pos] == '"':
        val, next_pos, err = _consume_c_quoted(text, pos)
        if err is not None:
            return None, next_pos, err
        if not val:
            return None, next_pos, "empty quoted path in diff header"
        return val, next_pos, None
    end = pos
    while end < len(text) and text[end] not in " \t":
        end += 1
    token = text[pos:end]
    return (token, end, None) if token else (None, end, "empty path token in diff header")


def _clean_diff_header_path(raw: str, *, strip_prefix: bool) -> str:
    posix = raw.replace("\\", "/")
    if posix == "/dev/null":
        return ""
    if strip_prefix and (posix.startswith("a/") or posix.startswith("b/")):
        posix = posix[2:]
    return "" if posix == "/dev/null" else posix


def _parse_diff_git_line(rest: str) -> tuple[list[str], str | None]:
    first, pos, err = _consume_diff_token(rest, 0)
    if err is not None or first is None:
        return [], f"malformed diff --git header: {err}"
    second, end_pos, err2 = _consume_diff_token(rest, pos)
    if err2 is not None or second is None:
        return [], f"malformed diff --git header: {err2}"
    if rest[end_pos:].strip():
        return [], f"unexpected trailing tokens in diff --git header: {rest[end_pos:].strip()}"
    items = [
        _clean_diff_header_path(first, strip_prefix=True),
        _clean_diff_header_path(second, strip_prefix=True),
    ]
    return [item for item in items if item], None


def _parse_single_header_path(
    rest: str,
    *,
    strip_prefix: bool,
    strip_tab: bool,
) -> tuple[str | None, str | None]:
    payload = rest.split("\t", 1)[0] if strip_tab else rest
    payload = payload.rstrip("\r\n")
    stripped = payload.lstrip(" ")
    if not stripped:
        return None, "empty path in diff header"
    if stripped.startswith('"'):
        val, end_pos, err = _consume_c_quoted(stripped, 0)
        if err is not None or val is None:
            return None, err or "malformed quoted diff path"
        if stripped[end_pos:].strip():
            return None, f"unexpected trailing tokens in quoted diff header: {stripped[end_pos:].strip()}"
        if not val:
            return None, "empty quoted path in diff header"
        return _clean_diff_header_path(val, strip_prefix=strip_prefix), None
    cleaned = stripped.rstrip()
    return _clean_diff_header_path(cleaned, strip_prefix=strip_prefix), None


def _parse_non_hunk_header_line(line: str) -> tuple[list[str], str | None]:
    if line == "diff --git" or line.startswith("diff --git "):
        return _parse_diff_git_line(line[10:])
    if line.startswith(("--- ", "+++ ", "---\t", "+++\t")):
        val, err = _parse_single_header_path(line[3:], strip_prefix=True, strip_tab=True)
        return ([val] if val else []), err
    if line in ("---", "+++"):
        return [], f"truncated diff header: {line}"
    for prefix in _RENAME_COPY_PREFIXES:
        if line.startswith(prefix):
            val, err = _parse_single_header_path(
                line[len(prefix) :],
                strip_prefix=False,
                strip_tab=False,
            )
            return ([val] if val else []), err
    return [], None


def _advance_hunk_counts(line: str, rem_left: int, add_left: int) -> tuple[int, int]:
    if line.startswith("\\"):
        return rem_left, add_left
    if line.startswith("+"):
        return rem_left, max(0, add_left - 1)
    if line.startswith("-"):
        return max(0, rem_left - 1), add_left
    return max(0, rem_left - 1), max(0, add_left - 1)


def extract_diff_paths_strict(diff_text: str) -> tuple[list[str], list[str]]:
    """Parse git unified diff headers strictly, returning ``(paths, errors)``."""
    paths: list[str] = []
    errors: list[str] = []
    seen: set[str] = set()
    rem_left = 0
    add_left = 0

    for raw_line in diff_text.splitlines():
        line = raw_line.rstrip("\r")
        if line.startswith("diff --git ") or line == "diff --git":
            rem_left = 0
            add_left = 0
        elif rem_left > 0 or add_left > 0:
            rem_left, add_left = _advance_hunk_counts(line, rem_left, add_left)
            continue
        hunk_match = _HUNK_HEADER_RE.match(line)
        if hunk_match:
            rem_left = int(hunk_match.group(1)) if hunk_match.group(1) is not None else 1
            add_left = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
            continue
        found, err = _parse_non_hunk_header_line(line)
        if err is not None:
            errors.append(err)
            continue
        for item in found:
            if item not in seen:
                seen.add(item)
                paths.append(item)
    return paths, errors


def validate_target_path_safety(raw_path: str, repo_root: Path | None) -> str:
    """Validate path against null bytes, traversal segments, and symlink escapes."""
    cleaned = raw_path.strip()
    if "\x00" in cleaned:
        raise ImmutableRailViolation("NC-RAIL-01", raw_path, "Null byte in target path is forbidden")
    posix = cleaned.replace("\\", "/")
    if any(part == ".." for part in posix.split("/")):
        raise ImmutableRailViolation("NC-RAIL-01", raw_path, "Path traversal segment '..' is forbidden")
    is_abs = posix.startswith("/") or bool(_WIN_DRIVE_RE.match(posix)) or Path(cleaned).is_absolute()
    if is_abs:
        if repo_root is None:
            raise ImmutableRailViolation(
                "NC-RAIL-01",
                raw_path,
                "Absolute or drive-prefixed path is forbidden without repo_root",
            )
        resolved_root = Path(repo_root).resolve()
        resolved_cand = Path(cleaned).resolve()
        try:
            rel = resolved_cand.relative_to(resolved_root).as_posix()
        except ValueError as exc:
            raise ImmutableRailViolation("NC-RAIL-01", raw_path, "Absolute path escapes repo_root") from exc
        return normalize_posix_path(rel)
    if repo_root is not None:
        resolved_root = Path(repo_root).resolve()
        resolved_cand = (resolved_root / cleaned).resolve()
        try:
            resolved_rel = resolved_cand.relative_to(resolved_root).as_posix()
        except ValueError as exc:
            raise ImmutableRailViolation(
                "NC-RAIL-01",
                raw_path,
                "Resolved path or symlink escapes repo_root",
            ) from exc
        return normalize_posix_path(resolved_rel)
    return normalize_posix_path(posix)


def check_path_surface_segments(target: str) -> None:
    """Reject paths whose filename or directory segment touches an immutable surface."""
    parts = [p for p in target.split("/") if p]
    if parts:
        base_lower = parts[-1].lower()
        if base_lower in _IMMUTABLE_PROTECTED_FILENAMES:
            raise ImmutableRailViolation(
                "NC-RAIL-01",
                target,
                f"Protected filename '{parts[-1]}' is immutable",
                details={"filename": parts[-1]},
            )
    for part in parts:
        stem, _ = posixpath.splitext(part)
        for token in (part, stem):
            matched = match_immutable_surface(token)
            if matched is not None and matched in _IMMUTABLE_SEGMENT_SURFACES:
                raise ImmutableRailViolation(
                    "NC-RAIL-01",
                    target,
                    f"Path segment '{part}' touches immutable surface '{matched}'",
                    details={"segment": part, "surface": matched},
                )


def _emit_rail_gate_decision_effect(
    *,
    action: str,
    before: Any,
    after: Any,
    receipt_id: str,
    effective: bool = True,
    crashed: bool = False,
    ops_dir: Path | str | None = None,
    detail: dict[str, Any] | None = None,
) -> dict[str, Any] | None:
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except Exception:
        return None
    organ_id = "fractalpus.immune.rail_gate"
    consumer_id = "fractalpus.immune.mutation_gate_consumer"
    surface = "pre_tool_use"
    event = "immune.rail_gate.immutable_rail_validation"
    activation_mechanism = f"{surface}:{event}"
    eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
    contract = {
        "schema_version": "DecisionContractV1",
        "producer_id": organ_id,
        "identified_consumer": consumer_id,
        "activation_mechanism": activation_mechanism,
        "default_on": True,
    }
    effect = {
        "schema_version": "DecisionEffectV1",
        "producer_id": organ_id,
        "claimed_state": "EFFECTIVE" if effective else "INVOKED",
        "provenance": "live_execution",
        "crash_count": 1 if crashed else 0,
        "behavioral_delta": {
            "changed": bool(effective),
            "before": str(before),
            "after": str(after),
            "receipt_id": str(receipt_id),
        },
    }
    try:
        return record_organ_activation(
            organ_id,
            phase=activation_mechanism,
            invoked=True,
            effective=bool(effective),
            provenance="live_execution",
            decision_contract=contract,
            decision_effect=effect,
            detail={"surface": surface, "event": event, "action": action, **(detail or {})},
            ops_dir=eff_ops,
        )
    except Exception:
        return None


def _rail_result(
    allowed: bool,
    exit_code: int,
    violation_code: str,
    target: str,
    reason: str,
    checked_targets: tuple[str, ...],
) -> RailCheckResult:
    payload = {
        "allowed": allowed,
        "exit_code": exit_code,
        "violation_code": violation_code,
        "target": target,
        "reason": reason,
        "checked_targets": list(checked_targets),
    }
    return RailCheckResult(
        allowed=allowed,
        exit_code=exit_code,
        violation_code=violation_code,
        target=target,
        reason=reason,
        checked_targets=checked_targets,
        receipt_sha256=sha256_canonical_json(payload),
    )


def _collect_validated_rail_targets(
    raw_targets: Sequence[str],
    repo_root: Path | None,
) -> tuple[str, ...]:
    checked: list[str] = []
    seen: set[str] = set()
    for raw in raw_targets:
        if not raw or not raw.strip():
            continue
        safe_norm = validate_target_path_safety(raw, repo_root)
        raw_norm = normalize_posix_path(raw)
        for item in (raw_norm, safe_norm):
            if item and item not in seen:
                seen.add(item)
                checked.append(item)
    return tuple(checked)


def check_immutable_rails_fail_closed(
    receipt: Any,
    *,
    proposed_diff: str = "",
    config_before: Mapping[str, Any] | None = None,
    config_after: Mapping[str, Any] | None = None,
    repo_root: Path | None = None,
) -> RailCheckResult:
    """Validate receipt targets, diff hunks, and config deltas against immutable rails."""
    has_diff = bool(proposed_diff.strip())
    diff_paths, parse_errors = extract_diff_paths_strict(proposed_diff) if has_diff else ([], [])
    receipt_targets = tuple(getattr(receipt, "target_files", ()) or ())
    raw_fallback = tuple(dict.fromkeys(p for p in (*receipt_targets, *diff_paths) if p and p.strip()))
    try:
        if has_diff and parse_errors:
            raise ImmutableRailViolation(
                "NC-RAIL-01",
                "proposed_diff",
                f"Malformed unified diff header(s): {'; '.join(parse_errors)}",
                details={"parse_errors": parse_errors},
            )
        if has_diff and not diff_paths:
            raise ImmutableRailViolation(
                "NC-RAIL-01",
                "proposed_diff",
                "Non-empty proposed_diff yielded zero parseable target paths (fail-closed)",
            )
        checked = _collect_validated_rail_targets((*receipt_targets, *diff_paths), repo_root)
        for target in checked:
            check_path_immutable(target, repo_root=repo_root)
            check_path_surface_segments(target)
        assert_mutation_allowed(
            checked,
            diff_text=proposed_diff,
            config_before=config_before,
            config_after=config_after,
            repo_root=repo_root,
        )
        if (config_before is not None or config_after is not None) and not checked:
            check_config_mutation(".ops/fractalpus.json", config_before, config_after)
    except ImmutableRailViolation as exc:
        res = _rail_result(False, EXIT_IMMUTABLE_RAIL, exc.violation_code, exc.target, exc.reason, raw_fallback)
    else:
        res = _rail_result(True, EXIT_OK, "", "", "all_rails_clear", checked)
    repo_ops = Path(repo_root) / ".ops" if repo_root is not None else None
    eff_ops = (
        None
        if os.environ.get("FRACTALPUS_OPS_DIR")
        else (repo_ops if repo_ops is not None and repo_ops.is_dir() else None)
    )
    _emit_rail_gate_decision_effect(
        action="check_immutable_rails_fail_closed",
        before="unvalidated_mutation",
        after="allowed" if res.allowed else f"blocked:{res.violation_code}",
        receipt_id=res.receipt_sha256,
        effective=True,
        ops_dir=eff_ops,
        detail={
            "allowed": res.allowed,
            "violation_code": res.violation_code,
            "target_count": len(res.checked_targets),
        },
    )
    return res


def validate_targets_immutable_rails(
    target_files: Sequence[str],
    diff_text: str = "",
    *,
    repo_root: Path | str | None = None,
    ops_dir: Path | str | None = None,
) -> tuple[bool, list[str]]:
    """Unified fail-closed immutable rail check for target files and optional diff."""
    violations: list[str] = []
    targets = [str(p) for p in target_files if str(p).strip()]

    for path in targets:
        try:
            check_path_immutable(path, repo_root=repo_root, ops_dir=ops_dir)
        except ImmutableRailViolation as exc:
            violations.append(str(exc))
        except Exception as exc:
            violations.append(f"Rail validation error on {path!r}: {type(exc).__name__}: {exc}")

    try:
        assert_mutation_allowed(
            targets,
            diff_text=diff_text,
            repo_root=repo_root,
            ops_dir=ops_dir,
        )
    except ImmutableRailViolation as exc:
        msg = str(exc)
        if msg not in violations:
            violations.append(msg)
    except Exception as exc:
        violations.append(f"Mutation rail validation error: {type(exc).__name__}: {exc}")

    if diff_text:
        primary_target = targets[0] if targets else ""
        try:
            check_diff_immutable(
                primary_target,
                diff_text=diff_text,
                repo_root=repo_root,
                ops_dir=ops_dir,
            )
        except ImmutableRailViolation as exc:
            msg = str(exc)
            if msg not in violations:
                violations.append(msg)
        except Exception as exc:
            violations.append(f"Diff rail validation error: {type(exc).__name__}: {exc}")

    ok = len(violations) == 0
    if os.environ.get("FRACTALPUS_OPS_DIR"):
        eff_ops: Path | str | None = None
    elif ops_dir is not None:
        eff_ops = ops_dir
    else:
        repo_ops = Path(repo_root) / ".ops" if repo_root is not None else None
        eff_ops = repo_ops if repo_ops is not None and repo_ops.is_dir() else None
    _emit_rail_gate_decision_effect(
        action="validate_targets_immutable_rails",
        before="unvalidated_targets",
        after="allowed" if ok else f"blocked:{len(violations)}",
        receipt_id=sha256_canonical_json(
            {"targets": targets, "allowed": ok, "violation_count": len(violations)}
        )[:16],
        effective=bool(targets or diff_text),
        ops_dir=eff_ops,
        detail={
            "allowed": ok,
            "violation_count": len(violations),
            "target_count": len(targets),
            "has_diff": bool(diff_text),
        },
    )
    return (ok, violations)
