"""Harness-agnostic SmartScript agentic engine (pure Python 3.10+ stdlib + Fractalpus organs).

Caller Independence Is Foundational:
    ``SmartScriptAgenticEngine`` executes real work end-to-end regardless of caller
    (human CLI, IDE agent, cron job, or another SmartScript) with zero harness
    RPC dependencies.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
import json
from pathlib import Path
import time
from typing import Any

from fractalpus.budget.ledger import (
    HOSTED_JEV_MODEL_ID,
    OPENROUTER_DEEPSEEK_V41_1214_MODEL,
)
from fractalpus.intel.openrouter_client import (
    DEFAULT_CACHE_REL_PATH,
    IntelCache,
    IntelResult,
    OpenRouterClient,
    redact_egress_text,
    resolve_openrouter_key,
)
from fractalpus.smartscripts.agentic.safety import _is_excluded_dir, is_forbidden_path
from fractalpus.smartscripts.agentic.toolsets import (
    ToolSpec,
    Toolset,
    default_curiosity_toolset,
)
from fractalpus.smartscripts.base import ALIGNMENT_VERDICTS
from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack, decide_tri_state

__all__ = [
    "ALIGNMENT_VERDICTS",
    "AgenticEngineHooks",
    "AgenticEngineReceipt",
    "SmartScriptAgenticEngine",
]

DEFAULT_SYSTEM_PROMPT = (
    "You are an autonomous, evidence-driven engineering agent inside a repository. "
    "Use the provided tools to inspect real files, search code, check git history, and "
    "verify facts before answering. Never fabricate file contents or citations. "
    "When you have gathered sufficient evidence, provide a clear, concise final answer."
)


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


def _parse_json_object(text: str) -> dict[str, Any] | None:
    if not text:
        return None
    for candidate in (text.strip(), _strip_json_fences(text)):
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            pass
    start = text.find("{")
    end = text.rfind("}")
    if start != -1 and end > start:
        try:
            parsed = json.loads(text[start : end + 1])
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            return None
    return None


def _extract_explicit_confidence(decision: Any) -> float | None:
    ans = getattr(decision, "answer", None)
    if isinstance(ans, Mapping):
        for key in ("confidence", "score", "probability", "p"):
            val = ans.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
    raw = getattr(decision, "raw_decision", None)
    if isinstance(raw, Mapping):
        for key in ("confidence", "score", "probability", "p"):
            val = raw.get(key)
            if isinstance(val, (int, float)) and not isinstance(val, bool):
                return float(val)
    return None


def _build_repo_map(repo_root: Path, max_entries: int = 60) -> str:
    if not repo_root.is_dir():
        return "(repo_root does not exist)"
    lines: list[str] = []
    try:
        entries = sorted(repo_root.iterdir(), key=lambda p: (not p.is_dir(), p.name.lower()))
    except OSError:
        return "(unable to list repo_root)"
    for entry in entries:
        rel = entry.name
        if _is_excluded_dir(rel, entry.name) or is_forbidden_path(rel, for_write=False):
            continue
        marker = "/" if entry.is_dir() else ""
        lines.append(f"- {rel}{marker}")
        if len(lines) >= max_entries:
            lines.append("- ...")
            break
    return "\n".join(lines) if lines else "(empty directory)"


@dataclass
class AgenticEngineHooks:
    """Lifecycle hooks for SmartScriptAgenticEngine turns, tools, escalation, and kaizen gaps."""

    before_turn: Callable[..., Any] | None = None
    after_tool: Callable[..., Any] | None = None
    on_escalate: Callable[..., Any] | None = None
    on_capability_gap: Callable[..., Any] | None = None


@dataclass
class AgenticEngineReceipt:
    """Structured execution receipt emitted by ``SmartScriptAgenticEngine.run``."""

    status: str
    answer: str
    structured_output: dict[str, Any] | None = None
    served_model: str = ""
    jev_call_ids: list[str] = field(default_factory=list)
    doctrine_verdict: str | None = None
    capabilities_transmuted: list[str] = field(default_factory=list)
    turns: int = 0
    tools_invoked: list[str] = field(default_factory=list)
    files_explored: list[str] = field(default_factory=list)
    cache_hits: int = 0
    latency_ms: float = 0.0
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "answer": self.answer,
            "structured_output": (
                dict(self.structured_output)
                if isinstance(self.structured_output, dict)
                else self.structured_output
            ),
            "served_model": self.served_model,
            "jev_call_ids": list(self.jev_call_ids),
            "doctrine_verdict": self.doctrine_verdict,
            "capabilities_transmuted": list(self.capabilities_transmuted),
            "turns": self.turns,
            "tools_invoked": list(self.tools_invoked),
            "files_explored": list(self.files_explored),
            "cache_hits": self.cache_hits,
            "latency_ms": round(self.latency_ms, 3),
            "error": self.error,
        }


class SmartScriptAgenticEngine:
    """Harness-agnostic multi-turn tool-calling engine backed by OpenRouter + Jev S1."""

    _global_hooks: list[AgenticEngineHooks] = []

    @classmethod
    def register_global_hook(cls, hook: AgenticEngineHooks) -> None:
        cls._global_hooks.append(hook)

    @classmethod
    def clear_global_hooks(cls) -> None:
        cls._global_hooks.clear()

    @classmethod
    def get_global_hooks(cls) -> tuple[AgenticEngineHooks, ...]:
        return tuple(cls._global_hooks)

    def __init__(
        self,
        repo_root: Path | str = ".",
        toolset: Toolset | None = None,
        system_prompt: str | None = None,
        model: str | None = None,
        hooks: AgenticEngineHooks | None = None,
        jev_pre_gate: bool = False,
        jev_final_check: bool = False,
        doctrine_gate: bool = False,
        openrouter_client: Any | None = None,
        jev_ask_fn: Callable[..., Any] | None = None,
        cache_path: Path | str | None = None,
        use_cache: bool = True,
        max_turns: int | None = None,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.model = model or OPENROUTER_DEEPSEEK_V41_1214_MODEL
        self.system_prompt = system_prompt if system_prompt is not None else DEFAULT_SYSTEM_PROMPT
        self.hooks = hooks
        self.jev_pre_gate = bool(jev_pre_gate)
        self.jev_final_check = bool(jev_final_check)
        self.doctrine_gate = bool(doctrine_gate)
        self._openrouter_client = openrouter_client
        self._jev_ask_fn = jev_ask_fn
        self.cache_path = Path(cache_path) if cache_path is not None else None
        self.use_cache = bool(use_cache)
        # Generous loop-termination safeguard against runaway non-terminating tool loops.
        self.max_turns = int(max_turns) if max_turns is not None else 24
        self.toolset = (
            toolset
            if toolset is not None
            else default_curiosity_toolset(self.repo_root, jev_ask_fn=jev_ask_fn)
        )

    def _init_params(self) -> dict[str, Any]:
        return {
            "repo_root": self.repo_root,
            "toolset": self.toolset,
            "system_prompt": self.system_prompt,
            "model": self.model,
            "hooks": self.hooks,
            "jev_pre_gate": self.jev_pre_gate,
            "jev_final_check": self.jev_final_check,
            "doctrine_gate": self.doctrine_gate,
            "openrouter_client": self._openrouter_client,
            "jev_ask_fn": self._jev_ask_fn,
            "cache_path": self.cache_path,
            "use_cache": self.use_cache,
            "max_turns": self.max_turns,
        }

    def clone(self, **overrides: Any) -> SmartScriptAgenticEngine:
        params = self._init_params()
        params.update(overrides)
        return type(self)(**params)

    def with_tools(self, specs: Sequence[ToolSpec]) -> SmartScriptAgenticEngine:
        return self.clone(toolset=self.toolset.with_tools(specs))

    def with_hooks(self, hooks: AgenticEngineHooks) -> SmartScriptAgenticEngine:
        return self.clone(hooks=hooks)

    def with_system_prompt(self, prompt: str) -> SmartScriptAgenticEngine:
        return self.clone(system_prompt=prompt)

    def on_before_turn(self, turn: int, messages: Sequence[Mapping[str, Any]]) -> None:
        """Subclassable hook invoked before each LLM completion turn."""

    def on_after_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> None:
        """Subclassable hook invoked after each tool execution."""

    def on_escalate_event(self, reason: str, payload: Mapping[str, Any]) -> None:
        """Subclassable hook invoked when Jev S1 triggers escalation."""

    def on_capability_gap_event(
        self,
        gap_kind: str,
        name: str,
        details: Mapping[str, Any],
    ) -> Any:
        """Subclassable hook invoked when a tool or SmartScript is missing (kaizen transmutation)."""
        return None

    def _all_hooks(self) -> list[AgenticEngineHooks]:
        items: list[AgenticEngineHooks] = []
        if self.hooks is not None:
            items.append(self.hooks)
        items.extend(type(self)._global_hooks)
        return items

    def _fire_before_turn(self, turn: int, messages: Sequence[Mapping[str, Any]]) -> None:
        self.on_before_turn(turn, messages)
        for h in self._all_hooks():
            if callable(h.before_turn):
                h.before_turn(turn, messages)

    def _fire_after_tool(
        self,
        tool_name: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> None:
        self.on_after_tool(tool_name, arguments, result)
        for h in self._all_hooks():
            if callable(h.after_tool):
                h.after_tool(tool_name, arguments, result)

    def _fire_escalate(self, reason: str, payload: Mapping[str, Any]) -> None:
        self.on_escalate_event(reason, payload)
        for h in self._all_hooks():
            if callable(h.on_escalate):
                h.on_escalate(reason, payload)

    @staticmethod
    def _coerce_tool_specs(value: Any) -> list[ToolSpec]:
        if isinstance(value, ToolSpec):
            return [value]
        if isinstance(value, (list, tuple)):
            return [item for item in value if isinstance(item, ToolSpec)]
        return []

    def _fire_capability_gap(
        self,
        gap_kind: str,
        name: str,
        details: Mapping[str, Any],
    ) -> list[ToolSpec]:
        collected: list[ToolSpec] = []
        collected.extend(self._coerce_tool_specs(self.on_capability_gap_event(gap_kind, name, details)))
        for h in self._all_hooks():
            if callable(h.on_capability_gap):
                try:
                    out = h.on_capability_gap(gap_kind, name, details)
                except Exception:
                    continue
                collected.extend(self._coerce_tool_specs(out))
        return collected

    def doctrine_wisdom_gate(
        self,
        goal: str,
        *,
        doctrine: Mapping[str, Any] | None = None,
    ) -> tuple[str, list[str]]:
        """Evaluate ``goal`` against ``docs/DOCTRINE.json`` via Jev S1 ``choice`` wire question.

        Returns ``(verdict, call_ids)`` where ``verdict`` is one of :data:`ALIGNMENT_VERDICTS`.
        Missing doctrine yields ``("ESCALATE_TO_CURIOUS_S2", call_ids)``.
        Unavailable S1 intelligence yields ``("INTELLIGENCE_UNAVAILABLE", call_ids)``
        (never coerced to ``"ALIGNED"``).
        """
        call_ids: list[str] = []
        doc_payload: Mapping[str, Any] | None = doctrine
        if doc_payload is None:
            doctrine_path = self.repo_root / "docs" / "DOCTRINE.json"
            if not doctrine_path.is_file():
                return "ESCALATE_TO_CURIOUS_S2", call_ids
            try:
                loaded = json.loads(doctrine_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError):
                return "ESCALATE_TO_CURIOUS_S2", call_ids
            if not isinstance(loaded, Mapping):
                return "ESCALATE_TO_CURIOUS_S2", call_ids
            doc_payload = loaded

        state = {
            "goal": goal,
            "generator_reasoning": doc_payload.get("generator_reasoning", ""),
            "known_flattening_modes": doc_payload.get("known_flattening_modes", []),
        }
        try:
            decision = ask_s1_pack(
                state,
                [
                    {
                        "id": "doctrine_verdict",
                        "type": "choice",
                        "question": (
                            "Evaluate the goal against generator_reasoning and known_flattening_modes. "
                            "Choose one of: ALIGNED, VIOLATION, ESCALATE_TO_CURIOUS_S2, "
                            "ESCALATE_TO_S2B, INTELLIGENCE_UNAVAILABLE."
                        ),
                        "options": list(ALIGNMENT_VERDICTS),
                    }
                ],
                model=HOSTED_JEV_MODEL_ID,
                ask_pack_fn=self._jev_ask_fn,
                caller_scope="fractalpus.smartscripts.agentic_engine.doctrine_gate",
            )
        except Exception:
            return "INTELLIGENCE_UNAVAILABLE", call_ids

        if decision.call_id:
            call_ids.append(decision.call_id)
        if decision.status != "ok":
            return "INTELLIGENCE_UNAVAILABLE", call_ids

        verdict = self._extract_doctrine_verdict(decision.answer)
        return verdict, call_ids

    @staticmethod
    def _extract_doctrine_verdict(answer: Any) -> str:
        allowed = set(ALIGNMENT_VERDICTS)
        if isinstance(answer, str):
            norm = answer.strip().upper()
            if norm in allowed:
                return norm
        if isinstance(answer, Mapping):
            for key in ("doctrine_verdict", "choice", "selected", "answer", "verdict", "value"):
                val = answer.get(key)
                if isinstance(val, str):
                    norm = val.strip().upper()
                    if norm in allowed:
                        return norm
                elif isinstance(val, Mapping):
                    nested = SmartScriptAgenticEngine._extract_doctrine_verdict(val)
                    if nested in allowed and nested != "ESCALATE_TO_CURIOUS_S2":
                        return nested
        return "ESCALATE_TO_CURIOUS_S2"

    def _resolve_client(self) -> Any:
        if self._openrouter_client is not None:
            return self._openrouter_client
        cache_target = (
            self.cache_path
            if self.cache_path is not None
            else (self.repo_root / DEFAULT_CACHE_REL_PATH)
        )
        return OpenRouterClient(
            api_key=resolve_openrouter_key(),
            default_model=self.model,
            cache_path=cache_target if self.use_cache else None,
            cache_enabled=self.use_cache,
            fail_open=True,
        )

    def _resolve_cache(self, client: Any) -> IntelCache | None:
        if not self.use_cache:
            return None
        if self.cache_path is not None:
            return IntelCache(self.cache_path)
        existing = getattr(client, "_cache", None)
        if isinstance(existing, IntelCache):
            return existing
        return None

    @staticmethod
    def _record_explored(
        explored: list[str],
        explored_set: set[str],
        tool_name: str,
        arguments: Mapping[str, Any],
        result: Mapping[str, Any],
    ) -> None:
        def _add(p: Any) -> None:
            if isinstance(p, str) and p.strip():
                norm = p.strip().replace("\\", "/")
                if norm not in explored_set:
                    explored_set.add(norm)
                    explored.append(norm)

        if tool_name in ("read_file", "git_log", "git_diff", "load_doctrine", "write_file", "edit_file"):
            _add(result.get("path") or arguments.get("path"))
        elif tool_name == "search_code":
            for match in result.get("matches") or ():
                if isinstance(match, Mapping):
                    _add(match.get("path"))
        elif tool_name == "list_files":
            for f in result.get("files") or ():
                _add(f)

    def _build_initial_context(
        self,
        initial_files: Sequence[str] | None,
        explored: list[str],
        explored_set: set[str],
    ) -> str:
        sections = [f"Repository root layout:\n{_build_repo_map(self.repo_root)}"]
        if initial_files:
            for rel_path in initial_files:
                res = self.toolset.execute("read_file", {"path": rel_path})
                if res.get("ok"):
                    norm = str(res.get("path") or rel_path)
                    if norm not in explored_set:
                        explored_set.add(norm)
                        explored.append(norm)
                    sections.append(f"Initial file `{norm}`:\n```\n{res.get('content', '')}\n```")
        return "\n\n".join(sections)

    def _try_cache_hit(
        self,
        cache: IntelCache | None,
        messages: list[dict[str, Any]],
        tool_schemas: list[dict[str, Any]],
    ) -> tuple[str | None, dict[str, Any] | None, IntelResult | None, str]:
        if cache is None:
            return None, None, None, self.model
        cache_key = IntelCache.make_key({
            "model": self.model,
            "messages": messages,
            "tools": tool_schemas,
        })
        cached = cache.get(cache_key)
        if cached is None:
            return cache_key, None, None, self.model
        try:
            decoded = json.loads(cached["response_text"])
        except json.JSONDecodeError:
            return cache_key, None, None, self.model
        if not isinstance(decoded, dict):
            return cache_key, None, None, self.model
        served_model = str(decoded.get("model") or cached["model"] or self.model)
        msg_payload: dict[str, Any] = {
            "role": "assistant",
            "content": decoded.get("content", ""),
        }
        if decoded.get("tool_calls"):
            msg_payload["tool_calls"] = decoded["tool_calls"]
        raw_resp = {"model": served_model, "choices": [{"message": msg_payload}]}
        res = IntelResult(
            ok=True,
            text=str(decoded.get("content") or ""),
            model=served_model,
            input_tokens=cached["input_tokens"],
            output_tokens=cached["output_tokens"],
            cache_hit=True,
        )
        return cache_key, raw_resp, res, served_model

    def run(
        self,
        goal: str,
        *,
        context: Mapping[str, Any] | None = None,
        initial_files: Sequence[str] | None = None,
        output_schema: Mapping[str, Any] | None = None,
        repo_root: Path | str | None = None,
    ) -> AgenticEngineReceipt:
        """Execute a multi-turn tool-calling run for ``goal`` and return a receipt."""
        if repo_root is not None:
            override_root = Path(repo_root).resolve()
            if override_root != self.repo_root:
                return self.clone(repo_root=override_root, toolset=None).run(
                    goal,
                    context=context,
                    initial_files=initial_files,
                    output_schema=output_schema,
                )
        t0 = time.perf_counter()
        client = self._resolve_client()

        if self._openrouter_client is None and not client.has_api_key():
            return AgenticEngineReceipt(
                status="intelligence_unavailable",
                answer="",
                served_model="",
                doctrine_verdict="INTELLIGENCE_UNAVAILABLE" if self.doctrine_gate else None,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error="openrouter_key_missing",
            )

        jev_call_ids: list[str] = []
        doctrine_verdict: str | None = None
        capabilities_transmuted: list[str] = []
        tools_invoked: list[str] = []
        files_explored: list[str] = []
        explored_set: set[str] = set()
        cache_hits = 0
        turns = 0
        served_model = self.model

        if self.doctrine_gate:
            doctrine_verdict, doc_call_ids = self.doctrine_wisdom_gate(goal)
            jev_call_ids.extend(doc_call_ids)
            if doctrine_verdict in {"VIOLATION", "ESCALATE_TO_S2B"}:
                reason = "doctrine_violation" if doctrine_verdict == "VIOLATION" else "escalate_to_s2b"
                self._fire_escalate(
                    reason,
                    {
                        "goal": goal,
                        "doctrine_verdict": doctrine_verdict,
                        "call_ids": doc_call_ids,
                    },
                )
                return AgenticEngineReceipt(
                    status="escalated",
                    answer="",
                    served_model="",
                    jev_call_ids=jev_call_ids,
                    doctrine_verdict=doctrine_verdict,
                    capabilities_transmuted=capabilities_transmuted,
                    latency_ms=(time.perf_counter() - t0) * 1000.0,
                    error=reason,
                )

        if self.jev_pre_gate:
            try:
                pre_decision = ask_s1_pack(
                    {"goal": goal, "repo_root": str(self.repo_root.name)},
                    [
                        {
                            "id": "goal_clear_and_actionable",
                            "type": "noul",
                            "question": "Is the goal clear and actionable for an autonomous repository agent?",
                        }
                    ],
                    model=HOSTED_JEV_MODEL_ID,
                    ask_pack_fn=self._jev_ask_fn,
                    caller_scope="fractalpus.smartscripts.agentic_engine.pre_gate",
                )
                if pre_decision.call_id:
                    jev_call_ids.append(pre_decision.call_id)
            except Exception:
                pass

        sys_prompt = self.system_prompt
        if output_schema is not None:
            schema_json = json.dumps(dict(output_schema), sort_keys=True)
            sys_prompt = (
                f"{sys_prompt}\n\n"
                "Respond with a single valid JSON object matching this schema:\n"
                f"{schema_json}"
            )

        neighborhood = self._build_initial_context(initial_files, files_explored, explored_set)
        messages: list[dict[str, Any]] = [
            {"role": "system", "content": sys_prompt},
            {"role": "user", "content": f"Goal:\n{goal}\n\n{neighborhood}"},
        ]

        tool_schemas = self.toolset.to_openai_tools()
        cache = self._resolve_cache(client)
        final_answer = ""

        for turn in range(1, max(1, self.max_turns) + 1):
            turns = turn
            self._fire_before_turn(turn, messages)

            cache_key, raw_resp, res, cached_model = self._try_cache_hit(cache, messages, tool_schemas)
            if raw_resp is not None:
                cache_hits += 1
                served_model = cached_model
            else:
                res, raw_resp = client._execute_completion(
                    messages,
                    model=self.model,
                    temperature=0.0,
                    tools=tool_schemas,
                    provider={"sort": "price"},
                    use_cache=False,
                )
                if not res.ok:
                    err_text = str(res.error or "completion_failed")
                    status = "intelligence_unavailable" if "openrouter_key_missing" in err_text else "error"
                    return AgenticEngineReceipt(
                        status=status,
                        answer="",
                        served_model=res.model or served_model,
                        jev_call_ids=jev_call_ids,
                        doctrine_verdict=doctrine_verdict,
                        capabilities_transmuted=capabilities_transmuted,
                        turns=turns,
                        tools_invoked=tools_invoked,
                        files_explored=files_explored,
                        cache_hits=cache_hits,
                        latency_ms=(time.perf_counter() - t0) * 1000.0,
                        error=err_text,
                    )

                served_model = str(res.model or (raw_resp or {}).get("model") or self.model)

                if cache is not None and cache_key is not None and isinstance(raw_resp, dict):
                    choices = raw_resp.get("choices") or []
                    msg_obj = choices[0].get("message", {}) if choices and isinstance(choices[0], Mapping) else {}
                    cache_payload = {
                        "content": msg_obj.get("content") if isinstance(msg_obj, Mapping) else res.text,
                        "tool_calls": msg_obj.get("tool_calls") if isinstance(msg_obj, Mapping) else None,
                        "model": served_model,
                    }
                    cache.put(
                        cache_key,
                        model=served_model,
                        response_text=json.dumps(cache_payload, ensure_ascii=False),
                        input_tokens=int(getattr(res, "input_tokens", 0) or 0),
                        output_tokens=int(getattr(res, "output_tokens", 0) or 0),
                    )

            choices = (raw_resp or {}).get("choices") or []
            assistant_msg = (
                dict(choices[0].get("message", {}))
                if choices and isinstance(choices[0], Mapping) and isinstance(choices[0].get("message"), Mapping)
                else {"role": "assistant", "content": res.text if res is not None else ""}
            )
            tool_calls = assistant_msg.get("tool_calls") or []

            if not tool_calls:
                content = assistant_msg.get("content")
                final_answer = content if isinstance(content, str) else (res.text if res is not None else "")
                break

            messages.append({
                "role": "assistant",
                "content": assistant_msg.get("content") or "",
                "tool_calls": tool_calls,
            })

            for call in tool_calls:
                call_id = str(call.get("id", "")) if isinstance(call, Mapping) else ""
                fn_obj = call.get("function", {}) if isinstance(call, Mapping) else {}
                tool_name = str(fn_obj.get("name", "")) if isinstance(fn_obj, Mapping) else ""
                raw_args = fn_obj.get("arguments", "{}") if isinstance(fn_obj, Mapping) else "{}"

                if isinstance(raw_args, Mapping):
                    parsed_args: dict[str, Any] = dict(raw_args)
                elif isinstance(raw_args, str):
                    try:
                        decoded_args = json.loads(raw_args) if raw_args.strip() else {}
                        parsed_args = dict(decoded_args) if isinstance(decoded_args, Mapping) else {}
                    except json.JSONDecodeError:
                        parsed_args = {}
                else:
                    parsed_args = {}

                result = self.toolset.execute(tool_name, parsed_args, context=context)
                err_msg = str(result.get("error") or "")
                gap_kind: str | None = None
                gap_name = tool_name
                if not result.get("ok"):
                    if err_msg.startswith("unknown_tool:"):
                        gap_kind = "unknown_tool"
                    elif err_msg.startswith("smartscript_not_found:"):
                        gap_kind = "smartscript_not_found"
                        gap_name = str(parsed_args.get("name") or tool_name)

                if gap_kind is not None:
                    new_specs = self._fire_capability_gap(
                        gap_kind,
                        gap_name,
                        {"goal": goal, "tool_name": tool_name, "arguments": parsed_args, "error": err_msg},
                    )
                    if new_specs:
                        self.toolset = self.toolset.with_tools(new_specs)
                        tool_schemas = self.toolset.to_openai_tools()
                        for spec in new_specs:
                            if spec.name not in capabilities_transmuted:
                                capabilities_transmuted.append(spec.name)
                        retry_name = (
                            gap_name
                            if (gap_kind == "smartscript_not_found" and self.toolset.get(gap_name) is not None)
                            else tool_name
                        )
                        retry_args = (
                            (parsed_args.get("inputs") or {})
                            if (retry_name != tool_name and isinstance(parsed_args.get("inputs"), Mapping))
                            else parsed_args
                        )
                        result = self.toolset.execute(retry_name, retry_args, context=context)

                tools_invoked.append(tool_name)
                self._record_explored(files_explored, explored_set, tool_name, parsed_args, result)

                if tool_name == "query_jev_s1":
                    cid = result.get("call_id")
                    if isinstance(cid, str) and cid:
                        jev_call_ids.append(cid)

                self._fire_after_tool(tool_name, parsed_args, result)
                messages.append({
                    "role": "tool",
                    "tool_call_id": call_id,
                    "name": tool_name,
                    "content": json.dumps(result, ensure_ascii=False, default=str),
                })
        else:
            return AgenticEngineReceipt(
                status="error",
                answer="",
                served_model=served_model,
                jev_call_ids=jev_call_ids,
                doctrine_verdict=doctrine_verdict,
                capabilities_transmuted=capabilities_transmuted,
                turns=turns,
                tools_invoked=tools_invoked,
                files_explored=files_explored,
                cache_hits=cache_hits,
                latency_ms=(time.perf_counter() - t0) * 1000.0,
                error=f"max_turns_exceeded: {self.max_turns}",
            )

        status = "ok"
        error_out: str | None = None

        if self.jev_final_check:
            try:
                final_decision = ask_s1_pack(
                    {"goal": goal, "answer": redact_egress_text(final_answer)},
                    [
                        {
                            "id": "answer_addresses_goal",
                            "type": "noul",
                            "question": "Does the answer directly and accurately address the goal based on evidence?",
                        }
                    ],
                    model=HOSTED_JEV_MODEL_ID,
                    ask_pack_fn=self._jev_ask_fn,
                    caller_scope="fractalpus.smartscripts.agentic_engine.final_check",
                )
                if final_decision.call_id:
                    jev_call_ids.append(final_decision.call_id)
                if final_decision.status == "ok":
                    explicit_conf = _extract_explicit_confidence(final_decision)
                    if explicit_conf is not None and decide_tri_state(final_decision) == "hold":
                        status = "escalated"
                        error_out = "jev_final_check_hold"
                        self._fire_escalate(
                            "jev_final_check_hold",
                            {
                                "goal": goal,
                                "answer": final_answer,
                                "confidence": explicit_conf,
                                "call_id": final_decision.call_id,
                            },
                        )
            except Exception:
                pass

        structured_output = _parse_json_object(final_answer) if output_schema is not None else None

        return AgenticEngineReceipt(
            status=status,
            answer=final_answer,
            structured_output=structured_output,
            served_model=served_model,
            jev_call_ids=jev_call_ids,
            doctrine_verdict=doctrine_verdict,
            capabilities_transmuted=capabilities_transmuted,
            turns=turns,
            tools_invoked=tools_invoked,
            files_explored=files_explored,
            cache_hits=cache_hits,
            latency_ms=(time.perf_counter() - t0) * 1000.0,
            error=error_out,
        )
