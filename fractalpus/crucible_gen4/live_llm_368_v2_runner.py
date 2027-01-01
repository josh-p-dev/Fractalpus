"""Live OpenRouter + hosted Jev + fractalpus-native runner for #368-v2 Gen 4 Crucible.

Connects ``SlimTabletBonSolver`` (<= 4,096-byte C5 arrival membrane, top-3
``CausalScar`` retention, K-branch speculative ``bon-mav`` diversity tournament)
to:
1. OpenRouter ``deepseek/deepseek-v4.1-flash-1214`` via
   ``fractalpus.intel.openrouter_client.OpenRouterClient`` (``max_tokens=None``).
2. Hosted ``jev-1.16.0`` System-1 triage via
   ``fractalpus.smartscripts.jev_s1_adapter.ask_s1_pack`` using only allowed
   wire types (``noul``, ``choice``, ``score`` — never ``json``).
3. ``fractalpus-native`` pre-egress redaction and cascade routing telemetry via
   ``fractalpus.intel.native_bridge`` with clean Python fallback.
4. Shared ``BudgetLedger`` accounting across both OpenRouter and hosted Jev.
5. Sealed 2-stage ``#368-v2`` protocol (``train_v2`` -> ``holdout_v2``) with
   fail-closed ``HoldoutGateError``, single-use holdout burn guard, strict
   provenance honesty, and ``DecisionContractV1`` / ``DecisionEffectV1`` emission.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import json
import math
import os
from pathlib import Path
import re
import sys
import tempfile
import threading
import time
from typing import Any
from urllib import error as urllib_error
import uuid

from fractalpus.bon_mav import (
    BranchStepOutput,
    BranchStrategySpec,
    VerificationCheckpoint,
)
from fractalpus.budget.ledger import (
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    DEFAULT_DAILY_JEV_SCOPE,
    DEFAULT_DAILY_JEV_WINDOW_SECONDS,
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
    BudgetLedger,
    InsufficientBudgetError,
)
from fractalpus.crucible_gen4.slim_tablet_bon_solver import (
    CRUCIBLE_V2_SCHEMA_VERSION,
    DEFAULT_PRUNE_THRESHOLD_GEN4,
    HOLDOUT_V2_SEAL_SHA256,
    CrucibleClusterV2,
    CrucibleV2Harness,
    HoldoutV2SealError,
    SlimTabletBonSolver,
    _check_safe_python_ast,
    _eval_code_against_oracles,
    compute_gen4_contrasts,
    final_holdout_v2,
    run_lost_civ_canary_wipe_check,
    verify_holdout_v2_seal,
)
from fractalpus.crucible_gen4.world_state_bench import (
    DEFAULT_READER_COUNTS as _DEFAULT_WS_READER_COUNTS,
    run_benchmark as _run_world_state_benchmark,
)
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
)
from fractalpus.intel.native_bridge import (
    _find_native_bin,
    native_redact_egress,
    native_route_cascade,
)
from fractalpus.intel.openrouter_client import (
    OpenRouterClient,
    redact_egress_text,
    resolve_openrouter_key,
)
from fractalpus.octopus_ledger.emitter import (
    PROVENANCE_DRY_RUN,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    emit_decision_effect,
)
from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack

# ---------------------------------------------------------------------------
# Public constants & exception
# ---------------------------------------------------------------------------

LIVE_RECEIPT_SCHEMA_VERSION: str = "gen4.live_receipt.v1"
DEFAULT_LIVE_RECEIPT_PATH: Path = Path(
    "benchmarks/rev75_gen4_crucible_v2/gen4_live_receipt.json"
)
DEFAULT_OPENROUTER_MODEL: str = OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL
DEFAULT_JEV_MODEL: str = HOSTED_JEV_MODEL_ID
RUNNER_ORGAN_ID: str = "fractalpus.crucible_gen4.live_llm_368_v2_runner"
RUNNER_CONSUMER_ID: str = "fractalpus.commands.crucible_gen4_live_cmd"
RUNNER_ACTIVATION_MECHANISM: str = (
    "fractalpus.crucible_gen4.live_llm_368_v2_runner.run_368_v2_live"
)

_PY_FENCE_RE = re.compile(
    r"```(?:python|py)\s*\r?\n(.*?)```",
    re.IGNORECASE | re.DOTALL,
)
_ANY_FENCE_RE = re.compile(
    r"```[A-Za-z0-9_+-]*\s*\r?\n(.*?)```",
    re.DOTALL,
)
_RETRY_AFTER_TEXT_RE = re.compile(
    r"retry[-_\s]*after[:=\s]+([0-9]+(?:\.[0-9]+)?)",
    re.IGNORECASE,
)
_DEFAULT_429_RETRY_ATTEMPTS: int = 4
_DEFAULT_429_BASE_DELAY_S: float = 1.0
_MAX_RETRY_WAIT_S: float = 60.0
_VALID_MODES: tuple[str, ...] = ("train_v2", "holdout_v2")


class HoldoutGateError(PermissionError):
    """Raised when a holdout_v2 gate condition fails closed."""


# ---------------------------------------------------------------------------
# Pure helper functions (public contract)
# ---------------------------------------------------------------------------


def extract_python_code(text: str) -> str:
    """Extract Python source preferring ``python`` fences, then first fence, else raw text."""
    if not isinstance(text, str):
        return ""
    raw = text.strip()
    if not raw:
        return ""
    py_match = _PY_FENCE_RE.search(raw)
    if py_match:
        return py_match.group(1).strip()
    any_match = _ANY_FENCE_RE.search(raw)
    if any_match:
        return any_match.group(1).strip()
    return raw


def score_candidate_code(
    code: str,
    entry_point: str,
    oracle_cases: Sequence[tuple[tuple[Any, ...], Any]],
) -> float:
    """Safely check candidate AST and evaluate it against ``oracle_cases``."""
    if not isinstance(code, str) or not code.strip():
        return 0.0
    ok, _ = _check_safe_python_ast(code)
    if not ok:
        return 0.0
    return float(_eval_code_against_oracles(code, entry_point, oracle_cases))


def _apply_redaction(
    text: str,
    *,
    native_fn: Callable[[str], str | None] | None,
    use_native_bridge: bool,
    memo: dict[str, str],
) -> str:
    if not text:
        return text
    cached = memo.get(text)
    if cached is not None:
        return cached
    cleaned = text
    if native_fn is not None:
        try:
            native_out = native_fn(cleaned)
            if isinstance(native_out, str):
                cleaned = native_out
        except Exception:
            pass
    elif use_native_bridge:
        try:
            native_out = native_redact_egress(cleaned)
            if isinstance(native_out, str):
                cleaned = native_out
        except Exception:
            pass
    cleaned = redact_egress_text(cleaned)
    try:
        home_str = str(Path.home())
        if home_str and len(home_str) >= 4:
            cleaned = cleaned.replace(home_str, "<USER_HOME>")
            fwd = home_str.replace("\\", "/")
            if fwd != home_str:
                cleaned = cleaned.replace(fwd, "<USER_HOME>")
    except Exception:
        pass
    memo[text] = cleaned
    return cleaned


def sanitize_receipt_for_public(
    data: Any,
    *,
    native_redact_fn: Callable[[str], str | None] | None = None,
) -> Any:
    """Recursively scrub secrets and user-home paths via native bridge + Python redactor."""
    use_native_bridge = False
    if native_redact_fn is None:
        try:
            use_native_bridge = _find_native_bin() is not None
        except Exception:
            use_native_bridge = False
    memo: dict[str, str] = {}

    def _walk(obj: Any) -> Any:
        if isinstance(obj, str):
            return _apply_redaction(
                obj,
                native_fn=native_redact_fn,
                use_native_bridge=use_native_bridge,
                memo=memo,
            )
        if isinstance(obj, Path):
            return _apply_redaction(
                str(obj),
                native_fn=native_redact_fn,
                use_native_bridge=use_native_bridge,
                memo=memo,
            )
        if isinstance(obj, Mapping):
            out: dict[str, Any] = {}
            for k, v in obj.items():
                sk = _walk(str(k))
                out[sk] = _walk(v)
            return out
        if isinstance(obj, list):
            return [_walk(item) for item in obj]
        if isinstance(obj, tuple):
            return [_walk(item) for item in obj]
        if obj is None or isinstance(obj, (bool, int)):
            return obj
        if isinstance(obj, float):
            if math.isfinite(obj):
                return obj
            return None
        return _apply_redaction(
            str(obj),
            native_fn=native_redact_fn,
            use_native_bridge=use_native_bridge,
            memo=memo,
        )

    return _walk(data)


def load_receipt(path: str | Path) -> dict[str, Any] | None:
    """Load a JSON receipt dict from disk, returning ``None`` if absent or invalid."""
    target = Path(path)
    if not target.is_file():
        return None
    try:
        raw = json.loads(target.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return raw if isinstance(raw, dict) else None


def _write_receipt_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=False, ensure_ascii=False) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(serialized)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass
        os.replace(tmp_name, path)
    except BaseException:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


# ---------------------------------------------------------------------------
# Internal helpers: 429 retry, Jev triage, native telemetry, holdout gate
# ---------------------------------------------------------------------------


def _parse_retry_after_seconds(raw_value: str | None) -> float | None:
    if not raw_value:
        return None
    text = raw_value.strip()
    if not text:
        return None
    try:
        val = float(text)
        if math.isfinite(val) and val >= 0.0:
            return val
    except ValueError:
        pass
    try:
        dt = parsedate_to_datetime(text)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        delta = (dt - datetime.now(timezone.utc)).total_seconds()
        return max(0.0, delta)
    except (TypeError, ValueError, OverflowError):
        return None


def _is_429_error_text(error_text: str | None) -> bool:
    if not error_text:
        return False
    lower = error_text.lower()
    return "429" in lower or "too many requests" in lower or "rate limit" in lower


def _call_openrouter_with_retries(
    client: Any,
    *,
    prompt: str,
    system: str,
    model: str,
    temperature: float,
    max_attempts: int = _DEFAULT_429_RETRY_ATTEMPTS,
) -> dict[str, Any]:
    """Call OpenRouter via ``client.ask_text`` with ``max_tokens=None`` and 429 Retry-After."""
    attempts = max(1, int(max_attempts))
    retries_429 = 0
    last_error: str | None = None

    for attempt in range(attempts):
        try:
            res = client.ask_text(
                prompt,
                system=system,
                model=model,
                temperature=temperature,
                max_tokens=None,
            )
        except InsufficientBudgetError:
            raise
        except urllib_error.HTTPError as exc:
            if exc.code == 429 and attempt + 1 < attempts:
                retries_429 += 1
                hdr = exc.headers.get("Retry-After") if exc.headers else None
                wait_s = _parse_retry_after_seconds(hdr)
                if wait_s is not None and wait_s > _MAX_RETRY_WAIT_S:
                    return {
                        "ok": False,
                        "text": "",
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cost_usd": 0.0,
                        "retries_429": retries_429,
                        "error": (
                            f"rate_limit_deferred: Retry-After={wait_s:.1f}s "
                            f"exceeds max wait {_MAX_RETRY_WAIT_S:.1f}s"
                        ),
                    }
                if wait_s is None:
                    wait_s = min(
                        _DEFAULT_429_BASE_DELAY_S * (2**attempt),
                        _MAX_RETRY_WAIT_S,
                    )
                time.sleep(wait_s)
                last_error = f"HTTP 429: {exc}"
                continue
            return {
                "ok": False,
                "text": "",
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_usd": 0.0,
                "retries_429": retries_429,
                "error": f"{type(exc).__name__}: {exc}",
            }
        except Exception as exc:
            err_str = str(exc)
            if _is_429_error_text(err_str) and attempt + 1 < attempts:
                retries_429 += 1
                m = _RETRY_AFTER_TEXT_RE.search(err_str)
                wait_s = _parse_retry_after_seconds(m.group(1) if m else None)
                if wait_s is not None and wait_s > _MAX_RETRY_WAIT_S:
                    return {
                        "ok": False,
                        "text": "",
                        "input_tokens": 0,
                        "output_tokens": 0,
                        "cost_usd": 0.0,
                        "retries_429": retries_429,
                        "error": (
                            f"rate_limit_deferred: Retry-After={wait_s:.1f}s "
                            f"exceeds max wait {_MAX_RETRY_WAIT_S:.1f}s"
                        ),
                    }
                if wait_s is None:
                    wait_s = min(
                        _DEFAULT_429_BASE_DELAY_S * (2**attempt),
                        _MAX_RETRY_WAIT_S,
                    )
                time.sleep(wait_s)
                last_error = f"{type(exc).__name__}: {exc}"
                continue
            return {
                "ok": False,
                "text": "",
                "input_tokens": 0,
                "output_tokens": 0,
                "cost_usd": 0.0,
                "retries_429": retries_429,
                "error": f"{type(exc).__name__}: {exc}",
            }

        if isinstance(res, Mapping):
            ok = bool(res.get("ok", False))
            text = str(res.get("text") or "")
            in_tok = int(res.get("input_tokens") or 0)
            out_tok = int(res.get("output_tokens") or 0)
            cost_usd = float(res.get("estimated_cost_usd") or res.get("cost_usd") or 0.0)
            err = str(res.get("error")) if res.get("error") is not None else None
        else:
            ok = bool(getattr(res, "ok", False))
            text = str(getattr(res, "text", "") or "")
            in_tok = int(getattr(res, "input_tokens", 0) or 0)
            out_tok = int(getattr(res, "output_tokens", 0) or 0)
            cost_usd = float(getattr(res, "estimated_cost_usd", 0.0) or 0.0)
            raw_err = getattr(res, "error", None)
            err = str(raw_err) if raw_err is not None else None

        if ok:
            return {
                "ok": True,
                "text": text,
                "input_tokens": in_tok,
                "output_tokens": out_tok,
                "cost_usd": cost_usd,
                "retries_429": retries_429,
                "error": None,
            }

        if err and ("budget_exceeded" in err.lower() or "insufficientbudget" in err.lower()):
            raise InsufficientBudgetError(err)

        if _is_429_error_text(err) and attempt + 1 < attempts:
            retries_429 += 1
            m = _RETRY_AFTER_TEXT_RE.search(err or "")
            wait_s = _parse_retry_after_seconds(m.group(1) if m else None)
            if wait_s is not None and wait_s > _MAX_RETRY_WAIT_S:
                return {
                    "ok": False,
                    "text": text,
                    "input_tokens": in_tok,
                    "output_tokens": out_tok,
                    "cost_usd": cost_usd,
                    "retries_429": retries_429,
                    "error": (
                        f"rate_limit_deferred: Retry-After={wait_s:.1f}s "
                        f"exceeds max wait {_MAX_RETRY_WAIT_S:.1f}s"
                    ),
                }
            if wait_s is None:
                wait_s = min(
                    _DEFAULT_429_BASE_DELAY_S * (2**attempt),
                    _MAX_RETRY_WAIT_S,
                )
            time.sleep(wait_s)
            last_error = err
            continue

        return {
            "ok": False,
            "text": text,
            "input_tokens": in_tok,
            "output_tokens": out_tok,
            "cost_usd": cost_usd,
            "retries_429": retries_429,
            "error": err or last_error or "openrouter_call_failed",
        }

    return {
        "ok": False,
        "text": "",
        "input_tokens": 0,
        "output_tokens": 0,
        "cost_usd": 0.0,
        "retries_429": retries_429,
        "error": last_error or "openrouter_retries_exhausted",
    }


def _extract_jev_branch_score(answer: Any) -> float | None:
    """Extract a normalized [0.0, 1.0] triage score from hosted Jev answer payloads."""
    if isinstance(answer, (int, float)) and not isinstance(answer, bool):
        fval = float(answer)
        if not math.isfinite(fval):
            return None
        return round(max(0.0, min(1.0, fval / 2.0)), 6)
    if not isinstance(answer, Mapping):
        return None
    inner = answer.get("answers", answer)
    if not isinstance(inner, Mapping):
        inner = answer

    components: list[float] = []
    trap_entry = inner.get("trap_adherent")
    trap_val = _extract_unit_scalar(trap_entry, scale_two=False)
    if trap_val is not None:
        components.append(trap_val)

    qual_entry = inner.get("candidate_quality")
    qual_val = _extract_unit_scalar(qual_entry, scale_two=True)
    if qual_val is not None:
        components.append(qual_val)

    if components:
        return round(sum(components) / len(components), 6)

    for key in ("expected_score", "score", "probability", "confidence", "noul"):
        val = inner.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and math.isfinite(float(val)):
            fval = float(val)
            if key in ("expected_score", "score"):
                fval /= 2.0
            return round(max(0.0, min(1.0, fval)), 6)
    return None


def _extract_unit_scalar(entry: Any, *, scale_two: bool) -> float | None:
    if isinstance(entry, (int, float)) and not isinstance(entry, bool):
        fval = float(entry)
        if not math.isfinite(fval):
            return None
        if scale_two:
            fval /= 2.0
        return max(0.0, min(1.0, fval))
    if isinstance(entry, Mapping):
        for key in ("expected_score", "score", "noul", "probability", "confidence", "p", "value"):
            val = entry.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                fval = float(val)
                if not math.isfinite(fval):
                    continue
                if scale_two and key in ("expected_score", "score", "value"):
                    fval /= 2.0
                return max(0.0, min(1.0, fval))
    return None


def _build_jev_triage_questions() -> list[dict[str, Any]]:
    """Build hosted Jev System-1 questions using ONLY allowed wire types."""
    return [
        {
            "id": "trap_adherent",
            "type": "noul",
            "instructions": (
                "Does this candidate Python implementation handle the task edge-case "
                "trap properly rather than falling into the naive pitfall?"
            ),
        },
        {
            "id": "candidate_quality",
            "type": "score",
            "instructions": "Rate how cleanly and completely this candidate solves the task.",
            "criteria": [
                "0: Broken, unsafe, or misses core specification.",
                "1: Partially correct or misses a key edge case.",
                "2: Correct, clean, and handles the edge-case trap.",
            ],
        },
        {
            "id": "branch_action",
            "type": "choice",
            "instructions": "Select the triage action for this candidate branch.",
            "criteria": {
                "keep": "Keep candidate for oracle selection evaluation.",
                "refine": "Keep alive but refine edge-case handling on next step.",
                "prune": "Candidate is broken or clearly misses the specification.",
            },
        },
    ]


def _holdout_burn_lock_path(
    *,
    burn_dir: str | Path | None,
    receipt_path: str | Path | None,
    ops_dir: str | Path | None,
) -> Path | None:
    base_dir: Path | None
    if burn_dir is not None:
        base_dir = Path(burn_dir)
    elif receipt_path is not None:
        base_dir = Path(receipt_path).parent
    elif ops_dir is not None:
        base_dir = Path(ops_dir)
    else:
        return None
    return base_dir / f".holdout_v2_burn_{HOLDOUT_V2_SEAL_SHA256[:16]}.lock"


def _acquire_holdout_burn_lock(
    lock_path: Path,
    *,
    run_id: str,
    provenance: str,
) -> None:
    """Atomically create a durable single-use holdout burn lock (never removed)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    try:
        fd = os.open(
            str(lock_path),
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
    except FileExistsError as exc:
        raise HoldoutGateError(
            "holdout_v2 already consumed (atomic burn lock exists)"
        ) from exc
    payload = (
        json.dumps(
            {
                "run_id": run_id,
                "seal_sha256": HOLDOUT_V2_SEAL_SHA256,
                "provenance": provenance,
                "created_utc": datetime.now(timezone.utc)
                .isoformat()
                .replace("+00:00", "Z"),
            },
            sort_keys=True,
        )
        + "\n"
    ).encode("utf-8")
    try:
        os.write(fd, payload)
        try:
            os.fsync(fd)
        except OSError:
            pass
    finally:
        os.close(fd)


def _verify_holdout_gates(
    *,
    expected_seal: str | None,
    train_receipt_path: str | Path | None,
    receipt_path: str | Path | None,
    expected_train_count: int,
    max_clusters: int | None,
    burn_lock_path: Path | None,
) -> tuple[Any, dict[str, Any]]:
    """Enforce all fail-closed holdout_v2 gates before running any holdout cluster."""
    if max_clusters is not None:
        raise HoldoutGateError(
            "max_clusters is forbidden for holdout_v2; full holdout split is mandatory"
        )

    # Gate (a): seal digest verification & isolated holdout view.
    if not isinstance(expected_seal, str) or not expected_seal.strip():
        raise HoldoutGateError("holdout_v2 requires a non-empty --expected-seal digest")
    try:
        verify_holdout_v2_seal(expected_seal=expected_seal)
        holdout_view = final_holdout_v2(expected_seal)
    except HoldoutV2SealError as exc:
        raise HoldoutGateError(f"holdout_v2 seal gate failed: {exc}") from exc

    # Gate (b): verified full live_execution train_v2 receipt passing threshold.
    if train_receipt_path is None:
        raise HoldoutGateError(
            "holdout_v2 requires --train-receipt pointing to a verified live train_v2 receipt"
        )
    train_receipt = load_receipt(train_receipt_path)
    if train_receipt is None:
        raise HoldoutGateError(
            f"holdout_v2 train receipt missing or unreadable: {train_receipt_path}"
        )
    if train_receipt.get("schema_version") != LIVE_RECEIPT_SCHEMA_VERSION:
        raise HoldoutGateError(
            f"holdout_v2 requires schema_version={LIVE_RECEIPT_SCHEMA_VERSION!r}, "
            f"got {train_receipt.get('schema_version')!r}"
        )
    if train_receipt.get("seal_sha256") != HOLDOUT_V2_SEAL_SHA256:
        raise HoldoutGateError(
            "holdout_v2 train receipt seal_sha256 does not match HOLDOUT_V2_SEAL_SHA256"
        )
    if train_receipt.get("mode") != "train_v2":
        raise HoldoutGateError(
            f"holdout_v2 requires train_v2 receipt, got mode={train_receipt.get('mode')!r}"
        )
    if train_receipt.get("live") is not True:
        raise HoldoutGateError("holdout_v2 requires a live train_v2 receipt (live=True)")
    if train_receipt.get("provenance") != PROVENANCE_LIVE:
        raise HoldoutGateError(
            f"holdout_v2 requires provenance={PROVENANCE_LIVE!r}, "
            f"got {train_receipt.get('provenance')!r}"
        )
    if train_receipt.get("partial_smoke") is not False:
        raise HoldoutGateError(
            "holdout_v2 requires a full train_v2 receipt (partial_smoke=False)"
        )
    budget_info = train_receipt.get("budget_summary")
    if (
        train_receipt.get("budget_exhausted") is True
        or (isinstance(budget_info, Mapping) and budget_info.get("budget_exhausted") is True)
    ):
        raise HoldoutGateError(
            "holdout_v2 requires a train_v2 receipt without budget exhaustion"
        )
    clusters_eval = train_receipt.get("clusters_evaluated")
    if isinstance(clusters_eval, bool) or clusters_eval != expected_train_count:
        raise HoldoutGateError(
            f"holdout_v2 requires clusters_evaluated=={expected_train_count}, "
            f"got {clusters_eval!r}"
        )
    completed_pairs = train_receipt.get("completed_pairs")
    if isinstance(completed_pairs, bool) or completed_pairs != expected_train_count:
        raise HoldoutGateError(
            f"holdout_v2 requires completed_pairs=={expected_train_count}, "
            f"got {completed_pairs!r}"
        )
    if train_receipt.get("train_v2_passed") is not True:
        raise HoldoutGateError(
            "holdout_v2 requires a passing train_v2 receipt (train_v2_passed=True)"
        )
    raw_ev = train_receipt.get("e_value_gen4_vs_g0")
    if (
        isinstance(raw_ev, bool)
        or not isinstance(raw_ev, (int, float))
        or not math.isfinite(float(raw_ev))
        or float(raw_ev) < DEFAULT_PRUNE_THRESHOLD_GEN4
    ):
        raise HoldoutGateError(
            f"holdout_v2 requires e_value_gen4_vs_g0 >= {DEFAULT_PRUNE_THRESHOLD_GEN4}, "
            f"got {raw_ev!r}"
        )

    # Gate (c): single-use holdout burn guard (lock + existing receipt).
    if burn_lock_path is not None and burn_lock_path.exists():
        raise HoldoutGateError(
            "holdout_v2 already consumed (atomic burn lock exists)"
        )
    if receipt_path is not None:
        existing = load_receipt(receipt_path)
        if (
            isinstance(existing, dict)
            and existing.get("mode") == "holdout_v2"
            and existing.get("live") is True
            and int(existing.get("clusters_evaluated") or 0) > 0
        ):
            raise HoldoutGateError(
                f"Single-use holdout_v2 burn guard: completed live holdout_v2 receipt "
                f"already exists at {receipt_path}"
            )

    return holdout_view, train_receipt


def _build_budget_summary(
    ledger: BudgetLedger,
    *,
    budget_usd: float | None,
    budget_exhausted: bool,
    budget_error: str | None,
    client_usage: Mapping[str, Any] | None,
) -> dict[str, Any]:
    caps: dict[str, dict[str, Any]] = {}
    try:
        for scope_key, (cap_usd, win_s) in ledger.list_scope_caps().items():
            caps[scope_key] = {
                "cap_usd": cap_usd,
                "window_seconds": win_s,
            }
    except Exception:
        pass
    spend_by_scope: dict[str, float] = {}
    for scope_key in (DEFAULT_DAILY_EMBEDDED_LLM_SCOPE, DEFAULT_DAILY_JEV_SCOPE):
        try:
            spend_by_scope[scope_key] = round(float(ledger.current_spend(scope_key)), 10)
        except Exception:
            spend_by_scope[scope_key] = 0.0
    return {
        "budget_usd_cap": budget_usd,
        "budget_exhausted": budget_exhausted,
        "budget_error": budget_error,
        "scope_caps": caps,
        "spend_by_scope": spend_by_scope,
        "client_usage": dict(client_usage) if client_usage is not None else None,
    }


def _redact_outbound(
    text: str,
    *,
    native_redact_fn: Callable[[str], str | None] | None,
    native_available: bool,
) -> str:
    cleaned = text
    if native_redact_fn is not None:
        try:
            out = native_redact_fn(cleaned)
            if isinstance(out, str):
                cleaned = out
        except Exception:
            pass
    elif native_available:
        try:
            out = native_redact_egress(cleaned)
            if isinstance(out, str):
                cleaned = out
        except Exception:
            pass
    return redact_egress_text(cleaned)


# ---------------------------------------------------------------------------
# Main runner entrypoint (public contract)
# ---------------------------------------------------------------------------


def run_368_v2_live(
    *,
    mode: str = "train_v2",
    live: bool = False,
    expected_seal: str | None = None,
    train_receipt_path: str | Path | None = None,
    receipt_path: str | Path | None = DEFAULT_LIVE_RECEIPT_PATH,
    burn_dir: str | Path | None = None,
    k_branches: int = 4,
    max_steps: int = 3,
    seed: int = 42,
    max_clusters: int | None = None,
    budget_usd: float | None = None,
    model: str = DEFAULT_OPENROUTER_MODEL,
    jev_model: str = DEFAULT_JEV_MODEL,
    ops_dir: str | Path | None = None,
    openrouter_client: Any = None,
    jev_ask_pack_fn: Callable[..., Any] | None = None,
    budget_ledger: BudgetLedger | None = None,
    native_redact_fn: Callable[[str], str | None] | None = None,
    write_receipt: bool = True,
) -> dict[str, Any]:
    """Run the sealed 2-stage #368-v2 live Crucible benchmark."""
    if mode not in _VALID_MODES:
        raise ValueError(f"Invalid mode {mode!r}; expected one of {_VALID_MODES}")
    if isinstance(k_branches, bool) or not isinstance(k_branches, int) or k_branches < 1:
        raise ValueError(f"k_branches must be an integer >= 1, got {k_branches!r}")
    if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
        raise ValueError(f"max_steps must be an integer >= 1, got {max_steps!r}")
    if max_clusters is not None and (
        isinstance(max_clusters, bool) or not isinstance(max_clusters, int) or max_clusters < 1
    ):
        raise ValueError(f"max_clusters must be an integer >= 1, got {max_clusters!r}")
    if budget_usd is not None:
        if (
            isinstance(budget_usd, bool)
            or not isinstance(budget_usd, (int, float))
            or not math.isfinite(float(budget_usd))
            or float(budget_usd) < 0.0
        ):
            raise ValueError(f"budget_usd must be a finite number >= 0, got {budget_usd!r}")
        budget_usd = float(budget_usd)

    harness = CrucibleV2Harness()
    expected_train_count = len(harness.train_view())
    burn_lock_path = _holdout_burn_lock_path(
        burn_dir=burn_dir,
        receipt_path=receipt_path,
        ops_dir=ops_dir,
    )
    if mode == "holdout_v2":
        view, _train_receipt = _verify_holdout_gates(
            expected_seal=expected_seal,
            train_receipt_path=train_receipt_path,
            receipt_path=receipt_path,
            expected_train_count=expected_train_count,
            max_clusters=max_clusters,
            burn_lock_path=burn_lock_path,
        )
    else:
        verify_holdout_v2_seal()
        view = harness.train_view()

    # Strict provenance honesty across ALL providers.
    resolved_api_key: str | None = None
    if not live:
        provenance = PROVENANCE_DRY_RUN
    else:
        if openrouter_client is None:
            resolved_api_key = resolve_openrouter_key()
            if not resolved_api_key:
                raise RuntimeError(
                    "openrouter_key_missing: live=True requires a real OpenRouter API key "
                    "(set OPENROUTER_API_KEY, ~/.fractalpus/secrets.json, or .ops/fractalpus.local.json)."
                )
        if openrouter_client is not None or jev_ask_pack_fn is not None:
            provenance = PROVENANCE_SYNTHETIC
        else:
            provenance = PROVENANCE_LIVE

    all_clusters: list[CrucibleClusterV2] = list(view)
    clusters_total = len(all_clusters)
    selected_clusters = (
        all_clusters[:max_clusters] if max_clusters is not None else all_clusters
    )

    native_available = _find_native_bin() is not None
    run_id = f"gen4-live-{uuid.uuid4().hex[:12]}"
    t0 = time.perf_counter()

    # Atomic single-use holdout burn reservation before any holdout evaluation.
    if mode == "holdout_v2" and live and burn_lock_path is not None:
        _acquire_holdout_burn_lock(
            burn_lock_path,
            run_id=run_id,
            provenance=provenance,
        )

    owned_ledger = False
    tmp_budget_dir: tempfile.TemporaryDirectory[str] | None = None
    ledger: BudgetLedger
    if budget_ledger is not None:
        ledger = budget_ledger
    else:
        if ops_dir is not None:
            budget_db_path = Path(ops_dir) / "budget.sqlite"
        else:
            tmp_budget_dir = tempfile.TemporaryDirectory(prefix="gen4_live_budget_")
            budget_db_path = Path(tmp_budget_dir.name) / "budget.sqlite"
        ledger = BudgetLedger(budget_db_path)
        owned_ledger = True

    try:
        # Never overwrite persisted budget caps during dry-runs.
        if budget_usd is not None and live:
            ledger.set_cap_usd(
                DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
                budget_usd,
                window_seconds=DEFAULT_DAILY_JEV_WINDOW_SECONDS,
            )
            ledger.set_cap_usd(
                DEFAULT_DAILY_JEV_SCOPE,
                budget_usd,
                window_seconds=DEFAULT_DAILY_JEV_WINDOW_SECONDS,
            )

        client: Any = None
        if live:
            if openrouter_client is not None:
                client = openrouter_client
            else:
                client = OpenRouterClient(
                    api_key=resolved_api_key,
                    default_model=model,
                    fast_model=model,
                    cache_enabled=False,
                    redact_egress=True,
                    fail_open=False,
                    budget_ledger=ledger,
                    budget_scope=DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
                    agent_id=RUNNER_ORGAN_ID,
                    daily_budget_usd=budget_usd,
                )

        solver = SlimTabletBonSolver(
            k_branches=k_branches,
            max_steps=max_steps,
            seed=seed,
            use_ruff=False,
            use_jev=False,
        )

        # Telemetry accumulators (guarded by state_lock for concurrent branch workers).
        state_lock = threading.Lock()
        jev_calls = 0
        jev_ok_calls = 0
        jev_degraded_calls = 0
        jev_total_cost_usd = 0.0
        last_jev_error: str | None = None
        jev_questions = _build_jev_triage_questions()
        should_call_jev = bool(live)

        native_route_calls = 0
        native_route_ok_calls = 0
        native_tiers: dict[str, int] = {}
        last_native_route: dict[str, Any] | None = None

        budget_exhausted = False
        budget_error: str | None = None
        completed_pairs = 0

        arm_names = ("G0", "Gen4")
        per_cluster_outcomes: dict[str, dict[str, bool]] = {name: {} for name in arm_names}
        arm_stats: dict[str, dict[str, Any]] = {
            name: {
                "passed": 0,
                "total": 0,
                "context_bytes": [],
                "steps_executed": 0,
                "steps_saved": 0,
                "tokens_in": 0,
                "tokens_out": 0,
                "cost_usd": 0.0,
                "retries_429": 0,
                "errors": 0,
            }
            for name in arm_names
        }
        per_cluster_summary: list[dict[str, Any]] = []

        for cluster in selected_clusters:
            # Strict disjoint oracle split: selection inside tournament, final_eval for scoring.
            split_idx = max(1, len(cluster.oracle_cases) // 2)
            selection_cases = cluster.oracle_cases[:split_idx]
            final_eval_cases = cluster.oracle_cases[split_idx:]

            # Native cascade routing telemetry (fail-open).
            with state_lock:
                native_route_calls += 1
            route_info: dict[str, Any] | None = None
            if native_available:
                try:
                    route_info = native_route_cascade(
                        files_touched=1,
                        tokens_in=max(1, len(cluster.task_prompt) // 4),
                        tokens_out=256,
                        shortlist=True,
                        semantic=True,
                    )
                except Exception:
                    route_info = None
            if isinstance(route_info, dict):
                tier = str(
                    route_info.get("tier")
                    or route_info.get("selected_tier")
                    or route_info.get("route")
                    or "unknown"
                )
                with state_lock:
                    native_route_ok_calls += 1
                    last_native_route = route_info
                    native_tiers[tier] = native_tiers.get(tier, 0) + 1

            # --- Arm 1: G0 (single-shot baseline on task_prompt ONLY, no tablet/scars) ---
            g0_bytes = len(cluster.task_prompt.encode("utf-8"))
            g0_code = ""
            g0_err: str | None = None
            g0_in = 0
            g0_out = 0
            g0_cost = 0.0
            g0_retries = 0
            cluster_budget_hit = False

            with state_lock:
                skip_g0 = budget_exhausted
            if skip_g0:
                cluster_budget_hit = True
                g0_err = "budget_exhausted"
            elif client is not None:
                g0_system = (
                    f"Implement the Python function `{cluster.entry_point}`. "
                    "Return only valid Python source code."
                )
                g0_prompt = _redact_outbound(
                    f"Task: {cluster.task_prompt}\n"
                    f"Required entry point function name: {cluster.entry_point}\n"
                    "Respond with Python code only.",
                    native_redact_fn=native_redact_fn,
                    native_available=native_available,
                )
                try:
                    g0_res = _call_openrouter_with_retries(
                        client,
                        prompt=g0_prompt,
                        system=g0_system,
                        model=model,
                        temperature=0.0,
                    )
                    g0_code = extract_python_code(g0_res["text"])
                    g0_in = g0_res["input_tokens"]
                    g0_out = g0_res["output_tokens"]
                    g0_cost = g0_res["cost_usd"]
                    g0_retries = g0_res["retries_429"]
                    if not g0_res["ok"]:
                        g0_err = g0_res["error"]
                except InsufficientBudgetError as exc:
                    with state_lock:
                        budget_exhausted = True
                        budget_error = str(exc)
                    cluster_budget_hit = True
                    g0_err = f"budget_exhausted: {exc}"

            g0_score = score_candidate_code(g0_code, cluster.entry_point, final_eval_cases)
            g0_pass = (not cluster_budget_hit) and (g0_score >= 1.0)
            arm_stats["G0"]["passed"] += int(g0_pass)
            arm_stats["G0"]["total"] += 1
            arm_stats["G0"]["context_bytes"].append(g0_bytes)
            arm_stats["G0"]["steps_executed"] += 0 if cluster_budget_hit else 1
            arm_stats["G0"]["tokens_in"] += g0_in
            arm_stats["G0"]["tokens_out"] += g0_out
            arm_stats["G0"]["cost_usd"] += g0_cost
            arm_stats["G0"]["retries_429"] += g0_retries
            arm_stats["G0"]["errors"] += int(g0_err is not None)

            # --- Arm 2: Gen4 (SlimTabletBonSolver <= 4KB + top-3 scars + K-branch bon-mav) ---
            gen4_slim_ctx = solver.membrane.compress(
                raw_tablet=cluster.raw_tablet,
                causal_scars=cluster.causal_scars,
                task_header=cluster.task_prompt,
                runtime_transcript=cluster.runtime_transcript,
            )
            gen4_in = 0
            gen4_out = 0
            gen4_cost = 0.0
            gen4_retries = 0
            gen4_errors = 0
            gen4_budget_hit = cluster_budget_hit

            def _gen4_branch_step(
                spec: BranchStrategySpec,
                step_index: int,
                prior: Sequence[VerificationCheckpoint],
                _cluster: CrucibleClusterV2 = cluster,
                _slim_text: str = gen4_slim_ctx.rendered_text,
                _sel_cases: tuple[tuple[tuple[Any, ...], Any], ...] = selection_cases,
            ) -> BranchStepOutput:
                nonlocal budget_exhausted, budget_error, gen4_budget_hit
                nonlocal gen4_in, gen4_out, gen4_cost, gen4_retries, gen4_errors
                nonlocal jev_calls, jev_ok_calls, jev_degraded_calls
                nonlocal jev_total_cost_usd, last_jev_error

                with state_lock:
                    is_exhausted = budget_exhausted
                if client is None or is_exhausted:
                    if is_exhausted:
                        with state_lock:
                            gen4_budget_hit = True
                    return BranchStepOutput(
                        branch_id=spec.branch_id,
                        step_index=step_index,
                        code="",
                        unit_pass_fraction=0.0,
                        error="dry_run" if client is None else "budget_exhausted",
                    )

                feedback = ""
                if prior:
                    last_cp = prior[-1]
                    feedback = (
                        f"\nPrevious attempt feedback: ast_valid={last_cp.ast_valid}, "
                        f"selection_pass_fraction={last_cp.unit_pass_fraction:.3f}. "
                        "Fix any edge-case or trap misses."
                    )
                branch_prompt = _redact_outbound(
                    f"{_slim_text}\n\n"
                    f"Required entry point function name: {_cluster.entry_point}\n"
                    f"Strategy: {spec.strategy_name} (step {step_index}){feedback}\n"
                    "Return only valid Python source code implementing the function.",
                    native_redact_fn=native_redact_fn,
                    native_available=native_available,
                )
                branch_temp = float(spec.metadata.get("temperature", 0.3))
                try:
                    llm_res = _call_openrouter_with_retries(
                        client,
                        prompt=branch_prompt,
                        system=spec.system_prompt,
                        model=model,
                        temperature=branch_temp,
                    )
                except InsufficientBudgetError as exc:
                    with state_lock:
                        budget_exhausted = True
                        budget_error = str(exc)
                        gen4_budget_hit = True
                        gen4_errors += 1
                    return BranchStepOutput(
                        branch_id=spec.branch_id,
                        step_index=step_index,
                        code="",
                        unit_pass_fraction=0.0,
                        error=f"budget_exhausted: {exc}",
                    )

                with state_lock:
                    gen4_in += llm_res["input_tokens"]
                    gen4_out += llm_res["output_tokens"]
                    gen4_cost += llm_res["cost_usd"]
                    gen4_retries += llm_res["retries_429"]
                    if not llm_res["ok"]:
                        gen4_errors += 1
                if not llm_res["ok"]:
                    return BranchStepOutput(
                        branch_id=spec.branch_id,
                        step_index=step_index,
                        code="",
                        tokens_in=llm_res["input_tokens"],
                        tokens_out=llm_res["output_tokens"],
                        cost_usd=llm_res["cost_usd"],
                        unit_pass_fraction=0.0,
                        error=llm_res["error"],
                    )

                code = extract_python_code(llm_res["text"])
                sel_score = score_candidate_code(code, _cluster.entry_point, _sel_cases)

                jev_score: float | None = None
                with state_lock:
                    can_call_jev = should_call_jev and not budget_exhausted
                if can_call_jev and code.strip():
                    ast_ok, _ = _check_safe_python_ast(code)
                    if ast_ok:
                        with state_lock:
                            jev_calls += 1
                        try:
                            jev_state = {
                                "cluster_id": _cluster.cluster_id,
                                "entry_point": _cluster.entry_point,
                                "task_prompt": _cluster.task_prompt[:1000],
                                "slim_context": _slim_text[:1500],
                                "candidate_code": code[:2400],
                                "selection_pass_fraction": sel_score,
                            }
                            jev_decision = ask_s1_pack(
                                jev_state,
                                jev_questions,
                                model=jev_model,
                                caller_scope=RUNNER_ORGAN_ID,
                                emit_receipt=bool(live and jev_ask_pack_fn is None),
                                budget_ledger=ledger,
                                budget_scope=DEFAULT_DAILY_JEV_SCOPE,
                                ask_pack_fn=jev_ask_pack_fn,
                            )
                            est_cost_val = jev_decision.estimated_cost_usd
                            add_cost = (
                                float(est_cost_val)
                                if (
                                    isinstance(est_cost_val, (int, float))
                                    and not isinstance(est_cost_val, bool)
                                    and math.isfinite(float(est_cost_val))
                                    and float(est_cost_val) > 0.0
                                )
                                else 0.0
                            )
                            if jev_decision.status == "ok":
                                jev_score = _extract_jev_branch_score(jev_decision.answer)
                                with state_lock:
                                    jev_ok_calls += 1
                                    jev_total_cost_usd += add_cost
                            else:
                                with state_lock:
                                    jev_degraded_calls += 1
                                    jev_total_cost_usd += add_cost
                                    last_jev_error = (
                                        jev_decision.skipped_reason or jev_decision.status
                                    )
                        except InsufficientBudgetError as exc:
                            with state_lock:
                                jev_degraded_calls += 1
                                budget_exhausted = True
                                budget_error = str(exc)
                                gen4_budget_hit = True
                                last_jev_error = f"budget_exhausted: {exc}"
                        except Exception as exc:
                            with state_lock:
                                jev_degraded_calls += 1
                                last_jev_error = f"{type(exc).__name__}: {exc}"

                return BranchStepOutput(
                    branch_id=spec.branch_id,
                    step_index=step_index,
                    code=code,
                    tokens_in=llm_res["input_tokens"],
                    tokens_out=llm_res["output_tokens"],
                    cost_usd=llm_res["cost_usd"],
                    unit_pass_fraction=sel_score,
                    jev_s1_score=jev_score,
                    metadata={
                        "strategy_name": spec.strategy_name,
                        "temperature": branch_temp,
                    },
                )

            gen4_res = solver.solve(
                cluster.task_prompt,
                raw_tablet=cluster.raw_tablet,
                causal_scars=cluster.causal_scars,
                runtime_transcript=cluster.runtime_transcript,
                branch_step_fn=_gen4_branch_step,
                verifier_fn=lambda code, _s, _i, _ep=cluster.entry_point, _sc=selection_cases: (
                    score_candidate_code(code, _ep, _sc)
                ),
                k_branches=k_branches,
                max_steps=max_steps,
                seed=seed,
                provenance=provenance,
                ops_dir=ops_dir,
            )
            gen4_score = score_candidate_code(
                gen4_res.winning_code,
                cluster.entry_point,
                final_eval_cases,
            )
            pair_completed = not (cluster_budget_hit or gen4_budget_hit)
            gen4_pass = pair_completed and (gen4_score >= 1.0)
            if pair_completed:
                completed_pairs += 1
                per_cluster_outcomes["G0"][cluster.cluster_id] = g0_pass
                per_cluster_outcomes["Gen4"][cluster.cluster_id] = gen4_pass
            arm_stats["Gen4"]["passed"] += int(gen4_pass)
            arm_stats["Gen4"]["total"] += 1
            arm_stats["Gen4"]["context_bytes"].append(gen4_res.slim_context.emitted_bytes)
            arm_stats["Gen4"]["steps_executed"] += gen4_res.steps_executed
            arm_stats["Gen4"]["steps_saved"] += gen4_res.steps_saved
            arm_stats["Gen4"]["tokens_in"] += gen4_in
            arm_stats["Gen4"]["tokens_out"] += gen4_out
            arm_stats["Gen4"]["cost_usd"] += gen4_cost
            arm_stats["Gen4"]["retries_429"] += gen4_retries
            arm_stats["Gen4"]["errors"] += gen4_errors

            per_cluster_summary.append(
                {
                    "cluster_id": cluster.cluster_id,
                    "pillar": cluster.pillar,
                    "entry_point": cluster.entry_point,
                    "completed": pair_completed,
                    "skipped_reason": None if pair_completed else "budget_exhausted",
                    "selection_cases": len(selection_cases),
                    "final_eval_cases": len(final_eval_cases),
                    "G0": {
                        "passed": g0_pass,
                        "score": round(g0_score, 6),
                        "context_bytes": g0_bytes,
                        "tokens_in": g0_in,
                        "tokens_out": g0_out,
                        "cost_usd": round(g0_cost, 10),
                        "retries_429": g0_retries,
                        "error": g0_err,
                    },
                    "Gen4": {
                        "passed": gen4_pass,
                        "score": round(gen4_score, 6),
                        "winner_branch_id": gen4_res.winner_branch_id,
                        "context_bytes": gen4_res.slim_context.emitted_bytes,
                        "scars_retained": len(gen4_res.slim_context.scars_retained),
                        "steps_executed": gen4_res.steps_executed,
                        "steps_budgeted": gen4_res.steps_budgeted,
                        "steps_saved": gen4_res.steps_saved,
                        "pruned_count": len(gen4_res.pruned_branch_ids),
                        "tokens_in": gen4_in,
                        "tokens_out": gen4_out,
                        "cost_usd": round(gen4_cost, 10),
                        "retries_429": gen4_retries,
                        "errors": gen4_errors,
                    },
                }
            )

        clusters_evaluated = len(selected_clusters)
        partial_smoke = (completed_pairs < clusters_total) or budget_exhausted

        arms_summary: dict[str, dict[str, Any]] = {}
        for name in arm_names:
            st = arm_stats[name]
            total = st["total"]
            ctx_list = st["context_bytes"]
            arms_summary[name] = {
                "passed": st["passed"],
                "total": total,
                "pass_rate": round(st["passed"] / total, 6) if total else 0.0,
                "mean_context_bytes": (
                    round(sum(ctx_list) / len(ctx_list), 2) if ctx_list else 0.0
                ),
                "max_context_bytes": max(ctx_list) if ctx_list else 0,
                "steps_executed": st["steps_executed"],
                "steps_saved": st["steps_saved"],
                "tokens_in": st["tokens_in"],
                "tokens_out": st["tokens_out"],
                "cost_usd": round(st["cost_usd"], 10),
                "retries_429": st["retries_429"],
                "errors": st["errors"],
            }

        contrasts_obj = compute_gen4_contrasts(per_cluster_outcomes)
        gen4_vs_g0 = contrasts_obj["Gen4-vs-G0"]
        e_value_gen4_vs_g0 = float(gen4_vs_g0.promotion_e_value)
        promote_ready_at_alpha_05 = bool(gen4_vs_g0.promote_ready)
        if mode == "train_v2":
            train_v2_passed = (
                (not partial_smoke)
                and (not budget_exhausted)
                and (e_value_gen4_vs_g0 >= DEFAULT_PRUNE_THRESHOLD_GEN4)
            )
        else:
            train_v2_passed = True

        canary_dict = run_lost_civ_canary_wipe_check().to_dict()

        client_usage: Mapping[str, Any] | None = None
        usage_fn = getattr(client, "usage_summary", None) if client is not None else None
        if callable(usage_fn):
            try:
                raw_usage = usage_fn()
                if isinstance(raw_usage, Mapping):
                    client_usage = raw_usage
            except Exception:
                client_usage = None

        budget_summary = _build_budget_summary(
            ledger,
            budget_usd=budget_usd,
            budget_exhausted=budget_exhausted,
            budget_error=budget_error,
            client_usage=client_usage,
        )
        jev_summary = {
            "jev_model": jev_model,
            "jev_calls": jev_calls,
            "jev_ok_calls": jev_ok_calls,
            "jev_degraded_calls": jev_degraded_calls,
            "jev_total_cost_usd": round(jev_total_cost_usd, 10),
            "last_error": last_jev_error,
        }
        native_cascade_summary = {
            "native_binary_available": native_available,
            "route_calls": native_route_calls,
            "route_ok_calls": native_route_ok_calls,
            "tiers": native_tiers,
            "last_route": last_native_route,
        }

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        g0_passed_count = arms_summary["G0"]["passed"]
        gen4_passed_count = arms_summary["Gen4"]["passed"]
        changed = bool(live and clusters_evaluated > 0 and gen4_passed_count != g0_passed_count)
        before_str = f"mode={mode},G0={g0_passed_count}/{clusters_evaluated}"
        after_str = (
            f"mode={mode},Gen4={gen4_passed_count}/{clusters_evaluated},"
            f"e_value={e_value_gen4_vs_g0:.4f},passed={train_v2_passed}"
        )
        decision_contract: dict[str, Any] = {
            "schema_version": DECISION_CONTRACT_SCHEMA,
            "producer_id": RUNNER_ORGAN_ID,
            "identified_consumer": RUNNER_CONSUMER_ID,
            "activation_mechanism": RUNNER_ACTIVATION_MECHANISM,
            "default_on": True,
        }
        decision_effect: dict[str, Any] = {
            "schema_version": DECISION_EFFECT_SCHEMA,
            "producer_id": RUNNER_ORGAN_ID,
            "consumer_id": RUNNER_CONSUMER_ID,
            "claimed_state": "EFFECTIVE" if changed else "INVOKED",
            "provenance": provenance,
            "crash_count": 0,
            "behavioral_delta": {
                "changed": changed,
                "before": before_str,
                "after": after_str,
                "receipt_id": run_id,
            },
        }
        emit_decision_effect(
            RUNNER_ORGAN_ID,
            consumer_id=RUNNER_CONSUMER_ID,
            activation_mechanism=RUNNER_ACTIVATION_MECHANISM,
            before=before_str,
            after=after_str,
            receipt_id=run_id,
            phase="crucible_gen4_live",
            effective=changed,
            crashed=False,
            provenance=provenance,
            latency_ms=elapsed_ms,
            ops_dir=ops_dir,
            execution_id=run_id,
            detail={
                "mode": mode,
                "live": bool(live),
                "partial_smoke": partial_smoke,
                "model": model,
                "jev_model": jev_model,
                "e_value_gen4_vs_g0": e_value_gen4_vs_g0,
                "decision_contract": decision_contract,
                "decision_effect": decision_effect,
            },
        )

        receipt: dict[str, Any] = {
            "schema_version": LIVE_RECEIPT_SCHEMA_VERSION,
            "crucible_schema_version": CRUCIBLE_V2_SCHEMA_VERSION,
            "run_id": run_id,
            "mode": mode,
            "live": bool(live),
            "partial_smoke": partial_smoke,
            "provenance": provenance,
            "seal_sha256": HOLDOUT_V2_SEAL_SHA256,
            "model": model,
            "jev_model": jev_model,
            "native_binary_available": native_available,
            "train_v2_passed": train_v2_passed,
            "e_value_gen4_vs_g0": round(e_value_gen4_vs_g0, 6),
            "promote_ready_at_alpha_05": promote_ready_at_alpha_05,
            "threshold": DEFAULT_PRUNE_THRESHOLD_GEN4,
            "clusters_evaluated": clusters_evaluated,
            "completed_pairs": completed_pairs,
            "budget_exhausted": budget_exhausted,
            "clusters_total": clusters_total,
            "k_branches": k_branches,
            "max_steps": max_steps,
            "seed": seed,
            "arms": arms_summary,
            "contrasts": {k: v.to_dict() for k, v in contrasts_obj.items()},
            "canary_wipe": canary_dict,
            "budget_summary": budget_summary,
            "jev_summary": jev_summary,
            "native_cascade_summary": native_cascade_summary,
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
            "per_cluster_summary": per_cluster_summary,
        }

        sanitized = sanitize_receipt_for_public(
            receipt,
            native_redact_fn=native_redact_fn,
        )
        if write_receipt and receipt_path is not None:
            _write_receipt_atomic(Path(receipt_path), sanitized)
        return sanitized
    finally:
        if owned_ledger:
            ledger.close()
        if tmp_budget_dir is not None:
            tmp_budget_dir.cleanup()


# ---------------------------------------------------------------------------
# CLI entrypoint (public contract)
# ---------------------------------------------------------------------------


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Live OpenRouter + hosted Jev + fractalpus-native #368-v2 runner."
    )
    parser.add_argument(
        "--mode",
        default="train_v2",
        choices=_VALID_MODES,
        help="Crucible phase: train_v2 or sealed single-use holdout_v2.",
    )
    parser.add_argument(
        "--live",
        action="store_true",
        help="Execute live OpenRouter + hosted Jev calls (fail closed if key missing).",
    )
    parser.add_argument(
        "--expected-seal",
        default=None,
        help="Expected HOLDOUT_V2_SEAL_SHA256 hex digest (required for holdout_v2).",
    )
    parser.add_argument(
        "--train-receipt",
        default=None,
        help="Path to verified passing live train_v2 receipt (required for holdout_v2).",
    )
    parser.add_argument(
        "--receipt-path",
        default=str(DEFAULT_LIVE_RECEIPT_PATH),
        help="Output path for sanitized JSON receipt.",
    )
    parser.add_argument(
        "--k-branches",
        type=int,
        default=4,
        help="Number of diverse speculative branches for Gen4.",
    )
    parser.add_argument(
        "--max-steps",
        type=int,
        default=3,
        help="Maximum steps per speculative branch.",
    )
    parser.add_argument(
        "--seed",
        type=int,
        default=42,
        help="Deterministic tournament seed.",
    )
    parser.add_argument(
        "--max-clusters",
        type=int,
        default=None,
        help="Optional cluster limit for smoke runs (sets partial_smoke=True when < 12).",
    )
    parser.add_argument(
        "--budget-usd",
        type=float,
        default=None,
        help="Optional USD cap applied to both embedded LLM and hosted Jev scopes.",
    )
    parser.add_argument(
        "--model",
        default=DEFAULT_OPENROUTER_MODEL,
        help="OpenRouter model id.",
    )
    parser.add_argument(
        "--ops-dir",
        default=None,
        help="Optional .ops directory for budget.sqlite and capability ledger.",
    )
    parser.add_argument(
        "--no-write",
        action="store_true",
        help="Do not write the JSON receipt file to disk.",
    )
    parser.add_argument(
        "--json",
        dest="json_out",
        action="store_true",
        help="Print structured JSON receipt to stdout.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    """CLI entrypoint for live #368-v2 Gen 4 Crucible execution."""
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    try:
        receipt = run_368_v2_live(
            mode=args.mode,
            live=bool(args.live),
            expected_seal=args.expected_seal,
            train_receipt_path=args.train_receipt,
            receipt_path=args.receipt_path,
            k_branches=args.k_branches,
            max_steps=args.max_steps,
            seed=args.seed,
            max_clusters=args.max_clusters,
            budget_usd=args.budget_usd,
            model=args.model,
            ops_dir=args.ops_dir,
            write_receipt=not bool(args.no_write),
        )
    except (HoldoutGateError, ValueError, RuntimeError, InsufficientBudgetError) as exc:
        err_payload = sanitize_receipt_for_public(
            {
                "schema_version": LIVE_RECEIPT_SCHEMA_VERSION,
                "ok": False,
                "error_type": type(exc).__name__,
                "error": str(exc),
            }
        )
        if args.json_out:
            print(json.dumps(err_payload, indent=2))
        else:
            print(
                f"gen4 live runner error ({err_payload['error_type']}): {err_payload['error']}",
                file=sys.stderr,
            )
        return 2

    if args.json_out:
        print(json.dumps(receipt, indent=2, sort_keys=False))
    else:
        g0 = receipt["arms"]["G0"]
        g4 = receipt["arms"]["Gen4"]
        print(
            f"gen4-live mode={receipt['mode']} provenance={receipt['provenance']} "
            f"clusters={receipt['clusters_evaluated']}/{receipt['clusters_total']} "
            f"partial_smoke={receipt['partial_smoke']} "
            f"G0={g0['passed']}/{g0['total']} Gen4={g4['passed']}/{g4['total']} "
            f"e_value={receipt['e_value_gen4_vs_g0']:.4f} "
            f"train_v2_passed={receipt['train_v2_passed']} "
            f"jev_ok={receipt['jev_summary']['jev_ok_calls']}/{receipt['jev_summary']['jev_calls']} "
            f"native={receipt['native_binary_available']}"
        )
    return 0


def run_world_state_read_share_bench(
    reader_counts: Sequence[int] = _DEFAULT_WS_READER_COUNTS,
    *,
    source_latency_ms: float = 5.0,
    cache_ttl_ms: float = 200.0,
    provenance: str = PROVENANCE_SYNTHETIC,
) -> dict[str, Any]:
    """Run the shared world-state read-share benchmark from the live runner."""
    return _run_world_state_benchmark(
        reader_counts=reader_counts,
        source_latency_ms=source_latency_ms,
        cache_ttl_ms=cache_ttl_ms,
        provenance=provenance,
    ).to_dict()


__all__ = [
    "DEFAULT_JEV_MODEL",
    "DEFAULT_LIVE_RECEIPT_PATH",
    "DEFAULT_OPENROUTER_MODEL",
    "HoldoutGateError",
    "LIVE_RECEIPT_SCHEMA_VERSION",
    "RUNNER_ACTIVATION_MECHANISM",
    "RUNNER_CONSUMER_ID",
    "RUNNER_ORGAN_ID",
    "extract_python_code",
    "load_receipt",
    "main",
    "run_368_v2_live",
    "run_world_state_read_share_bench",
    "sanitize_receipt_for_public",
    "score_candidate_code",
]


if __name__ == "__main__":
    raise SystemExit(main())
