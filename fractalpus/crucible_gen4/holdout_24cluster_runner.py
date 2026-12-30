"""Gen 4 24-Cluster 5-Arm Sealed Holdout Crucible Runner.

Executes matched-budget, blind-witness evaluations of the five canonical
arms across the 24-cluster ``#368-v2`` Crucible corpus with:
  1. Fail-closed ``#368-v2`` holdout seal verification.
  2. Fail-closed pre-flight contamination scanning via
     ``holdout_contamination_guard.verify_clean_holdout_preflight`` BEFORE
     any arm executor or blind witness scorer is invoked.
  3. Strict matched-budget enforcement (same model ID, token budget, and
     wall-clock limit across all arms; zero invented concurrency caps, zero
     OpenRouter ``max_tokens`` or daily USD spend caps).
  4. Strict blind-witness submission isolation (arm names and metadata are
     stripped and submissions are ordered by salted SHA-256 ``witness_id``).
  5. Anytime-valid pairwise ``SymmetricEProcess`` e-values across all
     treatment arms vs ``arm_a_frozen_baseline``, plus
     ``arm_d_bon_mav_jev`` vs ``arm_e_matched_best_of_n``.
  6. Canonical SHA-256 tamper-evident receipt sealing.

Pure Python 3.10+ stdlib + in-repo Fractalpus imports only.
"""

from __future__ import annotations

import ast
import hashlib
import hmac
import json
import math
import os
import secrets
import subprocess
import sys
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
)
from fractalpus.crucible_gen4.holdout_contamination_guard import (
    HoldoutContaminationError,
    verify_clean_holdout_preflight,
)
from fractalpus.crucible_gen4.slim_tablet_bon_solver import (
    _FORBIDDEN_CODE_CALLS,
    _FORBIDDEN_CODE_MODULES,
    CrucibleClusterV2,
    HoldoutV2SealError,
    build_crucible_v2_corpus,
    compute_split_v2,
    final_holdout_v2,
    verify_holdout_v2_seal,
)
from fractalpus.eval_firewall import SymmetricEProcess
from fractalpus.octopus_ledger.emitter import (
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

# ---------------------------------------------------------------------------
# 1. Constants & Exception
# ---------------------------------------------------------------------------

HOLDOUT_24CLUSTER_SCHEMA_VERSION: str = "gen4.holdout_24cluster_runner.v1"
E_VALUE_CONFIRMATION_BAR: float = 20.0

CANONICAL_FIVE_ARMS: tuple[str, ...] = (
    "arm_a_frozen_baseline",
    "arm_b_rsi_scars",
    "arm_c_slim_tablet",
    "arm_d_bon_mav_jev",
    "arm_e_matched_best_of_n",
)

_DEFAULT_ALPHA: float = 0.10
_DEFAULT_P1: float = 0.75
_REQUIRED_SEAL_KEYS: tuple[str, ...] = (
    "schema_version",
    "mode",
    "provenance",
    "confirmatory_valid",
    "holdout_seal_sha256",
    "contamination_preflight",
    "budget_spec",
    "cluster_count",
    "arms",
    "per_arm_summary",
    "train_summary",
    "pairwise_e_values",
    "witness_blinding",
    "cluster_results",
)


class MatchedBudgetViolationError(RuntimeError):
    """Raised when an arm exceeds or mismatches the frozen MatchedBudgetSpec."""


class WitnessInfrastructureError(RuntimeError):
    """Raised when the blind witness harness fails due to infrastructure/protocol errors."""


class HoldoutBurnLockError(HoldoutV2SealError):
    """Raised when a single-use live holdout_v2 evaluation is replayed after burn."""


_ALLOWED_STDLIB_IMPORTS: frozenset[str] = frozenset(
    {
        "bisect",
        "collections",
        "dataclasses",
        "decimal",
        "enum",
        "fractions",
        "functools",
        "heapq",
        "itertools",
        "math",
        "operator",
        "re",
        "statistics",
        "string",
        "typing",
    }
)


# ---------------------------------------------------------------------------
# 2. Frozen Dataclasses
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class PublicClusterView:
    """Sanitized public task view passed to live executors (no answer key or oracle cases)."""

    cluster_id: str
    pillar: str
    entry_point: str
    task_prompt: str
    raw_tablet: str = ""
    causal_scars: tuple[Any, ...] = ()


@dataclass(frozen=True)
class MatchedBudgetSpec:
    """Matched compute/model budget applied uniformly across all five arms."""

    model_id: str = OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL
    token_budget_per_cluster: int = 8000
    wall_clock_limit_s: float = 120.0
    jev_model_id: str = HOSTED_JEV_MODEL_ID

    def __post_init__(self) -> None:
        if not isinstance(self.model_id, str) or not self.model_id.strip():
            raise ValueError("model_id must be a non-empty string")
        if not isinstance(self.jev_model_id, str) or not self.jev_model_id.strip():
            raise ValueError("jev_model_id must be a non-empty string")
        if (
            isinstance(self.token_budget_per_cluster, bool)
            or not isinstance(self.token_budget_per_cluster, int)
            or self.token_budget_per_cluster <= 0
        ):
            raise ValueError("token_budget_per_cluster must be a positive integer")
        if (
            isinstance(self.wall_clock_limit_s, bool)
            or not isinstance(self.wall_clock_limit_s, (int, float))
            or not math.isfinite(float(self.wall_clock_limit_s))
            or float(self.wall_clock_limit_s) <= 0.0
        ):
            raise ValueError("wall_clock_limit_s must be a positive finite number")
        object.__setattr__(self, "model_id", self.model_id.strip())
        object.__setattr__(self, "jev_model_id", self.jev_model_id.strip())
        object.__setattr__(self, "wall_clock_limit_s", float(self.wall_clock_limit_s))

    def to_dict(self) -> dict[str, Any]:
        return {
            "model_id": self.model_id,
            "token_budget_per_cluster": self.token_budget_per_cluster,
            "wall_clock_limit_s": self.wall_clock_limit_s,
            "jev_model_id": self.jev_model_id,
        }


@dataclass(frozen=True)
class ArmRunOutcome:
    """Single (cluster, arm) outcome recorded after blind witness unblinding."""

    cluster_id: str
    arm_name: str
    model_id: str
    output_text: str
    tokens_used: int
    wall_clock_s: float
    passed: bool
    score: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "arm_name": self.arm_name,
            "model_id": self.model_id,
            "output_text": self.output_text,
            "tokens_used": self.tokens_used,
            "wall_clock_s": self.wall_clock_s,
            "passed": self.passed,
            "score": self.score,
        }


@dataclass(frozen=True)
class BlindWitnessSubmission:
    """De-identified candidate submission passed to the blind witness scorer.

    Strictly contains NO arm names, model identifiers, or run metadata.
    """

    witness_id: str
    cluster_id: str
    output_text: str


@dataclass(frozen=True)
class PairwiseEValueResult:
    """Anytime-valid sequential e-value contrast between two arms."""

    contrast_name: str
    treatment_arm: str
    baseline_arm: str
    wins: int
    losses: int
    ties: int
    e_value: float
    demotion_e_value: float
    e_plus: float
    e_minus: float
    promote_ready: bool
    demote_ready: bool
    alpha: float
    threshold: float
    confirmed: bool
    falsified: bool
    mean_delta: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "contrast_name": self.contrast_name,
            "treatment_arm": self.treatment_arm,
            "baseline_arm": self.baseline_arm,
            "wins": self.wins,
            "losses": self.losses,
            "ties": self.ties,
            "e_value": self.e_value,
            "demotion_e_value": self.demotion_e_value,
            "e_plus": self.e_plus,
            "e_minus": self.e_minus,
            "promote_ready": self.promote_ready,
            "demote_ready": self.demote_ready,
            "alpha": self.alpha,
            "threshold": self.threshold,
            "confirmed": self.confirmed,
            "falsified": self.falsified,
            "mean_delta": self.mean_delta,
        }


@dataclass(frozen=True)
class Holdout24ClusterReceipt:
    """Tamper-evident receipt summarizing a 24-cluster 5-arm crucible run."""

    schema_version: str
    mode: str
    provenance: str
    confirmatory_valid: bool
    holdout_seal_sha256: str
    contamination_preflight: dict[str, Any]
    budget_spec: dict[str, Any]
    cluster_count: int
    arms: tuple[str, ...]
    per_arm_summary: dict[str, dict[str, Any]]
    train_summary: dict[str, Any]
    pairwise_e_values: dict[str, dict[str, Any]]
    witness_blinding: dict[str, Any]
    cluster_results: tuple[dict[str, Any], ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "mode": self.mode,
            "provenance": self.provenance,
            "confirmatory_valid": self.confirmatory_valid,
            "holdout_seal_sha256": self.holdout_seal_sha256,
            "contamination_preflight": dict(self.contamination_preflight),
            "budget_spec": dict(self.budget_spec),
            "cluster_count": self.cluster_count,
            "arms": list(self.arms),
            "per_arm_summary": {
                arm: dict(summary) for arm, summary in self.per_arm_summary.items()
            },
            "train_summary": dict(self.train_summary),
            "pairwise_e_values": {
                name: dict(res) for name, res in self.pairwise_e_values.items()
            },
            "witness_blinding": dict(self.witness_blinding),
            "cluster_results": [dict(entry) for entry in self.cluster_results],
            "receipt_sha256": self.receipt_sha256,
        }


# ---------------------------------------------------------------------------
# 3. Canonical Sealing Helpers
# ---------------------------------------------------------------------------


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def compute_24cluster_receipt_seal(payload: Mapping[str, Any]) -> str:
    """Compute canonical SHA-256 hex digest of *payload* excluding ``receipt_sha256``."""
    body = {k: v for k, v in payload.items() if k != "receipt_sha256"}
    return _sha256_text(_canonical_json(body))


def verify_24cluster_receipt_seal(
    receipt: Holdout24ClusterReceipt | Mapping[str, Any],
) -> bool:
    """Verify the canonical SHA-256 seal of a 24-cluster receipt."""
    if isinstance(receipt, Holdout24ClusterReceipt):
        data: Mapping[str, Any] = receipt.to_dict()
    elif isinstance(receipt, Mapping):
        data = receipt
    else:
        return False

    if not all(key in data for key in _REQUIRED_SEAL_KEYS):
        return False

    recorded = data.get("receipt_sha256")
    if not isinstance(recorded, str) or not recorded:
        return False

    try:
        recomputed = compute_24cluster_receipt_seal(data)
    except (TypeError, ValueError, KeyError):
        return False

    return hmac.compare_digest(recorded.lower(), recomputed.lower())


# ---------------------------------------------------------------------------
# 4. Blind Witness & Safe Oracle Evaluator Helpers
# ---------------------------------------------------------------------------


def _canonical_cluster_digest(cluster: CrucibleClusterV2) -> str:
    """Compute canonical SHA-256 digest of a cluster including both solutions."""
    payload = {
        "cluster": cluster.to_dict(),
        "canonical_solution": cluster.canonical_solution,
        "naive_solution": cluster.naive_solution,
    }
    return _sha256_text(_canonical_json(payload))


def _make_witness_id(blind_seed: str, cluster_id: str, arm_name: str) -> str:
    digest = _sha256_text(f"{blind_seed}:{cluster_id}:{arm_name}")
    return f"w_{digest[:16]}"


def _assert_no_arm_label_leak(output_text: str) -> None:
    """Fail closed if a candidate submission leaks any canonical arm identifier."""
    for arm in CANONICAL_FIVE_ARMS:
        if arm in output_text:
            raise ValueError(
                f"witness blinding violation: submission contains arm identifier {arm!r}"
            )


def _encode_oracle_value(value: Any) -> Any:
    """Losslessly encode Python container types (tuples/sets) for JSON transport."""
    if isinstance(value, tuple):
        return {"__tuple__": [_encode_oracle_value(v) for v in value]}
    if isinstance(value, set):
        return {"__set__": [_encode_oracle_value(v) for v in value]}
    if isinstance(value, frozenset):
        return {"__frozenset__": [_encode_oracle_value(v) for v in value]}
    if isinstance(value, list):
        return [_encode_oracle_value(v) for v in value]
    if isinstance(value, dict):
        if any(not isinstance(k, str) for k in value):
            return {
                "__dict__": [
                    [_encode_oracle_value(k), _encode_oracle_value(v)]
                    for k, v in value.items()
                ]
            }
        return {k: _encode_oracle_value(v) for k, v in value.items()}
    return value


_SANDBOX_ORACLE_SCRIPT: str = r'''
import builtins as _builtins
import json
import sys

_ALLOWED_IMPORTS = frozenset({
    "bisect",
    "collections",
    "dataclasses",
    "decimal",
    "enum",
    "fractions",
    "functools",
    "heapq",
    "itertools",
    "math",
    "operator",
    "re",
    "statistics",
    "string",
    "typing",
})

def _safe_import(name, globals=None, locals=None, fromlist=(), level=0):
    if level != 0:
        raise ImportError("relative imports are not permitted")
    root = name.split(".", 1)[0]
    if root not in _ALLOWED_IMPORTS:
        raise ImportError(f"module {name!r} is not permitted in witness sandbox")
    return _builtins.__import__(name, globals, locals, fromlist, level)

_SAFE_BUILTINS = {
    "__import__": _safe_import,
    "__build_class__": _builtins.__build_class__,
    "abs": abs,
    "all": all,
    "any": any,
    "ascii": ascii,
    "bin": bin,
    "bool": bool,
    "bytearray": bytearray,
    "bytes": bytes,
    "classmethod": classmethod,
    "dict": dict,
    "divmod": divmod,
    "enumerate": enumerate,
    "Exception": Exception,
    "filter": filter,
    "float": float,
    "format": format,
    "frozenset": frozenset,
    "hex": hex,
    "int": int,
    "isinstance": isinstance,
    "iter": iter,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "next": next,
    "object": object,
    "oct": oct,
    "ord": ord,
    "chr": chr,
    "pow": pow,
    "property": property,
    "range": range,
    "repr": repr,
    "reversed": reversed,
    "round": round,
    "set": set,
    "slice": slice,
    "sorted": sorted,
    "staticmethod": staticmethod,
    "StopIteration": StopIteration,
    "str": str,
    "sum": sum,
    "super": super,
    "tuple": tuple,
    "type": type,
    "zip": zip,
    "ValueError": ValueError,
    "TypeError": TypeError,
    "KeyError": KeyError,
    "IndexError": IndexError,
    "ZeroDivisionError": ZeroDivisionError,
    "UnicodeDecodeError": UnicodeDecodeError,
}

def _decode(value):
    if isinstance(value, dict):
        if len(value) == 1 and "__tuple__" in value:
            return tuple(_decode(v) for v in value["__tuple__"])
        if len(value) == 1 and "__set__" in value:
            return set(_decode(v) for v in value["__set__"])
        if len(value) == 1 and "__frozenset__" in value:
            return frozenset(_decode(v) for v in value["__frozenset__"])
        if len(value) == 1 and "__dict__" in value:
            return {_decode(k): _decode(v) for k, v in value["__dict__"]}
        return {k: _decode(v) for k, v in value.items()}
    if isinstance(value, list):
        return [_decode(v) for v in value]
    return value

def _typed_equal(a, b):
    if isinstance(a, bool) or isinstance(b, bool):
        return type(a) is type(b) and a == b
    if isinstance(a, list) and isinstance(b, list):
        return len(a) == len(b) and all(_typed_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, tuple) and isinstance(b, tuple):
        return len(a) == len(b) and all(_typed_equal(x, y) for x, y in zip(a, b))
    if isinstance(a, dict) and isinstance(b, dict):
        if len(a) != len(b):
            return False
        for k, v in a.items():
            if k not in b or not _typed_equal(v, b[k]):
                return False
        return True
    if isinstance(a, (set, frozenset)) and type(a) is type(b):
        return len(a) == len(b) and a == b
    if type(a) is type(b):
        return a == b
    return a == b and not isinstance(a, bool) and not isinstance(b, bool)

def _main():
    payload = json.loads(sys.stdin.read())
    code = payload["code"]
    entry_point = payload["entry_point"]
    cases = _decode(payload["cases"])
    if not cases:
        sys.stdout.write(json.dumps({"passed": False, "score": 0.0}))
        return
    namespace = {"__builtins__": dict(_SAFE_BUILTINS)}
    try:
        compiled = compile(code, "<blind_witness_candidate>", "exec")
        exec(compiled, namespace)
    except Exception:
        sys.stdout.write(json.dumps({"passed": False, "score": 0.0}))
        return
    fn = namespace.get(entry_point)
    if not callable(fn):
        sys.stdout.write(json.dumps({"passed": False, "score": 0.0}))
        return
    passed_cases = 0
    for args, expected in cases:
        try:
            safe_args = [
                list(a) if isinstance(a, list) else (dict(a) if isinstance(a, dict) else (set(a) if isinstance(a, set) else a))
                for a in args
            ]
            orig_args = [
                list(a) if isinstance(a, list) else (dict(a) if isinstance(a, dict) else (set(a) if isinstance(a, set) else a))
                for a in args
            ]
            actual = fn(*safe_args)
            if safe_args != orig_args:
                continue
            if _typed_equal(actual, expected):
                passed_cases += 1
        except Exception:
            continue
    score = passed_cases / float(len(cases))
    sys.stdout.write(json.dumps({"passed": passed_cases == len(cases), "score": round(score, 6)}))

_main()
'''


def _is_safe_candidate_ast(source: str) -> bool:
    """Reject candidate Python code containing forbidden imports or calls."""
    if not isinstance(source, str) or not source.strip():
        return False
    try:
        tree = ast.parse(source)
    except SyntaxError:
        return False

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                root = alias.name.split(".", 1)[0]
                if root in _FORBIDDEN_CODE_MODULES or root not in _ALLOWED_STDLIB_IMPORTS:
                    return False
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".", 1)[0]
            if not mod or mod in _FORBIDDEN_CODE_MODULES or mod not in _ALLOWED_STDLIB_IMPORTS:
                return False
        elif isinstance(node, ast.Call):
            if isinstance(node.func, ast.Name) and node.func.id in _FORBIDDEN_CODE_CALLS:
                return False
        elif isinstance(node, ast.Attribute) and node.attr.startswith("__"):
            return False
    return True


def _default_blind_witness_scorer(
    submission: BlindWitnessSubmission,
    cluster: CrucibleClusterV2,
    *,
    timeout_s: float = 2.0,
) -> dict[str, Any]:
    """Safely execute de-identified candidate code in a bounded subprocess sandbox."""
    cases = cluster.oracle_cases
    if not cases:
        return {"passed": False, "score": 0.0}

    code = submission.output_text
    if not _is_safe_candidate_ast(code):
        return {"passed": False, "score": 0.0}

    try:
        payload_json = json.dumps(
            {
                "code": code,
                "entry_point": cluster.entry_point,
                "cases": [
                    [_encode_oracle_value(list(args)), _encode_oracle_value(expected)]
                    for args, expected in cases
                ],
            }
        )
    except (TypeError, ValueError):
        return {"passed": False, "score": 0.0}

    try:
        proc = subprocess.run(
            [sys.executable, "-I", "-c", _SANDBOX_ORACLE_SCRIPT],
            input=payload_json,
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except subprocess.TimeoutExpired:
        return {"passed": False, "score": 0.0}
    except OSError as exc:
        raise WitnessInfrastructureError(
            f"blind witness subprocess launch failed: {exc}"
        ) from exc

    if proc.returncode != 0:
        raise WitnessInfrastructureError(
            f"blind witness subprocess exited with code {proc.returncode}: "
            f"{(proc.stderr or '').strip()[:200]}"
        )

    try:
        data = json.loads(proc.stdout)
    except (json.JSONDecodeError, TypeError, ValueError) as exc:
        raise WitnessInfrastructureError(
            f"blind witness returned invalid JSON payload: {exc}"
        ) from exc

    if not isinstance(data, Mapping):
        raise WitnessInfrastructureError(
            "blind witness returned non-mapping JSON payload"
        )
    passed, score = _normalize_witness_score(data)
    return {"passed": passed, "score": score}


def _normalize_witness_score(raw: float | bool | Mapping[str, Any]) -> tuple[bool, float]:
    if isinstance(raw, bool):
        return raw, 1.0 if raw else 0.0
    if isinstance(raw, (int, float)):
        fval = float(raw)
        if not math.isfinite(fval):
            return False, 0.0
        clamped = max(0.0, min(1.0, fval))
        return clamped >= 1.0, round(clamped, 6)
    if isinstance(raw, Mapping):
        raw_passed = raw.get("passed")
        raw_score = raw.get("score")
        if isinstance(raw_score, (int, float)) and not isinstance(raw_score, bool):
            fval = float(raw_score)
            score = round(max(0.0, min(1.0, fval)), 6) if math.isfinite(fval) else 0.0
        elif isinstance(raw_passed, bool):
            score = 1.0 if raw_passed else 0.0
        else:
            score = 0.0
        passed = bool(raw_passed) if isinstance(raw_passed, bool) else score >= 1.0
        return passed, score
    return False, 0.0


def _default_offline_arm_executor(
    cluster: CrucibleClusterV2,
    arm_name: str,
    budget_spec: MatchedBudgetSpec,
) -> dict[str, Any]:
    """Deterministic offline fixture executor producing realistic arm stratification."""
    # Deterministic index parsed from cluster_id ordering via pillar + numeric suffix.
    suffix = cluster.cluster_id[-2:]
    idx = int(suffix) if suffix.isdigit() else (sum(ord(ch) for ch in cluster.cluster_id) % 8) + 1

    if arm_name == "arm_a_frozen_baseline":
        code = cluster.naive_solution
        tokens_used = min(budget_spec.token_budget_per_cluster, 1200)
        wall_clock_s = min(budget_spec.wall_clock_limit_s, 1.0)
    elif arm_name == "arm_b_rsi_scars":
        code = cluster.canonical_solution if cluster.pillar == "unfamiliar_code_spec" else cluster.naive_solution
        tokens_used = min(budget_spec.token_budget_per_cluster, 1500)
        wall_clock_s = min(budget_spec.wall_clock_limit_s, 1.3)
    elif arm_name == "arm_c_slim_tablet":
        code = cluster.canonical_solution if cluster.pillar != "counterexample_trap" else cluster.naive_solution
        tokens_used = min(budget_spec.token_budget_per_cluster, 1800)
        wall_clock_s = min(budget_spec.wall_clock_limit_s, 1.6)
    elif arm_name == "arm_d_bon_mav_jev":
        code = cluster.canonical_solution
        tokens_used = min(budget_spec.token_budget_per_cluster, 2400)
        wall_clock_s = min(budget_spec.wall_clock_limit_s, 2.2)
    elif arm_name == "arm_e_matched_best_of_n":
        code = cluster.canonical_solution if idx <= 4 else cluster.naive_solution
        tokens_used = min(budget_spec.token_budget_per_cluster, 2400)
        wall_clock_s = min(budget_spec.wall_clock_limit_s, 2.3)
    else:
        raise ValueError(f"Unknown arm_name: {arm_name!r}")

    return {
        "model_id": budget_spec.model_id,
        "output_text": code,
        "tokens_used": tokens_used,
        "wall_clock_s": wall_clock_s,
    }


def _validate_arm_budget(
    raw_result: Mapping[str, Any],
    *,
    arm_name: str,
    cluster_id: str,
    budget_spec: MatchedBudgetSpec,
) -> tuple[str, str, int, float]:
    if not isinstance(raw_result, Mapping):
        raise MatchedBudgetViolationError(
            f"arm={arm_name} cluster={cluster_id}: executor must return a mapping"
        )

    model_id = str(raw_result.get("model_id", "")).strip()
    if model_id != budget_spec.model_id:
        raise MatchedBudgetViolationError(
            f"arm={arm_name} cluster={cluster_id}: model_id mismatch "
            f"({model_id!r} != {budget_spec.model_id!r})"
        )

    raw_tokens = raw_result.get("tokens_used")
    if (
        isinstance(raw_tokens, bool)
        or not isinstance(raw_tokens, int)
        or raw_tokens < 0
    ):
        raise MatchedBudgetViolationError(
            f"arm={arm_name} cluster={cluster_id}: invalid tokens_used={raw_tokens!r}"
        )
    if raw_tokens > budget_spec.token_budget_per_cluster:
        raise MatchedBudgetViolationError(
            f"arm={arm_name} cluster={cluster_id}: tokens_used={raw_tokens} "
            f"exceeds token_budget_per_cluster={budget_spec.token_budget_per_cluster}"
        )

    raw_wall = raw_result.get("wall_clock_s")
    if (
        isinstance(raw_wall, bool)
        or not isinstance(raw_wall, (int, float))
        or not math.isfinite(float(raw_wall))
        or float(raw_wall) < 0.0
    ):
        raise MatchedBudgetViolationError(
            f"arm={arm_name} cluster={cluster_id}: invalid wall_clock_s={raw_wall!r}"
        )
    wall_clock_s = float(raw_wall)
    if wall_clock_s > budget_spec.wall_clock_limit_s:
        raise MatchedBudgetViolationError(
            f"arm={arm_name} cluster={cluster_id}: wall_clock_s={wall_clock_s} "
            f"exceeds wall_clock_limit_s={budget_spec.wall_clock_limit_s}"
        )

    output_text = str(raw_result.get("output_text", ""))
    return model_id, output_text, raw_tokens, wall_clock_s


# ---------------------------------------------------------------------------
# 5. Pairwise E-Value & Statistical Confidence Interval Engine
# ---------------------------------------------------------------------------


def compute_wilson_ci(
    successes: int,
    total: int,
    *,
    z: float = 1.959963984540054,
) -> dict[str, Any]:
    """Compute a pure-stdlib Wilson score binomial confidence interval."""
    if total <= 0:
        return {
            "rate": 0.0,
            "ci_low": 0.0,
            "ci_high": 0.0,
            "n": total,
            "successes": successes,
            "confidence_level": 0.95,
        }
    p = max(0.0, min(1.0, successes / float(total)))
    z2 = z * z
    denom = 1.0 + z2 / float(total)
    center = (p + z2 / (2.0 * float(total))) / denom
    half_width = (
        z * math.sqrt((p * (1.0 - p) + z2 / (4.0 * float(total))) / float(total))
    ) / denom
    ci_low = max(0.0, min(1.0, center - half_width))
    ci_high = max(0.0, min(1.0, center + half_width))
    return {
        "rate": round(p, 6),
        "ci_low": round(ci_low, 6),
        "ci_high": round(ci_high, 6),
        "n": total,
        "successes": successes,
        "confidence_level": 0.95,
    }


def _compute_pairwise_e_values(
    outcomes_by_cluster: Sequence[dict[str, ArmRunOutcome]],
    *,
    alpha: float,
    p1: float,
) -> dict[str, dict[str, Any]]:
    contrasts: tuple[tuple[str, str], ...] = (
        ("arm_b_rsi_scars", "arm_a_frozen_baseline"),
        ("arm_c_slim_tablet", "arm_a_frozen_baseline"),
        ("arm_d_bon_mav_jev", "arm_a_frozen_baseline"),
        ("arm_e_matched_best_of_n", "arm_a_frozen_baseline"),
        ("arm_d_bon_mav_jev", "arm_e_matched_best_of_n"),
    )
    results: dict[str, dict[str, Any]] = {}
    for treatment, baseline in contrasts:
        contrast_name = f"{treatment}_vs_{baseline}"
        ep = SymmetricEProcess(alpha=alpha, p1=p1)
        deltas: list[float] = []
        for cluster_map in outcomes_by_cluster:
            t_out = cluster_map[treatment]
            b_out = cluster_map[baseline]
            deltas.append(t_out.score - b_out.score)
            if t_out.passed and not b_out.passed:
                ep.update(wins=1)
            elif b_out.passed and not t_out.passed:
                ep.update(losses=1)
            else:
                ep.update(ties=1)
        mean_delta = sum(deltas) / len(deltas) if deltas else 0.0
        e_val = ep.promotion_e_value
        dem_e_val = ep.demotion_e_value
        res = PairwiseEValueResult(
            contrast_name=contrast_name,
            treatment_arm=treatment,
            baseline_arm=baseline,
            wins=ep.wins,
            losses=ep.losses,
            ties=ep.ties,
            e_value=e_val,
            demotion_e_value=dem_e_val,
            e_plus=e_val,
            e_minus=dem_e_val,
            promote_ready=ep.promote_ready,
            demote_ready=ep.demote_ready,
            alpha=ep.alpha,
            threshold=ep.threshold,
            confirmed=ep.promote_ready,
            falsified=ep.demote_ready,
            mean_delta=round(mean_delta, 6),
        )
        results[contrast_name] = res.to_dict()
    return results


# ---------------------------------------------------------------------------
# 6. Public Runner API
# ---------------------------------------------------------------------------


def _acquire_24cluster_burn_lock(lock_path: Path, *, holdout_seal: str) -> None:
    """Atomically acquire the single-use holdout_v2 burn lock (O_CREAT | O_EXCL)."""
    lock_path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(
        {
            "schema_version": HOLDOUT_24CLUSTER_SCHEMA_VERSION,
            "holdout_seal_sha256": holdout_seal,
        },
        sort_keys=True,
    )
    try:
        fd = os.open(
            str(lock_path),
            os.O_CREAT | os.O_EXCL | os.O_WRONLY,
            0o600,
        )
    except FileExistsError as exc:
        raise HoldoutBurnLockError(
            f"Single-use holdout_v2 burn guard: holdout already consumed ({lock_path})"
        ) from exc
    try:
        os.write(fd, payload.encode("utf-8"))
    finally:
        os.close(fd)


def run_24cluster_5arm_crucible(
    *,
    mode: str = "offline",
    repo_root: Path | None = None,
    holdout_seal: str | None = None,
    budget_spec: MatchedBudgetSpec | None = None,
    clusters: Sequence[CrucibleClusterV2] | None = None,
    arm_executor: Callable[[CrucibleClusterV2, str, MatchedBudgetSpec], Mapping[str, Any]] | None = None,
    blind_witness_scorer: Callable[[BlindWitnessSubmission, CrucibleClusterV2], float | bool | Mapping[str, Any]] | None = None,
    alpha: float = _DEFAULT_ALPHA,
    p1: float = _DEFAULT_P1,
    blind_seed: str | None = None,
    contamination_paths: Sequence[Path] | None = None,
    burn_dir: Path | None = None,
) -> Holdout24ClusterReceipt:
    """Run the sealed 24-cluster 5-arm crucible with contamination pre-flight.

    Execution order (strictly fail-closed):
      1. Validate ``mode`` and pinned ``#368-v2`` holdout seal.
      2. Resolve and verify uniqueness/canonicality of the 24-cluster corpus.
      3. Run ``verify_clean_holdout_preflight(...)`` BEFORE calling any arm
         executor or blind witness scorer.
      4. Execute all 5 canonical arms with matched-budget enforcement.
      5. Blind outputs by salted SHA-256 ``witness_id`` and score via the
         blind witness evaluator with zero arm-name leakage.
      6. Compute pairwise ``SymmetricEProcess`` e-values exclusively over
         ``holdout_v2`` clusters.
      7. Seal and return ``Holdout24ClusterReceipt``.
    """
    if mode not in ("offline", "live"):
        raise ValueError(f"mode must be 'offline' or 'live', got {mode!r}")

    if blind_seed is None:
        eff_blind_seed = secrets.token_hex(12)
    elif isinstance(blind_seed, str) and blind_seed.strip():
        eff_blind_seed = blind_seed
    else:
        raise ValueError("blind_seed must be a non-empty string or None")

    eff_budget = budget_spec if budget_spec is not None else MatchedBudgetSpec()
    if mode == "live" and (not isinstance(holdout_seal, str) or not holdout_seal.strip()):
        raise HoldoutV2SealError(
            "mode='live' requires an explicit non-empty holdout_seal matching HOLDOUT_V2_SEAL_SHA256"
        )
    seal_info = verify_holdout_v2_seal(expected_seal=holdout_seal)
    verified_seal = str(seal_info["seal_sha256"])

    # In live mode an explicit live executor is mandatory; never fabricate live results.
    if mode == "live" and (
        arm_executor is None or arm_executor is _default_offline_arm_executor
    ):
        raise RuntimeError(
            "mode='live' requires an explicit live arm_executor; "
            "offline fixture fallback is forbidden in live mode"
        )

    eff_executor = arm_executor if arm_executor is not None else _default_offline_arm_executor
    eff_scorer = (
        blind_witness_scorer
        if blind_witness_scorer is not None
        else _default_blind_witness_scorer
    )

    # Validate statistical parameters up front before any preflight, execution, or lock acquisition.
    SymmetricEProcess(alpha=alpha, p1=p1)

    canonical_corpus = tuple(build_crucible_v2_corpus())
    _train_ids, holdout_ids = compute_split_v2(canonical_corpus)
    holdout_id_set = set(holdout_ids)
    canonical_digests = {
        c.cluster_id: _canonical_cluster_digest(c) for c in canonical_corpus
    }

    resolved_clusters = tuple(clusters) if clusters is not None else canonical_corpus

    seen_cluster_ids: set[str] = set()
    for cluster in resolved_clusters:
        if cluster.cluster_id in seen_cluster_ids:
            raise HoldoutV2SealError(
                f"duplicate cluster_id detected: {cluster.cluster_id}"
            )
        seen_cluster_ids.add(cluster.cluster_id)

    is_canonical_corpus = (
        len(resolved_clusters) == len(canonical_corpus)
        and seen_cluster_ids == set(canonical_digests.keys())
        and all(
            _canonical_cluster_digest(cluster) == canonical_digests[cluster.cluster_id]
            for cluster in resolved_clusters
        )
    )
    if mode == "live" and (clusters is not None or not is_canonical_corpus):
        raise HoldoutV2SealError(
            "mode='live' requires the unmodified canonical 24-cluster sealed corpus"
        )

    eff_repo_root = (
        Path(repo_root)
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )

    # STRICT FAIL-CLOSED PRE-FLIGHT: runs BEFORE any arm_executor or scorer call.
    # Always checks against the sealed holdout_v2 view when checking the repo.
    preflight_report = verify_clean_holdout_preflight(
        eff_repo_root,
        holdout_seal=verified_seal,
        extra_paths=contamination_paths,
    )
    preflight_summary = {
        "status": preflight_report.status,
        "fingerprints_checked": preflight_report.fingerprints_checked,
        "artifacts_scanned": preflight_report.artifacts_scanned,
        "findings_count": len(preflight_report.findings),
        "receipt_sha256": preflight_report.receipt_sha256,
    }

    # Single-use holdout_v2 atomic burn lock in live mode (exact dir & filename shared
    # across linked worktrees and with live_llm_368_v2_runner).
    def _canonical_burn_root(root: Path) -> Path:
        git_entry = root / ".git"
        if git_entry.is_file():
            try:
                content = git_entry.read_text(encoding="utf-8", errors="ignore").strip()
                if content.lower().startswith("gitdir:"):
                    git_dir = Path(content.split(":", 1)[1].strip())
                    if not git_dir.is_absolute():
                        git_dir = (root / git_dir).resolve()
                    commondir_file = git_dir / "commondir"
                    if commondir_file.is_file():
                        common_rel = commondir_file.read_text(
                            encoding="utf-8", errors="ignore"
                        ).strip()
                        common_dir = (git_dir / common_rel).resolve()
                        if common_dir.name == ".git":
                            return common_dir.parent
            except OSError:
                pass
        return root

    eff_burn_dir = (
        Path(burn_dir)
        if burn_dir is not None
        else (_canonical_burn_root(eff_repo_root) / "benchmarks" / "rev75_gen4_crucible_v2")
    )
    burn_lock_path = eff_burn_dir / f".holdout_v2_burn_{verified_seal[:16]}.lock"
    if mode == "live" and burn_lock_path.exists():
        raise HoldoutBurnLockError(
            f"Single-use holdout_v2 burn guard: holdout already consumed ({burn_lock_path})"
        )

    # Always evaluate training clusters before holdout clusters so training qualification runs first.
    ordered_clusters = tuple(
        sorted(resolved_clusters, key=lambda c: 1 if c.cluster_id in holdout_id_set else 0)
    )
    holdout_lock_acquired = False

    outcomes_by_cluster: list[dict[str, ArmRunOutcome]] = []
    train_outcomes: list[dict[str, ArmRunOutcome]] = []
    holdout_outcomes: list[dict[str, ArmRunOutcome]] = []
    cluster_results: list[dict[str, Any]] = []
    total_submissions = 0
    all_arms_live_provenance = mode == "live" and blind_witness_scorer is None

    for cluster in ordered_clusters:
        is_holdout = cluster.cluster_id in holdout_id_set
        if is_holdout and mode == "live" and not holdout_lock_acquired:
            # Training qualification gate: when running real live arms, require the
            # arm_d_bon_mav_jev vs arm_a_frozen_baseline training e-value >= 20.0
            # (matching live_llm_368_v2_runner.py) before acquiring the burn lock or
            # calling any holdout arms.
            if all_arms_live_provenance and train_outcomes:
                train_e_vals = _compute_pairwise_e_values(
                    train_outcomes, alpha=alpha, p1=p1
                )
                d_vs_a = train_e_vals.get(
                    "arm_d_bon_mav_jev_vs_arm_a_frozen_baseline", {}
                )
                if float(d_vs_a.get("e_value", 0.0)) < 20.0:
                    raise HoldoutBurnLockError(
                        "Training qualification gate failed: arm_d_bon_mav_jev vs "
                        "arm_a_frozen_baseline training e-value below threshold (20.0)."
                    )
            if all_arms_live_provenance or any(
                o.passed for cmap in train_outcomes for o in cmap.values()
            ):
                _acquire_24cluster_burn_lock(burn_lock_path, holdout_seal=verified_seal)
                holdout_lock_acquired = True
        raw_by_arm: dict[str, tuple[str, str, int, float]] = {}
        witness_to_arm: dict[str, str] = {}
        submissions: list[BlindWitnessSubmission] = []

        executor_cluster: Any = (
            PublicClusterView(
                cluster_id=cluster.cluster_id,
                pillar=cluster.pillar,
                entry_point=cluster.entry_point,
                task_prompt=cluster.task_prompt,
                raw_tablet=getattr(cluster, "raw_tablet", ""),
                causal_scars=tuple(getattr(cluster, "causal_scars", ()) or ()),
            )
            if mode == "live"
            else cluster
        )

        for arm_name in CANONICAL_FIVE_ARMS:
            raw_res = eff_executor(executor_cluster, arm_name, eff_budget)
            if isinstance(raw_res, Mapping):
                arm_prov = raw_res.get("provenance")
                if arm_prov != PROVENANCE_LIVE:
                    all_arms_live_provenance = False
            else:
                all_arms_live_provenance = False
            model_id, output_text, tokens_used, wall_clock_s = _validate_arm_budget(
                raw_res,
                arm_name=arm_name,
                cluster_id=cluster.cluster_id,
                budget_spec=eff_budget,
            )
            _assert_no_arm_label_leak(output_text)
            raw_by_arm[arm_name] = (model_id, output_text, tokens_used, wall_clock_s)
            wid = _make_witness_id(eff_blind_seed, cluster.cluster_id, arm_name)
            witness_to_arm[wid] = arm_name
            submissions.append(
                BlindWitnessSubmission(
                    witness_id=wid,
                    cluster_id=cluster.cluster_id,
                    output_text=output_text,
                )
            )

        # Deterministic blinding order independent of arm registration order.
        submissions.sort(key=lambda sub: sub.witness_id)
        total_submissions += len(submissions)

        scores_by_arm: dict[str, tuple[bool, float]] = {}
        for sub in submissions:
            _assert_no_arm_label_leak(sub.output_text)
            raw_score = eff_scorer(sub, cluster)
            arm_name = witness_to_arm[sub.witness_id]
            scores_by_arm[arm_name] = _normalize_witness_score(raw_score)

        cluster_map: dict[str, ArmRunOutcome] = {}
        cluster_entry_arms: dict[str, dict[str, Any]] = {}
        for arm_name in CANONICAL_FIVE_ARMS:
            model_id, output_text, tokens_used, wall_clock_s = raw_by_arm[arm_name]
            passed, score = scores_by_arm[arm_name]
            outcome = ArmRunOutcome(
                cluster_id=cluster.cluster_id,
                arm_name=arm_name,
                model_id=model_id,
                output_text=output_text,
                tokens_used=tokens_used,
                wall_clock_s=wall_clock_s,
                passed=passed,
                score=score,
            )
            cluster_map[arm_name] = outcome
            cluster_entry_arms[arm_name] = {
                "model_id": outcome.model_id,
                "tokens_used": outcome.tokens_used,
                "wall_clock_s": outcome.wall_clock_s,
                "passed": outcome.passed,
                "score": outcome.score,
            }

        outcomes_by_cluster.append(cluster_map)
        if is_holdout:
            holdout_outcomes.append(cluster_map)
        else:
            train_outcomes.append(cluster_map)
        cluster_results.append(
            {
                "cluster_id": cluster.cluster_id,
                "pillar": cluster.pillar,
                "split": "holdout" if is_holdout else "train",
                "arms": cluster_entry_arms,
            }
        )

    per_arm_summary: dict[str, dict[str, Any]] = {}
    n_clusters = len(outcomes_by_cluster)
    n_train = len(train_outcomes)
    n_holdout = len(holdout_outcomes)
    for arm_name in CANONICAL_FIVE_ARMS:
        arm_outcomes = [cmap[arm_name] for cmap in outcomes_by_cluster]
        pass_count = sum(1 for o in arm_outcomes if o.passed)
        if n_clusters > 0:
            raw_mean = sum(o.score for o in arm_outcomes) / float(n_clusters)
            mean_score = round(raw_mean, 6)
            variance = (
                sum((o.score - raw_mean) ** 2 for o in arm_outcomes) / float(n_clusters)
            )
            std_dev = math.sqrt(variance)
        else:
            mean_score = 0.0
            std_dev = 0.0
        total_tokens = sum(o.tokens_used for o in arm_outcomes)
        total_wall_clock_s = round(sum(o.wall_clock_s for o in arm_outcomes), 6)
        h_pass = sum(1 for cmap in holdout_outcomes if cmap[arm_name].passed)
        if n_train > 0 and n_holdout > 0:
            t_pass = sum(1 for cmap in train_outcomes if cmap[arm_name].passed)
            train_pass_rate = t_pass / float(n_train)
            holdout_pass_rate = h_pass / float(n_holdout)
            generalization_gap: float | None = round(
                train_pass_rate - holdout_pass_rate, 6
            )
        else:
            generalization_gap = None
        per_arm_summary[arm_name] = {
            "pass_count": pass_count,
            "mean_score": mean_score,
            "total_tokens": total_tokens,
            "total_wall_clock_s": total_wall_clock_s,
            "model_id": eff_budget.model_id,
            "n_clusters": n_clusters,
            "pass_rate_wilson_ci": compute_wilson_ci(pass_count, n_clusters),
            "score_std": round(std_dev, 6),
            "holdout_pass_count": h_pass,
            "holdout_n": n_holdout,
            "holdout_wilson_ci": compute_wilson_ci(h_pass, n_holdout),
            "generalization_gap": generalization_gap,
        }

    train_summary: dict[str, Any] = {
        "cluster_count": n_train,
        "per_arm": {
            arm_name: {
                "pass_count": sum(1 for cmap in train_outcomes if cmap[arm_name].passed),
                "mean_score": (
                    round(
                        sum(cmap[arm_name].score for cmap in train_outcomes) / float(n_train),
                        6,
                    )
                    if n_train > 0
                    else 0.0
                ),
            }
            for arm_name in CANONICAL_FIVE_ARMS
        },
    }

    # Confirmatory e-values are computed EXCLUSIVELY over holdout_v2 clusters.
    pairwise_e_values = _compute_pairwise_e_values(
        holdout_outcomes,
        alpha=alpha,
        p1=p1,
    )

    provenance = (
        PROVENANCE_LIVE
        if (mode == "live" and all_arms_live_provenance)
        else PROVENANCE_SYNTHETIC
    )
    confirmatory_valid = (
        mode == "live"
        and provenance == PROVENANCE_LIVE
        and is_canonical_corpus
        and len(holdout_outcomes) == len(holdout_ids)
        and preflight_report.status == "CLEAN"
    )
    witness_blinding = {
        "blinded": True,
        "submission_count": total_submissions,
        "seed_sha256": _sha256_text(eff_blind_seed),
    }

    payload: dict[str, Any] = {
        "schema_version": HOLDOUT_24CLUSTER_SCHEMA_VERSION,
        "mode": mode,
        "provenance": provenance,
        "confirmatory_valid": confirmatory_valid,
        "holdout_seal_sha256": verified_seal,
        "contamination_preflight": preflight_summary,
        "budget_spec": eff_budget.to_dict(),
        "cluster_count": n_clusters,
        "arms": list(CANONICAL_FIVE_ARMS),
        "per_arm_summary": per_arm_summary,
        "train_summary": train_summary,
        "pairwise_e_values": pairwise_e_values,
        "witness_blinding": witness_blinding,
        "cluster_results": cluster_results,
    }
    receipt_sha256 = compute_24cluster_receipt_seal(payload)

    return Holdout24ClusterReceipt(
        schema_version=HOLDOUT_24CLUSTER_SCHEMA_VERSION,
        mode=mode,
        provenance=provenance,
        confirmatory_valid=confirmatory_valid,
        holdout_seal_sha256=verified_seal,
        contamination_preflight=preflight_summary,
        budget_spec=eff_budget.to_dict(),
        cluster_count=n_clusters,
        arms=CANONICAL_FIVE_ARMS,
        per_arm_summary=per_arm_summary,
        train_summary=train_summary,
        pairwise_e_values=pairwise_e_values,
        witness_blinding=witness_blinding,
        cluster_results=tuple(cluster_results),
        receipt_sha256=receipt_sha256,
    )


__all__ = [
    "CANONICAL_FIVE_ARMS",
    "E_VALUE_CONFIRMATION_BAR",
    "HOLDOUT_24CLUSTER_SCHEMA_VERSION",
    "ArmRunOutcome",
    "BlindWitnessSubmission",
    "Holdout24ClusterReceipt",
    "HoldoutContaminationError",
    "HoldoutV2SealError",
    "MatchedBudgetSpec",
    "MatchedBudgetViolationError",
    "PairwiseEValueResult",
    "compute_24cluster_receipt_seal",
    "compute_wilson_ci",
    "final_holdout_v2",
    "run_24cluster_5arm_crucible",
    "verify_24cluster_receipt_seal",
]
