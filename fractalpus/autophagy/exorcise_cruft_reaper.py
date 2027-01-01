"""Bucket-A-fail-closed Exorcise dead-rule & stale-cruft reaper.

Detects:
- Expired rules with ``expiry=YYYY-MM-DD`` or ``expires_utc`` strictly past ``now_utc``.
- Superseded cruft marked with non-null/non-empty ``superseded_by`` metadata.
- Stale scratch artifacts under ``.ops/scratch/``.

Safety invariants (fail-closed):
- NEVER strips, modifies, or purges Bucket-A protected invariants (secrets/credential
  guards, Canon Law 1 hybrid-read/hardware-write rules, fail-closed security guards,
  safety rails, or active non-expired rules).
- Before any mutation in ``apply=True`` mode, writes byte-for-byte originals and a
  SHA-256 ``manifest.json`` under ``archive_dir``.
- Runs a post-purge invariant verifier; if any invariant regresses, raises, or returns
  ``False``, automatically rolls back every modified/purged file byte-for-byte from
  the archive and verifies restored SHA-256 digests against ``manifest.json``.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
from collections.abc import Callable
from dataclasses import asdict, dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SKIP_DIR_NAMES = frozenset({".git", "__pycache__", "node_modules", ".venv", "venv"})

_EXPIRY_EQ_RE = re.compile(r"\bexpiry\s*=\s*['\"]?(\d{4}-\d{2}-\d{2})['\"]?", re.IGNORECASE)
_EXPIRES_UTC_RE = re.compile(
    r"['\"]?expires_utc['\"]?\s*[:=]\s*['\"]?(\d{4}-\d{2}-\d{2}(?:[T ]\d{2}:\d{2}(?::\d{2}(?:\.\d+)?)?(?:Z|[+-]\d{2}:\d{2})?)?)['\"]?",
    re.IGNORECASE,
)
_SUPERSEDED_JSON_RE = re.compile(
    r'"superseded_by"\s*:\s*("[^"]*"|[^\s,}]+)',
    re.IGNORECASE,
)
_SUPERSEDED_TEXT_RE = re.compile(
    r"\bsuperseded_by\s*[:=]\s*['\"]?([^\s'\"#;,]+)['\"]?",
    re.IGNORECASE,
)
_NULLISH_VALUES = frozenset({"null", "none", "~", "false", ""})

_PROTECTED_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    (
        "secrets_guard",
        re.compile(
            r"\b(secret|secrets|credential|credentials|api[_ -]?key|private[_ -]?key|access[_ -]?token|password|forbidden_path_patterns)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "canon_law_1",
        re.compile(
            r"\b(canon\s+law\s+1|hybrid\s+read\s*/\s*hardware\s+write|hardware[_ -]write|hardware[_ -]level)\b",
            re.IGNORECASE,
        ),
    ),
    (
        "fail_closed_security",
        re.compile(
            r"\b(fail[_ -]closed|safety\s+rail|safety_rails|bucket[_ -]?a|security\s+guard|never\s+bypass)\b",
            re.IGNORECASE,
        ),
    ),
)

_SCAN_SUFFIXES = frozenset({".md", ".txt", ".json", ".yaml", ".yml", ".toml", ".cfg", ".ini"})


@dataclass
class CruftCandidate:
    """A detected expired-rule, superseded-cruft, or stale-scratch candidate."""

    path: str
    kind: str
    reason: str
    line_numbers: list[int] = field(default_factory=list)
    protected: bool = False
    protection_reason: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ArchiveEntry:
    """Manifest record for a single archived or skipped file."""

    relative_path: str
    sha256: str
    size_bytes: int
    action: str
    archive_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass
class ReapReceipt:
    """Structured, JSON-serializable receipt returned by :func:`reap_cruft`."""

    ok: bool
    mode: str
    repo_root: str
    reference_utc: str
    archive_dir: str | None = None
    manifest_path: str | None = None
    candidates: list[dict[str, Any]] = field(default_factory=list)
    archived_entries: list[dict[str, Any]] = field(default_factory=list)
    purged_files: list[str] = field(default_factory=list)
    pruned_files: list[str] = field(default_factory=list)
    skipped_protected: list[str] = field(default_factory=list)
    rolled_back: bool = False
    rollback_verified: bool = False
    verifier_passed: bool = True
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _parse_utc_datetime(raw: str) -> datetime | None:
    text = raw.strip()
    if text.endswith("Z"):
        text = text[:-1] + "+00:00"
    try:
        if len(text) == 10:
            return datetime.strptime(text, "%Y-%m-%d").replace(tzinfo=timezone.utc)
        dt = datetime.fromisoformat(text)
        if dt.tzinfo is None:
            return dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc)
    except ValueError:
        return None


def find_protection_reason(text: str) -> str | None:
    """Return the matching Bucket-A protection category if ``text`` is protected."""
    for name, pattern in _PROTECTED_PATTERNS:
        if pattern.search(text):
            return name
    return None


def _is_expired_line(line: str, now_utc: datetime) -> tuple[bool, str | None]:
    m_eq = _EXPIRY_EQ_RE.search(line)
    if m_eq:
        dt = _parse_utc_datetime(m_eq.group(1))
        if dt is not None and dt.date() < now_utc.date():
            return True, f"expiry={m_eq.group(1)}"

    m_utc = _EXPIRES_UTC_RE.search(line)
    if m_utc:
        raw = m_utc.group(1)
        dt = _parse_utc_datetime(raw)
        if dt is not None:
            if len(raw) == 10:
                if dt.date() < now_utc.date():
                    return True, f"expires_utc={raw}"
            elif dt < now_utc:
                return True, f"expires_utc={raw}"
    return False, None


def _has_superseded_marker(text: str) -> str | None:
    m_json = _SUPERSEDED_JSON_RE.search(text)
    if m_json:
        val = m_json.group(1).strip().strip('"').strip("'").lower()
        if val not in _NULLISH_VALUES:
            return val
    m_txt = _SUPERSEDED_TEXT_RE.search(text)
    if m_txt:
        val = m_txt.group(1).strip().strip('"').strip("'").lower()
        if val not in _NULLISH_VALUES:
            return val
    return None


def _iter_scannable_files(repo_root: Path, archive_root: Path) -> list[Path]:
    results: list[Path] = []
    resolved_archive = archive_root.resolve()
    for dirpath, dirnames, filenames in os.walk(repo_root):
        current = Path(dirpath)
        dirnames[:] = sorted(
            d
            for d in dirnames
            if d not in _SKIP_DIR_NAMES
            and (current / d).resolve() != resolved_archive
            and d != "exorcise_archives"
        )
        for fname in sorted(filenames):
            fpath = current / fname
            rel = fpath.relative_to(repo_root).as_posix()
            if rel.startswith(".ops/scratch/") or fpath.suffix.lower() in _SCAN_SUFFIXES:
                results.append(fpath)
    return results


def scan_cruft(
    repo_root: Path,
    *,
    now_utc: datetime | None = None,
    archive_dir: Path | None = None,
) -> list[CruftCandidate]:
    """Scan ``repo_root`` for expired rules, superseded cruft, and stale scratch files."""
    ref = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    archive_root = archive_dir or (repo_root / ".ops" / "exorcise_archives")
    candidates: list[CruftCandidate] = []

    for fpath in _iter_scannable_files(repo_root, archive_root):
        rel = fpath.relative_to(repo_root).as_posix()
        try:
            raw_text = fpath.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue

        # 1. Stale scratch artifacts under .ops/scratch/
        if rel.startswith(".ops/scratch/"):
            prot = find_protection_reason(raw_text)
            candidates.append(
                CruftCandidate(
                    path=rel,
                    kind="stale_scratch",
                    reason="artifact under .ops/scratch/",
                    protected=prot is not None,
                    protection_reason=prot,
                )
            )
            continue

        # 2. Superseded metadata / cruft files
        superseded_val = _has_superseded_marker(raw_text)
        if superseded_val is not None:
            prot = find_protection_reason(raw_text)
            candidates.append(
                CruftCandidate(
                    path=rel,
                    kind="superseded_cruft",
                    reason=f"superseded_by={superseded_val}",
                    protected=prot is not None,
                    protection_reason=prot,
                )
            )
            continue

        # 3. Line-level expired rules
        expired_lines: list[int] = []
        expired_reasons: list[str] = []
        protected_lines: list[str] = []
        for idx, line in enumerate(raw_text.splitlines(), start=1):
            is_exp, exp_reason = _is_expired_line(line, ref)
            if not is_exp:
                continue
            prot = find_protection_reason(line)
            if prot is not None:
                protected_lines.append(f"L{idx}:{prot}")
            else:
                expired_lines.append(idx)
                if exp_reason:
                    expired_reasons.append(exp_reason)

        if expired_lines:
            candidates.append(
                CruftCandidate(
                    path=rel,
                    kind="expired_rule",
                    reason="; ".join(expired_reasons[:5]),
                    line_numbers=expired_lines,
                    protected=False,
                )
            )
        elif protected_lines:
            candidates.append(
                CruftCandidate(
                    path=rel,
                    kind="expired_rule",
                    reason="expired marker adjacent to protected Bucket-A invariant",
                    protected=True,
                    protection_reason="; ".join(protected_lines[:5]),
                )
            )

    return candidates


def _default_bucket_a_verifier(
    repo_root: Path,
    original_bytes_by_rel: dict[str, bytes],
) -> bool:
    """Verify no protected Bucket-A lines were removed by a prune operation."""
    for rel, orig_bytes in original_bytes_by_rel.items():
        orig_text = orig_bytes.decode("utf-8", errors="ignore")
        target = repo_root / rel
        if not target.exists():
            if find_protection_reason(orig_text) is not None:
                return False
            continue
        new_text = target.read_text(encoding="utf-8", errors="ignore")
        for line in orig_text.splitlines():
            if find_protection_reason(line) is not None and line not in new_text:
                return False
    return True


def _restore_from_archive(
    repo_root: Path,
    entries: list[ArchiveEntry],
) -> bool:
    """Restore all archived files byte-for-byte and verify SHA-256 against manifest."""
    all_verified = True
    for entry in entries:
        if entry.archive_path is None or entry.action == "skipped_protected":
            continue
        src = Path(entry.archive_path)
        dst = repo_root / entry.relative_path
        if not src.exists():
            all_verified = False
            continue
        orig_bytes = src.read_bytes()
        dst.parent.mkdir(parents=True, exist_ok=True)
        dst.write_bytes(orig_bytes)
        restored_sha = _sha256_bytes(dst.read_bytes())
        if restored_sha != entry.sha256:
            all_verified = False
    return all_verified


def reap_cruft(
    repo_root: Path | str,
    *,
    apply: bool = False,
    now_utc: datetime | None = None,
    archive_dir: Path | str | None = None,
    invariant_verifier: Callable[[Path], bool] | None = None,
) -> ReapReceipt:
    """Inspect (``apply=False``) or safely reap (``apply=True``) dead rules and stale cruft."""
    root = Path(repo_root).resolve()
    ref = (now_utc or datetime.now(timezone.utc)).astimezone(timezone.utc)
    ref_iso = ref.isoformat()
    mode = "apply" if apply else "dry_run"

    if archive_dir is not None:
        archive_path = Path(archive_dir).resolve()
    else:
        ts = ref.strftime("%Y%m%dT%H%M%SZ")
        archive_path = root / ".ops" / "exorcise_archives" / ts

    candidates = scan_cruft(root, now_utc=ref, archive_dir=archive_path)
    skipped_protected = [c.path for c in candidates if c.protected]

    if not apply:
        return ReapReceipt(
            ok=True,
            mode=mode,
            repo_root=str(root),
            reference_utc=ref_iso,
            archive_dir=None,
            manifest_path=None,
            candidates=[c.to_dict() for c in candidates],
            skipped_protected=skipped_protected,
        )

    actionable = [c for c in candidates if not c.protected]
    archive_path.mkdir(parents=True, exist_ok=True)

    archived_entries: list[ArchiveEntry] = []
    original_bytes_by_rel: dict[str, bytes] = {}
    purged_files: list[str] = []
    pruned_files: list[str] = []

    # 1. Archive byte-for-byte originals BEFORE mutating or purging any file.
    for cand in candidates:
        fpath = root / cand.path
        if not fpath.is_file():
            continue
        raw_bytes = fpath.read_bytes()
        sha = _sha256_bytes(raw_bytes)
        if cand.protected:
            archived_entries.append(
                ArchiveEntry(
                    relative_path=cand.path,
                    sha256=sha,
                    size_bytes=len(raw_bytes),
                    action="skipped_protected",
                    archive_path=None,
                )
            )
            continue

        backup_file = archive_path / cand.path
        backup_file.parent.mkdir(parents=True, exist_ok=True)
        backup_file.write_bytes(raw_bytes)
        original_bytes_by_rel[cand.path] = raw_bytes
        action = "pruned_lines" if cand.kind == "expired_rule" else "purged"
        archived_entries.append(
            ArchiveEntry(
                relative_path=cand.path,
                sha256=sha,
                size_bytes=len(raw_bytes),
                action=action,
                archive_path=str(backup_file),
            )
        )

    manifest_file = archive_path / "manifest.json"
    manifest_payload = {
        "schema_version": "1.0",
        "reference_utc": ref_iso,
        "repo_root": str(root),
        "entries": [e.to_dict() for e in archived_entries],
    }
    manifest_file.write_text(json.dumps(manifest_payload, indent=2), encoding="utf-8")

    # 2. Apply mutations / purges.
    for cand in actionable:
        fpath = root / cand.path
        if not fpath.is_file():
            continue
        if cand.kind in {"stale_scratch", "superseded_cruft"}:
            fpath.unlink()
            purged_files.append(cand.path)
        elif cand.kind == "expired_rule":
            raw_text = original_bytes_by_rel[cand.path].decode("utf-8", errors="ignore")
            drop_lines = set(cand.line_numbers)
            kept = [
                line
                for idx, line in enumerate(raw_text.splitlines(keepends=True), start=1)
                if idx not in drop_lines
            ]
            fpath.write_text("".join(kept), encoding="utf-8")
            pruned_files.append(cand.path)

    # 3. Post-purge Bucket-A invariant verification + automatic byte-for-byte rollback.
    verifier_error: str | None = None
    verifier_passed = _default_bucket_a_verifier(root, original_bytes_by_rel)
    if verifier_passed and invariant_verifier is not None:
        try:
            verifier_passed = bool(invariant_verifier(root))
        except Exception as exc:  # noqa: BLE001 — fail-closed rollback on any verifier error
            verifier_passed = False
            verifier_error = f"{type(exc).__name__}: {exc}"

    if not verifier_passed:
        rollback_ok = _restore_from_archive(root, archived_entries)
        return ReapReceipt(
            ok=False,
            mode=mode,
            repo_root=str(root),
            reference_utc=ref_iso,
            archive_dir=str(archive_path),
            manifest_path=str(manifest_file),
            candidates=[c.to_dict() for c in candidates],
            archived_entries=[e.to_dict() for e in archived_entries],
            purged_files=purged_files,
            pruned_files=pruned_files,
            skipped_protected=skipped_protected,
            rolled_back=True,
            rollback_verified=rollback_ok,
            verifier_passed=False,
            error=verifier_error or "Bucket-A invariant verification failed; rolled back.",
        )

    return ReapReceipt(
        ok=True,
        mode=mode,
        repo_root=str(root),
        reference_utc=ref_iso,
        archive_dir=str(archive_path),
        manifest_path=str(manifest_file),
        candidates=[c.to_dict() for c in candidates],
        archived_entries=[e.to_dict() for e in archived_entries],
        purged_files=purged_files,
        pruned_files=pruned_files,
        skipped_protected=skipped_protected,
        rolled_back=False,
        rollback_verified=False,
        verifier_passed=True,
    )
