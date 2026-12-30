"""Post-agent ephemeral specialized micro-mind runner (pure Python 3.10+ stdlib).

Runs standalone outside any IDE harness over OpenRouter DeepSeek V4.1-1214 (or any
OpenAI-compatible chat completions endpoint), executing bounded 1..N turn parallel
tool calls with strict allowlist enforcement, pre-egress secret/path redaction,
S0 typed JSON output validation, and immediate session dissolution.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass, field
from datetime import datetime, timezone
from email.utils import parsedate_to_datetime
import hashlib
import json
import math
import random
import threading
import time
from typing import Any
from urllib import error as urllib_error
from urllib import request as urllib_request
import uuid

from fractalpus.budget.ledger import (
    OPENROUTER_DEEPSEEK_V41_1214_BATCH_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
    OPENROUTER_DEEPSEEK_V41_1214_TEE_MODEL,
    OPENROUTER_ENDPOINT,
    estimate_openrouter_cost_usd,
)
from fractalpus.intel.openrouter_client import (
    OPENROUTER_REFERER,
    OPENROUTER_TITLE,
    redact_egress_text,
    resolve_openrouter_key,
)
from fractalpus.pivot_controller import (
    PivotController,
    PivotEvent,
    PivotEventKind,
    PivotSeverity,
)

_VALID_ROUTING_MODES = frozenset({"standard", "fast", "batch", "tee"})
_VALID_REASONING_EFFORTS = frozenset({"none", "low", "medium", "high"})
_VALID_DYADIC_SEATS = frozenset({"a_1", "a_2", "flexible"})

_PERSONALLM_ADJECTIVES: Mapping[tuple[str, str], str] = {
    ("E", "+"): "extroverted",
    ("E", "-"): "introverted",
    ("A", "+"): "agreeable",
    ("A", "-"): "antagonistic",
    ("C", "+"): "conscientious",
    ("C", "-"): "unconscientious",
    ("N", "+"): "neurotic",
    ("N", "-"): "emotionally stable",
    ("O", "+"): "open to experience",
    ("O", "-"): "closed to experience",
}


def _compile_persona_prompt_lazy(
    pole_code: str,
    *,
    seat: str = "a_2",
    regime: str = "divergent",
    craft_lens: str = "",
) -> str:
    """Compile a PersonaLLM Big-Five prompt via lazy adapter with exact fallback."""
    cleaned = pole_code.strip() if isinstance(pole_code, str) else ""
    if len(cleaned) != 5 or any(ch not in "+-" for ch in cleaned):
        raise ValueError(
            f"pole_code must be a 5-character string of '+'/'-' in (E,A,C,N,O) order, got {pole_code!r}"
        )
    if seat not in _VALID_DYADIC_SEATS:
        raise ValueError(
            f"seat must be one of {sorted(_VALID_DYADIC_SEATS)}, got {seat!r}"
        )
    try:
        from fractalpus.specialization.personas import compile_persona_prompt as _ext_compile  # type: ignore[import-not-found]
    except Exception:
        _ext_compile = None
    if callable(_ext_compile):
        try:
            return str(_ext_compile(cleaned, seat=seat, regime=regime, craft_lens=craft_lens))
        except Exception:
            pass

    axes = ("E", "A", "C", "N", "O")
    adjs = [_PERSONALLM_ADJECTIVES[(ax, sign)] for ax, sign in zip(axes, cleaned)]
    lines = [
        f"You are a character who is {adjs[0]}, {adjs[1]}, {adjs[2]}, {adjs[3]}, and {adjs[4]}."
    ]
    if seat == "a_2":
        seat_line = (
            "Seat: a_2 Synthesizer (final-turn leverage). Challenge weak premises from a_1, "
            "reject bland consensus, and forge a concrete, non-obvious synthesis."
        )
    elif seat == "a_1":
        seat_line = (
            "Seat: a_1 Proposer. Generate bold, concrete initial hypotheses and structural "
            "proposals for a_2 to stress-test."
        )
    else:
        seat_line = (
            "Seat: flexible. Adapt cleanly to proposer or synthesis duties according to turn order."
        )
    if regime == "contract_strict":
        seat_line += (
            " Regime Guard (C+): Preserve all frozen cross-lane signatures and schema contracts "
            "verbatim; if a real P0 contract flaw exists, emit a structured CONTRACT_CHALLENGE "
            "to a_2/L2 rather than mutating signatures unilaterally."
        )
    lines.append(seat_line)
    lens_text = (craft_lens or "").strip()
    if lens_text:
        lines.append(lens_text)
    return "\n".join(lines)


@dataclass(frozen=True, slots=True)
class IndividualCartridge:
    """Immutable specialty profile parameterizing an ephemeral micro-mind."""

    cartridge_id: str
    specialty: str
    system_prompt: str
    allowed_tools: tuple[str, ...] = ()
    reasoning_effort: str = "none"
    routing_mode: str = "standard"
    evolved_scars: tuple[str, ...] = ()
    version: str = "1.0.0"
    persona_code: str | None = None
    dyadic_seat: str = "flexible"

    def __post_init__(self) -> None:
        if not self.cartridge_id.strip():
            raise ValueError("cartridge_id must be non-empty")
        if not self.specialty.strip():
            raise ValueError("specialty must be non-empty")
        if self.routing_mode not in _VALID_ROUTING_MODES:
            raise ValueError(
                f"routing_mode must be one of {sorted(_VALID_ROUTING_MODES)}, got {self.routing_mode!r}"
            )
        if self.reasoning_effort not in _VALID_REASONING_EFFORTS:
            raise ValueError(
                f"reasoning_effort must be one of {sorted(_VALID_REASONING_EFFORTS)}, "
                f"got {self.reasoning_effort!r}"
            )
        if self.dyadic_seat not in _VALID_DYADIC_SEATS:
            raise ValueError(
                f"dyadic_seat must be one of {sorted(_VALID_DYADIC_SEATS)}, "
                f"got {self.dyadic_seat!r}"
            )

    def render_system_prompt(self) -> str:
        """Render the complete zero-history system prompt including PersonaLLM and scars."""
        parts = [
            f"[Cartridge: {self.cartridge_id} v{self.version} | Specialty: {self.specialty}]",
        ]
        if self.persona_code is not None:
            parts.append(
                _compile_persona_prompt_lazy(
                    self.persona_code,
                    seat=self.dyadic_seat,
                )
            )
        parts.append(self.system_prompt.strip())
        if self.evolved_scars:
            scar_lines = "\n".join(f"- {scar}" for scar in self.evolved_scars)
            parts.append(f"Evolved Scars (mandatory invariants):\n{scar_lines}")
        return "\n\n".join(p for p in parts if p)

    def with_lesson(self, lesson: str, *, bump_version: bool = True) -> IndividualCartridge:
        """Return an evolved copy of this cartridge with a new scar appended."""
        cleaned = lesson.strip()
        if not cleaned or cleaned in self.evolved_scars:
            return self
        new_version = self.version
        if bump_version:
            bits = self.version.split(".")
            if len(bits) == 3 and all(b.isdigit() for b in bits):
                new_version = f"{bits[0]}.{bits[1]}.{int(bits[2]) + 1}"
            else:
                new_version = f"{self.version}+1"
        return IndividualCartridge(
            cartridge_id=self.cartridge_id,
            specialty=self.specialty,
            system_prompt=self.system_prompt,
            allowed_tools=self.allowed_tools,
            reasoning_effort=self.reasoning_effort,
            routing_mode=self.routing_mode,
            evolved_scars=(*self.evolved_scars, cleaned),
            version=new_version,
            persona_code=self.persona_code,
            dyadic_seat=self.dyadic_seat,
        )


@dataclass(frozen=True, slots=True)
class EphemeralMindSpec:
    """Execution specification for a single zero-history ephemeral micro-mind."""

    cartridge: IndividualCartridge
    context_slice: Any = ""
    max_turns: int = 5
    output_schema: Mapping[str, Any] | None = None
    model: str = OPENROUTER_DEEPSEEK_V41_1214_MODEL
    endpoint: str = OPENROUTER_ENDPOINT
    temperature: float = 0.0
    max_tokens: int | None = None
    timeout_seconds: float = 30.0
    max_retries: int = 3
    redact_egress: bool = True
    api_key: str | None = None
    mind_id: str | None = None
    expensive_turn_threshold: int = 4
    expensive_token_threshold: int = 8000

    def __post_init__(self) -> None:
        if self.max_turns < 1:
            raise ValueError("max_turns must be >= 1")
        if self.max_retries < 0:
            raise ValueError("max_retries must be >= 0")

    def resolved_model(self) -> str:
        """Resolve model identifier according to cartridge routing_mode."""
        if self.model != OPENROUTER_DEEPSEEK_V41_1214_MODEL:
            return self.model
        mode = self.cartridge.routing_mode
        if mode == "fast":
            return OPENROUTER_DEEPSEEK_V41_1214_FAST_MODEL
        if mode == "batch":
            return OPENROUTER_DEEPSEEK_V41_1214_BATCH_MODEL
        if mode == "tee":
            return OPENROUTER_DEEPSEEK_V41_1214_TEE_MODEL
        return OPENROUTER_DEEPSEEK_V41_1214_MODEL


@dataclass(frozen=True, slots=True)
class EphemeralMindReceipt:
    """Immutable completion receipt emitted as an ephemeral mind dissolves."""

    mind_id: str
    cartridge_id: str
    turns_used: int
    dissolved: bool
    output: Any
    output_schema_ok: bool
    tokens_in: int
    tokens_out: int
    estimated_cost_usd: float
    latency_ms: float
    lessons_extracted: tuple[str, ...] = field(default_factory=tuple)
    ok: bool = True
    error: str | None = None
    tool_calls_executed: tuple[dict[str, Any], ...] = field(default_factory=tuple)
    retries_used: int = 0
    expensive_success: bool = False

    def to_dict(self) -> dict[str, Any]:
        return {
            "mind_id": self.mind_id,
            "cartridge_id": self.cartridge_id,
            "turns_used": self.turns_used,
            "dissolved": self.dissolved,
            "output": self.output,
            "output_schema_ok": self.output_schema_ok,
            "tokens_in": self.tokens_in,
            "tokens_out": self.tokens_out,
            "estimated_cost_usd": self.estimated_cost_usd,
            "latency_ms": round(self.latency_ms, 3),
            "lessons_extracted": list(self.lessons_extracted),
            "ok": self.ok,
            "error": self.error,
            "tool_calls_executed": list(self.tool_calls_executed),
            "retries_used": self.retries_used,
            "expensive_success": self.expensive_success,
        }


def _check_json_type(value: Any, expected_type: str) -> bool:
    if expected_type == "object":
        return isinstance(value, Mapping)
    if expected_type == "array":
        return isinstance(value, list)
    if expected_type == "string":
        return isinstance(value, str)
    if expected_type == "integer":
        return isinstance(value, int) and not isinstance(value, bool)
    if expected_type == "number":
        return (
            isinstance(value, (int, float))
            and not isinstance(value, bool)
            and math.isfinite(float(value))
        )
    if expected_type == "boolean":
        return isinstance(value, bool)
    if expected_type == "null":
        return value is None
    return True


def _enum_contains(value: Any, enum_vals: Sequence[Any]) -> bool:
    for opt in enum_vals:
        if isinstance(value, bool) != isinstance(opt, bool):
            continue
        if value == opt:
            return True
    return False


def _validate_node(
    value: Any,
    schema: Mapping[str, Any],
    path: str,
    errors: list[str],
) -> None:
    expected_type = schema.get("type")
    if isinstance(expected_type, str) and not _check_json_type(value, expected_type):
        errors.append(f"type_mismatch:{path}:expected={expected_type}")
        return

    enum_vals = schema.get("enum")
    if isinstance(enum_vals, Sequence) and not isinstance(enum_vals, (str, bytes)):
        if not _enum_contains(value, enum_vals):
            errors.append(f"enum_mismatch:{path}")

    if isinstance(value, Mapping):
        required = schema.get("required")
        if isinstance(required, Sequence) and not isinstance(required, (str, bytes)):
            for key in required:
                if key not in value:
                    errors.append(f"missing_required_field:{path}.{key}")
        properties = schema.get("properties")
        if isinstance(properties, Mapping):
            for prop_name, prop_spec in properties.items():
                if prop_name in value and isinstance(prop_spec, Mapping):
                    _validate_node(value[prop_name], prop_spec, f"{path}.{prop_name}", errors)
    elif isinstance(value, list):
        items_spec = schema.get("items")
        if isinstance(items_spec, Mapping):
            for idx, item in enumerate(value):
                _validate_node(item, items_spec, f"{path}[{idx}]", errors)


def validate_output_schema(
    output: Any,
    schema: Mapping[str, Any] | None,
) -> tuple[bool, list[str]]:
    """Deterministic S0 recursive validator for JSON Schema contracts."""
    if schema is None:
        return True, []
    errors: list[str] = []
    _validate_node(output, schema, "$", errors)
    return (len(errors) == 0), errors


def _strip_json_fences(text: str) -> str:
    stripped = text.strip()
    if stripped.startswith("```"):
        lines = stripped.splitlines()
        if lines and lines[0].startswith("```"):
            lines = lines[1:]
        if lines and lines[-1].strip() == "```":
            lines = lines[:-1]
        return "\n".join(lines).strip()
    return stripped


def _redact_obj(obj: Any) -> Any:
    if isinstance(obj, str):
        return redact_egress_text(obj)
    if isinstance(obj, Mapping):
        return {k: _redact_obj(v) for k, v in obj.items()}
    if isinstance(obj, list):
        return [_redact_obj(item) for item in obj]
    if isinstance(obj, tuple):
        return [_redact_obj(item) for item in obj]
    return obj


def _parse_retry_after(
    header_value: str | None,
    attempt: int,
    *,
    now_utc: datetime | None = None,
) -> float:
    """Parse RFC 9110 Retry-After (delta-seconds or HTTP-date), rejecting non-finite values."""
    if header_value:
        raw = header_value.strip()
        try:
            parsed = float(raw)
            if math.isfinite(parsed) and parsed >= 0.0:
                return parsed
        except ValueError:
            try:
                target_dt = parsedate_to_datetime(raw)
                if target_dt.tzinfo is None:
                    target_dt = target_dt.replace(tzinfo=timezone.utc)
                ref_now = now_utc or datetime.now(timezone.utc)
                delta = (target_dt - ref_now).total_seconds()
                if math.isfinite(delta):
                    return max(0.0, delta)
            except (TypeError, ValueError, OverflowError):
                pass
    base = 0.25 * (2**attempt)
    return base + random.uniform(0.0, 0.05)


def _post_with_retry_after(
    endpoint: str,
    payload: Mapping[str, Any],
    *,
    api_key: str,
    timeout_seconds: float,
    max_retries: int,
    sleep_fn: Callable[[float], None],
    retry_counter: list[int] | None = None,
) -> tuple[dict[str, Any], int]:
    body = json.dumps(payload, ensure_ascii=False).encode("utf-8")
    retries_used = 0
    for attempt in range(max_retries + 1):
        req = urllib_request.Request(
            endpoint,
            data=body,
            method="POST",
            headers={
                "Authorization": f"Bearer {api_key}",
                "HTTP-Referer": OPENROUTER_REFERER,
                "X-Title": OPENROUTER_TITLE,
                "Content-Type": "application/json",
            },
        )
        try:
            with urllib_request.urlopen(req, timeout=timeout_seconds) as resp:
                raw = resp.read().decode("utf-8")
            decoded = json.loads(raw)
            if not isinstance(decoded, dict):
                raise ValueError("Chat completions response was not a JSON object")
            return decoded, retries_used
        except urllib_error.HTTPError as exc:
            if exc.code in (429, 502, 503, 504) and attempt < max_retries:
                retry_header = exc.headers.get("Retry-After") if exc.headers else None
                delay = _parse_retry_after(retry_header, attempt)
                retries_used += 1
                if retry_counter is not None:
                    retry_counter[0] += 1
                sleep_fn(delay)
                continue
            raise
    raise RuntimeError("unreachable retry exhaustion")


def _build_tool_schemas(
    allowed_names: Sequence[str],
    tool_registry: Mapping[str, Callable[..., Any]],
) -> list[dict[str, Any]]:
    schemas: list[dict[str, Any]] = []
    for name in allowed_names:
        fn = tool_registry.get(name)
        if fn is None:
            continue
        schemas.append(
            {
                "type": "function",
                "function": {
                    "name": name,
                    "description": (fn.__doc__ or f"Allowlisted S0 tool {name}").strip(),
                    "parameters": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": True,
                    },
                },
            }
        )
    return schemas


def _execute_single_tool(
    tc: Mapping[str, Any],
    *,
    step: int,
    allowed_set: frozenset[str],
    tool_registry: Mapping[str, Callable[..., Any]],
    redact_egress: bool,
    tool_semaphore: threading.Semaphore | None = None,
) -> tuple[dict[str, Any], dict[str, Any], str | None]:
    tc_id = str(tc.get("id") or f"call_{step}")
    fn_block = tc.get("function") if isinstance(tc.get("function"), Mapping) else {}
    fn_name = str(fn_block.get("name") or "")
    raw_args = fn_block.get("arguments")

    args_error: str | None = None
    parsed_args: dict[str, Any] = {}
    if raw_args is None or raw_args == "":
        parsed_args = {}
    elif isinstance(raw_args, str):
        try:
            decoded_args = json.loads(raw_args)
        except json.JSONDecodeError as exc:
            args_error = f"invalid_json_arguments:{exc.msg}"
        else:
            if isinstance(decoded_args, dict):
                parsed_args = decoded_args
            else:
                args_error = "invalid_tool_arguments:expected_json_object"
    elif isinstance(raw_args, Mapping):
        parsed_args = dict(raw_args)
    else:
        args_error = "invalid_tool_arguments:expected_json_object"

    lesson: str | None = None
    if fn_name not in allowed_set:
        tool_output: Any = {"error": f"tool_not_allowed:{fn_name}"}
        lesson = f"tool_allowlist_denied:{fn_name}"
    elif args_error is not None:
        tool_output = {"error": args_error}
        lesson = f"invalid_tool_arguments:{fn_name}"
    else:
        target_fn = tool_registry.get(fn_name)
        if target_fn is None:
            tool_output = {"error": f"unknown_tool:{fn_name}"}
            lesson = f"tool_missing_in_registry:{fn_name}"
        else:
            try:
                if tool_semaphore is not None:
                    with tool_semaphore:
                        tool_output = target_fn(**parsed_args)
                else:
                    tool_output = target_fn(**parsed_args)
            except Exception as exc:
                tool_output = {"error": f"tool_exception:{exc}"}
                lesson = f"tool_exception:{fn_name}:{type(exc).__name__}"

    if redact_egress:
        tool_output = _redact_obj(tool_output)

    serialized = (
        tool_output
        if isinstance(tool_output, str)
        else json.dumps(tool_output, sort_keys=True, default=str)
    )
    if redact_egress:
        serialized = redact_egress_text(serialized)

    trace_entry = {
        "step": step,
        "tool_call_id": tc_id,
        "tool": fn_name,
        "args": parsed_args,
        "allowed": fn_name in allowed_set,
        "output": serialized,
    }
    tool_msg = {
        "role": "tool",
        "tool_call_id": tc_id,
        "name": fn_name,
        "content": serialized,
    }
    return trace_entry, tool_msg, lesson


def run_ephemeral_mind(
    spec: EphemeralMindSpec,
    task_input: Any,
    *,
    tool_registry: Mapping[str, Callable[..., Any]] | None = None,
    client_fn: Callable[[dict[str, Any]], dict[str, Any]] | None = None,
    sleep_fn: Callable[[float], None] = time.sleep,
    tool_semaphore: threading.Semaphore | None = None,
) -> EphemeralMindReceipt:
    """Execute a bounded zero-history ephemeral micro-mind and dissolve it immediately.

    Guarantees:
      - Zero inherited parent chat transcript.
      - Strict ``spec.cartridge.allowed_tools`` allowlist enforcement.
      - Pre-egress secret and local user-path redaction on structured values before serialization.
      - Parallel execution of multiple tool calls bounded by optional shared ``tool_semaphore``.
      - S0 deterministic recursive JSON schema validation when ``spec.output_schema`` is provided.
      - Immediate local state teardown (``dissolved=True`` on every receipt).
    """
    t0 = time.perf_counter()
    mind_id = spec.mind_id or f"mind-{uuid.uuid4().hex[:12]}"
    resolved_model = spec.resolved_model()
    registry = tool_registry or {}
    allowed_set = frozenset(spec.cartridge.allowed_tools)
    tool_schemas = _build_tool_schemas(spec.cartridge.allowed_tools, registry)

    system_text = spec.cartridge.render_system_prompt()
    user_payload: dict[str, Any] = {
        "context_slice": spec.context_slice,
        "task_input": task_input,
    }
    if spec.output_schema is not None:
        user_payload["required_output_schema"] = dict(spec.output_schema)

    if spec.redact_egress:
        system_text = redact_egress_text(system_text)
        user_payload = _redact_obj(user_payload)

    user_text = json.dumps(user_payload, sort_keys=True, ensure_ascii=False, default=str)
    if spec.redact_egress:
        user_text = redact_egress_text(user_text)

    messages: list[dict[str, Any]] = [
        {"role": "system", "content": system_text},
        {"role": "user", "content": user_text},
    ]

    total_in = 0
    total_out = 0
    total_retries = 0
    turns_used = 0
    tool_trace: list[dict[str, Any]] = []
    lessons: list[str] = []
    pivot_ctrl = PivotController(max_replan_passes=max(1, spec.max_retries))

    try:
        api_key = spec.api_key
        if client_fn is None:
            api_key = (api_key or "").strip() or resolve_openrouter_key()
            if not api_key:
                latency_ms = (time.perf_counter() - t0) * 1000.0
                return EphemeralMindReceipt(
                    mind_id=mind_id,
                    cartridge_id=spec.cartridge.cartridge_id,
                    turns_used=0,
                    dissolved=True,
                    output=None,
                    output_schema_ok=False,
                    tokens_in=0,
                    tokens_out=0,
                    estimated_cost_usd=0.0,
                    latency_ms=latency_ms,
                    lessons_extracted=("openrouter_key_missing",),
                    ok=False,
                    error="openrouter_key_missing",
                )

        for turn in range(1, spec.max_turns + 1):
            turns_used = turn
            outbound_messages = (
                [_redact_obj(m) for m in messages] if spec.redact_egress else [dict(m) for m in messages]
            )
            payload: dict[str, Any] = {
                "model": resolved_model,
                "messages": outbound_messages,
                "temperature": spec.temperature,
            }
            if spec.cartridge.reasoning_effort != "none":
                payload["reasoning"] = {"effort": spec.cartridge.reasoning_effort}
            if spec.max_tokens is not None:
                payload["max_tokens"] = int(spec.max_tokens)
            provider_cfg: dict[str, Any] = {"sort": "price", "allow_fallbacks": True}
            if tool_schemas:
                payload["tools"] = tool_schemas
                provider_cfg["require_parameters"] = True
            if spec.output_schema is not None:
                payload["response_format"] = {"type": "json_object"}
                provider_cfg["require_parameters"] = True
            if "reasoning" in payload:
                provider_cfg["require_parameters"] = True
            payload["provider"] = provider_cfg

            retry_counter = [0]
            try:
                if client_fn is not None:
                    raw_resp = client_fn(payload)
                else:
                    assert api_key is not None
                    raw_resp, _call_retries = _post_with_retry_after(
                        spec.endpoint,
                        payload,
                        api_key=api_key,
                        timeout_seconds=spec.timeout_seconds,
                        max_retries=spec.max_retries,
                        sleep_fn=sleep_fn,
                        retry_counter=retry_counter,
                    )
                    total_retries += retry_counter[0]
            except Exception as exc:
                total_retries += retry_counter[0]
                if retry_counter[0] > 0:
                    lessons.append(f"rate_limit_retries:{total_retries}")
                latency_ms = (time.perf_counter() - t0) * 1000.0
                lessons.append(f"transport_error:{type(exc).__name__}")
                est_cost = float(
                    estimate_openrouter_cost_usd(total_in, total_out, model=resolved_model) or 0.0
                )
                return EphemeralMindReceipt(
                    mind_id=mind_id,
                    cartridge_id=spec.cartridge.cartridge_id,
                    turns_used=turns_used,
                    dissolved=True,
                    output=None,
                    output_schema_ok=False,
                    tokens_in=total_in,
                    tokens_out=total_out,
                    estimated_cost_usd=round(est_cost, 10),
                    latency_ms=latency_ms,
                    lessons_extracted=tuple(dict.fromkeys(lessons)),
                    ok=False,
                    error=f"ephemeral_mind_request_failed: {exc}",
                    tool_calls_executed=tuple(tool_trace),
                    retries_used=total_retries,
                )

            usage = raw_resp.get("usage") if isinstance(raw_resp.get("usage"), Mapping) else {}
            total_in += int(usage.get("prompt_tokens") or 0)
            total_out += int(usage.get("completion_tokens") or 0)

            choices = raw_resp.get("choices") or []
            assistant_msg = (
                choices[0].get("message", {})
                if choices and isinstance(choices[0], Mapping)
                else {}
            )
            tool_calls = assistant_msg.get("tool_calls") or []

            if tool_calls:
                messages.append(
                    {
                        "role": "assistant",
                        "content": assistant_msg.get("content") or "",
                        "tool_calls": list(tool_calls),
                    }
                )
                if len(tool_calls) > 1:
                    with ThreadPoolExecutor(max_workers=len(tool_calls)) as pool:
                        futures = [
                            pool.submit(
                                _execute_single_tool,
                                tc,
                                step=turn,
                                allowed_set=allowed_set,
                                tool_registry=registry,
                                redact_egress=spec.redact_egress,
                                tool_semaphore=tool_semaphore,
                            )
                            for tc in tool_calls
                        ]
                        results = [f.result() for f in futures]
                else:
                    results = [
                        _execute_single_tool(
                            tool_calls[0],
                            step=turn,
                            allowed_set=allowed_set,
                            tool_registry=registry,
                            redact_egress=spec.redact_egress,
                            tool_semaphore=tool_semaphore,
                        )
                    ]

                for trace_entry, tool_msg, lesson in results:
                    tool_trace.append(trace_entry)
                    messages.append(tool_msg)
                    if lesson:
                        lessons.append(lesson)
                continue

            raw_content = assistant_msg.get("content")
            text = (raw_content if isinstance(raw_content, str) else "").strip()
            parsed_output: Any = text
            schema_ok = True

            if spec.output_schema is not None:
                try:
                    parsed_output = json.loads(_strip_json_fences(text))
                except json.JSONDecodeError as exc:
                    schema_ok = False
                    lessons.append(f"invalid_json_output:{exc.msg}")
                else:
                    schema_ok, schema_errors = validate_output_schema(
                        parsed_output, spec.output_schema
                    )
                    if not schema_ok:
                        lessons.extend(schema_errors)
            else:
                try:
                    parsed_output = json.loads(_strip_json_fences(text))
                except json.JSONDecodeError:
                    parsed_output = text

            if total_retries > 0:
                lessons.append(f"rate_limit_retries:{total_retries}")

            expensive_success = schema_ok and (
                turns_used >= spec.expensive_turn_threshold
                or (total_in + total_out) >= spec.expensive_token_threshold
                or total_retries >= 2
            )
            if expensive_success:
                lessons.append("expensive_success:candidate_for_s0_or_context_compression")

            if spec.output_schema is not None and not schema_ok:
                ev_digest = hashlib.sha256(
                    f"{mind_id}:{','.join(lessons)}".encode("utf-8")
                ).hexdigest()
                pivot_ctrl.request_pivot(
                    PivotEvent(
                        kind=PivotEventKind.CONTRACT_BREACH,
                        severity=PivotSeverity.HIGH,
                        source_id=mind_id,
                        evidence_hash=ev_digest,
                        reason="output_schema_validation_failed",
                    )
                )
                pivot_ctrl.escalate("output_schema_validation_failed")

            pivot_decision = pivot_ctrl.execute_or_pivot(lambda _out=parsed_output: _out)
            effective_ok = schema_ok and pivot_decision.used_baseline
            if not pivot_decision.used_baseline and pivot_decision.escalation_reason:
                lessons.append(f"pivot_escalated:{pivot_decision.escalation_reason}")
            final_output = pivot_decision.result if pivot_decision.used_baseline else parsed_output

            est_cost = float(
                estimate_openrouter_cost_usd(total_in, total_out, model=resolved_model) or 0.0
            )
            latency_ms = (time.perf_counter() - t0) * 1000.0
            return EphemeralMindReceipt(
                mind_id=mind_id,
                cartridge_id=spec.cartridge.cartridge_id,
                turns_used=turns_used,
                dissolved=True,
                output=final_output,
                output_schema_ok=schema_ok,
                tokens_in=total_in,
                tokens_out=total_out,
                estimated_cost_usd=round(est_cost, 10),
                latency_ms=latency_ms,
                lessons_extracted=tuple(dict.fromkeys(lessons)),
                ok=effective_ok,
                error=None if effective_ok else "output_schema_validation_failed",
                tool_calls_executed=tuple(tool_trace),
                retries_used=total_retries,
                expensive_success=expensive_success,
            )

        est_cost = float(
            estimate_openrouter_cost_usd(total_in, total_out, model=resolved_model) or 0.0
        )
        latency_ms = (time.perf_counter() - t0) * 1000.0
        lessons.append(f"max_turns_exhausted:{spec.max_turns}")
        return EphemeralMindReceipt(
            mind_id=mind_id,
            cartridge_id=spec.cartridge.cartridge_id,
            turns_used=turns_used,
            dissolved=True,
            output=None,
            output_schema_ok=False,
            tokens_in=total_in,
            tokens_out=total_out,
            estimated_cost_usd=round(est_cost, 10),
            latency_ms=latency_ms,
            lessons_extracted=tuple(dict.fromkeys(lessons)),
            ok=False,
            error="ephemeral_mind_max_turns_exceeded",
            tool_calls_executed=tuple(tool_trace),
            retries_used=total_retries,
        )
    finally:
        # Explicit dissolution: release all local conversation state immediately.
        messages.clear()
