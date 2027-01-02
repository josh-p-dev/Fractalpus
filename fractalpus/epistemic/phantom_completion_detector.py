"""Epistemic Phantom-Completion & Null-Work Falsification Detector.

Detects completion claims that are contradicted by diff or test receipts:
- ``zero_diff_claim``: completion claimed with zero modified lines.
- ``skipped_only_verification``: test receipt has ``passed == 0`` and ``skipped > 0``
  (even when ``exit_code == 0``).
- ``claimed_vs_actual_diff_mismatch``: ``done_receipt["files_changed"]`` lists paths
  absent from ``diff_stats``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import asdict, dataclass
from typing import Any

_COMPLETION_STATUSES = frozenset({"completed", "done", "succeeded", "success"})


@dataclass(frozen=True, slots=True)
class PhantomCompletionFinding:
    """Structured finding emitted when a completion claim lacks real evidence."""

    kind: str
    severity: str
    evidence: str
    remediation: str

    def to_dict(self) -> dict[str, str]:
        return asdict(self)


def _normalize_path(raw: str) -> str:
    return raw.strip().replace("\\", "/").removeprefix("./")


def _extract_path_set(container: Mapping[str, Any], *keys: str) -> set[str]:
    for key in keys:
        value = container.get(key)
        if isinstance(value, Mapping):
            return {_normalize_path(str(k)) for k in value if str(k).strip()}
        if isinstance(value, Sequence) and not isinstance(value, (str, bytes)):
            paths: set[str] = set()
            for item in value:
                if isinstance(item, str) and item.strip():
                    paths.add(_normalize_path(item))
                elif isinstance(item, Mapping):
                    raw_path = item.get("path") or item.get("file")
                    if isinstance(raw_path, str) and raw_path.strip():
                        paths.add(_normalize_path(raw_path))
            return paths
    return set()


def _extract_int(container: Mapping[str, Any], key: str, default: int = 0) -> int:
    value = container.get(key, default)
    if isinstance(value, bool):
        return int(value)
    if isinstance(value, int):
        return value
    if isinstance(value, float) and value.is_integer():
        return int(value)
    return default


def _extract_modified_lines(diff_stats: Mapping[str, Any]) -> int:
    if "modified_lines" in diff_stats:
        return _extract_int(diff_stats, "modified_lines", 0)
    insertions = _extract_int(diff_stats, "insertions", _extract_int(diff_stats, "added", 0))
    deletions = _extract_int(diff_stats, "deletions", _extract_int(diff_stats, "deleted", 0))
    return insertions + deletions


def detect_phantom_completions(
    done_receipt: Mapping[str, Any],
    diff_stats: Mapping[str, Any],
    test_receipt: Mapping[str, Any],
) -> list[PhantomCompletionFinding]:
    """Audit a completion claim against real diff and test receipts.

    Never trusts ``exit_code == 0`` alone: skipped-only verification, zero-diff
    completion claims, and claimed-vs-actual file mismatches each produce an
    explicit :class:`PhantomCompletionFinding`.
    """
    findings: list[PhantomCompletionFinding] = []

    status = str(done_receipt.get("status", "completed")).strip().lower()
    claims_completion = status in _COMPLETION_STATUSES

    modified_lines = _extract_modified_lines(diff_stats)
    actual_files = _extract_path_set(diff_stats, "files_changed", "files", "changed_files")
    claimed_files = _extract_path_set(done_receipt, "files_changed", "files", "changed_files")

    if claims_completion and modified_lines == 0:
        findings.append(
            PhantomCompletionFinding(
                kind="zero_diff_claim",
                severity="critical",
                evidence=(
                    f"done_receipt status={status!r} claims completion but "
                    f"diff_stats reports modified_lines={modified_lines}"
                ),
                remediation=(
                    "Do not mark the task completed without real source changes, "
                    "or record an explicit no-op/blocked status with evidence."
                ),
            )
        )

    passed = _extract_int(test_receipt, "passed", 0)
    skipped = _extract_int(test_receipt, "skipped", 0)
    exit_code = _extract_int(test_receipt, "exit_code", 0)
    if passed == 0 and skipped > 0:
        findings.append(
            PhantomCompletionFinding(
                kind="skipped_only_verification",
                severity="high",
                evidence=(
                    f"test_receipt reports passed={passed}, skipped={skipped}, "
                    f"exit_code={exit_code}; zero tests actually executed"
                ),
                remediation=(
                    "Run at least one non-skipped behavioral test that exercises "
                    "the change before accepting completion."
                ),
            )
        )

    if claimed_files:
        missing_from_diff = sorted(claimed_files - actual_files)
        if missing_from_diff:
            findings.append(
                PhantomCompletionFinding(
                    kind="claimed_vs_actual_diff_mismatch",
                    severity="high",
                    evidence=(
                        f"done_receipt.files_changed lists paths absent from diff_stats: "
                        f"{missing_from_diff}"
                    ),
                    remediation=(
                        "Reconcile done_receipt.files_changed against git diff --name-only "
                        "so only actually modified files are claimed."
                    ),
                )
            )

    return findings


def extract_receipt_components(
    payload: Mapping[str, Any],
) -> tuple[dict[str, Any], dict[str, Any], dict[str, Any]]:
    """Normalize a receipt bundle into ``(done_receipt, diff_stats, test_receipt)``.

    Accepts either an explicit wrapper mapping with ``done_receipt``,
    ``diff_stats``, and ``test_receipt`` keys, or a flat completion receipt
    mapping that optionally embeds ``diff_stats`` and ``test_receipt``.
    """
    raw_done = payload.get("done_receipt")
    if isinstance(raw_done, Mapping):
        done_receipt: dict[str, Any] = dict(raw_done)
    else:
        done_receipt = {
            k: v
            for k, v in payload.items()
            if k not in {"diff_stats", "test_receipt", "receipt", "receipts"}
        }

    raw_diff = payload.get("diff_stats")
    diff_stats: dict[str, Any] = dict(raw_diff) if isinstance(raw_diff, Mapping) else {}

    raw_test = payload.get("test_receipt")
    test_receipt: dict[str, Any] = dict(raw_test) if isinstance(raw_test, Mapping) else {}

    return done_receipt, diff_stats, test_receipt


def detect_phantom_completions_from_bundle(
    payload: Mapping[str, Any],
) -> list[PhantomCompletionFinding]:
    """Audit a receipt bundle mapping via :func:`detect_phantom_completions`."""
    done_receipt, diff_stats, test_receipt = extract_receipt_components(payload)
    return detect_phantom_completions(done_receipt, diff_stats, test_receipt)


__all__ = [
    "PhantomCompletionFinding",
    "detect_phantom_completions",
    "detect_phantom_completions_from_bundle",
    "extract_receipt_components",
]
