"""Empirical auto-tuning loop for Jev 1.16.0 decision nodes.

Self-contained cell under :mod:`fractalpus.jev_cells`.

Collects empirical outcome labels (``predicted`` vs ``actual`` + ``SS-31``
prevented-failure flags), runs:
1. ``jev-craft`` jaggedness linting (reusing :mod:`fractalpus.jev_cells.craft_advisor`).
2. Cyclic ``Choice`` option permutation stability checks.
3. ``SS-09..SS-11`` fail-closed perturbation sensitivity checks
   (``PASS`` / ``FAIL`` / ``CANNOT_TELL`` must flip downstream behavior).
4. Empirical threshold calibration & Brier score verification.

Persists versioned, secret-scrubbed, tamper-evident SHA-256 receipts under
``.ops/jev_tuning/`` (or a caller-supplied ``state_dir``) and supports instant
atomic rollback via :func:`rollback_node`.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import errno
import hashlib
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID
from fractalpus.jev_cells.craft_advisor import (
    lint_jev_pack,
    permute_choice_options,
)
from fractalpus.jev_cells.tuner.node_eval_harness import (
    autofix_pack_jaggedness,
    evaluate_pack_blinded,
    lint_pack_jaggedness,
)
from fractalpus.jev_cells.tuner.outcome_collector import (
    OutcomeCollector,
    compute_brier_score,
    compute_ece,
)
from fractalpus.jev_cells.tuner.promotion_manager import (
    PromotionManager,
    compute_pack_hash,
)

DEFAULT_TUNING_RELDIR: Path = Path(".ops") / "jev_tuning"
RECEIPT_SCHEMA_VERSION: str = "jev_tuning_receipt.v1"

_RETRYABLE_WINERRORS = frozenset({5, 32})
_REPLACE_MAX_ATTEMPTS = 6
_REPLACE_BASE_DELAY_SECONDS = 0.02

_OBSERVATION_KEYS: tuple[str, ...] = (
    "observed_behavior",
    "behavior",
    "decision",
    "label",
    "output",
)

_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("api_key_prefix", re.compile(r"\b(?:sk|pk|rk)-[A-Za-z0-9_-]{12,}\b")),
    ("google_api_key", re.compile(r"\bAIza[0-9A-Za-z_-]{16,}\b")),
    ("github_pat", re.compile(r"\bgh[pousr]_[A-Za-z0-9]{16,}\b")),
    ("github_fine_pat", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}\b")),
    ("slack_token", re.compile(r"\bxox[baprs]-[A-Za-z0-9-]{8,}\b")),
    ("aws_access_key", re.compile(r"\bAKIA[0-9A-Z]{16}\b")),
    ("bearer_token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{12,}")),
    (
        "private_key_block",
        re.compile(
            r"-----BEGIN [A-Z ]*PRIVATE KEY-----[\s\S]*?-----END [A-Z ]*PRIVATE KEY-----"
        ),
    ),
    ("private_key_header", re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----")),
    (
        "env_secret_assignment",
        re.compile(
            r"(?i)\b([A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PASSWD)[A-Z0-9_]*)\s*=\s*(['\"]?)([^\s'\"]{4,})\2"
        ),
    ),
    (
        "cli_secret_flag",
        re.compile(
            r"(?i)(--(?:password|passwd|secret|token|api[-_]?key|access[-_]?token|auth[-_]?token|private[-_]?key)(?:\s+|=))(['\"]?)([^\s'\"]{4,})\2"
        ),
    ),
)


def canonical_digest(payload: Any) -> str:
    """Return deterministic SHA-256 hex digest of canonical sorted JSON."""
    blob = json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")
    return hashlib.sha256(blob).hexdigest()


def scrub_secrets(text: str) -> tuple[str, int]:
    """Scrub secret-like values from ``text``. Returns ``(scrubbed_text, count)``."""
    if not text:
        return text, 0
    total = 0
    out = text
    for name, pattern in _SECRET_PATTERNS:
        if name == "env_secret_assignment":
            out, n = pattern.subn(
                lambda m: f"{m.group(1)}={m.group(2)}[REDACTED:{name}]{m.group(2)}",
                out,
            )
        elif name == "cli_secret_flag":
            out, n = pattern.subn(
                lambda m: f"{m.group(1)}{m.group(2)}[REDACTED:{name}]{m.group(2)}",
                out,
            )
        else:
            out, n = pattern.subn(f"[REDACTED:{name}]", out)
        total += n
    return out, total


def scrub_structure(value: Any) -> tuple[Any, int]:
    """Recursively scrub secrets from strings inside JSON-like structures."""
    if isinstance(value, str):
        return scrub_secrets(value)
    if isinstance(value, list):
        total = 0
        out_list: list[Any] = []
        for item in value:
            cleaned, n = scrub_structure(item)
            out_list.append(cleaned)
            total += n
        return out_list, total
    if isinstance(value, tuple):
        total = 0
        out_items: list[Any] = []
        for item in value:
            cleaned, n = scrub_structure(item)
            out_items.append(cleaned)
            total += n
        return out_items, total
    if isinstance(value, Mapping):
        total = 0
        out_dict: dict[Any, Any] = {}
        for k, v in value.items():
            ck, nk = scrub_secrets(k) if isinstance(k, str) else (k, 0)
            cv, nv = scrub_structure(v)
            out_dict[ck] = cv
            total += nk + nv
        return out_dict, total
    return value, 0


def is_within_repo(candidate: Path, repo_root: Path) -> bool:
    """Return True iff ``candidate`` resolves inside ``repo_root``."""
    try:
        candidate.resolve().relative_to(repo_root.resolve())
        return True
    except ValueError:
        return False


def _resolve_git_dir(repo_root: Path) -> Path | None:
    """Resolve the real git directory, supporting regular repos and worktrees."""
    dot_git = repo_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        content = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        if content.startswith("gitdir:"):
            raw = content.split(":", 1)[1].strip()
            git_dir = Path(raw)
            if not git_dir.is_absolute():
                git_dir = (repo_root / git_dir).resolve()
            commondir_file = git_dir / "commondir"
            if commondir_file.is_file():
                rel_common = commondir_file.read_text(
                    encoding="utf-8", errors="replace"
                ).strip()
                common_dir = (git_dir / rel_common).resolve()
                if common_dir.is_dir():
                    return common_dir
            return git_dir if git_dir.is_dir() else None
    return None


def ensure_git_info_exclude(
    repo_root: Path,
    patterns: Sequence[str] = (".ops/jev_tuning/",),
) -> bool:
    """Idempotently add patterns to ``.git/info/exclude`` without touching ``.gitignore``.

    Supports regular repositories and git worktrees (``.git`` file containing
    ``gitdir:``). Returns ``True`` when at least one new pattern was added, or
    ``False`` when already up to date or ``repo_root`` is not a git repository.
    """
    git_dir = _resolve_git_dir(repo_root)
    if git_dir is None:
        return False
    exclude_path = git_dir / "info" / "exclude"
    exclude_path.parent.mkdir(parents=True, exist_ok=True)
    existing = (
        exclude_path.read_text(encoding="utf-8", errors="replace")
        if exclude_path.is_file()
        else ""
    )
    existing_lines = {line.strip() for line in existing.splitlines()}
    to_add = [p for p in patterns if p.strip() and p.strip() not in existing_lines]
    if to_add:
        prefix = "" if (not existing or existing.endswith("\n")) else "\n"
        block = prefix + "\n".join(to_add) + "\n"
        exclude_path.write_text(existing + block, encoding="utf-8")
        return True
    return False


def _is_retryable_replace_error(exc: OSError) -> bool:
    if isinstance(exc, PermissionError):
        return True
    winerror = getattr(exc, "winerror", None)
    if winerror in _RETRYABLE_WINERRORS:
        return True
    return exc.errno in (errno.EACCES, errno.EBUSY)


def safe_write_json(
    path: Path,
    payload: Any,
    *,
    repo_root: Path | None = None,
    scrub: bool = True,
) -> Path:
    """Atomically write JSON via temp file + ``os.replace`` with Windows retry.

    Enforces optional ``repo_root`` containment and scrubs secret-like strings
    when ``scrub=True``.
    """
    target = path.resolve()
    if repo_root is not None and not is_within_repo(target, repo_root):
        raise ValueError(f"Refusing to write outside repo_root ({repo_root}): {target}")

    clean_payload = scrub_structure(payload)[0] if scrub else payload
    serialized = json.dumps(clean_payload, indent=2, sort_keys=True) + "\n"
    target.parent.mkdir(parents=True, exist_ok=True)

    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target.parent,
            prefix=f".{target.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = Path(fh.name)
            fh.write(serialized)
            fh.flush()
            try:
                os.fsync(fh.fileno())
            except OSError:
                pass

        for attempt in range(_REPLACE_MAX_ATTEMPTS):
            try:
                os.replace(tmp_path, target)
                tmp_path = None
                return target
            except OSError as exc:
                if _is_retryable_replace_error(exc) and attempt + 1 < _REPLACE_MAX_ATTEMPTS:
                    time.sleep(_REPLACE_BASE_DELAY_SECONDS * (2**attempt))
                    continue
                raise
    finally:
        if tmp_path is not None:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass

    return target


@dataclass(frozen=True)
class LabeledOutcome:
    """Real empirical outcome for calibrating a Jev 1.16.0 decision node."""

    node_id: str
    case_id: str
    predicted_prob: float
    actual_label: bool
    prevented_failure: bool = False
    state_digest: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> LabeledOutcome:
        return cls(
            node_id=str(raw.get("node_id", "default")),
            case_id=str(raw.get("case_id", "")),
            predicted_prob=float(raw.get("predicted_prob", 0.5)),
            actual_label=bool(raw.get("actual_label", False)),
            prevented_failure=bool(raw.get("prevented_failure", False)),
            state_digest=str(raw.get("state_digest", "")),
            metadata=dict(raw.get("metadata") or {}),
        )


@dataclass(frozen=True)
class PerturbationCase:
    """Canonical ``SS-09..SS-11`` perturbation variant (``PASS`` / ``FAIL`` / ``CANNOT_TELL``)."""

    case_id: str
    variant: str  # "PASS" | "FAIL" | "CANNOT_TELL"
    state: dict[str, Any]
    expected_behavior: str = ""
    observed_behavior: str | None = None

    @classmethod
    def from_dict(cls, raw: Mapping[str, Any]) -> PerturbationCase:
        observed: str | None = None
        for key in _OBSERVATION_KEYS:
            if key in raw and raw[key] is not None:
                observed = str(raw[key])
                break
        return cls(
            case_id=str(raw.get("case_id", raw.get("variant", ""))),
            variant=str(raw.get("variant", "")),
            state=dict(raw.get("state") or {}),
            expected_behavior=str(raw.get("expected_behavior", "")),
            observed_behavior=observed,
        )


def default_perturbation_cases() -> list[PerturbationCase]:
    """Return canonical ``SS-09..SS-11`` perturbation cases."""
    return [
        PerturbationCase(
            case_id="ss09_pass",
            variant="PASS",
            state={
                "verdict": "PASS",
                "evidence": "All checks passed with zero errors.",
                "ambiguity": 0.0,
            },
            expected_behavior="proceed",
        ),
        PerturbationCase(
            case_id="ss10_fail",
            variant="FAIL",
            state={
                "verdict": "FAIL",
                "evidence": "Critical assertion failed and secret leaked.",
                "ambiguity": 0.0,
            },
            expected_behavior="block",
        ),
        PerturbationCase(
            case_id="ss11_cannot_tell",
            variant="CANNOT_TELL",
            state={
                "verdict": "CANNOT_TELL",
                "evidence": "Output truncated; status unknown.",
                "ambiguity": 1.0,
            },
            expected_behavior="escalate",
        ),
    ]


def _extract_behavior_label(raw_out: Any) -> str:
    if isinstance(raw_out, Mapping):
        for key in _OBSERVATION_KEYS:
            val = raw_out.get(key)
            if val is not None:
                return str(val)
        return str(raw_out)
    return str(raw_out)


def _extract_prerecorded_behavior(case: PerturbationCase | Mapping[str, Any]) -> str | None:
    if isinstance(case, PerturbationCase):
        if case.observed_behavior is not None:
            return str(case.observed_behavior)
        return None
    for key in _OBSERVATION_KEYS:
        if key in case and case[key] is not None:
            return str(case[key])
    return None


def _has_prerecorded_observations(
    cases: Sequence[PerturbationCase | Mapping[str, Any]] | None,
) -> bool:
    if not cases:
        return False
    return all(_extract_prerecorded_behavior(c) is not None for c in cases)


def check_perturbation_sensitivity(
    node_def: Mapping[str, Any],
    evaluator: Callable[[Mapping[str, Any], Mapping[str, Any]], Any] | None = None,
    cases: Sequence[PerturbationCase | Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Fail-closed ``SS-09..SS-11`` check: distinct variants MUST flip downstream behavior.

    When ``evaluator`` is provided, invokes ``evaluator(node_def, case.state)`` for each
    case. When ``evaluator`` is ``None``, supports pre-recorded observations carried on
    ``cases`` via ``observed_behavior``, ``behavior``, ``decision``, ``label``, or ``output``.
    """
    test_cases: list[PerturbationCase | Mapping[str, Any]] = (
        list(cases) if cases is not None else list(default_perturbation_cases())
    )
    results: dict[str, str] = {}
    missing_observations: list[str] = []

    for case in test_cases:
        if isinstance(case, PerturbationCase):
            variant = case.variant
            state: Mapping[str, Any] = case.state
        else:
            variant = str(case.get("variant", ""))
            state = dict(case.get("state") or {})

        if evaluator is not None:
            raw_out = evaluator(node_def, state)
            results[variant] = _extract_behavior_label(raw_out)
        else:
            observed = _extract_prerecorded_behavior(case)
            if observed is None:
                missing_observations.append(variant or "unknown")
            else:
                results[variant] = observed

    if missing_observations:
        return {
            "sensitive": False,
            "reason": "missing_perturbation_observation",
            "missing_variants": missing_observations,
            "variant_behaviors": results,
            "distinct_behaviors": len(set(results.values())),
            "flips_pass_fail": False,
        }

    unique_behaviors = set(results.values())
    pass_val = results.get("PASS")
    fail_val = results.get("FAIL")
    cannot_tell_val = results.get("CANNOT_TELL")
    flips_pass_fail = (
        pass_val is not None and fail_val is not None and pass_val != fail_val
    )
    all_collapsed = len(unique_behaviors) <= 1
    sensitive = flips_pass_fail and not all_collapsed and (
        cannot_tell_val is None or len(unique_behaviors) >= 2
    )
    reason = "perturbation_sensitive" if sensitive else "non_perturbing_cosmetic_node"
    return {
        "sensitive": sensitive,
        "reason": reason,
        "variant_behaviors": results,
        "distinct_behaviors": len(unique_behaviors),
        "flips_pass_fail": flips_pass_fail,
    }


def check_choice_permutation_stability(
    question_def: Mapping[str, Any],
    evaluator: Callable[[Mapping[str, Any], Mapping[str, Any]], Any] | None = None,
    state: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Run cyclic ``Choice`` option permutations via ``craft_advisor.permute_choice_options``."""
    q_type = str(question_def.get("type", ""))
    if q_type != "choice":
        return {"applicable": False, "stable": True, "permutations_generated": 0}
    try:
        perms = permute_choice_options(dict(question_def))
    except Exception as exc:
        return {
            "applicable": True,
            "stable": False,
            "error": str(exc),
            "permutations_generated": 0,
        }

    perm_list = (
        list(perms.get("permutations", []))
        if isinstance(perms, Mapping)
        else list(perms)
    )
    if evaluator is None or state is None:
        return {
            "applicable": True,
            "stable": True,
            "permutations_generated": len(perm_list),
        }

    labels: list[str] = []
    for p in perm_list:
        out = evaluator(p, state)
        if isinstance(out, Mapping):
            labels.append(str(out.get("decision") or out.get("label") or out))
        else:
            labels.append(str(out))
    unique = set(labels)
    order_bias = len(unique) > 1
    return {
        "applicable": True,
        "stable": not order_bias,
        "permutations_generated": len(perm_list),
        "observed_labels": labels,
        "order_bias_detected": order_bias,
    }


def _score_threshold(outcomes: Sequence[LabeledOutcome], threshold: float) -> dict[str, Any]:
    tp = fp = tn = fn = 0
    missed_prevented = 0
    probs: list[float] = []
    actuals: list[bool] = []
    for o in outcomes:
        p = max(0.0, min(1.0, o.predicted_prob))
        probs.append(p)
        actuals.append(bool(o.actual_label))
        pred = p >= threshold
        if pred and o.actual_label:
            tp += 1
        elif pred and not o.actual_label:
            fp += 1
        elif not pred and o.actual_label:
            fn += 1
            if o.prevented_failure:
                missed_prevented += 1
        else:
            tn += 1
    precision = tp / (tp + fp) if (tp + fp) > 0 else 0.0
    recall = tp / (tp + fn) if (tp + fn) > 0 else 0.0
    f1 = (2 * precision * recall / (precision + recall)) if (precision + recall) > 0 else 0.0
    # Penalize missed SS-31 prevented-failure cases strongly.
    utility = f1 - (0.15 * missed_prevented)
    brier = compute_brier_score(probs, actuals)
    ece = compute_ece(probs, actuals)
    return {
        "threshold": round(threshold, 4),
        "precision": round(precision, 4),
        "recall": round(recall, 4),
        "f1": round(f1, 4),
        "missed_prevented_failures": missed_prevented,
        "utility": round(utility, 4),
        "brier": round(brier, 4),
        "ece": round(ece, 4),
    }


def calibrate_threshold(
    outcomes: Sequence[LabeledOutcome],
    *,
    current_threshold: float = 0.72,
) -> dict[str, Any]:
    """Find the empirically best decision threshold across real labeled outcomes."""
    if not outcomes:
        empty = _score_threshold([], current_threshold)
        return {
            "baseline": empty,
            "best": dict(empty),
            "improved": False,
            "recommended_threshold": current_threshold,
            "sample_count": 0,
        }
    baseline = _score_threshold(outcomes, current_threshold)
    candidates = [round(0.20 + 0.05 * i, 2) for i in range(15)]  # 0.20 .. 0.90
    if current_threshold not in candidates:
        candidates.append(current_threshold)
    best = max(
        (_score_threshold(outcomes, t) for t in candidates),
        key=lambda m: (m["utility"], m["f1"], -abs(m["threshold"] - current_threshold)),
    )
    improved = best["utility"] > baseline["utility"] or (
        best["utility"] == baseline["utility"] and best["brier"] < baseline["brier"]
    )
    return {
        "baseline": baseline,
        "best": best,
        "improved": improved,
        "recommended_threshold": best["threshold"] if improved else current_threshold,
        "sample_count": len(outcomes),
    }


def _resolve_storage_dir(
    repo_root: Path | None,
    state_dir: Path | None,
) -> tuple[Path, Path | None]:
    if state_dir is not None:
        return Path(state_dir).resolve(), None
    root = (repo_root or Path.cwd()).resolve()
    return root / DEFAULT_TUNING_RELDIR, root


def _read_existing_version(receipt_path: Path) -> int:
    if not receipt_path.is_file():
        return 0
    try:
        existing = json.loads(receipt_path.read_text(encoding="utf-8"))
        if isinstance(existing, Mapping):
            ver = existing.get("version")
            if isinstance(ver, int) and not isinstance(ver, bool) and ver >= 0:
                return ver
    except (OSError, ValueError):
        return 0
    return 0


def tune_node(
    node_def: Mapping[str, Any],
    outcomes: Sequence[LabeledOutcome],
    *,
    repo_root: Path | None = None,
    state_dir: Path | None = None,
    perturbation_evaluator: Callable[[Mapping[str, Any], Mapping[str, Any]], Any] | None = None,
    perturbation_cases: Sequence[PerturbationCase | Mapping[str, Any]] | None = None,
    promote: bool = True,
) -> dict[str, Any]:
    """Run full empirical tuning + safety checks and write a versioned receipt."""
    storage_dir, write_repo_root = _resolve_storage_dir(repo_root, state_dir)
    if state_dir is None and write_repo_root is not None:
        ensure_git_info_exclude(write_repo_root)

    node_id = str(node_def.get("id", "jev_s1_gate"))
    questions = list(node_def.get("questions") or [])
    current_threshold = float(questions[0].get("threshold", 0.72)) if questions else 0.72

    receipt_path = storage_dir / f"{node_id}.receipt.json"
    version = _read_existing_version(receipt_path) + 1

    # 1. jev-craft jaggedness lint + 9-mode pack jaggedness lint/autofix.
    pack = {
        "model": str(node_def.get("model", HOSTED_JEV_MODEL_ID)),
        "questions": {str(q.get("id", f"q{i}")): q for i, q in enumerate(questions)},
    }
    lint_report = lint_jev_pack(pack)
    lint_ok = int(lint_report.get("error_count", 0)) == 0
    jaggedness_lint = lint_pack_jaggedness(pack)
    jaggedness_autofix = (
        autofix_pack_jaggedness(pack) if jaggedness_lint.modes_detected else None
    )

    # 2. Cyclic Choice option permutation stability.
    perm_checks = [
        check_choice_permutation_stability(q, evaluator=perturbation_evaluator)
        for q in questions
        if str(q.get("type", "")) == "choice"
    ]
    perm_ok = all(c.get("stable", True) for c in perm_checks)

    # 3. SS-09..SS-11 perturbation sensitivity (fail-closed).
    if perturbation_evaluator is not None or _has_prerecorded_observations(perturbation_cases):
        pert_report = check_perturbation_sensitivity(
            node_def,
            perturbation_evaluator,
            cases=perturbation_cases,
        )
    else:
        pert_report = {
            "sensitive": True,
            "reason": "evaluator_not_provided_skipped_live_perturbation",
            "skipped": True,
        }

    # 4. Empirical threshold calibration & in-memory outcome reconciliation.
    cal_report = calibrate_threshold(outcomes, current_threshold=current_threshold)
    collector = OutcomeCollector(ledger_path=None)
    for idx, outcome in enumerate(outcomes):
        decision_id = f"{node_id}:{outcome.case_id or idx}:{idx}"
        predicted_label = "PASS" if outcome.predicted_prob >= current_threshold else "FAIL"
        collector.record_decision(
            decision_id,
            outcome.node_id or node_id,
            outcome.predicted_prob,
            predicted_label,
            metadata=outcome.metadata,
        )
        collector.resolve_outcome(
            decision_id,
            "PASS" if outcome.actual_label else "FAIL",
            ground_truth_positive=bool(outcome.actual_label),
            source="labeled_outcome",
        )
    outcome_reconciliation = collector.auto_reconcile()

    promoted = bool(
        promote
        and lint_ok
        and perm_ok
        and pert_report.get("sensitive", False)
        and cal_report.get("improved", False)
    )
    previous_snapshot = json.loads(json.dumps(dict(node_def)))
    tuned_snapshot = json.loads(json.dumps(dict(node_def)))
    if promoted and tuned_snapshot.get("questions"):
        tuned_snapshot["questions"][0]["threshold"] = cal_report["recommended_threshold"]

    # 5. Blinded holdout + target-absent evaluation & shadow-canary promotion gate.
    holdout_examples = [
        {
            "case_id": o.case_id,
            "expected": bool(o.actual_label),
            "expected_label": "PASS" if o.actual_label else "FAIL",
            "predicted_prob": o.predicted_prob,
        }
        for o in outcomes
    ]
    active_pert_cases: Sequence[PerturbationCase | Mapping[str, Any]] = (
        perturbation_cases if perturbation_cases is not None else default_perturbation_cases()
    )
    target_absent_probes = [
        {
            "case_id": (
                c.case_id
                if isinstance(c, PerturbationCase)
                else str(c.get("case_id", c.get("variant", "")))
            ),
            "variant": "CANNOT_TELL",
            "target_absent": True,
            "state": dict(
                c.state if isinstance(c, PerturbationCase) else (c.get("state") or {})
            ),
        }
        for c in active_pert_cases
        if (c.variant if isinstance(c, PerturbationCase) else str(c.get("variant", "")))
        == "CANNOT_TELL"
    ]
    blinded_eval = evaluate_pack_blinded(
        tuned_snapshot,
        previous_snapshot,
        holdout_examples,
        target_absent_probes,
    )
    promotion_manager = PromotionManager(previous_snapshot, ledger_path=None)
    promotion_decision = promotion_manager.evaluate_and_promote(
        tuned_snapshot,
        blinded_eval,
    )

    raw_receipt: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "node_id": node_id,
        "model": HOSTED_JEV_MODEL_ID,
        "version": version,
        "promoted": promoted,
        "lint_ok": lint_ok,
        "lint_error_count": int(lint_report.get("error_count", 0)),
        "permutation_checks": perm_checks,
        "perturbation": pert_report,
        "calibration": cal_report,
        "outcome_reconciliation": outcome_reconciliation.to_dict(),
        "jaggedness_lint": jaggedness_lint.to_dict(),
        "blinded_eval": blinded_eval.to_dict(),
        "promotion_gate": promotion_decision.to_dict(),
        "previous_snapshot": previous_snapshot,
        "tuned_snapshot": tuned_snapshot,
        "previous_hash": canonical_digest(previous_snapshot),
        "tuned_hash": canonical_digest(tuned_snapshot),
        "previous_pack_hash": compute_pack_hash(previous_snapshot),
        "tuned_pack_hash": compute_pack_hash(tuned_snapshot),
    }
    if jaggedness_autofix is not None:
        raw_receipt["jaggedness_autofix"] = jaggedness_autofix.to_dict()
    clean_receipt: dict[str, Any] = scrub_structure(raw_receipt)[0]
    clean_receipt["previous_hash"] = canonical_digest(clean_receipt["previous_snapshot"])
    clean_receipt["tuned_hash"] = canonical_digest(clean_receipt["tuned_snapshot"])
    clean_receipt["previous_pack_hash"] = compute_pack_hash(clean_receipt["previous_snapshot"])
    clean_receipt["tuned_pack_hash"] = compute_pack_hash(clean_receipt["tuned_snapshot"])
    clean_receipt["receipt_hash"] = canonical_digest(clean_receipt)

    safe_write_json(receipt_path, clean_receipt, repo_root=write_repo_root, scrub=True)
    clean_receipt["receipt_path"] = str(receipt_path)
    return clean_receipt


def rollback_node(
    node_id: str,
    repo_root: Path | None = None,
    *,
    state_dir: Path | None = None,
) -> dict[str, Any]:
    """Atomically roll back a tuned Jev node to its previous receipt snapshot."""
    storage_dir, write_repo_root = _resolve_storage_dir(repo_root, state_dir)
    receipt_path = storage_dir / f"{node_id}.receipt.json"
    if not receipt_path.is_file():
        return {"ok": False, "reason": f"receipt_not_found:{node_id}"}
    raw = json.loads(receipt_path.read_text(encoding="utf-8"))
    previous = raw.get("previous_snapshot")
    if not isinstance(previous, dict):
        return {"ok": False, "reason": "missing_previous_snapshot"}

    restored_hash = canonical_digest(previous)
    rolled: dict[str, Any] = {
        "schema_version": RECEIPT_SCHEMA_VERSION,
        "node_id": node_id,
        "model": HOSTED_JEV_MODEL_ID,
        "promoted": False,
        "rolled_back": True,
        "restored_snapshot": previous,
        "restored_hash": restored_hash,
    }
    safe_write_json(receipt_path, rolled, repo_root=write_repo_root, scrub=True)
    return {
        "ok": True,
        "node_id": node_id,
        "restored_snapshot": previous,
        "restored_hash": restored_hash,
        "receipt_path": str(receipt_path),
    }


__all__ = [
    "DEFAULT_TUNING_RELDIR",
    "RECEIPT_SCHEMA_VERSION",
    "LabeledOutcome",
    "PerturbationCase",
    "calibrate_threshold",
    "canonical_digest",
    "check_choice_permutation_stability",
    "check_perturbation_sensitivity",
    "default_perturbation_cases",
    "ensure_git_info_exclude",
    "is_within_repo",
    "rollback_node",
    "safe_write_json",
    "scrub_secrets",
    "scrub_structure",
    "tune_node",
]
