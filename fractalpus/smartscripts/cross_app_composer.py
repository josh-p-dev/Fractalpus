"""Data-driven cross-app SmartScript DAG composer (Issue #4764).

Dynamically composes ``smartscript.v2`` Hybrid DAGs across whatever desktop
applications are present in a ``DiscoveryReceipt`` — with zero hardcoded app
names, zero invented concurrency/token/USD caps, strictly disjoint execution
lanes, mandatory Tier-B human confirmation gates, and hosted ``jev-1.16.0``
visual/audio proof gates.
"""

from __future__ import annotations

import json
import os
import re
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from fractalpus.config_loader import MODEL_SLUG_JEV_1_16_0
from fractalpus.ghost_hands.safety_walls import (
    INPUT_PURITY_EXIT_CODE,
    InputPurityVerdict,
)
from fractalpus.ghost_hands.safety_walls import (
    InputPurityViolation as CanonLawViolationError,
)

# Legacy choreographer / universal_apps modules retired in 8-module core reset.
_CANON_LAW_1_COMPOSER_FORBIDDEN_RE: re.Pattern[str] = re.compile(
    r"(?:\bblender\s+--background\b|(?:^|\s)--python(?:\s|=|$)|\bbpy\b|\bfluidsynth\b|"
    r"\breaper\s+-renderproject\b|\burllib(?:\.request)?\b|\bcurl\b|\bwget\b|"
    r"\bRuntime\.evaluate\b|\bpage\.evaluate\b|\bWM_SETTEXT\b|osc://|\bsend_osc\b|"
    r"rpc_bypass|private_rpc)",
    re.IGNORECASE,
)


def validate_canon_law_1(text: str, *, context: str = "cross_app_composer") -> None:
    """Fail-closed Canon Law 1 check rejecting hollowing shortcuts in composer text."""
    if not isinstance(text, str):
        reason = f"{context}: expected str, got {type(text).__name__}"
        raise CanonLawViolationError(
            InputPurityVerdict(
                ok=False,
                exit_code=INPUT_PURITY_EXIT_CODE,
                violations=("invalid_type",),
                reason=reason,
                hardware_event_count=0,
                pixel_delta=0.0,
                pre_capture_sha256=None,
                post_capture_sha256=None,
            )
        )
    match = _CANON_LAW_1_COMPOSER_FORBIDDEN_RE.search(text)
    if match is not None:
        token = match.group(0)
        reason = f"{context}: forbidden Canon Law 1 hollowing shortcut {token!r}"
        raise CanonLawViolationError(
            InputPurityVerdict(
                ok=False,
                exit_code=INPUT_PURITY_EXIT_CODE,
                violations=(token,),
                reason=reason,
                hardware_event_count=0,
                pixel_delta=0.0,
                pre_capture_sha256=None,
                post_capture_sha256=None,
            )
        )


DiscoveredApp: Any = Any
DiscoveryReceipt: Any = Any
discover_universal_apps: Any = None
from fractalpus.smartscripts.dag import (
    PLAN_SCHEMA_VERSION,
    DagNode,
    DagPlan,
    canonical_hash,
    compile_dag,
)

DEFAULT_S2_PLANNER_MODEL: str = "deepseek/deepseek-v4.1-flash-1214:floor"

TIER_B_BOUNDARY_KEYWORDS: frozenset[str] = frozenset(
    {
        "captcha",
        "login",
        "sign in",
        "signin",
        "mfa",
        "2fa",
        "otp",
        "payment",
        "checkout",
        "billing",
        "credit card",
        "purchase",
        "wire transfer",
        "oauth consent",
    }
)

_TOKEN_RE = re.compile(r"[a-z0-9]+")
_OPENROUTER_URL = "https://openrouter.ai/api/v1/chat/completions"
_VALID_GH_CHANNELS: frozenset[str] = frozenset(
    {"native_api", "post_message", "uia", "send_input"}
)


def _slugify(value: str) -> str:
    tokens = _TOKEN_RE.findall(value.lower())
    return "_".join(tokens) if tokens else "app"


def _tokenize(text: str) -> set[str]:
    return {tok for tok in _TOKEN_RE.findall(text.lower()) if len(tok) >= 2}


def _detect_tier_b_triggers(goal: str) -> tuple[str, ...]:
    lowered = " ".join(goal.lower().split())
    matched = [kw for kw in sorted(TIER_B_BOUNDARY_KEYWORDS) if kw in lowered]
    return tuple(matched)


def _select_bridge(app: DiscoveredApp) -> str:
    channels = [str(ch).strip().lower() for ch in app.channels if str(ch).strip()]
    for preferred in ("python_api", "osc", "ipc", "cli_scripting", "cdp", "uia"):
        if preferred in channels:
            return preferred
    return channels[0] if channels else "uia"


def _select_gh_channel(app: DiscoveredApp, bridge: str) -> str:
    if bridge in _VALID_GH_CHANNELS:
        return bridge
    lower_channels = {str(ch).strip().lower() for ch in app.channels}
    for candidate in ("native_api", "post_message", "uia", "send_input"):
        if candidate in lower_channels:
            return candidate
    if any(ch in lower_channels for ch in ("python_api", "osc", "ipc", "cli_scripting")):
        return "native_api"
    return "uia"


def _infer_proof_modalities(app: DiscoveredApp) -> tuple[str, ...]:
    domain = app.domain.lower()
    channels = {str(ch).strip().lower() for ch in app.channels}
    modalities: list[str] = ["image"]
    if "audio" in domain or "osc" in channels:
        modalities.append("audio")
    return tuple(modalities)


def _match_apps_to_goal(
    goal: str,
    apps: Sequence[DiscoveredApp],
) -> list[DiscoveredApp]:
    if not apps:
        return []
    goal_tokens = _tokenize(goal)
    if not goal_tokens:
        return list(apps)
    matched: list[DiscoveredApp] = []
    for app in apps:
        app_text = " ".join(
            [
                app.display_name,
                app.app_id,
                app.domain,
                " ".join(app.channels),
            ]
        )
        app_tokens = _tokenize(app_text)
        if goal_tokens & app_tokens:
            matched.append(app)
    return matched if matched else list(apps)


def _build_lane(app: DiscoveredApp, index: int, bridge: str) -> ExecutionLane:
    slug = _slugify(app.app_id or app.display_name)
    lower_channels = {str(ch).strip().lower() for ch in app.channels}
    is_browser = "cdp" in lower_channels or "browser" in app.domain.lower()
    lane_id = f"lane_{index:02d}_{slug}"
    desktop_name = f"Fractalpus_GH_{index:02d}_{slug}"
    if is_browser:
        return ExecutionLane(
            lane_id=lane_id,
            lane_kind="private_chrome",
            desktop_name=desktop_name,
            profile_dir=f".ops/ghost_hands/profiles/{lane_id}",
            app_id=app.app_id,
            bridge=bridge,
        )
    return ExecutionLane(
        lane_id=lane_id,
        lane_kind="isolated_hdesk",
        desktop_name=desktop_name,
        profile_dir=None,
        app_id=app.app_id,
        bridge=bridge,
    )


def _app_summary(app: DiscoveredApp) -> dict[str, Any]:
    return {
        "app_id": app.app_id,
        "display_name": app.display_name,
        "domain": app.domain,
        "channels": list(app.channels),
        "bridge": _select_bridge(app),
    }


@dataclass(frozen=True)
class ExecutionLane:
    """Strictly disjoint execution lane assigned to a single discovered app."""

    lane_id: str
    lane_kind: str
    desktop_name: str | None
    profile_dir: str | None
    app_id: str
    bridge: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "lane_id": self.lane_id,
            "lane_kind": self.lane_kind,
            "desktop_name": self.desktop_name,
            "profile_dir": self.profile_dir,
            "app_id": self.app_id,
            "bridge": self.bridge,
        }


@dataclass(frozen=True)
class TierBGate:
    """Mandatory human-confirmation gate for Tier-B boundary triggers."""

    gate_id: str
    reason: str
    matched_triggers: tuple[str, ...]
    requires_human_confirmation: bool = True
    bypass_allowed: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "gate_id": self.gate_id,
            "reason": self.reason,
            "matched_triggers": list(self.matched_triggers),
            "requires_human_confirmation": self.requires_human_confirmation,
            "bypass_allowed": self.bypass_allowed,
        }


@dataclass(frozen=True)
class ProofGate:
    """Hosted ``jev-1.16.0`` visual/audio proof gate attached to an action or plan."""

    node_id: str
    target_step_id: str
    modalities: tuple[str, ...]
    model_slug: str
    wire_type: str
    reject_bare_ok_json: bool = True

    def to_dict(self) -> dict[str, Any]:
        return {
            "node_id": self.node_id,
            "target_step_id": self.target_step_id,
            "modalities": list(self.modalities),
            "model_slug": self.model_slug,
            "wire_type": self.wire_type,
            "reject_bare_ok_json": self.reject_bare_ok_json,
        }


@dataclass(frozen=True)
class CrossAppHandoffSpec:
    """Typed cross-app handoff artifact wired between consecutive app stages."""

    handoff_id: str
    from_step_id: str
    to_step_id: str
    from_app_id: str
    to_app_id: str
    artifact_name: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "handoff_id": self.handoff_id,
            "from_step_id": self.from_step_id,
            "to_step_id": self.to_step_id,
            "from_app_id": self.from_app_id,
            "to_app_id": self.to_app_id,
            "artifact_name": self.artifact_name,
        }


@dataclass(frozen=True)
class CompositionReceipt:
    """Immutable receipt returned by cross-app SmartScript DAG composition."""

    plan: DagPlan
    dag_sha256: str
    planner_mode: str
    planner_model: str
    jev_model_slug: str
    selected_apps: tuple[str, ...]
    lanes: tuple[ExecutionLane, ...]
    tier_b_gates: tuple[TierBGate, ...]
    proof_gates: tuple[ProofGate, ...]
    handoffs: tuple[CrossAppHandoffSpec, ...] = ()

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": PLAN_SCHEMA_VERSION,
            "dag_sha256": self.dag_sha256,
            "planner_mode": self.planner_mode,
            "planner_model": self.planner_model,
            "jev_model_slug": self.jev_model_slug,
            "selected_apps": list(self.selected_apps),
            "lanes": [lane.to_dict() for lane in self.lanes],
            "tier_b_gates": [gate.to_dict() for gate in self.tier_b_gates],
            "proof_gates": [gate.to_dict() for gate in self.proof_gates],
            "handoffs": [h.to_dict() for h in self.handoffs],
            "plan": self.plan.to_dict(),
        }


class CrossAppSmartScriptComposer:
    """Compose ``smartscript.v2`` cross-app DAGs from live app discovery."""

    def __init__(
        self,
        registry: DiscoveryReceipt | None = None,
        *,
        planner_model: str = DEFAULT_S2_PLANNER_MODEL,
        openrouter_api_key: str | None = None,
        s2_planner_fn: Callable[[str, list[dict[str, Any]]], dict[str, Any]] | None = None,
    ) -> None:
        self._registry = registry
        self.planner_model = planner_model
        self._openrouter_api_key = openrouter_api_key
        self._s2_planner_fn = s2_planner_fn

    def discover_registry(self) -> DiscoveryReceipt:
        """Discover installed apps via ``discover_universal_apps`` if not cached."""
        if self._registry is None:
            if not callable(discover_universal_apps):
                raise ValueError(
                    "No DiscoveryReceipt registry provided and discover_universal_apps is unavailable"
                )
            self._registry = discover_universal_apps()
        return self._registry

    def _plan_with_s2(
        self,
        goal: str,
        app_summaries: list[dict[str, Any]],
        *,
        allow_live_s2: bool,
    ) -> tuple[str, dict[str, Any]]:
        if self._s2_planner_fn is not None:
            result = self._s2_planner_fn(goal, app_summaries)
            if not isinstance(result, Mapping):
                raise ValueError(
                    f"s2_planner_fn must return a Mapping, got {type(result).__name__}"
                )
            return "injected_s2_planner", dict(result)

        api_key = self._openrouter_api_key or os.environ.get("OPENROUTER_API_KEY", "").strip()
        if allow_live_s2 and api_key:
            payload = {
                "model": self.planner_model,
                "messages": [
                    {
                        "role": "system",
                        "content": (
                            "Return a JSON object describing high-level cross-app workflow "
                            "actions keyed by app_id. Do not hardcode app names not listed."
                        ),
                    },
                    {
                        "role": "user",
                        "content": json.dumps(
                            {"goal": goal, "apps": app_summaries},
                            ensure_ascii=True,
                        ),
                    },
                ],
                "response_format": {"type": "json_object"},
            }
            req = urllib.request.Request(
                _OPENROUTER_URL,
                data=json.dumps(payload).encode("utf-8"),
                headers={
                    "Authorization": f"Bearer {api_key}",
                    "Content-Type": "application/json",
                },
                method="POST",
            )
            try:
                with urllib.request.urlopen(req, timeout=30) as resp:
                    body = json.loads(resp.read().decode("utf-8"))
                content = body["choices"][0]["message"]["content"]
                parsed = json.loads(content) if isinstance(content, str) else {}
                if isinstance(parsed, Mapping):
                    return "live_openrouter_s2", dict(parsed)
                return "live_openrouter_s2", {}
            except (urllib.error.URLError, KeyError, ValueError, OSError):
                return "deterministic_offline_fallback", {}

        return "deterministic_offline_fallback", {}

    def compose(
        self,
        goal: str,
        *,
        registry: DiscoveryReceipt | None = None,
        plan_id: str | None = None,
        allow_live_s2: bool = False,
    ) -> CompositionReceipt:
        """Compose and compile a validated ``smartscript.v2`` cross-app DAG."""
        if not isinstance(goal, str) or not goal.strip():
            raise ValueError("goal must be a non-empty string")
        if not isinstance(self.planner_model, str) or not self.planner_model.strip():
            raise ValueError("planner_model must be a non-empty string")
        if plan_id is not None and (not isinstance(plan_id, str) or not plan_id.strip()):
            raise ValueError("plan_id must be a non-empty string when provided")

        if callable(validate_canon_law_1):
            validate_canon_law_1(goal, context="cross_app_composer.goal")

        active_registry = registry if registry is not None else self.discover_registry()
        if active_registry is None or not hasattr(active_registry, "apps"):
            raise ValueError("registry must expose an 'apps' sequence")
        if not isinstance(active_registry.apps, Sequence) or isinstance(
            active_registry.apps, (str, bytes)
        ):
            raise TypeError("registry.apps must be a sequence of app descriptors")
        if not active_registry.apps:
            raise ValueError("registry contains no apps to compose")
        for idx, app in enumerate(active_registry.apps):
            app_id = getattr(app, "app_id", None)
            if not isinstance(app_id, str) or not app_id.strip():
                raise ValueError(
                    f"registry.apps[{idx}] must expose a non-empty string 'app_id'"
                )
            display_name = getattr(app, "display_name", None)
            if not isinstance(display_name, str) or not display_name.strip():
                raise ValueError(
                    f"registry.apps[{idx}] must expose a non-empty string 'display_name'"
                )
            domain = getattr(app, "domain", None)
            if not isinstance(domain, str):
                raise TypeError(
                    f"registry.apps[{idx}] must expose a string 'domain'"
                )
            channels = getattr(app, "channels", None)
            if not isinstance(channels, Sequence) or isinstance(channels, (str, bytes)):
                raise TypeError(
                    f"registry.apps[{idx}].channels must be a sequence of strings"
                )
        selected = _match_apps_to_goal(goal, active_registry.apps)
        if not selected:
            raise ValueError("no apps matched goal for composition")
        seen_app_ids: set[str] = set()
        for idx, app in enumerate(selected):
            app_id = getattr(app, "app_id", None)
            if not isinstance(app_id, str) or not app_id.strip():
                raise ValueError(
                    f"registry.apps[{idx}] must expose a non-empty string 'app_id'"
                )
            if app_id in seen_app_ids:
                raise ValueError(
                    f"Duplicate app_id {app_id!r} in registry.apps; lanes must be strictly disjoint"
                )
            seen_app_ids.add(app_id)
        app_summaries = [_app_summary(app) for app in selected]
        planner_mode, s2_plan = self._plan_with_s2(
            goal,
            app_summaries,
            allow_live_s2=allow_live_s2,
        )
        if isinstance(s2_plan, Mapping) and "actions" in s2_plan and s2_plan["actions"] is not None:
            if not isinstance(s2_plan["actions"], Mapping):
                raise ValueError(
                    f"s2_plan['actions'] must be a Mapping, got {type(s2_plan['actions']).__name__}"
                )
            s2_actions = s2_plan["actions"]
        else:
            s2_actions = {}
        tier_b_triggers = _detect_tier_b_triggers(goal)

        nodes: list[DagNode] = []
        lanes: list[ExecutionLane] = []
        tier_b_gates: list[TierBGate] = []
        proof_gates: list[ProofGate] = []
        handoffs: list[CrossAppHandoffSpec] = []
        per_app_proof_ids: list[str] = []
        prev_handoff_out: str | None = None

        for idx, app in enumerate(selected, start=1):
            slug = _slugify(app.app_id or app.display_name)
            bridge = _select_bridge(app)
            gh_channel = _select_gh_channel(app, bridge)
            lane = _build_lane(app, idx, bridge)
            lanes.append(lane)

            act_deps: list[str] = []
            if tier_b_triggers:
                gate_id = f"tier_b_gate_{idx:02d}_{slug}"
                reason = (
                    f"Tier-B boundary triggered for {app.display_name} "
                    f"({', '.join(tier_b_triggers)})"
                )
                tier_b_gates.append(
                    TierBGate(
                        gate_id=gate_id,
                        reason=reason,
                        matched_triggers=tier_b_triggers,
                        requires_human_confirmation=True,
                        bypass_allowed=False,
                    )
                )
                nodes.append(
                    DagNode(
                        id=gate_id,
                        kind="det",
                        spec={
                            "callable": "ghost_hands.tier_b_pause",
                            "effect_class": "human_gate",
                            "idempotent": False,
                            "tier_b_pause": True,
                            "requires_human_confirmation": True,
                            "bypass_allowed": False,
                            "matched_triggers": list(tier_b_triggers),
                            "app_id": app.app_id,
                            "lane_id": lane.lane_id,
                        },
                    )
                )
                act_deps.append(gate_id)

            act_id = f"act_{idx:02d}_{slug}"
            planned_action = (
                str(s2_actions.get(app.app_id, "")).strip()
                if isinstance(s2_actions, Mapping)
                else ""
            )
            action_label = planned_action or f"execute_workflow_step:{app.app_id}"
            if callable(validate_canon_law_1):
                validate_canon_law_1(
                    action_label,
                    context=f"cross_app_composer.step:{act_id}",
                )

            handoff_in: list[str] = [prev_handoff_out] if prev_handoff_out is not None else []
            handoff_out: str | None = None
            if len(selected) >= 2 and idx < len(selected):
                next_app = selected[idx]
                next_slug = _slugify(next_app.app_id or next_app.display_name)
                handoff_out = f"handoff_{idx:02d}_{slug}_to_{next_slug}.json"
                handoffs.append(
                    CrossAppHandoffSpec(
                        handoff_id=f"handoff_{idx:02d}_{slug}_to_{next_slug}",
                        from_step_id=act_id,
                        to_step_id=f"act_{idx + 1:02d}_{next_slug}",
                        from_app_id=app.app_id,
                        to_app_id=next_app.app_id,
                        artifact_name=handoff_out,
                    )
                )
            prev_handoff_out = handoff_out

            nodes.append(
                DagNode(
                    id=act_id,
                    kind="ghost_hands_act",
                    depends_on=tuple(act_deps),
                    spec={
                        "action": action_label,
                        "channel": gh_channel,
                        "app_id": app.app_id,
                        "bridge": bridge,
                        "lane_id": lane.lane_id,
                        "lane_kind": lane.lane_kind,
                        "isolated_hdesk": lane.desktop_name,
                        "private_chrome_profile": lane.profile_dir,
                        "tier_b_protected": True,
                        "execution_law": "canon_law_1_hybrid_read_hardware_write",
                        "hardware_input_only": True,
                        "perception_mode": "universal_readonly_uia_x11_plus_jev_vision",
                        "vision_landmark_model": MODEL_SLUG_JEV_1_16_0,
                        "zero_hardcoded_coordinates": True,
                        "handoff_out": handoff_out,
                        "handoff_in": list(handoff_in),
                        "deopt_policy": {
                            "on_selector_drift": "escalate_jev_s1",
                            "fallback_vision": True,
                            "emit_deopt_bailout": True,
                        },
                    },
                )
            )

            proof_id = f"proof_{idx:02d}_{slug}"
            modalities = _infer_proof_modalities(app)
            proof_gates.append(
                ProofGate(
                    node_id=proof_id,
                    target_step_id=act_id,
                    modalities=modalities,
                    model_slug=MODEL_SLUG_JEV_1_16_0,
                    wire_type="noul",
                    reject_bare_ok_json=True,
                )
            )
            nodes.append(
                DagNode(
                    id=proof_id,
                    kind="jev_s1",
                    depends_on=(act_id,),
                    spec={
                        "wire_type": "noul",
                        "model": MODEL_SLUG_JEV_1_16_0,
                        "target_step_id": act_id,
                        "proof_modalities": list(modalities),
                        "reject_bare_ok_json": True,
                        "require_media_evidence": True,
                        "question": (
                            f"Verify observable {'+'.join(modalities)} completion proof "
                            f"for {app.display_name} step '{act_id}'."
                        ),
                    },
                )
            )
            per_app_proof_ids.append(proof_id)

        parallel_id = "parallel_cross_app_lanes"
        nodes.append(
            DagNode(
                id=parallel_id,
                kind="parallel",
                depends_on=tuple(per_app_proof_ids),
                spec={
                    "max_concurrency": None,
                    "lane_ids": [lane.lane_id for lane in lanes],
                },
            )
        )

        final_proof_id = "final_cross_app_proof"
        final_modalities: tuple[str, ...] = tuple(
            dict.fromkeys(mod for gate in proof_gates for mod in gate.modalities)
        ) or ("image",)
        proof_gates.append(
            ProofGate(
                node_id=final_proof_id,
                target_step_id=parallel_id,
                modalities=final_modalities,
                model_slug=MODEL_SLUG_JEV_1_16_0,
                wire_type="noul",
                reject_bare_ok_json=True,
            )
        )
        nodes.append(
            DagNode(
                id=final_proof_id,
                kind="jev_s1",
                depends_on=tuple(per_app_proof_ids) + (parallel_id,),
                spec={
                    "wire_type": "noul",
                    "model": MODEL_SLUG_JEV_1_16_0,
                    "target_step_id": parallel_id,
                    "proof_modalities": list(final_modalities),
                    "reject_bare_ok_json": True,
                    "require_media_evidence": True,
                    "question": (
                        "Verify end-to-end cross-app completion proof across all "
                        "executed lanes for the composed goal."
                    ),
                },
            )
        )

        resolved_plan_id = plan_id or f"cross_app_{canonical_hash({'goal': goal, 'apps': [a.app_id for a in selected]})[:12]}"
        compiled = compile_dag(
            plan_id=resolved_plan_id,
            nodes=nodes,
            metadata={
                "goal": goal,
                "planner_mode": planner_mode,
                "planner_model": self.planner_model,
                "jev_model_slug": MODEL_SLUG_JEV_1_16_0,
                "selected_apps": [app.app_id for app in selected],
                "tier_b_triggers": list(tier_b_triggers),
            },
        )
        round_tripped = DagPlan.from_dict(compiled.to_dict())
        dag_sha256 = round_tripped.canonical_hash()

        receipt = CompositionReceipt(
            plan=round_tripped,
            dag_sha256=dag_sha256,
            planner_mode=planner_mode,
            planner_model=self.planner_model,
            jev_model_slug=MODEL_SLUG_JEV_1_16_0,
            selected_apps=tuple(app.app_id for app in selected),
            lanes=tuple(lanes),
            tier_b_gates=tuple(tier_b_gates),
            proof_gates=tuple(proof_gates),
            handoffs=tuple(handoffs),
        )
        verify_cross_app_handoffs(receipt)
        return receipt


def verify_cross_app_handoffs(receipt: CompositionReceipt) -> dict[str, Any]:
    """Fail-closed validator for cross-app handoff specs in a CompositionReceipt."""
    nodes_by_id: dict[str, DagNode] = {node.id: node for node in receipt.plan.nodes}
    seen_handoff_ids: set[str] = set()
    handoff_ids: list[str] = []

    for idx, h in enumerate(receipt.handoffs):
        for field_name in (
            "handoff_id",
            "from_step_id",
            "to_step_id",
            "from_app_id",
            "to_app_id",
            "artifact_name",
        ):
            val = getattr(h, field_name, None)
            if not isinstance(val, str) or not val.strip():
                raise ValueError(
                    f"handoffs[{idx}].{field_name} must be a non-empty string"
                )

        if ".." in h.artifact_name or "/" in h.artifact_name or "\\" in h.artifact_name:
            raise ValueError(
                f"handoffs[{idx}].artifact_name contains disallowed path traversal: {h.artifact_name!r}"
            )

        if h.handoff_id in seen_handoff_ids:
            raise ValueError(f"Duplicate handoff_id {h.handoff_id!r}")
        seen_handoff_ids.add(h.handoff_id)

        if h.from_step_id == h.to_step_id:
            raise ValueError(
                f"Self-handoff detected for step {h.from_step_id!r} (handoff_id={h.handoff_id!r})"
            )

        if h.from_step_id not in nodes_by_id:
            raise ValueError(
                f"handoffs[{idx}].from_step_id {h.from_step_id!r} not found in plan nodes"
            )
        if h.to_step_id not in nodes_by_id:
            raise ValueError(
                f"handoffs[{idx}].to_step_id {h.to_step_id!r} not found in plan nodes"
            )

        from_node = nodes_by_id[h.from_step_id]
        to_node = nodes_by_id[h.to_step_id]

        if from_node.spec.get("app_id") != h.from_app_id:
            raise ValueError(
                f"handoffs[{idx}].from_app_id {h.from_app_id!r} does not match "
                f"node {h.from_step_id!r} app_id {from_node.spec.get('app_id')!r}"
            )
        if to_node.spec.get("app_id") != h.to_app_id:
            raise ValueError(
                f"handoffs[{idx}].to_app_id {h.to_app_id!r} does not match "
                f"node {h.to_step_id!r} app_id {to_node.spec.get('app_id')!r}"
            )

        if from_node.spec.get("handoff_out") != h.artifact_name:
            raise ValueError(
                f"handoffs[{idx}].artifact_name {h.artifact_name!r} does not match "
                f"node {h.from_step_id!r} handoff_out {from_node.spec.get('handoff_out')!r}"
            )
        handoff_in = to_node.spec.get("handoff_in", [])
        if not isinstance(handoff_in, Sequence) or isinstance(handoff_in, (str, bytes)) or h.artifact_name not in handoff_in:
            raise ValueError(
                f"handoffs[{idx}].artifact_name {h.artifact_name!r} not listed in "
                f"node {h.to_step_id!r} handoff_in"
            )

        handoff_ids.append(h.handoff_id)

    return {
        "ok": True,
        "handoff_count": len(receipt.handoffs),
        "handoff_ids": handoff_ids,
    }


__all__ = [
    "DEFAULT_S2_PLANNER_MODEL",
    "TIER_B_BOUNDARY_KEYWORDS",
    "CanonLawViolationError",
    "CompositionReceipt",
    "CrossAppHandoffSpec",
    "CrossAppSmartScriptComposer",
    "ExecutionLane",
    "ProofGate",
    "TierBGate",
    "compose_cross_app_smartscript",
    "validate_canon_law_1",
    "verify_cross_app_handoffs",
]


def compose_cross_app_smartscript(
    goal: str,
    *,
    registry: DiscoveryReceipt | None = None,
    plan_id: str | None = None,
    allow_live_s2: bool = False,
    s2_planner_fn: Callable[[str, list[dict[str, Any]]], dict[str, Any]] | None = None,
) -> CompositionReceipt:
    """Convenience wrapper to compose a cross-app SmartScript DAG."""
    composer = CrossAppSmartScriptComposer(
        registry=registry,
        s2_planner_fn=s2_planner_fn,
    )
    return composer.compose(
        goal,
        registry=registry,
        plan_id=plan_id,
        allow_live_s2=allow_live_s2,
    )
