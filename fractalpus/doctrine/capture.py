"""Incremental 3-gear doctrine capture pipeline (System-0 / hosted Jev S1 / uncapped S2).

Captures new philosophical and architectural principles from repo-scoped human
prompts into airgapped local candidate files under ``.ops/intent_archaeology/``:
- System-0 ONLY handles exact formal/lexical/structural operations:
  incremental prompt harvesting, cursor tracking, lossless coverage receipts,
  1M-context repo snapshot assembly, schema validation, fail-closed airgap
  verification, and atomic writes under ``.ops/intent_archaeology/``.
- System-1 (hosted ``jev-1.16.0`` via ``fractalpus.jev_adapter``) performs
  semantic detection and deduplication against existing ``docs/DOCTRINE.json``.
- System-2 (uncapped OpenRouter ``deepseek/deepseek-v4.1-flash-1214:floor`` via
  ``OpenRouterClient`` with ``provider={"sort": "price", "allow_fallbacks": True}``,
  SHA-256 disk cache, and ZERO ``max_tokens`` cap) synthesizes public-safe
  ``DoctrinePrincipleV1`` candidates including all 3 ARMOR anti-flattening
  fields: ``generator_reasoning``, ``known_flattening_modes``, and
  ``constituent_channel``.

ZERO regex/keyword doctrine detection or deduplication fallback exists anywhere
in this module. If intelligence credentials are unavailable and no clients are
injected, capture reports ``status="intelligence_unavailable"`` honestly.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import os
import subprocess
import tempfile
import time
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.intel.openrouter_client import (
    DEFAULT_CACHE_REL_PATH,
    OpenRouterClient,
    _parse_json_response,
    resolve_openrouter_key,
)
from fractalpus.intent_archaeology.airgap import (
    AirgapViolationError,
    ensure_airgap_exclude,
    scrub_secrets_and_paths,
    verify_public_plan_airgap,
)
from fractalpus.intent_archaeology.harvesters import (
    HarvestedPromptV1,
    HarvestResult,
    harvest_repo_prompts,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ImportError:
    MODEL_SLUG_JEV_1_16_0 = HOSTED_JEV_MODEL_ID

CURSOR_REL_PATH = Path(".ops/intent_archaeology/doctrine_capture_cursor.json")
CANDIDATES_REL_PATH = Path(".ops/intent_archaeology/doctrine_candidates.json")
CAPTURE_RECEIPT_REL_PATH = Path(".ops/intent_archaeology/doctrine_capture_latest.json")
DEFAULT_DOCTRINE_REL_PATH = Path("docs/DOCTRINE.json")

OPENROUTER_FLOOR_MODEL: str = f"{OPENROUTER_DEEPSEEK_V41_1214_MODEL}:floor"
OPENROUTER_FLOOR_PROVIDER: dict[str, Any] = {
    "sort": "price",
    "allow_fallbacks": True,
}

_REQUIRED_ARMOR_FIELDS: tuple[str, ...] = (
    "generator_reasoning",
    "known_flattening_modes",
    "constituent_channel",
)


@dataclass(frozen=True)
class DoctrineCaptureResult:
    """Structured receipt returned by :func:`run_doctrine_capture`."""

    status: str
    ok: bool
    timestamp_utc: str
    coverage_receipt: dict[str, Any]
    new_prompts_count: int = 0
    candidates: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    reason: str = ""
    dry_run: bool = False
    airgap_violations: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    validation_errors: tuple[str, ...] = field(default_factory=tuple)
    candidates_path: str | None = None
    cursor_path: str | None = None
    receipt_path: str | None = None

    def to_dict(self) -> dict[str, Any]:
        payload: dict[str, Any] = {
            "status": self.status,
            "ok": self.ok,
            "timestamp_utc": self.timestamp_utc,
            "coverage_receipt": dict(self.coverage_receipt),
            "new_prompts_count": int(self.new_prompts_count),
            "candidates": [dict(c) for c in self.candidates],
            "dry_run": self.dry_run,
        }
        if self.reason:
            payload["reason"] = self.reason
        if self.airgap_violations:
            payload["airgap_violations"] = [dict(v) for v in self.airgap_violations]
        if self.validation_errors:
            payload["validation_errors"] = list(self.validation_errors)
        if self.candidates_path is not None:
            payload["candidates_path"] = self.candidates_path
        if self.cursor_path is not None:
            payload["cursor_path"] = self.cursor_path
        if self.receipt_path is not None:
            payload["receipt_path"] = self.receipt_path
        return payload


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _prompt_text_hash(text: str) -> str:
    normalized = " ".join(text.split())
    return hashlib.sha256(normalized.encode("utf-8", errors="replace")).hexdigest()


def _atomic_write_json(path: Path, payload: Mapping[str, Any] | Sequence[Any]) -> Path:
    """Atomically write JSON via temp file + ``os.replace``."""
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: Path | None = None
    try:
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{path.stem}.",
            suffix=".tmp",
            dir=str(path.parent),
        )
        tmp_path = Path(tmp_name)
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
            json.dump(payload, fh, indent=2, ensure_ascii=False)
            fh.write("\n")
        os.replace(str(tmp_path), str(path))
        tmp_path = None
        return path
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass


def _load_cursor(cursor_path: Path) -> tuple[set[str], set[str]]:
    """Load previously seen prompt IDs and normalized content hashes."""
    if not cursor_path.is_file():
        return set(), set()
    try:
        data = json.loads(cursor_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return set(), set()
    if not isinstance(data, Mapping):
        return set(), set()
    seen_ids = {
        str(item).strip()
        for item in (data.get("seen_prompt_ids") or ())
        if str(item).strip()
    }
    seen_hashes = {
        str(item).strip()
        for item in (data.get("seen_prompt_hashes") or ())
        if str(item).strip()
    }
    return seen_ids, seen_hashes


def _load_cursor_mtime(cursor_path: Path) -> float | None:
    """Parse ``updated_utc`` from ``cursor_path`` into a UTC epoch float."""
    if not cursor_path.is_file():
        return None
    try:
        data = json.loads(cursor_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None
    if not isinstance(data, Mapping):
        return None
    raw_ts = data.get("updated_utc")
    if not isinstance(raw_ts, str) or not raw_ts.strip():
        return None
    cleaned = raw_ts.strip()
    try:
        iso = cleaned[:-1] + "+00:00" if cleaned.endswith("Z") else cleaned
        dt = datetime.fromisoformat(iso)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.astimezone(timezone.utc).timestamp()
    except ValueError:
        return None


def _save_cursor(
    cursor_path: Path,
    *,
    seen_ids: set[str],
    seen_hashes: set[str],
    timestamp_utc: str,
    last_candidate_count: int,
) -> Path:
    payload = {
        "schema_version": "DoctrineCaptureCursorV1",
        "updated_utc": timestamp_utc,
        "seen_prompt_ids": sorted(seen_ids),
        "seen_prompt_hashes": sorted(seen_hashes),
        "total_seen_ids": len(seen_ids),
        "total_seen_hashes": len(seen_hashes),
        "last_candidate_count": int(last_candidate_count),
    }
    return _atomic_write_json(cursor_path, payload)


def _normalize_harvested_prompts(raw: Any) -> tuple[list[HarvestedPromptV1], list[str]]:
    """Normalize harvester output into ``(prompts, source_names)`` without truncation."""
    sources: list[str] = []
    if isinstance(raw, HarvestResult):
        sources = list(raw.harvesters_used)
        raw_items: Sequence[Any] = raw.prompts
    elif isinstance(raw, Mapping):
        raw_sources = raw.get("harvesters_used") or raw.get("sources") or ()
        sources = [str(s) for s in raw_sources if str(s).strip()]
        raw_items = raw.get("prompts") or ()
    elif isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        raw_items = raw
    else:
        raw_items = ()

    prompts: list[HarvestedPromptV1] = []
    for idx, item in enumerate(raw_items):
        if isinstance(item, HarvestedPromptV1):
            text, _ = scrub_secrets_and_paths(item.text)
            if not text.strip():
                continue
            prompts.append(
                HarvestedPromptV1(
                    prompt_id=item.prompt_id or f"custom:{_prompt_text_hash(text)[:16]}",
                    source_harness=item.source_harness or "custom",
                    session_id=item.session_id or "",
                    timestamp_utc=item.timestamp_utc or _utc_now_iso(),
                    text=text,
                    char_len=len(text),
                    redactions_applied=item.redactions_applied,
                    repo_root=item.repo_root,
                    source_file=item.source_file,
                )
            )
        elif isinstance(item, Mapping):
            raw_text = str(item.get("text") or "")
            text, redactions = scrub_secrets_and_paths(raw_text)
            if not text.strip():
                continue
            pid = str(item.get("prompt_id") or "").strip() or f"custom:{idx}:{_prompt_text_hash(text)[:12]}"
            prompts.append(
                HarvestedPromptV1(
                    prompt_id=pid,
                    source_harness=str(item.get("source_harness") or "custom"),
                    session_id=str(item.get("session_id") or ""),
                    timestamp_utc=str(item.get("timestamp_utc") or _utc_now_iso()),
                    text=text,
                    char_len=len(text),
                    redactions_applied=int(item.get("redactions_applied") or 0) + redactions,
                    repo_root=str(item.get("repo_root") or ""),
                    source_file=str(item.get("source_file") or ""),
                )
            )
        elif isinstance(item, str):
            text, redactions = scrub_secrets_and_paths(item)
            if not text.strip():
                continue
            h = _prompt_text_hash(text)
            prompts.append(
                HarvestedPromptV1(
                    prompt_id=f"custom:{h[:16]}",
                    source_harness="custom",
                    session_id="",
                    timestamp_utc=_utc_now_iso(),
                    text=text,
                    char_len=len(text),
                    redactions_applied=redactions,
                )
            )

    if not sources:
        sources = sorted({p.source_harness for p in prompts if p.source_harness})
    return prompts, sources


def _load_existing_doctrine(repo_root: Path) -> tuple[dict[str, Any] | None, list[dict[str, Any]]]:
    doctrine_path = repo_root / DEFAULT_DOCTRINE_REL_PATH
    if not doctrine_path.is_file():
        return None, []
    try:
        data = json.loads(doctrine_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return None, []
    if not isinstance(data, dict):
        return None, []
    raw_principles = data.get("principles")
    principles = [p for p in raw_principles if isinstance(p, dict)] if isinstance(raw_principles, list) else []
    return data, principles


def _collect_git_log_oneline(repo_root: Path, *, limit: int = 20) -> list[str]:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "log", "--oneline", "-n", str(int(limit))],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
            timeout=10,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        return []
    if proc.returncode != 0 or not proc.stdout:
        return []
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _collect_sibling_module_listing(repo_root: Path, *, max_context_files: int = 8) -> list[str]:
    """List key sibling Python module paths for architectural grounding."""
    limit = max(0, int(max_context_files))
    if limit == 0:
        return []
    doctrine_dir = repo_root / "fractalpus" / "doctrine"
    pkg_dir = repo_root / "fractalpus"
    candidates: list[str] = []
    if doctrine_dir.is_dir():
        for py in sorted(doctrine_dir.glob("*.py")):
            candidates.append(py.relative_to(repo_root).as_posix())
    if len(candidates) < limit and pkg_dir.is_dir():
        for py in sorted(pkg_dir.glob("*.py")):
            rel = py.relative_to(repo_root).as_posix()
            if rel not in candidates:
                candidates.append(rel)
            if len(candidates) >= limit:
                break
    return candidates[:limit]


def _build_repo_snapshot(
    repo_root: Path,
    *,
    existing_doctrine: dict[str, Any] | None,
    new_prompts: Sequence[HarvestedPromptV1],
    max_context_files: int,
) -> dict[str, Any]:
    """Assemble a rich 1M-context repo snapshot with ZERO prompt truncation."""
    return {
        "existing_doctrine": existing_doctrine or {"schema_version": "DoctrineRegistryV1", "principles": []},
        "new_prompts": [
            {
                "prompt_id": p.prompt_id,
                "source_harness": p.source_harness,
                "session_id": p.session_id,
                "timestamp_utc": p.timestamp_utc,
                "text": p.text,  # FULL untruncated text
                "char_len": len(p.text),
            }
            for p in new_prompts
        ],
        "recent_git_log": _collect_git_log_oneline(repo_root, limit=20),
        "sibling_modules": _collect_sibling_module_listing(repo_root, max_context_files=max_context_files),
    }


def _build_coverage_receipt(
    *,
    total_records: int,
    records_read: int,
    sources: Sequence[str],
    airgap_ok: bool,
) -> dict[str, Any]:
    return {
        "records_read": int(records_read),
        "total_records": int(total_records),
        "truncated_bytes": 0,  # Invariant: NEVER truncate prompt text
        "sources": list(sources),
        "airgap_ok": bool(airgap_ok),
        "s1_model": MODEL_SLUG_JEV_1_16_0,
        "s2_model": OPENROUTER_FLOOR_MODEL,
    }


def _is_jev_available() -> bool:
    try:
        from fractalpus import jev_adapter

        if callable(getattr(jev_adapter, "is_configured", None)):
            return bool(jev_adapter.is_configured())
        resolver = getattr(jev_adapter, "resolve_api_key", None)
        if callable(resolver):
            return bool(resolver())
    except Exception:  # noqa: BLE001
        return False
    return False


def _is_openrouter_available() -> bool:
    return resolve_openrouter_key() is not None


def _call_injected_callable(fn: Callable[..., Any], *args: Any, **kwargs: Any) -> Any:
    """Invoke an injected client callable passing only the kwargs it accepts."""
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(*args)
    params = sig.parameters
    if any(p.kind is inspect.Parameter.VAR_KEYWORD for p in params.values()):
        return fn(*args, **kwargs)
    accepted_kw = {k: v for k, v in kwargs.items() if k in params}
    return fn(*args, **accepted_kw)


DEFAULT_S1_BATCH_CHAR_BUDGET: int = 24_000


def _chunk_prompts_for_s1(
    prompts: Sequence[HarvestedPromptV1],
    *,
    batch_char_budget: int = DEFAULT_S1_BATCH_CHAR_BUDGET,
) -> list[list[HarvestedPromptV1]]:
    """Split prompts into token-safe batches without truncating any individual prompt."""
    budget = max(1, int(batch_char_budget))
    batches: list[list[HarvestedPromptV1]] = []
    current: list[HarvestedPromptV1] = []
    current_chars = 0
    for prompt in prompts:
        item_cost = len(prompt.text) + len(prompt.prompt_id) + 64
        if current and (current_chars + item_cost) > budget:
            batches.append(current)
            current = []
            current_chars = 0
        current.append(prompt)
        current_chars += item_cost
    if current:
        batches.append(current)
    return batches


def _candidate_dedupe_key(cand: Mapping[str, Any]) -> str:
    doc_id = str(cand.get("doctrine_id") or "").strip().lower()
    slug = str(cand.get("slug") or "").strip().lower()
    if doc_id or slug:
        return f"id:{doc_id}|slug:{slug}"
    canonical = json.dumps(dict(cand), sort_keys=True, ensure_ascii=False, default=str)
    return "sha:" + hashlib.sha256(canonical.encode("utf-8", errors="replace")).hexdigest()


def _dedupe_candidates(candidates: Sequence[Mapping[str, Any]]) -> list[dict[str, Any]]:
    deduped: list[dict[str, Any]] = []
    seen: set[str] = set()
    for cand in candidates:
        key = _candidate_dedupe_key(cand)
        if key in seen:
            continue
        seen.add(key)
        deduped.append(dict(cand))
    return deduped


def _run_default_s1_triage(
    new_prompts: Sequence[HarvestedPromptV1],
    existing_principles: Sequence[Mapping[str, Any]],
    *,
    batch_char_budget: int = DEFAULT_S1_BATCH_CHAR_BUDGET,
) -> dict[str, Any]:
    """Run hosted jev-1.16.0 semantic detection & deduplication across token-safe batches."""
    from fractalpus import jev_adapter

    existing_summary = [
        {
            "doctrine_id": str(p.get("doctrine_id") or ""),
            "slug": str(p.get("slug") or ""),
            "title": str(p.get("title") or ""),
            "principle": str(p.get("principle") or ""),
        }
        for p in existing_principles
    ]
    questions = [
        {
            "id": "contains_doctrine_signal",
            "type": "noul",
            "instructions": (
                "Do any of the unseen user prompts articulate a durable philosophical "
                "or architectural principle (new or strongly repeated) worth tracking "
                "in docs/DOCTRINE.json?"
            ),
        },
        {
            "id": "is_duplicate_of_existing",
            "type": "noul",
            "instructions": (
                "Are ALL architectural or philosophical principles mentioned in "
                "new_prompts already fully captured by existing_doctrine?"
            ),
        },
    ]

    batches = _chunk_prompts_for_s1(new_prompts, batch_char_budget=batch_char_budget)
    any_signal = False
    all_duplicate = bool(batches)
    any_new_doctrine = False
    selected_ids: list[str] = []
    seen_selected: set[str] = set()
    merged_candidates: list[dict[str, Any]] = []

    for batch_idx, batch in enumerate(batches):
        state = {
            "task": "doctrine_capture_s1_triage",
            "batch_index": batch_idx,
            "batch_count": len(batches),
            "existing_doctrine": existing_summary,
            "new_prompts": [
                {
                    "prompt_id": p.prompt_id,
                    "timestamp_utc": p.timestamp_utc,
                    "text": p.text,
                }
                for p in batch
            ],
        }
        decision = jev_adapter.ask_pack(
            state,
            questions,
            model=MODEL_SLUG_JEV_1_16_0,
            caller_scope="fractalpus.doctrine.capture.s1",
            emit_receipt=True,
        )
        status = str(getattr(decision, "status", "error") or "error")
        answer = getattr(decision, "answer", None)
        error_code = str(getattr(decision, "error_code", "") or "")
        if status != "ok":
            err = (
                getattr(decision, "http_error_summary", None)
                or getattr(decision, "fallback_reason", None)
                or error_code
                or f"jev_status_{status}"
            )
            err_str = str(err)
            out_status = (
                "max_tokens_exceeded"
                if "max_tokens_exceeded" in err_str.lower()
                or "max_tokens_exceeded" in error_code.lower()
                or "max_tokens_exceeded" in status.lower()
                else status
            )
            return {
                "ok": False,
                "status": out_status,
                "error_code": error_code or out_status,
                "error": err_str,
                "has_new_doctrine": False,
                "batch_index": batch_idx,
                "batch_count": len(batches),
                "candidates": [],
            }

        contains_signal = True
        is_duplicate = False
        if isinstance(answer, Mapping):
            raw_sig = answer.get("contains_doctrine_signal")
            raw_dup = answer.get("is_duplicate_of_existing")
            if isinstance(raw_sig, Mapping) and "probability" in raw_sig:
                contains_signal = float(raw_sig["probability"]) >= 0.5
            elif isinstance(raw_sig, (bool, int, float)):
                contains_signal = float(raw_sig) >= 0.5
            if isinstance(raw_dup, Mapping) and "probability" in raw_dup:
                is_duplicate = float(raw_dup["probability"]) >= 0.5
            elif isinstance(raw_dup, (bool, int, float)):
                is_duplicate = float(raw_dup) >= 0.5
            raw_cands = _extract_candidate_list(answer)
            if raw_cands:
                merged_candidates.extend(raw_cands)

        any_signal = any_signal or contains_signal
        all_duplicate = all_duplicate and is_duplicate
        if contains_signal and not is_duplicate:
            any_new_doctrine = True
            for p in batch:
                if p.prompt_id not in seen_selected:
                    seen_selected.add(p.prompt_id)
                    selected_ids.append(p.prompt_id)

    result: dict[str, Any] = {
        "ok": True,
        "status": "ok",
        "has_new_doctrine": any_new_doctrine,
        "contains_doctrine_signal": any_signal,
        "is_duplicate_of_existing": all_duplicate,
        "selected_prompt_ids": selected_ids,
        "batches_processed": len(batches),
    }
    if merged_candidates:
        result["candidates"] = _dedupe_candidates(merged_candidates)
    return result


def _merge_s1_batch_verdicts(
    batch_results: Sequence[tuple[list[HarvestedPromptV1], Any]],
) -> dict[str, Any]:
    """Merge per-batch S1 client responses, failing loudly on any non-ok batch."""
    any_new = False
    selected_ids: list[str] = []
    seen_selected: set[str] = set()
    merged_candidates: list[dict[str, Any]] = []

    for batch_idx, (batch_prompts, raw) in enumerate(batch_results):
        if isinstance(raw, Mapping):
            raw_status = str(raw.get("status") or "").strip()
            raw_error_code = str(raw.get("error_code") or "").strip()
            raw_err = str(raw.get("error") or raw.get("reason") or "").strip()
            is_failed = (
                raw.get("ok") is False
                or (raw_status and raw_status.lower() not in ("ok", "success") and raw.get("ok") is not True)
                or "max_tokens_exceeded" in raw_err.lower()
                or "max_tokens_exceeded" in raw_error_code.lower()
                or "max_tokens_exceeded" in raw_status.lower()
            )
            if is_failed:
                combined_err = raw_err or raw_error_code or raw_status or "s1_failed"
                out_status = (
                    "max_tokens_exceeded"
                    if "max_tokens_exceeded" in combined_err.lower()
                    or "max_tokens_exceeded" in raw_error_code.lower()
                    or "max_tokens_exceeded" in raw_status.lower()
                    else (raw_status or "s1_error")
                )
                return {
                    "ok": False,
                    "status": out_status,
                    "error": combined_err,
                    "has_new_doctrine": False,
                    "batch_index": batch_idx,
                    "batch_count": len(batch_results),
                    "candidates": [],
                }
            batch_cands = _extract_candidate_list(raw)
            if batch_cands:
                merged_candidates.extend(batch_cands)

        has_new, batch_selected, batch_err = _normalize_s1_verdict(raw, batch_prompts)
        if batch_err:
            out_status = (
                "max_tokens_exceeded"
                if "max_tokens_exceeded" in batch_err.lower()
                else "s1_error"
            )
            return {
                "ok": False,
                "status": out_status,
                "error": batch_err,
                "has_new_doctrine": False,
                "batch_index": batch_idx,
                "batch_count": len(batch_results),
                "candidates": [],
            }
        if has_new:
            any_new = True
            for p in batch_selected:
                if p.prompt_id not in seen_selected:
                    seen_selected.add(p.prompt_id)
                    selected_ids.append(p.prompt_id)

    merged: dict[str, Any] = {
        "ok": True,
        "status": "ok",
        "has_new_doctrine": any_new or bool(merged_candidates),
        "selected_prompt_ids": selected_ids,
        "batches_processed": len(batch_results),
    }
    if merged_candidates:
        merged["candidates"] = _dedupe_candidates(merged_candidates)
    return merged


def _normalize_s1_verdict(
    raw: Any,
    new_prompts: Sequence[HarvestedPromptV1],
) -> tuple[bool, list[HarvestedPromptV1], str | None]:
    """Interpret S1 client verdict without any regex or keyword fallback."""
    if isinstance(raw, bool):
        return raw, (list(new_prompts) if raw else []), None
    if isinstance(raw, Mapping):
        raw_status = str(raw.get("status") or "").strip()
        raw_error_code = str(raw.get("error_code") or "").strip()
        raw_err = str(raw.get("error") or raw.get("reason") or "").strip()
        if (
            raw.get("ok") is False
            or (raw_status and raw_status.lower() not in ("ok", "success") and raw.get("ok") is not True)
            or "max_tokens_exceeded" in raw_err.lower()
            or "max_tokens_exceeded" in raw_error_code.lower()
            or "max_tokens_exceeded" in raw_status.lower()
        ):
            return False, [], raw_err or raw_error_code or raw_status or "s1_failed"
        has_new = raw.get("has_new_doctrine")
        if has_new is None:
            has_new = raw.get("should_synthesize")
        if has_new is None and "selected_prompt_ids" in raw:
            selected = {str(x) for x in (raw.get("selected_prompt_ids") or ())}
            filtered = [p for p in new_prompts if p.prompt_id in selected]
            return bool(filtered), filtered, None
        if has_new is None:
            # Treat explicit non-empty candidate_prompts or candidates as affirmative signal.
            has_new = bool(raw.get("candidate_prompts") or raw.get("candidates"))
        if not bool(has_new):
            return False, [], None
        selected_ids = raw.get("selected_prompt_ids")
        if isinstance(selected_ids, Sequence) and not isinstance(selected_ids, (str, bytes)):
            id_set = {str(x) for x in selected_ids}
            filtered = [p for p in new_prompts if p.prompt_id in id_set]
            return bool(filtered), (filtered or list(new_prompts)), None
        return True, list(new_prompts), None
    return bool(raw), (list(new_prompts) if raw else []), None


_S2_SYSTEM_PROMPT = (
    "You are Fractalpus Doctrine Synthesizer (System-2). "
    "Given a full untruncated repository snapshot (existing docs/DOCTRINE.json, "
    "full unseen user prompt sequence, recent git log, and sibling module listing), "
    "synthesize ONLY genuinely new or strongly repeated architectural/philosophical "
    "principles as public-safe DoctrinePrincipleV1 JSON objects.\n"
    "Hard rules:\n"
    "1. NEVER copy verbatim user quotes, secrets, API keys, or local home paths.\n"
    "2. Paraphrase all principles in clean, public-safe engineering prose.\n"
    "3. Include ALL 3 ARMOR anti-flattening fields on every candidate:\n"
    "   - generator_reasoning (non-empty string)\n"
    "   - known_flattening_modes (non-empty list of strings)\n"
    "   - constituent_channel (non-empty string)\n"
    "4. Do NOT include forbidden fields: regex_patterns, keyword_blacklist, keywords.\n"
    "5. Set status to 'candidate'.\n"
    'Respond strictly with JSON object: {"candidates": [ ... ]}.'
)


def _run_default_s2_synthesis(
    repo_root: Path,
    snapshot: Mapping[str, Any],
) -> tuple[list[dict[str, Any]] | None, str | None]:
    """Run uncapped OpenRouter DeepSeek V4.1-1214 :floor synthesis with SHA-256 cache."""
    cache_path = repo_root / DEFAULT_CACHE_REL_PATH
    client = OpenRouterClient(
        default_model=OPENROUTER_FLOOR_MODEL,
        cache_path=cache_path,
        cache_enabled=True,
        redact_egress=True,
        fail_open=True,
        auto_provider_routing=True,
    )
    user_payload = json.dumps(snapshot, ensure_ascii=False, indent=2)
    messages = [
        {"role": "system", "content": _S2_SYSTEM_PROMPT},
        {"role": "user", "content": user_payload},
    ]
    # Uncapped call: max_tokens=None (ZERO cap) + explicit price-sorted :floor provider.
    res, _raw = client._execute_completion(
        messages,
        model=OPENROUTER_FLOOR_MODEL,
        temperature=0.0,
        max_tokens=None,
        response_format={"type": "json_object"},
        provider=dict(OPENROUTER_FLOOR_PROVIDER),
        use_cache=True,
    )
    if not res.ok:
        return None, str(res.error or "openrouter_synthesis_failed")
    try:
        parsed = _parse_json_response(res.text)
    except json.JSONDecodeError as exc:
        return None, f"invalid_s2_json: {exc}"
    return _extract_candidate_list(parsed), None


def _extract_candidate_list(raw: Any) -> list[dict[str, Any]]:
    if isinstance(raw, list):
        return [dict(item) for item in raw if isinstance(item, Mapping)]
    if isinstance(raw, Mapping):
        for key in ("candidates", "principles"):
            val = raw.get(key)
            if isinstance(val, list):
                return [dict(item) for item in val if isinstance(item, Mapping)]
    return []


def _validate_capture_candidates_python(
    candidates_in: Sequence[Mapping[str, Any]],
    existing_rules: Sequence[Mapping[str, Any]],
    now_epoch_s: int,
) -> dict[str, Any]:
    """100%-parity pure-Python fallback for ``doctrine_gate_s0 capture-validate``."""
    valid_indices: list[int] = []
    rejected_indices: list[int] = []
    expired_indices: list[int] = []
    contradictions: list[dict[str, Any]] = []
    errors: list[str] = []

    for cand in candidates_in:
        idx = int(cand["index"])
        if (
            not bool(cand["has_generator_reasoning"])
            or int(cand["flattening_modes_count"]) == 0
            or not bool(cand["has_constituent_channel"])
        ):
            rejected_indices.append(idx)
            errors.append("missing_armor_fields")
            continue
        c_id = str(cand["doctrine_id"])
        c_scope = str(cand["scope_key"])
        c_pol = str(cand["polarity"])
        for ex in existing_rules:
            ex_id = str(ex.get("doctrine_id") or "")
            ex_scope = str(ex.get("scope_key") or "")
            ex_pol = str(ex.get("polarity") or "")
            if c_id and c_id == ex_id:
                contradictions.append({
                    "rule_a": c_id,
                    "rule_b": ex_id,
                    "scope_key": c_scope,
                    "reason": "duplicate_doctrine_id",
                })
            elif c_scope.strip() and c_scope == ex_scope and (
                (c_pol == "require" and ex_pol == "forbid")
                or (c_pol == "forbid" and ex_pol == "require")
            ):
                contradictions.append({
                    "rule_a": c_id,
                    "rule_b": ex_id,
                    "scope_key": c_scope,
                    "reason": "conflicting_polarity",
                })

        if int(cand["forbidden_fields_count"]) > 0:
            rejected_indices.append(idx)
            errors.append("forbidden_fields_present")
            continue
        has_expiry = bool(cand["has_expiry"])
        expires_epoch_s = int(cand["expires_epoch_s"])
        if has_expiry and expires_epoch_s <= now_epoch_s:
            expired_indices.append(idx)
            rejected_indices.append(idx)
            errors.append("expired_candidate")
            continue
        reason = str(cand["reason"]).strip()
        if not reason and not has_expiry:
            rejected_indices.append(idx)
            errors.append("missing_reason_and_expiry")
            continue

        valid_indices.append(idx)

    return {
        "ok": True,
        "engine": "python_fallback",
        "valid_indices": valid_indices,
        "rejected_indices": rejected_indices,
        "expired_indices": expired_indices,
        "contradictions": contradictions,
        "errors": errors,
    }


def validate_capture_candidates_s0(
    candidates: Sequence[Mapping[str, Any]],
    existing_principles: Sequence[Mapping[str, Any]] = (),
    *,
    now_epoch_s: int | None = None,
    repo_root: Path | str = ".",
    force_python_fallback: bool = False,
) -> dict[str, Any]:
    """Validate doctrine capture candidates via Pure-Blood S0 with 100%-parity Python fallback."""
    from fractalpus.doctrine.gate import (
        _normalize_rule_input,
        _parse_expiry_epoch_s,
        resolve_doctrine_gate_s0_binary,
    )

    now_s = int(time.time()) if now_epoch_s is None else int(now_epoch_s)
    existing_rules = [_normalize_rule_input(p, idx) for idx, p in enumerate(existing_principles)]
    candidates_in: list[dict[str, Any]] = []
    for idx, item in enumerate(candidates):
        expires_epoch_s, has_expiry = _parse_expiry_epoch_s(item)
        raw_modes = item.get("known_flattening_modes")
        modes_count = (
            len([x for x in raw_modes if str(x).strip()])
            if isinstance(raw_modes, list)
            else 0
        )
        gen_reason = item.get("generator_reasoning")
        const_chan = item.get("constituent_channel")
        forbidden_count = sum(1 for k in ("regex_patterns", "keyword_blacklist", "keywords") if k in item)
        candidates_in.append({
            "index": idx,
            "doctrine_id": str(item.get("doctrine_id") or item.get("id") or f"candidate-{idx}").strip(),
            "reason": str(item.get("reason") or item.get("generator_reasoning") or "").strip(),
            "expires_epoch_s": expires_epoch_s,
            "has_expiry": has_expiry,
            "polarity": str(item.get("polarity") or "").strip().lower(),
            "scope_key": str(item.get("scope_key") or "").strip(),
            "has_generator_reasoning": isinstance(gen_reason, str) and bool(gen_reason.strip()),
            "flattening_modes_count": modes_count,
            "has_constituent_channel": isinstance(const_chan, str) and bool(const_chan.strip()),
            "forbidden_fields_count": forbidden_count,
        })

    if not force_python_fallback:
        binary = resolve_doctrine_gate_s0_binary(repo_root)
        if binary is not None:
            payload = json.dumps(
                {
                    "now_epoch_s": now_s,
                    "existing_rules": existing_rules,
                    "candidates": candidates_in,
                },
                ensure_ascii=False,
            )
            try:
                proc = subprocess.run(
                    [str(binary), "capture-validate"],
                    input=payload,
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    timeout=5,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                if proc.returncode == 0 and proc.stdout.strip():
                    data = json.loads(proc.stdout)
                    if isinstance(data, dict) and data.get("ok") is True:
                        return data
            except (OSError, subprocess.SubprocessError, ValueError, TypeError):
                pass
    return _validate_capture_candidates_python(candidates_in, existing_rules, now_s)


def _validate_candidates(
    raw_candidates: Sequence[Mapping[str, Any]],
    *,
    existing_principles: Sequence[Mapping[str, Any]] = (),
    now_epoch_s: int | None = None,
    repo_root: Path | str = ".",
    force_python_fallback: bool = False,
) -> tuple[list[dict[str, Any]], list[str]]:
    """Validate every candidate against DoctrinePrincipleV1 schema, ARMOR fields, and S0 expiry/contradictions."""
    s0_receipt = validate_capture_candidates_s0(
        raw_candidates,
        existing_principles=existing_principles,
        now_epoch_s=now_epoch_s,
        repo_root=repo_root,
        force_python_fallback=force_python_fallback,
    )
    s0_engine = str(s0_receipt.get("engine") or "python_fallback")
    expired_indices = {int(i) for i in (s0_receipt.get("expired_indices") or ())}

    schema_validator: Callable[[Mapping[str, Any]], Any] | None = None
    principle_cls: Any = None
    validation_exc: tuple[type[BaseException], ...] = (ValueError, TypeError)
    try:
        from fractalpus.doctrine import schema as doctrine_schema

        principle_cls = getattr(doctrine_schema, "DoctrinePrincipleV1", None)
        schema_validator = getattr(doctrine_schema, "validate_doctrine_principle", None)
        custom_err = getattr(doctrine_schema, "DoctrineValidationError", None)
        if isinstance(custom_err, type) and issubclass(custom_err, BaseException):
            validation_exc = (custom_err, ValueError, TypeError)
    except ImportError:
        pass

    valid: list[dict[str, Any]] = []
    errors: list[str] = []

    for idx, item in enumerate(raw_candidates):
        cand = dict(item)
        # Ensure all 3 ARMOR anti-flattening fields are present and non-empty.
        armor_missing: list[str] = []
        for field_name in _REQUIRED_ARMOR_FIELDS:
            val = cand.get(field_name)
            if field_name == "known_flattening_modes":
                if not isinstance(val, list) or not any(str(x).strip() for x in val):
                    armor_missing.append(field_name)
            elif not isinstance(val, str) or not val.strip():
                armor_missing.append(field_name)
        if armor_missing:
            errors.append(f"candidate[{idx}]: missing required ARMOR field(s): {', '.join(armor_missing)}")
            continue

        # Reject forbidden matcher fields explicitly even if schema module is unavailable.
        forbidden_hits = [k for k in ("regex_patterns", "keyword_blacklist", "keywords") if k in cand]
        if forbidden_hits:
            errors.append(f"candidate[{idx}]: forbidden field(s) present: {', '.join(forbidden_hits)}")
            continue

        # Reject expired candidates caught by S0 Reason+Expiry check.
        if idx in expired_indices:
            errors.append(f"candidate[{idx}]: candidate is expired (expires_epoch_s <= now)")
            continue

        try:
            if callable(schema_validator):
                schema_validator(cand)
            if principle_cls is not None and callable(getattr(principle_cls, "from_dict", None)):
                obj = principle_cls.from_dict(cand)
                cand = obj.to_dict() if callable(getattr(obj, "to_dict", None)) else cand
            elif not all(str(cand.get(req) or "").strip() for req in ("doctrine_id", "slug", "title", "principle", "audit_question")):
                raise ValueError("missing required core DoctrinePrincipleV1 field(s)")
        except validation_exc as exc:
            errors.append(f"candidate[{idx}]: {exc}")
            continue

        cand["s0_engine"] = s0_engine
        valid.append(cand)

    return valid, errors


def _persist_receipt(
    repo_root: Path,
    result: DoctrineCaptureResult,
    *,
    dry_run: bool,
) -> DoctrineCaptureResult:
    """Persist sanitized latest receipt under airgapped ``.ops/intent_archaeology/``."""
    if dry_run:
        return result
    receipt_path = repo_root / CAPTURE_RECEIPT_REL_PATH
    try:
        ensure_airgap_exclude(repo_root, probe_filename=CAPTURE_RECEIPT_REL_PATH.name, create_dir=True)
    except AirgapViolationError as exc:
        return DoctrineCaptureResult(
            status="airgap_blocked",
            ok=False,
            timestamp_utc=result.timestamp_utc,
            coverage_receipt={**result.coverage_receipt, "airgap_ok": False},
            new_prompts_count=result.new_prompts_count,
            candidates=(),
            reason=str(exc),
            dry_run=dry_run,
            airgap_violations=result.airgap_violations,
            validation_errors=result.validation_errors,
        )

    final_result = DoctrineCaptureResult(
        status=result.status,
        ok=result.ok,
        timestamp_utc=result.timestamp_utc,
        coverage_receipt=result.coverage_receipt,
        new_prompts_count=result.new_prompts_count,
        candidates=result.candidates,
        reason=result.reason,
        dry_run=result.dry_run,
        airgap_violations=result.airgap_violations,
        validation_errors=result.validation_errors,
        candidates_path=result.candidates_path,
        cursor_path=result.cursor_path,
        receipt_path=CAPTURE_RECEIPT_REL_PATH.as_posix(),
    )
    sanitized_receipt = final_result.to_dict()
    if final_result.status == "airgap_blocked":
        # Never persist dirty candidate payloads into the latest receipt.
        sanitized_receipt["candidates"] = []
    _atomic_write_json(receipt_path, sanitized_receipt)
    return final_result


def run_doctrine_capture(
    repo_root: Path | str,
    *,
    sources: str = "auto",
    extra_roots: Mapping[str, str] | None = None,
    dry_run: bool = False,
    s1_client: Callable[..., Any] | None = None,
    s2_client: Callable[..., Any] | None = None,
    harvester: Callable[..., Any] | None = None,
    max_context_files: int = 8,
    s1_batch_char_budget: int = DEFAULT_S1_BATCH_CHAR_BUDGET,
) -> dict[str, Any]:
    """Run incremental 3-gear doctrine capture and return a structured receipt dict."""
    root = Path(repo_root).resolve()
    now_utc = _utc_now_iso()
    cursor_path = root / CURSOR_REL_PATH
    candidates_path = root / CANDIDATES_REL_PATH

    # 1. System-0: Harvest prompts (scrub=True) and compute unseen increment.
    if harvester is not None:
        raw_harvest = _call_injected_callable(
            harvester,
            root,
            sources=sources,
            extra_roots=extra_roots,
            scrub=True,
        )
    else:
        cursor_mtime = _load_cursor_mtime(cursor_path)
        harvest_kwargs: dict[str, Any] = {}
        if cursor_mtime is not None:
            harvest_kwargs["since_mtime"] = cursor_mtime
        if dry_run:
            harvest_kwargs["max_scan_seconds"] = 2.5
            harvest_kwargs["newest_first"] = True
        raw_harvest = _call_injected_callable(
            harvest_repo_prompts,
            root,
            sources=sources,
            extra_roots=extra_roots,
            scrub=True,
            **harvest_kwargs,
        )

    all_prompts, source_names = _normalize_harvested_prompts(raw_harvest)
    seen_ids, seen_hashes = _load_cursor(cursor_path)

    new_prompts: list[HarvestedPromptV1] = []
    for prompt in all_prompts:
        text_hash = _prompt_text_hash(prompt.text)
        if prompt.prompt_id in seen_ids or text_hash in seen_hashes:
            continue
        new_prompts.append(prompt)

    coverage_receipt = _build_coverage_receipt(
        total_records=len(new_prompts),
        records_read=len(new_prompts),
        sources=source_names,
        airgap_ok=True,
    )

    if not new_prompts:
        res = DoctrineCaptureResult(
            status="no_new_prompts",
            ok=True,
            timestamp_utc=now_utc,
            coverage_receipt=coverage_receipt,
            new_prompts_count=0,
            candidates=(),
            reason="No unseen prompts since last doctrine capture cursor.",
            dry_run=dry_run,
        )
        return _persist_receipt(root, res, dry_run=dry_run).to_dict()

    # 2. Honest availability check (ZERO regex/keyword fallback!).
    missing_intel: list[str] = []
    if s1_client is None and not _is_jev_available():
        missing_intel.append(f"hosted S1 key missing for {MODEL_SLUG_JEV_1_16_0}")
    if s2_client is None and not _is_openrouter_available():
        missing_intel.append(f"OpenRouter API key missing for {OPENROUTER_FLOOR_MODEL}")
    if missing_intel:
        res = DoctrineCaptureResult(
            status="intelligence_unavailable",
            ok=True,
            timestamp_utc=now_utc,
            coverage_receipt=coverage_receipt,
            new_prompts_count=len(new_prompts),
            candidates=(),
            reason="; ".join(missing_intel),
            dry_run=dry_run,
        )
        return _persist_receipt(root, res, dry_run=dry_run).to_dict()

    if dry_run and s1_client is None and s2_client is None:
        res = DoctrineCaptureResult(
            status="dry_run_preview",
            ok=True,
            timestamp_utc=now_utc,
            coverage_receipt=coverage_receipt,
            new_prompts_count=len(new_prompts),
            candidates=(),
            reason="Dry-run preview complete; skipped remote S1/S2 synthesis.",
            dry_run=True,
        )
        return _persist_receipt(root, res, dry_run=dry_run).to_dict()

    # 3. Load existing doctrine registry & run chunked System-1 semantic triage/dedup.
    existing_doctrine, existing_principles = _load_existing_doctrine(root)
    if s1_client is not None:
        s1_batches = _chunk_prompts_for_s1(new_prompts, batch_char_budget=s1_batch_char_budget)
        batch_results: list[tuple[list[HarvestedPromptV1], Any]] = []
        for batch in s1_batches:
            batch_raw = _call_injected_callable(
                s1_client,
                batch,
                existing_principles,
                model=MODEL_SLUG_JEV_1_16_0,
                existing_doctrine=existing_doctrine,
            )
            batch_results.append((batch, batch_raw))
            if isinstance(batch_raw, Mapping) and (
                batch_raw.get("ok") is False
                or (
                    str(batch_raw.get("status") or "").strip().lower() not in ("", "ok", "success")
                    and batch_raw.get("ok") is not True
                )
            ):
                break
        s1_raw = _merge_s1_batch_verdicts(batch_results)
    else:
        s1_raw = _run_default_s1_triage(
            new_prompts,
            existing_principles,
            batch_char_budget=s1_batch_char_budget,
        )

    has_new_doctrine, selected_prompts, s1_error = _normalize_s1_verdict(s1_raw, new_prompts)
    if s1_error:
        s1_status = (
            "max_tokens_exceeded"
            if "max_tokens_exceeded" in s1_error.lower()
            or (isinstance(s1_raw, Mapping) and str(s1_raw.get("status") or "").lower() == "max_tokens_exceeded")
            else (
                str(s1_raw.get("status") or "s1_error")
                if isinstance(s1_raw, Mapping) and s1_raw.get("status") not in (None, "", "ok")
                else "s1_error"
            )
        )
        res = DoctrineCaptureResult(
            status=s1_status,
            ok=False,
            timestamp_utc=now_utc,
            coverage_receipt=coverage_receipt,
            new_prompts_count=len(new_prompts),
            candidates=(),
            reason=f"System-1 triage failed: {s1_error}",
            dry_run=dry_run,
        )
        return _persist_receipt(root, res, dry_run=dry_run).to_dict()

    if not has_new_doctrine:
        if not dry_run:
            try:
                ensure_airgap_exclude(root, probe_filename=CURSOR_REL_PATH.name, create_dir=True)
            except AirgapViolationError as exc:
                blocked = DoctrineCaptureResult(
                    status="airgap_blocked",
                    ok=False,
                    timestamp_utc=now_utc,
                    coverage_receipt={**coverage_receipt, "airgap_ok": False},
                    new_prompts_count=len(new_prompts),
                    candidates=(),
                    reason=str(exc),
                    dry_run=dry_run,
                )
                return blocked.to_dict()
            updated_ids = set(seen_ids) | {p.prompt_id for p in new_prompts}
            updated_hashes = set(seen_hashes) | {_prompt_text_hash(p.text) for p in new_prompts}
            _save_cursor(
                cursor_path,
                seen_ids=updated_ids,
                seen_hashes=updated_hashes,
                timestamp_utc=now_utc,
                last_candidate_count=0,
            )
        res = DoctrineCaptureResult(
            status="no_new_doctrine",
            ok=True,
            timestamp_utc=now_utc,
            coverage_receipt=coverage_receipt,
            new_prompts_count=len(new_prompts),
            candidates=(),
            reason="System-1 determined unseen prompts contain no new doctrine beyond existing registry.",
            dry_run=dry_run,
            cursor_path=CURSOR_REL_PATH.as_posix() if not dry_run else None,
        )
        return _persist_receipt(root, res, dry_run=dry_run).to_dict()

    # 4. Assemble rich 1M-context snapshot & run uncapped System-2 synthesis.
    snapshot = _build_repo_snapshot(
        root,
        existing_doctrine=existing_doctrine,
        new_prompts=selected_prompts,
        max_context_files=max_context_files,
    )
    if s2_client is not None:
        s2_raw = _call_injected_callable(
            s2_client,
            snapshot,
            model=OPENROUTER_FLOOR_MODEL,
            provider=dict(OPENROUTER_FLOOR_PROVIDER),
            max_tokens=None,
        )
        raw_candidates = _extract_candidate_list(s2_raw)
        s2_error = None
    else:
        raw_candidates_opt, s2_error = _run_default_s2_synthesis(root, snapshot)
        raw_candidates = raw_candidates_opt or []

    if s2_error:
        res = DoctrineCaptureResult(
            status="intelligence_unavailable",
            ok=True,
            timestamp_utc=now_utc,
            coverage_receipt=coverage_receipt,
            new_prompts_count=len(new_prompts),
            candidates=(),
            reason=f"System-2 synthesis unavailable: {s2_error}",
            dry_run=dry_run,
        )
        return _persist_receipt(root, res, dry_run=dry_run).to_dict()

    valid_candidates, validation_errors = _validate_candidates(
        _dedupe_candidates(raw_candidates),
        existing_principles=existing_principles,
        repo_root=root,
    )

    # 5. Fail-closed airgap gate BEFORE writing any candidates or advancing cursor.
    raw_prompt_texts = [p.text for p in new_prompts]
    verdict = verify_public_plan_airgap(valid_candidates, raw_prompts=raw_prompt_texts)
    if not verdict.ok:
        violations_out = tuple(
            {
                "code": v.code,
                "field_path": v.field_path,
                "detail": v.detail,
            }
            for v in verdict.violations
        )
        blocked_res = DoctrineCaptureResult(
            status="airgap_blocked",
            ok=False,
            timestamp_utc=now_utc,
            coverage_receipt={**coverage_receipt, "airgap_ok": False},
            new_prompts_count=len(new_prompts),
            candidates=(),
            reason=f"Airgap gate blocked {len(violations_out)} violation(s); candidates not written.",
            dry_run=dry_run,
            airgap_violations=violations_out,
            validation_errors=tuple(validation_errors),
        )
        return _persist_receipt(root, blocked_res, dry_run=dry_run).to_dict()

    # 6. Persist candidates and cursor atomically under gitignored .ops/intent_archaeology/.
    written_candidates_path: str | None = None
    written_cursor_path: str | None = None
    if not dry_run:
        try:
            ensure_airgap_exclude(root, probe_filename=CANDIDATES_REL_PATH.name, create_dir=True)
        except AirgapViolationError as exc:
            blocked_res = DoctrineCaptureResult(
                status="airgap_blocked",
                ok=False,
                timestamp_utc=now_utc,
                coverage_receipt={**coverage_receipt, "airgap_ok": False},
                new_prompts_count=len(new_prompts),
                candidates=(),
                reason=str(exc),
                dry_run=dry_run,
                validation_errors=tuple(validation_errors),
            )
            return blocked_res.to_dict()

        candidates_payload = {
            "schema_version": "DoctrineCandidatesV1",
            "generated_utc": now_utc,
            "coverage_receipt": coverage_receipt,
            "candidates": valid_candidates,
            "validation_errors": validation_errors,
        }
        _atomic_write_json(candidates_path, candidates_payload)
        written_candidates_path = CANDIDATES_REL_PATH.as_posix()

        updated_ids = set(seen_ids) | {p.prompt_id for p in new_prompts}
        updated_hashes = set(seen_hashes) | {_prompt_text_hash(p.text) for p in new_prompts}
        _save_cursor(
            cursor_path,
            seen_ids=updated_ids,
            seen_hashes=updated_hashes,
            timestamp_utc=now_utc,
            last_candidate_count=len(valid_candidates),
        )
        written_cursor_path = CURSOR_REL_PATH.as_posix()

    res = DoctrineCaptureResult(
        status="captured",
        ok=True,
        timestamp_utc=now_utc,
        coverage_receipt=coverage_receipt,
        new_prompts_count=len(new_prompts),
        candidates=tuple(valid_candidates),
        reason="",
        dry_run=dry_run,
        validation_errors=tuple(validation_errors),
        candidates_path=written_candidates_path,
        cursor_path=written_cursor_path,
    )
    return _persist_receipt(root, res, dry_run=dry_run).to_dict()


__all__ = [
    "CANDIDATES_REL_PATH",
    "CAPTURE_RECEIPT_REL_PATH",
    "CURSOR_REL_PATH",
    "DEFAULT_DOCTRINE_REL_PATH",
    "OPENROUTER_FLOOR_MODEL",
    "OPENROUTER_FLOOR_PROVIDER",
    "DoctrineCaptureResult",
    "run_doctrine_capture",
    "validate_capture_candidates_s0",
]
