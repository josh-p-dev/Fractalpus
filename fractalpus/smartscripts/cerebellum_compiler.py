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

from collections import Counter, defaultdict
from collections.abc import Callable, Mapping, Sequence
import copy
from dataclasses import dataclass, field
import hmac
import json
import os
from pathlib import Path
import re
import tempfile
import time
from typing import Any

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
    canonical_hash,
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
    cluster_trajectories,
    compute_trajectory_fingerprint,
    detect_step_drift,
    is_tier_b_blocked_step,
    normalize_trajectory,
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
                "effect_class": "pure" if step.modality == "cli" else "ui",
                "idempotent": step.modality == "cli",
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
    drift_resolver: Any = field(default=None, repr=False, compare=False)

    def compute_sha256(self) -> str:
        content = {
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

            safe_trajectories.append(normalize_trajectory(traj))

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
            ).seal()
            report.compiled_dags.append(dag)

            if persist:
                target_path = self.store_dir / f"{dag.dag_id}.json"
                dag.save(target_path)
                report.persisted_paths.append(str(target_path))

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
                nonlocal drifted_step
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
                    return {"ok": False, "drift_detected": True, "drift_kind": sig.drift_kind}

                if step_executor is not None:
                    res = step_executor(step, validated_inputs)
                    res_map = dict(res) if isinstance(res, Mapping) else {"result": res, "ok": True}
                else:
                    res_map = {"ok": True, "exit_code": 0, "modality": step.modality, "action": step.action}

                sig = detect_step_drift(step, res_map, pb_shim, {"inputs": validated_inputs, "outputs": step_outputs})
                if sig is not None:
                    drift_signals.append(sig)
                    drifted_step = step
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

        # Drift detected -> check auto_heal and Jev availability.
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
            elif tier_used == "tier1_visual_local":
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
