"""DAG node dispatch, speculative execution, and OpenRouter embedded-S2 helpers."""

from __future__ import annotations

import importlib
import json
import os
import shlex
import subprocess
import types
import urllib.error
import urllib.request
from collections.abc import Callable, Mapping, Sequence
from dataclasses import asdict, is_dataclass
from functools import partial
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    InsufficientBudgetError,
    estimate_hosted_jev_cost_usd,
)
from fractalpus.smartscripts.dag import (
    DEFAULT_EMBEDDED_S2_MODEL,
    DagNode,
    DagPlan,
    resolve_embedded_s2_default_model,
    resolve_escalate_s2_route,
)
from fractalpus.smartscripts.dag_cells.dag_graph_planner import (
    _plan_to_depot_manifest,
    _validate_finite_non_negative_number,
    _validate_non_negative_int,
    parse_immutable_ref,
)
from fractalpus.smartscripts.dag_cells.dag_receipt_builder import (
    DagExecutionError,
    NodeExecutionReceipt,
    _mk_receipt,
    _parse_json_output,
)
from fractalpus.smartscripts.jev_s1_adapter import JevQuestionPack, ask_s1_pack
from fractalpus.smartscripts.native_portal_bridge import (
    ParityReceipt,
    PortalStepReceipt,
    execute_v2_s0_node,
)
from fractalpus.smartscripts.parallel_fanout_executor import (
    FanoutExecutionReceipt,
    HeadroomSample,
    compute_dynamic_fanout_width,
    execute_parallel_fanout_wave,
)
from fractalpus.smartscripts.trajectory_cerebellum import (
    HybridNodeAnchor,
    SubPlaybookAnchor,
)
from fractalpus.smartscripts_cells.dag_and_fleet_helpers import (
    _extract_portal_verb_params,
    _invoke_callable,
    _invoke_portal_verb_handler,
    _load_openrouter_api_key,
    _redact_embedded_s2_text,
    estimate_embedded_s2_cost_usd,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

try:
    from smartscript_depot.core.algebra import ExecContext as _DepotExecContext
    from smartscript_depot.core.algebra import Invoke as _DepotInvoke
    from smartscript_depot.core.executor import DagExecutor as _DepotDagExecutor
    from smartscript_depot.core.factory import (
        SmartScriptFactory as _DepotSmartScriptFactory,
    )

    HAS_SMARTSCRIPT_DEPOT: bool = True
except ImportError:
    _DepotExecContext = None  # type: ignore[assignment,misc]
    _DepotInvoke = None  # type: ignore[assignment,misc]
    _DepotDagExecutor = None  # type: ignore[assignment,misc]
    _DepotSmartScriptFactory = None  # type: ignore[assignment,misc]
    HAS_SMARTSCRIPT_DEPOT = False

try:
    from smartscript_depot.frontier.speculative import Race as _DepotRace
    from smartscript_depot.frontier.speculative import Speculate as _DepotSpeculate

    HAS_SMARTSCRIPT_DEPOT_FRONTIER: bool = True
except ImportError:
    _DepotRace = None  # type: ignore[assignment,misc]
    _DepotSpeculate = None  # type: ignore[assignment,misc]
    HAS_SMARTSCRIPT_DEPOT_FRONTIER = False

OPENROUTER_CHAT_COMPLETIONS_URL: str = "https://openrouter.ai/api/v1/chat/completions"


def _invoke_openrouter_embedded_s2(
    *,
    prompt: str,
    system_prompt: str | None = None,
    model: str = DEFAULT_EMBEDDED_S2_MODEL,
    max_tokens: int | None = None,
    temperature: float | None = None,
    output_schema: Any = "text",
    base_url: str | None = None,
    timeout_s: float = 30.0,
) -> dict[str, Any]:
    """Call embedded S2 via ``fractalpus.intel.openrouter_client`` if present, else stdlib HTTP."""
    _validate_finite_non_negative_number(timeout_s, "timeout_s")
    _validate_non_negative_int(max_tokens, "max_tokens", allow_none=True)
    _validate_finite_non_negative_number(temperature, "temperature", allow_none=True)
    redacted_prompt = _redact_embedded_s2_text(prompt)
    redacted_system = _redact_embedded_s2_text(system_prompt) if system_prompt else None

    if base_url is None and not os.environ.get("OPENROUTER_BASE_URL"):
        try:
            or_mod = importlib.import_module("fractalpus.intel.openrouter_client")
            chat_fn = getattr(or_mod, "chat_completion", None) or getattr(or_mod, "complete", None)
            if callable(chat_fn):
                return dict(
                    chat_fn(
                        prompt=redacted_prompt,
                        system_prompt=redacted_system,
                        model=model,
                        max_tokens=max_tokens,
                        temperature=temperature,
                    )
                )
        except ImportError:
            pass

    api_key = _load_openrouter_api_key()
    if not api_key:
        return {"status": "unconfigured", "reason": "OPENROUTER_API_KEY missing", "model": model}

    url = base_url or os.environ.get("OPENROUTER_BASE_URL") or OPENROUTER_CHAT_COMPLETIONS_URL
    messages: list[dict[str, str]] = []
    if redacted_system:
        messages.append({"role": "system", "content": redacted_system})
    messages.append({"role": "user", "content": redacted_prompt})

    provider_cfg: dict[str, Any] = {"sort": "price", "allow_fallbacks": True}
    payload: dict[str, Any] = {"model": model, "messages": messages}
    if max_tokens is not None:
        payload["max_tokens"] = int(max_tokens)
    if temperature is not None:
        payload["temperature"] = float(temperature)
    if output_schema == "json_object" or isinstance(output_schema, Mapping):
        payload["response_format"] = {"type": "json_object"}
        provider_cfg["require_parameters"] = True
    payload["provider"] = provider_cfg

    req = urllib.request.Request(
        url,
        data=json.dumps(payload).encode("utf-8"),
        headers={
            "Authorization": f"Bearer {api_key}",
            "Content-Type": "application/json",
            "X-Title": "Fractalpus SmartScripts Embedded-S2",
        },
        method="POST",
    )
    try:
        with urllib.request.urlopen(req, timeout=timeout_s) as resp:
            raw_resp = json.loads(resp.read().decode("utf-8"))
    except (urllib.error.URLError, urllib.error.HTTPError, TimeoutError, OSError, ValueError) as exc:
        return {"status": "error", "error": f"{type(exc).__name__}: {exc}", "model": model}

    choices = raw_resp.get("choices") or []
    content = ""
    if choices and isinstance(choices[0], Mapping):
        msg = choices[0].get("message") or {}
        if isinstance(msg, Mapping):
            content = str(msg.get("content") or "")
    usage = raw_resp.get("usage") or {}
    return {
        "status": "ok",
        "content": content,
        "model": str(raw_resp.get("model") or model),
        "input_tokens": int(usage.get("prompt_tokens", 0) or 0),
        "output_tokens": int(usage.get("completion_tokens", 0) or 0),
        "cache_hit": bool(raw_resp.get("cache_hit", False)),
    }


def execute_dag_wave_with_backpressure(
    wave: Sequence[DagNode],
    runner: Callable[[DagNode], Any],
    *,
    wave_id: str = "wave-0",
    sample: HeadroomSample | None = None,
    requested_width: int | None = None,
    receipt_path: str | Path | None = None,
) -> FanoutExecutionReceipt:
    """Execute a dependency-resolved DAG wave using RAM/CPU-governed parallel fanout."""
    tasks: list[Callable[[], Any]] = [partial(runner, node) for node in wave]
    node_ids = [node.id for node in wave]
    eff_requested = max(1, int(requested_width if requested_width is not None else max(1, len(wave))))
    if sample is not None:
        compute_dynamic_fanout_width(sample, eff_requested)
    return execute_parallel_fanout_wave(
        tasks,
        wave_id=wave_id,
        node_ids=node_ids,
        sample=sample,
        requested_width=eff_requested,
        receipt_path=receipt_path,
    )


def run_speculative_race(
    arms: Mapping[str, Callable[..., Any]] | Sequence[Callable[..., Any]],
    payload: Any = None,
    *,
    judge: Callable[..., bool] | None = None,
    quorum: int = 1,
    timeout_s: float | None = None,
    cancel_losers: bool = True,
) -> dict[str, Any]:
    """Run concurrent hedged arms via ``smartscript_depot.frontier.speculative.Race``."""
    _validate_non_negative_int(quorum, "quorum")
    _validate_finite_non_negative_number(timeout_s, "timeout_s", allow_none=True)
    if HAS_SMARTSCRIPT_DEPOT_FRONTIER and _DepotRace is not None:
        receipt = _DepotRace(
            arms,
            judge=judge,
            quorum=quorum,
            timeout_s=timeout_s,
            cancel_losers=cancel_losers,
        ).run(payload)
        out = receipt.to_dict()
        out["backend"] = "smartscript_depot"
        return out
    arm_items = list(arms.items()) if isinstance(arms, Mapping) else [(f"arm_{i}", fn) for i, fn in enumerate(arms)]
    arm_id, fn = arm_items[0]
    val = _invoke_callable(fn, payload if isinstance(payload, Mapping) else {})
    return {"combinator": "Race", "ok": True, "winner_id": arm_id, "winner_value": val, "verdict": "OK", "backend": "fallback"}


def run_speculative_pair(
    fast_arm: Callable[..., Any],
    deep_arm: Callable[..., Any],
    payload: Any = None,
    *,
    confidence_threshold: float = 0.85,
    judge: Callable[..., bool] | None = None,
    timeout_s: float | None = None,
    parallel_launch: bool = True,
) -> dict[str, Any]:
    """Run speculative fast+deep execution via ``smartscript_depot.frontier.speculative.Speculate``."""
    _validate_finite_non_negative_number(confidence_threshold, "confidence_threshold")
    _validate_finite_non_negative_number(timeout_s, "timeout_s", allow_none=True)
    if HAS_SMARTSCRIPT_DEPOT_FRONTIER and _DepotSpeculate is not None:
        receipt = _DepotSpeculate(
            fast_arm,
            deep_arm,
            confidence_threshold=confidence_threshold,
            judge=judge,
            timeout_s=timeout_s,
            parallel_launch=parallel_launch,
        ).run(payload)
        out = receipt.to_dict()
        out["backend"] = "smartscript_depot"
        return out
    val = _invoke_callable(fast_arm, payload if isinstance(payload, Mapping) else {})
    return {"combinator": "Speculate", "ok": True, "winner_id": "fast", "winner_value": val, "verdict": "OK", "backend": "fallback"}


def compose_dag_smartscript(
    name: str,
    graph: Any,
    *,
    version: str = "0.2.0",
    ability: str = "",
) -> type[Any]:
    """Lift an algebraic ``Comb`` graph into a ``SmartScript`` subclass via ``SmartScriptFactory``."""
    if not HAS_SMARTSCRIPT_DEPOT or _DepotSmartScriptFactory is None:
        raise RuntimeError("smartscript-depot is required for compose_dag_smartscript()")
    return _DepotSmartScriptFactory.compose(name, graph, version=version, ability=ability)


def execute_depot_manifest(
    plan: DagPlan | Mapping[str, Any],
    *,
    context: Mapping[str, Any] | None = None,
    router: Any = None,
) -> dict[str, Any]:
    """Execute a plan directly through ``smartscript_depot.core.executor.DagExecutor``."""
    if not HAS_SMARTSCRIPT_DEPOT or _DepotDagExecutor is None:
        from fractalpus.smartscripts.dag_executor import HybridDagExecutor

        receipt = HybridDagExecutor().execute(plan, context=context)
        return receipt.to_dict()
    manifest = _plan_to_depot_manifest(plan)
    run_receipt = _DepotDagExecutor(router=router).execute(manifest, context=dict(context or {}))
    out = run_receipt.to_dict()
    out["backend"] = "smartscript_depot"
    return out



def _extract_hybrid_anchor(node: DagNode) -> HybridNodeAnchor | None:
    raw = node.spec.get("hybrid_anchor")
    if isinstance(raw, HybridNodeAnchor):
        return raw
    if isinstance(raw, Mapping) and "node_tier" in raw:
        try:
            return HybridNodeAnchor(
                node_tier=str(raw["node_tier"]),
                prompt_template=str(raw.get("prompt_template", "")),
                expected_schema=dict(raw["expected_schema"]) if isinstance(raw.get("expected_schema"), Mapping) else {},
                confidence_threshold=float(raw.get("confidence_threshold", 0.8)),
                model_id=str(raw.get("model_id", HOSTED_JEV_MODEL_ID)),
                fallback_to_system2=bool(raw.get("fallback_to_system2", True)),
            )
        except Exception:  # noqa: BLE001
            return None
    return None


def _build_step_proxy(node: DagNode, hybrid_anchor: HybridNodeAnchor | None) -> types.SimpleNamespace:
    meta = node.spec.get("metadata", {})
    return types.SimpleNamespace(
        action=node.kind,
        params=node.spec,
        metadata=meta if isinstance(meta, Mapping) else {},
        desktop_anchor=None,
        browser_anchor=None,
        cli_anchor=None,
        sub_playbook_anchor=None,
        hybrid_anchor=hybrid_anchor,
    )


# ---------------------------------------------------------------------------
# HybridDagExecutor node runner implementations
# ---------------------------------------------------------------------------


def run_det_node(executor: Any, node: DagNode, context: Mapping[str, Any]) -> Any:
    spec = node.spec
    if spec.get("use_native_portal") or ("command_argv" in spec and spec["command_argv"] is not None):
        raw_inputs: dict[str, Any] = dict(context["inputs"]) if isinstance(context.get("inputs"), Mapping) else {}
        if isinstance(spec.get("inputs"), Mapping):
            raw_inputs.update(spec["inputs"])
        receipt = execute_v2_s0_node(
            node, inputs=raw_inputs, native_bin=spec.get("native_bin"),
            dry_run=bool(spec.get("dry_run", False)),
            prefer_native=bool(spec.get("prefer_native", True)),
            verify_parity=bool(spec.get("verify_parity", False)),
        )
        if isinstance(receipt, ParityReceipt):
            if receipt.native.bucket_a_blocked or receipt.python.bucket_a_blocked:
                raise DagExecutionError(receipt.native.error or receipt.python.error or "bucket_a_blocked")
            return {
                "returncode": receipt.native.exit_code, "stdout": receipt.native.stdout,
                "stderr": receipt.native.stderr, "engine": receipt.native.engine,
                "differential_match": receipt.differential_match, "parity_receipt": receipt.to_dict(),
            }
        if isinstance(receipt, PortalStepReceipt):
            if receipt.bucket_a_blocked or (not receipt.ok and receipt.engine == "guard"):
                raise DagExecutionError(receipt.error or "bucket_a_blocked")
            return {
                "returncode": receipt.exit_code, "stdout": receipt.stdout, "stderr": receipt.stderr,
                "engine": receipt.engine, "fallback_used": receipt.fallback_used,
                "fallback_reason": receipt.fallback_reason, "coerced_inputs": receipt.coerced_inputs,
            }

    explicit_verb = spec.get("portal_verb")
    verb_id_raw = explicit_verb if explicit_verb is not None else spec.get("target_id")
    if isinstance(verb_id_raw, str) and verb_id_raw.strip():
        handler = executor._resolve_portal_verb_handler(verb_id_raw.strip())
        if handler is not None:
            return _invoke_portal_verb_handler(handler, _extract_portal_verb_params(spec), context)
        if explicit_verb is not None:
            raise DagExecutionError(f"Portal verb {verb_id_raw.strip()!r} not registered")

    if "callable" in spec and spec["callable"] is not None:
        name = spec["callable"]
        fn = name if callable(name) else executor.callables.get(str(name))
        if not callable(fn):
            raise DagExecutionError(f"Deterministic callable {name!r} not registered")
        if HAS_SMARTSCRIPT_DEPOT and _DepotInvoke is not None:
            res = _DepotInvoke("local", fn=lambda inp, _ctx: _invoke_callable(fn, inp))(context, _DepotExecContext(inputs=dict(context)))
            if not res.ok:
                raise DagExecutionError(res.error or "det_callable_failed")
            return res.value
        return _invoke_callable(fn, context)

    if "command" in spec and spec["command"] is not None:
        cmd = spec["command"]
        argv = shlex.split(cmd) if isinstance(cmd, str) else [str(x) for x in cmd]
        proc = subprocess.run(argv, shell=False, capture_output=True, text=True, check=False, **windows_silent_subprocess_kwargs())
        return {"returncode": proc.returncode, "stdout": proc.stdout, "stderr": proc.stderr}

    return {"ref": spec["ref"]} if "ref" in spec else {"node_id": node.id, "kind": "det"}

def run_call_node(executor: Any, node: DagNode, context: Mapping[str, Any]) -> tuple[Any, str | None, dict[str, Any]]:
    spec = node.spec
    explicit_verb = spec.get("portal_verb")
    verb_id_raw = explicit_verb if explicit_verb is not None else spec.get("target_id")
    if isinstance(verb_id_raw, str) and verb_id_raw.strip():
        handler = executor._resolve_portal_verb_handler(verb_id_raw.strip())
        if handler is not None:
            return _invoke_portal_verb_handler(handler, _extract_portal_verb_params(spec), context), None, {}
        if explicit_verb is not None:
            return None, f"Portal verb {verb_id_raw.strip()!r} not registered", {}
    if executor.subplaybook_executor is not None:
        return executor.subplaybook_executor(node, context), None, {}
    if executor.subplaybook_composer is not None:
        pid, digest = parse_immutable_ref(str(spec.get("ref") or ""))
        bindings = dict(spec["input_bindings"]) if isinstance(spec.get("input_bindings"), Mapping) else {}
        anchor = SubPlaybookAnchor(
            target_playbook_id=pid, target_version=spec.get("target_version"),
            target_sha256=digest, input_bindings=bindings,
        )
        rec = executor.subplaybook_composer.invoke(anchor, context, use_cache=bool(spec.get("use_cache", True)))
        return rec.to_dict(), None, {
            "cache_hit": bool(rec.cache_hit),
            "tokens_used": int(rec.tokens_used),
            "estimated_cost_usd": float(rec.estimated_cost_usd),
        }
    return None, "No subplaybook_composer or subplaybook_executor configured", {}

def run_jev_s1_node(
    executor: Any,
    node: DagNode,
    *,
    wave_index: int,
    context: Mapping[str, Any],
    node_breakers: list[dict[str, Any]],
    t0: float,
) -> NodeExecutionReceipt:
    model_id = str(node.spec.get("model_id", HOSTED_JEV_MODEL_ID))
    is_packed = (
        ("questions" in node.spec and node.spec["questions"] is not None)
        or ("question_pack" in node.spec and node.spec["question_pack"] is not None)
    )
    wire_questions: Any = node.spec.get("questions", ())
    if is_packed:
        raw_questions = (
            node.spec.get("questions")
            if node.spec.get("questions") is not None
            else node.spec.get("question_pack")
        )
        normalized_qs: list[dict[str, Any]] = []
        if isinstance(raw_questions, Sequence) and not isinstance(raw_questions, (str, bytes)):
            for item in raw_questions:
                if isinstance(item, Mapping):
                    q = dict(item)
                    if "type" not in q and "wire_type" in q:
                        q["type"] = q["wire_type"]
                    normalized_qs.append(q)
                else:
                    normalized_qs.append(item)  # type: ignore[arg-type]
        pack = JevQuestionPack(
            questions=normalized_qs,
            reverse_choices=bool(node.spec.get("debias_choice", True)),
        )
        wire_questions = pack.to_wire_questions()
    try:
        decision = ask_s1_pack(
            node.spec.get("state", context.get("state", {})),
            wire_questions,
            model=model_id,
            budget_ledger=executor.budget_ledger,
            budget_scope=executor.budget_scope,
            conformal_gate=executor.conformal_gate,
            ask_pack_fn=executor.ask_pack_fn,
        )
    except InsufficientBudgetError as exc:
        return _mk_receipt(node, wave_index, "tier2_jev_s1", "blocked", t0, node_breakers, jev_model_id=model_id, error=f"InsufficientBudgetError: {exc}")

    in_tok, out_tok = int(decision.input_tokens or 0), int(decision.output_tokens or 0)
    status, tri_state = "ok", decision.tri_state
    output: dict[str, Any] = {"answer": decision.answer, "skipped_reason": decision.skipped_reason, "answered_model": decision.answered_model}
    if is_packed:
        raw_vrs = getattr(decision, "verification_records", None) or {}
        serialized_vrs: dict[str, Any] = {}
        score_mad_confidence: dict[str, Any] = {}
        if isinstance(raw_vrs, Mapping):
            for qid, rec in raw_vrs.items():
                if callable(getattr(rec, "to_dict", None)):
                    serialized_vrs[str(qid)] = rec.to_dict()
                elif is_dataclass(rec) and not isinstance(rec, type):
                    serialized_vrs[str(qid)] = asdict(rec)
                else:
                    serialized_vrs[str(qid)] = rec
                mad_conf = getattr(rec, "mad_confidence", None)
                if mad_conf is not None:
                    score_mad_confidence[str(qid)] = mad_conf
        output["per_question_confidences"] = dict(getattr(decision, "per_question_confidences", {}) or {})
        output["per_question_answers"] = dict(getattr(decision, "per_question_answers", {}) or {})
        output["verification_records"] = serialized_vrs
        output["score_mad_confidence"] = score_mad_confidence
        output["debiasing"] = {
            "enabled": bool(node.spec.get("debias_choice", True)),
            "packing_mode": node.spec.get("packing_mode"),
            "ecoc_config": node.spec.get("ecoc_config"),
        }
    if decision.status == "error" or (decision.skipped_reason and decision.answer is None):
        status, tri_state = "escalated", "escalate"
        handler = executor._get_effective_s2_handler()
        if handler is not None:
            route_info = resolve_escalate_s2_route(gear=node.spec.get("gear"), tier=str(node.spec.get("tier", "peer_sniper")))
            output["escalation_route"] = route_info
            output["s2_result"] = handler(node, context, route_info)
    return _mk_receipt(
        node, wave_index, "tier2_jev_s1", status, t0, node_breakers,
        tokens_used=in_tok + out_tok, input_tokens=in_tok, output_tokens=out_tok,
        estimated_cost_usd=estimate_hosted_jev_cost_usd(in_tok, out_tok) or 0.0,
        jev_call_id=decision.call_id, jev_model_id=decision.answered_model or model_id,
        tri_state=tri_state, output=output,
        error=decision.skipped_reason if status == "escalated" else None,
    )

def run_embedded_s2_node(
    executor: Any,
    node: DagNode,
    *,
    wave_index: int,
    context: Mapping[str, Any],
    outputs: Mapping[str, Any],
    node_breakers: list[dict[str, Any]],
    t0: float,
) -> NodeExecutionReceipt:
    spec = node.spec
    model_id = str(spec.get("model") or resolve_embedded_s2_default_model())
    template = str(spec.get("prompt_template") or spec.get("prompt") or "")
    system_prompt = spec.get("system_prompt")
    output_schema = spec.get("output_schema", "text")
    max_tokens, temperature = spec.get("max_tokens"), spec.get("temperature")
    verify_with_jev_s1 = bool(spec.get("verify_with_jev_s1", False))
    fallback_kind = spec.get("fallback_kind")

    render_vars: dict[str, Any] = {**context, **outputs}
    bindings = spec.get("input_bindings")
    if isinstance(bindings, Mapping):
        for var_name, src_key in bindings.items():
            if isinstance(src_key, str):
                render_vars[str(var_name)] = outputs[src_key] if src_key in outputs else context.get(src_key, src_key)
            else:
                render_vars[str(var_name)] = src_key

    class _SafeDict(dict[str, Any]):
        def __missing__(self, key: str) -> str:
            return "{" + key + "}"

    rendered_prompt = template.format_map(_SafeDict(render_vars))
    est_in = max(1, len(rendered_prompt) // 4)
    est_out = int(max_tokens) if isinstance(max_tokens, int) and max_tokens > 0 else 256
    reservation_id: str | None = None
    if executor.budget_ledger is not None:
        try:
            reservation_id = executor.budget_ledger.reserve(
                agent_id=f"embedded_s2:{node.id}",
                scope_key=executor.budget_scope,
                estimated_usd=estimate_embedded_s2_cost_usd(est_in, est_out),
            ).reservation_id
        except InsufficientBudgetError as exc:
            return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "blocked", t0, node_breakers, model_id=model_id, error=f"InsufficientBudgetError: {exc}")

    def _fallback(reason: str, unconfigured: bool = False) -> NodeExecutionReceipt:
        if executor.budget_ledger is not None and reservation_id is not None:
            try:
                executor.budget_ledger.rollback(reservation_id, reason=reason)
            except Exception:  # noqa: BLE001, S110
                pass
        if fallback_kind == "det":
            fn = executor.callables.get(str(spec.get("fallback_callable", "")))
            return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "fallback", t0, node_breakers, model_id=model_id, output={"fallback_kind": "det", "value": _invoke_callable(fn, context) if callable(fn) else None, "reason": reason}, error=reason)
        if fallback_kind == "escalate_s2":
            route = resolve_escalate_s2_route(gear=spec.get("gear"), tier=str(spec.get("tier", "peer_sniper")))
            s2_res = executor.s2_handler(node, context, route) if executor.s2_handler is not None else None
            return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "fallback", t0, node_breakers, model_id=model_id, output={"fallback_kind": "escalate_s2", "route": route, "s2_result": s2_res, "reason": reason}, error=reason)
        if fallback_kind == "hold":
            return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "fallback", t0, node_breakers, model_id=model_id, output={"fallback_kind": "hold", "verdict": "hold", "reason": reason}, error=reason)
        return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "skipped_unconfigured" if unconfigured else "error", t0, node_breakers, model_id=model_id, error=reason)

    try:
        if executor.embedded_s2_fn is not None:
            resp = dict(executor.embedded_s2_fn(prompt=rendered_prompt, system_prompt=system_prompt, model=model_id, output_schema=output_schema, max_tokens=max_tokens, temperature=temperature, node=node, context=context))
        else:
            resp = _invoke_openrouter_embedded_s2(prompt=rendered_prompt, system_prompt=system_prompt, model=model_id, max_tokens=max_tokens, temperature=temperature, output_schema=output_schema, base_url=spec.get("base_url") or executor.openrouter_base_url)
    except Exception as exc:  # noqa: BLE001
        return _fallback(f"{type(exc).__name__}: {exc}")

    resp_status = str(resp.get("status", "ok")).lower()
    if resp_status == "unconfigured":
        return _fallback(str(resp.get("reason") or "OPENROUTER_API_KEY missing"), unconfigured=True)
    if resp_status == "error":
        return _fallback(str(resp.get("error") or "embedded_s2_call_failed"))

    in_tok = int(resp.get("input_tokens", est_in) or 0)
    out_tok = int(resp.get("output_tokens", 0) or 0)
    cache_hit = bool(resp.get("cache_hit", False))
    actual_cost = estimate_embedded_s2_cost_usd(in_tok, out_tok, cache_hit=cache_hit)
    used_model = str(resp.get("model") or model_id)
    if executor.budget_ledger is not None and reservation_id is not None:
        try:
            executor.budget_ledger.commit(reservation_id, actual_usd=actual_cost)
        except Exception:  # noqa: BLE001, S110
            pass

    raw_content = resp.get("content", "")
    parsed_content: Any = raw_content
    if output_schema == "json_object" or isinstance(output_schema, Mapping):
        ok_json, parsed_obj = (True, dict(raw_content)) if isinstance(raw_content, Mapping) else _parse_json_output(str(raw_content))
        if not ok_json or not isinstance(parsed_obj, Mapping):
            return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "error", t0, node_breakers, tokens_used=in_tok + out_tok, input_tokens=in_tok, output_tokens=out_tok, estimated_cost_usd=actual_cost, model_id=used_model, output={"raw_content": raw_content, "model": used_model}, error="output_schema_validation_failed: expected JSON object", cache_hit=cache_hit)
        if isinstance(output_schema, Mapping):
            missing_keys = [k for k in output_schema if k not in parsed_obj]
            if missing_keys:
                return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "error", t0, node_breakers, tokens_used=in_tok + out_tok, input_tokens=in_tok, output_tokens=out_tok, estimated_cost_usd=actual_cost, model_id=used_model, output={"parsed": dict(parsed_obj), "model": used_model}, error=f"output_schema_validation_failed: missing required keys {sorted(missing_keys)}", cache_hit=cache_hit)
        parsed_content = dict(parsed_obj)

    out_payload: dict[str, Any] = {"content": parsed_content, "model": used_model}
    tri_state: str | None = None
    if verify_with_jev_s1:
        jd = ask_s1_pack(
            {"prompt": rendered_prompt, "embedded_s2_output": parsed_content},
            [{"id": "claims_match_receipts", "type": "noul", "prompt": "Do the embedded_s2 output claims match the provided inputs and receipts?"}],
            model=HOSTED_JEV_MODEL_ID, budget_ledger=executor.budget_ledger, budget_scope=executor.budget_scope,
            conformal_gate=executor.conformal_gate, ask_pack_fn=executor.ask_pack_fn,
        )
        tri_state = jd.tri_state
        out_payload["jev_s1_verification"] = {"status": jd.status, "answer": jd.answer, "tri_state": jd.tri_state, "skipped_reason": jd.skipped_reason}
    return _mk_receipt(node, wave_index, "tier_2_5_embedded_s2", "ok", t0, node_breakers, tokens_used=in_tok + out_tok, input_tokens=in_tok, output_tokens=out_tok, estimated_cost_usd=actual_cost, model_id=used_model, tri_state=tri_state, output=out_payload, cache_hit=cache_hit)

def run_agentic_explore_node(
    executor: Any,
    node: DagNode,
    *,
    wave_index: int,
    context: Mapping[str, Any],
    outputs: Mapping[str, Any],
    node_breakers: list[dict[str, Any]],
    t0: float,
) -> NodeExecutionReceipt:
    spec = node.spec
    engine_ctx = {**context, **outputs}
    goal = str(spec.get("goal") or spec.get("prompt") or "")
    initial_files, output_schema = spec.get("initial_files"), spec.get("output_schema")

    if executor.agentic_engine is not None:
        if callable(getattr(executor.agentic_engine, "run", None)):
            raw_result = executor.agentic_engine.run(goal, context=engine_ctx, initial_files=initial_files, output_schema=output_schema)
        else:
            raw_result = executor.agentic_engine(goal, context=engine_ctx, initial_files=initial_files, output_schema=output_schema, node=node)
    else:
        try:
            from fractalpus.smartscripts.agentic_engine import (
                SmartScriptAgenticEngine,
            )
        except ImportError as exc:
            return _mk_receipt(node, wave_index, "tier_2_5_agentic_explore", "escalated", t0, node_breakers, tri_state="escalate", output={"g8_verdict": "escalate", "status": "intelligence_unavailable", "error": str(exc)}, error=f"agentic_engine_unavailable: {exc}")
        ek: dict[str, Any] = {"repo_root": executor.repo_root if executor.repo_root is not None else "."}
        for k in ("toolset", "system_prompt", "model", "jev_pre_gate", "jev_final_check"):
            if spec.get(k) is not None:
                ek[k] = spec[k]
        raw_result = SmartScriptAgenticEngine(**ek).run(goal, context=engine_ctx, initial_files=initial_files, output_schema=output_schema)

    if callable(getattr(raw_result, "to_dict", None)):
        rd = dict(raw_result.to_dict())
    elif is_dataclass(raw_result) and not isinstance(raw_result, type):
        rd = asdict(raw_result)
    elif isinstance(raw_result, Mapping):
        rd = dict(raw_result)
    else:
        rd = {"status": "error", "result": str(raw_result)}

    rec_status = str(rd.get("status") or "")
    if rec_status == "ok":
        node_status, g8_v, tri, err = "ok", "proceed", "proceed", None
    elif rec_status in {"intelligence_unavailable", "escalated"}:
        node_status, g8_v, tri, err = "escalated", "escalate", "escalate", str(rd.get("error") or rd.get("reason") or rec_status)
    else:
        node_status, g8_v, tri, err = "escalated", "hold", "hold", str(rd.get("error") or rd.get("reason") or rec_status or "non_ok_status")

    in_tok, out_tok = int(rd.get("input_tokens") or 0), int(rd.get("output_tokens") or 0)
    tokens_used = int(rd["tokens_used"]) if rd.get("tokens_used") is not None else (in_tok + out_tok)
    model_id = str(rd.get("served_model") or rd.get("model")) if (rd.get("served_model") or rd.get("model")) is not None else None
    jev_ids = rd.get("jev_call_ids")
    jev_call_id = (
        str(jev_ids[0]) if isinstance(jev_ids, Sequence) and not isinstance(jev_ids, (str, bytes)) and jev_ids and jev_ids[0] is not None
        else (str(rd["jev_call_id"]) if rd.get("jev_call_id") is not None else None)
    )
    return _mk_receipt(
        node, wave_index, "tier_2_5_agentic_explore", node_status, t0, node_breakers,
        tokens_used=tokens_used, input_tokens=in_tok, output_tokens=out_tok,
        estimated_cost_usd=float(rd.get("estimated_cost_usd") or 0.0),
        jev_call_id=jev_call_id, model_id=model_id, tri_state=tri,
        output={"g8_verdict": g8_v, "status": rec_status, "model": model_id, "agentic_receipt": rd}, error=err,
    )

def run_escalate_s2_node(
    executor: Any,
    node: DagNode,
    *,
    wave_index: int,
    context: Mapping[str, Any],
    node_breakers: list[dict[str, Any]],
    t0: float,
) -> NodeExecutionReceipt:
    route_info = resolve_escalate_s2_route(gear=node.spec.get("gear"), tier=str(node.spec.get("tier", "peer_sniper")))
    handler = executor._get_effective_s2_handler()
    if handler is not None:
        res = handler(node, context, route_info)
        if isinstance(res, Mapping) and str(res.get("status", "ok")).lower() in {"error", "unavailable", "unconfigured"}:
            return _mk_receipt(
                node, wave_index, "tier3_escalate_s2", "escalated", t0, node_breakers,
                output={"route": route_info, "result": res},
                error=str(res.get("error") or res.get("status")),
            )
        return _mk_receipt(node, wave_index, "tier3_escalate_s2", "ok", t0, node_breakers, output={"route": route_info, "result": res})
    return _mk_receipt(node, wave_index, "tier3_escalate_s2", "escalated", t0, node_breakers, output={"route": route_info}, error="s2_handler_unavailable")

def run_multimodal_s2_node(
    executor: Any,
    node: DagNode,
    *,
    wave_index: int,
    context: Mapping[str, Any],
    outputs: Mapping[str, Any],
    node_breakers: list[dict[str, Any]],
    t0: float,
) -> NodeExecutionReceipt:
    spec = node.spec
    template = str(spec.get("prompt_template") or spec.get("prompt") or "")

    class _SafeDict(dict[str, Any]):
        def __missing__(self, key: str) -> str:
            return "{" + key + "}"

    rendered_prompt = template.format_map(_SafeDict({**context, **outputs}))
    route_info = resolve_escalate_s2_route(gear=spec.get("gear"), tier=str(spec.get("tier", "peer_sniper")))
    handler = executor._get_effective_s2_handler()
    if handler is None:
        return _mk_receipt(
            node, wave_index, "tier3_multimodal_s2", "escalated", t0, node_breakers,
            tri_state="escalate",
            output={
                "provider_id": None,
                "modalities": list(spec.get("require_modalities") or ()),
                "output": None,
                "g8_verdict": "escalate",
                "archived": False,
                "s2_role": spec.get("s2_role"),
            },
            error="s2_handler_unavailable",
        )
    node_proxy = types.SimpleNamespace(
        id=node.id,
        kind=node.kind,
        depends_on=node.depends_on,
        spec={**spec, "prompt": rendered_prompt},
    )
    raw_resp = handler(node_proxy, context, route_info)
    resp_map = dict(raw_resp) if isinstance(raw_resp, Mapping) else {"status": "ok", "payload": raw_resp}
    resp_status = str(resp_map.get("status", "ok")).lower()
    payload = resp_map.get("payload", resp_map.get("raw_text", raw_resp))
    provider_id = resp_map.get("provider_id")
    modalities = list(resp_map.get("modalities") or spec.get("require_modalities") or ())
    archived = bool(resp_map.get("archived", False))
    valid_g8 = {"proceed", "escalate", "hold", "revise"}
    payload_g8 = str(payload.get("g8_verdict")).lower() if isinstance(payload, Mapping) and payload.get("g8_verdict") is not None else None
    resp_g8 = str(resp_map.get("g8_verdict")).lower() if resp_map.get("g8_verdict") is not None else None
    if payload_g8 in valid_g8:
        g8_verdict = payload_g8
    elif resp_g8 in valid_g8:
        g8_verdict = resp_g8
    else:
        g8_verdict = "proceed" if resp_status == "ok" else "escalate"
    return _mk_receipt(
        node, wave_index, "tier3_multimodal_s2",
        "ok" if resp_status == "ok" else "escalated",
        t0, node_breakers,
        estimated_cost_usd=float(resp_map.get("cost_usd", 0.0) or 0.0),
        model_id=str(resp_map["model"]) if resp_map.get("model") else None,
        tri_state=g8_verdict,
        output={
            "provider_id": provider_id,
            "modalities": modalities,
            "output": payload,
            "g8_verdict": g8_verdict,
            "archived": archived,
            "s2_role": spec.get("s2_role"),
            "ephemeral_cid": resp_map.get("ephemeral_cid"),
            "receipt_sha256": resp_map.get("receipt_sha256"),
        },
        error=resp_map.get("error") if resp_status != "ok" else None,
    )

def run_ghost_hands_act_node(
    executor: Any,
    node: DagNode,
    *,
    wave_index: int,
    context: Mapping[str, Any],
    node_breakers: list[dict[str, Any]],
    t0: float,
) -> NodeExecutionReceipt:
    spec = node.spec
    action = spec.get("action")
    channel = spec.get("channel")
    target = spec.get("target")
    expected_post_state = spec.get("expected_post_state")
    deopt_policy = (
        dict(spec["deopt_policy"])
        if isinstance(spec.get("deopt_policy"), Mapping)
        else {"on_selector_drift": "abort_fail_closed", "fallback_vision": False, "emit_deopt_bailout": True}
    )
    if callable(executor.motor_handler):
        raw_res = executor.motor_handler(node, context)
    else:
        raw_res = {"status": "unavailable", "error": "motor_handler_unavailable"}
    res_map = dict(raw_res) if isinstance(raw_res, Mapping) else {"status": "ok", "result": raw_res}
    res_status = str(res_map.get("status", "ok")).lower()
    is_drift = bool(
        res_map.get("selector_drift")
        or res_map.get("target_missing")
        or res_status in {"selector_drift", "target_missing", "not_found"}
    )
    if is_drift:
        drift_reason = str(res_map.get("reason") or res_map.get("error") or res_status)
        drift_action = str(deopt_policy.get("on_selector_drift", "abort_fail_closed"))
        fallback_vision = bool(deopt_policy.get("fallback_vision", False))
        deopt_receipt: dict[str, Any] = {
            "deopt_bailout": True,
            "reason": drift_reason,
            "fallback_tier": drift_action,
        }
        if drift_action == "escalate_jev_s1" and fallback_vision:
            jd = ask_s1_pack(
                {"action": action, "target": target, "drift_reason": drift_reason, "context": context.get("state", {})},
                [{"id": "target_located", "type": "noul", "instructions": f"Is the intended target {target!r} visible for action {action!r}?"}],
                model=HOSTED_JEV_MODEL_ID,
                budget_ledger=executor.budget_ledger,
                budget_scope=executor.budget_scope,
                conformal_gate=executor.conformal_gate,
                ask_pack_fn=executor.ask_pack_fn,
            )
            deopt_receipt["vision_result"] = {"status": jd.status, "answer": jd.answer, "tri_state": jd.tri_state}
            return _mk_receipt(
                node, wave_index, "tier0_motor", "escalated", t0, node_breakers,
                tri_state="escalate",
                output={**deopt_receipt, "channel": channel, "action": action, "target": target},
                error=drift_reason,
            )
        if drift_action == "escalate_multimodal_s2" and fallback_vision:
            s2 = executor._get_effective_s2_handler()
            deopt_receipt["vision_result"] = s2(node, context, resolve_escalate_s2_route()) if s2 is not None else None
            return _mk_receipt(
                node, wave_index, "tier0_motor", "escalated", t0, node_breakers,
                tri_state="escalate",
                output={**deopt_receipt, "channel": channel, "action": action, "target": target},
                error=drift_reason,
            )
        return _mk_receipt(
            node, wave_index, "tier0_motor", "blocked", t0, node_breakers,
            tri_state="hold",
            output={**deopt_receipt, "channel": channel, "action": action, "target": target},
            error=drift_reason,
        )
    ok = res_status == "ok"
    return _mk_receipt(
        node, wave_index, "tier0_motor", "ok" if ok else "error", t0, node_breakers,
        output={
            "action": action,
            "channel": channel,
            "target": target,
            "result": res_map,
            "expected_post_state": expected_post_state,
            "deopt_bailout": False,
        },
        error=None if ok else str(res_map.get("error") or res_status),
    )
