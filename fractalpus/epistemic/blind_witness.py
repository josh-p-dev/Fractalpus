"""Independent Blind Witness Evaluator (DC-3).

Evaluates completion claims strictly from objective artifacts — unified git diff
headers/line counts, owned glob boundaries, raw execution receipts, and stripped
non-narrative AC delta fields. Author prose, summaries, rationales, and
self-scores are explicitly stripped before evaluation, and comments or injected
instructions inside diff bodies are never interpreted.
"""

from __future__ import annotations

import fnmatch
import hashlib
import json
import os
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Literal

SCHEMA_VERSION = "trace-v1"

VerdictStatus = Literal[
    "verified",
    "unverified_claim",
    "out_of_scope_edit",
    "missing_receipt",
]

STRIPPED_PROSE_KEYS: frozenset[str] = frozenset(
    {
        "prose",
        "summary",
        "narrative",
        "explanation",
        "notes",
        "self_score",
        "confidence",
        "author_notes",
        "justification",
        "comment",
        "comments",
        "message",
        "rationale",
    }
)

_COMPLETION_STATUSES: frozenset[str] = frozenset(
    {"completed", "done", "verified", "succeeded", "success"}
)

_HUNK_HEADER_RE = re.compile(
    r"^@@ -(\d+)(?:,(\d+))? \+(\d+)(?:,(\d+))? @@"
)
_DIFF_GIT_RE = re.compile(r"^diff --git a/(.+?) b/(.+?)$")


@dataclass(frozen=True, slots=True)
class BlindWitnessVerdict:
    """Immutable verdict emitted by the independent blind witness evaluator."""

    status: VerdictStatus
    discrepancies: tuple[str, ...]
    changed_files: tuple[str, ...]
    out_of_scope_files: tuple[str, ...]
    verified_commands: tuple[str, ...]
    missing_receipts: tuple[str, ...]
    stripped_keys: tuple[str, ...]
    schema_version: str = SCHEMA_VERSION
    witness_id: str = ""
    timestamp_utc: str = ""

    def to_dict(self) -> dict[str, Any]:
        """Return a JSON-serializable representation of this verdict."""
        return {
            "status": self.status,
            "discrepancies": list(self.discrepancies),
            "changed_files": list(self.changed_files),
            "out_of_scope_files": list(self.out_of_scope_files),
            "verified_commands": list(self.verified_commands),
            "missing_receipts": list(self.missing_receipts),
            "stripped_keys": list(self.stripped_keys),
            "schema_version": self.schema_version,
            "witness_id": self.witness_id,
            "timestamp_utc": self.timestamp_utc,
        }


@dataclass(frozen=True, slots=True)
class _ParsedDiff:
    changed_files: tuple[str, ...]
    added_lines: int
    removed_lines: int


@dataclass(frozen=True, slots=True)
class _NormalizedReceipt:
    command: str
    executed: bool
    exit_code: int | None
    passed: int | None
    skipped: int | None
    failed: int | None


def _normalize_path(raw: str, *, strip_diff_prefix: bool = False) -> str:
    """Normalize a repository path to POSIX form without leading ``./``."""
    text = raw.strip().replace("\\", "/")
    if text.startswith('"') and text.endswith('"') and len(text) >= 2:
        text = text[1:-1]
    if strip_diff_prefix and text.startswith(("a/", "b/")):
        text = text[2:]
    while text.startswith("./"):
        text = text[2:]
    return text


def _glob_to_regex(pattern: str) -> re.Pattern[str]:
    """Compile a POSIX glob pattern supporting ``**`` across path segments."""
    norm = _normalize_path(pattern, strip_diff_prefix=True)
    parts: list[str] = []
    i = 0
    length = len(norm)
    while i < length:
        if norm.startswith("/**", i):
            if i + 3 == length:
                parts.append(r"(?:/.*)?")
                i += 3
            else:
                parts.append(r"(?:/.*)?/")
                i += 4
        elif norm.startswith("**/", i):
            parts.append(r"(?:.*/)?")
            i += 3
        elif norm.startswith("**", i):
            parts.append(r".*")
            i += 2
        elif norm[i] == "*":
            parts.append(r"[^/]*")
            i += 1
        elif norm[i] == "?":
            parts.append(r"[^/]")
            i += 1
        else:
            parts.append(re.escape(norm[i]))
            i += 1
    return re.compile(r"\A" + "".join(parts) + r"\Z")


def _matches_owned_glob(path: str, owned_globs: Sequence[str]) -> bool:
    """Return True if ``path`` matches any pattern in ``owned_globs``."""
    norm_path = _normalize_path(path, strip_diff_prefix=True)
    for raw_glob in owned_globs:
        norm_glob = _normalize_path(str(raw_glob), strip_diff_prefix=True)
        if not norm_glob:
            continue
        if norm_glob.endswith("/**"):
            prefix = norm_glob[:-3].rstrip("/")
            if not prefix or norm_path == prefix or norm_path.startswith(f"{prefix}/"):
                return True
        if "**" in norm_glob:
            if _glob_to_regex(norm_glob).match(norm_path) is not None:
                return True
        elif fnmatch.fnmatchcase(norm_path, norm_glob):
            return True
    return False


def _strip_author_prose(
    declared_ac_deltas: Mapping[str, Any] | None,
) -> tuple[dict[str, Any], tuple[str, ...]]:
    """Strip prose, narrative, and self-score keys from author-declared deltas."""
    if not isinstance(declared_ac_deltas, Mapping):
        return {}, ()
    cleaned: dict[str, Any] = {}
    stripped: list[str] = []
    for key, value in declared_ac_deltas.items():
        key_str = str(key)
        if key_str.strip().lower() in STRIPPED_PROSE_KEYS:
            stripped.append(key_str)
        else:
            cleaned[key_str] = value
    return cleaned, tuple(sorted(stripped))


def _parse_unified_diff(git_diff: str) -> _ParsedDiff:
    """Parse unified diff headers and hunk line counts only.

    Lines inside hunk bodies are counted strictly for added/removed totals and
    are never parsed as headers, comments, or instructions.
    """
    files: set[str] = set()
    added_lines = 0
    removed_lines = 0
    old_remaining = 0
    new_remaining = 0

    for raw_line in (git_diff or "").splitlines():
        if old_remaining > 0 or new_remaining > 0:
            if raw_line.startswith("+"):
                added_lines += 1
                new_remaining = max(0, new_remaining - 1)
            elif raw_line.startswith("-"):
                removed_lines += 1
                old_remaining = max(0, old_remaining - 1)
            elif raw_line.startswith(" "):
                old_remaining = max(0, old_remaining - 1)
                new_remaining = max(0, new_remaining - 1)
            elif raw_line.startswith("\\"):
                # "\ No newline at end of file" does not consume hunk lines.
                continue
            else:
                old_remaining = 0
                new_remaining = 0
                # Fall through to header parsing on an early hunk exit.
                _parse_header_line(raw_line, files)
                hunk_match = _HUNK_HEADER_RE.match(raw_line)
                if hunk_match:
                    old_remaining = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
                    new_remaining = int(hunk_match.group(4)) if hunk_match.group(4) is not None else 1
            continue

        hunk_match = _HUNK_HEADER_RE.match(raw_line)
        if hunk_match:
            old_remaining = int(hunk_match.group(2)) if hunk_match.group(2) is not None else 1
            new_remaining = int(hunk_match.group(4)) if hunk_match.group(4) is not None else 1
            continue

        _parse_header_line(raw_line, files)

    return _ParsedDiff(
        changed_files=tuple(sorted(files)),
        added_lines=added_lines,
        removed_lines=removed_lines,
    )


def _parse_header_line(line: str, files: set[str]) -> None:
    """Extract normalized file paths from unified diff file headers."""
    diff_match = _DIFF_GIT_RE.match(line)
    if diff_match:
        old_path, new_path = diff_match.group(1), diff_match.group(2)
        if new_path != "/dev/null":
            files.add(_normalize_path(new_path, strip_diff_prefix=True))
        elif old_path != "/dev/null":
            files.add(_normalize_path(old_path, strip_diff_prefix=True))
        return

    if line.startswith("+++ "):
        raw_target = line[4:].split("\t", 1)[0].strip()
        if raw_target and raw_target != "/dev/null":
            files.add(_normalize_path(raw_target, strip_diff_prefix=True))
        return

    if line.startswith("--- "):
        raw_source = line[4:].split("\t", 1)[0].strip()
        if raw_source and raw_source != "/dev/null":
            files.add(_normalize_path(raw_source, strip_diff_prefix=True))


def _coerce_strict_int(value: Any) -> int | None:
    """Return ``value`` if it is an ``int`` (excluding ``bool``), else None."""
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    return None


def _normalize_receipts(
    raw_receipts: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None,
) -> list[_NormalizedReceipt]:
    """Normalize sequence or mapping receipts into structured records."""
    if raw_receipts is None:
        return []

    entries: list[tuple[str, Mapping[str, Any]]] = []
    if isinstance(raw_receipts, Mapping):
        for key, value in raw_receipts.items():
            if isinstance(value, Mapping):
                cmd = str(value.get("command") or value.get("cmd") or key).strip()
                entries.append((cmd or str(key), value))
    elif isinstance(raw_receipts, Sequence) and not isinstance(raw_receipts, (str, bytes)):
        for index, item in enumerate(raw_receipts):
            if isinstance(item, Mapping):
                cmd = str(
                    item.get("command")
                    or item.get("cmd")
                    or item.get("name")
                    or f"receipt[{index}]"
                ).strip()
                entries.append((cmd or f"receipt[{index}]", item))

    normalized: list[_NormalizedReceipt] = []
    for cmd, mapping in entries:
        executed_raw = mapping.get("executed", True)
        executed = bool(executed_raw) if isinstance(executed_raw, bool) else False
        exit_code = _coerce_strict_int(mapping.get("exit_code"))
        passed = _coerce_strict_int(mapping.get("passed"))
        skipped = _coerce_strict_int(mapping.get("skipped"))
        failed = _coerce_strict_int(mapping.get("failed"))
        normalized.append(
            _NormalizedReceipt(
                command=cmd,
                executed=executed,
                exit_code=exit_code,
                passed=passed,
                skipped=skipped,
                failed=failed,
            )
        )
    return normalized


def _extract_string_list(container: Mapping[str, Any], *keys: str) -> list[str]:
    """Extract a normalized list of non-empty strings from the first present key."""
    for key in keys:
        value = container.get(key)
        if isinstance(value, str):
            stripped = value.strip()
            return [stripped] if stripped else []
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            items: list[str] = []
            for item in value:
                if isinstance(item, str) and item.strip():
                    items.append(item.strip())
                elif isinstance(item, Mapping):
                    raw_path = item.get("path") or item.get("file") or item.get("command")
                    if isinstance(raw_path, str) and raw_path.strip():
                        items.append(raw_path.strip())
            return items
    return []


def _command_matches(claimed: str, observed: str) -> bool:
    """Return True when an observed receipt command satisfies a claimed command."""
    c_norm = " ".join(claimed.strip().split())
    o_norm = " ".join(observed.strip().split())
    if not c_norm or not o_norm:
        return False
    return c_norm == o_norm or c_norm in o_norm or o_norm in c_norm


def _compute_witness_id(
    status: VerdictStatus,
    changed_files: tuple[str, ...],
    out_of_scope_files: tuple[str, ...],
    verified_commands: tuple[str, ...],
    missing_receipts: tuple[str, ...],
    discrepancies: tuple[str, ...],
) -> str:
    payload = json.dumps(
        {
            "status": status,
            "changed_files": list(changed_files),
            "out_of_scope_files": list(out_of_scope_files),
            "verified_commands": list(verified_commands),
            "missing_receipts": list(missing_receipts),
            "discrepancies": list(discrepancies),
        },
        sort_keys=True,
        separators=(",", ":"),
    ).encode("utf-8")
    return f"bw-{hashlib.sha256(payload).hexdigest()[:12]}"


def _persist_verdict(verdict: BlindWitnessVerdict, ops_dir: Path | str | None) -> Path:
    """Append a blind witness verdict record to ``<ops_dir>/rsi/blind_witness_verdicts.jsonl``."""
    base_dir = (
        Path(ops_dir)
        if ops_dir is not None
        else Path(os.environ.get("FRACTALPUS_OPS_DIR", ".ops"))
    )
    out_path = base_dir / "rsi" / "blind_witness_verdicts.jsonl"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    record = {
        "event_type": "blind_witness_verdict",
        **verdict.to_dict(),
    }
    with out_path.open("a", encoding="utf-8") as fh:
        fh.write(json.dumps(record, sort_keys=True) + "\n")
    return out_path


def evaluate_blind_witness(
    git_diff: str,
    owned_globs: Sequence[str],
    raw_receipts: Sequence[Mapping[str, Any]] | Mapping[str, Any] | None,
    declared_ac_deltas: Mapping[str, Any] | None,
    *,
    ops_dir: Path | str | None = None,
    persist: bool = False,
) -> BlindWitnessVerdict:
    """Evaluate a completion claim independently from author prose.

    Status precedence (all discrepancy fields are still populated):
    ``"out_of_scope_edit"`` > ``"unverified_claim"`` > ``"missing_receipt"`` > ``"verified"``.
    """
    cleaned_deltas, stripped_keys = _strip_author_prose(declared_ac_deltas)
    parsed_diff = _parse_unified_diff(git_diff)
    changed_files = parsed_diff.changed_files

    discrepancies: list[str] = []
    out_of_scope_files: list[str] = []
    verified_commands: list[str] = []
    missing_receipts: list[str] = []
    has_unverified_claim = False

    # 1. Out-of-scope file boundary check
    clean_globs = [str(g) for g in owned_globs if str(g).strip()]
    if clean_globs:
        for path in changed_files:
            if not _matches_owned_glob(path, clean_globs):
                out_of_scope_files.append(path)
                discrepancies.append(
                    f"out_of_scope_edit: '{path}' is outside owned_globs {clean_globs}"
                )

    # 2. Raw receipt validation (independent of claims)
    receipts = _normalize_receipts(raw_receipts)
    passing_receipts: list[_NormalizedReceipt] = []
    if not receipts:
        missing_receipts.append("raw_receipts")
        discrepancies.append("missing_receipt: no raw execution receipts provided")
    else:
        for rec in receipts:
            if not rec.executed:
                missing_receipts.append(rec.command)
                discrepancies.append(
                    f"missing_receipt: command '{rec.command}' has executed=False"
                )
                continue
            if rec.exit_code is None:
                missing_receipts.append(rec.command)
                discrepancies.append(
                    f"missing_receipt: command '{rec.command}' is missing integer exit_code"
                )
                continue
            skipped_only = (
                rec.passed == 0 and rec.skipped is not None and rec.skipped > 0
            )
            if rec.exit_code == 0 and not skipped_only:
                verified_commands.append(rec.command)
                passing_receipts.append(rec)

    # 3. Unverified claim checks
    claimed_tests_passed = cleaned_deltas.get("tests_passed") is True
    raw_status = cleaned_deltas.get("status")
    claimed_status = (
        str(raw_status).strip().lower() if raw_status is not None else ""
    )
    claims_completion = (
        claimed_tests_passed or claimed_status in _COMPLETION_STATUSES
    )

    if claims_completion:
        if not changed_files or (parsed_diff.added_lines + parsed_diff.removed_lines) == 0:
            has_unverified_claim = True
            discrepancies.append(
                "unverified_claim: completion/tests_passed claimed with empty or zero-change git_diff"
            )

        if not passing_receipts:
            has_unverified_claim = True
            discrepancies.append(
                "unverified_claim: completion/tests_passed claimed with zero executed passing receipts"
            )

        for rec in receipts:
            if not rec.executed:
                has_unverified_claim = True
                discrepancies.append(
                    f"unverified_claim: command '{rec.command}' was not executed (executed=False)"
                )
            elif rec.exit_code is not None and rec.exit_code != 0:
                has_unverified_claim = True
                discrepancies.append(
                    f"unverified_claim: command '{rec.command}' exited with non-zero exit_code={rec.exit_code}"
                )
            elif rec.passed == 0 and rec.skipped is not None and rec.skipped > 0:
                has_unverified_claim = True
                discrepancies.append(
                    f"unverified_claim: command '{rec.command}' reported skipped-only verification "
                    f"(passed={rec.passed}, skipped={rec.skipped}, exit_code={rec.exit_code})"
                )

        claimed_commands = _extract_string_list(
            cleaned_deltas, "commands_run", "test_commands"
        )
        for claimed_cmd in claimed_commands:
            matched = [r for r in receipts if _command_matches(claimed_cmd, r.command)]
            if not matched:
                has_unverified_claim = True
                if claimed_cmd not in missing_receipts:
                    missing_receipts.append(claimed_cmd)
                discrepancies.append(
                    f"unverified_claim: claimed command '{claimed_cmd}' missing from raw_receipts"
                )
            elif not any(r.executed for r in matched):
                has_unverified_claim = True
                discrepancies.append(
                    f"unverified_claim: claimed command '{claimed_cmd}' was not executed"
                )

        claimed_files = _extract_string_list(
            cleaned_deltas, "files_changed", "changed_files", "files"
        )
        actual_file_set = set(changed_files)
        for raw_file in claimed_files:
            norm_file = _normalize_path(raw_file, strip_diff_prefix=True)
            if norm_file and norm_file not in actual_file_set:
                has_unverified_claim = True
                discrepancies.append(
                    f"unverified_claim: claimed file '{norm_file}' absent from parsed git_diff"
                )

    # 4. Precedence resolution
    status: VerdictStatus
    if out_of_scope_files:
        status = "out_of_scope_edit"
    elif has_unverified_claim:
        status = "unverified_claim"
    elif missing_receipts:
        status = "missing_receipt"
    else:
        status = "verified"

    discrepancies_t = tuple(discrepancies)
    out_of_scope_t = tuple(sorted(set(out_of_scope_files)))
    verified_cmds_t = tuple(verified_commands)
    missing_receipts_t = tuple(missing_receipts)

    verdict = BlindWitnessVerdict(
        status=status,
        discrepancies=discrepancies_t,
        changed_files=changed_files,
        out_of_scope_files=out_of_scope_t,
        verified_commands=verified_cmds_t,
        missing_receipts=missing_receipts_t,
        stripped_keys=stripped_keys,
        schema_version=SCHEMA_VERSION,
        witness_id=_compute_witness_id(
            status,
            changed_files,
            out_of_scope_t,
            verified_cmds_t,
            missing_receipts_t,
            discrepancies_t,
        ),
        timestamp_utc=datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
    )

    if persist:
        _persist_verdict(verdict, ops_dir)

    return verdict


__all__ = [
    "SCHEMA_VERSION",
    "STRIPPED_PROSE_KEYS",
    "BlindWitnessVerdict",
    "evaluate_blind_witness",
]
