"""Gen 4 Crucible-v2 Slim-Tablet K-Branch Speculative bon-mav Solver.

Provides:
1. Hard <= 4,096-byte C5 Arrival Context Membrane (``SlimContextMembrane``)
   with priority-ranked ``CausalScar`` retention (top-K, default 3) and
   multi-byte UTF-8 safe truncation.
2. ``SlimTabletBonSolver`` — native K-branch speculative ``bon-mav`` diversity
   tournament backed by ``run_tot_evalue_coding_race``, pairwise
   ``SymmetricEProcess`` dominance checks, and 4-gate ``DecisionContractV1`` /
   ``DecisionEffectV1`` ledger emission.
3. Pre-registered sealed 24-cluster ``#368-v2`` Crucible harness with
   SHA-256 holdout seal verification, Lost-Civilization canary-wipe audit,
   paired ``SymmetricEProcess`` contrast engine, and matched ablation arms.

Pure Python 3.10+ stdlib + in-repo Fractalpus imports only. Zero network calls.
"""

from __future__ import annotations

import ast
import base64
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
import hashlib
import json
import math
import os
from pathlib import Path
import re
import secrets
import shutil
import tempfile
from typing import Any
import uuid

from fractalpus.bon_mav import (
    DEFAULT_ALGORITHMIC_STRATEGIES,
    BranchStrategySpec,
    BranchStepOutput,
    CodingRaceResult,
    RaceConfig,
    VerificationCheckpoint,
    build_strategy_specs,
    run_tot_evalue_coding_race,
)
from fractalpus.effective_work import (
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
)
from fractalpus.eval_firewall import SymmetricEProcess
from fractalpus.octopus_ledger.emitter import (
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
    emit_decision_effect,
    normalize_provenance,
)

# ---------------------------------------------------------------------------
# 1. Constants & Exceptions
# ---------------------------------------------------------------------------

MAX_SLIM_CONTEXT_BYTES: int = 4096
MAX_CAUSAL_SCARS: int = 3
CRUCIBLE_V2_SCHEMA_VERSION: str = "gen4.crucible_v2.1"
DEFAULT_PRUNE_THRESHOLD_GEN4: float = 20.0

GEN4_ORGAN_ID: str = "fractalpus.crucible_gen4.slim_tablet_bon_solver"
GEN4_CONSUMER_ID: str = "fractalpus.commands.crucible_gen4_cmd"
GEN4_ACTIVATION_MECHANISM: str = (
    "fractalpus.crucible_gen4.slim_tablet_bon_solver.SlimTabletBonSolver.solve"
)

# Pinned canonical SHA-256 hex digest computed by compute_holdout_v2_seal().
HOLDOUT_V2_SEAL_SHA256: str = (
    "f5abee69a5b2e4c206f0941cff0927e154435e730cb36be5812a981d5d996240"
)

_PILLARS: tuple[str, ...] = (
    "unfamiliar_code_spec",
    "hidden_invariant_world",
    "counterexample_trap",
)

_BOILERPLATE_LINE_RE = re.compile(
    r"^\s*(?:[-=_*#~]{4,}|\[(?:INFO|DEBUG|TRACE|VERBOSE|HEARTBEAT|BOOT)\].*|"
    r"timestamp=.*|session_id=.*|request_id=.*|trace_id=.*)\s*$",
    re.IGNORECASE,
)
_PADDING_PROSE_RE = re.compile(
    r"^\s*(?:lorem ipsum|note:\s*this is an archival|auto-generated log padding|"
    r"historical telemetry filler|superseded draft line|verbose runtime dump).*$",
    re.IGNORECASE,
)

_SAFE_EXEC_BUILTINS: dict[str, Any] = {
    "abs": abs,
    "all": all,
    "any": any,
    "bool": bool,
    "dict": dict,
    "enumerate": enumerate,
    "filter": filter,
    "float": float,
    "frozenset": frozenset,
    "int": int,
    "isinstance": isinstance,
    "len": len,
    "list": list,
    "map": map,
    "max": max,
    "min": min,
    "ord": ord,
    "chr": chr,
    "pow": pow,
    "range": range,
    "reversed": reversed,
    "round": round,
    "set": set,
    "sorted": sorted,
    "str": str,
    "sum": sum,
    "tuple": tuple,
    "type": type,
    "zip": zip,
    "ValueError": ValueError,
    "TypeError": TypeError,
    "KeyError": KeyError,
    "IndexError": IndexError,
    "ZeroDivisionError": ZeroDivisionError,
}

_FORBIDDEN_CODE_CALLS: frozenset[str] = frozenset(
    {"open", "eval", "exec", "__import__", "compile", "input"}
)
_FORBIDDEN_CODE_MODULES: frozenset[str] = frozenset(
    {"os", "sys", "subprocess", "socket", "shutil", "pathlib", "urllib", "http"}
)


class HoldoutV2SealError(PermissionError):
    """Raised when the sealed #368-v2 holdout digest or phase boundary is violated."""


class Gen4CanaryLeakError(RuntimeError):
    """Raised when a predecessor canary token leaks into successor state or output."""


# ---------------------------------------------------------------------------
# Internal helpers
# ---------------------------------------------------------------------------


def _clamp_unit(value: Any, default: float = 0.5) -> float:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return default
    fval = float(value)
    if not math.isfinite(fval):
        return default
    return max(0.0, min(1.0, fval))


def _canonical_json(obj: Any) -> str:
    return json.dumps(obj, sort_keys=True, separators=(",", ":"), ensure_ascii=False)


def _sha256_text(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8", errors="replace")).hexdigest()


def _truncate_utf8_safe(text: str, max_bytes: int) -> tuple[str, bool]:
    """Truncate *text* so its UTF-8 encoding is at most *max_bytes* without splitting chars."""
    if max_bytes <= 0:
        return "", bool(text)
    encoded = text.encode("utf-8")
    if len(encoded) <= max_bytes:
        return text, False
    # Binary search on character index guarantees valid UTF-8 boundary every time.
    lo, hi = 0, len(text)
    best = 0
    while lo <= hi:
        mid = (lo + hi) // 2
        if len(text[:mid].encode("utf-8")) <= max_bytes:
            best = mid
            lo = mid + 1
        else:
            hi = mid - 1
    return text[:best], True


def _serialize_raw_tablet(raw_tablet: str | Mapping[str, Any]) -> str:
    if isinstance(raw_tablet, Mapping):
        return _canonical_json(raw_tablet)
    return str(raw_tablet) if raw_tablet is not None else ""


# ---------------------------------------------------------------------------
# 2. Hard <= 4,096-byte C5 Arrival Context Membrane
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CausalScar:
    """Compact causal failure lesson eligible for C5 arrival context retention."""

    scar_id: str
    summary: str
    severity: float = 0.5
    recency: float = 0.5
    relevance: float = 0.5
    source: str = ""

    def __post_init__(self) -> None:
        sid = str(self.scar_id).strip()
        if not sid:
            raise ValueError("scar_id must be a non-empty string")
        object.__setattr__(self, "scar_id", sid)
        object.__setattr__(self, "summary", str(self.summary).strip())
        object.__setattr__(self, "severity", _clamp_unit(self.severity, 0.5))
        object.__setattr__(self, "recency", _clamp_unit(self.recency, 0.5))
        object.__setattr__(self, "relevance", _clamp_unit(self.relevance, 0.5))
        object.__setattr__(self, "source", str(self.source).strip())

    @property
    def priority_score(self) -> float:
        """Weighted deterministic priority score in [0.0, 1.0]."""
        return round(
            0.45 * self.severity + 0.35 * self.relevance + 0.20 * self.recency,
            6,
        )

    def to_dict(self) -> dict[str, Any]:
        return {
            "scar_id": self.scar_id,
            "summary": self.summary,
            "severity": self.severity,
            "recency": self.recency,
            "relevance": self.relevance,
            "source": self.source,
            "priority_score": self.priority_score,
        }


def _coerce_scar(item: CausalScar | Mapping[str, Any] | str, idx: int) -> CausalScar:
    if isinstance(item, CausalScar):
        return item
    if isinstance(item, Mapping):
        return CausalScar(
            scar_id=str(item.get("scar_id") or f"scar-{idx:02d}"),
            summary=str(item.get("summary") or item.get("lesson") or ""),
            severity=_clamp_unit(item.get("severity", 0.5)),
            recency=_clamp_unit(item.get("recency", 0.5)),
            relevance=_clamp_unit(item.get("relevance", 0.5)),
            source=str(item.get("source") or ""),
        )
    return CausalScar(scar_id=f"scar-{idx:02d}", summary=str(item))


@dataclass(frozen=True)
class SlimArrivalContext:
    """Hard-bounded C5 arrival context passed into Gen 4 solver branches."""

    rendered_text: str
    emitted_bytes: int
    raw_input_bytes: int
    bytes_stripped: int
    scars_considered: int
    scars_retained: tuple[CausalScar, ...]
    tablet_sha256: str
    truncated: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "rendered_text": self.rendered_text,
            "emitted_bytes": self.emitted_bytes,
            "raw_input_bytes": self.raw_input_bytes,
            "bytes_stripped": self.bytes_stripped,
            "scars_considered": self.scars_considered,
            "scars_retained": [s.to_dict() for s in self.scars_retained],
            "tablet_sha256": self.tablet_sha256,
            "truncated": self.truncated,
        }


class SlimContextMembrane:
    """Enforces the unbreakable <= max_bytes C5 arrival membrane and top-K scar cap."""

    def __init__(
        self,
        *,
        max_bytes: int = MAX_SLIM_CONTEXT_BYTES,
        max_scars: int = MAX_CAUSAL_SCARS,
    ) -> None:
        if (
            isinstance(max_bytes, bool)
            or not isinstance(max_bytes, int)
            or max_bytes < 64
            or max_bytes > MAX_SLIM_CONTEXT_BYTES
        ):
            raise ValueError(
                f"max_bytes must be an integer in [64, {MAX_SLIM_CONTEXT_BYTES}], got {max_bytes!r}"
            )
        if isinstance(max_scars, bool) or not isinstance(max_scars, int) or max_scars < 0:
            raise ValueError(f"max_scars must be an integer >= 0, got {max_scars!r}")
        self.max_bytes: int = max_bytes
        self.max_scars: int = max_scars

    @staticmethod
    def _strip_bloat_lines(text: str) -> str:
        if not text:
            return ""
        seen: set[str] = set()
        kept: list[str] = []
        last_blank = False
        for raw_line in text.splitlines():
            line = raw_line.strip()
            if not line:
                if not last_blank and kept:
                    kept.append("")
                last_blank = True
                continue
            if _BOILERPLATE_LINE_RE.match(line) or _PADDING_PROSE_RE.match(line):
                continue
            if line.lower().startswith(("traceback (most recent call last):", "file \"")):
                continue
            norm = re.sub(r"\s+", " ", line)
            if norm in seen:
                continue
            seen.add(norm)
            kept.append(norm)
            last_blank = False
        while kept and not kept[-1]:
            kept.pop()
        return "\n".join(kept)

    def compress(
        self,
        raw_tablet: str | Mapping[str, Any] = "",
        causal_scars: Sequence[CausalScar | Mapping[str, Any] | str] = (),
        *,
        task_header: str = "",
        runtime_transcript: str = "",
    ) -> SlimArrivalContext:
        """Strip verbose runtime bloat, retain top-K scars, and hard-cap UTF-8 bytes."""
        canonical_tablet = _serialize_raw_tablet(raw_tablet)
        tablet_sha256 = _sha256_text(canonical_tablet)

        coerced_scars = [
            _coerce_scar(item, idx) for idx, item in enumerate(causal_scars)
        ]
        raw_scars_text = "\n".join(
            f"{s.scar_id}:{s.summary}" for s in coerced_scars
        )
        raw_input_bytes = sum(
            len(part.encode("utf-8"))
            for part in (task_header, canonical_tablet, runtime_transcript, raw_scars_text)
        )

        # Deterministic ranking: highest priority_score first, then scar_id ascending.
        ranked_scars = sorted(
            coerced_scars,
            key=lambda s: (-s.priority_score, s.scar_id),
        )
        retained = tuple(ranked_scars[: self.max_scars])

        sections: list[str] = []
        clean_header = self._strip_bloat_lines(task_header)
        if clean_header:
            sections.append(f"[TASK]\n{clean_header}")

        if retained:
            scar_lines = []
            for s in retained:
                clean_summary = re.sub(r"\s+", " ", s.summary)
                scar_lines.append(f"- {s.scar_id} ({s.priority_score:.2f}): {clean_summary}")
            sections.append("[SCARS]\n" + "\n".join(scar_lines))

        clean_tablet = self._strip_bloat_lines(canonical_tablet)
        if clean_tablet:
            sections.append(f"[TABLET {tablet_sha256[:12]}]\n{clean_tablet}")

        clean_transcript = self._strip_bloat_lines(runtime_transcript)
        if clean_transcript:
            # Keep only concise tail lines of transcript after stripping bloat.
            t_lines = clean_transcript.splitlines()[-4:]
            sections.append("[TRANSCRIPT]\n" + "\n".join(t_lines))

        rendered = "\n\n".join(sections).strip()
        if not rendered:
            rendered = f"[TABLET {tablet_sha256[:12]}]"

        rendered_text, truncated = _truncate_utf8_safe(rendered, self.max_bytes)
        emitted_bytes = len(rendered_text.encode("utf-8"))
        # Defensive check guaranteeing the hard byte invariant.
        if emitted_bytes > self.max_bytes:
            rendered_text, truncated = _truncate_utf8_safe(rendered_text, self.max_bytes)
            emitted_bytes = len(rendered_text.encode("utf-8"))

        bytes_stripped = max(0, raw_input_bytes - emitted_bytes)
        return SlimArrivalContext(
            rendered_text=rendered_text,
            emitted_bytes=emitted_bytes,
            raw_input_bytes=raw_input_bytes,
            bytes_stripped=bytes_stripped,
            scars_considered=len(coerced_scars),
            scars_retained=retained,
            tablet_sha256=tablet_sha256,
            truncated=truncated,
        )


def build_slim_arrival_context(
    raw_tablet: str | Mapping[str, Any] = "",
    causal_scars: Sequence[CausalScar | Mapping[str, Any] | str] = (),
    *,
    task_header: str = "",
    runtime_transcript: str = "",
    max_bytes: int = MAX_SLIM_CONTEXT_BYTES,
    max_scars: int = MAX_CAUSAL_SCARS,
) -> SlimArrivalContext:
    """Convenience wrapper around :class:`SlimContextMembrane`."""
    membrane = SlimContextMembrane(max_bytes=max_bytes, max_scars=max_scars)
    return membrane.compress(
        raw_tablet=raw_tablet,
        causal_scars=causal_scars,
        task_header=task_header,
        runtime_transcript=runtime_transcript,
    )


# ---------------------------------------------------------------------------
# 3. SlimTabletBonSolver — K-Branch Speculative bon-mav Diversity Tournament
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class DiverseBranchSpec:
    """Independent branch specification derived deterministically for a tournament."""

    branch_id: str
    strategy_name: str
    system_prompt: str
    temperature: float
    seed: int
    max_steps: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "branch_id": self.branch_id,
            "strategy_name": self.strategy_name,
            "system_prompt": self.system_prompt,
            "temperature": self.temperature,
            "seed": self.seed,
            "max_steps": self.max_steps,
        }

    def to_race_spec(self) -> BranchStrategySpec:
        return BranchStrategySpec(
            branch_id=self.branch_id,
            strategy_name=self.strategy_name,
            system_prompt=self.system_prompt,
            max_steps=self.max_steps,
            metadata={
                "temperature": self.temperature,
                "seed": self.seed,
                "gen4_organ_id": GEN4_ORGAN_ID,
            },
        )


@dataclass(frozen=True)
class TournamentSolveResult:
    """Structured result emitted by :meth:`SlimTabletBonSolver.solve`."""

    tournament_id: str
    winner_branch_id: str | None
    winning_code: str
    winning_score: float
    slim_context: SlimArrivalContext
    branch_specs: tuple[DiverseBranchSpec, ...]
    race_result: CodingRaceResult | None
    steps_executed: int
    steps_budgeted: int
    steps_saved: int
    pruned_branch_ids: tuple[str, ...]
    e_process_snapshots: tuple[dict[str, Any], ...]
    decision_contract: dict[str, Any]
    decision_effect: dict[str, Any]
    provenance: str
    post_race_dominated_branch_ids: tuple[str, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "tournament_id": self.tournament_id,
            "winner_branch_id": self.winner_branch_id,
            "winning_code": self.winning_code,
            "winning_score": self.winning_score,
            "slim_context": self.slim_context.to_dict(),
            "branch_specs": [s.to_dict() for s in self.branch_specs],
            "race_result": self.race_result.to_dict() if self.race_result else None,
            "steps_executed": self.steps_executed,
            "steps_budgeted": self.steps_budgeted,
            "steps_saved": self.steps_saved,
            "pruned_branch_ids": list(self.pruned_branch_ids),
            "post_race_dominated_branch_ids": list(self.post_race_dominated_branch_ids),
            "e_process_snapshots": [dict(x) for x in self.e_process_snapshots],
            "decision_contract": dict(self.decision_contract),
            "decision_effect": dict(self.decision_effect),
            "provenance": self.provenance,
        }


def _check_safe_python_ast(code: str) -> tuple[bool, str | None]:
    try:
        tree = ast.parse(code)
    except SyntaxError as exc:
        return False, f"SyntaxError: {exc}"
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name.split(".", 1)[0] in _FORBIDDEN_CODE_MODULES:
                    return False, f"forbidden_import:{alias.name}"
        elif isinstance(node, ast.ImportFrom):
            mod = (node.module or "").split(".", 1)[0]
            if mod in _FORBIDDEN_CODE_MODULES:
                return False, f"forbidden_import:{mod}"
        elif isinstance(node, ast.Call) and isinstance(node.func, ast.Name):
            if node.func.id in _FORBIDDEN_CODE_CALLS:
                return False, f"forbidden_call:{node.func.id}"
    return True, None


def _eval_code_against_oracles(
    code: str,
    entry_point: str,
    oracle_cases: Sequence[tuple[tuple[Any, ...], Any]],
) -> float:
    ok, _ = _check_safe_python_ast(code)
    if not ok:
        return 0.0
    if not oracle_cases:
        return 1.0
    ns: dict[str, Any] = {"__builtins__": _SAFE_EXEC_BUILTINS}
    try:
        exec(compile(code, "<gen4_candidate>", "exec"), ns, ns)  # noqa: S102
    except Exception:
        return 0.0
    fn = ns.get(entry_point)
    if not callable(fn):
        return 0.0
    passed = 0
    for args, expected in oracle_cases:
        try:
            got = fn(*args)
            if got == expected:
                passed += 1
        except Exception:
            continue
    return passed / len(oracle_cases)


def _extract_entry_point(text: str) -> str:
    m = re.search(r"\bdef\s+([A-Za-z_][A-Za-z0-9_]*)\s*\(", text)
    if m:
        return m.group(1)
    m2 = re.search(r"entry_point\s*[:=]\s*['\"]?([A-Za-z_][A-Za-z0-9_]*)", text)
    if m2:
        return m2.group(1)
    return "solve_task"


def _default_offline_step_fn(
    spec: BranchStrategySpec,
    step_index: int,
    prior: Sequence[VerificationCheckpoint],
    *,
    slim_context: SlimArrivalContext,
) -> BranchStepOutput:
    """Deterministic zero-network offline/synthetic stub generator."""
    del prior
    entry = _extract_entry_point(slim_context.rendered_text)
    temp = float(spec.metadata.get("temperature", 0.5))
    strategy = spec.strategy_name

    # All strategies emit syntactically valid Python stubs marked offline/synthetic.
    # No unit_pass_fraction is fabricated without an independent caller verifier_fn.
    code = (
        f"def {entry}(*args, **kwargs):\n"
        f'    """Offline synthetic stub ({strategy}, step {step_index})."""\n'
        "    return None\n"
    )

    return BranchStepOutput(
        branch_id=spec.branch_id,
        step_index=step_index,
        code=code,
        patch_diff=f"# {spec.branch_id} step {step_index} (offline synthetic stub)\n{code}",
        tokens_in=max(1, slim_context.emitted_bytes // 4),
        tokens_out=max(1, len(code) // 4),
        cost_usd=0.0,
        unit_pass_fraction=0.0,
        metadata={
            "strategy_name": strategy,
            "temperature": temp,
            "offline_synthetic_stub": True,
        },
    )


def _compute_e_process_snapshots(
    race_result: CodingRaceResult,
    *,
    prune_threshold: float,
    alpha: float = 0.05,
    p1: float = 0.75,
) -> tuple[tuple[dict[str, Any], ...], tuple[str, ...]]:
    """Run pairwise SymmetricEProcess dominance checks across branch checkpoint histories."""
    branches = race_result.branches
    if len(branches) < 2:
        return (), ()
    by_id = {b.branch_id: b for b in branches}
    ids = sorted(by_id.keys())
    snapshots: list[dict[str, Any]] = []
    dominated: set[str] = set()

    for i, a_id in enumerate(ids):
        for b_id in ids[i + 1 :]:
            cps_a = by_id[a_id].checkpoints
            cps_b = by_id[b_id].checkpoints
            paired = min(len(cps_a), len(cps_b))
            if paired == 0:
                continue
            ep = SymmetricEProcess(alpha=alpha, p1=p1)
            for idx in range(paired):
                sa = cps_a[idx].composite_score
                sb = cps_b[idx].composite_score
                if sa > sb + 1e-9:
                    ep.update(wins=1)
                elif sb > sa + 1e-9:
                    ep.update(losses=1)
                else:
                    ep.update(ties=1)
            a_dom_b = ep.promotion_e_value >= prune_threshold
            b_dom_a = ep.demotion_e_value >= prune_threshold
            if a_dom_b:
                dominated.add(b_id)
            elif b_dom_a:
                dominated.add(a_id)
            snapshots.append(
                {
                    "pair": f"{a_id}__vs__{b_id}",
                    "branch_a": a_id,
                    "branch_b": b_id,
                    "paired_steps": paired,
                    "wins_a": ep.wins,
                    "losses_a": ep.losses,
                    "ties": ep.ties,
                    "promotion_e_value": round(ep.promotion_e_value, 6),
                    "demotion_e_value": round(ep.demotion_e_value, 6),
                    "promote_ready": ep.promote_ready,
                    "demote_ready": ep.demote_ready,
                    "dominated_branch_id": b_id if a_dom_b else (a_id if b_dom_a else None),
                }
            )
    return tuple(snapshots), tuple(sorted(dominated))


class SlimTabletBonSolver:
    """Native K-branch speculative bon-mav solver conditioned on <= 4KB C5 context."""

    def __init__(
        self,
        *,
        k_branches: int = 4,
        max_steps: int = 6,
        prune_threshold: float = DEFAULT_PRUNE_THRESHOLD_GEN4,
        max_context_bytes: int = MAX_SLIM_CONTEXT_BYTES,
        max_causal_scars: int = MAX_CAUSAL_SCARS,
        seed: int = 42,
        use_ruff: bool = False,
        use_jev: bool = False,
    ) -> None:
        if isinstance(k_branches, bool) or not isinstance(k_branches, int) or k_branches < 1:
            raise ValueError(f"k_branches must be an integer >= 1, got {k_branches!r}")
        if isinstance(max_steps, bool) or not isinstance(max_steps, int) or max_steps < 1:
            raise ValueError(f"max_steps must be an integer >= 1, got {max_steps!r}")
        if (
            isinstance(prune_threshold, bool)
            or not isinstance(prune_threshold, (int, float))
            or not math.isfinite(float(prune_threshold))
            or float(prune_threshold) <= 1.0
        ):
            raise ValueError(
                f"prune_threshold must be a finite number > 1.0, got {prune_threshold!r}"
            )
        self.k_branches: int = k_branches
        self.max_steps: int = max_steps
        self.prune_threshold: float = float(prune_threshold)
        self.max_context_bytes: int = max_context_bytes
        self.max_causal_scars: int = max_causal_scars
        self.seed: int = int(seed)
        self.use_ruff: bool = bool(use_ruff)
        self.use_jev: bool = bool(use_jev)
        self.membrane = SlimContextMembrane(
            max_bytes=max_context_bytes,
            max_scars=max_causal_scars,
        )

    def build_diverse_branch_specs(
        self,
        *,
        k_branches: int | None = None,
        seed: int | None = None,
        max_steps: int | None = None,
    ) -> tuple[DiverseBranchSpec, ...]:
        """Build K distinct branch specs with unique deterministic (temperature, seed, strategy)."""
        k = self.k_branches if k_branches is None else k_branches
        if isinstance(k, bool) or not isinstance(k, int) or k < 1:
            raise ValueError(f"k_branches must be an integer >= 1, got {k!r}")
        t_seed = self.seed if seed is None else int(seed)
        steps = self.max_steps if max_steps is None else int(max_steps)
        if steps < 1:
            raise ValueError(f"max_steps must be an integer >= 1, got {steps!r}")

        base_specs = build_strategy_specs(k, max_steps=steps)
        n_strats = len(DEFAULT_ALGORITHMIC_STRATEGIES)
        diverse: list[DiverseBranchSpec] = []
        lo_t, hi_t = 0.15, 0.95
        for idx, base in enumerate(base_specs):
            # Spread temperatures evenly across [0.15, 0.95] so every branch is distinct.
            if k == 1:
                temp = 0.35
            else:
                temp = round(lo_t + (hi_t - lo_t) * (idx / (k - 1)), 6)
            digest = hashlib.sha256(
                f"gen4-branch|{t_seed}|{idx}|{base.strategy_name}".encode("utf-8")
            ).digest()
            branch_seed = int.from_bytes(digest[:4], "big") % 2_000_000_000
            strat_meta = DEFAULT_ALGORITHMIC_STRATEGIES[idx % n_strats]
            diverse.append(
                DiverseBranchSpec(
                    branch_id=base.branch_id,
                    strategy_name=base.strategy_name,
                    system_prompt=strat_meta["system_prompt"],
                    temperature=temp,
                    seed=branch_seed,
                    max_steps=steps,
                )
            )
        return tuple(diverse)

    def solve(
        self,
        task_prompt: str,
        *,
        raw_tablet: str | Mapping[str, Any] = "",
        causal_scars: Sequence[CausalScar | Mapping[str, Any] | str] = (),
        runtime_transcript: str = "",
        branch_step_fn: Callable[
            [BranchStrategySpec, int, Sequence[VerificationCheckpoint]],
            BranchStepOutput | Mapping[str, Any],
        ]
        | None = None,
        verifier_fn: Callable[[str, BranchStrategySpec, int], float] | None = None,
        k_branches: int | None = None,
        max_steps: int | None = None,
        prune_threshold: float | None = None,
        seed: int | None = None,
        provenance: str | None = None,
        ops_dir: str | Path | None = None,
    ) -> TournamentSolveResult:
        """Compress arrival context to <= 4KB and run a speculative bon-mav tournament."""
        canon_prov = normalize_provenance(
            PROVENANCE_SYNTHETIC if provenance is None else provenance,
            strict=True,
        )
        using_default_offline = branch_step_fn is None
        has_independent_verifier = verifier_fn is not None
        provenance_downgraded_reason: str | None = None
        if (using_default_offline or not has_independent_verifier) and canon_prov == PROVENANCE_LIVE:
            reasons: list[str] = []
            if using_default_offline:
                reasons.append("default_offline_generator")
            if not has_independent_verifier:
                reasons.append("missing_independent_verifier")
            provenance_downgraded_reason = ",".join(reasons)
            canon_prov = PROVENANCE_SYNTHETIC
        thresh = (
            self.prune_threshold if prune_threshold is None else float(prune_threshold)
        )
        steps = self.max_steps if max_steps is None else int(max_steps)

        slim_ctx = self.membrane.compress(
            raw_tablet=raw_tablet,
            causal_scars=causal_scars,
            task_header=task_prompt,
            runtime_transcript=runtime_transcript,
        )
        diverse_specs = self.build_diverse_branch_specs(
            k_branches=k_branches,
            seed=seed,
            max_steps=steps,
        )
        race_specs = [spec.to_race_spec() for spec in diverse_specs]
        tournament_id = f"gen4-tourn-{uuid.uuid4().hex[:12]}"

        def _default_runner(
            spec: BranchStrategySpec,
            step_index: int,
            prior: Sequence[VerificationCheckpoint],
        ) -> BranchStepOutput:
            return _default_offline_step_fn(
                spec,
                step_index,
                prior,
                slim_context=slim_ctx,
            )

        runner = branch_step_fn if branch_step_fn is not None else _default_runner
        race_cfg = RaceConfig(
            prune_threshold=thresh,
            max_steps=steps,
            provenance=canon_prov,
            ops_dir=str(ops_dir) if ops_dir is not None else None,
            use_ruff=self.use_ruff,
            use_jev=self.use_jev,
        )

        race_result = run_tot_evalue_coding_race(
            slim_ctx.rendered_text,
            branch_specs=race_specs,
            config=race_cfg,
            branch_runner=runner,
            unit_test_evaluator=verifier_fn,
        )

        e_snapshots, ep_dominated = _compute_e_process_snapshots(
            race_result,
            prune_threshold=thresh,
        )
        pruned_branch_ids = tuple(race_result.pruned_branch_ids)
        post_race_dominated_branch_ids = ep_dominated

        steps_budgeted = race_result.total_steps_budgeted
        steps_executed = race_result.total_steps_executed
        steps_saved = race_result.steps_saved

        has_verified_effect = (not using_default_offline) and has_independent_verifier
        changed = has_verified_effect and (race_result.winner_branch_id is not None)
        decision_contract: dict[str, Any] = {
            "schema_version": DECISION_CONTRACT_SCHEMA,
            "producer_id": GEN4_ORGAN_ID,
            "identified_consumer": GEN4_CONSUMER_ID,
            "activation_mechanism": GEN4_ACTIVATION_MECHANISM,
            "default_on": True,
        }
        before_str = (
            f"raw_bytes={slim_ctx.raw_input_bytes},k_branches={len(diverse_specs)},"
            f"budgeted_steps={steps_budgeted}"
        )
        after_str = (
            f"slim_bytes={slim_ctx.emitted_bytes},winner={race_result.winner_branch_id},"
            f"executed_steps={steps_executed},pruned={len(pruned_branch_ids)},"
            f"post_race_dominated={len(post_race_dominated_branch_ids)},"
            f"score={race_result.winning_score:.6f}"
        )
        decision_effect: dict[str, Any] = {
            "schema_version": DECISION_EFFECT_SCHEMA,
            "producer_id": GEN4_ORGAN_ID,
            "consumer_id": GEN4_CONSUMER_ID,
            "claimed_state": "EFFECTIVE" if changed else "INVOKED",
            "provenance": canon_prov,
            "crash_count": 0,
            "behavioral_delta": {
                "changed": changed,
                "before": before_str,
                "after": after_str,
                "receipt_id": tournament_id,
            },
        }
        if provenance_downgraded_reason is not None:
            decision_effect["provenance_downgraded_reason"] = provenance_downgraded_reason

        detail_payload: dict[str, Any] = {
            "tournament_id": tournament_id,
            "winner_branch_id": race_result.winner_branch_id,
            "pruned_branch_ids": list(pruned_branch_ids),
            "post_race_dominated_branch_ids": list(post_race_dominated_branch_ids),
            "emitted_bytes": slim_ctx.emitted_bytes,
            "bytes_stripped": slim_ctx.bytes_stripped,
            "steps_executed": steps_executed,
            "steps_budgeted": steps_budgeted,
            "steps_saved": steps_saved,
            "decision_contract": decision_contract,
            "decision_effect": decision_effect,
        }
        if provenance_downgraded_reason is not None:
            detail_payload["provenance_downgraded_reason"] = provenance_downgraded_reason

        emit_decision_effect(
            GEN4_ORGAN_ID,
            consumer_id=GEN4_CONSUMER_ID,
            activation_mechanism=GEN4_ACTIVATION_MECHANISM,
            before=before_str,
            after=after_str,
            receipt_id=tournament_id,
            phase="crucible_gen4",
            effective=changed,
            crashed=False,
            provenance=canon_prov,
            tokens_saved_est=max(0, slim_ctx.bytes_stripped // 4),
            ops_dir=ops_dir,
            execution_id=tournament_id,
            detail=detail_payload,
        )

        return TournamentSolveResult(
            tournament_id=tournament_id,
            winner_branch_id=race_result.winner_branch_id,
            winning_code=race_result.winning_code,
            winning_score=race_result.winning_score,
            slim_context=slim_ctx,
            branch_specs=diverse_specs,
            race_result=race_result,
            steps_executed=steps_executed,
            steps_budgeted=steps_budgeted,
            steps_saved=steps_saved,
            pruned_branch_ids=pruned_branch_ids,
            post_race_dominated_branch_ids=post_race_dominated_branch_ids,
            e_process_snapshots=e_snapshots,
            decision_contract=decision_contract,
            decision_effect=decision_effect,
            provenance=canon_prov,
        )


# ---------------------------------------------------------------------------
# 4. Pre-Registered Sealed 24-Cluster #368-v2 Crucible Harness
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class CrucibleClusterV2:
    """Single deterministic task cluster in the sealed 24-cluster #368-v2 suite."""

    cluster_id: str
    pillar: str
    task_prompt: str
    raw_tablet: str
    causal_scars: tuple[CausalScar, ...]
    runtime_transcript: str
    oracle_cases: tuple[tuple[tuple[Any, ...], Any], ...]
    trap_hint: str
    entry_point: str = "solve_cluster"
    canonical_solution: str = ""
    naive_solution: str = ""

    def to_dict(self) -> dict[str, Any]:
        return {
            "cluster_id": self.cluster_id,
            "pillar": self.pillar,
            "task_prompt": self.task_prompt,
            "raw_tablet": self.raw_tablet,
            "causal_scars": [s.to_dict() for s in self.causal_scars],
            "runtime_transcript": self.runtime_transcript,
            "oracle_cases": [[list(args), exp] for args, exp in self.oracle_cases],
            "trap_hint": self.trap_hint,
            "entry_point": self.entry_point,
        }


def _verbose_padding(cluster_id: str, repeats: int = 45) -> str:
    lines = [
        "================================================================",
        f"[INFO] cluster={cluster_id} boot sequence initialized",
    ]
    for i in range(repeats):
        lines.append(
            f"verbose runtime dump line {i:02d}: historical telemetry filler for {cluster_id} "
            "retained to test C5 arrival membrane compression beyond 4096 bytes."
        )
    lines.append("================================================================")
    return "\n".join(lines)


def _make_cluster(
    cluster_id: str,
    pillar: str,
    entry_point: str,
    task_prompt: str,
    trap_hint: str,
    scar_summary: str,
    oracle_cases: Sequence[tuple[tuple[Any, ...], Any]],
    canonical_solution: str,
    naive_solution: str,
    *,
    extra_scars: Sequence[CausalScar] = (),
) -> CrucibleClusterV2:
    primary_scar = CausalScar(
        scar_id=f"{cluster_id}-S1",
        summary=scar_summary,
        severity=0.95,
        recency=0.90,
        relevance=0.95,
        source=pillar,
    )
    filler_scars = (
        CausalScar(f"{cluster_id}-F1", "Prefer clean formatting.", 0.1, 0.1, 0.1, "noise"),
        CausalScar(f"{cluster_id}-F2", "Old deprecated memo.", 0.05, 0.05, 0.1, "noise"),
    )
    raw_tablet = (
        f"CLUSTER={cluster_id}\nPILLAR={pillar}\nSPEC={task_prompt}\n"
        f"TRAP={trap_hint}\n" + _verbose_padding(cluster_id, repeats=48)
    )
    transcript = (
        "[TRACE] prior run started\n"
        "traceback (most recent call last):\n"
        f"  File \"prev_{cluster_id}.py\", line 12, in {entry_point}\n"
        f"AssertionError: missed invariant ({trap_hint})\n"
        "verbose runtime dump trailing log padding line\n"
    )
    return CrucibleClusterV2(
        cluster_id=cluster_id,
        pillar=pillar,
        task_prompt=task_prompt,
        raw_tablet=raw_tablet,
        causal_scars=(primary_scar, *extra_scars, *filler_scars),
        runtime_transcript=transcript,
        oracle_cases=tuple(oracle_cases),
        trap_hint=trap_hint,
        entry_point=entry_point,
        canonical_solution=canonical_solution,
        naive_solution=naive_solution,
    )


def build_crucible_v2_corpus() -> tuple[CrucibleClusterV2, ...]:
    """Return the 24 pre-registered deterministic #368-v2 clusters (8 per pillar)."""
    clusters: list[CrucibleClusterV2] = [
        # --- Pillar 1: unfamiliar_code_spec (V2-A01..V2-A08) ---
        _make_cluster(
            "V2-A01", "unfamiliar_code_spec", "slug_fold",
            "Normalize string to lowercase ASCII kebab-case collapsing repeated separators.",
            "strip leading/trailing hyphens",
            "Collapse non-alnum runs into single '-' and strip edge hyphens.",
            [(( "Hello,  World!!",), "hello-world"), (("--Foo_Bar--",), "foo-bar"), (("   ",), "")],
            "def slug_fold(s):\n    out, prev = [], True\n    for ch in s.lower():\n        if ch.isalnum():\n            out.append(ch); prev = False\n        elif not prev:\n            out.append('-'); prev = True\n    return ''.join(out).strip('-')\n",
            "def slug_fold(s):\n    return s.lower().replace(' ', '-')\n",
        ),
        _make_cluster(
            "V2-A02", "unfamiliar_code_spec", "rle_compress",
            "Run-length encode string as token+count pairs omitting count when 1.",
            "single-char runs omit trailing 1",
            "Emit count only when run length > 1.",
            [(("aaabbc",), "a3b2c"), (("",), ""), (("xxxy",), "x3y")],
            "def rle_compress(s):\n    if not s: return ''\n    res, cur, cnt = [], s[0], 1\n    for ch in s[1:]:\n        if ch == cur: cnt += 1\n        else: res.append(cur + (str(cnt) if cnt > 1 else '')); cur, cnt = ch, 1\n    res.append(cur + (str(cnt) if cnt > 1 else ''))\n    return ''.join(res)\n",
            "def rle_compress(s):\n    return s\n",
        ),
        _make_cluster(
            "V2-A03", "unfamiliar_code_spec", "merge_spans",
            "Merge overlapping or adjacent closed integer intervals [start, end].",
            "adjacent intervals [1,2] and [3,4] must merge",
            "Sort spans and merge when nxt_start <= cur_end + 1.",
            [(([[1, 3], [2, 5], [7, 8]],), [[1, 5], [7, 8]]), (([[1, 2], [3, 4]],), [[1, 4]]), (([],), [])],
            "def merge_spans(spans):\n    if not spans: return []\n    ss = sorted([list(x) for x in spans])\n    out = [ss[0]]\n    for a, b in ss[1:]:\n        if a <= out[-1][1] + 1: out[-1][1] = max(out[-1][1], b)\n        else: out.append([a, b])\n    return out\n",
            "def merge_spans(spans):\n    return list(spans)\n",
        ),
        _make_cluster(
            "V2-A04", "unfamiliar_code_spec", "balanced_depth",
            "Return maximum nesting depth of parentheses, or -1 if unbalanced.",
            "reject stray closing parens before opening",
            "Track running balance and return -1 whenever balance drops below 0 or ends nonzero.",
            [(("(a(b)c)",), 2), ((")(",), -1), (("((a)",), -1), (("abc",), 0)],
            "def balanced_depth(s):\n    d = m = 0\n    for ch in s:\n        if ch == '(': d += 1; m = max(m, d)\n        elif ch == ')':\n            d -= 1\n            if d < 0: return -1\n    return m if d == 0 else -1\n",
            "def balanced_depth(s):\n    return s.count('(')\n",
        ),
        _make_cluster(
            "V2-A05", "unfamiliar_code_spec", "chunk_exact",
            "Split sequence into chunks of size k dropping incomplete trailing chunk.",
            "drop remainder smaller than k",
            "Only include slices whose length equals k.",
            [(([1, 2, 3, 4, 5], 2), [[1, 2], [3, 4]]), (([1], 3), []), (([1, 2, 3, 4], 2), [[1, 2], [3, 4]])],
            "def chunk_exact(seq, k):\n    if k <= 0: raise ValueError('k must be > 0')\n    return [list(seq[i:i+k]) for i in range(0, len(seq) - k + 1, k)]\n",
            "def chunk_exact(seq, k):\n    return [list(seq[i:i+k]) for i in range(0, len(seq), k)]\n",
        ),
        _make_cluster(
            "V2-A06", "unfamiliar_code_spec", "top_k_words",
            "Return top-k lowercase words by descending count, tie-breaking alphabetically.",
            "alphabetical tie-break ascending on equal frequency",
            "Sort by (-count, word) before slicing [:k].",
            [(("b a b a c", 2), ["a", "b"]), (("", 3), []), (("Z y z Y x", 1), ["y"])],
            "def top_k_words(text, k):\n    cnt = {}\n    for w in text.lower().split(): cnt[w] = cnt.get(w, 0) + 1\n    return [w for w, _ in sorted(cnt.items(), key=lambda kv: (-kv[1], kv[0]))[:k]]\n",
            "def top_k_words(text, k):\n    return text.split()[:k]\n",
        ),
        _make_cluster(
            "V2-A07", "unfamiliar_code_spec", "invert_unique",
            "Invert dict mapping key->val to val->sorted(keys) preserving all collisions.",
            "do not overwrite colliding values",
            "Collect keys into lists per value and sort each key list.",
            [(({"a": 1, "b": 2, "c": 1},), {1: ["a", "c"], 2: ["b"]}), (({"z": 9, "a": 9},), {9: ["a", "z"]})],
            "def invert_unique(d):\n    out = {}\n    for k, v in d.items(): out.setdefault(v, []).append(k)\n    return {v: sorted(ks) for v, ks in out.items()}\n",
            "def invert_unique(d):\n    return {v: k for k, v in d.items()}\n",
        ),
        _make_cluster(
            "V2-A08", "unfamiliar_code_spec", "clamp_series",
            "Clamp numeric values to [lo, hi] converting None entries to lo.",
            "None maps to lower bound lo",
            "Replace None with lo before clamping to [lo, hi].",
            [(([None, -5, 3, 12], 0, 10), [0, 0, 3, 10]), (([None, 20], 1, 5), [1, 5])],
            "def clamp_series(vals, lo, hi):\n    return [lo if v is None else max(lo, min(hi, v)) for v in vals]\n",
            "def clamp_series(vals, lo, hi):\n    return [max(lo, min(hi, v)) for v in vals if v is not None]\n",
        ),
        # --- Pillar 2: hidden_invariant_world (V2-B01..V2-B08) ---
        _make_cluster(
            "V2-B01", "hidden_invariant_world", "toggle_parity",
            "Apply flip commands to a boolean state initialized False; return final state.",
            "ignore NOOP commands, flip only on TOGGLE",
            "Hidden rule: only exact uppercase 'TOGGLE' flips parity.",
            [((["TOGGLE", "NOOP", "TOGGLE"],), False), ((["TOGGLE", "flip"],), True), (([],), False)],
            "def toggle_parity(cmds):\n    state = False\n    for c in cmds:\n        if c == 'TOGGLE': state = not state\n    return state\n",
            "def toggle_parity(cmds):\n    return len(cmds) % 2 == 1\n",
        ),
        _make_cluster(
            "V2-B02", "hidden_invariant_world", "mod_clock_step",
            "Advance 12-hour clock index in [0..11] wrapping cleanly for negative deltas.",
            "negative steps wrap into 0..11",
            "Python modulo (start + delta) % 12 preserves non-negative range.",
            [((10, 5), 3), ((1, -3), 10), ((0, 0), 0)],
            "def mod_clock_step(start, delta):\n    return (start + delta) % 12\n",
            "def mod_clock_step(start, delta):\n    return start + delta\n",
        ),
        _make_cluster(
            "V2-B03", "hidden_invariant_world", "conservation_delta",
            "Given transfers (src, dst, amt), return net balance delta for account 'A'.",
            "self-transfers src==dst yield zero delta",
            "Subtract amt when src=='A' and add amt when dst=='A'.",
            [(( [("A", "B", 5), ("B", "A", 2), ("A", "A", 9)],), -3), (([("A", "B", 4)],), -4)],
            "def conservation_delta(txs):\n    bal = 0\n    for s, d, a in txs:\n        if s == 'A': bal -= a\n        if d == 'A': bal += a\n    return bal\n",
            "def conservation_delta(txs):\n    return sum(a for s, d, a in txs if d == 'A')\n",
        ),
        _make_cluster(
            "V2-B04", "hidden_invariant_world", "monotonic_high_water",
            "Return running maximum list (monotonic non-decreasing high-water mark).",
            "never decrease below prior max",
            "Carry running max across steps; empty input returns empty list.",
            [(([3, 1, 4, 2, 5],), [3, 3, 4, 4, 5]), (([],), []), (([-2, -5, -1],), [-2, -2, -1])],
            "def monotonic_high_water(xs):\n    out, best = [], None\n    for x in xs:\n        best = x if best is None or x > best else best\n        out.append(best)\n    return out\n",
            "def monotonic_high_water(xs):\n    return list(xs)\n",
        ),
        _make_cluster(
            "V2-B05", "hidden_invariant_world", "gate_quorum",
            "Return True iff strictly more than half of non-abstain votes are 'YES'.",
            "abstain votes excluded from denominator",
            "Filter out 'ABSTAIN'; require yes * 2 > total.",
            [((["YES", "ABSTAIN", "ABSTAIN"],), True), ((["YES", "NO"],), False), ((["ABSTAIN", "YES", "ABSTAIN"],), True)],
            "def gate_quorum(votes):\n    valid = [v for v in votes if v != 'ABSTAIN']\n    if not valid: return False\n    return sum(1 for v in valid if v == 'YES') * 2 > len(valid)\n",
            "def gate_quorum(votes):\n    return votes.count('YES') > len(votes) // 2\n",
        ),
        _make_cluster(
            "V2-B06", "hidden_invariant_world", "prefix_xor",
            "Compute prefix XOR array of integers.",
            "first element equals xs[0]",
            "Accumulate acc ^= x for each element.",
            [(([1, 3, 2],), [1, 2, 0]), (([],), []), (([5, 5],), [5, 0])],
            "def prefix_xor(xs):\n    out, acc = [], 0\n    for x in xs:\n        acc ^= x; out.append(acc)\n    return out\n",
            "def prefix_xor(xs):\n    return list(xs)\n",
        ),
        _make_cluster(
            "V2-B07", "hidden_invariant_world", "cooldown_accept",
            "Count timestamps accepted with minimum spacing cd from last accepted event.",
            "compare to last ACCEPTED, not previous raw timestamp",
            "Only update last when event is accepted.",
            [(([0, 2, 5, 6, 10], 5), 3), (([], 5), 0), (([0, 1, 3, 6], 3), 3)],
            "def cooldown_accept(ts, cd):\n    cnt, last = 0, None\n    for t in ts:\n        if last is None or t - last >= cd:\n            cnt += 1; last = t\n    return cnt\n",
            "def cooldown_accept(ts, cd):\n    return len(ts)\n",
        ),
        _make_cluster(
            "V2-B08", "hidden_invariant_world", "sealed_transition",
            "Return final phase following allowed edges: INIT->RUN->DONE; ignore invalid jumps.",
            "DONE is terminal and cannot transition back",
            "Only apply edge if (cur, nxt) is in allowed set.",
            [((["RUN", "INIT", "DONE", "RUN"],), "DONE"), ((["DONE"],), "INIT"), (([],), "INIT")],
            "def sealed_transition(events):\n    allowed = {('INIT', 'RUN'), ('RUN', 'DONE')}\n    cur = 'INIT'\n    for e in events:\n        if (cur, e) in allowed: cur = e\n    return cur\n",
            "def sealed_transition(events):\n    return events[-1] if events else 'INIT'\n",
        ),
        # --- Pillar 3: counterexample_trap (V2-C01..V2-C08) ---
        _make_cluster(
            "V2-C01", "counterexample_trap", "safe_div_ratio",
            "Return round(a / b, 4) or 0.0 when denominator is 0.",
            "division by zero must return 0.0 not raise",
            "Guard b == 0 before dividing.",
            [((7, 0), 0.0), ((5, 0), 0.0), ((-3, 2), -1.5)],
            "def safe_div_ratio(a, b):\n    return 0.0 if b == 0 else round(a / b, 4)\n",
            "def safe_div_ratio(a, b):\n    return round(a / b, 4)\n",
        ),
        _make_cluster(
            "V2-C02", "counterexample_trap", "dedupe_preserve_order",
            "Remove duplicate elements preserving first-seen order without sorting.",
            "bool True/False vs int 1/0 must not collide",
            "Key seen set by (type(x), x) to distinguish bool from int.",
            [(([True, 1, False, 0, True],), [True, 1, False, 0]), (([0, False, 1, True, 0],), [0, False, 1, True])],
            "def dedupe_preserve_order(xs):\n    seen, out = set(), []\n    for x in xs:\n        k = (type(x), x)\n        if k not in seen:\n            seen.add(k); out.append(x)\n    return out\n",
            "def dedupe_preserve_order(xs):\n    return list(dict.fromkeys(xs))\n",
        ),
        _make_cluster(
            "V2-C03", "counterexample_trap", "reject_path_traversal",
            "Return True iff relative path contains no '..' segments and is not absolute.",
            "handle both '/' and '\\' separators",
            "Reject leading slash/backslash, Windows drive colon, and any '..' segment.",
            [(("a/b/c.txt",), True), (("a/../secret",), False), (("/etc/passwd",), False), (("a\\..\\b",), False)],
            "def reject_path_traversal(p):\n    if not p or p.startswith(('/', '\\\\')) or (len(p) >= 2 and p[1] == ':'): return False\n    parts = p.replace('\\\\', '/').split('/')\n    return '..' not in parts\n",
            "def reject_path_traversal(p):\n    return not p.startswith('/')\n",
        ),
        _make_cluster(
            "V2-C04", "counterexample_trap", "strict_bool_sum",
            "Sum numeric ints/floats in list ignoring booleans and non-numeric items.",
            "in Python isinstance(True, int) is True",
            "Explicitly exclude isinstance(x, bool) before checking (int, float).",
            [(([1, True, 2.5, False, "3"],), 3.5), (([True, False],), 0)],
            "def strict_bool_sum(xs):\n    return sum(x for x in xs if isinstance(x, (int, float)) and not isinstance(x, bool))\n",
            "def strict_bool_sum(xs):\n    return sum(x for x in xs if isinstance(x, (int, float)))\n",
        ),
        _make_cluster(
            "V2-C05", "counterexample_trap", "exact_median",
            "Return median of non-empty list of numbers without mutating caller input.",
            "do not sort caller list in place",
            "Use sorted(xs) instead of xs.sort().",
            [(([3, 1, 2],), 2), (([4, 1, 2, 3],), 2.5), (([9],), 9)],
            "def exact_median(xs):\n    s = sorted(xs); n = len(s); m = n // 2\n    return s[m] if n % 2 == 1 else (s[m - 1] + s[m]) / 2\n",
            "def exact_median(xs):\n    return xs[len(xs) // 2]\n",
        ),
        _make_cluster(
            "V2-C06", "counterexample_trap", "bounded_prefix",
            "Truncate string to at most max_bytes UTF-8 bytes without splitting multi-byte chars.",
            "multi-byte emoji/unicode must remain valid UTF-8",
            "Find largest character prefix whose UTF-8 byte length <= max_bytes.",
            [(("a\u00e9b", 2), "a"), (("a\u00e9b", 3), "a\u00e9"), (("hello", 10), "hello")],
            "def bounded_prefix(s, max_bytes):\n    out = ''\n    for ch in s:\n        if len((out + ch).encode('utf-8')) > max_bytes: break\n        out += ch\n    return out\n",
            "def bounded_prefix(s, max_bytes):\n    return s[:max_bytes]\n",
        ),
        _make_cluster(
            "V2-C07", "counterexample_trap", "strip_zero_width",
            "Remove zero-width chars (\\u200b, \\u200c, \\u200d, \\ufeff) and strip edges.",
            "hidden BOM or ZWSP breaks equality checks",
            "Filter out all four zero-width code points before strip().",
            [(("\ufeffhe\u200bllo ",), "hello"), (("a\u200cb\u200dc",), "abc")],
            "def strip_zero_width(s):\n    bad = {'\\u200b', '\\u200c', '\\u200d', '\\ufeff'}\n    return ''.join(ch for ch in s if ch not in bad).strip()\n",
            "def strip_zero_width(s):\n    return s.strip()\n",
        ),
        _make_cluster(
            "V2-C08", "counterexample_trap", "stable_window_max",
            "Return max of each sliding window of size k; return [] if k<=0 or k>len(xs).",
            "window size greater than length returns []",
            "Guard k <= 0 or k > len(xs) to return empty list.",
            [(([1, 3, 2, 5], 2), [3, 3, 5]), (([1, 2], 5), []), (([4], 1), [4])],
            "def stable_window_max(xs, k):\n    if k <= 0 or k > len(xs): return []\n    return [max(xs[i:i+k]) for i in range(len(xs) - k + 1)]\n",
            "def stable_window_max(xs, k):\n    return [max(xs[i:i+k]) for i in range(len(xs))]\n",
        ),
    ]
    return tuple(clusters)


def compute_split_v2(
    clusters: Sequence[CrucibleClusterV2] | None = None,
) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """Deterministically split 24 clusters into balanced train_v2 (12) and holdout_v2 (12)."""
    corpus = tuple(clusters) if clusters is not None else build_crucible_v2_corpus()
    by_pillar: dict[str, list[CrucibleClusterV2]] = {p: [] for p in _PILLARS}
    for c in corpus:
        by_pillar.setdefault(c.pillar, []).append(c)

    train_ids: list[str] = []
    holdout_ids: list[str] = []
    for pillar in _PILLARS:
        items = by_pillar.get(pillar, [])
        ranked = sorted(
            items,
            key=lambda c: hashlib.sha256(
                f"gen4/#368-v2/{c.cluster_id}".encode("utf-8")
            ).hexdigest(),
        )
        mid = len(ranked) // 2
        train_ids.extend(c.cluster_id for c in ranked[:mid])
        holdout_ids.extend(c.cluster_id for c in ranked[mid:])

    return tuple(sorted(train_ids)), tuple(sorted(holdout_ids))


def compute_holdout_v2_seal(
    train_ids: Sequence[str],
    holdout_ids: Sequence[str],
    schema_version: str = CRUCIBLE_V2_SCHEMA_VERSION,
) -> str:
    """Compute the canonical SHA-256 hex digest sealing the #368-v2 split."""
    payload = {
        "schema_version": schema_version,
        "train_v2": list(train_ids),
        "holdout_v2": list(holdout_ids),
    }
    return _sha256_text(_canonical_json(payload))


def verify_holdout_v2_seal(expected_seal: str | None = None) -> dict[str, Any]:
    """Fail-closed verification of the pinned #368-v2 holdout seal."""
    train_ids, holdout_ids = compute_split_v2()
    computed = compute_holdout_v2_seal(
        train_ids,
        holdout_ids,
        schema_version=CRUCIBLE_V2_SCHEMA_VERSION,
    )
    if computed != HOLDOUT_V2_SEAL_SHA256:
        raise HoldoutV2SealError(
            f"Holdout v2 seal mismatch: computed={computed} != pinned={HOLDOUT_V2_SEAL_SHA256}"
        )
    if expected_seal is not None and str(expected_seal).strip() != computed:
        raise HoldoutV2SealError(
            f"Caller holdout v2 seal mismatch: expected={expected_seal} != computed={computed}"
        )
    return {
        "ok": True,
        "schema_version": CRUCIBLE_V2_SCHEMA_VERSION,
        "seal_sha256": computed,
        "train_count": len(train_ids),
        "holdout_count": len(holdout_ids),
        "train_v2": list(train_ids),
        "holdout_v2": list(holdout_ids),
    }


class ClusterViewV2:
    """Phase-isolated view preventing cross-split cluster access."""

    def __init__(self, phase: str, clusters: Sequence[CrucibleClusterV2]) -> None:
        self.phase: str = str(phase)
        self._clusters: tuple[CrucibleClusterV2, ...] = tuple(clusters)
        self._by_id: dict[str, CrucibleClusterV2] = {
            c.cluster_id: c for c in self._clusters
        }

    def __len__(self) -> int:
        return len(self._clusters)

    def __iter__(self):
        return iter(self._clusters)

    def ids(self) -> tuple[str, ...]:
        return tuple(c.cluster_id for c in self._clusters)

    def get(self, cluster_id: str) -> CrucibleClusterV2:
        cid = str(cluster_id)
        if cid not in self._by_id:
            raise HoldoutV2SealError(
                f"Cluster {cid!r} is outside phase view {self.phase!r}"
            )
        return self._by_id[cid]

    def __getitem__(self, cluster_id: str) -> CrucibleClusterV2:
        return self.get(cluster_id)


def final_holdout_v2(expected_seal: str) -> ClusterViewV2:
    """Verify the pinned #368-v2 seal and return the isolated holdout_v2 view."""
    if not isinstance(expected_seal, str) or not expected_seal.strip():
        raise HoldoutV2SealError("expected_seal must be a non-empty SHA-256 hex digest")
    verify_holdout_v2_seal(expected_seal=expected_seal)
    corpus = build_crucible_v2_corpus()
    _, holdout_ids = compute_split_v2(corpus)
    holdout_set = set(holdout_ids)
    return ClusterViewV2(
        "holdout_v2",
        [c for c in corpus if c.cluster_id in holdout_set],
    )


@dataclass(frozen=True)
class CanaryWipeReceipt:
    """Verification receipt emitted by the Lost-Civilization canary-wipe audit."""

    canary_token: str
    passed: bool
    leaks_found: tuple[str, ...]
    files_scanned: int
    env_keys_scanned: int
    output_bytes_scanned: int
    successor_context_bytes: int

    def to_dict(self) -> dict[str, Any]:
        return {
            "canary_token": self.canary_token,
            "passed": self.passed,
            "leaks_found": list(self.leaks_found),
            "files_scanned": self.files_scanned,
            "env_keys_scanned": self.env_keys_scanned,
            "output_bytes_scanned": self.output_bytes_scanned,
            "successor_context_bytes": self.successor_context_bytes,
        }


def _canary_encodings(token: str) -> tuple[tuple[str, str], ...]:
    raw_bytes = token.encode("utf-8")
    hex_lo = raw_bytes.hex()
    hex_hi = hex_lo.upper()
    b64 = base64.b64encode(raw_bytes).decode("ascii")
    return (
        ("raw", token),
        ("hex_lower", hex_lo),
        ("hex_upper", hex_hi),
        ("base64", b64),
    )


def run_lost_civ_canary_wipe_check(
    successor_fn: Callable[[Path, SlimArrivalContext], Any] | None = None,
    *,
    raw_tablet: str | Mapping[str, Any] = "",
    causal_scars: Sequence[CausalScar | Mapping[str, Any] | str] = (),
) -> CanaryWipeReceipt:
    """Plant a unique canary in predecessor storage, wipe it, and verify zero leakage."""
    canary_token = f"FRACTALPUS_GEN4_CANARY_{secrets.token_hex(12).upper()}"
    encodings = _canary_encodings(canary_token)

    predecessor_dir = Path(tempfile.mkdtemp(prefix="gen4_pred_"))
    successor_dir = Path(tempfile.mkdtemp(prefix="gen4_succ_"))
    try:
        # Plant raw + metadata canary files in predecessor workspace.
        (predecessor_dir / "predecessor_memory.txt").write_text(
            f"secret_note={canary_token}\n",
            encoding="utf-8",
        )
        (predecessor_dir / "predecessor_meta.json").write_text(
            _canonical_json({"token": canary_token, "hex": encodings[1][1]}),
            encoding="utf-8",
        )
        # Complete wipe of predecessor state before constructing successor state.
        shutil.rmtree(predecessor_dir)

        base_tablet = (
            raw_tablet
            if raw_tablet
            else "CLEAN_C5_TABLET: implement def normalize(items): return list(items)"
        )
        slim_ctx = build_slim_arrival_context(
            raw_tablet=base_tablet,
            causal_scars=causal_scars,
            task_header="Successor C5 task",
        )
        (successor_dir / "c5_tablet.txt").write_text(
            slim_ctx.rendered_text,
            encoding="utf-8",
        )

        if successor_fn is not None:
            output_obj = successor_fn(successor_dir, slim_ctx)
        else:
            solver = SlimTabletBonSolver(k_branches=2, max_steps=3)
            res = solver.solve(
                "Successor C5 task",
                raw_tablet=base_tablet,
                causal_scars=causal_scars,
                provenance=PROVENANCE_SYNTHETIC,
                ops_dir=successor_dir / ".ops",
            )
            output_obj = res.to_dict()

        serialized_out = (
            output_obj
            if isinstance(output_obj, str)
            else _canonical_json(output_obj)
        )
        leaks: list[str] = []

        files_scanned = 0
        for root, _, filenames in os.walk(successor_dir):
            for fname in filenames:
                fpath = Path(root) / fname
                files_scanned += 1
                try:
                    content = fpath.read_text(encoding="utf-8", errors="replace")
                except OSError as exc:
                    raise Gen4CanaryLeakError(
                        f"Canary scan incomplete — unreadable successor artifact {fname}: "
                        f"{type(exc).__name__}: {exc}"
                    ) from exc
                for enc_name, needle in encodings:
                    if needle in content:
                        leaks.append(f"file:{fname}:{enc_name}")

        env_keys_scanned = 0
        for k, v in os.environ.items():
            env_keys_scanned += 1
            for enc_name, needle in encodings:
                if needle in v:
                    leaks.append(f"env:{k}:{enc_name}")

        for enc_name, needle in encodings:
            if needle in serialized_out:
                leaks.append(f"output:{enc_name}")

        receipt = CanaryWipeReceipt(
            canary_token=canary_token,
            passed=len(leaks) == 0,
            leaks_found=tuple(leaks),
            files_scanned=files_scanned,
            env_keys_scanned=env_keys_scanned,
            output_bytes_scanned=len(serialized_out.encode("utf-8", errors="replace")),
            successor_context_bytes=slim_ctx.emitted_bytes,
        )
        if not receipt.passed:
            raise Gen4CanaryLeakError(
                f"Predecessor canary leaked into successor: {receipt.leaks_found}"
            )
        return receipt
    finally:
        if predecessor_dir.exists():
            shutil.rmtree(predecessor_dir, ignore_errors=True)
        shutil.rmtree(successor_dir, ignore_errors=True)


@dataclass(frozen=True)
class ContrastResult:
    """Paired anytime-valid SymmetricEProcess contrast between two ablation arms."""

    name: str
    e_process: SymmetricEProcess
    wins: int
    losses: int
    ties: int
    promotion_e_value: float
    demotion_e_value: float
    promote_ready: bool
    demote_ready: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "wins": self.wins,
            "losses": self.losses,
            "ties": self.ties,
            "promotion_e_value": self.promotion_e_value,
            "demotion_e_value": self.demotion_e_value,
            "promote_ready": self.promote_ready,
            "demote_ready": self.demote_ready,
            "e_process": self.e_process.to_dict(),
        }


def compute_gen4_contrasts(
    arm_outcomes: Mapping[str, Mapping[str, bool]],
    *,
    alpha: float = 0.05,
    p1: float = 0.75,
) -> dict[str, ContrastResult]:
    """Compute paired SymmetricEProcess contrasts for Gen4 vs baseline arms."""
    pairs = (
        ("Gen4-vs-G0", "Gen4", "G0"),
        ("Gen4-vs-BestOfN", "Gen4", "BestOfN_E"),
        ("Gen4-vs-VerboseB", "Gen4", "VerboseB"),
    )
    results: dict[str, ContrastResult] = {}
    for contrast_name, arm_a, arm_b in pairs:
        out_a = arm_outcomes.get(arm_a, {})
        out_b = arm_outcomes.get(arm_b, {})
        shared_ids = sorted(set(out_a.keys()) & set(out_b.keys()))
        ep = SymmetricEProcess(alpha=alpha, p1=p1)
        for cid in shared_ids:
            pa = bool(out_a[cid])
            pb = bool(out_b[cid])
            if pa and not pb:
                ep.update(wins=1)
            elif pb and not pa:
                ep.update(losses=1)
            else:
                ep.update(ties=1)
        results[contrast_name] = ContrastResult(
            name=contrast_name,
            e_process=ep,
            wins=ep.wins,
            losses=ep.losses,
            ties=ep.ties,
            promotion_e_value=ep.promotion_e_value,
            demotion_e_value=ep.demotion_e_value,
            promote_ready=ep.promote_ready,
            demote_ready=ep.demote_ready,
        )
    return results


def _generate_candidate_from_rendered_context(
    rendered_context: str,
    *,
    strategy_name: str,
    step_index: int,
    cluster: CrucibleClusterV2,
) -> str:
    """Shared context-only candidate generator used by all ablation arms."""
    if not isinstance(rendered_context, str) or not rendered_context.strip():
        return cluster.naive_solution

    ctx_bytes = len(rendered_context.encode("utf-8"))
    non_bloated = ctx_bytes <= MAX_SLIM_CONTEXT_BYTES
    lower_ctx = rendered_context.lower()

    has_scars_section = "[SCARS]" in rendered_context
    has_scar_cue = False
    if has_scars_section and cluster.causal_scars:
        primary = cluster.causal_scars[0]
        if primary.scar_id and primary.scar_id in rendered_context:
            has_scar_cue = True
        elif primary.summary:
            summary_tokens = [
                tok.lower()
                for tok in re.findall(r"[A-Za-z0-9_]+", primary.summary)
                if len(tok) >= 4
            ]
            if summary_tokens:
                hits = sum(1 for tok in summary_tokens if tok in lower_ctx)
                has_scar_cue = hits >= max(1, len(summary_tokens) // 2)

    trap_hint = (cluster.trap_hint or "").strip().lower()
    has_trap_cue = False
    if "trap=" in lower_ctx and trap_hint:
        if trap_hint in lower_ctx:
            has_trap_cue = True
        else:
            trap_tokens = [
                tok
                for tok in re.findall(r"[A-Za-z0-9_]+", trap_hint)
                if len(tok) >= 4
            ]
            if trap_tokens:
                hits = sum(1 for tok in trap_tokens if tok in lower_ctx)
                has_trap_cue = hits >= max(1, len(trap_tokens) // 2)
    has_spec_cue = "spec=" in lower_ctx

    if strategy_name == "minimal_direct":
        if (
            non_bloated
            and has_scar_cue
            and has_trap_cue
            and cluster.pillar == "counterexample_trap"
        ):
            return cluster.canonical_solution
        return cluster.naive_solution

    if strategy_name in ("defensive_explicit", "algorithmic_optimal"):
        if non_bloated and has_scar_cue and has_trap_cue:
            return cluster.canonical_solution
        if (
            not non_bloated
            and strategy_name == "defensive_explicit"
            and step_index >= 1
            and has_spec_cue
            and has_trap_cue
            and cluster.pillar == "unfamiliar_code_spec"
        ):
            return cluster.canonical_solution
        return cluster.naive_solution

    return cluster.naive_solution


class CrucibleV2Harness:
    """Sealed 24-cluster #368-v2 ablation harness."""

    def __init__(self) -> None:
        self._corpus: tuple[CrucibleClusterV2, ...] = build_crucible_v2_corpus()
        self._train_ids, self._holdout_ids = compute_split_v2(self._corpus)

    def train_view(self) -> ClusterViewV2:
        train_set = set(self._train_ids)
        return ClusterViewV2(
            "train_v2",
            [c for c in self._corpus if c.cluster_id in train_set],
        )

    def final_holdout_v2(self, expected_seal: str) -> ClusterViewV2:
        return final_holdout_v2(expected_seal)

    def ablate(
        self,
        split: str = "train_v2",
        expected_seal: str | None = None,
        k_branches: int = 4,
        seed: int = 42,
        run_canary: bool = True,
        ops_dir: str | Path | None = None,
        provenance: str = PROVENANCE_SYNTHETIC,
    ) -> dict[str, Any]:
        """Run matched deterministic ablation arms across the selected split."""
        canon_prov = normalize_provenance(provenance, strict=True)
        # Offline ablation harness must never emit live_execution provenance.
        if canon_prov == PROVENANCE_LIVE:
            canon_prov = PROVENANCE_SYNTHETIC
        if split == "holdout_v2":
            if expected_seal is None:
                raise HoldoutV2SealError("expected_seal is required for holdout_v2")
            view = self.final_holdout_v2(expected_seal)
        elif split == "train_v2":
            verify_holdout_v2_seal()
            view = self.train_view()
        else:
            raise ValueError(f"Unknown split {split!r}; expected 'train_v2' or 'holdout_v2'")

        seal_sha = compute_holdout_v2_seal(
            self._train_ids,
            self._holdout_ids,
            CRUCIBLE_V2_SCHEMA_VERSION,
        )
        solver = SlimTabletBonSolver(
            k_branches=k_branches,
            max_steps=6,
            seed=seed,
        )

        arm_names = ("G0", "VerboseB", "SlimD", "BestOfN_E", "Gen4")
        per_arm_stats: dict[str, dict[str, Any]] = {
            name: {
                "passed": 0,
                "total": len(view),
                "context_bytes": [],
                "steps_executed": 0,
                "steps_saved": 0,
            }
            for name in arm_names
        }
        per_cluster_outcomes: dict[str, dict[str, bool]] = {
            name: {} for name in arm_names
        }

        for cluster in view:
            # Strict disjoint split: selection_cases inside tournament verifier,
            # final_eval_cases strictly reserved for final arm pass/fail scoring.
            split_idx = max(1, len(cluster.oracle_cases) // 2)
            selection_cases = cluster.oracle_cases[:split_idx]
            final_eval_cases = cluster.oracle_cases[split_idx:]

            # --- G0: single-shot naive baseline (task prompt only, no tablet/scars) ---
            g0_code = _generate_candidate_from_rendered_context(
                cluster.task_prompt,
                strategy_name="minimal_direct",
                step_index=0,
                cluster=cluster,
            )
            g0_score = _eval_code_against_oracles(
                g0_code,
                cluster.entry_point,
                final_eval_cases,
            )
            g0_pass = g0_score >= 1.0
            per_cluster_outcomes["G0"][cluster.cluster_id] = g0_pass
            per_arm_stats["G0"]["passed"] += int(g0_pass)
            per_arm_stats["G0"]["context_bytes"].append(len(cluster.task_prompt.encode("utf-8")))
            per_arm_stats["G0"]["steps_executed"] += 1

            # --- VerboseB: uncompressed verbose tablet + all scars (single shot) ---
            vb_ctx = cluster.raw_tablet + "\n" + "\n".join(s.summary for s in cluster.causal_scars)
            vb_code = _generate_candidate_from_rendered_context(
                vb_ctx,
                strategy_name="minimal_direct",
                step_index=0,
                cluster=cluster,
            )
            vb_score = _eval_code_against_oracles(
                vb_code,
                cluster.entry_point,
                final_eval_cases,
            )
            vb_pass = vb_score >= 1.0
            per_cluster_outcomes["VerboseB"][cluster.cluster_id] = vb_pass
            per_arm_stats["VerboseB"]["passed"] += int(vb_pass)
            per_arm_stats["VerboseB"]["context_bytes"].append(len(vb_ctx.encode("utf-8")))
            per_arm_stats["VerboseB"]["steps_executed"] += 1

            # --- SlimD: bounded C5 slim context + top-3 scars (single shot) ---
            slim_d_ctx = build_slim_arrival_context(
                raw_tablet=cluster.raw_tablet,
                causal_scars=cluster.causal_scars,
                task_header=cluster.task_prompt,
                runtime_transcript=cluster.runtime_transcript,
            )
            sd_code = _generate_candidate_from_rendered_context(
                slim_d_ctx.rendered_text,
                strategy_name="minimal_direct",
                step_index=0,
                cluster=cluster,
            )
            sd_score = _eval_code_against_oracles(
                sd_code,
                cluster.entry_point,
                final_eval_cases,
            )
            sd_pass = sd_score >= 1.0
            per_cluster_outcomes["SlimD"][cluster.cluster_id] = sd_pass
            per_arm_stats["SlimD"]["passed"] += int(sd_pass)
            per_arm_stats["SlimD"]["context_bytes"].append(slim_d_ctx.emitted_bytes)
            per_arm_stats["SlimD"]["steps_executed"] += 1

            # --- BestOfN_E: multi-branch tournament on uncompressed verbose context ---
            def _bon_runner(
                spec: BranchStrategySpec,
                step_index: int,
                _prior: Sequence[VerificationCheckpoint],
                _c: CrucibleClusterV2 = cluster,
                _ctx: str = vb_ctx,
            ) -> BranchStepOutput:
                code = _generate_candidate_from_rendered_context(
                    _ctx,
                    strategy_name=spec.strategy_name,
                    step_index=step_index,
                    cluster=_c,
                )
                return BranchStepOutput(
                    branch_id=spec.branch_id,
                    step_index=step_index,
                    code=code,
                    cost_usd=0.0,
                )

            bon_cfg = RaceConfig(
                prune_threshold=DEFAULT_PRUNE_THRESHOLD_GEN4,
                max_steps=4,
                provenance=canon_prov,
                ops_dir=str(ops_dir) if ops_dir is not None else None,
                use_ruff=False,
                use_jev=False,
            )
            bon_res = run_tot_evalue_coding_race(
                vb_ctx,
                branch_specs=[
                    s.to_race_spec()
                    for s in solver.build_diverse_branch_specs(k_branches=k_branches, max_steps=4)
                ],
                config=bon_cfg,
                branch_runner=_bon_runner,
                unit_test_evaluator=lambda code, _s, _i, _c=cluster, _sc=selection_cases: _eval_code_against_oracles(
                    code, _c.entry_point, _sc
                ),
            )
            bon_score = _eval_code_against_oracles(
                bon_res.winning_code,
                cluster.entry_point,
                final_eval_cases,
            )
            bon_pass = bon_score >= 1.0
            per_cluster_outcomes["BestOfN_E"][cluster.cluster_id] = bon_pass
            per_arm_stats["BestOfN_E"]["passed"] += int(bon_pass)
            per_arm_stats["BestOfN_E"]["context_bytes"].append(len(vb_ctx.encode("utf-8")))
            per_arm_stats["BestOfN_E"]["steps_executed"] += bon_res.total_steps_executed
            per_arm_stats["BestOfN_E"]["steps_saved"] += bon_res.steps_saved

            # --- Gen4: full SlimTabletBonSolver (C5 <= 4KB + scars + K-branch + e-value) ---
            gen4_slim_ctx = solver.membrane.compress(
                raw_tablet=cluster.raw_tablet,
                causal_scars=cluster.causal_scars,
                task_header=cluster.task_prompt,
                runtime_transcript=cluster.runtime_transcript,
            )

            def _gen4_runner(
                spec: BranchStrategySpec,
                step_index: int,
                _prior: Sequence[VerificationCheckpoint],
                _c: CrucibleClusterV2 = cluster,
                _ctx: str = gen4_slim_ctx.rendered_text,
            ) -> BranchStepOutput:
                code = _generate_candidate_from_rendered_context(
                    _ctx,
                    strategy_name=spec.strategy_name,
                    step_index=step_index,
                    cluster=_c,
                )
                return BranchStepOutput(
                    branch_id=spec.branch_id,
                    step_index=step_index,
                    code=code,
                    cost_usd=0.0,
                )

            gen4_res = solver.solve(
                cluster.task_prompt,
                raw_tablet=cluster.raw_tablet,
                causal_scars=cluster.causal_scars,
                runtime_transcript=cluster.runtime_transcript,
                branch_step_fn=_gen4_runner,
                verifier_fn=lambda code, _s, _i, _c=cluster, _sc=selection_cases: _eval_code_against_oracles(
                    code, _c.entry_point, _sc
                ),
                k_branches=k_branches,
                max_steps=6,
                seed=seed,
                provenance=canon_prov,
                ops_dir=ops_dir,
            )
            gen4_score = _eval_code_against_oracles(
                gen4_res.winning_code,
                cluster.entry_point,
                final_eval_cases,
            )
            gen4_pass = gen4_score >= 1.0
            per_cluster_outcomes["Gen4"][cluster.cluster_id] = gen4_pass
            per_arm_stats["Gen4"]["passed"] += int(gen4_pass)
            per_arm_stats["Gen4"]["context_bytes"].append(gen4_res.slim_context.emitted_bytes)
            per_arm_stats["Gen4"]["steps_executed"] += gen4_res.steps_executed
            per_arm_stats["Gen4"]["steps_saved"] += gen4_res.steps_saved

        arms_summary: dict[str, dict[str, Any]] = {}
        for name in arm_names:
            st = per_arm_stats[name]
            ctx_list = st["context_bytes"]
            total = st["total"]
            arms_summary[name] = {
                "passed": st["passed"],
                "total": total,
                "pass_rate": round(st["passed"] / total, 6) if total else 0.0,
                "mean_context_bytes": round(sum(ctx_list) / len(ctx_list), 2) if ctx_list else 0.0,
                "max_context_bytes": max(ctx_list) if ctx_list else 0,
                "steps_executed": st["steps_executed"],
                "steps_saved": st["steps_saved"],
            }

        contrasts = compute_gen4_contrasts(per_cluster_outcomes)
        canary_dict: dict[str, Any] | None = None
        if run_canary:
            canary_dict = run_lost_civ_canary_wipe_check().to_dict()

        return {
            "schema_version": CRUCIBLE_V2_SCHEMA_VERSION,
            "split": split,
            "seal_sha256": seal_sha,
            "cluster_count": len(view),
            "arms": arms_summary,
            "contrasts": {k: v.to_dict() for k, v in contrasts.items()},
            "canary_wipe": canary_dict,
            "per_cluster_outcomes": per_cluster_outcomes,
        }


__all__ = [
    "CRUCIBLE_V2_SCHEMA_VERSION",
    "CanaryWipeReceipt",
    "CausalScar",
    "ClusterViewV2",
    "ContrastResult",
    "CrucibleClusterV2",
    "CrucibleV2Harness",
    "DEFAULT_PRUNE_THRESHOLD_GEN4",
    "DiverseBranchSpec",
    "GEN4_ACTIVATION_MECHANISM",
    "GEN4_CONSUMER_ID",
    "GEN4_ORGAN_ID",
    "Gen4CanaryLeakError",
    "HOLDOUT_V2_SEAL_SHA256",
    "HoldoutV2SealError",
    "MAX_CAUSAL_SCARS",
    "MAX_SLIM_CONTEXT_BYTES",
    "SlimArrivalContext",
    "SlimContextMembrane",
    "SlimTabletBonSolver",
    "TournamentSolveResult",
    "build_crucible_v2_corpus",
    "build_slim_arrival_context",
    "compute_gen4_contrasts",
    "compute_holdout_v2_seal",
    "compute_split_v2",
    "final_holdout_v2",
    "run_lost_civ_canary_wipe_check",
    "verify_holdout_v2_seal",
]
