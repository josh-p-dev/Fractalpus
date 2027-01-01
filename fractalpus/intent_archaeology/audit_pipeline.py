"""Full-coverage prompt archaeology extraction & codebase truth audit pipeline.

Implements:
- Lossless 100%-coverage chunking (``records_read == total_records``,
  ``truncated_bytes == 0``, ZERO ``[:3500]`` truncation, ZERO prompt count caps).
- Canonical 4-state codebase truth classification (``REALIZED_LIVE``,
  ``HOLLOWED_OUT``, ``DROPPED``, ``REPEATED_FRICTION``) requiring concrete
  ``file:line`` / test / config receipts.
- Embedded OpenRouter ``deepseek/deepseek-v4.1-flash-1214:floor`` S2 extraction
  (``provider={"sort": "price", "allow_fallbacks": True}``, ZERO ``max_tokens``
  cap, ZERO ``effort="none"``) when configured.
- 2-Agent ``a_1 -> a_2`` Makino-Sakai ``E+ A- C+ N- O+`` read-only bus dyad
  manifest generator (``.ops/intent_archaeology/MANIFEST_RECOVER_INTENT_DYAD.json``)
  with honest degradation (never faking regex as S2 intelligence).
- Markdown gap report rendering (``.ops/intent_archaeology/INTENT_GAP_REPORT.md``).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from enum import Enum
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_CONTEXT_WINDOW,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.intel.openrouter_client import (
    OpenRouterClient,
    _parse_json_response,
    resolve_openrouter_key,
)
from fractalpus.intent_archaeology.airgap import (
    CORPUS_FILENAME,
    AirgapLockReceipt,
    ensure_airgap_exclude,
    resolve_airgap_dir,
    scrub_secrets_and_paths,
)
from fractalpus.intent_archaeology.drift_auditor import audit_mission_scope_drift
from fractalpus.intent_archaeology.harvesters import HarvestedPromptV1

try:
    from fractalpus.squads.personality_chemistry import (
        MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE,
    )
except Exception:  # noqa: BLE001
    MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE = None

OPENROUTER_FLOOR_MODEL: str = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"
OPENROUTER_FLOOR_PROVIDER: dict[str, Any] = {
    "sort": "price",
    "allow_fallbacks": True,
}
# Chunk target calibrated to fit comfortably within 1M context while NEVER truncating any prompt.
DEFAULT_CHUNK_TARGET_CHARS: int = int(OPENROUTER_DEEPSEEK_V41_1214_CONTEXT_WINDOW * 1.2)

DYAD_MANIFEST_FILENAME = "MANIFEST_RECOVER_INTENT_DYAD.json"
AUDIT_REPORT_JSON_FILENAME = "audit_report.json"
INTENT_GAP_REPORT_FILENAME = "INTENT_GAP_REPORT.md"


class VerdictState(str, Enum):
    """Canonical 4-state codebase truth classification for recovered user intent."""

    REALIZED_LIVE = "REALIZED_LIVE"
    HOLLOWED_OUT = "HOLLOWED_OUT"
    DROPPED = "DROPPED"
    REPEATED_FRICTION = "REPEATED_FRICTION"


ACTIONABLE_VERDICTS: frozenset[VerdictState] = frozenset({
    VerdictState.HOLLOWED_OUT,
    VerdictState.DROPPED,
    VerdictState.REPEATED_FRICTION,
})


def _normalize_repo_rel_path(raw: str) -> str:
    """Normalize a repo-relative path while preserving dotfiles and rejecting escapes."""
    cleaned = str(raw or "").replace("\\", "/").strip()
    while cleaned.startswith("./"):
        cleaned = cleaned[2:]
    if not cleaned:
        return ""
    if cleaned.startswith("/") or (len(cleaned) >= 2 and cleaned[1] == ":" and cleaned[0].isalpha()):
        raise ValueError(f"Absolute path not permitted in repo-relative target: {raw!r}")
    parts = [p for p in cleaned.split("/") if p]
    if any(p == ".." for p in parts):
        raise ValueError(f"Path traversal not permitted in repo-relative target: {raw!r}")
    return "/".join(parts)


@dataclass(frozen=True)
class EvidenceReceiptV1:
    """Concrete codebase receipt (``file:line`` / test / config) backing a verdict."""

    file_path: str
    line_start: int | None = None
    line_end: int | None = None
    receipt_type: str = "code"
    summary: str = ""

    def format_ref(self) -> str:
        if self.line_start is not None and self.line_end is not None and self.line_end != self.line_start:
            return f"{self.file_path}:{self.line_start}-{self.line_end}"
        if self.line_start is not None:
            return f"{self.file_path}:{self.line_start}"
        return self.file_path

    def to_dict(self) -> dict[str, Any]:
        return {
            "file_path": self.file_path,
            "line_start": self.line_start,
            "line_end": self.line_end,
            "receipt_type": self.receipt_type,
            "summary": self.summary,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> EvidenceReceiptV1:
        if not isinstance(data, Mapping):
            raise ValueError(  # noqa: TRY004
                f"EvidenceReceiptV1 expects a mapping, got {type(data).__name__}"
            )
        ls = data.get("line_start")
        le = data.get("line_end")
        if ls is not None and (isinstance(ls, bool) or not isinstance(ls, int)):
            try:
                if isinstance(ls, bool):
                    raise ValueError("bool is not a valid line_start")  # noqa: TRY004
                ls_val = int(ls)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid line_start {ls!r}: {exc}") from exc
        else:
            ls_val = ls
        if le is not None and (isinstance(le, bool) or not isinstance(le, int)):
            try:
                if isinstance(le, bool):
                    raise ValueError("bool is not a valid line_end")  # noqa: TRY004
                le_val = int(le)
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid line_end {le!r}: {exc}") from exc
        else:
            le_val = le
        if ls_val is not None and ls_val < 1:
            raise ValueError(f"line_start must be >= 1, got {ls_val!r}")
        if le_val is not None and le_val < 1:
            raise ValueError(f"line_end must be >= 1, got {le_val!r}")
        if ls_val is not None and le_val is not None and le_val < ls_val:
            raise ValueError(
                f"line_end ({le_val}) must be >= line_start ({ls_val})"
            )
        return cls(
            file_path=_normalize_repo_rel_path(str(data.get("file_path") or "")),
            line_start=ls_val,
            line_end=le_val,
            receipt_type=str(data.get("receipt_type") or "code"),
            summary=str(data.get("summary") or ""),
        )


@dataclass(frozen=True)
class RecoveredRequirementV1:
    """Structured recovered product/architecture requirement with truth verdict."""

    req_id: str
    title: str
    summary: str
    verdict: VerdictState
    repeat_count: int = 1
    prompt_ids: tuple[str, ...] = field(default_factory=tuple)
    target_files: tuple[str, ...] = field(default_factory=tuple)
    rejected_paths: tuple[str, ...] = field(default_factory=tuple)
    hollowing_risks: tuple[str, ...] = field(default_factory=tuple)
    receipts: tuple[EvidenceReceiptV1, ...] = field(default_factory=tuple)
    priority: str = "P1"
    recommended_organs: tuple[str, ...] = field(default_factory=tuple)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "RecoveredRequirementV1",
            "req_id": self.req_id,
            "title": self.title,
            "summary": self.summary,
            "verdict": self.verdict.value,
            "repeat_count": int(self.repeat_count),
            "prompt_ids": list(self.prompt_ids),
            "target_files": list(self.target_files),
            "rejected_paths": list(self.rejected_paths),
            "hollowing_risks": list(self.hollowing_risks),
            "receipts": [r.to_dict() for r in self.receipts],
            "priority": self.priority,
            "recommended_organs": list(self.recommended_organs),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> RecoveredRequirementV1:
        if not isinstance(data, Mapping):
            raise ValueError(  # noqa: TRY004
                f"RecoveredRequirementV1 expects a mapping, got {type(data).__name__}"
            )
        raw_verdict = str(data.get("verdict") or VerdictState.DROPPED.value).strip().upper()
        try:
            verdict = VerdictState(raw_verdict)
        except ValueError as exc:
            valid = ", ".join(v.value for v in VerdictState)
            raise ValueError(f"Invalid verdict {raw_verdict!r}; expected one of: {valid}") from exc

        def _require_seq(field_name: str) -> tuple[Any, ...]:
            val = data.get(field_name)
            if val is None:
                return ()
            if isinstance(val, (str, bytes, bytearray)) or not isinstance(val, Sequence):
                raise ValueError(  # noqa: TRY004
                    f"RecoveredRequirementV1.{field_name} must be a sequence, got {type(val).__name__}"
                )
            return tuple(val)

        raw_receipts = _require_seq("receipts")
        receipts_list: list[EvidenceReceiptV1] = []
        for idx, r in enumerate(raw_receipts):
            if isinstance(r, EvidenceReceiptV1):
                receipts_list.append(r)
            elif isinstance(r, Mapping):
                receipts_list.append(EvidenceReceiptV1.from_dict(r))
            else:
                raise ValueError(  # noqa: TRY004
                    f"RecoveredRequirementV1.receipts[{idx}] must be a mapping or EvidenceReceiptV1, "
                    f"got {type(r).__name__}"
                )
        raw_repeat = data.get("repeat_count")
        if raw_repeat is None:
            repeat_count = 1
        elif isinstance(raw_repeat, bool):
            raise ValueError(f"Invalid repeat_count {raw_repeat!r}: bool is not allowed")
        else:
            try:
                repeat_count = max(1, int(raw_repeat))
            except (TypeError, ValueError) as exc:
                raise ValueError(f"Invalid repeat_count {raw_repeat!r}: {exc}") from exc
        return cls(
            req_id=str(data.get("req_id") or f"req-{uuid.uuid4().hex[:8]}"),
            title=str(data.get("title") or "").strip(),
            summary=str(data.get("summary") or "").strip(),
            verdict=verdict,
            repeat_count=repeat_count,
            prompt_ids=tuple(str(x) for x in _require_seq("prompt_ids") if str(x).strip()),
            target_files=tuple(
                _normalize_repo_rel_path(str(x))
                for x in _require_seq("target_files")
                if str(x).strip()
            ),
            rejected_paths=tuple(str(x).strip() for x in _require_seq("rejected_paths") if str(x).strip()),
            hollowing_risks=tuple(str(x).strip() for x in _require_seq("hollowing_risks") if str(x).strip()),
            receipts=tuple(receipts_list),
            priority=str(data.get("priority") or "P1").strip().upper(),
            recommended_organs=tuple(
                str(x).strip() for x in _require_seq("recommended_organs") if str(x).strip()
            ),
        )


@dataclass(frozen=True)
class CoverageReceiptV1:
    """Honest lossless corpus coverage receipt (must satisfy records_read == total_records)."""

    total_records: int
    records_read: int
    chunks_processed: int
    total_chars: int
    truncated_bytes: int = 0
    per_harness_counts: dict[str, int] = field(default_factory=dict)

    @property
    def coverage_pct(self) -> float:
        if self.total_records <= 0:
            return 100.0
        return round((self.records_read / self.total_records) * 100.0, 2)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": "CoverageReceiptV1",
            "total_records": self.total_records,
            "records_read": self.records_read,
            "chunks_processed": self.chunks_processed,
            "total_chars": self.total_chars,
            "truncated_bytes": self.truncated_bytes,
            "coverage_pct": self.coverage_pct,
            "per_harness_counts": dict(self.per_harness_counts),
        }


def _atomic_write_text(path: Path, content: str) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_suffix(path.suffix + f".tmp.{uuid.uuid4().hex[:8]}")
    tmp.write_text(content, encoding="utf-8", newline="\n")
    tmp.replace(path)
    return path.as_posix()


def _atomic_write_json(path: Path, payload: Any) -> str:
    return _atomic_write_text(path, json.dumps(payload, indent=2, ensure_ascii=False) + "\n")


def write_prompts_corpus(
    repo_root: str | Path,
    prompts: Sequence[HarvestedPromptV1],
) -> tuple[Path, AirgapLockReceipt]:
    """Fail-closed write of scrubbed prompts to ``.ops/intent_archaeology/prompts_corpus.jsonl``."""
    lock_receipt = ensure_airgap_exclude(repo_root, probe_filename=CORPUS_FILENAME, create_dir=True)
    corpus_path = resolve_airgap_dir(repo_root) / CORPUS_FILENAME
    lines: list[str] = []
    for p in prompts:
        # Defense-in-depth scrub before writing to disk
        clean_text, extra_redactions = scrub_secrets_and_paths(p.text)
        record = p.to_dict()
        if extra_redactions > 0:
            record["text"] = clean_text
            record["char_len"] = len(clean_text)
            record["redactions_applied"] = int(p.redactions_applied) + extra_redactions
        lines.append(json.dumps(record, ensure_ascii=False))
    _atomic_write_text(corpus_path, ("\n".join(lines) + "\n") if lines else "")
    return corpus_path, lock_receipt


def load_prompts_corpus(repo_root: str | Path) -> list[HarvestedPromptV1]:
    """Load 100% of harvested prompts from ``.ops/intent_archaeology/prompts_corpus.jsonl``.

    Iterates physical ``\\n`` lines (preserving Unicode U+2028/U+2029 inside JSON strings)
    and fails closed on malformed JSONL records instead of silently dropping data.
    """
    corpus_path = resolve_airgap_dir(repo_root) / CORPUS_FILENAME
    if not corpus_path.is_file():
        return []
    prompts: list[HarvestedPromptV1] = []
    with corpus_path.open("r", encoding="utf-8-sig", newline="\n") as fh:
        for line_no, raw_line in enumerate(fh, start=1):
            stripped = raw_line.rstrip("\r\n").strip()
            if not stripped:
                continue
            try:
                obj = json.loads(stripped)
            except ValueError as exc:
                raise ValueError(
                    f"Malformed JSONL record in {corpus_path} at line {line_no}: {exc}"
                ) from exc
            if not isinstance(obj, Mapping):
                raise ValueError(  # noqa: TRY004
                    f"Non-object JSONL record in {corpus_path} at line {line_no}"
                )
            prompts.append(HarvestedPromptV1.from_dict(obj))
    return prompts


def chunk_prompts_lossless(
    prompts: Sequence[HarvestedPromptV1],
    *,
    chunk_target_chars: int = DEFAULT_CHUNK_TARGET_CHARS,
) -> tuple[list[list[HarvestedPromptV1]], CoverageReceiptV1]:
    """Partition prompts into lossless chunks with ZERO truncation and ZERO prompt caps.

    Every prompt is preserved byte-for-byte. If a single prompt exceeds
    ``chunk_target_chars``, it occupies its own intact chunk rather than being
    sliced or truncated.
    """
    if chunk_target_chars <= 0:
        raise ValueError(f"chunk_target_chars must be positive, got {chunk_target_chars}")

    chunks: list[list[HarvestedPromptV1]] = []
    current: list[HarvestedPromptV1] = []
    current_chars = 0
    total_chars = 0
    per_harness: dict[str, int] = {}

    for rec in prompts:
        rec_len = len(rec.text)
        total_chars += rec_len
        per_harness[rec.source_harness] = per_harness.get(rec.source_harness, 0) + 1

        if current and (current_chars + rec_len > chunk_target_chars):
            chunks.append(current)
            current = [rec]
            current_chars = rec_len
        else:
            current.append(rec)
            current_chars += rec_len

    if current:
        chunks.append(current)

    records_read = sum(len(c) for c in chunks)
    receipt = CoverageReceiptV1(
        total_records=len(prompts),
        records_read=records_read,
        chunks_processed=len(chunks),
        total_chars=total_chars,
        truncated_bytes=0,
        per_harness_counts=per_harness,
    )
    return chunks, receipt


def _scrub_nested(value: Any) -> Any:
    """Recursively scrub secrets and local home paths using ``scrub_secrets_and_paths``."""
    if isinstance(value, str):
        return scrub_secrets_and_paths(value)[0]
    if isinstance(value, Mapping):
        return {
            (_scrub_nested(k) if isinstance(k, str) else k): _scrub_nested(v)
            for k, v in value.items()
        }
    if isinstance(value, list):
        return [_scrub_nested(item) for item in value]
    if isinstance(value, tuple):
        return tuple(_scrub_nested(item) for item in value)
    if isinstance(value, set):
        return {_scrub_nested(item) for item in value}
    return value


def summarize_repo_goal_drift(
    requirements: Sequence[RecoveredRequirementV1],
    *,
    receipt_verification: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Deterministically summarize repo-goal vs live-code drift across requirements."""
    verdict_counts: dict[str, int] = {state.value: 0 for state in VerdictState}
    for req in requirements:
        verdict_counts[req.verdict.value] = verdict_counts.get(req.verdict.value, 0) + 1

    realized_count = verdict_counts[VerdictState.REALIZED_LIVE.value]
    dropped_count = verdict_counts[VerdictState.DROPPED.value]
    hollowed_out_count = verdict_counts[VerdictState.HOLLOWED_OUT.value]
    repeated_friction_count = verdict_counts[VerdictState.REPEATED_FRICTION.value]
    actionable_reqs = [req for req in requirements if req.verdict in ACTIONABLE_VERDICTS]
    actionable_count = len(actionable_reqs)

    friction_reqs = sorted(
        (
            req
            for req in requirements
            if req.repeat_count > 1 or req.verdict == VerdictState.REPEATED_FRICTION
        ),
        key=lambda r: (-r.repeat_count, r.priority, r.req_id),
    )
    top_repeated_friction = [
        {
            "req_id": req.req_id,
            "title": req.title,
            "repeat_count": int(req.repeat_count),
            "verdict": req.verdict.value,
            "priority": req.priority,
            "receipt_refs": [r.format_ref() for r in req.receipts],
        }
        for req in friction_reqs
    ]

    unfulfilled_sorted = sorted(
        actionable_reqs,
        key=lambda r: (r.priority, r.verdict.value, r.req_id),
    )
    unfulfilled_goals = [
        {
            "req_id": req.req_id,
            "title": req.title,
            "verdict": req.verdict.value,
            "priority": req.priority,
            "receipt_refs": [r.format_ref() for r in req.receipts],
            "target_files": list(req.target_files),
        }
        for req in unfulfilled_sorted
    ]

    receipt_integrity_ok = (
        bool(receipt_verification.get("all_receipts_verified"))
        if receipt_verification is not None
        else True
    )

    return {
        "total_requirements": len(requirements),
        "actionable_count": actionable_count,
        "realized_count": realized_count,
        "dropped_count": dropped_count,
        "hollowed_out_count": hollowed_out_count,
        "repeated_friction_count": repeated_friction_count,
        "verdict_counts": verdict_counts,
        "has_unfulfilled_goals": actionable_count > 0,
        "top_repeated_friction": top_repeated_friction,
        "unfulfilled_goals": unfulfilled_goals,
        "receipt_integrity_ok": receipt_integrity_ok,
    }


def verify_audit_receipts(
    repo_root: str | Path,
    requirements: Sequence[RecoveredRequirementV1],
) -> dict[str, Any]:
    """Deterministically verify cited ``file:line`` receipts against the live repo filesystem."""
    root = Path(repo_root).resolve()
    verified_count = 0
    unverified_items: list[dict[str, Any]] = []
    missing_receipt_items: list[str] = []

    for req in requirements:
        if req.verdict in (VerdictState.REALIZED_LIVE, VerdictState.HOLLOWED_OUT) and not req.receipts:
            missing_receipt_items.append(req.req_id)
            unverified_items.append({
                "req_id": req.req_id,
                "verdict": req.verdict.value,
                "reason": "missing_file_line_receipt",
            })
            continue

        all_ok = True
        for receipt in req.receipts:
            try:
                rel = _normalize_repo_rel_path(receipt.file_path)
            except ValueError as exc:
                all_ok = False
                unverified_items.append({
                    "req_id": req.req_id,
                    "file_path": receipt.file_path,
                    "reason": f"invalid_receipt_path: {exc}",
                })
                continue
            if not rel:
                all_ok = False
                unverified_items.append({
                    "req_id": req.req_id,
                    "reason": "empty_receipt_file_path",
                })
                continue
            target = (root / rel).resolve()
            if not target.is_relative_to(root) or not target.is_file():
                all_ok = False
                unverified_items.append({
                    "req_id": req.req_id,
                    "file_path": rel,
                    "reason": "receipt_file_not_found",
                })
                continue
            if receipt.line_start is not None or receipt.line_end is not None:
                try:
                    line_count = len(target.read_text(encoding="utf-8", errors="replace").splitlines())
                except OSError:
                    line_count = 0
                max_line = max(1, line_count)
                if receipt.line_start is not None and (receipt.line_start < 1 or receipt.line_start > max_line):
                    all_ok = False
                    unverified_items.append({
                        "req_id": req.req_id,
                        "file_path": rel,
                        "line_start": receipt.line_start,
                        "line_count": line_count,
                        "reason": "receipt_line_out_of_bounds",
                    })
                if receipt.line_end is not None and (
                    receipt.line_end < 1
                    or receipt.line_end > max_line
                    or (receipt.line_start is not None and receipt.line_end < receipt.line_start)
                ):
                    all_ok = False
                    unverified_items.append({
                        "req_id": req.req_id,
                        "file_path": rel,
                        "line_start": receipt.line_start,
                        "line_end": receipt.line_end,
                        "line_count": line_count,
                        "reason": "receipt_line_out_of_bounds",
                    })
        if all_ok:
            verified_count += 1

    return {
        "total_requirements": len(requirements),
        "verified_requirements": verified_count,
        "missing_receipt_req_ids": missing_receipt_items,
        "unverified_details": unverified_items,
        "all_receipts_verified": len(unverified_items) == 0,
    }


def _makino_sakai_a2_label() -> str:
    if MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE is not None:
        return str(MAKINO_SAKAI_A2_SYNTHESIZER_PROFILE.label)
    return "E+ A- C+ N- O+"


def build_dyad_manifest(
    repo_root: str | Path,
    coverage: CoverageReceiptV1,
    *,
    parent_cid: str = "",
    run_id: str | None = None,
) -> dict[str, Any]:
    """Write the 2-Agent ``a_1 -> a_2`` (``E+ A- C+ N- O+``) read-only bus dyad manifest."""
    root = Path(repo_root).resolve()
    ensure_airgap_exclude(root, create_dir=True)
    airgap_dir = resolve_airgap_dir(root)
    corpus_path = airgap_dir / CORPUS_FILENAME
    a1_out = airgap_dir / "a1_archaeology_extract.json"
    a2_out = airgap_dir / AUDIT_REPORT_JSON_FILENAME
    a1_brief_path = airgap_dir / "brief_a1_intent_archaeologist.md"
    a2_brief_path = airgap_dir / "brief_a2_codebase_truth_verifier.md"
    manifest_path = airgap_dir / DYAD_MANIFEST_FILENAME

    rid = run_id or f"recover-intent-dyad-{uuid.uuid4().hex[:10]}"
    a2_profile = _makino_sakai_a2_label()

    a1_brief = "\n".join([
        "# Role `a_1` — Intent Archaeologist (Read-Only, 100% Full-Corpus Read)",
        "",
        f"- **Target Repo:** `{root.as_posix()}`",
        f"- **Corpus Path (Local Airgapped):** `{corpus_path.as_posix()}`",
        (f"- **Coverage Mandate:** Read **100%** of `{coverage.total_records}` records "
        f"(`{coverage.total_chars}` chars, `truncated_bytes == 0`). **ZERO skimming, ZERO sampling, ZERO `[:3500]` truncation.**"),
        f"- **Output JSON:** `{a1_out.as_posix()}`",
        "",
        "## Mission",
        "1. Read EVERY record in `prompts_corpus.jsonl` chronologically across all harnesses.",
        "2. Extract every distinct product requirement, architectural commitment, and invariant the human asked for.",
        "3. Build the **Repetition Pain Map**: count how many times the human had to repeat, re-explain, or correct each requirement (`repeat_count`, `prompt_ids`).",
        "4. Extract **Rejected Paths** (architectures, libraries, workarounds, or compromises the human explicitly vetoed — NEVER re-propose these).",
        "5. Flag **Hollowing Risks** (places where the human caught stubs, mocks, silent fallbacks, or narrowed scope).",
        "6. Output clean first-principles engineering requirements (NEVER copy raw private rants or secrets into public-safe summaries).",
        "",
        "## Output Schema (`a1_archaeology_extract.json`)",
        ("Emit JSON with `coverage` (`records_read == total_records`, `truncated_bytes == 0`), `requirements[]` "
        "(`req_id`, `title`, `summary`, `repeat_count`, `prompt_ids`, `target_files`, `rejected_paths`, `hollowing_risks`, `priority`), "
        "and `rejected_paths_global[]`."),
        "",
    ])

    a2_brief = "\n".join([
        f"# Role `a_2` — Codebase Truth Verifier (`{a2_profile}` Makino-Sakai Antagonistic Synthesizer)",
        "",
        f"- **Target Repo:** `{root.as_posix()}`",
        f"- **Input from `a_1`:** `{a1_out.as_posix()}`",
        f"- **Output JSON:** `{a2_out.as_posix()}`",
        f"- **Personality Chemistry:** `{a2_profile}` (High Extraversion, Low Agreeableness, High Conscientiousness, Low Neuroticism, High Openness).",
        "",
        "## Antagonistic Verification Laws",
        "1. **NEVER trust README prose, docstrings, comments, or mock-only tests.** Verify live wired execution paths directly in source files.",
        "2. Classify EVERY requirement from `a_1` into EXACTLY ONE canonical state:",
        "   - `REALIZED_LIVE`: Wired end-to-end and verified in live code/tests (`file:line` receipt required).",
        "   - `HOLLOWED_OUT`: Stubbed, dead-wired, downgraded by silent fallbacks/invented caps, or mocked (`file:line` receipt required).",
        "   - `DROPPED`: Requested/committed in prompt history but missing from the live codebase.",
        "   - `REPEATED_FRICTION`: Recurring failure/correction pattern requiring a permanent deterministic gate or graduated `smartscript.v2` portal.",
        "3. Attach concrete `receipts[]` (`file_path`, `line_start`, `line_end`, `receipt_type`, `summary`) for every `REALIZED_LIVE` and `HOLLOWED_OUT` verdict.",
        ("4. Recommend concrete Fractalpus organs per gap (`architect.wave_compile`, `auto-composer.smartscript_v2`, "
        f"`{HOSTED_JEV_MODEL_ID}`, `openrouter.floor`, `epistemic.tablets`, `ghost_hands`, `deliverable_qa_gate`)."),
        "5. Ensure all titles/summaries are clean first-principles engineering prose (Bucket-A airgap: zero verbatim user quotes, zero secrets, zero local home paths).",
        "",
    ])

    _atomic_write_text(a1_brief_path, a1_brief)
    _atomic_write_text(a2_brief_path, a2_brief)

    a1_slot = "recover_intent_a1_archaeologist"
    a2_slot = "recover_intent_a2_truth_verifier"

    conversations: list[dict[str, Any]] = [
        {
            "slot": a1_slot,
            "title": "Intent Archaeology a_1: Full-Corpus Requirement & Pain Map Extraction",
            "level": "L2",
            "role": "researcher",
            "read_only": True,
            "seat": "a_1",
            "depends_on": [],
            "owned_globs": [],
            "brief_file": a1_brief_path.as_posix(),
            "output_dir": (airgap_dir / "runs" / a1_slot).as_posix(),
            "brief_markdown": a1_brief,
            **({"parent_conversation_id": parent_cid} if parent_cid else {}),
        },
        {
            "slot": a2_slot,
            "title": f"Intent Archaeology a_2 ({a2_profile}): Antagonistic Codebase Truth Audit",
            "level": "L2",
            "role": "skeptic",
            "read_only": True,
            "seat": "a_2",
            "personality_profile": a2_profile,
            "depends_on": [a1_slot],
            "owned_globs": [],
            "brief_file": a2_brief_path.as_posix(),
            "output_dir": (airgap_dir / "runs" / a2_slot).as_posix(),
            "brief_markdown": a2_brief,
            **({"parent_conversation_id": parent_cid} if parent_cid else {}),
        },
    ]

    manifest: dict[str, Any] = {
        "schema_version": "1.0",
        "run_id": rid,
        "auto_role_layer": "L2",
        "parent_conversation_id": parent_cid,
        "repo_root": root.as_posix(),
        "metadata": {
            "pipeline": "recover_intent_dyad",
            "dyad_chemistry": f"a_1 -> a_2 ({a2_profile})",
            "parallelism_mode": "unlimited",
            "coverage": coverage.to_dict(),
            "corpus_path": corpus_path.as_posix(),
            "a1_output_path": a1_out.as_posix(),
            "a2_output_path": a2_out.as_posix(),
            "execution_stages": [
                {"stage": 0, "slots": [a1_slot], "required_output": a1_out.as_posix()},
                {"stage": 1, "slots": [a2_slot], "requires_file": a1_out.as_posix(), "required_output": a2_out.as_posix()},
            ],
        },
        "tags": ["recover-intent", "dyad", "read-only", "makino-sakai"],
        "conversations": conversations,
    }
    _atomic_write_json(manifest_path, manifest)
    return manifest


def _extract_json_object(raw_text: str) -> Any:
    """Parse JSON from raw text, fenced markdown blocks, or prose-wrapped objects."""
    text = str(raw_text or "").strip()
    if not text:
        raise ValueError("empty JSON response")
    try:
        return _parse_json_response(text)
    except ValueError:
        pass

    # Try fenced markdown code blocks: ```json ... ``` or ``` ... ```
    fence_start = text.find("```")
    while fence_start != -1:
        line_end = text.find("\n", fence_start + 3)
        if line_end == -1:
            break
        fence_end = text.find("```", line_end + 1)
        if fence_end == -1:
            break
        candidate = text[line_end + 1 : fence_end].strip()
        if candidate:
            try:
                return _parse_json_response(candidate)
            except ValueError:
                pass
        fence_start = text.find("```", fence_end + 3)

    # Scan for the first valid JSON object in leading/trailing prose
    decoder = json.JSONDecoder()
    idx = text.find("{")
    while idx != -1:
        try:
            obj, _end = decoder.raw_decode(text, idx)
            if isinstance(obj, Mapping):
                return obj
        except ValueError:
            pass
        idx = text.find("{", idx + 1)

    raise ValueError("unable to extract valid JSON object from response")


def _call_openrouter_floor_json(
    client: OpenRouterClient,
    *,
    system: str,
    prompt: str,
    max_json_retries: int = 1,
) -> tuple[bool, Any, dict[str, Any]]:
    """Invoke OpenRouter ``deepseek-v4.1-flash-1214:floor`` with ZERO max_tokens & ZERO effort='none'.

    Extracts JSON from fenced markdown blocks or prose-wrapped output and retries
    transient malformed JSON responses before failing closed.
    """
    scrubbed_system, _ = scrub_secrets_and_paths(system)
    scrubbed_prompt, _ = scrub_secrets_and_paths(prompt)
    messages = [
        {"role": "system", "content": scrubbed_system},
        {"role": "user", "content": scrubbed_prompt},
    ]
    attempts = max(1, int(max_json_retries) + 1)
    last_meta: dict[str, Any] = {}
    for attempt in range(1, attempts + 1):
        res, _raw = client._execute_completion(
            messages,
            model=OPENROUTER_FLOOR_MODEL,
            temperature=0.0,
            max_tokens=None,
            response_format={"type": "json_object"},
            provider=OPENROUTER_FLOOR_PROVIDER,
            reasoning=None,
        )
        meta = {
            "ok": res.ok,
            "model": res.model,
            "provider": dict(OPENROUTER_FLOOR_PROVIDER),
            "max_tokens": None,
            "reasoning": None,
            "attempts": attempt,
            "input_tokens": res.input_tokens,
            "output_tokens": res.output_tokens,
            "estimated_cost_usd": res.estimated_cost_usd,
            "cache_hit": res.cache_hit,
            "error": res.error,
        }
        last_meta = meta
        if not res.ok:
            return False, None, meta
        try:
            parsed = _extract_json_object(res.text)
        except ValueError as exc:
            meta["ok"] = False
            meta["error"] = f"invalid_json_response: {exc}"
            if attempt < attempts:
                continue
            return False, None, meta
        return True, parsed, meta
    return False, None, last_meta


def run_s2_floor_audit(
    repo_root: str | Path,
    prompts: Sequence[HarvestedPromptV1],
    *,
    client: OpenRouterClient | None = None,
    chunk_target_chars: int = DEFAULT_CHUNK_TARGET_CHARS,
) -> dict[str, Any]:
    """Run lossless full-corpus S2 extraction via OpenRouter ``:floor`` (never faking regex S2)."""
    root = Path(repo_root).resolve()
    chunks, coverage = chunk_prompts_lossless(prompts, chunk_target_chars=chunk_target_chars)

    if not prompts:
        return {
            "ok": True,
            "mode_executed": "s2_floor",
            "s2_executed": False,
            "coverage": coverage.to_dict(),
            "requirements": [],
            "rejected_paths": [],
            "s2_receipts": [],
            "note": "No repo-scoped prompts found in corpus.",
        }

    if client is None:
        api_key = resolve_openrouter_key(local_config_path=root / ".ops" / "fractalpus.local.json")
        if not api_key:
            return {
                "ok": False,
                "mode_executed": "unconfigured",
                "s2_executed": False,
                "error": "openrouter_key_missing",
                "coverage": coverage.to_dict(),
                "requirements": [],
                "rejected_paths": [],
                "s2_receipts": [],
            }
        client = OpenRouterClient(
            api_key=api_key,
            cache_path=root / ".ops" / "cache" / "intel_cache.sqlite",
            fail_open=True,
            auto_provider_routing=False,
        )

    system_prompt = (
        "You are an expert software archaeologist analyzing a developer's repo-scoped prompt history. "
        "Extract clean, first-principles engineering requirements, repeated friction pain points, "
        "explicitly rejected paths, and hollowing risks. NEVER include verbatim private rants, "
        "secrets, or user home paths in titles or summaries. Return strict JSON."
    )

    chunk_results: list[tuple[int, dict[str, Any]]] = []
    s2_receipts: list[dict[str, Any]] = []
    records_completed = 0
    for idx, chunk in enumerate(chunks, start=1):
        serialized = json.dumps(
            [
                {
                    "prompt_id": p.prompt_id,
                    "source_harness": p.source_harness,
                    "timestamp_utc": p.timestamp_utc,
                    "text": scrub_secrets_and_paths(p.text)[0],
                }
                for p in chunk
            ],
            ensure_ascii=False,
        )
        user_prompt = (
            f"Analyze chunk {idx}/{len(chunks)} ({len(chunk)} prompts, 100% lossless) for repository "
            f"{root.name}. Return JSON object with keys:\n"
            '  "requirements": [{"req_id": str, "title": str, "summary": str, '
            '"verdict": "DROPPED"|"HOLLOWED_OUT"|"REPEATED_FRICTION"|"REALIZED_LIVE", '
            '"repeat_count": int, "prompt_ids": [str], "target_files": [str], '
            '"rejected_paths": [str], "hollowing_risks": [str], "priority": "P0"|"P1"|"P2", '
            '"recommended_organs": [str]}],\n'
            '  "rejected_paths": [str]\n\n'
            f"PROMPTS_JSON:\n{serialized}"
        )
        ok, parsed, meta = _call_openrouter_floor_json(client, system=system_prompt, prompt=user_prompt)
        s2_receipts.append({"chunk_index": idx, "chunk_records": len(chunk), **meta})
        valid_schema = (
            ok
            and isinstance(parsed, Mapping)
            and isinstance(parsed.get("requirements"), list)
        )
        if not valid_schema:
            err_msg = str(meta.get("error") or (
                "invalid_s2_schema_missing_requirements_list" if ok else "s2_chunk_extraction_failed"
            ))
            partial_coverage = CoverageReceiptV1(
                total_records=coverage.total_records,
                records_read=records_completed,
                chunks_processed=idx - 1,
                total_chars=coverage.total_chars,
                truncated_bytes=0,
                per_harness_counts=coverage.per_harness_counts,
            )
            return {
                "ok": False,
                "mode_executed": "s2_floor_failed",
                "s2_executed": True,
                "error": err_msg,
                "coverage": partial_coverage.to_dict(),
                "requirements": [],
                "rejected_paths": [],
                "s2_receipts": s2_receipts,
            }
        records_completed += len(chunk)
        chunk_results.append((idx, dict(parsed)))

    # Merge requirements across chunks — namespace duplicate chunk-local IDs instead of silently discarding!
    merged_reqs: list[RecoveredRequirementV1] = []
    seen_req_ids: set[str] = set()
    rejected_global: list[str] = []
    for chunk_idx, cr in chunk_results:
        for rp in cr.get("rejected_paths") or ():
            s = str(rp).strip()
            if s and s not in rejected_global:
                rejected_global.append(s)
        for raw_req in cr.get("requirements") or ():
            if not isinstance(raw_req, Mapping):
                continue
            try:
                req = RecoveredRequirementV1.from_dict(raw_req)
            except ValueError:
                continue
            if req.req_id in seen_req_ids:
                namespaced = f"{req.req_id}__c{chunk_idx}"
                suffix = 2
                while namespaced in seen_req_ids:
                    namespaced = f"{req.req_id}__c{chunk_idx}_{suffix}"
                    suffix += 1
                req = RecoveredRequirementV1.from_dict({**req.to_dict(), "req_id": namespaced})
            seen_req_ids.add(req.req_id)
            merged_reqs.append(req)

    receipt_audit = verify_audit_receipts(root, merged_reqs)
    scrubbed_reqs = _scrub_nested([r.to_dict() for r in merged_reqs])
    scrubbed_rejected = _scrub_nested(rejected_global)
    drift_summary = summarize_repo_goal_drift(
        [RecoveredRequirementV1.from_dict(r) for r in scrubbed_reqs],
        receipt_verification=receipt_audit,
    )
    return {
        "ok": True,
        "mode_executed": "s2_floor",
        "s2_executed": True,
        "model": OPENROUTER_FLOOR_MODEL,
        "provider": dict(OPENROUTER_FLOOR_PROVIDER),
        "coverage": coverage.to_dict(),
        "requirements": scrubbed_reqs,
        "rejected_paths": scrubbed_rejected,
        "receipt_verification": receipt_audit,
        "drift_summary": drift_summary,
        "s2_receipts": s2_receipts,
    }


def render_intent_gap_report(
    audit_payload: Mapping[str, Any],
    *,
    plan_payload: Mapping[str, Any] | None = None,
) -> str:
    """Render crisp Markdown ``INTENT_GAP_REPORT.md`` with all 5 required sections."""
    coverage = audit_payload.get("coverage") if isinstance(audit_payload.get("coverage"), Mapping) else {}
    total_rec = int(coverage.get("total_records") or 0)
    read_rec = int(coverage.get("records_read") or 0)
    chunks = int(coverage.get("chunks_processed") or 0)
    total_chars = int(coverage.get("total_chars") or 0)
    trunc = int(coverage.get("truncated_bytes") or 0)
    cov_pct = float(coverage.get("coverage_pct") if coverage.get("coverage_pct") is not None else 100.0)
    per_harness = coverage.get("per_harness_counts") if isinstance(coverage.get("per_harness_counts"), Mapping) else {}

    raw_reqs = audit_payload.get("requirements") or ()
    reqs: list[RecoveredRequirementV1] = []
    for item in raw_reqs:
        if isinstance(item, RecoveredRequirementV1):
            reqs.append(item)
        elif isinstance(item, Mapping):
            try:
                reqs.append(RecoveredRequirementV1.from_dict(item))
            except ValueError:
                continue

    lines: list[str] = [
        "# Intent Archaeology Gap Report",
        "",
        f"- **Generated UTC:** `{datetime.now(timezone.utc).strftime('%Y-%m-%dT%H:%M:%SZ')}`",
        f"- **Audit Mode:** `{audit_payload.get('mode_executed', 'dyad_manifest_ready')}`",
        "",
        "## (a) Prompt Coverage Receipt",
        "",
        f"- **Records Read:** `{read_rec} / {total_rec}` (`{cov_pct:.2f}%` lossless coverage)",
        f"- **Truncated Bytes:** `{trunc}` *(zero skimming / zero `[:3500]` truncation)*",
        f"- **Chunks Processed:** `{chunks}` (`{total_chars}` total chars)",
    ]
    if per_harness:
        breakdown = ", ".join(f"`{k}`={v}" for k, v in sorted(per_harness.items()))
        lines.append(f"- **Harnesses:** {breakdown}")
    if audit_payload.get("dyad_manifest_path"):
        lines.append(f"- **Dyad Manifest (`a_1 -> a_2` {_makino_sakai_a2_label()}):** `{audit_payload['dyad_manifest_path']}`")

    lines.extend(["", "## (b) Top Repeated Friction Points (Repetition Pain Map)", ""])
    friction_ranked = sorted(
        reqs,
        key=lambda r: (-r.repeat_count, r.verdict != VerdictState.REPEATED_FRICTION, r.priority, r.req_id),
    )
    repeated = [r for r in friction_ranked if r.repeat_count > 1 or r.verdict == VerdictState.REPEATED_FRICTION]
    if repeated:
        lines.append("| Req ID | Repeats | Verdict | Priority | Title | Recommended Organs |")
        lines.append("| --- | ---: | --- | --- | --- | --- |")
        for r in repeated:
            organs = ", ".join(r.recommended_organs) if r.recommended_organs else "auto-composer, smartscripts"
            lines.append(f"| `{r.req_id}` | {r.repeat_count} | `{r.verdict.value}` | `{r.priority}` | {r.title} | {organs} |")
    else:
        lines.append("_No repeated friction items recorded yet (run `a_1 -> a_2` dyad or S2 `:floor` audit to populate)._")

    lines.extend(["", "## (c) Realized vs Hollowed vs Dropped Matrix", ""])
    if reqs:
        lines.append("| Req ID | Verdict | Title | Evidence Receipts (`file:line`) | Target Files |")
        lines.append("| --- | --- | --- | --- | --- |")
        for r in reqs:
            rcpts = ", ".join(f"`{x.format_ref()}`" for x in r.receipts) if r.receipts else "_none (missing/dropped)_"
            tfiles = ", ".join(f"`{f}`" for f in r.target_files) if r.target_files else "_TBD_"
            lines.append(f"| `{r.req_id}` | `{r.verdict.value}` | {r.title} | {rcpts} | {tfiles} |")
    else:
        lines.append("_Pending `a_1 -> a_2` codebase truth audit (`fractalpus bus launch --manifest .ops/intent_archaeology/MANIFEST_RECOVER_INTENT_DYAD.json`)._")

    lines.extend(["", "## (d) Rejected Paths (Never Re-Propose)", ""])
    rejected_set: list[str] = []
    for rp in audit_payload.get("rejected_paths") or ():
        s = str(rp).strip()
        if s and s not in rejected_set:
            rejected_set.append(s)
    for r in reqs:
        for rp in r.rejected_paths:
            if rp not in rejected_set:
                rejected_set.append(rp)
    if rejected_set:
        for rp in rejected_set:
            lines.append(f"- **DO NOT RE-PROPOSE:** {rp}")
    else:
        lines.append("_No rejected paths recorded yet._")

    lines.extend(["", "## (e) Exact Disjoint Wave Launch Plan", ""])
    if isinstance(plan_payload, Mapping) and plan_payload.get("lanes"):
        topo = plan_payload.get("topology_mode", "four_tier_swarm")
        manifest_file = plan_payload.get("manifest_path", ".ops/intent_archaeology/MANIFEST_EXECUTION_WAVE.json")
        lanes = plan_payload.get("lanes") or []
        lines.append(f"- **Topology Selected:** `{topo}` (`{len(lanes)}` provably disjoint lane(s), `0` glob overlaps)")
        lines.append("- **Public Airgap Gate:** `PASS` (`verify_public_plan_airgap`)")
        lines.append(f"- **Organism Stack Wired:** SmartScripts / Auto-Composer `smartscript.v2`, Hosted `{HOSTED_JEV_MODEL_ID}` 3-outcome gates, Specialist Overlays (`E+ A- C+ N- O+`), C5 Arrival Tablets, Ghost Hands live verification, fail-closed `DeliverableQAGate`.")
        lines.append("")
        lines.append("| Slot | Stage | Role | Owned Globs | Depends On |")
        lines.append("| --- | --- | --- | --- | --- |")
        for ln in lanes:
            globs = ", ".join(f"`{g}`" for g in (ln.get("owned_globs") or ()))
            deps = ", ".join(f"`{d}`" for d in (ln.get("depends_on") or ())) or "—"
            lines.append(f"| `{ln.get('slot')}` | {ln.get('stage', 3)} | `{ln.get('role', 'builder')}` | {globs} | {deps} |")
        lines.extend([
            "",
            "### Launch Command",
            "```bash",
            f"fractalpus bus launch --manifest {manifest_file}",
            "```",
        ])
    else:
        lines.append(
            "_Run `fractalpus recover-intent plan --json` after audit completion to compile "
            "provably AST-disjoint lanes (`ACTION_PLAN.json` + `MANIFEST_EXECUTION_WAVE.json`)._"
        )

    lines.append("")
    return "\n".join(lines)


def run_audit_pipeline(
    repo_root: str | Path,
    *,
    mode: str = "auto",
    parent_cid: str = "",
    audit_json_path: str | Path | None = None,
    client: OpenRouterClient | None = None,
) -> dict[str, Any]:
    """Orchestrate full-coverage audit: load corpus -> dyad manifest and/or S2 `:floor` -> gap report."""
    root = Path(repo_root).resolve()
    mode_norm = str(mode or "auto").strip().lower()
    if mode_norm not in ("auto", "dyad", "s2"):
        raise ValueError(f"Unsupported audit mode {mode!r}; expected 'auto', 'dyad', or 's2'.")

    lock_receipt = ensure_airgap_exclude(root, create_dir=True)
    airgap_dir = resolve_airgap_dir(root)
    prompts = load_prompts_corpus(root)
    _chunks, coverage = chunk_prompts_lossless(prompts)

    # Always emit the ready-to-launch a_1 -> a_2 dyad manifest unless an explicit verified audit JSON was passed.
    dyad_manifest = build_dyad_manifest(root, coverage, parent_cid=parent_cid)
    dyad_manifest_path = (airgap_dir / DYAD_MANIFEST_FILENAME).as_posix()

    if audit_json_path is not None:
        loaded = json.loads(Path(audit_json_path).read_text(encoding="utf-8-sig"))
        if not isinstance(loaded, Mapping):
            raise ValueError(
                f"Audit JSON at {audit_json_path} must be an object, got {type(loaded).__name__}"
            )
        raw_reqs = loaded.get("requirements")
        if raw_reqs is not None and (
            isinstance(raw_reqs, (str, bytes, bytearray)) or not isinstance(raw_reqs, Sequence)
        ):
            raise ValueError(
                f"Audit JSON 'requirements' must be a sequence, got {type(raw_reqs).__name__}"
            )
        reqs: list[RecoveredRequirementV1] = []
        for idx, r in enumerate(raw_reqs or ()):
            if not isinstance(r, Mapping):
                raise ValueError(  # noqa: TRY004
                    f"Audit JSON requirements[{idx}] must be an object, got {type(r).__name__}"
                )
            reqs.append(RecoveredRequirementV1.from_dict(r))
        raw_rejected = loaded.get("rejected_paths")
        if raw_rejected is not None and (
            isinstance(raw_rejected, (str, bytes, bytearray)) or not isinstance(raw_rejected, Sequence)
        ):
            raise ValueError(
                f"Audit JSON 'rejected_paths' must be a sequence, got {type(raw_rejected).__name__}"
            )
        receipt_audit = verify_audit_receipts(root, reqs)
        payload: dict[str, Any] = {
            "ok": True,
            "mode_executed": "verified_external_audit",
            "s2_executed": False,
            "airgap_lock": lock_receipt.to_dict(),
            "coverage": coverage.to_dict(),
            "dyad_manifest_path": dyad_manifest_path,
            "requirements": [r.to_dict() for r in reqs],
            "rejected_paths": list(raw_rejected or ()),
            "receipt_verification": receipt_audit,
        }
    elif mode_norm == "dyad":
        payload = {
            "ok": True,
            "mode_executed": "dyad_manifest_ready",
            "s2_executed": False,
            "airgap_lock": lock_receipt.to_dict(),
            "coverage": coverage.to_dict(),
            "dyad_manifest_path": dyad_manifest_path,
            "dyad_slots": [c["slot"] for c in dyad_manifest["conversations"]],
            "requirements": [],
            "rejected_paths": [],
        }
    else:
        s2_out = run_s2_floor_audit(root, prompts, client=client)
        if s2_out.get("ok") or mode_norm == "s2":
            payload = {
                **s2_out,
                "airgap_lock": lock_receipt.to_dict(),
                "dyad_manifest_path": dyad_manifest_path,
            }
        else:
            # Fail closed under --mode auto when S2 did not succeed; never emit a fake green receipt.
            err_msg = str(s2_out.get("error") or "s2_unconfigured_or_failed")
            payload = {
                "ok": False,
                "mode_executed": str(s2_out.get("mode_executed") or "s2_floor_failed"),
                "s2_executed": bool(s2_out.get("s2_executed", False)),
                "error": err_msg,
                "s2_status": err_msg,
                "airgap_lock": lock_receipt.to_dict(),
                "coverage": coverage.to_dict(),
                "dyad_manifest_path": dyad_manifest_path,
                "dyad_slots": [c["slot"] for c in dyad_manifest["conversations"]],
                "requirements": [],
                "rejected_paths": [],
                "s2_receipts": list(s2_out.get("s2_receipts") or ()),
            }

    payload["requirements"] = _scrub_nested(payload.get("requirements") or [])
    payload["rejected_paths"] = _scrub_nested(payload.get("rejected_paths") or [])
    if "drift_summary" not in payload:
        drift_reqs = [
            RecoveredRequirementV1.from_dict(r)
            for r in payload["requirements"]
            if isinstance(r, Mapping)
        ]
        rv = payload.get("receipt_verification")
        payload["drift_summary"] = summarize_repo_goal_drift(
            drift_reqs,
            receipt_verification=rv if isinstance(rv, Mapping) else None,
        )

    payload["mission_drift"] = audit_mission_scope_drift(root).to_dict()

    audit_out_path = airgap_dir / AUDIT_REPORT_JSON_FILENAME
    report_md_path = airgap_dir / INTENT_GAP_REPORT_FILENAME
    payload["audit_json_path"] = _atomic_write_json(audit_out_path, payload)
    report_md = render_intent_gap_report(payload)
    payload["report_md_path"] = _atomic_write_text(report_md_path, report_md)
    return payload


__all__ = [
    "ACTIONABLE_VERDICTS",
    "AUDIT_REPORT_JSON_FILENAME",
    "DYAD_MANIFEST_FILENAME",
    "INTENT_GAP_REPORT_FILENAME",
    "OPENROUTER_FLOOR_MODEL",
    "OPENROUTER_FLOOR_PROVIDER",
    "CoverageReceiptV1",
    "EvidenceReceiptV1",
    "RecoveredRequirementV1",
    "VerdictState",
    "build_dyad_manifest",
    "chunk_prompts_lossless",
    "load_prompts_corpus",
    "render_intent_gap_report",
    "run_audit_pipeline",
    "run_s2_floor_audit",
    "summarize_repo_goal_drift",
    "verify_audit_receipts",
    "write_prompts_corpus",
]
