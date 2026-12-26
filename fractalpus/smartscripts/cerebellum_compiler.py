"""Procedural Cerebellum Auto-Compiler (v3.6.0).

Unifies multi-source execution traces (``GhostTraceV2``, ``cognitive_traces.jsonl``,
and direct ``ActionTrajectory`` objects) with outcome labels, enforces a fail-closed
Tier-B safety gate *before* redaction/compilation, factors recurring multi-step
motifs into SHA-256-sealed ``FactoredSubPlaybook`` modules (with zero invented
limits — cycle-only recursion guard), compiles sealed ``smartscript.v2`` Hybrid
DAGs (no G9 timer triggers), and executes them through a 3-tier runtime:

- **Tier 1 (``local_code``):** Deterministic execution via ``HybridDagExecutor``
  and ``SubPlaybookComposer`` at ``$0`` token cost (``tokens_used == 0``,
  ``estimated_cost_usd == 0.0``, ``hosted_jev_used == False``).
- **Tier 2 (``system1_jev``):** Triggered strictly on real drift
  (``detect_step_drift`` or controlled ``inject_drift``). Invokes hosted
  ``jev-1.16.0`` via ``jev_s1_adapter.propose_drift_heal`` with SSOT pricing
  (``estimate_hosted_jev_cost_usd``) and verifiable call receipts. Jev is always
  a hosted API call billed via SSOT ledger pricing.
- **Tier 3 (``system2_escalate``):** Clean structured escalation via
  ``resolve_escalate_s2_route()`` when Jev is unavailable/unkeyed, confidence is
  below threshold, strategy is ``"escalate"``, ``auto_heal=False``, or a Tier-B
  boundary is hit.
"""

from __future__ import annotations

from collections import defaultdict
from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import dataclass, field
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shlex
import shutil
import subprocess
import tempfile
import time
from typing import Any

try:
    from fractalpus.cul.grounding_cascade import EXECUTION_KIND_LOCAL
except Exception:  # pragma: no cover - defensive fallback
    EXECUTION_KIND_LOCAL = "local_zero_cost"

from fractalpus.budget.ledger import (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_MODEL_ID,
    HOSTED_JEV_PRICING_BASIS,
    BudgetLedger,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.smartscripts._primitives import (
    CompilationGateError,
    InputParamSpec,
    SkillCondition,
    _canonical_json,
    _sha256_hex,
    _slugify,
    _utc_now_iso,
)
from fractalpus.smartscripts.dag import (
    PLAN_SCHEMA_VERSION,
    DagNode,
    DagPlan,
    canonical_json_dumps,
    compile_dag,
    lift_plan,
    resolve_adaptive_concurrency,
    resolve_escalate_s2_route,
)
from fractalpus.smartscripts.dag_executor import (
    HybridDagExecutor,
    NodeExecutionReceipt,
    SmartScriptDagReceipt,
    compute_execution_waves,
)
from fractalpus.smartscripts.jev_s1_adapter import (
    ConformalGate,
    JevS1Decision,
    ask_s1_pack,
    decide_tri_state,
    propose_drift_heal,
)
from fractalpus.smartscripts.subplaybook import (
    SubPlaybookCache,
    SubPlaybookComposer,
    SubPlaybookContract,
    SubPlaybookCycleError,
    SubPlaybookReceipt,
    detect_call_graph_cycles,
    parse_immutable_ref,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    DEFAULT_SLA_MS,
    LOCAL_ANCHOR_RING_RESOLVER_KIND,
    ActionTrajectory,
    BrowserAnchor,
    CerebellumError,
    CliAnchor,
    CompiledPlaybook,
    DesktopAnchor,
    DriftResolution,
    DriftSignal,
    GroundingCascadeDriftResolver,
    HostedJevVisionDriftResolver,
    HybridNodeAnchor,
    PlaybookIntegrityError,
    SubPlaybookAnchor,
    TierBCompilationBlockedError,
    TrajectoryCluster,
    TrajectoryStep,
    _analyze_cluster_parametrization,
    _evaluate_step_postconditions,
    cluster_trajectories,
    compute_trajectory_fingerprint,
    detect_step_drift,
    is_tier_b_blocked_step,
    normalize_trajectory,
    populate_desktop_anchor_ring,
    resolve_local_anchor_ring_drift,
)

__all__ = [
    "CEREBELLUM_DAG_SCHEMA_VERSION",
    "CEREBELLUM_BUNDLE_FORMAT",
    "DEFAULT_CEREBELLUM_STORE_DIR",
    "TIER_LOCAL_CODE",
    "TIER_SYSTEM1_JEV",
    "TIER_SYSTEM2_ESCALATE",
    "CerebellumError",
    "TierBCompilationBlockedError",
    "PlaybookIntegrityError",
    "SubPlaybookCycleError",
    "OutcomeLabel",
    "FactoredSubPlaybook",
    "DemotionMatch",
    "DemotionRule",
    "DemotionReport",
    "DemotionEquivalenceReceipt",
    "DemotionEquivalenceVerifier",
    "verify_demotion_equivalence",
    "ActionSpaceDemotionCompiler",
    "DEFAULT_DEMOTION_RULES",
    "demote_gui_trajectory",
    "CompiledCerebellumDag",
    "CerebellumCompileReport",
    "CerebellumReplayReceipt",
    "load_outcome_labels",
    "ingest_ghost_trace_v2",
    "ingest_cognitive_traces",
    "ingest_multi_source_traces",
    "check_tier_b_compilation_safety",
    "assert_trajectory_compilation_safe",
    "factor_repeated_motifs",
    "CerebellumAutoCompiler",
    "CerebellumDagRunner",
    "GroundingCascadeDriftResolver",
    "compile_from_ghost_traces",
    "replay_compiled_cerebellum",
]

# Retain SSOT references cleanly for module-level contract traceability.
_SSOT_REFS = (
    HOSTED_JEV_ENDPOINT,
    HOSTED_JEV_PRICING_BASIS,
    CompilationGateError,
    SkillCondition,
    canonical_json_dumps,
    resolve_adaptive_concurrency,
    NodeExecutionReceipt,
    SmartScriptDagReceipt,
    ask_s1_pack,
    decide_tri_state,
    JevS1Decision,
    parse_immutable_ref,
    SubPlaybookReceipt,
    CompiledPlaybook,
    DriftResolution,
    HostedJevVisionDriftResolver,
    HybridNodeAnchor,
    compute_trajectory_fingerprint,
)

# ---------------------------------------------------------------------------
# Public Constants
# ---------------------------------------------------------------------------

CEREBELLUM_DAG_SCHEMA_VERSION: str = PLAN_SCHEMA_VERSION
CEREBELLUM_BUNDLE_FORMAT: str = "cerebellum.dag_bundle.v1"
DEFAULT_CEREBELLUM_STORE_DIR: str = ".ops/smartscripts/cerebellum"

TIER_LOCAL_CODE: str = "local_code"
TIER_SYSTEM1_JEV: str = "system1_jev"
TIER_SYSTEM2_ESCALATE: str = "system2_escalate"

# ---------------------------------------------------------------------------
# Safety Gate Patterns (Fail-Closed Tier-B + Secrets + Host Paths)
# ---------------------------------------------------------------------------

_POSITIVE_OUTCOME_STATUSES: frozenset[str] = frozenset(
    {"ok", "passed", "succeeded", "verified"}
)
_NEGATIVE_STEP_STATUSES: frozenset[str] = frozenset({"error", "failed", "failure"})
_POSITIVE_STEP_STATUSES: frozenset[str] = frozenset({"ok", "succeeded", "passed"})

_LOGIN_CREDENTIAL_RE = re.compile(
    r"(?:\blogin\b|\bsign[\s_-]*in\b|\bsignin\b|\bpassword\b|\bpasswd\b|"
    r"\bcredential(?:s)?\b|\bapi[\s_-]*key\b|\bclient[\s_-]*secret\b|"
    r"\bprivate[\s_-]*key\b)",
    re.IGNORECASE,
)

_EXTERNAL_POST_RE = re.compile(
    r"(?:\bsend[\s_-]*email\b|\bsmtp\b|\bpost[\s_-]*tweet\b|\bpublish[\s_-]*post\b|"
    r"\bslack[\s_-]*post\b|\bdiscord[\s_-]*send\b|\bsend[\s_-]*external[\s_-]*message\b|"
    r"\bpost[\s_-]*comment\b|\bmailto:)",
    re.IGNORECASE,
)

_SECRET_PATTERN_SPECS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{6,}\b"), "secret_openai_style_key"),
    (re.compile(r"\bghp_[A-Za-z0-9]{6,}\b"), "secret_github_pat"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{6,}\b"), "secret_github_fine_grained_pat"),
    (re.compile(r"\bAIza[A-Za-z0-9_-]{6,}\b"), "secret_google_api_key"),
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._~+/=-]{4,}"), "secret_bearer_token"),
    (re.compile(r"BEGIN\s+(?:[A-Z]+\s+)?PRIVATE\s+KEY"), "secret_private_key_block"),
    (re.compile(r"(?:^|[/\\\s'\"])\.env(?:\.[A-Za-z0-9_-]+)?(?:$|[/\\\s'\"])"), "secret_dotenv_path"),
    (re.compile(r"(?:^|[/\\\s'\"])id_rsa(?:\.pub)?(?:$|[/\\\s'\"])"), "secret_ssh_key_path"),
    (re.compile(r"(?:^|[/\\\s'\"])credentials\.json(?:$|[/\\\s'\"])", re.IGNORECASE), "secret_credentials_json"),
    (re.compile(r"(?:^|[/\\\s'\"])secrets[/\\]", re.IGNORECASE), "secret_directory_path"),
)

_HOST_HOME_PATH_RE = re.compile(
    r"(?:[A-Za-z]:[/\\]Users[/\\][^/\\\s'\"]+|(?<![A-Za-z0-9_.-])/Users/[^/\s'\"]+|(?<![A-Za-z0-9_.-])/home/[^/\s'\"]+)"
)

_TEMPLATE_VAR_RE = re.compile(r"\{\{([A-Za-z_][A-Za-z0-9_.-]*)\}\}")
_VALID_HEAL_STRATEGIES: frozenset[str] = frozenset({"reanchor", "retry", "skip"})

# ---------------------------------------------------------------------------
# Internal Helpers
# ---------------------------------------------------------------------------


def _atomic_write_json(target: Path, payload: Mapping[str, Any]) -> Path:
    target.parent.mkdir(parents=True, exist_ok=True)
    text = json.dumps(payload, indent=2, sort_keys=True) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as handle:
            handle.write(text)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise
    return target


def _read_json_or_jsonl(path: Path) -> list[Any]:
    text = path.read_text(encoding="utf-8")
    stripped = text.strip()
    if not stripped:
        return []
    if path.suffix.lower() == ".jsonl":
        items: list[Any] = []
        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            try:
                items.append(json.loads(line))
            except json.JSONDecodeError as exc:
                raise CerebellumError(
                    f"Malformed JSONL in {path} line {line_no}: {exc}"
                ) from exc
        return items
    try:
        parsed = json.loads(stripped)
        return [parsed]
    except json.JSONDecodeError:
        items = []
        for line_no, raw_line in enumerate(text.splitlines(), start=1):
            line = raw_line.strip()
            if not line:
                continue
            items.append(json.loads(line))
        return items


def _collect_raw_text_fragments(value: Any, out: list[str]) -> None:
    if isinstance(value, str):
        if value:
            out.append(value)
    elif isinstance(value, Mapping):
        for k, v in value.items():
            out.append(str(k))
            _collect_raw_text_fragments(v, out)
    elif isinstance(value, (list, tuple)):
        for item in value:
            _collect_raw_text_fragments(item, out)


def _step_to_raw_fragments(step: TrajectoryStep) -> list[str]:
    fragments: list[str] = [step.action]
    _collect_raw_text_fragments(step.params, fragments)
    _collect_raw_text_fragments(step.metadata, fragments)
    _collect_raw_text_fragments(step.expected_outputs, fragments)
    _collect_raw_text_fragments(step.outputs, fragments)

    if step.desktop_anchor is not None:
        fragments.extend(
            [
                step.desktop_anchor.window_title_pattern,
                step.desktop_anchor.process_name,
                step.desktop_anchor.app_id,
                step.desktop_anchor.uia_automation_id,
                step.desktop_anchor.uia_name,
            ]
        )
        fragments.extend(step.desktop_anchor.uia_path)
    if step.browser_anchor is not None:
        fragments.extend(
            [
                step.browser_anchor.url_pattern,
                step.browser_anchor.css_selector,
                step.browser_anchor.ax_role,
                step.browser_anchor.ax_name,
                step.browser_anchor.data_testid,
            ]
        )
        _collect_raw_text_fragments(step.browser_anchor.dom_assertion, fragments)
    if step.cli_anchor is not None:
        fragments.append(" ".join(step.cli_anchor.argv))
        fragments.append(step.cli_anchor.cwd_pattern)
        fragments.append(step.cli_anchor.stdout_contains)
        fragments.append(step.cli_anchor.stdout_regex)
    if step.sub_playbook_anchor is not None:
        fragments.append(step.sub_playbook_anchor.target_playbook_id)
        fragments.append(step.sub_playbook_anchor.output_namespace)
        _collect_raw_text_fragments(step.sub_playbook_anchor.input_bindings, fragments)
    if step.hybrid_anchor is not None:
        if step.hybrid_anchor.prompt_template:
            fragments.append(step.hybrid_anchor.prompt_template)
        _collect_raw_text_fragments(step.hybrid_anchor.expected_schema, fragments)

    return [f for f in fragments if f]


def _render_template_str(template: str, inputs: Mapping[str, Any]) -> str:
    def _replace(match: re.Match[str]) -> str:
        key = match.group(1)
        if key in inputs:
            return str(inputs[key])
        parts = key.split(".")
        cur: Any = inputs
        for part in parts:
            if isinstance(cur, Mapping) and part in cur:
                cur = cur[part]
            else:
                return match.group(0)
        return str(cur)

    return _TEMPLATE_VAR_RE.sub(_replace, template)


def _render_template_value(value: Any, inputs: Mapping[str, Any]) -> Any:
    if isinstance(value, str):
        full = _TEMPLATE_VAR_RE.fullmatch(value)
        if full is not None:
            key = full.group(1)
            if key in inputs:
                return copy.deepcopy(inputs[key])
        return _render_template_str(value, inputs)
    if isinstance(value, dict):
        return {k: _render_template_value(v, inputs) for k, v in value.items()}
    if isinstance(value, list):
        return [_render_template_value(item, inputs) for item in value]
    return copy.deepcopy(value)


def _render_step_with_inputs(step: TrajectoryStep, inputs: Mapping[str, Any]) -> TrajectoryStep:
    rendered = copy.deepcopy(step)
    rendered.params = _render_template_value(rendered.params, inputs)
    if rendered.browser_anchor is not None and rendered.browser_anchor.url_pattern:
        rendered.browser_anchor.url_pattern = _render_template_str(
            rendered.browser_anchor.url_pattern, inputs
        )
    if rendered.cli_anchor is not None:
        rendered.cli_anchor.argv = [
            _render_template_str(arg, inputs) for arg in rendered.cli_anchor.argv
        ]
        if rendered.cli_anchor.cwd_pattern:
            rendered.cli_anchor.cwd_pattern = _render_template_str(
                rendered.cli_anchor.cwd_pattern, inputs
            )
    if rendered.desktop_anchor is not None and rendered.desktop_anchor.window_title_pattern:
        rendered.desktop_anchor.window_title_pattern = _render_template_str(
            rendered.desktop_anchor.window_title_pattern, inputs
        )
    if rendered.sub_playbook_anchor is not None and rendered.sub_playbook_anchor.input_bindings:
        rendered.sub_playbook_anchor.input_bindings = _render_template_value(
            rendered.sub_playbook_anchor.input_bindings, inputs
        )
    return rendered


def _extract_template_vars_from_step(step: TrajectoryStep) -> set[str]:
    found: set[str] = set()
    for frag in _step_to_raw_fragments(step):
        for match in _TEMPLATE_VAR_RE.finditer(frag):
            found.add(match.group(1))
    return found


def _build_dag_plan_dict(
    plan_id: str,
    steps: Sequence[TrajectoryStep],
    *,
    metadata: Mapping[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a validated ``smartscript.v2`` DagPlan dict with ``det`` and ``call`` nodes.

    Strictly omits G9 timer triggers (no ``jev_s1`` timer nodes).
    """
    nodes: list[DagNode] = []
    prev_id: str | None = None

    for idx, step in enumerate(steps):
        node_id = f"step_{idx}_{_slugify(step.modality)}_{_slugify(step.action)}".replace("-", "_")
        deps: tuple[str, ...] = (prev_id,) if prev_id is not None else ()
        if step.modality == "smartscript" and step.sub_playbook_anchor is not None:
            anchor = step.sub_playbook_anchor
            sha_pin = anchor.target_sha256.strip().lower()
            if sha_pin.startswith("sha256:"):
                sha_pin = sha_pin[7:].strip()
            ref = f"{anchor.target_playbook_id}@sha256:{sha_pin}"
            spec: dict[str, Any] = {
                "ref": ref,
                "target_playbook_id": anchor.target_playbook_id,
                "target_sha256": sha_pin,
                "input_bindings": copy.deepcopy(anchor.input_bindings),
                "output_namespace": anchor.output_namespace,
                "step_index": idx,
                "step": step.to_dict(),
            }
            nodes.append(DagNode(id=node_id, kind="call", depends_on=deps, spec=spec))
        else:
            cmd_ref = f"{step.modality}:{step.action}"
            spec = {
                "ref": cmd_ref,
                "modality": step.modality,
                "action": step.action,
                "step_index": idx,
                "effect_class": "pure" if step.modality in {"cli", "fs"} else "ui",
                "idempotent": step.modality == "cli" or (step.modality == "fs" and step.action != "fs_write"),
                "step": step.to_dict(),
            }
            if step.cli_anchor is not None and step.cli_anchor.argv:
                spec["argv"] = list(step.cli_anchor.argv)
            nodes.append(DagNode(id=node_id, kind="det", depends_on=deps, spec=spec))
        prev_id = node_id

    plan = compile_dag(
        plan_id=plan_id,
        nodes=nodes,
        metadata=dict(metadata or {}),
    )
    return plan.to_dict()


def _extract_outcome_label_from_dict(data: Mapping[str, Any], *, source: str = "") -> OutcomeLabel | None:
    sid = str(
        data.get("session_id")
        or data.get("conversation_id")
        or data.get("trace_id")
        or data.get("id")
        or ""
    ).strip()
    if not sid:
        return None
    rolled_back = bool(data.get("rolled_back") is True)
    if rolled_back:
        return OutcomeLabel(
            session_id=sid,
            succeeded=False,
            verified=False,
            rolled_back=True,
            source=source,
            metadata=copy.deepcopy(dict(data)),
        )

    status_val = str(data.get("status") or "").strip().lower()
    reward_val = data.get("reward_scalar")
    positive_reward = (
        isinstance(reward_val, (int, float))
        and not isinstance(reward_val, bool)
        and float(reward_val) > 0.0
    )
    positive = (
        data.get("verified") is True
        or data.get("merged") is True
        or data.get("first_pass_ci") is True
        or data.get("succeeded") is True
        or status_val in _POSITIVE_OUTCOME_STATUSES
        or positive_reward
    )
    explicit_negative = (
        data.get("verified") is False
        or data.get("succeeded") is False
        or status_val in _NEGATIVE_STEP_STATUSES
        or (
            isinstance(reward_val, (int, float))
            and not isinstance(reward_val, bool)
            and float(reward_val) <= 0.0
            and not positive
        )
    )
    if explicit_negative and not positive:
        verified = False
        succeeded = False
    else:
        verified = bool(positive)
        succeeded = bool(positive)

    return OutcomeLabel(
        session_id=sid,
        succeeded=succeeded,
        verified=verified,
        rolled_back=False,
        source=source,
        metadata=copy.deepcopy(dict(data)),
    )


def _normalize_outcome_labels(
    outcome_labels: Mapping[str, OutcomeLabel] | Path | str | Sequence[Any] | None,
) -> dict[str, OutcomeLabel]:
    if outcome_labels is None:
        return {}
    if isinstance(outcome_labels, Mapping):
        if outcome_labels and all(isinstance(v, OutcomeLabel) for v in outcome_labels.values()):
            return dict(outcome_labels)  # type: ignore[arg-type]
    return load_outcome_labels(outcome_labels)


def _auto_populate_step_anchor_ring(
    step: TrajectoryStep,
    raw_step: Mapping[str, Any] | None = None,
) -> None:
    """Automatically populate multi-scale visual-anchor rings from frame/context metadata.

    Strips transient raw frame bytes from ``step.metadata`` so compiled DAGs
    never retain raw screenshots (Hard Privacy Rail).
    """
    meta = step.metadata if isinstance(step.metadata, dict) else {}
    src = raw_step if isinstance(raw_step, Mapping) else {}

    frame_rgb = src.get("frame_rgb") if src.get("frame_rgb") is not None else meta.get("frame_rgb")
    image_bytes = (
        src.get("image_bytes")
        or src.get("frame_bytes")
        or src.get("screenshot_bytes")
        or meta.get("image_bytes")
        or meta.get("frame_bytes")
        or meta.get("screenshot_bytes")
    )
    bbox = (
        src.get("target_bbox")
        or src.get("bbox")
        or meta.get("target_bbox")
        or meta.get("bbox")
    )
    siblings = (
        src.get("siblings")
        if src.get("siblings") is not None
        else meta.get("siblings")
    )
    ring_meta = src.get("anchor_ring") if isinstance(src.get("anchor_ring"), Mapping) else meta.get("anchor_ring")

    if step.modality == "desktop" and not step.sensitive_redacted:
        if step.desktop_anchor is None:
            step.desktop_anchor = DesktopAnchor()
        anchor = step.desktop_anchor
        if isinstance(ring_meta, Mapping):
            if not anchor.inner_ring_dhash and ring_meta.get("inner_ring_dhash"):
                anchor.inner_ring_dhash = str(ring_meta["inner_ring_dhash"])
            if not anchor.outer_ring_dhash and ring_meta.get("outer_ring_dhash"):
                anchor.outer_ring_dhash = str(ring_meta["outer_ring_dhash"])
            if not anchor.pixel_hash_anchor and anchor.inner_ring_dhash:
                anchor.pixel_hash_anchor = anchor.inner_ring_dhash
            if anchor.roi_norm_milli is None and isinstance(ring_meta.get("roi_norm_milli"), (list, tuple)):
                raw_roi = ring_meta["roi_norm_milli"]
                if len(raw_roi) == 4:
                    anchor.roi_norm_milli = (int(raw_roi[0]), int(raw_roi[1]), int(raw_roi[2]), int(raw_roi[3]))
            if not anchor.sibling_offsets and isinstance(ring_meta.get("sibling_offsets"), (list, tuple)):
                anchor.sibling_offsets = list(ring_meta["sibling_offsets"])
        if frame_rgb is not None or isinstance(image_bytes, (bytes, bytearray)):
            populate_desktop_anchor_ring(
                anchor,
                bbox=bbox if isinstance(bbox, (list, tuple)) and len(bbox) == 4 else None,
                frame_rgb=frame_rgb if isinstance(frame_rgb, (tuple, list)) and len(frame_rgb) == 3 else None,
                image_bytes=bytes(image_bytes) if isinstance(image_bytes, (bytes, bytearray)) else None,
                siblings=siblings if isinstance(siblings, (list, tuple)) else None,
            )

    # Hard Privacy Rail: never persist transient raw frames in compiled metadata.
    if isinstance(step.metadata, dict):
        for transient_key in ("frame_rgb", "image_bytes", "frame_bytes", "screenshot_bytes"):
            step.metadata.pop(transient_key, None)


def _extract_step_from_ghost_dict(raw_step: Mapping[str, Any], idx: int) -> tuple[TrajectoryStep, bool]:
    """Convert a raw GhostTraceV2 step mapping into ``(TrajectoryStep, succeeded)``."""
    raw_status = str(raw_step.get("status", "SUCCEEDED")).strip().lower()
    if raw_status in _POSITIVE_STEP_STATUSES:
        step_ok = True
    elif raw_status in _NEGATIVE_STEP_STATUSES:
        step_ok = False
    else:
        exit_code = raw_step.get("exit_code")
        step_ok = (exit_code == 0) if type(exit_code) is int else bool(raw_step.get("succeeded", True))

    modality = str(raw_step.get("modality") or "").strip().lower()
    action = str(raw_step.get("action") or "").strip().lower()
    if not modality:
        if raw_step.get("browser_anchor") is not None or raw_step.get("selector") or raw_step.get("url"):
            modality = "browser"
        elif raw_step.get("desktop_anchor") is not None or raw_step.get("uia_automation_id"):
            modality = "desktop"
        else:
            modality = "cli"
    if not action:
        action = "exec" if modality == "cli" else "click"

    desktop_anchor: DesktopAnchor | None = None
    if isinstance(raw_step.get("desktop_anchor"), Mapping):
        desktop_anchor = DesktopAnchor.from_dict(raw_step["desktop_anchor"])
    elif modality == "desktop":
        desktop_anchor = DesktopAnchor(
            window_title_pattern=str(raw_step.get("window_title_pattern", "")),
            process_name=str(raw_step.get("process_name", "")),
            app_id=str(raw_step.get("app_id", "")),
            uia_automation_id=str(raw_step.get("uia_automation_id", "")),
            uia_name=str(raw_step.get("uia_name", "")),
            uia_control_type=str(raw_step.get("uia_control_type", "")),
            uia_path=[str(p) for p in (raw_step.get("uia_path") or [])],
            pixel_hash_anchor=str(raw_step.get("pixel_hash_anchor", "")),
            roi_norm_milli=raw_step.get("roi_norm_milli"),
            inner_ring_dhash=str(raw_step.get("inner_ring_dhash", "")),
            outer_ring_dhash=str(raw_step.get("outer_ring_dhash", "")),
            sibling_offsets=raw_step.get("sibling_offsets"),
        )

    browser_anchor: BrowserAnchor | None = None
    if isinstance(raw_step.get("browser_anchor"), Mapping):
        browser_anchor = BrowserAnchor.from_dict(raw_step["browser_anchor"])
    elif modality == "browser":
        browser_anchor = BrowserAnchor(
            url_pattern=str(raw_step.get("url_pattern") or raw_step.get("url") or ""),
            css_selector=str(raw_step.get("css_selector") or raw_step.get("selector") or ""),
            ax_role=str(raw_step.get("ax_role", "")),
            ax_name=str(raw_step.get("ax_name", "")),
            data_testid=str(raw_step.get("data_testid", "")),
            dom_assertion=copy.deepcopy(dict(raw_step.get("dom_assertion") or {})),
            pixel_hash_anchor=str(raw_step.get("pixel_hash_anchor", "")),
        )

    cli_anchor: CliAnchor | None = None
    if isinstance(raw_step.get("cli_anchor"), Mapping):
        cli_anchor = CliAnchor.from_dict(raw_step["cli_anchor"])
    elif modality == "cli":
        raw_argv = raw_step.get("argv")
        if isinstance(raw_argv, (list, tuple)):
            argv = [str(x) for x in raw_argv]
        elif isinstance(raw_step.get("command"), str) and raw_step["command"].strip():
            argv = raw_step["command"].split()
        else:
            argv = [action]
        raw_exit = raw_step.get("expected_exit_code", raw_step.get("exit_code", 0))
        expected_exit = raw_exit if type(raw_exit) is int else 0
        cli_anchor = CliAnchor(
            argv=argv,
            cwd_pattern=str(raw_step.get("cwd_pattern") or raw_step.get("cwd") or ""),
            expected_exit_code=expected_exit,
            stdout_contains=str(raw_step.get("stdout_contains", "")),
            stdout_regex=str(raw_step.get("stdout_regex", "")),
        )

    sub_anchor: SubPlaybookAnchor | None = None
    if isinstance(raw_step.get("sub_playbook_anchor"), Mapping):
        sub_anchor = SubPlaybookAnchor.from_dict(raw_step["sub_playbook_anchor"])

    hybrid_anchor: HybridNodeAnchor | None = None
    if isinstance(raw_step.get("hybrid_anchor"), Mapping):
        hybrid_anchor = HybridNodeAnchor.from_dict(raw_step["hybrid_anchor"])

    raw_params = raw_step.get("params")
    params = copy.deepcopy(dict(raw_params)) if isinstance(raw_params, Mapping) else {}
    raw_outputs = raw_step.get("outputs")
    outputs = copy.deepcopy(dict(raw_outputs)) if isinstance(raw_outputs, Mapping) else {}
    raw_expected = raw_step.get("expected_outputs")
    expected_outputs = copy.deepcopy(dict(raw_expected)) if isinstance(raw_expected, Mapping) else {}
    raw_meta = raw_step.get("metadata")
    metadata = copy.deepcopy(dict(raw_meta)) if isinstance(raw_meta, Mapping) else {}

    step = TrajectoryStep(
        step_index=idx,
        modality=modality,
        action=action,
        params=params,
        desktop_anchor=desktop_anchor,
        browser_anchor=browser_anchor,
        cli_anchor=cli_anchor,
        sub_playbook_anchor=sub_anchor,
        hybrid_anchor=hybrid_anchor,
        expected_outputs=expected_outputs,
        outputs=outputs,
        latency_ms=float(raw_step.get("latency_ms", raw_step.get("duration_ms", 0.0)) or 0.0),
        tokens_used=int(raw_step.get("tokens_used", 0) or 0),
        succeeded=step_ok,
        sensitive_redacted=bool(raw_step.get("sensitive_redacted", False)),
        metadata=metadata,
    )
    _auto_populate_step_anchor_ring(step, raw_step)
    return step, step_ok


def _infer_step_input_specs(steps: Sequence[TrajectoryStep]) -> list[InputParamSpec]:
    vars_found: set[str] = set()
    for step in steps:
        vars_found.update(_extract_template_vars_from_step(step))
    return [InputParamSpec(name=name, param_type="str", required=True) for name in sorted(vars_found)]


# ---------------------------------------------------------------------------
# Public Dataclasses
# ---------------------------------------------------------------------------


@dataclass
class OutcomeLabel:
    """Verification outcome label joined to traces by ``session_id``."""

    session_id: str
    succeeded: bool
    verified: bool
    rolled_back: bool = False
    source: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "session_id": str(self.session_id),
            "succeeded": bool(self.succeeded),
            "verified": bool(self.verified),
            "rolled_back": bool(self.rolled_back),
            "source": str(self.source),
            "metadata": copy.deepcopy(self.metadata),
        }


@dataclass
class FactoredSubPlaybook:
    """SHA-256-sealed reusable sub-DAG module factored from recurring motifs."""

    playbook_id: str
    workflow_name: str
    version: int = 1
    input_schema: list[InputParamSpec] = field(default_factory=list)
    steps: list[TrajectoryStep] = field(default_factory=list)
    dag_plan: dict[str, Any] = field(default_factory=dict)
    dag_sha256: str = ""
    support_count: int = 0

    def compute_sha256(self) -> str:
        content = {
            "playbook_id": str(self.playbook_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "input_schema": [s.to_dict() for s in self.input_schema],
            "steps": [s.to_dict() for s in self.steps],
            "dag_plan": copy.deepcopy(self.dag_plan),
            "support_count": int(self.support_count),
        }
        return _sha256_hex(_canonical_json(content))

    def seal(self) -> FactoredSubPlaybook:
        if not self.dag_plan:
            self.dag_plan = _build_dag_plan_dict(
                plan_id=self.playbook_id,
                steps=self.steps,
                metadata={"kind": "factored_subplaybook", "workflow_name": self.workflow_name},
            )
        self.dag_sha256 = self.compute_sha256()
        return self

    def verify_seal(self) -> tuple[bool, str]:
        if not self.dag_sha256 or not isinstance(self.dag_sha256, str):
            return False, f"subplaybook '{self.playbook_id}' missing dag_sha256 seal"
        expected = self.compute_sha256()
        if not hmac.compare_digest(self.dag_sha256, expected):
            return (
                False,
                f"subplaybook '{self.playbook_id}' sha256 mismatch: expected {expected}, got {self.dag_sha256}",
            )
        return True, "ok"

    def to_dict(self) -> dict[str, Any]:
        return {
            "playbook_id": str(self.playbook_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "input_schema": [s.to_dict() for s in self.input_schema],
            "steps": [s.to_dict() for s in self.steps],
            "dag_plan": copy.deepcopy(self.dag_plan),
            "dag_sha256": str(self.dag_sha256),
            "support_count": int(self.support_count),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> FactoredSubPlaybook:
        if not isinstance(data, Mapping):
            raise CerebellumError("FactoredSubPlaybook must be a mapping")
        return cls(
            playbook_id=str(data["playbook_id"]),
            workflow_name=str(data["workflow_name"]),
            version=int(data.get("version", 1)),
            input_schema=[InputParamSpec.from_dict(dict(s)) for s in (data.get("input_schema") or [])],
            steps=[TrajectoryStep.from_dict(s) for s in (data.get("steps") or [])],
            dag_plan=copy.deepcopy(dict(data.get("dag_plan") or {})),
            dag_sha256=str(data.get("dag_sha256", "")),
            support_count=int(data.get("support_count", 0)),
        )


@dataclass
class CompiledCerebellumDag:
    """SHA-256-sealed ``smartscript.v2`` Hybrid DAG bundle."""

    dag_id: str
    workflow_name: str
    version: int = 1
    schema_version: str = CEREBELLUM_DAG_SCHEMA_VERSION
    bundle_format: str = CEREBELLUM_BUNDLE_FORMAT
    fingerprint: str = ""
    provenance: str = "live_execution"
    support_count: int = 0
    source_trajectory_ids: list[str] = field(default_factory=list)
    input_schema: list[InputParamSpec] = field(default_factory=list)
    dag_plan: dict[str, Any] = field(default_factory=dict)
    steps: list[TrajectoryStep] = field(default_factory=list)
    subplaybooks: dict[str, FactoredSubPlaybook] = field(default_factory=dict)
    compiled_at_utc: str = ""
    dag_sha256: str = ""
    demoted_sequences_count: int = 0
    demoted_steps_count: int = 0
    original_gui_steps_count: int = 0
    demotion_ratio: float = 0.0
    demotion_rules_applied: list[str] = field(default_factory=list)
    demotion_receipts: list[dict[str, Any]] = field(default_factory=list)
    blocked_unsafe_demotions: list[dict[str, Any]] = field(default_factory=list)
    drift_resolver: Any = field(default=None, repr=False, compare=False)

    def compute_sha256(self) -> str:
        content: dict[str, Any] = {
            "dag_id": str(self.dag_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "schema_version": str(self.schema_version),
            "bundle_format": str(self.bundle_format),
            "fingerprint": str(self.fingerprint),
            "provenance": str(self.provenance),
            "support_count": int(self.support_count),
            "source_trajectory_ids": list(self.source_trajectory_ids),
            "input_schema": [s.to_dict() for s in self.input_schema],
            "dag_plan": copy.deepcopy(self.dag_plan),
            "steps": [s.to_dict() for s in self.steps],
            "subplaybooks": {
                k: self.subplaybooks[k].to_dict() for k in sorted(self.subplaybooks.keys())
            },
        }
        if self.demoted_sequences_count > 0 or self.demotion_receipts:
            content["demotion"] = {
                "demoted_sequences_count": int(self.demoted_sequences_count),
                "demoted_steps_count": int(self.demoted_steps_count),
                "original_gui_steps_count": int(self.original_gui_steps_count),
                "demotion_ratio": round(float(self.demotion_ratio), 6),
                "demotion_rules_applied": list(self.demotion_rules_applied),
                "demotion_receipts": copy.deepcopy(self.demotion_receipts),
            }
        return _sha256_hex(_canonical_json(content))

    def seal(self) -> CompiledCerebellumDag:
        for sp in self.subplaybooks.values():
            sp.seal()
        if not self.dag_plan:
            self.dag_plan = _build_dag_plan_dict(
                plan_id=self.dag_id,
                steps=self.steps,
                metadata={
                    "workflow_name": self.workflow_name,
                    "fingerprint": self.fingerprint,
                    "bundle_format": self.bundle_format,
                },
            )
        if not self.compiled_at_utc:
            self.compiled_at_utc = _utc_now_iso()
        self.dag_sha256 = self.compute_sha256()
        return self

    def verify_seal(self) -> tuple[bool, str]:
        if not self.dag_sha256 or not isinstance(self.dag_sha256, str):
            return False, "missing dag_sha256 seal"
        expected = self.compute_sha256()
        if not hmac.compare_digest(self.dag_sha256, expected):
            return False, f"dag_sha256 mismatch: expected {expected}, got {self.dag_sha256}"

        # Verify every factored subplaybook seal.
        for sp_id, sp in sorted(self.subplaybooks.items()):
            ok, reason = sp.verify_seal()
            if not ok:
                return False, reason

        # Verify SubPlaybookAnchor SHA-256 pins and build call graph edges.
        edges: dict[str, list[str]] = {self.dag_id: []}
        for sp_id, sp in self.subplaybooks.items():
            edges[sp_id] = []
            for step in sp.steps:
                if step.sub_playbook_anchor is not None:
                    target_id = step.sub_playbook_anchor.target_playbook_id
                    edges[sp_id].append(target_id)
                    if target_id in self.subplaybooks:
                        pin = step.sub_playbook_anchor.target_sha256.strip().lower()
                        actual = self.subplaybooks[target_id].dag_sha256.strip().lower()
                        if not pin or not hmac.compare_digest(pin, actual):
                            return (
                                False,
                                f"subplaybook '{sp_id}' anchor pin mismatch for '{target_id}': "
                                f"expected {actual}, got {pin}",
                            )

        for step in self.steps:
            if step.sub_playbook_anchor is not None:
                target_id = step.sub_playbook_anchor.target_playbook_id
                edges[self.dag_id].append(target_id)
                if target_id in self.subplaybooks:
                    pin = step.sub_playbook_anchor.target_sha256.strip().lower()
                    actual = self.subplaybooks[target_id].dag_sha256.strip().lower()
                    if not pin or not hmac.compare_digest(pin, actual):
                        return (
                            False,
                            f"root DAG anchor pin mismatch for '{target_id}': "
                            f"expected {actual}, got {pin}",
                        )

        cycles = detect_call_graph_cycles(edges)
        if cycles:
            return False, f"call graph cycle detected: {' -> '.join(cycles[0])}"

        try:
            lift_plan(self.dag_plan)
        except Exception as exc:
            return False, f"invalid dag_plan: {exc}"

        return True, "ok"

    def to_dag_plan(self) -> DagPlan:
        return lift_plan(self.dag_plan)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dag_id": str(self.dag_id),
            "workflow_name": str(self.workflow_name),
            "version": int(self.version),
            "schema_version": str(self.schema_version),
            "bundle_format": str(self.bundle_format),
            "fingerprint": str(self.fingerprint),
            "provenance": str(self.provenance),
            "support_count": int(self.support_count),
            "source_trajectory_ids": list(self.source_trajectory_ids),
            "input_schema": [s.to_dict() for s in self.input_schema],
            "dag_plan": copy.deepcopy(self.dag_plan),
            "steps": [s.to_dict() for s in self.steps],
            "subplaybooks": {
                k: self.subplaybooks[k].to_dict() for k in sorted(self.subplaybooks.keys())
            },
            "compiled_at_utc": str(self.compiled_at_utc),
            "dag_sha256": str(self.dag_sha256),
            "demoted_sequences_count": int(self.demoted_sequences_count),
            "demoted_steps_count": int(self.demoted_steps_count),
            "original_gui_steps_count": int(self.original_gui_steps_count),
            "demotion_ratio": round(float(self.demotion_ratio), 6),
            "demotion_rules_applied": list(self.demotion_rules_applied),
            "demotion_receipts": copy.deepcopy(self.demotion_receipts),
            "blocked_unsafe_demotions": copy.deepcopy(self.blocked_unsafe_demotions),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CompiledCerebellumDag:
        if not isinstance(data, Mapping):
            raise CerebellumError("CompiledCerebellumDag must be a mapping")
        raw_subs = data.get("subplaybooks") or {}
        subplaybooks = {
            str(k): FactoredSubPlaybook.from_dict(v)
            for k, v in raw_subs.items()
        }
        return cls(
            dag_id=str(data["dag_id"]),
            workflow_name=str(data["workflow_name"]),
            version=int(data.get("version", 1)),
            schema_version=str(data.get("schema_version", CEREBELLUM_DAG_SCHEMA_VERSION)),
            bundle_format=str(data.get("bundle_format", CEREBELLUM_BUNDLE_FORMAT)),
            fingerprint=str(data.get("fingerprint", "")),
            provenance=str(data.get("provenance", "live_execution")),
            support_count=int(data.get("support_count", 0)),
            source_trajectory_ids=[str(t) for t in (data.get("source_trajectory_ids") or [])],
            input_schema=[InputParamSpec.from_dict(dict(s)) for s in (data.get("input_schema") or [])],
            dag_plan=copy.deepcopy(dict(data.get("dag_plan") or {})),
            steps=[TrajectoryStep.from_dict(s) for s in (data.get("steps") or [])],
            subplaybooks=subplaybooks,
            compiled_at_utc=str(data.get("compiled_at_utc", "")),
            dag_sha256=str(data.get("dag_sha256", "")),
            demoted_sequences_count=int(data.get("demoted_sequences_count", 0)),
            demoted_steps_count=int(data.get("demoted_steps_count", 0)),
            original_gui_steps_count=int(data.get("original_gui_steps_count", 0)),
            demotion_ratio=float(data.get("demotion_ratio", 0.0)),
            demotion_rules_applied=[str(r) for r in (data.get("demotion_rules_applied") or [])],
            demotion_receipts=copy.deepcopy(list(data.get("demotion_receipts") or [])),
            blocked_unsafe_demotions=copy.deepcopy(list(data.get("blocked_unsafe_demotions") or [])),
        )

    def save(self, path: Path | str) -> Path:
        return _atomic_write_json(Path(path), self.to_dict())

    @classmethod
    def load(cls, path: Path | str) -> CompiledCerebellumDag:
        target = Path(path)
        raw = json.loads(target.read_text(encoding="utf-8"))
        return cls.from_dict(raw)


@dataclass
class CerebellumCompileReport:
    """Structured report emitted by :meth:`CerebellumAutoCompiler.compile`."""

    compiled_dags: list[CompiledCerebellumDag] = field(default_factory=list)
    subplaybooks: dict[str, FactoredSubPlaybook] = field(default_factory=dict)
    rejected_unverified: list[dict[str, Any]] = field(default_factory=list)
    blocked_tier_b: list[dict[str, Any]] = field(default_factory=list)
    total_ingested: int = 0
    total_clusters: int = 0
    persisted_paths: list[str] = field(default_factory=list)
    demoted_sequences_count: int = 0
    demoted_steps_count: int = 0
    original_gui_steps_count: int = 0
    demotion_ratio: float = 0.0
    demotion_rules_applied: list[str] = field(default_factory=list)
    demotion_receipts: list[dict[str, Any]] = field(default_factory=list)
    blocked_unsafe_demotions: list[dict[str, Any]] = field(default_factory=list)
    drift_resolver: Any = field(default=None, repr=False, compare=False)

    def to_dict(self) -> dict[str, Any]:
        return {
            "compiled_dags": [d.to_dict() for d in self.compiled_dags],
            "subplaybooks": {
                k: self.subplaybooks[k].to_dict() for k in sorted(self.subplaybooks.keys())
            },
            "rejected_unverified": copy.deepcopy(self.rejected_unverified),
            "blocked_tier_b": copy.deepcopy(self.blocked_tier_b),
            "total_ingested": int(self.total_ingested),
            "total_clusters": int(self.total_clusters),
            "persisted_paths": list(self.persisted_paths),
            "demoted_sequences_count": int(self.demoted_sequences_count),
            "demoted_steps_count": int(self.demoted_steps_count),
            "original_gui_steps_count": int(self.original_gui_steps_count),
            "demotion_ratio": round(float(self.demotion_ratio), 6),
            "demotion_rules_applied": list(self.demotion_rules_applied),
            "demotion_receipts": copy.deepcopy(self.demotion_receipts),
            "blocked_unsafe_demotions": copy.deepcopy(self.blocked_unsafe_demotions),
        }


@dataclass
class CerebellumReplayReceipt:
    """Aggregate receipt returned by :meth:`CerebellumDagRunner.replay`."""

    dag_id: str
    dag_sha256: str
    status: str
    execution_tier: str
    elapsed_ms: float
    under_50ms_sla: bool
    tokens_used: int = 0
    input_tokens: int = 0
    output_tokens: int = 0
    estimated_cost_usd: float = 0.0
    hosted_jev_used: bool = False
    jev_call_id: str | None = None
    jev_model_id: str | None = None
    heal_strategy: str | None = None
    heal_confidence: float | None = None
    steps_executed: int = 0
    drift_signals: list[dict[str, Any]] = field(default_factory=list)
    outputs: dict[str, Any] = field(default_factory=dict)
    subplaybook_receipts: list[dict[str, Any]] = field(default_factory=list)
    escalation_handoff: dict[str, Any] | None = None
    error: str = ""
    timestamp_utc: str = ""
    wall_time_ms: float = 0.0
    step_pass_rate: float = 0.0
    steps_total: int = 0
    steps_passed: int = 0
    tier0_hits: int = 0
    tier1_heals: int = 0
    tier2_heals: int = 0
    hosted_jev_calls: int = 0
    total_cost_usd_est: float = 0.0
    speedup_vs_open_loop: float | None = None
    llm_call_reduction_pct: float | None = None
    heal_provenance_receipts: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "dag_id": str(self.dag_id),
            "dag_sha256": str(self.dag_sha256),
            "status": str(self.status),
            "execution_tier": str(self.execution_tier),
            "elapsed_ms": round(float(self.elapsed_ms), 4),
            "under_50ms_sla": bool(self.under_50ms_sla),
            "tokens_used": int(self.tokens_used),
            "input_tokens": int(self.input_tokens),
            "output_tokens": int(self.output_tokens),
            "estimated_cost_usd": float(self.estimated_cost_usd),
            "hosted_jev_used": bool(self.hosted_jev_used),
            "jev_call_id": self.jev_call_id,
            "jev_model_id": self.jev_model_id,
            "heal_strategy": self.heal_strategy,
            "heal_confidence": self.heal_confidence,
            "steps_executed": int(self.steps_executed),
            "drift_signals": copy.deepcopy(self.drift_signals),
            "outputs": copy.deepcopy(self.outputs),
            "subplaybook_receipts": copy.deepcopy(self.subplaybook_receipts),
            "escalation_handoff": copy.deepcopy(self.escalation_handoff),
            "error": str(self.error),
            "timestamp_utc": str(self.timestamp_utc),
            "wall_time_ms": round(float(self.wall_time_ms), 4),
            "step_pass_rate": float(self.step_pass_rate),
            "steps_total": int(self.steps_total),
            "steps_passed": int(self.steps_passed),
            "tier0_hits": int(self.tier0_hits),
            "tier1_heals": int(self.tier1_heals),
            "tier2_heals": int(self.tier2_heals),
            "hosted_jev_calls": int(self.hosted_jev_calls),
            "total_cost_usd_est": float(self.total_cost_usd_est),
            "speedup_vs_open_loop": self.speedup_vs_open_loop,
            "llm_call_reduction_pct": self.llm_call_reduction_pct,
            "heal_provenance_receipts": copy.deepcopy(self.heal_provenance_receipts),
        }


# ---------------------------------------------------------------------------
# Outcome Labels
# ---------------------------------------------------------------------------


def load_outcome_labels(
    sources: Path | str | Mapping[str, Any] | Sequence[Any],
) -> dict[str, OutcomeLabel]:
    """Load outcome labels from JSON/JSONL paths, mappings, or sequences of those."""
    labels: dict[str, OutcomeLabel] = {}

    def _ingest_one(src: Any) -> None:
        if src is None:
            return
        if isinstance(src, OutcomeLabel):
            labels[src.session_id] = src
            return
        if isinstance(src, (Path, str)):
            path = Path(src)
            if not path.is_file():
                return
            for item in _read_json_or_jsonl(path):
                if isinstance(item, list):
                    for sub in item:
                        if isinstance(sub, Mapping):
                            lbl = _extract_outcome_label_from_dict(sub, source=str(path))
                            if lbl is not None:
                                labels[lbl.session_id] = lbl
                elif isinstance(item, Mapping):
                    lbl = _extract_outcome_label_from_dict(item, source=str(path))
                    if lbl is not None:
                        labels[lbl.session_id] = lbl
            return
        if isinstance(src, Mapping):
            # Could be a single outcome record or {session_id: bool | dict | OutcomeLabel}.
            if any(k in src for k in ("session_id", "conversation_id")) and not all(
                isinstance(v, (bool, dict, OutcomeLabel)) for v in src.values()
            ):
                lbl = _extract_outcome_label_from_dict(src, source="mapping")
                if lbl is not None:
                    labels[lbl.session_id] = lbl
                return
            for key, val in src.items():
                sid = str(key).strip()
                if not sid:
                    continue
                if isinstance(val, OutcomeLabel):
                    labels[sid] = val
                elif isinstance(val, bool):
                    labels[sid] = OutcomeLabel(
                        session_id=sid,
                        succeeded=val,
                        verified=val,
                        rolled_back=False,
                        source="mapping",
                    )
                elif isinstance(val, Mapping):
                    merged = dict(val)
                    merged.setdefault("session_id", sid)
                    lbl = _extract_outcome_label_from_dict(merged, source="mapping")
                    if lbl is not None:
                        labels[sid] = lbl
            return
        if isinstance(src, Sequence) and not isinstance(src, (bytes, bytearray)):
            for elem in src:
                _ingest_one(elem)

    _ingest_one(sources)
    return labels


# ---------------------------------------------------------------------------
# Multi-Source Trace Ingestion
# ---------------------------------------------------------------------------


def ingest_ghost_trace_v2(
    source: Any,
    *,
    outcome_labels: Mapping[str, OutcomeLabel] | Path | str | Sequence[Any] | None = None,
    require_verified: bool = True,
) -> list[ActionTrajectory]:
    """Ingest ``GhostTraceV2`` objects, dicts, lists, wrappers, or JSON/JSONL files."""
    labels = _normalize_outcome_labels(outcome_labels)
    raw_items: list[Any] = []

    def _collect(obj: Any) -> None:
        if obj is None:
            return
        if isinstance(obj, ActionTrajectory):
            raw_items.append(obj)
            return
        if isinstance(obj, (Path, str)):
            path = Path(obj)
            if not path.is_file():
                return
            for entry in _read_json_or_jsonl(path):
                _collect(entry)
            return
        if hasattr(obj, "to_action_trajectory") and callable(obj.to_action_trajectory):
            raw_items.append(obj.to_action_trajectory())
            return
        if hasattr(obj, "to_dict") and callable(obj.to_dict):
            raw_items.append(obj.to_dict())
            return
        if isinstance(obj, Mapping):
            if "traces" in obj and isinstance(obj["traces"], Sequence) and not isinstance(obj["traces"], (str, bytes)):
                for sub in obj["traces"]:
                    _collect(sub)
                return
            raw_items.append(obj)
            return
        if isinstance(obj, Sequence) and not isinstance(obj, (bytes, bytearray)):
            for elem in obj:
                _collect(elem)

    _collect(source)

    results: list[ActionTrajectory] = []
    for item in raw_items:
        if isinstance(item, ActionTrajectory):
            traj = copy.deepcopy(item)
            sid = traj.session_id or traj.trajectory_id
            label = labels.get(sid)
            if label is not None:
                if label.rolled_back or not label.verified or not label.succeeded:
                    traj.verified = False
                else:
                    traj.verified = traj.verified and True
            if require_verified and (not traj.verified or not traj.steps or any(not s.succeeded for s in traj.steps)):
                continue
            results.append(traj)
            continue

        if not isinstance(item, Mapping):
            continue
        raw_steps = item.get("steps") or []
        if not isinstance(raw_steps, Sequence) or isinstance(raw_steps, (str, bytes)):
            continue
        steps: list[TrajectoryStep] = []
        all_steps_ok = True
        for idx, rs in enumerate(raw_steps):
            if not isinstance(rs, Mapping):
                all_steps_ok = False
                continue
            step, ok = _extract_step_from_ghost_dict(rs, idx)
            steps.append(step)
            if not ok:
                all_steps_ok = False

        trace_id = str(item.get("trace_id") or item.get("trajectory_id") or item.get("id") or f"ghost-{len(results)}")
        session_id = str(item.get("session_id") or item.get("conversation_id") or trace_id)
        workflow_name = str(item.get("workflow_name") or item.get("plan_id") or "ghost_workflow")
        raw_verified = item.get("verified")
        raw_status = str(item.get("status") or "").strip().lower()
        trace_status_ok = (raw_status in _POSITIVE_STEP_STATUSES) if raw_status else True
        verified = (raw_verified is not False) and trace_status_ok and all_steps_ok and len(steps) > 0

        label = labels.get(session_id) or labels.get(trace_id)
        if label is not None:
            if label.rolled_back or not label.verified or not label.succeeded:
                verified = False
            elif all_steps_ok and len(steps) > 0 and raw_verified is not False:
                verified = True

        if require_verified and (not verified or not steps or not all_steps_ok):
            continue

        results.append(
            ActionTrajectory(
                trajectory_id=trace_id,
                workflow_name=workflow_name,
                steps=steps,
                inputs=copy.deepcopy(dict(item.get("inputs") or {})),
                outputs=copy.deepcopy(dict(item.get("outputs") or {})),
                verified=verified,
                provenance=str(item.get("provenance") or "live_execution"),
                source_tier=str(item.get("source_tier") or "system2_llm"),
                session_id=session_id,
                total_latency_ms=sum(s.latency_ms for s in steps),
                total_tokens=sum(s.tokens_used for s in steps),
                timestamp_utc=str(item.get("timestamp_utc") or item.get("ts_utc") or _utc_now_iso()),
                metadata=copy.deepcopy(dict(item.get("metadata") or {"source": "ghost_trace_v2"})),
            )
        )
    return results


def ingest_cognitive_traces(
    source: Path | str | Sequence[Mapping[str, Any]],
    *,
    outcome_labels: Mapping[str, OutcomeLabel] | Path | str | Sequence[Any] | None = None,
    require_verified: bool = True,
    min_steps: int = 2,
    max_events: int | None = None,
) -> list[ActionTrajectory]:
    """Ingest ``cognitive_traces.jsonl`` (schema 1.0 & 2.0) or in-memory events."""
    labels = _normalize_outcome_labels(outcome_labels)
    events: list[Mapping[str, Any]] = []

    if isinstance(source, (Path, str)):
        path = Path(source)
        if not path.is_file():
            return []
        for idx, item in enumerate(_read_json_or_jsonl(path)):
            if max_events is not None and idx >= max_events:
                break
            if isinstance(item, Mapping):
                events.append(item)
    elif isinstance(source, Sequence) and not isinstance(source, (bytes, bytearray)):
        for idx, item in enumerate(source):
            if max_events is not None and idx >= max_events:
                break
            if isinstance(item, Mapping):
                events.append(item)

    grouped: dict[str, list[Mapping[str, Any]]] = defaultdict(list)
    for ev in events:
        sid = str(ev.get("session_id") or ev.get("conversation_id") or "").strip()
        if not sid:
            continue
        grouped[sid].append(ev)

    trajectories: list[ActionTrajectory] = []
    for sid in sorted(grouped.keys()):
        session_events = grouped[sid]
        # Deduplicate PreToolUse/PostToolUse pairs by matching signature/tool/fingerprint.
        deduped: list[dict[str, Any]] = []
        pending_pre: dict[tuple[str, str, str], int] = {}

        for ev in session_events:
            ev_type = str(ev.get("event_type") or "").strip()
            tool_name = str(ev.get("tool_name") or ev.get("tool") or "cli").strip()
            signature = str(ev.get("signature") or tool_name).strip()
            fp = str(ev.get("fingerprint") or "").strip()
            key = (tool_name, signature, fp)
            if ev_type == "PreToolUse":
                pending_pre[key] = len(deduped)
                deduped.append(dict(ev))
            elif ev_type == "PostToolUse" and key in pending_pre:
                pre_idx = pending_pre.pop(key)
                merged = dict(deduped[pre_idx])
                merged.update(ev)
                deduped[pre_idx] = merged
            else:
                deduped.append(dict(ev))

        if len(deduped) < min_steps:
            continue

        steps: list[TrajectoryStep] = []
        any_explicit_failure = False
        all_steps_positively_ok = True

        for idx, ev in enumerate(deduped):
            tool_name = str(ev.get("tool_name") or ev.get("tool") or "cli").strip()
            signature = str(ev.get("signature") or tool_name).strip()
            cwd_rel = str(ev.get("cwd_rel") or ".")
            skeleton = str(ev.get("command_skeleton") or "")
            raw_argv = ev.get("argv_template")
            if isinstance(raw_argv, (list, tuple)) and raw_argv:
                argv = [str(a) for a in raw_argv]
            elif skeleton:
                argv = skeleton.split()
            else:
                argv = [tool_name, signature]

            exit_code = ev.get("exit_code")
            raw_status = str(ev.get("status") or "").strip().lower()
            duration_ms = float(ev.get("duration_ms") or 0.0)

            step_explicit_fail = (
                (type(exit_code) is int and exit_code != 0)
                or raw_status in _NEGATIVE_STEP_STATUSES
            )
            step_positive_ok = (
                (type(exit_code) is int and exit_code == 0)
                or raw_status in _POSITIVE_STEP_STATUSES
            )
            if step_explicit_fail:
                any_explicit_failure = True
            if not step_positive_ok:
                all_steps_positively_ok = False

            expected_exit = exit_code if type(exit_code) is int else 0
            params: dict[str, Any] = {
                "tool_name": tool_name,
                "signature": signature,
                "cwd_rel": cwd_rel,
            }
            if skeleton:
                params["command_skeleton"] = skeleton
            if isinstance(raw_argv, (list, tuple)) and raw_argv:
                params["argv_template"] = [str(a) for a in raw_argv]
            if ev.get("fingerprint"):
                params["fingerprint"] = str(ev["fingerprint"])

            steps.append(
                TrajectoryStep(
                    step_index=idx,
                    modality="cli",
                    action="exec",
                    params=params,
                    cli_anchor=CliAnchor(
                        argv=argv,
                        cwd_pattern=cwd_rel,
                        expected_exit_code=expected_exit,
                    ),
                    latency_ms=duration_ms,
                    tokens_used=0,
                    succeeded=not step_explicit_fail,
                    metadata={
                        "source": "cognitive_traces",
                        "schema_version": str(ev.get("schema_version") or "1.0"),
                        "event_type": str(ev.get("event_type") or ""),
                    },
                )
            )

        label = labels.get(sid)
        if label is not None:
            if label.rolled_back or not label.verified or not label.succeeded:
                verified = False
            elif any_explicit_failure:
                verified = False
            else:
                verified = True
        else:
            verified = all_steps_positively_ok and not any_explicit_failure

        if require_verified and not verified:
            continue

        workflow_sig = "_".join(
            _slugify(str(s.params.get("tool_name") or s.action)) for s in steps[:3]
        )
        trajectories.append(
            ActionTrajectory(
                trajectory_id=f"cog-{sid}",
                workflow_name=f"cognitive-{workflow_sig or 'workflow'}",
                steps=steps,
                inputs={},
                outputs={},
                verified=verified,
                provenance="live_execution",
                source_tier="system2_llm",
                session_id=sid,
                total_latency_ms=sum(s.latency_ms for s in steps),
                total_tokens=0,
                timestamp_utc=str(session_events[0].get("ts_utc") or _utc_now_iso()),
                metadata={"source": "cognitive_traces", "event_count": len(session_events)},
            )
        )

    return trajectories


def ingest_multi_source_traces(
    *,
    ghost_traces: Sequence[Any] | Any = (),
    cognitive_traces: Sequence[Any] | Path | str = (),
    trajectories: Sequence[ActionTrajectory] = (),
    outcome_labels: Mapping[str, OutcomeLabel] | Path | str | Sequence[Any] | None = None,
    require_verified: bool = True,
) -> list[ActionTrajectory]:
    """Unify GhostTraceV2, cognitive_traces, and direct ``ActionTrajectory`` lists."""
    labels = _normalize_outcome_labels(outcome_labels)
    unified: list[ActionTrajectory] = []

    if ghost_traces:
        unified.extend(
            ingest_ghost_trace_v2(
                ghost_traces,
                outcome_labels=labels,
                require_verified=require_verified,
            )
        )

    if cognitive_traces:
        if isinstance(cognitive_traces, (Path, str)):
            unified.extend(
                ingest_cognitive_traces(
                    cognitive_traces,
                    outcome_labels=labels,
                    require_verified=require_verified,
                )
            )
        elif isinstance(cognitive_traces, Sequence) and not isinstance(cognitive_traces, (bytes, bytearray)):
            if all(isinstance(x, (Path, str)) for x in cognitive_traces):
                for p in cognitive_traces:
                    unified.extend(
                        ingest_cognitive_traces(
                            p,
                            outcome_labels=labels,
                            require_verified=require_verified,
                        )
                    )
            else:
                unified.extend(
                    ingest_cognitive_traces(
                        cognitive_traces,  # type: ignore[arg-type]
                        outcome_labels=labels,
                        require_verified=require_verified,
                    )
                )

    for traj in trajectories:
        copy_traj = copy.deepcopy(traj)
        sid = copy_traj.session_id or copy_traj.trajectory_id
        label = labels.get(sid)
        if label is not None:
            if label.rolled_back or not label.verified or not label.succeeded:
                copy_traj.verified = False
        if require_verified and not copy_traj.is_verified_deterministic():
            continue
        unified.append(copy_traj)

    return unified


# ---------------------------------------------------------------------------
# Fail-Closed Tier-B Safety Gate
# ---------------------------------------------------------------------------


def check_tier_b_compilation_safety(step: TrajectoryStep) -> tuple[bool, str]:
    """Fail-closed check returning ``(blocked, reason)`` for Tier-B / unsafe steps."""
    blocked, reason = is_tier_b_blocked_step(step)
    if blocked:
        return True, reason

    combined = " | ".join(_step_to_raw_fragments(step))

    login_match = _LOGIN_CREDENTIAL_RE.search(combined)
    if login_match is not None:
        return True, f"tier_b_login_or_credential:{login_match.group(0).lower()}"

    ext_match = _EXTERNAL_POST_RE.search(combined)
    if ext_match is not None:
        return True, f"tier_b_external_post_or_message:{ext_match.group(0).lower()}"

    for pattern, sec_reason in _SECRET_PATTERN_SPECS:
        if pattern.search(combined):
            return True, sec_reason

    if _HOST_HOME_PATH_RE.search(combined):
        return True, "unredacted_host_user_path"

    return False, ""


def assert_trajectory_compilation_safe(trajectory: ActionTrajectory) -> None:
    """Raise :class:`TierBCompilationBlockedError` if any step fails safety gating."""
    for step in trajectory.steps:
        blocked, reason = check_tier_b_compilation_safety(step)
        if blocked:
            raise TierBCompilationBlockedError(
                f"Trajectory '{trajectory.trajectory_id}' step {step.step_index} blocked by Tier-B gate: {reason}"
            )


# ---------------------------------------------------------------------------
# Motif Factoring (Zero Invented Caps; Cycle-Only Guard)
# ---------------------------------------------------------------------------


def _step_sig_key(step: TrajectoryStep) -> str:
    return _canonical_json(step.structural_signature())


def factor_repeated_motifs(
    clusters: Sequence[TrajectoryCluster],
    *,
    min_motif_len: int = 2,
    min_motif_occurrences: int = 2,
) -> tuple[dict[str, FactoredSubPlaybook], list[list[TrajectoryStep]]]:
    """Factor recurring contiguous multi-step motifs into sealed sub-playbooks.

    Returns ``(subplaybooks_by_id, factored_step_lists_per_cluster)``.
    Zero artificial caps on motif count, playbook count, or recursion depth
    (uses ``max_recursion_depth=None`` on factored ``SubPlaybookAnchor``s and
    verifies acyclicity via :func:`detect_call_graph_cycles`).
    """
    if min_motif_len < 2:
        raise CerebellumError(f"min_motif_len must be >= 2, got {min_motif_len!r}")
    if min_motif_occurrences < 2:
        raise CerebellumError(f"min_motif_occurrences must be >= 2, got {min_motif_occurrences!r}")

    cluster_steps: list[list[TrajectoryStep]] = []
    for cluster in clusters:
        if cluster.trajectories:
            _inferred_params, _var_fields, template_steps, _invariant_count = (
                _analyze_cluster_parametrization(cluster.trajectories)
            )
            cluster_steps.append([copy.deepcopy(s) for s in template_steps])
        else:
            cluster_steps.append([])
    subplaybooks: dict[str, FactoredSubPlaybook] = {}

    while True:
        # Count non-overlapping occurrences of contiguous motifs of length >= min_motif_len.
        motif_positions: dict[tuple[str, ...], list[tuple[int, int]]] = defaultdict(list)
        motif_sample_steps: dict[tuple[str, ...], list[TrajectoryStep]] = {}

        for c_idx, steps in enumerate(cluster_steps):
            n = len(steps)
            if n < min_motif_len:
                continue
            keys = [_step_sig_key(s) for s in steps]
            for length in range(min_motif_len, n + 1):
                last_end: dict[tuple[str, ...], int] = {}
                for start in range(0, n - length + 1):
                    # Skip sub-sequences that are already a single smartscript invoke to the same motif.
                    sub = steps[start : start + length]
                    if all(s.modality == "smartscript" and s.action == "invoke" for s in sub):
                        continue
                    key = tuple(keys[start : start + length])
                    if last_end.get(key, -1) > start:
                        continue
                    last_end[key] = start + length
                    motif_positions[key].append((c_idx, start))
                    if key not in motif_sample_steps:
                        motif_sample_steps[key] = [copy.deepcopy(s) for s in sub]

        candidates = [
            (key, positions)
            for key, positions in motif_positions.items()
            if len(positions) >= min_motif_occurrences
        ]
        if not candidates:
            break

        # Choose motif maximizing saved steps: (length - 1) * occurrences, then length, then deterministic key.
        best_key, best_positions = max(
            candidates,
            key=lambda item: ((len(item[0]) - 1) * len(item[1]), len(item[0]), len(item[1]), item[0]),
        )
        motif_len = len(best_key)
        sample_steps = motif_sample_steps[best_key]
        for idx, s in enumerate(sample_steps):
            s.step_index = idx

        motif_hash = _sha256_hex(_canonical_json(list(best_key)))[:12]
        sp_id = f"sub-motif-{motif_hash}"
        counter = 2
        while sp_id in subplaybooks:
            sp_id = f"sub-motif-{motif_hash}-{counter}"
            counter += 1

        inferred_schema = _infer_step_input_specs(sample_steps)
        sp = FactoredSubPlaybook(
            playbook_id=sp_id,
            workflow_name=f"motif_{motif_hash}",
            version=1,
            input_schema=inferred_schema,
            steps=sample_steps,
            support_count=len(best_positions),
        ).seal()
        subplaybooks[sp_id] = sp

        # Replace non-overlapping occurrences from right to left per cluster.
        by_cluster: dict[int, list[int]] = defaultdict(list)
        for c_idx, start in best_positions:
            by_cluster[c_idx].append(start)

        for c_idx, starts in by_cluster.items():
            steps = cluster_steps[c_idx]
            for start in sorted(starts, reverse=True):
                if start + motif_len > len(steps):
                    continue
                current_keys = tuple(_step_sig_key(s) for s in steps[start : start + motif_len])
                if current_keys != best_key:
                    continue
                bindings: dict[str, Any] = {
                    spec.name: f"{{{{{spec.name}}}}}" for spec in sp.input_schema
                }
                invoke_step = TrajectoryStep(
                    step_index=start,
                    modality="smartscript",
                    action="invoke",
                    params={"sub_playbook_id": sp.playbook_id},
                    sub_playbook_anchor=SubPlaybookAnchor(
                        target_playbook_id=sp.playbook_id,
                        target_sha256=sp.dag_sha256,
                        input_bindings=bindings,
                        max_recursion_depth=None,
                    ),
                    succeeded=True,
                    metadata={"factored_motif_len": motif_len},
                )
                steps[start : start + motif_len] = [invoke_step]

            for idx, s in enumerate(steps):
                s.step_index = idx

    # Verify call-graph acyclicity.
    edges: dict[str, list[str]] = {}
    for sp_id, sp in subplaybooks.items():
        edges[sp_id] = [
            s.sub_playbook_anchor.target_playbook_id
            for s in sp.steps
            if s.sub_playbook_anchor is not None
        ]
    cycles = detect_call_graph_cycles(edges)
    if cycles:
        raise SubPlaybookCycleError(cycles[0])

    return subplaybooks, cluster_steps


# ---------------------------------------------------------------------------
# UI-TARS-2 Hybrid GUI+CLI+FS Action-Space Demotion Compiler (#2144)
# ---------------------------------------------------------------------------

_SHELL_META_RE = re.compile(r"(?:;|&&|\|\||\||`|\$\(|>>?|<<?|\n|\r)")

_SAFE_CLI_ALLOWLIST: frozenset[str] = frozenset(
    {
        "git",
        "pytest",
        "python",
        "python3",
        "ruff",
        "mypy",
        "flake8",
        "black",
        "isort",
        "npm",
        "npx",
        "pnpm",
        "yarn",
        "node",
        "cargo",
        "rustc",
        "go",
        "make",
        "cmake",
        "gh",
        "ls",
        "dir",
        "cat",
        "head",
        "tail",
        "wc",
        "find",
        "rg",
        "grep",
        "echo",
        "pwd",
        "which",
        "where",
        "fractalpus",
        "uv",
        "pip",
        "poetry",
        "tsc",
        "eslint",
        "vitest",
        "jest",
    }
)

_UNSAFE_CLI_BINARIES: frozenset[str] = frozenset(
    {
        "rm",
        "rmdir",
        "del",
        "erase",
        "format",
        "mkfs",
        "dd",
        "fdisk",
        "shutdown",
        "reboot",
        "chmod",
        "chown",
        "sudo",
        "su",
        "curl",
        "wget",
        "powershell",
        "pwsh",
        "cmd",
        "bash",
        "sh",
        "zsh",
    }
)

_SAFE_GIT_SUBCOMMANDS: frozenset[str] = frozenset(
    {
        "status",
        "diff",
        "log",
        "add",
        "commit",
        "branch",
        "checkout",
        "switch",
        "show",
        "rev-parse",
        "stash",
        "tag",
    }
)

_SAFE_BRANCH_NAME_RE = re.compile(r"^[A-Za-z0-9._/{}-]+$")
_FORBIDDEN_FS_PATH_RE = re.compile(
    r"(?:^|[/\\])(?:\.env(?:\.[A-Za-z0-9_-]+)?|id_rsa(?:\.pub)?|credentials\.json|secrets|\.ssh|passwd|shadow)(?:$|[/\\])",
    re.IGNORECASE,
)

_BROWSER_APP_RE = re.compile(
    r"(?:chrome|chromium|msedge|edge|firefox|safari|brave|arc|browser)",
    re.IGNORECASE,
)
_TERMINAL_APP_RE = re.compile(
    r"(?:terminal|powershell|pwsh|bash|zsh|console|shell|iterm|wt\.exe|cmd\.exe|integrated\s*terminal)",
    re.IGNORECASE,
)
_GIT_PANEL_RE = re.compile(
    r"(?:source\s*control|\bgit\b|\bscm\b|git\s*panel|git\s*changes|staged\s*changes)",
    re.IGNORECASE,
)


@dataclass
class DemotionMatch:
    """Result of a single demotion rule matching a GUI step window."""

    rule_name: str
    start_index: int
    end_index: int
    demoted_step: TrajectoryStep
    original_steps_count: int
    target_modality: str
    target_action: str
    reason: str
    preserved_params: list[str] = field(default_factory=list)
    preserved_postconditions: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "rule_name": str(self.rule_name),
            "start_index": int(self.start_index),
            "end_index": int(self.end_index),
            "original_steps_count": int(self.original_steps_count),
            "target_modality": str(self.target_modality),
            "target_action": str(self.target_action),
            "reason": str(self.reason),
            "preserved_params": list(self.preserved_params),
            "preserved_postconditions": int(self.preserved_postconditions),
        }


@dataclass
class DemotionRule:
    """Self-contained cellular rule for demoting GUI sub-sequences to local_code."""

    name: str
    description: str
    target_modality: str
    matcher: Callable[[Sequence[TrajectoryStep], int, list[dict[str, Any]]], DemotionMatch | None]
    priority: int = 100


@dataclass
class DemotionReport:
    """Structured receipt emitted by :class:`ActionSpaceDemotionCompiler`."""

    demoted_sequences_count: int = 0
    demoted_steps_count: int = 0
    original_gui_steps_count: int = 0
    resulting_steps_count: int = 0
    demotion_ratio: float = 0.0
    demotion_rules_applied: list[str] = field(default_factory=list)
    demotion_receipts: list[dict[str, Any]] = field(default_factory=list)
    blocked_unsafe_demotions: list[dict[str, Any]] = field(default_factory=list)

    def to_dict(self) -> dict[str, Any]:
        return {
            "demoted_sequences_count": int(self.demoted_sequences_count),
            "demoted_steps_count": int(self.demoted_steps_count),
            "original_gui_steps_count": int(self.original_gui_steps_count),
            "resulting_steps_count": int(self.resulting_steps_count),
            "demotion_ratio": round(float(self.demotion_ratio), 6),
            "demotion_rules_applied": list(self.demotion_rules_applied),
            "demotion_receipts": copy.deepcopy(self.demotion_receipts),
            "blocked_unsafe_demotions": copy.deepcopy(self.blocked_unsafe_demotions),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DemotionReport:
        return cls(
            demoted_sequences_count=int(data.get("demoted_sequences_count", 0)),
            demoted_steps_count=int(data.get("demoted_steps_count", 0)),
            original_gui_steps_count=int(data.get("original_gui_steps_count", 0)),
            resulting_steps_count=int(data.get("resulting_steps_count", 0)),
            demotion_ratio=float(data.get("demotion_ratio", 0.0)),
            demotion_rules_applied=[str(r) for r in (data.get("demotion_rules_applied") or [])],
            demotion_receipts=copy.deepcopy(list(data.get("demotion_receipts") or [])),
            blocked_unsafe_demotions=copy.deepcopy(list(data.get("blocked_unsafe_demotions") or [])),
        )


def _step_text_blob(step: TrajectoryStep) -> str:
    parts: list[str] = [step.modality, step.action]
    if step.desktop_anchor is not None:
        parts.extend(
            [
                step.desktop_anchor.window_title_pattern,
                step.desktop_anchor.process_name,
                step.desktop_anchor.app_id,
                step.desktop_anchor.uia_automation_id,
                step.desktop_anchor.uia_name,
                step.desktop_anchor.uia_control_type,
                " ".join(step.desktop_anchor.uia_path),
            ]
        )
    if step.browser_anchor is not None:
        parts.extend(
            [
                step.browser_anchor.url_pattern,
                step.browser_anchor.css_selector,
                step.browser_anchor.ax_role,
                step.browser_anchor.ax_name,
                step.browser_anchor.data_testid,
            ]
        )
    for key in ("keys", "hotkey", "key", "target", "label", "panel", "dialog", "intent"):
        val = step.params.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
    return " ".join(p for p in parts if p).strip()


def _hotkey_norm(step: TrajectoryStep) -> str:
    if step.action != "hotkey":
        return ""
    raw = step.params.get("keys") or step.params.get("hotkey") or step.params.get("key") or ""
    if isinstance(raw, (list, tuple)):
        return "+".join(str(x).strip().lower() for x in raw if str(x).strip())
    return re.sub(r"\s+", "", str(raw).strip().lower())


def _is_enter_confirm_step(step: TrajectoryStep) -> bool:
    if step.modality != "desktop":
        return False
    if step.action == "hotkey" and _hotkey_norm(step) in {"enter", "return"}:
        return True
    if step.action == "click":
        blob = _step_text_blob(step).lower()
        return any(tok in blob for tok in ("open", "save", "ok", "confirm", "submit", "choose", "select folder"))
    return False


def _validate_safe_fs_path(raw_path: str) -> tuple[bool, str, str]:
    """Validate and normalize a filesystem path for demoted FS nodes."""
    if not isinstance(raw_path, str):
        return False, "", "non_string_path"
    cleaned = raw_path.strip()
    if not cleaned:
        return False, "", "empty_path"
    if "\x00" in cleaned:
        return False, "", "null_byte_in_path"
    if _SHELL_META_RE.search(cleaned):
        return False, "", "shell_metachar_in_path"

    normalized = cleaned.replace("\\", "/")
    segments = [seg for seg in normalized.split("/") if seg]
    if any(seg == ".." for seg in segments) or ".." in normalized:
        return False, "", "path_traversal_blocked"
    if _FORBIDDEN_FS_PATH_RE.search(normalized):
        return False, "", "forbidden_secret_path"
    for pattern, reason in _SECRET_PATTERN_SPECS:
        if pattern.search(normalized):
            return False, "", reason
    if _HOST_HOME_PATH_RE.search(normalized):
        return False, "", "unredacted_host_user_path"

    # Collapse duplicate slashes while preserving template tokens like {{path}}.
    collapsed = re.sub(r"/{2,}", "/", normalized)
    return True, collapsed, ""


def _validate_safe_cli_argv(raw_command: str) -> tuple[bool, list[str], str]:
    """Strictly tokenize and validate a CLI command for demotion (fail-closed)."""
    if not isinstance(raw_command, str) or not raw_command.strip():
        return False, [], "empty_command"
    cmd = raw_command.strip()
    if _SHELL_META_RE.search(cmd):
        return False, [], "shell_injection_metachar_blocked"
    for pattern, reason in _SECRET_PATTERN_SPECS:
        if pattern.search(cmd):
            return False, [], reason
    if _HOST_HOME_PATH_RE.search(cmd):
        return False, [], "unredacted_host_user_path"

    try:
        argv = shlex.split(cmd, posix=True)
    except ValueError:
        return False, [], "unbalanced_shell_quotes"
    if not argv:
        return False, [], "empty_argv"

    binary = Path(argv[0]).name.lower()
    if binary.endswith(".exe"):
        binary = binary[:-4]
    if binary in _UNSAFE_CLI_BINARIES:
        return False, [], f"destructive_or_unsafe_binary:{binary}"
    if binary not in _SAFE_CLI_ALLOWLIST:
        return False, [], f"unlisted_cli_binary:{binary}"

    lower_args = [a.lower() for a in argv[1:]]
    if "--no-verify" in lower_args:
        return False, [], "hook_bypass_no_verify"

    for arg in argv[1:]:
        if _FORBIDDEN_FS_PATH_RE.search(arg.replace("\\", "/")):
            return False, [], "forbidden_secret_path_in_argv"
        if ".." in arg.replace("\\", "/").split("/"):
            return False, [], "path_traversal_in_argv"

    if binary == "git":
        if len(argv) < 2:
            return False, [], "incomplete_git_command"
        subcmd = argv[1].lower()
        if subcmd not in _SAFE_GIT_SUBCOMMANDS:
            return False, [], f"disallowed_git_subcommand:{subcmd}"
        if any(flag in {"-f", "--force", "--force-with-lease", "--hard"} for flag in lower_args):
            return False, [], "destructive_git_flag_blocked"
        if subcmd == "clean" or (subcmd == "reset" and "--hard" in lower_args):
            return False, [], "destructive_git_command_blocked"

    if binary in {"python", "python3"} and ("-c" in lower_args):
        return False, [], "inline_code_execution_blocked"
    if binary == "node" and ("-e" in lower_args or "--eval" in lower_args):
        return False, [], "inline_code_execution_blocked"

    return True, argv, ""


def _merge_demoted_contracts(
    original_steps: Sequence[TrajectoryStep],
    demoted_step: TrajectoryStep,
    *,
    rule_name: str,
) -> tuple[bool, TrajectoryStep, list[str], str]:
    """Preserve postconditions, expected outputs, and {{param}} vars on demoted step."""
    orig_vars: set[str] = set()
    merged_expected: dict[str, Any] = {}
    merged_outputs: dict[str, Any] = {}
    merged_post: list[SkillCondition] = []
    seen_post: set[tuple[str, str, str]] = set()

    for orig in original_steps:
        orig_vars.update(_extract_template_vars_from_step(orig))
        merged_expected.update(copy.deepcopy(orig.expected_outputs))
        merged_outputs.update(copy.deepcopy(orig.outputs))
        for cond in orig.postconditions:
            key = (cond.name, cond.field_path, cond.operator)
            if key not in seen_post:
                seen_post.add(key)
                merged_post.append(copy.deepcopy(cond))

    demoted_vars = _extract_template_vars_from_step(demoted_step)
    missing_vars = sorted(orig_vars - demoted_vars)
    if missing_vars:
        return False, demoted_step, [], f"lost_template_vars:{','.join(missing_vars)}"

    demoted_step.expected_outputs = {**merged_expected, **demoted_step.expected_outputs}
    demoted_step.outputs = {**merged_outputs, **demoted_step.outputs}
    existing_post = {(c.name, c.field_path, c.operator) for c in demoted_step.postconditions}
    for cond in merged_post:
        key = (cond.name, cond.field_path, cond.operator)
        if key not in existing_post:
            demoted_step.postconditions.append(cond)
            existing_post.add(key)

    demoted_step.metadata["demotion"] = {
        "rule": rule_name,
        "original_step_count": len(original_steps),
        "original_modalities": [s.modality for s in original_steps],
        "original_actions": [s.action for s in original_steps],
    }
    demoted_step.metadata["execution_tier"] = TIER_LOCAL_CODE
    demoted_step.succeeded = all(s.succeeded for s in original_steps)
    demoted_step.latency_ms = min(
        1.0,
        sum(float(s.latency_ms or 0.0) for s in original_steps),
    )
    demoted_step.tokens_used = 0
    return True, demoted_step, sorted(demoted_vars), ""


def _rule_file_dialog_to_fs(
    steps: Sequence[TrajectoryStep],
    idx: int,
    blocked: list[dict[str, Any]],
) -> DemotionMatch | None:
    """Demote File Open/Save/List/Stat GUI dialog sequences to deterministic ``fs`` ops."""
    step = steps[idx]
    if step.modality != "desktop":
        return None

    blob = _step_text_blob(step).lower()
    hk = _hotkey_norm(step)

    fs_action: str | None = None
    if hk in {"ctrl+o", "cmd+o"} or any(k in blob for k in ("open file", "file_open", "file->open", "open dialog")):
        fs_action = "fs_read"
    elif hk in {"ctrl+s", "cmd+s"} or any(k in blob for k in ("save file", "save as", "file_save", "file->save")):
        fs_action = "fs_write"
    elif any(k in blob for k in ("choose directory", "select folder", "open folder", "list directory", "dir_picker")):
        fs_action = "fs_list"
    elif any(k in blob for k in ("file properties", "file stat", "file info")):
        fs_action = "fs_stat"
    elif step.action == "click" and "file" in blob and idx + 1 < len(steps):
        nxt_blob = _step_text_blob(steps[idx + 1]).lower()
        if "open" in nxt_blob:
            fs_action = "fs_read"
        elif "save" in nxt_blob:
            fs_action = "fs_write"
        elif "folder" in nxt_blob or "directory" in nxt_blob:
            fs_action = "fs_list"

    if fs_action is None:
        return None

    # Locate typed path (either in current step or within next 2 steps).
    cursor = idx + 1
    raw_path = str(step.params.get("path") or step.params.get("file_path") or "").strip()
    content_val = step.params.get("content")
    source_var = step.params.get("source_var")

    if not raw_path and cursor < len(steps) and steps[cursor].modality == "desktop" and steps[cursor].action == "click":
        sub_blob = _step_text_blob(steps[cursor]).lower()
        if any(k in sub_blob for k in ("open", "save", "folder", "directory", "path", "filename")):
            cursor += 1

    if not raw_path and cursor < len(steps) and steps[cursor].modality == "desktop" and steps[cursor].action == "type":
        raw_path = str(
            steps[cursor].params.get("text")
            or steps[cursor].params.get("path")
            or steps[cursor].params.get("file_path")
            or ""
        ).strip()
        if content_val is None:
            content_val = steps[cursor].params.get("content")
        if source_var is None:
            source_var = steps[cursor].params.get("source_var")
        cursor += 1

    if cursor < len(steps) and _is_enter_confirm_step(steps[cursor]):
        if content_val is None:
            content_val = steps[cursor].params.get("content")
        cursor += 1

    if not raw_path:
        return None

    # Fail-closed for fs_write if no explicit content/source_var is attached.
    if fs_action == "fs_write" and content_val is None and source_var is None:
        return None

    safe_ok, norm_path, err = _validate_safe_fs_path(raw_path)
    if not safe_ok:
        blocked.append(
            {
                "rule_name": "file_dialog_to_fs",
                "start_index": idx,
                "end_index": cursor,
                "reason": err,
            }
        )
        return None

    params: dict[str, Any] = {"path": norm_path}
    if fs_action == "fs_write":
        if content_val is not None:
            params["content"] = content_val
        if source_var is not None:
            params["source_var"] = source_var

    demoted = TrajectoryStep(
        step_index=idx,
        modality="fs",
        action=fs_action,
        params=params,
        metadata={"demoted_from": "file_dialog_to_fs"},
    )
    return DemotionMatch(
        rule_name="file_dialog_to_fs",
        start_index=idx,
        end_index=cursor,
        demoted_step=demoted,
        original_steps_count=cursor - idx,
        target_modality="fs",
        target_action=fs_action,
        reason=f"demoted {cursor - idx}-step file dialog sequence to deterministic {fs_action}",
    )


def _rule_git_gui_to_cli(
    steps: Sequence[TrajectoryStep],
    idx: int,
    blocked: list[dict[str, Any]],
) -> DemotionMatch | None:
    """Demote IDE Source Control / Git GUI panel clicks to deterministic local git CLI."""
    step = steps[idx]
    if step.modality != "desktop":
        return None

    blob = _step_text_blob(step)
    if not _GIT_PANEL_RE.search(blob):
        return None

    blob_l = blob.lower()
    cwd = str(step.params.get("cwd") or step.params.get("repo_path") or ".")

    # Fail-closed block on destructive git GUI actions.
    if any(
        bad in blob_l
        for bad in ("force push", "force-push", "push --force", "reset --hard", "hard reset", "clean -f", "--no-verify")
    ):
        blocked.append(
            {
                "rule_name": "git_gui_to_cli",
                "start_index": idx,
                "end_index": idx + 1,
                "reason": "destructive_git_gui_action_blocked",
            }
        )
        return None

    cursor = idx + 1
    argv: list[str] | None = None

    if "status" in blob_l or "refresh changes" in blob_l:
        argv = ["git", "status", "--short"]
    elif "diff" in blob_l:
        path_val = str(step.params.get("path") or step.params.get("file_path") or "").strip()
        if path_val:
            ok_p, norm_p, err_p = _validate_safe_fs_path(path_val)
            if not ok_p:
                blocked.append({"rule_name": "git_gui_to_cli", "start_index": idx, "end_index": cursor, "reason": err_p})
                return None
            argv = ["git", "diff", "--", norm_p]
        else:
            argv = ["git", "diff"]
    elif "stage" in blob_l or "git add" in blob_l:
        path_val = str(step.params.get("path") or step.params.get("file_path") or "").strip()
        if path_val:
            ok_p, norm_p, err_p = _validate_safe_fs_path(path_val)
            if not ok_p:
                blocked.append({"rule_name": "git_gui_to_cli", "start_index": idx, "end_index": cursor, "reason": err_p})
                return None
            argv = ["git", "add", "--", norm_p]
        elif "all" in blob_l or "tracked" in blob_l:
            argv = ["git", "add", "-u"]
    elif "commit" in blob_l:
        msg = str(step.params.get("message") or step.params.get("commit_message") or "").strip()
        if not msg and cursor < len(steps) and steps[cursor].modality == "desktop" and steps[cursor].action == "type":
            msg = str(steps[cursor].params.get("text") or "").strip()
            cursor += 1
        if cursor < len(steps) and steps[cursor].modality == "desktop":
            nxt_l = _step_text_blob(steps[cursor]).lower()
            if _is_enter_confirm_step(steps[cursor]) or "commit" in nxt_l:
                cursor += 1
        if not msg:
            return None
        if "--no-verify" in msg.lower():
            blocked.append(
                {
                    "rule_name": "git_gui_to_cli",
                    "start_index": idx,
                    "end_index": cursor,
                    "reason": "hook_bypass_no_verify",
                }
            )
            return None
        argv = ["git", "commit", "-m", msg]
    elif "branch" in blob_l or "checkout" in blob_l or "switch" in blob_l:
        branch = str(step.params.get("branch") or "").strip()
        create = bool(step.params.get("create", False) or "create" in blob_l or "new branch" in blob_l)
        if not branch and cursor < len(steps) and steps[cursor].modality == "desktop" and steps[cursor].action == "type":
            branch = str(steps[cursor].params.get("text") or "").strip()
            cursor += 1
        if cursor < len(steps) and _is_enter_confirm_step(steps[cursor]):
            cursor += 1
        if not branch or branch.startswith("-") or not _SAFE_BRANCH_NAME_RE.fullmatch(branch):
            return None
        if "switch" in blob_l:
            argv = ["git", "switch", "-c", branch] if create else ["git", "switch", branch]
        else:
            argv = ["git", "checkout", "-b", branch] if create else ["git", "checkout", branch]
    elif "log" in blob_l or "history" in blob_l:
        argv = ["git", "log", "-n", "10", "--oneline"]

    if not argv:
        return None

    demoted = TrajectoryStep(
        step_index=idx,
        modality="cli",
        action="exec",
        params={"argv": list(argv), "cwd": cwd},
        cli_anchor=CliAnchor(argv=list(argv), cwd_pattern=cwd, expected_exit_code=0),
        metadata={"demoted_from": "git_gui_to_cli"},
    )
    return DemotionMatch(
        rule_name="git_gui_to_cli",
        start_index=idx,
        end_index=cursor,
        demoted_step=demoted,
        original_steps_count=cursor - idx,
        target_modality="cli",
        target_action="exec",
        reason=f"demoted {cursor - idx}-step Git GUI panel sequence to deterministic `{' '.join(argv[:2])}` CLI",
    )


def _rule_clipboard_relay_to_dataflow(
    steps: Sequence[TrajectoryStep],
    idx: int,
    blocked: list[dict[str, Any]],
) -> DemotionMatch | None:
    """Demote Focus-Source -> [Select-All] -> Copy -> Focus-Target -> Paste to direct dataflow."""
    if idx + 2 >= len(steps):
        return None
    s0 = steps[idx]
    if s0.modality != "desktop" or s0.action not in {"focus_window", "click"}:
        return None

    cursor = idx + 1
    # Optional Ctrl+A / Cmd+A select-all.
    if cursor < len(steps) and steps[cursor].modality == "desktop" and _hotkey_norm(steps[cursor]) in {"ctrl+a", "cmd+a"}:
        cursor += 1

    # Required Copy step (Ctrl+C / Cmd+C or click Copy).
    if cursor >= len(steps) or steps[cursor].modality != "desktop":
        return None
    copy_step = steps[cursor]
    is_copy = _hotkey_norm(copy_step) in {"ctrl+c", "cmd+c"} or (
        copy_step.action == "click" and "copy" in _step_text_blob(copy_step).lower()
    )
    if not is_copy:
        return None
    cursor += 1

    # Required Focus-Target step.
    if cursor >= len(steps) or steps[cursor].modality != "desktop" or steps[cursor].action not in {"focus_window", "click"}:
        return None
    target_step = steps[cursor]
    cursor += 1

    # Required Paste step (Ctrl+V / Cmd+V or click Paste).
    if cursor >= len(steps) or steps[cursor].modality != "desktop":
        return None
    paste_step = steps[cursor]
    is_paste = _hotkey_norm(paste_step) in {"ctrl+v", "cmd+v"} or (
        paste_step.action == "click" and "paste" in _step_text_blob(paste_step).lower()
    )
    if not is_paste:
        return None
    cursor += 1

    source_id = str(
        s0.params.get("source_path")
        or s0.params.get("source_var")
        or s0.params.get("target")
        or (s0.desktop_anchor.uia_name if s0.desktop_anchor else "")
        or (s0.desktop_anchor.window_title_pattern if s0.desktop_anchor else "")
    ).strip()
    target_id = str(
        target_step.params.get("target_path")
        or target_step.params.get("target_var")
        or target_step.params.get("target")
        or (target_step.desktop_anchor.uia_name if target_step.desktop_anchor else "")
        or (target_step.desktop_anchor.window_title_pattern if target_step.desktop_anchor else "")
    ).strip()
    if not source_id or not target_id:
        return None

    params: dict[str, Any] = {
        "source": source_id,
        "target": target_id,
        "binding_var": str(
            paste_step.params.get("binding_var")
            or copy_step.params.get("binding_var")
            or f"relay_{idx}"
        ),
    }
    if "source_path" in s0.params:
        ok_s, norm_s, err_s = _validate_safe_fs_path(str(s0.params["source_path"]))
        if not ok_s:
            blocked.append({"rule_name": "clipboard_relay_to_dataflow", "start_index": idx, "end_index": cursor, "reason": err_s})
            return None
        params["source_path"] = norm_s
    if "target_path" in target_step.params:
        ok_t, norm_t, err_t = _validate_safe_fs_path(str(target_step.params["target_path"]))
        if not ok_t:
            blocked.append({"rule_name": "clipboard_relay_to_dataflow", "start_index": idx, "end_index": cursor, "reason": err_t})
            return None
        params["target_path"] = norm_t

    demoted = TrajectoryStep(
        step_index=idx,
        modality="fs",
        action="data_transfer",
        params=params,
        metadata={"demoted_from": "clipboard_relay_to_dataflow"},
    )
    return DemotionMatch(
        rule_name="clipboard_relay_to_dataflow",
        start_index=idx,
        end_index=cursor,
        demoted_step=demoted,
        original_steps_count=cursor - idx,
        target_modality="fs",
        target_action="data_transfer",
        reason=f"demoted {cursor - idx}-step clipboard copy-paste relay to deterministic local data_transfer",
    )


def _rule_terminal_gui_to_cli(
    steps: Sequence[TrajectoryStep],
    idx: int,
    blocked: list[dict[str, Any]],
) -> DemotionMatch | None:
    """Demote Click Terminal Pane -> Type Safe Command -> Enter to deterministic CliAnchor."""
    if idx + 1 >= len(steps):
        return None
    s0 = steps[idx]
    if s0.modality != "desktop" or s0.action not in {"click", "focus_window"}:
        return None
    if not _TERMINAL_APP_RE.search(_step_text_blob(s0)):
        return None

    s1 = steps[idx + 1]
    if s1.modality != "desktop" or s1.action != "type":
        return None
    raw_cmd = str(s1.params.get("text") or s1.params.get("command") or "").strip()
    if not raw_cmd:
        return None

    cursor = idx + 2
    if cursor < len(steps) and _is_enter_confirm_step(steps[cursor]):
        cursor += 1

    ok_cmd, argv, err_cmd = _validate_safe_cli_argv(raw_cmd)
    if not ok_cmd:
        blocked.append(
            {
                "rule_name": "terminal_gui_to_cli",
                "start_index": idx,
                "end_index": cursor,
                "reason": err_cmd,
            }
        )
        return None

    cwd = str(s0.params.get("cwd") or s1.params.get("cwd") or ".")
    demoted = TrajectoryStep(
        step_index=idx,
        modality="cli",
        action="exec",
        params={"argv": list(argv), "cwd": cwd},
        cli_anchor=CliAnchor(argv=list(argv), cwd_pattern=cwd, expected_exit_code=0),
        metadata={"demoted_from": "terminal_gui_to_cli"},
    )
    return DemotionMatch(
        rule_name="terminal_gui_to_cli",
        start_index=idx,
        end_index=cursor,
        demoted_step=demoted,
        original_steps_count=cursor - idx,
        target_modality="cli",
        target_action="exec",
        reason=f"demoted {cursor - idx}-step terminal GUI sequence to deterministic CLI `{argv[0]}`",
    )


def _rule_browser_pixel_to_dom(
    steps: Sequence[TrajectoryStep],
    idx: int,
    blocked: list[dict[str, Any]],
) -> DemotionMatch | None:
    """Demote browser address-bar GUI typing or pixel clicks with DOM/ARIA metadata to BrowserAnchor."""
    step = steps[idx]
    if step.modality != "desktop":
        return None

    blob = _step_text_blob(step)
    blob_l = blob.lower()
    hk = _hotkey_norm(step)

    # Case A: Browser address bar / omnibox navigation sequence.
    is_url_bar = (
        hk in {"ctrl+l", "cmd+l"}
        or any(tok in blob_l for tok in ("address bar", "address_bar", "omnibox", "url bar", "url_bar", "location bar"))
    )
    if is_url_bar and idx + 1 < len(steps) and steps[idx + 1].modality == "desktop" and steps[idx + 1].action == "type":
        raw_url = str(steps[idx + 1].params.get("text") or steps[idx + 1].params.get("url") or "").strip()
        cursor = idx + 2
        if cursor < len(steps) and _is_enter_confirm_step(steps[cursor]):
            cursor += 1
        if not raw_url:
            return None
        if not (raw_url.startswith("https://") or raw_url.startswith("http://") or raw_url.startswith("{{")):
            blocked.append(
                {
                    "rule_name": "browser_pixel_to_dom",
                    "start_index": idx,
                    "end_index": cursor,
                    "reason": "unsafe_or_non_http_url_scheme",
                }
            )
            return None
        demoted = TrajectoryStep(
            step_index=idx,
            modality="browser",
            action="navigate",
            params={"url": raw_url},
            browser_anchor=BrowserAnchor(url_pattern=raw_url),
            metadata={"demoted_from": "browser_pixel_to_dom"},
        )
        return DemotionMatch(
            rule_name="browser_pixel_to_dom",
            start_index=idx,
            end_index=cursor,
            demoted_step=demoted,
            original_steps_count=cursor - idx,
            target_modality="browser",
            target_action="navigate",
            reason=f"demoted {cursor - idx}-step browser address-bar GUI sequence to deterministic browser navigate",
        )

    # Case B: Single pixel click inside a browser carrying recorded DOM/ARIA selector metadata.
    if step.action == "click" and _BROWSER_APP_RE.search(blob):
        css = str(step.params.get("css_selector") or step.metadata.get("css_selector") or "").strip()
        testid = str(step.params.get("data_testid") or step.metadata.get("data_testid") or "").strip()
        ax_role = str(step.params.get("ax_role") or step.metadata.get("ax_role") or "").strip()
        ax_name = str(step.params.get("ax_name") or step.metadata.get("ax_name") or "").strip()
        url_pat = str(step.params.get("url") or step.metadata.get("url_pattern") or "").strip()
        if css or testid or (ax_role and ax_name):
            demoted = TrajectoryStep(
                step_index=idx,
                modality="browser",
                action="click",
                params={k: v for k, v in step.params.items() if k not in {"x", "y", "bbox", "roi_norm_milli"}},
                browser_anchor=BrowserAnchor(
                    url_pattern=url_pat,
                    css_selector=css,
                    ax_role=ax_role,
                    ax_name=ax_name,
                    data_testid=testid,
                ),
                metadata={"demoted_from": "browser_pixel_to_dom"},
            )
            return DemotionMatch(
                rule_name="browser_pixel_to_dom",
                start_index=idx,
                end_index=idx + 1,
                demoted_step=demoted,
                original_steps_count=1,
                target_modality="browser",
                target_action="click",
                reason="demoted browser pixel-click to deterministic DOM/ARIA BrowserAnchor click",
            )

    return None


DEFAULT_DEMOTION_RULES: tuple[DemotionRule, ...] = (
    DemotionRule(
        name="file_dialog_to_fs",
        description="Demote GUI file-open/save/list/stat dialogs to deterministic fs local_code ops.",
        target_modality="fs",
        matcher=_rule_file_dialog_to_fs,
        priority=10,
    ),
    DemotionRule(
        name="git_gui_to_cli",
        description="Demote IDE Source Control / Git GUI clicks to deterministic local git CLI nodes.",
        target_modality="cli",
        matcher=_rule_git_gui_to_cli,
        priority=20,
    ),
    DemotionRule(
        name="clipboard_relay_to_dataflow",
        description="Demote copy-paste clipboard relay sequences to deterministic data_transfer nodes.",
        target_modality="fs",
        matcher=_rule_clipboard_relay_to_dataflow,
        priority=30,
    ),
    DemotionRule(
        name="terminal_gui_to_cli",
        description="Demote terminal-in-GUI typing sequences to strict allowlisted CliAnchor argv nodes.",
        target_modality="cli",
        matcher=_rule_terminal_gui_to_cli,
        priority=40,
    ),
    DemotionRule(
        name="browser_pixel_to_dom",
        description="Demote browser URL-bar typing and DOM-annotated pixel clicks to BrowserAnchor nodes.",
        target_modality="browser",
        matcher=_rule_browser_pixel_to_dom,
        priority=50,
    ),
)


class ActionSpaceDemotionCompiler:
    """Extensible UI-TARS-2 style GUI -> CLI/FS/DOM action-space demotion compiler.

    Fail-closed: enforces Tier-B safety before and after demotion, preserves all
    ``{{param}}`` template variables and postconditions, and leaves ambiguous or
    unsafe GUI sequences untouched.
    """

    def __init__(self, rules: Sequence[DemotionRule] | None = None) -> None:
        initial = list(DEFAULT_DEMOTION_RULES) if rules is None else list(rules)
        self._rules: list[DemotionRule] = sorted(initial, key=lambda r: (r.priority, r.name))

    @property
    def rules(self) -> tuple[DemotionRule, ...]:
        return tuple(self._rules)

    def register_rule(self, rule: DemotionRule) -> None:
        self._rules = [r for r in self._rules if r.name != rule.name]
        self._rules.append(rule)
        self._rules.sort(key=lambda r: (r.priority, r.name))

    def demote_steps(self, steps: Sequence[TrajectoryStep]) -> tuple[list[TrajectoryStep], DemotionReport]:
        orig_steps = [copy.deepcopy(s) for s in steps]
        original_gui_count = sum(1 for s in orig_steps if s.modality == "desktop")
        output_steps: list[TrajectoryStep] = []
        receipts: list[dict[str, Any]] = []
        rules_applied: list[str] = []
        blocked_unsafe: list[dict[str, Any]] = []
        demoted_steps_count = 0

        # Fail-closed trajectory-level Tier-B gate: if ANY step is Tier-B blocked,
        # refuse all demotions and leave the original sequence untouched.
        for s_idx, orig_s in enumerate(orig_steps):
            is_blk, blk_reason = check_tier_b_compilation_safety(orig_s)
            if is_blk:
                blocked_unsafe.append(
                    {
                        "rule_name": "trajectory_tier_b_gate",
                        "start_index": s_idx,
                        "end_index": s_idx + 1,
                        "reason": f"pre_demotion_tier_b:{blk_reason}",
                    }
                )
        if blocked_unsafe:
            return orig_steps, DemotionReport(
                demoted_sequences_count=0,
                demoted_steps_count=0,
                original_gui_steps_count=original_gui_count,
                resulting_steps_count=len(orig_steps),
                demotion_ratio=0.0,
                demotion_rules_applied=[],
                demotion_receipts=[],
                blocked_unsafe_demotions=blocked_unsafe,
            )

        idx = 0
        n = len(orig_steps)
        while idx < n:
            matched: DemotionMatch | None = None
            for rule in self._rules:
                candidate = rule.matcher(orig_steps, idx, blocked_unsafe)
                if candidate is None:
                    continue
                window = orig_steps[candidate.start_index : candidate.end_index]
                if not window:
                    continue

                # Pre-demotion Tier-B safety gate on every original step in window.
                pre_blocked_reason = ""
                for orig_s in window:
                    is_blk, blk_reason = check_tier_b_compilation_safety(orig_s)
                    if is_blk:
                        pre_blocked_reason = blk_reason
                        break
                if pre_blocked_reason:
                    blocked_unsafe.append(
                        {
                            "rule_name": rule.name,
                            "start_index": candidate.start_index,
                            "end_index": candidate.end_index,
                            "reason": f"pre_demotion_tier_b:{pre_blocked_reason}",
                        }
                    )
                    continue

                # Merge postconditions & verify zero lost {{param}} variables.
                ok_merge, merged_step, preserved_vars, merge_err = _merge_demoted_contracts(
                    window,
                    candidate.demoted_step,
                    rule_name=rule.name,
                )
                if not ok_merge:
                    blocked_unsafe.append(
                        {
                            "rule_name": rule.name,
                            "start_index": candidate.start_index,
                            "end_index": candidate.end_index,
                            "reason": merge_err,
                        }
                    )
                    continue

                # Post-demotion Tier-B safety gate on synthesized node.
                post_blk, post_reason = check_tier_b_compilation_safety(merged_step)
                if post_blk:
                    blocked_unsafe.append(
                        {
                            "rule_name": rule.name,
                            "start_index": candidate.start_index,
                            "end_index": candidate.end_index,
                            "reason": f"post_demotion_tier_b:{post_reason}",
                        }
                    )
                    continue

                candidate.demoted_step = merged_step
                candidate.preserved_params = preserved_vars
                candidate.preserved_postconditions = len(merged_step.postconditions)
                matched = candidate
                break

            if matched is not None:
                output_steps.append(matched.demoted_step)
                receipts.append(matched.to_dict())
                if matched.rule_name not in rules_applied:
                    rules_applied.append(matched.rule_name)
                demoted_steps_count += matched.original_steps_count
                idx = matched.end_index
            else:
                output_steps.append(orig_steps[idx])
                idx += 1

        for new_idx, step in enumerate(output_steps):
            step.step_index = new_idx

        ratio = (demoted_steps_count / original_gui_count) if original_gui_count > 0 else 0.0
        report = DemotionReport(
            demoted_sequences_count=len(receipts),
            demoted_steps_count=demoted_steps_count,
            original_gui_steps_count=original_gui_count,
            resulting_steps_count=len(output_steps),
            demotion_ratio=round(ratio, 6),
            demotion_rules_applied=rules_applied,
            demotion_receipts=receipts,
            blocked_unsafe_demotions=blocked_unsafe,
        )
        return output_steps, report

    def demote_trajectory(self, trajectory: ActionTrajectory) -> tuple[ActionTrajectory, DemotionReport]:
        demoted = copy.deepcopy(trajectory)
        new_steps, report = self.demote_steps(demoted.steps)
        demoted.steps = new_steps
        demoted.total_latency_ms = sum(float(s.latency_ms or 0.0) for s in new_steps)
        demoted.total_tokens = sum(int(s.tokens_used or 0) for s in new_steps)
        demoted.metadata["action_demotion"] = report.to_dict()
        return demoted, report


def demote_gui_trajectory(
    trajectory: ActionTrajectory,
    *,
    rules: Sequence[DemotionRule] | None = None,
) -> tuple[ActionTrajectory, DemotionReport]:
    """Convenience helper to demote eligible GUI sub-sequences in an ``ActionTrajectory``."""
    return ActionSpaceDemotionCompiler(rules=rules).demote_trajectory(trajectory)


# ---------------------------------------------------------------------------
# Demotion Equivalence Verification (Local Zero-Cost)
# ---------------------------------------------------------------------------

_EQ_EPHEMERAL_OUTPUT_KEYS: frozenset[str] = frozenset(
    {
        "elapsed_ms",
        "latency_ms",
        "duration_ms",
        "timestamp",
        "timestamp_utc",
        "started_at",
        "finished_at",
        "skipped_gui_step",
    }
)

_EQ_DESTRUCTIVE_CMD_RE = re.compile(
    r"(?:\brm\s+-[^\s]*r[^\s]*f|\brm\s+-[^\s]*f[^\s]*r|"
    r"\bgit\s+push\b[^\n]*--force|\bgit\s+push\b[^\n]*\s-f(?:\s|$)|"
    r"--no-verify|\bgit\s+reset\s+--hard|\brmdir\s+/s|"
    r"\bshutil\.rmtree|\bRemove-Item\b[^\n]*-Recurse|"
    r"\bdel\s+/[sqf]|\bformat\s+[A-Za-z]:|\bmkfs\b|\bdrop\s+table\b)",
    re.IGNORECASE,
)

_EQ_SHELL_INJECTION_RE = re.compile(r"(?:;|&&|\|\||\||`|\$\(|\n|\r|\x00)")


@dataclass
class DemotionEquivalenceReceipt:
    """Receipt proving (or refuting) observable equivalence of GUI vs demoted steps."""

    equivalent: bool
    execution_kind: str = EXECUTION_KIND_LOCAL
    workspace_dir: str = ""
    gui_steps_count: int = 0
    demoted_steps_count: int = 0
    gui_file_hashes: dict[str, str] = field(default_factory=dict)
    demoted_file_hashes: dict[str, str] = field(default_factory=dict)
    gui_dir_entries: list[str] = field(default_factory=list)
    demoted_dir_entries: list[str] = field(default_factory=list)
    gui_exit_codes: list[int] = field(default_factory=list)
    demoted_exit_codes: list[int] = field(default_factory=list)
    gui_outputs: list[dict[str, Any]] = field(default_factory=list)
    demoted_outputs: list[dict[str, Any]] = field(default_factory=list)
    postconditions_passed: bool = True
    blocked_reasons: list[str] = field(default_factory=list)
    mismatches: list[str] = field(default_factory=list)
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "equivalent": bool(self.equivalent),
            "execution_kind": str(self.execution_kind),
            "workspace_dir": str(self.workspace_dir),
            "gui_steps_count": int(self.gui_steps_count),
            "demoted_steps_count": int(self.demoted_steps_count),
            "gui_file_hashes": dict(self.gui_file_hashes),
            "demoted_file_hashes": dict(self.demoted_file_hashes),
            "gui_dir_entries": list(self.gui_dir_entries),
            "demoted_dir_entries": list(self.demoted_dir_entries),
            "gui_exit_codes": [int(c) for c in self.gui_exit_codes],
            "demoted_exit_codes": [int(c) for c in self.demoted_exit_codes],
            "gui_outputs": copy.deepcopy(self.gui_outputs),
            "demoted_outputs": copy.deepcopy(self.demoted_outputs),
            "postconditions_passed": bool(self.postconditions_passed),
            "blocked_reasons": list(self.blocked_reasons),
            "mismatches": list(self.mismatches),
            "elapsed_ms": float(self.elapsed_ms),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> DemotionEquivalenceReceipt:
        return cls(
            equivalent=bool(data.get("equivalent", False)),
            execution_kind=str(data.get("execution_kind", EXECUTION_KIND_LOCAL)),
            workspace_dir=str(data.get("workspace_dir", "")),
            gui_steps_count=int(data.get("gui_steps_count", 0)),
            demoted_steps_count=int(data.get("demoted_steps_count", 0)),
            gui_file_hashes={str(k): str(v) for k, v in (data.get("gui_file_hashes") or {}).items()},
            demoted_file_hashes={str(k): str(v) for k, v in (data.get("demoted_file_hashes") or {}).items()},
            gui_dir_entries=[str(x) for x in (data.get("gui_dir_entries") or [])],
            demoted_dir_entries=[str(x) for x in (data.get("demoted_dir_entries") or [])],
            gui_exit_codes=[int(c) for c in (data.get("gui_exit_codes") or [])],
            demoted_exit_codes=[int(c) for c in (data.get("demoted_exit_codes") or [])],
            gui_outputs=copy.deepcopy(list(data.get("gui_outputs") or [])),
            demoted_outputs=copy.deepcopy(list(data.get("demoted_outputs") or [])),
            postconditions_passed=bool(data.get("postconditions_passed", True)),
            blocked_reasons=[str(r) for r in (data.get("blocked_reasons") or [])],
            mismatches=[str(m) for m in (data.get("mismatches") or [])],
            elapsed_ms=float(data.get("elapsed_ms", 0.0)),
        )


def _snapshot_workspace(ws: Path) -> tuple[dict[str, str], list[str]]:
    """Compute sorted relative file SHA-256 hashes and directory entries (excluding .git)."""
    file_hashes: dict[str, str] = {}
    dir_entries: list[str] = []
    if not ws.exists():
        return file_hashes, dir_entries
    for root, dirs, files in os.walk(ws):
        dirs[:] = sorted(d for d in dirs if d != ".git")
        root_path = Path(root)
        rel_root = root_path.relative_to(ws)
        for dname in dirs:
            rel_d = (rel_root / dname).as_posix() if rel_root != Path(".") else dname
            dir_entries.append(f"{rel_d}/")
        for fname in sorted(files):
            fpath = root_path / fname
            rel_f = (rel_root / fname).as_posix() if rel_root != Path(".") else fname
            dir_entries.append(rel_f)
            try:
                digest = hashlib.sha256(fpath.read_bytes()).hexdigest()
                file_hashes[rel_f] = digest
            except OSError:
                file_hashes[rel_f] = "<unreadable>"
    dir_entries.sort()
    return file_hashes, dir_entries


def _strip_ephemeral_output(output: Mapping[str, Any]) -> dict[str, Any]:
    cleaned: dict[str, Any] = {}
    for k, v in output.items():
        ks = str(k)
        if ks in _EQ_EPHEMERAL_OUTPUT_KEYS:
            continue
        if isinstance(v, Mapping):
            cleaned[ks] = _strip_ephemeral_output(v)
        else:
            cleaned[ks] = copy.deepcopy(v)
    return cleaned


def _check_path_in_workspace(raw_path: str, workspace_dir: Path | None) -> list[str]:
    reasons: list[str] = []
    if "\x00" in raw_path:
        reasons.append("null_byte_in_path")
        return reasons
    if _EQ_SHELL_INJECTION_RE.search(raw_path):
        reasons.append("shell_injection_in_path")
    norm = raw_path.replace("\\", "/")
    segments = [seg for seg in norm.split("/") if seg]
    if any(seg == ".." for seg in segments):
        reasons.append(f"path_traversal:{norm}")
    if _FORBIDDEN_FS_PATH_RE.search(norm):
        reasons.append(f"secret_path:{norm}")
    for pat, pat_reason in _SECRET_PATTERN_SPECS:
        if pat.search(norm):
            reasons.append(f"secret_path:{pat_reason}")
    is_abs = Path(raw_path).is_absolute() or bool(re.match(r"^[A-Za-z]:[/\\]", raw_path))
    if is_abs and not raw_path.strip().startswith("{{"):
        if workspace_dir is None:
            reasons.append(f"absolute_path_escape:{norm}")
        else:
            try:
                Path(raw_path).resolve().relative_to(workspace_dir.resolve())
            except ValueError:
                reasons.append(f"absolute_path_escape:{norm}")
    return reasons


def _check_step_equivalence_safety(
    step: TrajectoryStep,
    workspace_dir: Path | None,
) -> list[str]:
    """Fail-closed safety checks before executing any step in equivalence verification."""
    reasons: list[str] = []
    is_blk, blk_reason = check_tier_b_compilation_safety(step)
    if is_blk:
        reasons.append(f"tier_b_blocked:{blk_reason}")

    # Explicit login/external-post check on step text blob as belt-and-suspenders.
    blob = _step_text_blob(step)
    if _LOGIN_CREDENTIAL_RE.search(blob):
        reasons.append("tier_b_login_or_credential")
    if _EXTERNAL_POST_RE.search(blob):
        reasons.append("tier_b_external_post")

    # Check paths in params and anchors.
    for key in ("path", "file_path", "source_path", "target_path", "cwd", "repo_path"):
        val = step.params.get(key)
        if isinstance(val, str) and val.strip() and not val.strip().startswith("{{"):
            reasons.extend(_check_path_in_workspace(val.strip(), workspace_dir))
    if step.cli_anchor is not None and step.cli_anchor.cwd_pattern:
        cwd_p = step.cli_anchor.cwd_pattern.strip()
        if cwd_p and cwd_p != "." and not cwd_p.startswith("{{"):
            reasons.extend(_check_path_in_workspace(cwd_p, workspace_dir))

    # Check commands / typed text / argv for injection, destructive ops, secret paths.
    cmd_candidates: list[str] = []
    if step.cli_anchor is not None and step.cli_anchor.argv:
        cmd_candidates.append(" ".join(str(a) for a in step.cli_anchor.argv))
        for arg in step.cli_anchor.argv:
            arg_s = str(arg)
            if _EQ_SHELL_INJECTION_RE.search(arg_s):
                reasons.append("shell_injection_in_argv")
            if arg_s.startswith("-") and arg_s.lower() == "--no-verify":
                reasons.append("destructive_command:hook_bypass_no_verify")
            if any(seg == ".." for seg in arg_s.replace("\\", "/").split("/")):
                reasons.append(f"path_traversal_in_argv:{arg_s}")
            if _FORBIDDEN_FS_PATH_RE.search(arg_s.replace("\\", "/")):
                reasons.append(f"secret_path_in_argv:{arg_s}")
    for key in ("command", "cmd"):
        val = step.params.get(key)
        if isinstance(val, str) and val.strip():
            cmd_candidates.append(val.strip())
    if step.modality == "desktop" and step.action == "type":
        typed = step.params.get("text")
        if isinstance(typed, str) and typed.strip():
            if _EQ_DESTRUCTIVE_CMD_RE.search(typed):
                reasons.append("destructive_command_in_typed_text")
            if _EQ_SHELL_INJECTION_RE.search(typed):
                reasons.append("shell_injection_in_typed_text")
            if _FORBIDDEN_FS_PATH_RE.search(typed.replace("\\", "/")):
                reasons.append(f"secret_path_in_typed_text:{typed}")
            if any(seg == ".." for seg in typed.replace("\\", "/").split("/")):
                reasons.append(f"path_traversal_in_typed_text:{typed}")
    argv_param = step.params.get("argv")
    if isinstance(argv_param, (list, tuple)):
        cmd_candidates.append(" ".join(str(a) for a in argv_param))
        for arg in argv_param:
            arg_s = str(arg)
            if _EQ_SHELL_INJECTION_RE.search(arg_s):
                reasons.append("shell_injection_in_argv")

    for cmd_s in cmd_candidates:
        if _EQ_DESTRUCTIVE_CMD_RE.search(cmd_s):
            reasons.append(f"destructive_command:{cmd_s[:80]}")
        if _EQ_SHELL_INJECTION_RE.search(cmd_s):
            reasons.append(f"shell_injection:{cmd_s[:80]}")
        if _FORBIDDEN_FS_PATH_RE.search(cmd_s.replace("\\", "/")):
            reasons.append("secret_path_in_command")

    # Deduplicate preserving order.
    deduped: list[str] = []
    seen: set[str] = set()
    for r in reasons:
        if r not in seen:
            seen.add(r)
            deduped.append(r)
    return deduped


def _resolve_safe_ws_path(ws: Path, raw_path: str) -> Path:
    """Resolve ``raw_path`` strictly inside ``ws``."""
    ws_resolved = ws.resolve()
    candidate = Path(raw_path)
    target = (candidate if candidate.is_absolute() else (ws_resolved / candidate)).resolve()
    try:
        target.relative_to(ws_resolved)
    except ValueError as exc:
        raise CerebellumError(f"Path escapes isolated workspace: {raw_path!r}") from exc
    return target


def _safe_run_argv(argv: list[str], cwd: Path) -> dict[str, Any]:
    try:
        proc = subprocess.run(
            argv,
            shell=False,
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        return {
            "exit_code": int(proc.returncode),
            "ok": proc.returncode == 0,
            "stdout": proc.stdout,
            "stderr": proc.stderr,
        }
    except Exception as exc:
        return {
            "exit_code": 1,
            "ok": False,
            "stdout": "",
            "stderr": f"{type(exc).__name__}: {exc}",
        }


def _default_safe_step_executor(step: TrajectoryStep, ws: Path) -> dict[str, Any]:
    """Built-in safe real FS/CLI executor for equivalence verification inside an isolated workspace."""
    if step.modality == "fs":
        action = step.action
        if action in {"fs_read", "fs_write", "fs_list", "fs_stat"}:
            raw_path = str(step.params.get("path") or step.params.get("file_path") or ".").strip()
            target = _resolve_safe_ws_path(ws, raw_path)
            rel = target.relative_to(ws.resolve()).as_posix()
            if action == "fs_read":
                if not target.is_file():
                    return {"exit_code": 1, "ok": False, "error": f"file_not_found:{rel}", "path": rel}
                data = target.read_bytes()
                return {
                    "exit_code": 0,
                    "ok": True,
                    "path": rel,
                    "size": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                    "content": data.decode("utf-8", errors="replace"),
                }
            if action == "fs_write":
                content = step.params.get("content")
                if content is None:
                    return {"exit_code": 1, "ok": False, "error": "missing_content", "path": rel}
                raw_bytes = content if isinstance(content, bytes) else str(content).encode("utf-8")
                target.parent.mkdir(parents=True, exist_ok=True)
                target.write_bytes(raw_bytes)
                return {
                    "exit_code": 0,
                    "ok": True,
                    "path": rel,
                    "bytes_written": len(raw_bytes),
                    "sha256": hashlib.sha256(raw_bytes).hexdigest(),
                }
            if action == "fs_list":
                if not target.is_dir():
                    return {"exit_code": 1, "ok": False, "error": f"dir_not_found:{rel}", "path": rel}
                entries = sorted(p.name for p in target.iterdir())
                return {"exit_code": 0, "ok": True, "path": rel, "entries": entries}
            # fs_stat
            if not target.exists():
                return {"exit_code": 1, "ok": False, "exists": False, "path": rel}
            st = target.stat()
            return {
                "exit_code": 0,
                "ok": True,
                "exists": True,
                "path": rel,
                "is_file": target.is_file(),
                "is_dir": target.is_dir(),
                "size": int(st.st_size),
            }
        if action == "data_transfer":
            src_raw = str(step.params.get("source_path") or "").strip()
            dst_raw = str(step.params.get("target_path") or "").strip()
            if src_raw and dst_raw:
                src_p = _resolve_safe_ws_path(ws, src_raw)
                dst_p = _resolve_safe_ws_path(ws, dst_raw)
                if not src_p.is_file():
                    return {"exit_code": 1, "ok": False, "error": f"source_not_found:{src_raw}"}
                dst_p.parent.mkdir(parents=True, exist_ok=True)
                data = src_p.read_bytes()
                dst_p.write_bytes(data)
                return {
                    "exit_code": 0,
                    "ok": True,
                    "bytes_transferred": len(data),
                    "sha256": hashlib.sha256(data).hexdigest(),
                }
            return {"exit_code": 0, "ok": True, "skipped_gui_step": True}

    if step.modality == "cli" and step.action == "exec":
        argv_raw = (
            step.cli_anchor.argv
            if (step.cli_anchor is not None and step.cli_anchor.argv)
            else step.params.get("argv")
        )
        if not isinstance(argv_raw, (list, tuple)) or not argv_raw:
            return {"exit_code": 1, "ok": False, "error": "missing_argv"}
        argv = [str(a) for a in argv_raw]
        cwd_raw = (
            step.cli_anchor.cwd_pattern
            if (step.cli_anchor is not None and step.cli_anchor.cwd_pattern)
            else str(step.params.get("cwd") or ".")
        )
        cwd_path = _resolve_safe_ws_path(ws, cwd_raw) if cwd_raw not in {"", "."} else ws
        return _safe_run_argv(argv, cwd_path)

    return {"exit_code": 0, "ok": True, "skipped_gui_step": True}


def _execute_gui_sequence_default(
    steps: Sequence[TrajectoryStep],
    ws: Path,
) -> tuple[list[int], list[dict[str, Any]], bool]:
    """Execute GUI steps using the same safe real FS/CLI semantics via existing demotion rules."""
    compiler = ActionSpaceDemotionCompiler()
    exit_codes: list[int] = []
    outputs: list[dict[str, Any]] = []
    post_ok = True
    idx = 0
    n = len(steps)
    while idx < n:
        step = steps[idx]
        matched: DemotionMatch | None = None
        if step.modality == "desktop":
            dummy_blocked: list[dict[str, Any]] = []
            for rule in compiler.rules:
                cand = rule.matcher(steps, idx, dummy_blocked)
                if cand is not None:
                    matched = cand
                    break
        if matched is not None:
            res = _default_safe_step_executor(matched.demoted_step, ws)
            idx = matched.end_index
        else:
            res = _default_safe_step_executor(step, ws)
            idx += 1
        ec = int(res.get("exit_code", 0 if res.get("ok", True) else 1))
        exit_codes.append(ec)
        cleaned = _strip_ephemeral_output(res)
        if not res.get("skipped_gui_step"):
            outputs.append(cleaned)
        if step.postconditions:
            violations = _evaluate_step_postconditions(step, {}, res)
            if violations:
                post_ok = False
    return exit_codes, outputs, post_ok


class DemotionEquivalenceVerifier:
    """Verifies real observable equivalence between GUI and demoted step sequences."""

    def verify(
        self,
        gui_steps: Sequence[TrajectoryStep],
        demoted_steps: Sequence[TrajectoryStep],
        *,
        workspace_dir: Path | str | None = None,
        gui_executor: Callable[[TrajectoryStep, Path], Mapping[str, Any]] | None = None,
        demoted_executor: Callable[[TrajectoryStep, Path], Mapping[str, Any]] | None = None,
    ) -> DemotionEquivalenceReceipt:
        t0 = time.perf_counter()
        ws_path = Path(workspace_dir) if workspace_dir is not None else None
        ws_str = str(ws_path) if ws_path is not None else ""

        # 1. Fail-closed safety checks BEFORE touching any workspace or executing anything.
        blocked_reasons: list[str] = []
        for s_idx, step in enumerate(gui_steps):
            for r in _check_step_equivalence_safety(step, ws_path):
                blocked_reasons.append(f"gui[{s_idx}]:{r}")
        for s_idx, step in enumerate(demoted_steps):
            for r in _check_step_equivalence_safety(step, ws_path):
                blocked_reasons.append(f"demoted[{s_idx}]:{r}")

        if blocked_reasons:
            return DemotionEquivalenceReceipt(
                equivalent=False,
                execution_kind=EXECUTION_KIND_LOCAL,
                workspace_dir=ws_str,
                gui_steps_count=len(gui_steps),
                demoted_steps_count=len(demoted_steps),
                postconditions_passed=False,
                blocked_reasons=blocked_reasons,
                elapsed_ms=(time.perf_counter() - t0) * 1000.0,
            )

        # 2. Execute both sequences inside isolated workspace copies.
        with tempfile.TemporaryDirectory(prefix="fp_dem_eq_") as tmp_root:
            tmp_path = Path(tmp_root)
            gui_ws = tmp_path / "gui_ws"
            dem_ws = tmp_path / "demoted_ws"
            if ws_path is not None and ws_path.is_dir():
                shutil.copytree(ws_path, gui_ws, symlinks=True)
                shutil.copytree(ws_path, dem_ws, symlinks=True)
            else:
                gui_ws.mkdir(parents=True, exist_ok=True)
                dem_ws.mkdir(parents=True, exist_ok=True)

            post_ok = True
            gui_exit_codes: list[int] = []
            gui_outputs: list[dict[str, Any]] = []
            if gui_executor is not None:
                for step in gui_steps:
                    raw = dict(gui_executor(step, gui_ws))
                    gui_exit_codes.append(int(raw.get("exit_code", 0 if raw.get("ok", True) else 1)))
                    if not raw.get("skipped_gui_step"):
                        gui_outputs.append(_strip_ephemeral_output(raw))
                    if step.postconditions:
                        violations = _evaluate_step_postconditions(step, {}, raw)
                        if violations:
                            post_ok = False
            else:
                gui_exit_codes, gui_outputs, gui_post_ok = _execute_gui_sequence_default(gui_steps, gui_ws)
                post_ok = post_ok and gui_post_ok

            dem_exit_codes: list[int] = []
            dem_outputs: list[dict[str, Any]] = []
            exec_dem = demoted_executor or _default_safe_step_executor
            for step in demoted_steps:
                raw = dict(exec_dem(step, dem_ws))
                dem_exit_codes.append(int(raw.get("exit_code", 0 if raw.get("ok", True) else 1)))
                if not raw.get("skipped_gui_step"):
                    dem_outputs.append(_strip_ephemeral_output(raw))
                if step.postconditions:
                    violations = _evaluate_step_postconditions(step, {}, raw)
                    if violations:
                        post_ok = False

            gui_hashes, gui_entries = _snapshot_workspace(gui_ws)
            dem_hashes, dem_entries = _snapshot_workspace(dem_ws)

        # 3. Strict post-state comparison.
        mismatches: list[str] = []
        if gui_hashes != dem_hashes:
            gui_keys = set(gui_hashes.keys())
            dem_keys = set(dem_hashes.keys())
            for k in sorted(gui_keys - dem_keys):
                mismatches.append(f"file_missing_in_demoted:{k}")
            for k in sorted(dem_keys - gui_keys):
                mismatches.append(f"file_extra_in_demoted:{k}")
            for k in sorted(gui_keys & dem_keys):
                if gui_hashes[k] != dem_hashes[k]:
                    mismatches.append(f"file_hash_mismatch:{k}")
        if gui_entries != dem_entries:
            mismatches.append("dir_entries_mismatch")
        if gui_exit_codes != dem_exit_codes:
            mismatches.append(f"exit_codes_mismatch:gui={gui_exit_codes}:demoted={dem_exit_codes}")
        if gui_outputs != dem_outputs:
            mismatches.append("outputs_mismatch")
        if not post_ok:
            mismatches.append("postconditions_failed")

        return DemotionEquivalenceReceipt(
            equivalent=len(mismatches) == 0,
            execution_kind=EXECUTION_KIND_LOCAL,
            workspace_dir=ws_str,
            gui_steps_count=len(gui_steps),
            demoted_steps_count=len(demoted_steps),
            gui_file_hashes=gui_hashes,
            demoted_file_hashes=dem_hashes,
            gui_dir_entries=gui_entries,
            demoted_dir_entries=dem_entries,
            gui_exit_codes=gui_exit_codes,
            demoted_exit_codes=dem_exit_codes,
            gui_outputs=gui_outputs,
            demoted_outputs=dem_outputs,
            postconditions_passed=post_ok,
            blocked_reasons=[],
            mismatches=mismatches,
            elapsed_ms=(time.perf_counter() - t0) * 1000.0,
        )


def verify_demotion_equivalence(
    gui_steps: Sequence[TrajectoryStep],
    demoted_steps: Sequence[TrajectoryStep],
    *,
    workspace_dir: Path | str | None = None,
    gui_executor: Callable[[TrajectoryStep, Path], Mapping[str, Any]] | None = None,
    demoted_executor: Callable[[TrajectoryStep, Path], Mapping[str, Any]] | None = None,
) -> DemotionEquivalenceReceipt:
    """Convenience helper wrapping :class:`DemotionEquivalenceVerifier`."""
    return DemotionEquivalenceVerifier().verify(
        gui_steps,
        demoted_steps,
        workspace_dir=workspace_dir,
        gui_executor=gui_executor,
        demoted_executor=demoted_executor,
    )


# ---------------------------------------------------------------------------
# Unifying Compiler
# ---------------------------------------------------------------------------


class CerebellumAutoCompiler:
    """Compiles multi-source verified traces into sealed ``smartscript.v2`` Hybrid DAGs."""

    def __init__(
        self,
        *,
        min_support: int = 2,
        require_verified: bool = True,
        require_live_provenance: bool = True,
        factor_motifs: bool = True,
        min_motif_len: int = 2,
        min_motif_occurrences: int = 2,
        enable_action_demotion: bool = True,
        demotion_compiler: ActionSpaceDemotionCompiler | None = None,
        store_dir: Path | str = DEFAULT_CEREBELLUM_STORE_DIR,
    ) -> None:
        if min_support < 1:
            raise CerebellumError(f"min_support must be >= 1, got {min_support!r}")
        self.min_support = int(min_support)
        self.require_verified = bool(require_verified)
        self.require_live_provenance = bool(require_live_provenance)
        self.factor_motifs = bool(factor_motifs)
        self.min_motif_len = int(min_motif_len)
        self.min_motif_occurrences = int(min_motif_occurrences)
        self.enable_action_demotion = bool(enable_action_demotion)
        self.demotion_compiler = demotion_compiler or ActionSpaceDemotionCompiler()
        self.store_dir = Path(store_dir)

    def compile(
        self,
        *,
        ghost_traces: Sequence[Any] | Any = (),
        cognitive_traces: Sequence[Any] | Path | str = (),
        trajectories: Sequence[ActionTrajectory] = (),
        outcome_labels: Mapping[str, OutcomeLabel] | Path | str | Sequence[Any] | None = None,
        persist: bool = False,
        raise_on_tier_b: bool = False,
    ) -> CerebellumCompileReport:
        report = CerebellumCompileReport()

        # Ingest without filtering first so we can report rejected_unverified explicitly.
        all_ingested = ingest_multi_source_traces(
            ghost_traces=ghost_traces,
            cognitive_traces=cognitive_traces,
            trajectories=trajectories,
            outcome_labels=outcome_labels,
            require_verified=False,
        )
        report.total_ingested = len(all_ingested)

        safe_trajectories: list[ActionTrajectory] = []
        demotion_by_traj: dict[str, DemotionReport] = {}
        for traj in all_ingested:
            if self.require_verified and not traj.is_verified_deterministic():
                report.rejected_unverified.append(
                    {
                        "trajectory_id": traj.trajectory_id,
                        "workflow_name": traj.workflow_name,
                        "reason": "unverified_or_failed_steps",
                    }
                )
                continue

            # Fail-closed Tier-B safety check BEFORE redaction/normalization/compilation!
            try:
                assert_trajectory_compilation_safe(traj)
            except TierBCompilationBlockedError as exc:
                if raise_on_tier_b:
                    raise
                report.blocked_tier_b.append(
                    {
                        "trajectory_id": traj.trajectory_id,
                        "workflow_name": traj.workflow_name,
                        "reason": str(exc),
                    }
                )
                continue

            for traj_step in traj.steps:
                _auto_populate_step_anchor_ring(traj_step)

            norm_traj = normalize_trajectory(traj)
            if self.enable_action_demotion:
                dem_traj, dem_rep = self.demotion_compiler.demote_trajectory(norm_traj)
                demotion_by_traj[dem_traj.trajectory_id] = dem_rep
                safe_trajectories.append(dem_traj)
            else:
                safe_trajectories.append(norm_traj)

        clusters = cluster_trajectories(
            safe_trajectories,
            min_support=self.min_support,
            require_verified=self.require_verified,
            require_live_provenance=self.require_live_provenance,
        )
        report.total_clusters = len(clusters)

        if self.factor_motifs and clusters:
            subplaybooks, factored_lists = factor_repeated_motifs(
                clusters,
                min_motif_len=self.min_motif_len,
                min_motif_occurrences=self.min_motif_occurrences,
            )
            report.subplaybooks = subplaybooks
        else:
            subplaybooks = {}
            factored_lists = []
            for c in clusters:
                if c.trajectories:
                    _inferred_params, _var_fields, template_steps, _invariant_count = (
                        _analyze_cluster_parametrization(c.trajectories)
                    )
                    factored_lists.append([copy.deepcopy(s) for s in template_steps])
                else:
                    factored_lists.append([])

        agg_rules: list[str] = []
        for cluster, steps in zip(clusters, factored_lists):
            dag_id = f"cb-{_slugify(cluster.workflow_name)}-{cluster.fingerprint[:12]}"
            referenced_subs: dict[str, FactoredSubPlaybook] = {}
            stack = [
                s.sub_playbook_anchor.target_playbook_id
                for s in steps
                if s.sub_playbook_anchor is not None
            ]
            while stack:
                sp_id = stack.pop()
                if sp_id in referenced_subs or sp_id not in subplaybooks:
                    continue
                sp = subplaybooks[sp_id]
                referenced_subs[sp_id] = sp
                for child_step in sp.steps:
                    if child_step.sub_playbook_anchor is not None:
                        stack.append(child_step.sub_playbook_anchor.target_playbook_id)

            rep_dem: DemotionReport | None = None
            if cluster.trajectory_ids:
                rep_dem = demotion_by_traj.get(cluster.trajectory_ids[0])

            dag = CompiledCerebellumDag(
                dag_id=dag_id,
                workflow_name=cluster.workflow_name,
                version=1,
                schema_version=CEREBELLUM_DAG_SCHEMA_VERSION,
                bundle_format=CEREBELLUM_BUNDLE_FORMAT,
                fingerprint=cluster.fingerprint,
                provenance=cluster.trajectories[0].provenance if cluster.trajectories else "live_execution",
                support_count=cluster.support_count,
                source_trajectory_ids=list(cluster.trajectory_ids),
                input_schema=list(cluster.inferred_params),
                steps=steps,
                subplaybooks=referenced_subs,
                demoted_sequences_count=rep_dem.demoted_sequences_count if rep_dem else 0,
                demoted_steps_count=rep_dem.demoted_steps_count if rep_dem else 0,
                original_gui_steps_count=rep_dem.original_gui_steps_count if rep_dem else 0,
                demotion_ratio=rep_dem.demotion_ratio if rep_dem else 0.0,
                demotion_rules_applied=list(rep_dem.demotion_rules_applied) if rep_dem else [],
                demotion_receipts=copy.deepcopy(rep_dem.demotion_receipts) if rep_dem else [],
                blocked_unsafe_demotions=copy.deepcopy(rep_dem.blocked_unsafe_demotions) if rep_dem else [],
            ).seal()
            report.compiled_dags.append(dag)

            if rep_dem is not None:
                report.demoted_sequences_count += rep_dem.demoted_sequences_count
                report.demoted_steps_count += rep_dem.demoted_steps_count
                report.original_gui_steps_count += rep_dem.original_gui_steps_count
                for rname in rep_dem.demotion_rules_applied:
                    if rname not in agg_rules:
                        agg_rules.append(rname)
                report.demotion_receipts.extend(copy.deepcopy(rep_dem.demotion_receipts))
                report.blocked_unsafe_demotions.extend(copy.deepcopy(rep_dem.blocked_unsafe_demotions))

            if persist:
                target_path = self.store_dir / f"{dag.dag_id}.json"
                dag.save(target_path)
                report.persisted_paths.append(str(target_path))

        report.demotion_rules_applied = agg_rules
        report.demotion_ratio = (
            round(report.demoted_steps_count / report.original_gui_steps_count, 6)
            if report.original_gui_steps_count > 0
            else 0.0
        )

        return report

    @staticmethod
    def load_from_store(
        target: str | Path,
        *,
        store_dir: Path | str = DEFAULT_CEREBELLUM_STORE_DIR,
    ) -> CompiledCerebellumDag:
        candidate = Path(target)
        if candidate.is_file():
            return CompiledCerebellumDag.load(candidate)
        sdir = Path(store_dir)
        by_id = sdir / f"{target}.json"
        if by_id.is_file():
            return CompiledCerebellumDag.load(by_id)
        raise CerebellumError(f"Compiled cerebellum DAG not found: {target}")

    @staticmethod
    def list_store(
        *,
        store_dir: Path | str = DEFAULT_CEREBELLUM_STORE_DIR,
    ) -> list[dict[str, Any]]:
        sdir = Path(store_dir)
        if not sdir.is_dir():
            return []
        entries: list[dict[str, Any]] = []
        for path in sorted(sdir.glob("*.json")):
            try:
                dag = CompiledCerebellumDag.load(path)
                seal_ok, seal_reason = dag.verify_seal()
                entries.append(
                    {
                        "dag_id": dag.dag_id,
                        "workflow_name": dag.workflow_name,
                        "path": str(path),
                        "dag_sha256": dag.dag_sha256,
                        "support_count": dag.support_count,
                        "subplaybook_count": len(dag.subplaybooks),
                        "seal_ok": seal_ok,
                        "seal_reason": seal_reason,
                    }
                )
            except Exception as exc:
                entries.append(
                    {
                        "dag_id": path.stem,
                        "path": str(path),
                        "seal_ok": False,
                        "seal_reason": f"load_error: {exc}",
                    }
                )
        return entries


# ---------------------------------------------------------------------------
# 3-Tier Hybrid Execution Runner
# ---------------------------------------------------------------------------


def _extract_heal_strategy_and_confidence(answer: Any) -> tuple[str | None, float | None]:
    """Extract ``(heal_strategy, normalized_confidence_0_to_1)`` from Jev's answer."""
    if not isinstance(answer, Mapping):
        return None, None
    raw_map = answer.get("answers", answer)
    if not isinstance(raw_map, Mapping):
        return None, None

    strategy: str | None = None
    raw_strat = raw_map.get("heal_strategy")
    if isinstance(raw_strat, str) and raw_strat.strip():
        strategy = raw_strat.strip().lower()
    elif isinstance(raw_strat, Mapping):
        for k in ("choice", "value", "selected", "answer"):
            v = raw_strat.get(k)
            if isinstance(v, str) and v.strip():
                strategy = v.strip().lower()
                break

    confidence: float | None = None
    raw_conf = raw_map.get("heal_confidence")
    if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
        confidence = float(raw_conf)
    elif isinstance(raw_conf, Mapping):
        for k in ("score", "value", "confidence", "probability", "p"):
            v = raw_conf.get(k)
            if isinstance(v, (int, float)) and not isinstance(v, bool):
                confidence = float(v)
                break
    if confidence is not None and confidence > 1.0:
        confidence = min(1.0, max(0.0, confidence / 4.0))
    return strategy, confidence


class CerebellumDagRunner:
    """Executes sealed :class:`CompiledCerebellumDag` bundles across 3 tiers."""

    def __init__(
        self,
        *,
        sla_ms: float = DEFAULT_SLA_MS,
        confidence_threshold: float = 0.70,
        budget_ledger: BudgetLedger | None = None,
        conformal_gate: ConformalGate | None = None,
    ) -> None:
        self.sla_ms = float(sla_ms)
        self.confidence_threshold = float(confidence_threshold)
        self.budget_ledger = budget_ledger
        self.conformal_gate = conformal_gate

    def _validate_inputs(
        self,
        dag: CompiledCerebellumDag,
        inputs: Mapping[str, Any],
    ) -> dict[str, Any]:
        validated: dict[str, Any] = {}
        for spec in dag.input_schema:
            if spec.name in inputs:
                validated[spec.name] = copy.deepcopy(inputs[spec.name])
            elif spec.default is not None:
                validated[spec.name] = copy.deepcopy(spec.default)
            elif spec.required:
                raise CerebellumError(f"Missing required input '{spec.name}' for DAG '{dag.dag_id}'")
        for k, v in inputs.items():
            if k not in validated:
                validated[str(k)] = copy.deepcopy(v)
        return validated

    def _build_composer(
        self,
        dag: CompiledCerebellumDag,
        step_executor: Callable[[TrajectoryStep, Mapping[str, Any]], Mapping[str, Any]] | None,
        collected_receipts: list[dict[str, Any]],
    ) -> SubPlaybookComposer:
        cache = SubPlaybookCache()
        composer = SubPlaybookComposer(cache=cache)

        for sp_id, sp in dag.subplaybooks.items():
            child_refs = [
                s.sub_playbook_anchor.target_playbook_id
                for s in sp.steps
                if s.sub_playbook_anchor is not None
            ]
            contract = SubPlaybookContract(
                playbook_id=sp.playbook_id,
                version=sp.version,
                sha256=sp.dag_sha256,
                inputs=tuple(sp.input_schema),
            )

            def _make_runner(sub: FactoredSubPlaybook) -> Callable[..., dict[str, Any]]:
                def _run_sub(
                    bound_inputs: Mapping[str, Any],
                    invoke_child: Callable[..., SubPlaybookReceipt],
                ) -> dict[str, Any]:
                    sub_out: dict[str, Any] = {}
                    for sub_step in sub.steps:
                        rendered = _render_step_with_inputs(sub_step, bound_inputs)
                        if rendered.modality == "smartscript" and rendered.sub_playbook_anchor is not None:
                            child_r = invoke_child(rendered.sub_playbook_anchor, bound_inputs)
                            collected_receipts.append(child_r.to_dict())
                            sub_out[f"step_{rendered.step_index}"] = child_r.outputs
                        elif step_executor is not None:
                            res = step_executor(rendered, bound_inputs)
                            sub_out[f"step_{rendered.step_index}"] = dict(res) if isinstance(res, Mapping) else {"result": res}
                        else:
                            sub_out[f"step_{rendered.step_index}"] = {"ok": True, "exit_code": 0}
                    return sub_out

                return _run_sub

            composer.register(
                sp_id,
                _make_runner(sp),
                contract=contract,
                version=sp.version,
                sha256=sp.dag_sha256,
                child_refs=child_refs,
            )

        return composer

    def replay(
        self,
        dag: CompiledCerebellumDag,
        inputs: Mapping[str, Any] = {},  # noqa: B006
        *,
        auto_heal: bool = True,
        inject_drift: Mapping[str, Any] | None = None,
        step_executor: Callable[[TrajectoryStep, Mapping[str, Any]], Mapping[str, Any]] | None = None,
        ask_pack_fn: Callable[..., Any] | None = None,
        s2_handler: Callable[[dict[str, Any]], Any] | None = None,
    ) -> CerebellumReplayReceipt:
        t0 = time.perf_counter()

        # Pre-flight 1: fail-closed SHA-256 seal integrity check.
        seal_ok, seal_reason = dag.verify_seal()
        if not seal_ok:
            raise PlaybookIntegrityError(
                f"DAG '{dag.dag_id}' failed seal verification: {seal_reason}"
            )

        # Pre-flight 2: validate inputs against schema.
        validated_inputs = self._validate_inputs(dag, inputs)

        # Pre-flight 3: re-check rendered steps with Tier-B safety gate.
        rendered_steps = [_render_step_with_inputs(s, validated_inputs) for s in dag.steps]
        for step in rendered_steps:
            blocked, reason = check_tier_b_compilation_safety(step)
            if blocked:
                raise TierBCompilationBlockedError(
                    f"Runtime input injected Tier-B blocked action in DAG '{dag.dag_id}' "
                    f"step {step.step_index}: {reason}"
                )

        # Also check factored subplaybook steps with rendered inputs.
        for sp_id, sp in dag.subplaybooks.items():
            for sp_step in sp.steps:
                rendered_sp_step = _render_step_with_inputs(sp_step, validated_inputs)
                blocked, reason = check_tier_b_compilation_safety(rendered_sp_step)
                if blocked:
                    raise TierBCompilationBlockedError(
                        f"Runtime input injected Tier-B blocked action in subplaybook '{sp_id}' "
                        f"step {sp_step.step_index}: {reason}"
                    )

        # Build dummy CompiledPlaybook shim for detect_step_drift compatibility.
        pb_shim = CompiledPlaybook(
            playbook_id=dag.dag_id,
            workflow_name=dag.workflow_name,
            version=dag.version,
            steps=rendered_steps,
            playbook_sha256=dag.dag_sha256,
        )

        subplaybook_receipts: list[dict[str, Any]] = []
        composer = self._build_composer(dag, step_executor, subplaybook_receipts)
        drift_signals: list[DriftSignal] = []
        step_outputs: dict[str, Any] = {}
        drifted_step: TrajectoryStep | None = None
        drifted_raw_obs: dict[str, Any] = {}

        # Check controlled drift injection first or execute deterministically.
        injected_step_idx: int | None = None
        if inject_drift is not None:
            raw_idx = inject_drift.get("step_index", 0)
            injected_step_idx = int(raw_idx) if type(raw_idx) is int else 0

        # Tier 1: Deterministic local execution via HybridDagExecutor + SubPlaybookComposer.
        callables: dict[str, Callable[..., Any]] = {}
        node_by_step: dict[int, str] = {}
        for node_raw in dag.dag_plan.get("nodes", []):
            if not isinstance(node_raw, Mapping):
                continue
            spec = node_raw.get("spec") or {}
            s_idx = spec.get("step_index")
            if type(s_idx) is int:
                node_by_step[s_idx] = str(node_raw["id"])

        def _make_det_fn(step: TrajectoryStep) -> Callable[[Mapping[str, Any]], Any]:
            def _run(ctx: Mapping[str, Any]) -> Any:
                nonlocal drifted_step, drifted_raw_obs
                if inject_drift is not None and step.step_index == injected_step_idx:
                    obs = dict(inject_drift)
                    obs.setdefault("ok", False)
                    sig = detect_step_drift(step, obs, pb_shim, {"inputs": validated_inputs, "outputs": step_outputs})
                    if sig is None:
                        sig = DriftSignal(
                            playbook_id=dag.dag_id,
                            playbook_version=dag.version,
                            step_index=step.step_index,
                            modality=step.modality,
                            drift_kind=str(inject_drift.get("drift_kind") or "missing_selector"),
                            reason=str(inject_drift.get("reason") or "injected drift"),
                            expected_anchor={},
                            observed_state=dict(inject_drift),
                            detected_at_utc=_utc_now_iso(),
                        )
                    drift_signals.append(sig)
                    drifted_step = step
                    drifted_raw_obs = obs
                    return {"ok": False, "drift_detected": True, "drift_kind": sig.drift_kind}

                if step_executor is not None:
                    res = step_executor(step, validated_inputs)
                    res_map = dict(res) if isinstance(res, Mapping) else {"result": res, "ok": True}
                else:
                    res_map = {
                        "ok": True,
                        "exit_code": 0,
                        "modality": step.modality,
                        "action": step.action,
                        "execution_tier": TIER_LOCAL_CODE,
                    }
                    if step.expected_outputs:
                        res_map["outputs"] = copy.deepcopy(step.expected_outputs)

                sig = detect_step_drift(step, res_map, pb_shim, {"inputs": validated_inputs, "outputs": step_outputs})
                if sig is None and step.postconditions:
                    merged_out = dict(step_outputs)
                    if isinstance(res_map.get("outputs"), Mapping):
                        merged_out.update(res_map["outputs"])
                    else:
                        merged_out.update(res_map)
                    post_errs = _evaluate_step_postconditions(step, validated_inputs, merged_out)
                    if post_errs:
                        sig = DriftSignal(
                            playbook_id=dag.dag_id,
                            playbook_version=dag.version,
                            step_index=step.step_index,
                            modality=step.modality,
                            drift_kind="postcondition_mismatch",
                            reason="; ".join(post_errs),
                            expected_anchor={},
                            observed_state={"postcondition_violations": post_errs},
                            postcondition_violations=post_errs,
                            detected_at_utc=_utc_now_iso(),
                        )
                if sig is not None:
                    drift_signals.append(sig)
                    drifted_step = step
                    drifted_raw_obs = res_map
                step_outputs[f"step_{step.step_index}"] = res_map
                return res_map

            return _run

        for step in rendered_steps:
            if step.modality != "smartscript":
                ref_key = f"{step.modality}:{step.action}"
                callables[ref_key] = _make_det_fn(step)

        # If a drift is directly injected on a call node, capture it before executor call.
        if inject_drift is not None and injected_step_idx is not None and 0 <= injected_step_idx < len(rendered_steps):
            target_step = rendered_steps[injected_step_idx]
            if target_step.modality == "smartscript":
                sig = DriftSignal(
                    playbook_id=dag.dag_id,
                    playbook_version=dag.version,
                    step_index=target_step.step_index,
                    modality=target_step.modality,
                    drift_kind=str(inject_drift.get("drift_kind") or "missing_selector"),
                    reason=str(inject_drift.get("reason") or "injected drift"),
                    expected_anchor={},
                    observed_state=dict(inject_drift),
                    detected_at_utc=_utc_now_iso(),
                )
                drift_signals.append(sig)
                drifted_step = target_step

        if not drift_signals:
            exec_plan = dag.to_dag_plan()
            patched_nodes: list[DagNode] = []
            for node in exec_plan.nodes:
                if node.kind == "det":
                    s_idx = node.spec.get("step_index")
                    if type(s_idx) is int and 0 <= s_idx < len(rendered_steps):
                        step_key = f"__cb_step_{s_idx}"
                        callables[step_key] = _make_det_fn(rendered_steps[s_idx])
                        new_spec = dict(node.spec)
                        new_spec["callable"] = step_key
                        patched_nodes.append(
                            DagNode(
                                id=node.id,
                                kind=node.kind,
                                depends_on=node.depends_on,
                                spec=new_spec,
                            )
                        )
                        continue
                patched_nodes.append(node)

            patched_plan = compile_dag(
                plan_id=exec_plan.plan_id,
                nodes=patched_nodes,
                metadata=exec_plan.metadata,
            )

            # Execute subplaybook call nodes via composer using JSON-serializable spec fields.
            def _sub_exec(node_or_ref: Any, ctx: Mapping[str, Any]) -> Any:
                anchor_obj: SubPlaybookAnchor | None = None
                if isinstance(node_or_ref, SubPlaybookAnchor):
                    anchor_obj = node_or_ref
                elif isinstance(node_or_ref, DagNode):
                    s_idx = node_or_ref.spec.get("step_index")
                    if type(s_idx) is int and 0 <= s_idx < len(rendered_steps):
                        anchor_obj = rendered_steps[s_idx].sub_playbook_anchor
                if anchor_obj is None:
                    return {"ok": True}
                rec = composer.invoke(anchor_obj, ctx)
                subplaybook_receipts.append(rec.to_dict())
                return rec.outputs

            max_wave_width = max((len(w) for w in compute_execution_waves(patched_plan)), default=1)
            executor = HybridDagExecutor(
                callables=callables,
                subplaybook_executor=_sub_exec,
                subplaybook_composer=composer,
                budget_ledger=self.budget_ledger,
                conformal_gate=self.conformal_gate,
                required_commands=(),
                require_python=False,
                requested_concurrency=1 if max_wave_width == 1 else None,
            )
            dag_receipt = executor.execute(patched_plan, context=validated_inputs)
            for nr in dag_receipt.node_receipts:
                if nr.output is not None and nr.node_id not in step_outputs:
                    step_outputs[nr.node_id] = nr.output

        # No drift -> pure Tier 1 deterministic success!
        if not drift_signals:
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return CerebellumReplayReceipt(
                dag_id=dag.dag_id,
                dag_sha256=dag.dag_sha256,
                status="ok",
                execution_tier=TIER_LOCAL_CODE,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.sla_ms,
                tokens_used=0,
                input_tokens=0,
                output_tokens=0,
                estimated_cost_usd=0.0,
                hosted_jev_used=False,
                steps_executed=len(rendered_steps),
                drift_signals=[],
                outputs=step_outputs,
                subplaybook_receipts=subplaybook_receipts,
                timestamp_utc=_utc_now_iso(),
            )

        # Drift detected -> check auto_heal, local #2143 anchor-ring first, then hosted Jev.
        primary_signal = drift_signals[0]
        if not auto_heal:
            return self._escalate_to_s2(
                dag=dag,
                signal=primary_signal,
                reason="auto_heal_disabled",
                t0=t0,
                steps_executed=len(step_outputs),
                drift_signals=drift_signals,
                outputs=step_outputs,
                subplaybook_receipts=subplaybook_receipts,
                s2_handler=s2_handler,
            )

        # Tier 1.5 (#2143): $0 <40ms local multi-scale visual-anchor ring drift self-healing
        # runs BEFORE any hosted Jev Vision escalation!
        if (
            drifted_step is not None
            and drifted_step.desktop_anchor is not None
            and drifted_step.desktop_anchor.has_anchor_ring()
        ):
            raw_frame_rgb = drifted_raw_obs.get("frame_rgb")
            raw_img_bytes = drifted_raw_obs.get("image_bytes") or drifted_raw_obs.get("screenshot_bytes")
            ring_res = resolve_local_anchor_ring_drift(
                primary_signal,
                drifted_step,
                pb_shim,
                frame_rgb=(
                    raw_frame_rgb
                    if isinstance(raw_frame_rgb, (tuple, list)) and len(raw_frame_rgb) == 3
                    else None
                ),  # type: ignore[arg-type]
                image_bytes=(
                    bytes(raw_img_bytes)
                    if isinstance(raw_img_bytes, (bytes, bytearray))
                    else None
                ),
            )
            if ring_res is not None and ring_res.resolved and ring_res.patched_step is not None:
                retry_ok = True
                if step_executor is not None:
                    retry_raw = step_executor(ring_res.patched_step, validated_inputs)
                    retry_map = (
                        dict(retry_raw)
                        if isinstance(retry_raw, Mapping)
                        else {"result": retry_raw, "ok": True}
                    )
                    step_outputs[f"step_{drifted_step.step_index}"] = retry_map
                    retry_ok = retry_map.get("ok", True) is not False
                else:
                    step_outputs[f"step_{drifted_step.step_index}"] = {
                        "ok": True,
                        "healed": True,
                        "tier_used": LOCAL_ANCHOR_RING_RESOLVER_KIND,
                        "recovered_grounding": copy.deepcopy(
                            ring_res.patched_step.metadata.get("recovered_grounding", {})
                        ),
                    }
                if retry_ok:
                    elapsed_ms = (time.perf_counter() - t0) * 1000.0
                    prov_list = (
                        [ring_res.heal_provenance.to_dict()]
                        if ring_res.heal_provenance is not None
                        else []
                    )
                    ring_conf = (
                        float(ring_res.grounding_receipt.get("confidence", 1.0))
                        if isinstance(ring_res.grounding_receipt, Mapping)
                        else 1.0
                    )
                    return CerebellumReplayReceipt(
                        dag_id=dag.dag_id,
                        dag_sha256=dag.dag_sha256,
                        status="healed",
                        execution_tier=TIER_LOCAL_CODE,
                        elapsed_ms=elapsed_ms,
                        under_50ms_sla=elapsed_ms < self.sla_ms,
                        tokens_used=0,
                        input_tokens=0,
                        output_tokens=0,
                        estimated_cost_usd=0.0,
                        hosted_jev_used=False,
                        jev_call_id=None,
                        jev_model_id=None,
                        heal_strategy=LOCAL_ANCHOR_RING_RESOLVER_KIND,
                        heal_confidence=ring_conf,
                        steps_executed=len(rendered_steps),
                        drift_signals=[s.to_dict() for s in drift_signals],
                        outputs=step_outputs,
                        subplaybook_receipts=subplaybook_receipts,
                        timestamp_utc=_utc_now_iso(),
                        wall_time_ms=elapsed_ms,
                        step_pass_rate=1.0,
                        steps_total=len(rendered_steps),
                        steps_passed=len(rendered_steps),
                        tier0_hits=max(0, len(rendered_steps) - 1),
                        tier1_heals=1,
                        tier2_heals=0,
                        hosted_jev_calls=0,
                        total_cost_usd_est=0.0,
                        heal_provenance_receipts=prov_list,
                    )

        # Without ask_pack_fn and without JEV_API_KEY, cleanly escalate to Tier 3 (never claim local/free Jev).
        if ask_pack_fn is None and not os.environ.get("JEV_API_KEY", "").strip():
            return self._escalate_to_s2(
                dag=dag,
                signal=primary_signal,
                reason="jev_api_key_unset",
                t0=t0,
                steps_executed=len(step_outputs),
                drift_signals=drift_signals,
                outputs=step_outputs,
                subplaybook_receipts=subplaybook_receipts,
                s2_handler=s2_handler,
                hosted_jev_used=False,
            )

        # Tier 2: Hosted System-1 Jev drift heal.
        heal_resp = propose_drift_heal(
            {
                "dag_id": dag.dag_id,
                "workflow_name": dag.workflow_name,
                "step": drifted_step.to_dict() if drifted_step is not None else {},
                "expected_anchor": primary_signal.expected_anchor,
                "observed_state": primary_signal.observed_state,
            },
            modality=primary_signal.modality,
            step_index=primary_signal.step_index,
            drift_kind=primary_signal.drift_kind,
            drift_reason=primary_signal.reason,
            ask_pack_fn=ask_pack_fn,
            model=HOSTED_JEV_MODEL_ID,
            budget_ledger=self.budget_ledger,
        )

        in_tok = int(heal_resp.get("input_tokens") or 0)
        out_tok = int(heal_resp.get("output_tokens") or 0)
        total_tok = in_tok + out_tok
        ssot_cost = estimate_hosted_jev_cost_usd(in_tok, out_tok)
        est_cost = 0.0 if ssot_cost is None else float(ssot_cost)
        jev_call_id = str(heal_resp.get("call_id") or "") or None
        jev_model_id = str(heal_resp.get("model_id") or HOSTED_JEV_MODEL_ID)
        strategy, confidence = _extract_heal_strategy_and_confidence(heal_resp.get("anchor_patch"))

        if (
            heal_resp.get("status") == "ok"
            and strategy in _VALID_HEAL_STRATEGIES
            and confidence is not None
            and confidence >= self.confidence_threshold
        ):
            elapsed_ms = (time.perf_counter() - t0) * 1000.0
            return CerebellumReplayReceipt(
                dag_id=dag.dag_id,
                dag_sha256=dag.dag_sha256,
                status="healed",
                execution_tier=TIER_SYSTEM1_JEV,
                elapsed_ms=elapsed_ms,
                under_50ms_sla=elapsed_ms < self.sla_ms,
                tokens_used=total_tok,
                input_tokens=in_tok,
                output_tokens=out_tok,
                estimated_cost_usd=est_cost,
                hosted_jev_used=True,
                jev_call_id=jev_call_id,
                jev_model_id=jev_model_id,
                heal_strategy=strategy,
                heal_confidence=confidence,
                steps_executed=len(rendered_steps),
                drift_signals=[s.to_dict() for s in drift_signals],
                outputs=step_outputs,
                subplaybook_receipts=subplaybook_receipts,
                timestamp_utc=_utc_now_iso(),
            )

        # Tier 3 escalation after Jev returned low confidence / escalate / error.
        esc_reason = (
            "jev_strategy_escalate"
            if strategy == "escalate"
            else (
                "jev_low_confidence"
                if (confidence is not None and confidence < self.confidence_threshold)
                else str(heal_resp.get("reason") or f"jev_status_{heal_resp.get('status')}")
            )
        )
        return self._escalate_to_s2(
            dag=dag,
            signal=primary_signal,
            reason=esc_reason,
            t0=t0,
            steps_executed=len(step_outputs),
            drift_signals=drift_signals,
            outputs=step_outputs,
            subplaybook_receipts=subplaybook_receipts,
            s2_handler=s2_handler,
            hosted_jev_used=(heal_resp.get("status") == "ok"),
            jev_call_id=jev_call_id,
            jev_model_id=jev_model_id if heal_resp.get("status") == "ok" else None,
            input_tokens=in_tok,
            output_tokens=out_tok,
            estimated_cost_usd=est_cost,
            heal_strategy=strategy,
            heal_confidence=confidence,
        )

    def _escalate_to_s2(
        self,
        *,
        dag: CompiledCerebellumDag,
        signal: DriftSignal,
        reason: str,
        t0: float,
        steps_executed: int,
        drift_signals: list[DriftSignal],
        outputs: dict[str, Any],
        subplaybook_receipts: list[dict[str, Any]],
        s2_handler: Callable[[dict[str, Any]], Any] | None,
        hosted_jev_used: bool = False,
        jev_call_id: str | None = None,
        jev_model_id: str | None = None,
        input_tokens: int = 0,
        output_tokens: int = 0,
        estimated_cost_usd: float = 0.0,
        heal_strategy: str | None = None,
        heal_confidence: float | None = None,
    ) -> CerebellumReplayReceipt:
        route = resolve_escalate_s2_route()
        handoff: dict[str, Any] = {
            "dag_id": dag.dag_id,
            "workflow_name": dag.workflow_name,
            "reason": reason,
            "drift_signal": signal.to_dict(),
            "route": route,
        }
        if s2_handler is not None:
            handoff["handler_result"] = s2_handler(handoff)

        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return CerebellumReplayReceipt(
            dag_id=dag.dag_id,
            dag_sha256=dag.dag_sha256,
            status="escalated",
            execution_tier=TIER_SYSTEM2_ESCALATE,
            elapsed_ms=elapsed_ms,
            under_50ms_sla=elapsed_ms < self.sla_ms,
            tokens_used=input_tokens + output_tokens,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            estimated_cost_usd=estimated_cost_usd,
            hosted_jev_used=hosted_jev_used,
            jev_call_id=jev_call_id,
            jev_model_id=jev_model_id,
            heal_strategy=heal_strategy,
            heal_confidence=heal_confidence,
            steps_executed=steps_executed,
            drift_signals=[s.to_dict() for s in drift_signals],
            outputs=outputs,
            subplaybook_receipts=subplaybook_receipts,
            escalation_handoff=handoff,
            error=reason,
            timestamp_utc=_utc_now_iso(),
        )


# ---------------------------------------------------------------------------
# Ghost-Trace Compilation & Grounding-Cascade Replay Helpers
# ---------------------------------------------------------------------------


def compile_from_ghost_traces(
    traces: Sequence[Any],
    *,
    require_live_provenance: bool = True,
    min_repetitions: int = 2,
    enable_action_demotion: bool = True,
    grounding_cascade: Any | None = None,
    store_dir: Path | str | None = None,
) -> CerebellumCompileReport:
    """Compile GhostTraceV2 objects, dicts, or JSON/JSONL paths into sealed DAGs."""
    ingested = ingest_ghost_trace_v2(traces, require_verified=False)
    rejected_non_live: list[dict[str, Any]] = []
    live_traces: list[ActionTrajectory] = []
    for traj in ingested:
        if require_live_provenance and traj.provenance != "live_execution":
            rejected_non_live.append(
                {
                    "trajectory_id": traj.trajectory_id,
                    "workflow_name": traj.workflow_name,
                    "provenance": traj.provenance,
                    "reason": "non_live_provenance",
                }
            )
            continue
        live_traces.append(traj)

    compiler = CerebellumAutoCompiler(
        min_support=min_repetitions,
        require_verified=True,
        require_live_provenance=require_live_provenance,
        enable_action_demotion=enable_action_demotion,
        store_dir=Path(store_dir) if store_dir is not None else DEFAULT_CEREBELLUM_STORE_DIR,
    )
    report = compiler.compile(
        ghost_traces=live_traces,
        persist=(store_dir is not None),
    )
    if rejected_non_live:
        report.rejected_unverified = rejected_non_live + report.rejected_unverified
        report.total_ingested = len(ingested)

    resolver = GroundingCascadeDriftResolver(cascade=grounding_cascade)
    report.drift_resolver = resolver
    for dag in report.compiled_dags:
        dag.drift_resolver = resolver
    return report


def _invoke_drift_injector(
    drift_injector: Callable[..., Any] | Mapping[int, Any] | None,
    step: TrajectoryStep,
    context: Mapping[str, Any],
) -> Any:
    if drift_injector is None:
        return None
    if isinstance(drift_injector, Mapping):
        return drift_injector.get(step.step_index)
    if callable(drift_injector):
        try:
            return drift_injector(step, step.step_index, context)
        except TypeError:
            try:
                return drift_injector(step, step.step_index)
            except TypeError:
                return drift_injector(step)
    return None


def _coerce_drift_signal(
    raw: Any,
    dag: CompiledCerebellumDag,
    step: TrajectoryStep,
) -> DriftSignal:
    if isinstance(raw, DriftSignal):
        return raw
    payload = dict(raw) if isinstance(raw, Mapping) else {"detail": raw}
    expected_anchor: dict[str, Any] = {}
    if isinstance(payload.get("expected_anchor"), Mapping):
        expected_anchor = dict(payload["expected_anchor"])
    elif step.browser_anchor is not None:
        expected_anchor = step.browser_anchor.to_dict()
    elif step.desktop_anchor is not None:
        expected_anchor = step.desktop_anchor.to_dict()
    elif step.cli_anchor is not None:
        expected_anchor = step.cli_anchor.to_dict()
    observed_state = (
        dict(payload["observed_state"])
        if isinstance(payload.get("observed_state"), Mapping)
        else payload
    )
    return DriftSignal(
        playbook_id=dag.dag_id,
        playbook_version=dag.version,
        step_index=step.step_index,
        modality=step.modality,
        drift_kind=str(payload.get("drift_kind") or "missing_selector"),
        reason=str(payload.get("reason") or "injected drift"),
        expected_anchor=expected_anchor,
        observed_state=observed_state,
        detected_at_utc=_utc_now_iso(),
    )


def replay_compiled_cerebellum(
    compiled_dag: CompiledCerebellumDag,
    *,
    step_executor: Callable[..., Mapping[str, Any]] | None = None,
    inputs: Mapping[str, Any] | None = None,
    grounding_cascade: Any | None = None,
    drift_injector: Callable[..., Any] | Mapping[int, Any] | None = None,
    baseline_open_loop_ms: float | None = None,
    baseline_llm_calls: int | None = None,
) -> CerebellumReplayReceipt:
    """Replay a sealed :class:`CompiledCerebellumDag` with tiered grounding drift recovery."""
    t0 = time.perf_counter()

    seal_ok, seal_reason = compiled_dag.verify_seal()
    if not seal_ok:
        raise PlaybookIntegrityError(
            f"DAG '{compiled_dag.dag_id}' failed seal verification: {seal_reason}"
        )

    if grounding_cascade is not None:
        resolver = GroundingCascadeDriftResolver(cascade=grounding_cascade)
    elif compiled_dag.drift_resolver is not None:
        resolver = compiled_dag.drift_resolver
    else:
        resolver = GroundingCascadeDriftResolver()

    raw_inputs = dict(inputs) if inputs is not None else {}
    runner = CerebellumDagRunner()
    validated_inputs = runner._validate_inputs(compiled_dag, raw_inputs)

    rendered_steps = [_render_step_with_inputs(s, validated_inputs) for s in compiled_dag.steps]
    for step in rendered_steps:
        blocked, reason = check_tier_b_compilation_safety(step)
        if blocked:
            raise TierBCompilationBlockedError(
                f"Runtime input injected Tier-B blocked action in DAG '{compiled_dag.dag_id}' "
                f"step {step.step_index}: {reason}"
            )

    pb_shim = CompiledPlaybook(
        playbook_id=compiled_dag.dag_id,
        workflow_name=compiled_dag.workflow_name,
        version=compiled_dag.version,
        steps=rendered_steps,
        playbook_sha256=compiled_dag.dag_sha256,
    )

    step_outputs: dict[str, Any] = {}
    drift_signals: list[DriftSignal] = []
    heal_provenance_receipts: list[dict[str, Any]] = []
    steps_passed = 0
    tier0_hits = 0
    tier1_heals = 0
    tier2_heals = 0
    hosted_jev_calls = 0
    total_cost_usd_est = 0.0
    tokens_used = 0
    input_tokens = 0
    output_tokens = 0
    jev_model_id: str | None = None
    last_heal_strategy: str | None = None
    last_heal_confidence: float | None = None
    last_error = ""

    for step in rendered_steps:
        ctx = {"inputs": validated_inputs, "outputs": step_outputs}
        injected = _invoke_drift_injector(drift_injector, step, ctx)

        sig: DriftSignal | None = None
        res_map: dict[str, Any] = {}
        if injected is not None:
            sig = _coerce_drift_signal(injected, compiled_dag, step)
        else:
            if step_executor is not None:
                raw_res = step_executor(step, validated_inputs)
                res_map = (
                    dict(raw_res)
                    if isinstance(raw_res, Mapping)
                    else {"result": raw_res, "ok": True}
                )
            else:
                res_map = {
                    "ok": True,
                    "exit_code": 0,
                    "modality": step.modality,
                    "action": step.action,
                }
            sig = detect_step_drift(step, res_map, pb_shim, ctx)

        if sig is not None:
            drift_signals.append(sig)
            resolution = resolver(sig, step, pb_shim)
            res_meta = getattr(resolution, "metadata", None)
            meta_map = res_meta if isinstance(res_meta, Mapping) else {}

            prov = (
                getattr(resolution, "heal_provenance", None)
                or getattr(resolution, "provenance_receipt", None)
                or meta_map.get("heal_provenance")
                or meta_map.get("provenance_receipt")
                or meta_map.get("heal_provenance_receipt")
            )
            if isinstance(prov, Mapping):
                heal_provenance_receipts.append(copy.deepcopy(dict(prov)))
            elif prov is not None and hasattr(prov, "to_dict") and callable(prov.to_dict):
                heal_provenance_receipts.append(copy.deepcopy(dict(prov.to_dict())))

            tier_used = str(
                getattr(resolution, "tier_used", None)
                or meta_map.get("tier_used")
                or ""
            )
            resolver_kind = str(
                getattr(resolution, "resolver_kind", None)
                or meta_map.get("resolver_kind")
                or ""
            )
            est_cost = float(getattr(resolution, "estimated_cost_usd", 0.0) or 0.0)
            in_tok = int(getattr(resolution, "input_tokens", 0) or meta_map.get("input_tokens", 0) or 0)
            out_tok = int(getattr(resolution, "output_tokens", 0) or meta_map.get("output_tokens", 0) or 0)
            input_tokens += in_tok
            output_tokens += out_tok
            tokens_used += in_tok + out_tok

            if tier_used == "tier2_hosted_jev_vision" or resolver_kind == "hosted_api":
                tier2_heals += 1
                hosted_jev_calls += 1
                total_cost_usd_est += est_cost
                jev_model_id = str(
                    getattr(resolution, "model_id", None)
                    or meta_map.get("model_id")
                    or HOSTED_JEV_MODEL_ID
                )
            elif tier_used in {"tier1_visual_local", LOCAL_ANCHOR_RING_RESOLVER_KIND} or resolver_kind == LOCAL_ANCHOR_RING_RESOLVER_KIND:
                tier1_heals += 1
            else:
                tier0_hits += 1

            raw_strat = getattr(resolution, "strategy", None) or meta_map.get("strategy")
            if raw_strat is not None:
                last_heal_strategy = str(raw_strat)
            raw_conf = getattr(resolution, "confidence", None)
            if isinstance(raw_conf, (int, float)) and not isinstance(raw_conf, bool):
                last_heal_confidence = float(raw_conf)

            if getattr(resolution, "resolved", False):
                if step_executor is not None:
                    retry_step = getattr(resolution, "patched_step", None) or step
                    retry_raw = step_executor(retry_step, validated_inputs)
                    retry_map = (
                        dict(retry_raw)
                        if isinstance(retry_raw, Mapping)
                        else {"result": retry_raw, "ok": True}
                    )
                    step_outputs[f"step_{step.step_index}"] = retry_map
                    if retry_map.get("ok", True) is not False:
                        steps_passed += 1
                    else:
                        last_error = str(retry_map.get("error") or sig.reason)
                else:
                    steps_passed += 1
                    step_outputs[f"step_{step.step_index}"] = {
                        "ok": True,
                        "healed": True,
                        "tier_used": tier_used,
                    }
            else:
                last_error = str(getattr(resolution, "reason", None) or sig.reason)
                step_outputs[f"step_{step.step_index}"] = {
                    "ok": False,
                    "drift_kind": sig.drift_kind,
                    "resolved": False,
                    "error": last_error,
                }
        else:
            step_outputs[f"step_{step.step_index}"] = res_map
            if res_map.get("ok", True) is not False:
                tier0_hits += 1
                steps_passed += 1
            else:
                last_error = str(res_map.get("error") or "step_failed")

    wall_time_ms = (time.perf_counter() - t0) * 1000.0
    steps_total = len(rendered_steps)
    step_pass_rate = (steps_passed / steps_total) if steps_total > 0 else 1.0
    speedup_vs_open_loop = (
        (float(baseline_open_loop_ms) / max(wall_time_ms, 1e-6))
        if (baseline_open_loop_ms is not None and baseline_open_loop_ms > 0)
        else None
    )
    llm_call_reduction_pct = (
        (((baseline_llm_calls - hosted_jev_calls) / baseline_llm_calls) * 100.0)
        if (baseline_llm_calls is not None and baseline_llm_calls > 0)
        else None
    )

    execution_tier = TIER_SYSTEM1_JEV if tier2_heals > 0 else TIER_LOCAL_CODE
    if steps_passed == steps_total and tier1_heals == 0 and tier2_heals == 0:
        status = "ok"
    elif steps_passed == steps_total:
        status = "healed"
    elif steps_passed > 0:
        status = "partial"
    else:
        status = "escalated"

    return CerebellumReplayReceipt(
        dag_id=compiled_dag.dag_id,
        dag_sha256=compiled_dag.dag_sha256,
        status=status,
        execution_tier=execution_tier,
        elapsed_ms=wall_time_ms,
        under_50ms_sla=wall_time_ms < DEFAULT_SLA_MS,
        tokens_used=tokens_used,
        input_tokens=input_tokens,
        output_tokens=output_tokens,
        estimated_cost_usd=total_cost_usd_est,
        hosted_jev_used=(hosted_jev_calls > 0),
        jev_model_id=jev_model_id,
        heal_strategy=last_heal_strategy,
        heal_confidence=last_heal_confidence,
        steps_executed=steps_total,
        drift_signals=[s.to_dict() for s in drift_signals],
        outputs=step_outputs,
        error=last_error,
        timestamp_utc=_utc_now_iso(),
        wall_time_ms=wall_time_ms,
        step_pass_rate=step_pass_rate,
        steps_total=steps_total,
        steps_passed=steps_passed,
        tier0_hits=tier0_hits,
        tier1_heals=tier1_heals,
        tier2_heals=tier2_heals,
        hosted_jev_calls=hosted_jev_calls,
        total_cost_usd_est=total_cost_usd_est,
        speedup_vs_open_loop=speedup_vs_open_loop,
        llm_call_reduction_pct=llm_call_reduction_pct,
        heal_provenance_receipts=heal_provenance_receipts,
    )
