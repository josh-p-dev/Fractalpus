"""Hosted Jev System-1 calibrated semantic doc-truth and contradiction gate."""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import math
import sys
import time
from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT

URL_HTTPS_API_TYPESAFE_AI_V1_SYSTEMONE: str = HOSTED_JEV_ENDPOINT

_DEFAULT_EXCERPT_CHARS = 6000
_HEAD_EXCERPT_RATIO = 0.65
_CALL_ID_ATTRS = ("call_id", "request_id", "receipt_id", "provider_id")

_TRUTH_POLICY_BULLETS: tuple[str, ...] = (
    "Jev Vision and System-1 triage invoke the hosted HTTPS Jev API; never claim local-only, $0, or in-process Jev execution.",
    "Fractalpus uses a 3-substrate architecture: Python orchestration + Blood runtime + Rust Ghost Hands (never claim zero-Rust).",
    "v4.0.0 is FOOM (not 'Autonomous Multi-Repo Federation').",
)

_QUESTION_SPECS: tuple[dict[str, str], ...] = (
    {
        "id": "contradicts_hosted_jev_truth",
        "type": "noul",
        "label": "contradicts_hosted_jev_truth",
        "hint": "Doc must state Jev runs via the hosted HTTPS API (never local-only, $0, or in-process).",
        "instructions": (
            "Does this doc falsely claim Jev is local, $0, or in-process "
            "(contradicting the hosted HTTPS API)?"
        ),
    },
    {
        "id": "contradicts_3substrate_architecture",
        "type": "noul",
        "label": "contradicts_3substrate_architecture",
        "hint": "Doc must accurately reflect the Python + Blood + Rust Ghost Hands 3-substrate architecture.",
        "instructions": (
            "Does this doc falsely claim zero-Rust or omit/contradict the "
            "Python + Blood + Rust Ghost Hands 3-substrate architecture?"
        ),
    },
    {
        "id": "contradicts_version_or_roadmap_facts",
        "type": "noul",
        "label": "contradicts_version_or_roadmap_facts",
        "hint": "Align version, CLI/skill/role/blood-crate counts, and v4.0.0=FOOM with canonical S0 facts.",
        "instructions": (
            "Does this doc contradict the canonical release version, "
            "CLI/skill/role/blood-crate counts, or falsely call v4.0.0 "
            "'Autonomous Multi-Repo Federation' instead of FOOM?"
        ),
    },
    {
        "id": "has_stale_or_fabricated_claims",
        "type": "noul",
        "label": "has_stale_or_fabricated_claims",
        "hint": "Remove fabricated metrics, obsolete live-version prose presented as current, or semantic contradictions.",
        "instructions": (
            "Does this doc contain fabricated metrics, obsolete live-version "
            "prose presented as current, or clear semantic contradictions "
            "with the live repo facts?"
        ),
    },
)

_FACT_KEYS: tuple[str, ...] = (
    "version",
    "cli_count",
    "role_count",
    "level_count",
    "skill_count",
    "script_count",
    "blood_crate_count",
)


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _load_script_module(module_name: str) -> Any:
    """Load a module via ``fractalpus.<name>``, ``load_plugin_script``, or sibling ``scripts/<name>.py``."""
    from fractalpus.wheel_import_bridge import resolve_internal_module

    resolved = resolve_internal_module(module_name, fallback_script=module_name)
    if resolved is not None:
        return resolved

    script_path = _repo_root() / "scripts" / f"{module_name}.py"
    if not script_path.is_file():
        raise ImportError(f"Unable to locate script module {module_name} at {script_path}")

    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing

    spec = importlib.util.spec_from_file_location(module_name, script_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to build import spec for {script_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


def _resolve_jev_model() -> str:
    """Resolve the canonical Jev model slug dynamically via ``fractalpus.config_loader``."""
    cfg_mod = _load_script_module("config_loader")
    slug = getattr(cfg_mod, "MODEL_SLUG_JEV_1_16_0", None)
    if isinstance(slug, str) and slug.strip():
        return slug.strip()
    resolve_fn = getattr(cfg_mod, "resolve_jev_config", None)
    if callable(resolve_fn):
        jev_cfg = resolve_fn()
        if isinstance(jev_cfg, Mapping):
            model = jev_cfg.get("model")
            if isinstance(model, str) and model.strip():
                return model.strip()
    raise RuntimeError("Unable to resolve Jev model slug from fractalpus.config_loader")


try:
    from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
except ImportError:
    MODEL_SLUG_JEV_1_16_0: str = _resolve_jev_model()


def _load_jev_adapter() -> Any:
    return _load_script_module("jev_adapter")


def _build_excerpt(text: str, max_chars: int = _DEFAULT_EXCERPT_CHARS) -> str:
    """Return a bounded representative excerpt using smart head+tail slicing."""
    if len(text) <= max_chars:
        return text
    marker = "\n...[truncated middle for S1 excerpt]...\n"
    budget = max(0, max_chars - len(marker))
    head_len = int(budget * _HEAD_EXCERPT_RATIO)
    tail_len = budget - head_len
    if tail_len <= 0:
        return text[:max_chars]
    return f"{text[:head_len]}{marker}{text[-tail_len:]}"


def _build_doc_state(
    doc_path: str,
    doc_text: str,
    facts: Mapping[str, Any],
) -> dict[str, Any]:
    """Construct the concise S1 state payload for a single document."""
    canonical_facts: dict[str, Any] = {
        key: facts.get(key) for key in _FACT_KEYS if key in facts
    }
    return {
        "doc_path": doc_path,
        "canonical_facts": canonical_facts,
        "truth_policy": list(_TRUTH_POLICY_BULLETS),
        "doc_excerpt": _build_excerpt(doc_text),
    }


def _build_questions() -> list[dict[str, str]]:
    """Return calibrated System-1 ``noul`` questions in exact wire format."""
    return [
        {
            "id": spec["id"],
            "type": "noul",
            "instructions": spec["instructions"],
        }
        for spec in _QUESTION_SPECS
    ]


def _read_attr_or_key(obj: Any, name: str, default: Any = None) -> Any:
    if isinstance(obj, Mapping):
        return obj.get(name, default)
    return getattr(obj, name, default)


def _extract_call_id(result: Any) -> str | None:
    for attr in _CALL_ID_ATTRS:
        val = _read_attr_or_key(result, attr)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_latency_ms(result: Any, fallback_ms: int) -> int:
    raw = _read_attr_or_key(result, "latency_ms")
    if isinstance(raw, (int, float)) and not isinstance(raw, bool) and math.isfinite(raw):
        return max(0, int(raw))
    return max(0, int(fallback_ms))


def _extract_answer_map(result: Any) -> Mapping[str, Any] | None:
    for key in ("answer", "answers"):
        node = _read_attr_or_key(result, key)
        if isinstance(node, Mapping):
            return node
    return None


def _extract_noul_probability(answers: Mapping[str, Any] | None, qid: str) -> float | None:
    if not isinstance(answers, Mapping):
        return None
    node = answers.get(qid)
    if isinstance(node, Mapping):
        for field in ("noul", "probability", "value"):
            val = node.get(field)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(val):
                return float(val)
    elif isinstance(node, (int, float)) and not isinstance(node, bool) and math.isfinite(node):
        return float(node)
    return None


def _extract_error_message(result: Any) -> str:
    for key in ("http_error_summary", "error", "fallback_reason", "error_code"):
        val = _read_attr_or_key(result, key)
        if isinstance(val, str) and val.strip():
            return val.strip()
    status = _read_attr_or_key(result, "status")
    return f"jev_s1_failed (status={status!r})"


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _base_response(
    *,
    status: str,
    model: str | None,
    skipped_reason: str | None = None,
    jev_call_id: str | None = None,
    latency_ms: int = 0,
    docs_evaluated: int = 0,
    findings: list[dict[str, Any]] | None = None,
    raw_receipts: list[dict[str, Any]] | None = None,
    error: str | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "engine": "jev_s1",
        "hosted_endpoint": HOSTED_JEV_ENDPOINT,
        "status": status,
        "model": model,
        "jev_call_id": jev_call_id,
        "latency_ms": latency_ms,
        "docs_evaluated": docs_evaluated,
        "findings": findings if findings is not None else [],
        "raw_receipts": raw_receipts if raw_receipts is not None else [],
        "skipped_reason": skipped_reason,
    }
    if error is not None:
        payload["error"] = error
    return payload


def evaluate_docs_semantic_truth(
    facts: dict[str, Any],
    doc_texts: dict[str, str],
    *,
    offline: bool = False,
    threshold: float = 0.70,
    doc_limit: int | None = None,
    ask_pack_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Evaluate documents for semantic contradictions against live S0 facts via hosted Jev S1."""
    try:
        model = _resolve_jev_model()
    except Exception as exc:  # noqa: BLE001
        if offline:
            return _base_response(
                status="offline",
                model=None,
                skipped_reason="offline_mode",
            )
        return _base_response(
            status="error",
            model=None,
            error=f"model_resolution_failed: {exc}",
        )

    if offline:
        return _base_response(
            status="offline",
            model=model,
            skipped_reason="offline_mode",
        )

    adapter: Any | None = None
    if ask_pack_fn is None:
        try:
            adapter = _load_jev_adapter()
        except Exception as exc:  # noqa: BLE001
            return _base_response(
                status="error",
                model=model,
                error=f"jev_adapter_load_failed: {exc}",
            )
        is_configured_fn = getattr(adapter, "is_configured", None)
        if not callable(is_configured_fn) or not is_configured_fn():
            return _base_response(
                status="unconfigured",
                model=model,
                skipped_reason="JEV_API_KEY_missing",
            )
        effective_ask_pack: Callable[..., Any] = adapter.ask_pack
    else:
        effective_ask_pack = ask_pack_fn

    items = list(doc_texts.items())
    if doc_limit is not None:
        items = items[: max(0, int(doc_limit))]

    if not items:
        return _base_response(
            status="ok",
            model=model,
            docs_evaluated=0,
        )

    questions = _build_questions()
    findings: list[dict[str, Any]] = []
    raw_receipts: list[dict[str, Any]] = []
    total_latency_ms = 0
    last_call_id: str | None = None
    answered_model: str = model

    for doc_path, doc_text in items:
        text = doc_text if isinstance(doc_text, str) else str(doc_text)
        doc_sha = _sha256_text(text)
        state = _build_doc_state(doc_path, text, facts)

        t0 = time.monotonic()
        try:
            result = effective_ask_pack(
                state,
                questions,
                model=model,
                caller_scope="docs_sync.s1_jev_gate",
            )
        except Exception as exc:  # noqa: BLE001
            elapsed_ms = int((time.monotonic() - t0) * 1000)
            total_latency_ms += elapsed_ms
            return _base_response(
                status="error",
                model=answered_model,
                jev_call_id=last_call_id,
                latency_ms=total_latency_ms,
                docs_evaluated=len(raw_receipts),
                findings=findings,
                raw_receipts=raw_receipts,
                error=f"{doc_path}: {exc}",
            )
        elapsed_ms = int((time.monotonic() - t0) * 1000)
        doc_latency_ms = _extract_latency_ms(result, elapsed_ms)
        total_latency_ms += doc_latency_ms

        call_id = _extract_call_id(result)
        if call_id:
            last_call_id = call_id

        res_model = _read_attr_or_key(result, "answered_model") or _read_attr_or_key(
            result, "model"
        )
        if isinstance(res_model, str) and res_model.strip():
            answered_model = res_model.strip()

        res_status = _read_attr_or_key(result, "status", "ok")
        if res_status != "ok":
            err_msg = _extract_error_message(result)
            raw_receipts.append(
                {
                    "file": doc_path,
                    "doc_sha256": doc_sha,
                    "hosted_endpoint": HOSTED_JEV_ENDPOINT,
                    "status": res_status,
                    "jev_call_id": call_id,
                    "latency_ms": doc_latency_ms,
                    "error": err_msg,
                }
            )
            return _base_response(
                status="error",
                model=answered_model,
                jev_call_id=call_id or last_call_id,
                latency_ms=total_latency_ms,
                docs_evaluated=len(raw_receipts),
                findings=findings,
                raw_receipts=raw_receipts,
                error=f"{doc_path}: {err_msg}",
            )

        answers = _extract_answer_map(result)
        doc_scores: dict[str, float | None] = {}
        doc_finding_count = 0
        for spec in _QUESTION_SPECS:
            qid = spec["id"]
            prob = _extract_noul_probability(answers, qid)
            doc_scores[qid] = prob
            if prob is not None and prob >= threshold:
                doc_finding_count += 1
                findings.append(
                    {
                        "file": doc_path,
                        "question_id": qid,
                        "probability": prob,
                        "threshold": threshold,
                        "label": spec["label"],
                        "hint": spec["hint"],
                        "doc_sha256": doc_sha,
                    }
                )

        raw_receipts.append(
            {
                "file": doc_path,
                "doc_sha256": doc_sha,
                "hosted_endpoint": HOSTED_JEV_ENDPOINT,
                "status": "ok",
                "jev_call_id": call_id,
                "latency_ms": doc_latency_ms,
                "scores": doc_scores,
                "findings_count": doc_finding_count,
            }
        )

    final_status = "drift" if findings else "ok"
    return _base_response(
        status=final_status,
        model=answered_model,
        jev_call_id=last_call_id,
        latency_ms=total_latency_ms,
        docs_evaluated=len(raw_receipts),
        findings=findings,
        raw_receipts=raw_receipts,
    )
