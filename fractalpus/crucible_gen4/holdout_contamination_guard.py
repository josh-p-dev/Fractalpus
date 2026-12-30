"""Gen 4 Holdout Contamination Guard.

Detects accidental or adversarial leakage of sealed #368-v2 holdout tasks
(exact task IDs, task-ID SHA-256 digests, normalized prompt SHA-256 digests,
and normalized prompt word n-gram hashes) across RSI memory stores
(graveyard, scars, memory cones, pheromones, tablets, smartscripts) and
in-memory payloads before writes or evaluation runs.

Privacy invariant: raw holdout prompt text is NEVER stored in fingerprints,
findings, reports, receipts, or raised exception messages.

Pure Python 3.10+ stdlib + in-repo Fractalpus imports only. Zero network calls.
"""

from __future__ import annotations

import contextlib
import hashlib
import hmac
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# 1. Constants & Exception
# ---------------------------------------------------------------------------

CONTAMINATION_GUARD_SCHEMA_VERSION: str = "gen4.holdout_contamination_guard.v1"
STATUS_CLEAN: str = "CLEAN"
STATUS_CONTAMINATED: str = "CONTAMINATED"

_DEFAULT_NGRAM_WINDOW: int = 6
_MIN_NGRAM_TOKENS: int = 4

_SHA256_HEX_RE = re.compile(r"[0-9a-fA-F]{64}")
_WORD_TOKEN_RE = re.compile(r"[a-z0-9_]+")
_WHITESPACE_RE = re.compile(r"\s+")

_GENERIC_BOILERPLATE_NGRAMS: frozenset[str] = frozenset(
    {
        "return true if and only if",
        "return the final result of the",
        "given a list of integers return",
    }
)


class HoldoutContaminationError(PermissionError):
    """Fail-closed exception raised when holdout contamination is detected."""

    def __init__(
        self,
        report: ContaminationScanReport,
        message: str | None = None,
    ) -> None:
        self.report = report
        if message is None:
            store_kinds = sorted({f.store_kind for f in report.findings})
            kinds_str = ", ".join(store_kinds) if store_kinds else "none"
            message = (
                f"Holdout contamination detected: status={report.status}, "
                f"findings={len(report.findings)}, "
                f"store_kinds=[{kinds_str}], "
                f"receipt_sha256={report.receipt_sha256}"
            )
        super().__init__(message)


# ---------------------------------------------------------------------------
# 2. Frozen Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class HoldoutFingerprint:
    """Privacy-preserving cryptographic fingerprint of a single holdout item."""

    cluster_id: str
    task_id: str
    task_id_sha256: str
    prompt_sha256: str
    prompt_ngram_hashes: tuple[str, ...]
    solution_sha256: str = ""


@dataclass(frozen=True)
class ContaminationFinding:
    """Single contamination match without exposing raw holdout prompt text."""

    artifact_path: str
    store_kind: str
    match_type: str  # "task_id_exact" | "task_id_hash" | "prompt_hash" | "prompt_ngram_match" | "solution_hash"
    cluster_id: str
    task_id_sha256: str
    evidence_sha256: str
    line_number: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "artifact_path": self.artifact_path,
            "store_kind": self.store_kind,
            "match_type": self.match_type,
            "cluster_id": self.cluster_id,
            "task_id_sha256": self.task_id_sha256,
            "evidence_sha256": self.evidence_sha256,
            "line_number": self.line_number,
        }


@dataclass(frozen=True)
class ContaminationScanReport:
    """Tamper-evident scan report sealed with a canonical SHA-256 receipt."""

    schema_version: str
    status: str
    holdout_seal_sha256: str
    fingerprints_checked: int
    artifacts_scanned: int
    findings: tuple[ContaminationFinding, ...]
    scanned_paths: tuple[str, ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "status": self.status,
            "holdout_seal_sha256": self.holdout_seal_sha256,
            "fingerprints_checked": self.fingerprints_checked,
            "artifacts_scanned": self.artifacts_scanned,
            "findings": [finding.to_dict() for finding in self.findings],
            "scanned_paths": list(self.scanned_paths),
            "receipt_sha256": self.receipt_sha256,
        }


# ---------------------------------------------------------------------------
# 3. Internal Normalization, Hashing & Indexing Helpers
# ---------------------------------------------------------------------------


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _normalize_text(text: str) -> str:
    return _WHITESPACE_RE.sub(" ", text.strip().lower())


def _normalize_task_id(task_id: str) -> str:
    return task_id.strip().lower()


def _tokenize_normalized(text: str) -> list[str]:
    norm = _normalize_text(text)
    if not norm:
        return []
    return _WORD_TOKEN_RE.findall(norm)


def _compute_ngram_hashes(
    prompt_text: str,
    window_size: int = _DEFAULT_NGRAM_WINDOW,
) -> tuple[str, ...]:
    tokens = _tokenize_normalized(prompt_text)
    n_tokens = len(tokens)
    if n_tokens < _MIN_NGRAM_TOKENS:
        return ()

    effective_window = min(window_size, n_tokens)
    seen: set[str] = set()
    hashes: list[str] = []
    for idx in range(n_tokens - effective_window + 1):
        phrase = " ".join(tokens[idx : idx + effective_window])
        if phrase in _GENERIC_BOILERPLATE_NGRAMS:
            continue
        digest = _sha256_text(phrase)
        if digest not in seen:
            seen.add(digest)
            hashes.append(digest)
    return tuple(hashes)


def _extract_cluster_fields(item: Any) -> tuple[str, str, str] | None:
    if item is None:
        return None
    if isinstance(item, Mapping):
        raw_cluster_id = item.get("cluster_id")
        raw_task_id = item.get("task_id")
        raw_prompt = (
            item.get("task_prompt")
            or item.get("prompt")
            or item.get("spec")
            or item.get("challenge_text")
            or ""
        )
    else:
        raw_cluster_id = getattr(item, "cluster_id", None)
        raw_task_id = getattr(item, "task_id", None)
        raw_prompt = (
            getattr(item, "task_prompt", None)
            or getattr(item, "prompt", None)
            or getattr(item, "spec", None)
            or getattr(item, "challenge_text", None)
            or ""
        )

    cluster_id = str(raw_cluster_id).strip() if raw_cluster_id is not None else ""
    task_id = str(raw_task_id).strip() if raw_task_id is not None else ""
    if not task_id:
        task_id = cluster_id
    if not cluster_id:
        cluster_id = task_id
    prompt = str(raw_prompt) if raw_prompt is not None else ""

    if not cluster_id and not task_id and not prompt.strip():
        return None
    return cluster_id, task_id, prompt


def _extract_cluster_solution(item: Any) -> str:
    if item is None:
        return ""
    if isinstance(item, Mapping):
        raw_solution = item.get("canonical_solution")
    else:
        raw_solution = getattr(item, "canonical_solution", None)
    return str(raw_solution) if raw_solution is not None else ""


def _fingerprint_digest(fingerprints: Sequence[HoldoutFingerprint]) -> str:
    payload: list[dict[str, Any]] = []
    for fp in fingerprints:
        entry: dict[str, Any] = {
            "cluster_id": fp.cluster_id,
            "task_id_sha256": fp.task_id_sha256,
            "prompt_sha256": fp.prompt_sha256,
            "prompt_ngram_hashes": list(fp.prompt_ngram_hashes),
        }
        if fp.solution_sha256:
            entry["solution_sha256"] = fp.solution_sha256
        payload.append(entry)
    return _sha256_text(_canonical_json(payload))


def _compute_receipt_sha256(payload: Mapping[str, Any]) -> str:
    seal_body = {
        "schema_version": payload["schema_version"],
        "status": payload["status"],
        "holdout_seal_sha256": payload["holdout_seal_sha256"],
        "fingerprints_checked": payload["fingerprints_checked"],
        "artifacts_scanned": payload["artifacts_scanned"],
        "findings": payload["findings"],
        "scanned_paths": payload["scanned_paths"],
    }
    return _sha256_text(_canonical_json(seal_body))


def _build_report(
    *,
    holdout_seal_sha256: str,
    fingerprints_checked: int,
    artifacts_scanned: int,
    findings: Sequence[ContaminationFinding],
    scanned_paths: Sequence[str],
) -> ContaminationScanReport:
    sorted_findings = tuple(
        sorted(
            findings,
            key=lambda f: (
                f.artifact_path,
                f.store_kind,
                f.line_number if f.line_number is not None else 0,
                f.match_type,
                f.cluster_id,
                f.evidence_sha256,
            ),
        )
    )
    sorted_paths = tuple(scanned_paths)
    status = STATUS_CONTAMINATED if sorted_findings else STATUS_CLEAN
    body = {
        "schema_version": CONTAMINATION_GUARD_SCHEMA_VERSION,
        "status": status,
        "holdout_seal_sha256": holdout_seal_sha256,
        "fingerprints_checked": int(fingerprints_checked),
        "artifacts_scanned": int(artifacts_scanned),
        "findings": [f.to_dict() for f in sorted_findings],
        "scanned_paths": list(sorted_paths),
    }
    receipt_sha256 = _compute_receipt_sha256(body)
    return ContaminationScanReport(
        schema_version=CONTAMINATION_GUARD_SCHEMA_VERSION,
        status=status,
        holdout_seal_sha256=holdout_seal_sha256,
        fingerprints_checked=int(fingerprints_checked),
        artifacts_scanned=int(artifacts_scanned),
        findings=sorted_findings,
        scanned_paths=sorted_paths,
        receipt_sha256=receipt_sha256,
    )


class _FingerprintIndex:
    """Pre-compiled lookup structures for fast contamination scanning."""

    def __init__(self, fingerprints: Sequence[HoldoutFingerprint]) -> None:
        self.task_id_patterns: list[tuple[re.Pattern[str], HoldoutFingerprint]] = []
        self.by_task_id_hash: dict[str, list[HoldoutFingerprint]] = {}
        self.by_prompt_hash: dict[str, list[HoldoutFingerprint]] = {}
        self.by_solution_hash: dict[str, list[HoldoutFingerprint]] = {}
        self.by_ngram_hash: dict[str, list[HoldoutFingerprint]] = {}
        self.ngram_lengths: set[int] = set()

        for fp in fingerprints:
            if fp.task_id:
                boundary = r"[A-Za-z0-9]" if "-" in fp.task_id else r"[A-Za-z0-9_-]"
                pattern = re.compile(
                    rf"(?<!{boundary}){re.escape(fp.task_id)}(?!{boundary})",
                    re.IGNORECASE,
                )
                self.task_id_patterns.append((pattern, fp))
                for variant in {
                    fp.task_id.strip(),
                    fp.task_id.strip().lower(),
                    fp.task_id.strip().upper(),
                }:
                    if variant:
                        v_hash = _sha256_text(variant).lower()
                        bucket = self.by_task_id_hash.setdefault(v_hash, [])
                        if fp not in bucket:
                            bucket.append(fp)
            if fp.task_id_sha256:
                bucket = self.by_task_id_hash.setdefault(
                    fp.task_id_sha256.lower(), []
                )
                if fp not in bucket:
                    bucket.append(fp)
            if fp.prompt_sha256:
                self.by_prompt_hash.setdefault(
                    fp.prompt_sha256.lower(), []
                ).append(fp)
            if fp.solution_sha256:
                self.by_solution_hash.setdefault(
                    fp.solution_sha256.lower(), []
                ).append(fp)
            if fp.prompt_ngram_hashes:
                for ng_hash in fp.prompt_ngram_hashes:
                    self.by_ngram_hash.setdefault(ng_hash.lower(), []).append(fp)
                self.ngram_lengths.add(_DEFAULT_NGRAM_WINDOW)
                # Also check short-prompt windows (4..5 tokens) if any fingerprint has 1 hash.
                if len(fp.prompt_ngram_hashes) == 1:
                    for short_len in range(_MIN_NGRAM_TOKENS, _DEFAULT_NGRAM_WINDOW):
                        self.ngram_lengths.add(short_len)


def _iter_token_ngram_hashes(
    text: str,
    window_sizes: set[int],
) -> set[str]:
    if not window_sizes:
        return set()
    tokens = _tokenize_normalized(text)
    n_tokens = len(tokens)
    if n_tokens < _MIN_NGRAM_TOKENS:
        return set()

    out: set[str] = set()
    for win in window_sizes:
        if n_tokens < win:
            continue
        for idx in range(n_tokens - win + 1):
            phrase = " ".join(tokens[idx : idx + win])
            if phrase in _GENERIC_BOILERPLATE_NGRAMS:
                continue
            out.add(_sha256_text(phrase))
    return out


def _extract_decoded_strings(
    value: Any,
    out: list[str],
    *,
    _depth: int = 0,
) -> None:
    if _depth > 16:
        return
    if isinstance(value, str):
        out.append(value)
        stripped = value.strip()
        if stripped and stripped[0] in ("{", "[", '"'):
            try:
                parsed = json.loads(stripped)
            except (json.JSONDecodeError, ValueError, TypeError):
                return
            if parsed != value:
                _extract_decoded_strings(parsed, out, _depth=_depth + 1)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            _extract_decoded_strings(k, out, _depth=_depth + 1)
            _extract_decoded_strings(v, out, _depth=_depth + 1)
    elif isinstance(value, Sequence) and not isinstance(
        value, (bytes, bytearray, memoryview)
    ):
        for item in value:
            _extract_decoded_strings(item, out, _depth=_depth + 1)


def _scan_text(
    text: str,
    index: _FingerprintIndex,
    *,
    artifact_path: str,
    store_kind: str,
    seen_keys: set[tuple[str, str, str, str, str, int | None]],
    findings: list[ContaminationFinding],
    line_number_override: int | None = None,
) -> None:
    def _record(
        match_type: str,
        fp: HoldoutFingerprint,
        evidence_sha256: str,
        line_number: int | None,
    ) -> None:
        effective_line = (
            line_number_override if line_number_override is not None else line_number
        )
        key = (
            artifact_path,
            store_kind,
            match_type,
            fp.cluster_id,
            evidence_sha256,
            effective_line,
        )
        if key in seen_keys:
            return
        seen_keys.add(key)
        findings.append(
            ContaminationFinding(
                artifact_path=artifact_path,
                store_kind=store_kind,
                match_type=match_type,
                cluster_id=fp.cluster_id,
                task_id_sha256=fp.task_id_sha256,
                evidence_sha256=evidence_sha256,
                line_number=effective_line,
            )
        )

    line_level_matches: set[tuple[str, str, str]] = set()
    lines = text.splitlines()
    for line_no, line in enumerate(lines, start=1):
        if not line:
            continue

        # 1. Exact task_id match (boundary-aware, case-insensitive).
        for pattern, fp in index.task_id_patterns:
            match = pattern.search(line)
            if match:
                ev_sha = _sha256_text(match.group(0).strip().lower())
                _record("task_id_exact", fp, ev_sha, line_no)
                line_level_matches.add(("task_id_exact", fp.cluster_id, ev_sha))

        # 2. SHA-256 digests matching task_id_hash, prompt_hash, or solution_hash.
        if index.by_task_id_hash or index.by_prompt_hash or index.by_solution_hash:
            for hex_match in _SHA256_HEX_RE.findall(line):
                digest = hex_match.lower()
                for fp in index.by_task_id_hash.get(digest, ()):
                    _record("task_id_hash", fp, digest, line_no)
                    line_level_matches.add(("task_id_hash", fp.cluster_id, digest))
                for fp in index.by_prompt_hash.get(digest, ()):
                    _record("prompt_hash", fp, digest, line_no)
                    line_level_matches.add(("prompt_hash", fp.cluster_id, digest))
                for fp in index.by_solution_hash.get(digest, ()):
                    _record("solution_hash", fp, digest, line_no)
                    line_level_matches.add(("solution_hash", fp.cluster_id, digest))

        # 3. Full normalized line matching a prompt hash or solution hash.
        if index.by_prompt_hash or index.by_solution_hash:
            norm_line = _normalize_text(line)
            if norm_line:
                line_sha = _sha256_text(norm_line)
                for fp in index.by_prompt_hash.get(line_sha, ()):
                    _record("prompt_hash", fp, line_sha, line_no)
                    line_level_matches.add(("prompt_hash", fp.cluster_id, line_sha))
                for fp in index.by_solution_hash.get(line_sha, ()):
                    _record("solution_hash", fp, line_sha, line_no)
                    line_level_matches.add(("solution_hash", fp.cluster_id, line_sha))

        # 4. Word n-gram hash matches within the line.
        if index.by_ngram_hash:
            line_ngrams = _iter_token_ngram_hashes(line, index.ngram_lengths)
            for ng_hash in line_ngrams:
                for fp in index.by_ngram_hash.get(ng_hash, ()):
                    _record("prompt_ngram_match", fp, ng_hash, line_no)
                    line_level_matches.add(
                        ("prompt_ngram_match", fp.cluster_id, ng_hash)
                    )

    # Full-text pass catches prompts/solutions/n-grams wrapped across multiple lines.
    if len(lines) > 1 or line_number_override is not None:
        if index.by_prompt_hash or index.by_solution_hash:
            norm_full = _normalize_text(text)
            if norm_full:
                full_sha = _sha256_text(norm_full)
                for fp in index.by_prompt_hash.get(full_sha, ()):
                    triple = ("prompt_hash", fp.cluster_id, full_sha)
                    if (
                        line_number_override is not None
                        or triple not in line_level_matches
                    ):
                        _record("prompt_hash", fp, full_sha, None)
                for fp in index.by_solution_hash.get(full_sha, ()):
                    triple = ("solution_hash", fp.cluster_id, full_sha)
                    if (
                        line_number_override is not None
                        or triple not in line_level_matches
                    ):
                        _record("solution_hash", fp, full_sha, None)

        if index.by_ngram_hash:
            full_ngrams = _iter_token_ngram_hashes(text, index.ngram_lengths)
            for ng_hash in full_ngrams:
                for fp in index.by_ngram_hash.get(ng_hash, ()):
                    triple = ("prompt_ngram_match", fp.cluster_id, ng_hash)
                    if (
                        line_number_override is not None
                        or triple not in line_level_matches
                    ):
                        _record("prompt_ngram_match", fp, ng_hash, None)


def _scan_text_with_json_decoding(
    text: str,
    index: _FingerprintIndex,
    *,
    artifact_path: str,
    store_kind: str,
    seen_keys: set[tuple[str, str, str, str, str, int | None]],
    findings: list[ContaminationFinding],
) -> None:
    _scan_text(
        text,
        index,
        artifact_path=artifact_path,
        store_kind=store_kind,
        seen_keys=seen_keys,
        findings=findings,
    )

    lines = text.splitlines()
    is_multiline = len(lines) > 1

    try:
        parsed_doc = json.loads(text)
    except (json.JSONDecodeError, ValueError, TypeError):
        parsed_doc = None
        parsed_ok = False
    else:
        parsed_ok = True

    if parsed_ok and isinstance(parsed_doc, (dict, list, str)):
        decoded: list[str] = []
        _extract_decoded_strings(parsed_doc, decoded)
        line_override = None if is_multiline else 1
        for item in decoded:
            _scan_text(
                item,
                index,
                artifact_path=artifact_path,
                store_kind=store_kind,
                seen_keys=seen_keys,
                findings=findings,
                line_number_override=line_override,
            )
    elif is_multiline:
        for line_no, line in enumerate(lines, start=1):
            stripped = line.strip()
            if not stripped or stripped[0] not in ("{", "[", '"'):
                continue
            try:
                parsed_line = json.loads(stripped)
            except (json.JSONDecodeError, ValueError, TypeError):
                continue
            decoded_line: list[str] = []
            _extract_decoded_strings(parsed_line, decoded_line)
            for item in decoded_line:
                _scan_text(
                    item,
                    index,
                    artifact_path=artifact_path,
                    store_kind=store_kind,
                    seen_keys=seen_keys,
                    findings=findings,
                    line_number_override=line_no,
                )


# ---------------------------------------------------------------------------
# 4. Public API
# ---------------------------------------------------------------------------


def build_holdout_fingerprints(
    clusters: Sequence[Any] | None = None,
    *,
    holdout_seal: str | None = None,
) -> tuple[HoldoutFingerprint, ...]:
    """Build privacy-preserving SHA-256 fingerprints for holdout clusters.

    When *clusters* is ``None``, loads the sealed #368-v2 holdout view via
    ``final_holdout_v2(holdout_seal or HOLDOUT_V2_SEAL_SHA256)``.
    """
    source: Sequence[Any]
    if clusters is None:
        from fractalpus.crucible_gen4.slim_tablet_bon_solver import (
            HOLDOUT_V2_SEAL_SHA256,
            final_holdout_v2,
        )

        source = list(final_holdout_v2(holdout_seal or HOLDOUT_V2_SEAL_SHA256))
    else:
        source = clusters

    fingerprints: list[HoldoutFingerprint] = []
    for item in source:
        extracted = _extract_cluster_fields(item)
        if extracted is None:
            continue
        cluster_id, task_id, prompt = extracted
        norm_task_id = _normalize_task_id(task_id)
        task_id_sha256 = _sha256_text(norm_task_id) if norm_task_id else ""
        norm_prompt = _normalize_text(prompt)
        prompt_sha256 = _sha256_text(norm_prompt) if norm_prompt else ""
        ngram_hashes = _compute_ngram_hashes(prompt) if norm_prompt else ()
        solution = _extract_cluster_solution(item)
        norm_solution = _normalize_text(solution)
        solution_sha256 = _sha256_text(norm_solution) if norm_solution else ""
        fingerprints.append(
            HoldoutFingerprint(
                cluster_id=cluster_id,
                task_id=task_id,
                task_id_sha256=task_id_sha256,
                prompt_sha256=prompt_sha256,
                prompt_ngram_hashes=ngram_hashes,
                solution_sha256=solution_sha256,
            )
        )
    return tuple(fingerprints)


def _resolve_candidate_ops_dirs(root: Path) -> list[Path]:
    """Return both local ``<root>/.ops`` and any shared/inherited worktree ``.ops``."""
    ops_dirs: list[Path] = []
    seen: set[Path] = set()

    def _add(p: Path | None) -> None:
        if p is None:
            return
        try:
            resolved = p.resolve()
        except OSError:
            resolved = p
        if resolved not in seen and resolved.is_dir():
            seen.add(resolved)
            ops_dirs.append(resolved)

    _add(root / ".ops")

    # Resolve shared/effective .ops for linked git worktrees (matches scar_store.py).
    with contextlib.suppress(ImportError, OSError, ValueError, RuntimeError):
        from fractalpus.graveyard_cells.scar_store import resolve_graveyard_path

        _add(resolve_graveyard_path(root).parent)

    # Pure-filesystem git worktree fallback (.git file -> gitdir -> commondir -> .ops).
    dot_git = root / ".git"
    if dot_git.is_file():
        with contextlib.suppress(OSError, ValueError, IndexError):
            first_line = (
                dot_git.read_text(encoding="utf-8", errors="replace")
                .splitlines()[0]
                .strip()
            )
            if first_line.lower().startswith("gitdir:"):
                raw_gitdir = first_line.split(":", 1)[1].strip()
                gitdir = Path(raw_gitdir)
                if not gitdir.is_absolute():
                    gitdir = (root / gitdir).resolve()
                commondir_file = gitdir / "commondir"
                if commondir_file.is_file():
                    raw_common = commondir_file.read_text(
                        encoding="utf-8", errors="replace"
                    ).strip()
                    common_git = Path(raw_common)
                    if not common_git.is_absolute():
                        common_git = (gitdir / common_git).resolve()
                    _add(common_git.parent / ".ops")
                elif gitdir.parent.name == "worktrees":
                    _add(gitdir.parent.parent.parent / ".ops")

    return ops_dirs


def discover_rsi_artifact_paths(
    repo_root: Path | str,
    extra_paths: Sequence[Path | str] | None = None,
) -> list[tuple[Path, str]]:
    """Discover existing RSI artifact files under *repo_root* (local + shared worktree .ops)."""
    root = Path(repo_root)
    try:
        local_ops_resolved = (root / ".ops").resolve()
    except OSError:
        local_ops_resolved = root / ".ops"
    candidates: list[tuple[Path, str]] = []

    for ops_dir in _resolve_candidate_ops_dirs(root):
        graveyard = ops_dir / "graveyard.jsonl"
        if graveyard.is_file():
            candidates.append((graveyard, "graveyard"))

        graveyard_scars_index = ops_dir / "graveyard_scars_index.json"
        if graveyard_scars_index.is_file():
            candidates.append((graveyard_scars_index, "graveyard"))

        causal_memory = ops_dir / "causal_memory.jsonl"
        if causal_memory.is_file():
            candidates.append((causal_memory, "causal_memory"))

        causal_graveyard = ops_dir / "causal_graveyard.json"
        if causal_graveyard.is_file():
            candidates.append((causal_graveyard, "graveyard"))

        blackboard_g1 = ops_dir / "blackboard_g1.json"
        if blackboard_g1.is_file():
            candidates.append((blackboard_g1, "blackboard"))

        prior_art_pyramid = ops_dir / "research" / "prior_art_pyramid.jsonl"
        if prior_art_pyramid.is_file():
            candidates.append((prior_art_pyramid, "prior_art"))

        for db_rel in (
            Path("fractalpus_stigmergy") / "board.sqlite3",
            Path("stigmergy") / "board.sqlite3",
            Path("pheromones.sqlite3"),
        ):
            db_path = ops_dir / db_rel
            if db_path.is_file():
                candidates.append((db_path, "pheromones"))
            wal_path = db_path.with_name(db_path.name + "-wal")
            if wal_path.is_file():
                candidates.append((wal_path, "pheromones"))

        for pattern in ("scars*.json*", "causal_scars*.json*"):
            for path in sorted(ops_dir.glob(pattern)):
                if path.is_file():
                    candidates.append((path, "scars"))

        smartscripts_dir = ops_dir / "smartscripts"
        if smartscripts_dir.is_dir():
            for path in sorted(smartscripts_dir.rglob("*")):
                if path.is_file() and path.suffix.lower() != ".lock":
                    candidates.append((path, "smartscript"))

        # Only recurse into subdirectories for the local .ops dir; inherited
        # worktree .ops dirs only share top-level graveyard/scar/causal stores.
        if ops_dir != local_ops_resolved:
            continue

        memory_cones_dir = ops_dir / "memory_cones"
        if memory_cones_dir.is_dir():
            for path in sorted(memory_cones_dir.rglob("*")):
                if path.is_file():
                    candidates.append((path, "memory_cone"))
        for pattern in ("memory_cone*.json*", "pheromones*.json*"):
            for path in sorted(ops_dir.glob(pattern)):
                if path.is_file():
                    candidates.append((path, "memory_cone"))

        pheromones_dir = ops_dir / "pheromones"
        if pheromones_dir.is_dir():
            for path in sorted(pheromones_dir.rglob("*")):
                if path.is_file():
                    candidates.append((path, "pheromones"))

        rsi_dir = ops_dir / "rsi"
        if rsi_dir.is_dir():
            for path in sorted(rsi_dir.rglob("*")):
                if path.is_file():
                    candidates.append((path, "rsi"))

        for dirname in ("tablets", "slim_tablets"):
            tdir = ops_dir / dirname
            if tdir.is_dir():
                for path in sorted(tdir.rglob("*")):
                    if path.is_file():
                        candidates.append((path, "tablet"))

    if extra_paths:
        for raw_extra in extra_paths:
            extra = Path(raw_extra)
            if not extra.is_absolute():
                extra = root / extra
            if extra.is_file():
                candidates.append((extra, "custom"))
            elif extra.is_dir():
                for path in sorted(extra.rglob("*")):
                    if path.is_file():
                        candidates.append((path, "custom"))

    deduped: list[tuple[Path, str]] = []
    seen_resolved: set[Path] = set()
    for path, store_kind in candidates:
        try:
            resolved = path.resolve()
        except OSError:
            resolved = path
        if resolved in seen_resolved:
            continue
        seen_resolved.add(resolved)
        deduped.append((path, store_kind))

    deduped.sort(key=lambda item: (str(item[0]), item[1]))
    return deduped


def scan_payload_for_contamination(
    payload: Any,
    fingerprints: Sequence[HoldoutFingerprint],
    *,
    store_kind: str = "memory_write",
    source_label: str = "<in-memory>",
    holdout_seal_sha256: str = "",
    fail_closed: bool = True,
) -> ContaminationScanReport:
    """Scan an in-memory string or JSON-serializable payload for holdout leakage."""
    index = _FingerprintIndex(fingerprints)
    findings: list[ContaminationFinding] = []
    seen_keys: set[tuple[str, str, str, str, str, int | None]] = set()
    if isinstance(payload, str):
        _scan_text_with_json_decoding(
            payload,
            index,
            artifact_path=source_label,
            store_kind=store_kind,
            seen_keys=seen_keys,
            findings=findings,
        )
    else:
        decoded: list[str] = []
        _extract_decoded_strings(payload, decoded)
        for item in decoded:
            _scan_text(
                item,
                index,
                artifact_path=source_label,
                store_kind=store_kind,
                seen_keys=seen_keys,
                findings=findings,
                line_number_override=1,
            )
        fallback_text = json.dumps(
            payload, sort_keys=True, ensure_ascii=False, default=str
        )
        _scan_text(
            fallback_text,
            index,
            artifact_path=source_label,
            store_kind=store_kind,
            seen_keys=seen_keys,
            findings=findings,
            line_number_override=1,
        )

    report = _build_report(
        holdout_seal_sha256=holdout_seal_sha256,
        fingerprints_checked=len(fingerprints),
        artifacts_scanned=1,
        findings=findings,
        scanned_paths=(source_label,),
    )
    if fail_closed and report.findings:
        raise HoldoutContaminationError(report)
    return report


def scan_for_holdout_contamination(
    repo_root: Path | str,
    *,
    clusters: Sequence[Any] | None = None,
    holdout_seal: str | None = None,
    extra_paths: Sequence[Path | str] | None = None,
    fail_closed: bool = True,
) -> ContaminationScanReport:
    """Scan all discovered RSI artifact stores under *repo_root* for holdout leakage."""
    fingerprints = build_holdout_fingerprints(
        clusters=clusters,
        holdout_seal=holdout_seal,
    )

    if clusters is None:
        from fractalpus.crucible_gen4.slim_tablet_bon_solver import (
            HOLDOUT_V2_SEAL_SHA256,
        )

        seal_sha256 = str(holdout_seal or HOLDOUT_V2_SEAL_SHA256)
    else:
        seal_sha256 = str(holdout_seal or _fingerprint_digest(fingerprints))

    targets = discover_rsi_artifact_paths(repo_root, extra_paths=extra_paths)
    index = _FingerprintIndex(fingerprints)
    findings: list[ContaminationFinding] = []
    seen_keys: set[tuple[str, str, str, str, str, int | None]] = set()
    scanned_paths: list[str] = []

    for path, store_kind in targets:
        artifact_label = str(path)
        scanned_paths.append(artifact_label)
        text = path.read_text(encoding="utf-8", errors="replace")
        _scan_text_with_json_decoding(
            text,
            index,
            artifact_path=artifact_label,
            store_kind=store_kind,
            seen_keys=seen_keys,
            findings=findings,
        )

    report = _build_report(
        holdout_seal_sha256=seal_sha256,
        fingerprints_checked=len(fingerprints),
        artifacts_scanned=len(scanned_paths),
        findings=findings,
        scanned_paths=scanned_paths,
    )
    if fail_closed and report.findings:
        raise HoldoutContaminationError(report)
    return report


def verify_clean_holdout_preflight(
    repo_root: Path | str,
    *,
    clusters: Sequence[Any] | None = None,
    holdout_seal: str | None = None,
    extra_paths: Sequence[Path | str] | None = None,
) -> ContaminationScanReport:
    """Fail-closed preflight verification ensuring RSI stores are holdout-clean."""
    return scan_for_holdout_contamination(
        repo_root,
        clusters=clusters,
        holdout_seal=holdout_seal,
        extra_paths=extra_paths,
        fail_closed=True,
    )


def verify_contamination_report_seal(
    report: ContaminationScanReport | Mapping[str, Any],
) -> bool:
    """Verify the canonical SHA-256 receipt seal of a scan report."""
    if isinstance(report, ContaminationScanReport):
        data: Mapping[str, Any] = report.to_dict()
    elif isinstance(report, Mapping):
        data = report
    else:
        return False

    required_keys = (
        "schema_version",
        "status",
        "holdout_seal_sha256",
        "fingerprints_checked",
        "artifacts_scanned",
        "findings",
        "scanned_paths",
        "receipt_sha256",
    )
    if not all(key in data for key in required_keys):
        return False

    recorded_seal = data.get("receipt_sha256")
    if not isinstance(recorded_seal, str) or not recorded_seal:
        return False
    if not isinstance(data.get("findings"), list) or not isinstance(
        data.get("scanned_paths"), list
    ):
        return False

    try:
        recomputed = _compute_receipt_sha256(data)
    except (TypeError, ValueError, KeyError):
        return False

    return hmac.compare_digest(recorded_seal.lower(), recomputed.lower())


__all__ = [
    "CONTAMINATION_GUARD_SCHEMA_VERSION",
    "STATUS_CLEAN",
    "STATUS_CONTAMINATED",
    "ContaminationFinding",
    "ContaminationScanReport",
    "HoldoutContaminationError",
    "HoldoutFingerprint",
    "build_holdout_fingerprints",
    "discover_rsi_artifact_paths",
    "scan_for_holdout_contamination",
    "scan_payload_for_contamination",
    "verify_clean_holdout_preflight",
    "verify_contamination_report_seal",
]
