"""Public package proxy and CLI facades for `<plugin_root>/scripts/jev_adapter.py`."""

from __future__ import annotations

import json as _json
import math as _math
from pathlib import Path as _Path
from typing import Any as _Any

from . import jev_receipts as _jev_receipts_mod
from ._paths import load_plugin_script as _load_plugin_script
from .conformal_gate import ConformalGate as _ConformalGate
from .jev_receipt_lock import (
    append_chained_jev_receipt as _append_chained_jev_receipt,
)
from .jev_receipt_lock import (
    ensure_locked_receipt_writer as _ensure_locked_receipt_writer,
)
from .jev_receipts import redact_error_summary as _redact_error_summary
from .jev_receipts import verify_receipt_chain as _verify_receipt_chain

_ensure_locked_receipt_writer(_jev_receipts_mod)
_mod = _load_plugin_script("jev_adapter")
_ensure_locked_receipt_writer(getattr(_mod, "_receipts_mod", None))
_ensure_locked_receipt_writer(_mod)

_reexported: list[str] = []
for _name, _val in vars(_mod).items():
    if not _name.startswith("_"):
        globals()[_name] = _val
        _reexported.append(_name)

__all__ = sorted(
    set(_reexported)
    | {
        "append_chained_jev_receipt",
        "run_cli_jev_probe",
        "run_cli_jev_calibrate",
        "run_cli_jev_triage",
    }
)

append_chained_jev_receipt = _append_chained_jev_receipt


def _verify_chain_bool(ledger: _Path) -> bool:
    if not ledger.is_file():
        return False
    try:
        return bool(_verify_receipt_chain(ledger).get("ok"))
    except Exception:
        return False


def run_cli_jev_probe(
    *,
    repo_root: str | _Path | None = None,
    mode: str = "text",
    prompt: str | None = None,
    image: str | _Path | None = None,
    model: str | None = None,
    receipts_path: str | _Path | None = None,
    capture_provenance: str = "repo_static_asset",
) -> dict[str, _Any]:
    """Run a text or vision Jev probe and verify its appended receipt chain."""
    root = _Path(repo_root).resolve() if repo_root is not None else _Path.cwd().resolve()
    ledger = (
        _Path(receipts_path)
        if receipts_path is not None
        else (root / ".ops" / "jev_receipts.jsonl")
    )
    effective_model = model or _mod.DEFAULT_MODEL
    norm_mode = str(mode).strip().lower()

    if norm_mode not in {"text", "vision"}:
        return {
            "ok": False,
            "mode": norm_mode,
            "model": effective_model,
            "status": "invalid",
            "latency_ms": 0,
            "call_id": None,
            "input_tokens": None,
            "output_tokens": None,
            "receipts_path": str(ledger),
            "receipt_verified": False,
            "result": None,
            "error": f"Unsupported mode: {mode!r} (expected 'text' or 'vision')",
        }

    if norm_mode == "text":
        effective_prompt = (
            prompt
            if (prompt is not None and str(prompt).strip())
            else "Does the statement '2 + 2 = 4' hold true?"
        )
        state = {"task": "cli_jev_probe", "mode": "text", "prompt": effective_prompt}
        questions = [
            {"id": "probe_ok", "type": "noul", "instructions": effective_prompt}
        ]
        try:
            decision = _mod.ask_pack(
                state,
                questions,
                model=effective_model,
                caller_scope="fractalpus.jev.probe.text",
                receipt_ledger_path=ledger,
                emit_receipt=True,
            )
        except Exception as exc:
            return {
                "ok": False,
                "mode": "text",
                "model": effective_model,
                "status": "unavailable",
                "latency_ms": 0,
                "call_id": None,
                "input_tokens": None,
                "output_tokens": None,
                "receipts_path": str(ledger),
                "receipt_verified": _verify_chain_bool(ledger),
                "result": None,
                "error": _redact_error_summary(f"{type(exc).__name__}: {exc}"),
            }

        receipt_verified = _verify_chain_bool(ledger)
        ok = decision.status == "ok"
        error = (
            None
            if ok
            else _redact_error_summary(
                decision.http_error_summary
                or decision.fallback_reason
                or decision.error_code
                or f"jev_status_{decision.status}"
            )
        )
        return {
            "ok": ok,
            "mode": "text",
            "model": (
                decision.answered_model
                or decision.requested_model
                or effective_model
            ),
            "status": decision.status,
            "latency_ms": int(decision.latency_ms),
            "call_id": decision.call_id,
            "input_tokens": decision.input_tokens,
            "output_tokens": decision.output_tokens,
            "receipts_path": str(ledger),
            "receipt_verified": receipt_verified,
            "result": decision.answer,
            "error": error,
        }

    # norm_mode == "vision"
    invalid_vision = {
        "ok": False,
        "mode": "vision",
        "model": effective_model,
        "status": "invalid",
        "latency_ms": 0,
        "image": str(image) if image is not None else None,
        "original_dimensions": None,
        "sent_dimensions": None,
        "image_digests": [],
        "call_id": None,
        "input_tokens": None,
        "output_tokens": None,
        "receipts_path": str(ledger),
        "receipt_verified": False,
        "result": None,
        "error": f"Missing or unreadable image file: {image}",
    }
    if image is None:
        return invalid_vision
    img_path = _Path(image)
    if not img_path.is_file():
        return invalid_vision
    try:
        raw_bytes = img_path.read_bytes()
    except OSError:
        return invalid_vision

    effective_prompt = (
        prompt
        if (prompt is not None and str(prompt).strip())
        else "Is the attached image legible and non-empty?"
    )
    state = {
        "task": "cli_jev_probe",
        "mode": "vision",
        "prompt": effective_prompt,
        "image": img_path.name,
    }
    questions = [
        {"id": "probe_ok", "type": "noul", "instructions": effective_prompt}
    ]
    try:
        decision = _mod.ask_pack(
            state,
            questions,
            model=effective_model,
            assets={img_path.name: raw_bytes},
            enable_images=True,
            capture_provenance=capture_provenance,
            caller_scope="fractalpus.jev.probe.vision",
            receipt_ledger_path=ledger,
            emit_receipt=True,
        )
    except Exception as exc:
        return {
            "ok": False,
            "mode": "vision",
            "model": effective_model,
            "status": "unavailable",
            "latency_ms": 0,
            "image": str(img_path),
            "original_dimensions": None,
            "sent_dimensions": None,
            "image_digests": [],
            "call_id": None,
            "input_tokens": None,
            "output_tokens": None,
            "receipts_path": str(ledger),
            "receipt_verified": _verify_chain_bool(ledger),
            "result": None,
            "error": _redact_error_summary(f"{type(exc).__name__}: {exc}"),
        }

    digests = [dict(d) for d in (decision.image_digests or ())]
    original_dimensions = None
    sent_dimensions = None
    if digests:
        d = digests[0]
        original_dimensions = d.get("original_dimensions") or (
            [d["width_px"], d["height_px"]]
            if d.get("width_px") and d.get("height_px")
            else None
        )
        sent_dimensions = d.get("sent_dimensions") or original_dimensions

    receipt_verified = _verify_chain_bool(ledger)
    ok = decision.status == "ok"
    error = (
        None
        if ok
        else _redact_error_summary(
            decision.http_error_summary
            or decision.fallback_reason
            or decision.error_code
            or f"jev_status_{decision.status}"
        )
    )
    return {
        "ok": ok,
        "mode": "vision",
        "model": (
            decision.answered_model
            or decision.requested_model
            or effective_model
        ),
        "status": decision.status,
        "latency_ms": int(decision.latency_ms),
        "image": str(img_path),
        "original_dimensions": original_dimensions,
        "sent_dimensions": sent_dimensions,
        "image_digests": digests,
        "call_id": decision.call_id,
        "input_tokens": decision.input_tokens,
        "output_tokens": decision.output_tokens,
        "receipts_path": str(ledger),
        "receipt_verified": receipt_verified,
        "result": decision.answer,
        "error": error,
    }


def run_cli_jev_calibrate(
    *,
    repo_root: str | _Path | None = None,
    receipts_path: str | _Path | None = None,
    alpha: float = 0.1,
) -> dict[str, _Any]:
    """Verify the Jev receipt chain and compute conformal calibration stats."""
    root = _Path(repo_root).resolve() if repo_root is not None else _Path.cwd().resolve()
    ledger = (
        _Path(receipts_path)
        if receipts_path is not None
        else (root / ".ops" / "jev_receipts.jsonl")
    )

    alpha_valid = (
        not isinstance(alpha, bool)
        and isinstance(alpha, (int, float))
        and _math.isfinite(float(alpha))
        and 0.0 < float(alpha) < 1.0
    )
    if not alpha_valid:
        alpha_out = (
            float(alpha)
            if (
                not isinstance(alpha, bool)
                and isinstance(alpha, (int, float))
                and _math.isfinite(float(alpha))
            )
            else None
        )
        return {
            "ok": False,
            "status": "invalid",
            "receipts_total": 0,
            "calibrated_samples": 0,
            "chain_valid": False,
            "alpha": alpha_out,
            "quantile_threshold": None,
            "abstain_rate": None,
            "gate": "ConformalGate",
            "decision_type": "ConformalDecision",
            "receipts_path": str(ledger),
            "tiers": {},
            "chain_errors": [],
            "error": f"Invalid alpha: {alpha!r} (expected finite float strictly in (0, 1))",
        }

    alpha_val = float(alpha)
    if not ledger.is_file():
        return {
            "ok": True,
            "status": "no_receipts",
            "receipts_total": 0,
            "calibrated_samples": 0,
            "chain_valid": True,
            "alpha": alpha_val,
            "quantile_threshold": None,
            "abstain_rate": None,
            "gate": "ConformalGate",
            "decision_type": "ConformalDecision",
            "receipts_path": str(ledger),
            "tiers": {},
            "chain_errors": [],
            "error": None,
        }

    chain = _verify_receipt_chain(ledger)
    chain_valid = bool(chain.get("ok"))
    chain_errors = [] if chain_valid else list(chain.get("errors", []))

    rows: list[dict[str, _Any]] = []
    try:
        raw_bytes = ledger.read_bytes()
        if raw_bytes.startswith(b"\xef\xbb\xbf"):
            raw_bytes = raw_bytes[3:]
        text = raw_bytes.decode("utf-8", errors="replace")
        for line in text.splitlines():
            stripped = line.strip()
            if not stripped:
                continue
            try:
                obj = _json.loads(stripped)
            except _json.JSONDecodeError:
                continue
            if isinstance(obj, dict) and obj.get("record_type") != "rotation_anchor":
                rows.append(obj)
    except OSError:
        rows = []

    receipts_total = len(rows)
    if receipts_total == 0:
        return {
            "ok": chain_valid,
            "status": "no_receipts",
            "receipts_total": 0,
            "calibrated_samples": 0,
            "chain_valid": chain_valid,
            "alpha": alpha_val,
            "quantile_threshold": None,
            "abstain_rate": None,
            "gate": "ConformalGate",
            "decision_type": "ConformalDecision",
            "receipts_path": str(ledger),
            "tiers": {},
            "chain_errors": chain_errors,
            "error": None if chain_valid else "Receipt hash chain verification failed",
        }

    gate = _ConformalGate(
        alpha_target=alpha_val,
        alpha_min=min(0.01, alpha_val),
        alpha_max=max(0.50, alpha_val),
        n_min=5,
    )
    ing = gate.ingest_jev_receipts(rows)
    calibrated_samples = ing["ingested"]
    observations = ing["observations"]

    quantile_threshold: float | None = None
    if calibrated_samples >= gate.n_min:
        sorted_scores = sorted(s for _, s, _ in observations)
        n = len(sorted_scores)
        q_level = _math.ceil((n + 1) * (1.0 - alpha_val)) / n
        if q_level >= 1.0:
            quantile_threshold = float(sorted_scores[-1])
        elif q_level <= 0.0:
            quantile_threshold = float(sorted_scores[0])
        else:
            idx = max(0, min(n - 1, _math.ceil(q_level * n) - 1))
            quantile_threshold = float(sorted_scores[idx])

    abstain_rate: float | None = None
    if calibrated_samples > 0:
        escalated = sum(
            1
            for tier, score, row_status in observations
            if gate.evaluate(tier, score, jev_status=row_status).should_escalate
        )
        abstain_rate = round(escalated / calibrated_samples, 4)

    tiers = {
        tier: {
            "n_samples": len(t_state.scores),
            "threshold": gate.threshold_for(tier),
            "alpha": round(t_state.alpha, 6),
            "error_count": t_state.error_count,
        }
        for tier, t_state in gate._tiers.items()
        if t_state.total_seen > 0
    }

    status = (
        "no_receipts"
        if receipts_total == 0
        else (
            "insufficient_samples"
            if calibrated_samples < gate.n_min
            else "calibrated"
        )
    )
    return {
        "ok": bool(chain_valid),
        "status": status,
        "receipts_total": receipts_total,
        "calibrated_samples": calibrated_samples,
        "chain_valid": chain_valid,
        "alpha": alpha_val,
        "quantile_threshold": quantile_threshold,
        "abstain_rate": abstain_rate,
        "gate": "ConformalGate",
        "decision_type": "ConformalDecision",
        "receipts_path": str(ledger),
        "tiers": tiers,
        "chain_errors": chain_errors,
        "error": None if chain_valid else "Receipt hash chain verification failed",
    }


def run_cli_jev_triage(
    *,
    repo_root: str | _Path | None = None,
    base: str = "origin/main",
    head: str = "HEAD",
    files: list[str] | None = None,
    pr_body: str = "",
    pr_body_file: str | _Path | None = None,
    traces_path: str | _Path | None = None,
    receipts_path: str | _Path | None = None,
    model: str | None = None,
    live: bool = False,
    force_live: bool = False,
    offline: bool = False,
    full_borax: bool = False,
) -> dict[str, _Any]:
    """Run the Jev System-1 pre-PR triage reflex and return a JSON-serializable dict."""
    from .jev_triage_reflex import run_jev_triage_reflex as _run_jev_triage_reflex

    report = _run_jev_triage_reflex(
        repo_root=repo_root,
        base=base,
        head=head,
        files=files,
        pr_body=pr_body,
        pr_body_file=pr_body_file,
        traces_path=traces_path,
        receipts_path=receipts_path,
        model=model or _mod.DEFAULT_MODEL,
        live=live,
        force_live=force_live,
        offline=offline,
        full_borax=full_borax,
    )
    return report.to_dict()


def __getattr__(name: str):
    try:
        return getattr(_mod, name)
    except AttributeError as exc:
        raise AttributeError(
            f"module {__name__!r} has no attribute {name!r}"
        ) from exc


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(dir(_mod)))


if __name__ == "__main__":
    raise SystemExit(_mod.main())
