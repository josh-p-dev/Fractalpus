"""Conversation creation, post-create verification, pinning, and ephemeral context manager."""
from __future__ import annotations

import contextlib
from dataclasses import dataclass, field
import json
import pathlib
import re
from typing import Any, Iterator

from fractalpus.slash_command_format import (
    format_slash_command,
    parse_leading_slash_command,
)

from ._shared import (
    ALLOWED_CHILD_MODELS,
    ALLOWED_L0_MODELS,
    _atomic_write_json,
    _safe_dict,
    _safe_list,
    config_loader,
    get_org_bus,
    normalize_bus_level,
    org_bus_supervisor,
    record_degraded_organ,
)

_L0_NEON_XHIGH_MODEL_EQUIVALENTS: frozenset[str] = frozenset({
    "gemini-4-neon-xhigh",
    "gemini-neon-xhigh",
    "gemini neon (xhigh)",
    "gemini neon xhigh",
    "orchestrator (neon)",
    "orchestrator-neon",
    "orchestrator-neon-xhigh",
    "orchestrator_neon",
    "orchestrator_neon_xhigh",
    "orchestrator · neon high",
    "orchestrator · neon xhigh",
})
_L0_CARBON_MODEL_EQUIVALENTS: frozenset[str] = frozenset({
    "gemini-4-carbon-high",
    "gemini-carbon-high",
    "orchestrator (carbon)",
    "orchestrator-carbon",
    "orchestrator-carbon-high",
    "orchestrator_carbon",
    "orchestrator_carbon_high",
    "orchestrator · carbon high",
})
_L0_MODEL_EQUIVALENCE_GROUPS: tuple[frozenset[str], ...] = (
    _L0_NEON_XHIGH_MODEL_EQUIVALENTS,
    _L0_CARBON_MODEL_EQUIVALENTS,
    frozenset({"gemini-4-neon-high", "gemini-neon-high"}),
)
_EXPLICIT_L0_TOKENS: frozenset[str] = frozenset({"0", "l0", "level0", "level-0", "level_0"})
_ACTIVE_GOAL_DIRECTIVE_MARKER = "## Active Mission Goal Directive"
_GOAL_DIRECTIVE_START_RE = re.compile(
    r"<!-- FRACTALPUS:L0_GOAL_DIRECTIVE:START(?:\s+source=([a-z0-9_]+))?\s*-->",
    re.IGNORECASE,
)
_GOAL_DIRECTIVE_END_MARKER = "<!-- FRACTALPUS:L0_GOAL_DIRECTIVE:END -->"
_GOAL_DIRECTIVE_BLOCK_RE = re.compile(
    r"<!-- FRACTALPUS:L0_GOAL_DIRECTIVE:START(?:\s+source=[a-z0-9_]+)?\s*-->.*?<!-- FRACTALPUS:L0_GOAL_DIRECTIVE:END -->[ \t]*\r?\n*",
    re.DOTALL | re.IGNORECASE,
)
_LEGACY_GOAL_DIRECTIVE_BLOCK_RE = re.compile(
    r"(?:^|\n)## Active Mission Goal Directive\r?\n(?:- \*\*[^\n]*\r?\n)*\r?\n*",
)
_GOAL_LINE_1_MAX_CHARS = 2048


def _snapshot_path_key(path: pathlib.Path | str | None) -> str:
    """Return a normalized resolved string key for per-launch snapshot caches."""
    if path is None or not str(path).strip():
        try:
            return str(pathlib.Path.cwd().resolve()).lower()
        except OSError:
            return str(pathlib.Path.cwd()).lower()
    p = pathlib.Path(path)
    try:
        return str(p.resolve()).lower()
    except OSError:
        return str(p).lower()


@dataclass
class PreDispatchSnapshot:
    """Lightweight per-launch read-through cache for pre-dispatch briefing and manifest assembly.

    Scoped strictly to a single launch call or batch instance — never stored as global
    module-level mutable state — so separate invocations always observe fresh disk state.
    """

    configs: dict[str, dict[str, Any]] = field(default_factory=dict)
    mission_contracts: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    resolved_paths: dict[str, dict[str, Any]] = field(default_factory=dict)
    primary_repo_roots: dict[str, pathlib.Path | None] = field(default_factory=dict)
    live_parent_cids: dict[str, set[str]] = field(default_factory=dict)
    capability_indices: dict[tuple[str, str], dict[str, Any] | None] = field(default_factory=dict)
    json_dicts: dict[str, dict[str, Any] | None] = field(default_factory=dict)
    stats: dict[str, int] = field(default_factory=lambda: {"hits": 0, "misses": 0})

    def record_hit(self) -> None:
        self.stats["hits"] = self.stats.get("hits", 0) + 1

    def record_miss(self) -> None:
        self.stats["misses"] = self.stats.get("misses", 0) + 1

    def load_config(self, cwd: pathlib.Path | str | None = None) -> dict[str, Any]:
        """Read ``config_loader.load_config(cwd)`` once per resolved cwd key for this snapshot."""
        key = _snapshot_path_key(cwd)
        if key in self.configs:
            self.record_hit()
            return self.configs[key]
        self.record_miss()
        cfg = config_loader.load_config(cwd)
        self.configs[key] = cfg
        return cfg

    def load_json_dict(self, path: pathlib.Path | str) -> dict[str, Any] | None:
        """Read and cache a JSON object file per resolved path for this snapshot."""
        key = _snapshot_path_key(path)
        if key in self.json_dicts:
            self.record_hit()
            return self.json_dicts[key]
        self.record_miss()
        p = pathlib.Path(path)
        if not p.is_file():
            self.json_dicts[key] = None
            return None
        try:
            parsed = json.loads(p.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            self.json_dicts[key] = None
            return None
        result = parsed if isinstance(parsed, dict) else None
        self.json_dicts[key] = result
        return result


def _is_explicit_l0_level(level: str) -> bool:
    """Return True strictly for explicit L0 level tokens (never defaulting unknown levels to L0)."""
    raw = str(level or "").strip()
    if not raw:
        return False
    # Enforce L4+ ceiling check via normalize_bus_level without trusting its default="l0" fallback.
    normalize_bus_level(raw)
    return raw.lower() in _EXPLICIT_L0_TOKENS


def _l0_models_equivalent(requested: str, returned: str) -> bool:
    req = str(requested or "").strip().lower()
    ret = str(returned or "").strip().lower()
    if not req or not ret:
        return True
    if req == ret:
        return True
    return any(req in grp and ret in grp for grp in _L0_MODEL_EQUIVALENCE_GROUPS)


def _strip_auto_goal_directive_block(body: str) -> tuple[str, bool, str]:
    """Remove any previously auto-generated L0 goal directive block.

    Returns ``(cleaned_body, found, block_source)`` where ``block_source`` is
    ``"mission_json"``, ``"explicit_flag"``, or ``""``.
    """
    text = str(body or "")
    start_m = _GOAL_DIRECTIVE_START_RE.search(text)
    if start_m is not None and _GOAL_DIRECTIVE_END_MARKER in text:
        block_src = (start_m.group(1) or "mission_json").strip().lower()
        cleaned, count = _GOAL_DIRECTIVE_BLOCK_RE.subn("", text, count=1)
        return cleaned.lstrip("\r\n"), count > 0, block_src
    if _ACTIVE_GOAL_DIRECTIVE_MARKER in text:
        cleaned, count = _LEGACY_GOAL_DIRECTIVE_BLOCK_RE.subn("\n", text, count=1)
        return cleaned.lstrip("\r\n"), count > 0, "mission_json"
    return text, False, ""


def _split_leading_slash_line(text: str) -> tuple[str, str]:
    """Return ``(first_line, remainder)`` if ``text`` starts with native or legacy ``swarm``/``goal``."""
    stripped = str(text or "").lstrip()
    if not stripped:
        return "", ""
    nl_idx = stripped.find("\n")
    first_line = stripped if nl_idx == -1 else stripped[:nl_idx].rstrip("\r")
    leading_cmd, _ = parse_leading_slash_command(first_line)
    if leading_cmd not in ("swarm", "goal"):
        return "", str(text or "")
    rest = "" if nl_idx == -1 else stripped[nl_idx + 1 :].lstrip("\r\n")
    return first_line, rest


def prepend_preserving_leading_slash_command(prefix: str, body: str) -> str:
    """Prepend ``prefix`` ahead of ``body`` while keeping leading ``/swarm`` or ``/goal`` on line 1."""
    clean_prefix = str(prefix or "").strip()
    if not clean_prefix:
        return body
    first_line, rest = _split_leading_slash_line(body)
    if first_line:
        if rest:
            return f"{first_line}\n\n{clean_prefix}\n\n{rest}"
        return f"{first_line}\n\n{clean_prefix}\n"
    return f"{clean_prefix}\n\n{body}"


def preserve_leading_slash_command_across(original: str, transformed: str) -> str:
    """Restore a leading ``/swarm`` or ``/goal`` line to char 0 if a transform prepended ahead of it."""
    orig_first, _ = _split_leading_slash_line(original)
    if not orig_first:
        return transformed
    trans_first, _ = _split_leading_slash_line(transformed)
    if trans_first:
        return transformed
    lines = str(transformed or "").splitlines(keepends=True)
    removed = False
    kept: list[str] = []
    for ln in lines:
        if not removed and ln.rstrip("\r\n") == orig_first:
            removed = True
            continue
        kept.append(ln)
    body = "".join(kept).lstrip("\r\n")
    if body:
        return f"{orig_first}\n\n{body}"
    return f"{orig_first}\n"


def _collapse_single_line(text: str, *, max_chars: int = _GOAL_LINE_1_MAX_CHARS) -> str:
    collapsed = re.sub(r"\s+", " ", str(text or "")).strip()
    if not collapsed or len(collapsed) <= max_chars:
        return collapsed
    clipped = collapsed[: max(20, max_chars - 3)].rstrip()
    space_idx = clipped.rfind(" ")
    if space_idx >= max_chars // 2:
        clipped = clipped[:space_idx].rstrip()
    return f"{clipped}..."


def _extract_active_mission_contract(data: dict[str, Any]) -> tuple[str, dict[str, Any]]:
    """Locate the active revision contract block inside ``MISSION.json`` (if present)."""
    rev = data.get("revision")
    if isinstance(rev, int) and not isinstance(rev, bool) and rev > 0:
        rev_prefix = f"founder_rev{rev}_"
        for k, v in data.items():
            if isinstance(k, str) and k.startswith(rev_prefix) and isinstance(v, dict):
                return k, v
    for k, v in data.items():
        if isinstance(v, dict) and (
            "l0_goal_session_start_invariant" in v or "handoff_invariant" in v
        ):
            return str(k), v
    return "", {}


def load_active_l0_goal_contract(
    cwd: pathlib.Path | str | None = None,
    *,
    ops_dir: pathlib.Path | str | None = None,
    snapshot: PreDispatchSnapshot | None = None,
) -> dict[str, Any] | None:
    """Load the active L0 ``/goal`` continuity contract from ``.ops/MISSION.json`` (fail-open).

    Returns ``None`` unless ``MISSION.json`` exists, has ``status == "active"``,
    ``superseded_by is None``, AND sets at least one of ``goal_mode``,
    ``carry_goal_across_l0_shifts``, or ``l0_invoke_slash_goal_on_start`` to ``True``.
    """
    cache_key = f"{_snapshot_path_key(cwd)}|{_snapshot_path_key(ops_dir) if ops_dir is not None and str(ops_dir).strip() else ''}"
    if snapshot is not None and cache_key in snapshot.mission_contracts:
        snapshot.record_hit()
        return snapshot.mission_contracts[cache_key]
    if snapshot is not None:
        snapshot.record_miss()

    candidates: list[pathlib.Path] = []
    if ops_dir is not None and str(ops_dir).strip():
        candidates.append(pathlib.Path(ops_dir) / "MISSION.json")
    if cwd is not None and str(cwd).strip():
        cwd_path = pathlib.Path(cwd)
        try:
            resolved_ops = config_loader.resolve_ops_root(cwd_path, filename="MISSION.json")
            candidates.append(resolved_ops / "MISSION.json")
        except Exception:
            pass
        candidates.append(cwd_path / ".ops" / "MISSION.json")
    elif ops_dir is None:
        try:
            resolved_ops = config_loader.resolve_ops_root(None, filename="MISSION.json")
            candidates.append(resolved_ops / "MISSION.json")
        except Exception:
            candidates.append(pathlib.Path.cwd() / ".ops" / "MISSION.json")

    seen: set[str] = set()
    mission_path: pathlib.Path | None = None
    data: dict[str, Any] | None = None
    for cand in candidates:
        try:
            key = str(cand.resolve()).lower()
        except OSError:
            key = str(cand).lower()
        if key in seen:
            continue
        seen.add(key)
        if not cand.is_file():
            continue
        try:
            parsed = json.loads(cand.read_text(encoding="utf-8-sig"))
        except (OSError, ValueError):
            continue
        if isinstance(parsed, dict):
            mission_path = cand
            data = parsed
            break

    if not isinstance(data, dict) or mission_path is None:
        if snapshot is not None:
            snapshot.mission_contracts[cache_key] = None
        return None
    if str(data.get("status") or "").strip().lower() != "active":
        if snapshot is not None:
            snapshot.mission_contracts[cache_key] = None
        return None
    if data.get("superseded_by") is not None:
        if snapshot is not None:
            snapshot.mission_contracts[cache_key] = None
        return None

    goal_mode = data.get("goal_mode") is True
    carry_goal = data.get("carry_goal_across_l0_shifts") is True
    invoke_slash = data.get("l0_invoke_slash_goal_on_start") is True
    if not (goal_mode or carry_goal or invoke_slash):
        if snapshot is not None:
            snapshot.mission_contracts[cache_key] = None
        return None

    stop_condition = str(data.get("stop_condition") or "").strip()
    contract_key, contract_dict = _extract_active_mission_contract(data)
    invariant = str(
        contract_dict.get("l0_goal_session_start_invariant")
        or contract_dict.get("handoff_invariant")
        or ""
    ).strip()
    contract_l0_model = str(contract_dict.get("l0_model") or "").strip()
    revision = data.get("revision") if isinstance(data.get("revision"), int) and not isinstance(data.get("revision"), bool) else None
    project = str(data.get("project") or "").strip()
    scope_repo = str(data.get("scope_repo") or data.get("repo") or "").strip()

    raw_summary = stop_condition or invariant or (
        f"Continue active Rev {revision} mission for {project or scope_repo}"
        if revision
        else "Continue active mission from .ops/MISSION.json until Founder stop_condition is met."
    )
    line_1_summary = _collapse_single_line(raw_summary)

    result: dict[str, Any] = {
        "mission_path": str(mission_path),
        "revision": revision,
        "project": project,
        "scope_repo": scope_repo,
        "goal_mode": goal_mode,
        "carry_goal_across_l0_shifts": carry_goal,
        "l0_invoke_slash_goal_on_start": invoke_slash,
        "stop_condition": stop_condition,
        "contract_key": contract_key,
        "l0_goal_session_start_invariant": invariant,
        "l0_model": contract_l0_model,
        "line_1_summary": line_1_summary,
    }
    if snapshot is not None:
        snapshot.mission_contracts[cache_key] = result
    return result


def _format_goal_directive_section(
    contract: dict[str, Any] | None,
    *,
    explicit_summary: str = "",
    configured_l0_model: str = "",
    source: str = "mission_json",
) -> str:
    start_tag = f"<!-- FRACTALPUS:L0_GOAL_DIRECTIVE:START source={source} -->"
    lines: list[str] = [start_tag, _ACTIVE_GOAL_DIRECTIVE_MARKER]
    if contract:
        if contract.get("revision") is not None:
            lines.append(f"- **Mission Revision:** `{contract['revision']}`")
        eff_model = str(configured_l0_model or contract.get("l0_model") or "").strip()
        if eff_model:
            lines.append(f"- **Configured L0 Model:** `{eff_model}`")
        if contract.get("stop_condition"):
            lines.append(f"- **Stop Condition:** {contract['stop_condition']}")
        if contract.get("l0_goal_session_start_invariant"):
            lines.append(
                f"- **Session-Start Invariant:** {contract['l0_goal_session_start_invariant']}"
            )
    elif explicit_summary:
        if configured_l0_model:
            lines.append(f"- **Configured L0 Model:** `{configured_l0_model}`")
        lines.append(f"- **Goal Directive:** {explicit_summary}")
    if len(lines) <= 2:
        return ""
    lines.append(_GOAL_DIRECTIVE_END_MARKER)
    return "\n".join(lines)


def apply_l0_goal_prompt(
    prompt_text: str,
    *,
    level: str = "",
    allow_l0: bool = False,
    cwd: pathlib.Path | str | None = None,
    ops_dir: pathlib.Path | str | None = None,
    explicit_goal: bool | str | None = None,
    title: str = "",
    configured_l0_model: str = "",
    snapshot: PreDispatchSnapshot | None = None,
) -> tuple[str, dict[str, Any] | None]:
    """Ensure L0 ``CreateConversation`` prompts invoke ``/goal `` on line 1 when goal mode is active.

    Strictly scoped to L0 conversations; non-L0 levels (L1/L2/L3/worker) and unknown levels
    are returned unchanged. Reconciles previously auto-generated directives against the current
    mission so mission replacement, explicit directive override, and deactivation never leak
    stale goals. Idempotent when mission state is unchanged.
    """
    raw_level = str(level or "").strip()
    is_l0 = _is_explicit_l0_level(raw_level) if raw_level else bool(allow_l0)
    if not is_l0:
        return prompt_text, None

    contract = load_active_l0_goal_contract(cwd=cwd, ops_dir=ops_dir, snapshot=snapshot)
    explicit_str = explicit_goal.strip() if isinstance(explicit_goal, str) else ""
    explicit_enabled = (explicit_goal is True) or bool(explicit_str)

    text = str(prompt_text or "")
    stripped = text.lstrip()
    nl_idx = stripped.find("\n")
    first_line = stripped if nl_idx == -1 else stripped[:nl_idx].rstrip("\r")
    rest = "" if nl_idx == -1 else stripped[nl_idx + 1 :].lstrip("\r\n")
    cleaned_rest, had_generated_block, block_source = _strip_auto_goal_directive_block(rest)

    leading_cmd, existing_after = parse_leading_slash_command(first_line)

    if contract is None and not explicit_enabled:
        # If this prompt came from an auto-generated mission handoff whose mission was later
        # deactivated/superseded, strip the stale generated `/goal` line and directive block.
        # Never strip an explicit `--goal` block (`source=explicit_flag`) already prepared for launch.
        if had_generated_block and block_source != "explicit_flag" and leading_cmd == "goal":
            cleaned_out = cleaned_rest
            if cleaned_out and not cleaned_out.endswith("\n"):
                cleaned_out += "\n"
            return cleaned_out, None
        return prompt_text, None

    eff_l0_model = str(configured_l0_model or "").strip()
    if not eff_l0_model:
        try:
            cfg = snapshot.load_config(cwd) if snapshot is not None else config_loader.load_config(cwd)
            eff_l0_model = str((cfg.get("models") or {}).get("l0") or "").strip()
        except Exception:
            eff_l0_model = ""
    if not eff_l0_model and contract:
        eff_l0_model = str(contract.get("l0_model") or "").strip()

    default_summary = _collapse_single_line(
        explicit_str
        or (contract.get("line_1_summary") if contract else "")
        or str(title or "").strip()
        or "Continue active L0 shift mission until Founder stop_condition is met."
    )
    goal_token = format_slash_command("goal")

    if leading_cmd == "goal":
        if explicit_str or had_generated_block or not existing_after:
            # Reconcile stale auto-generated or explicitly replaced goal line against current mission.
            line_1 = f"{goal_token} {default_summary}"
        else:
            line_1 = f"{goal_token} {existing_after}"
        body = cleaned_rest
    elif leading_cmd == "swarm":
        # L0 never spawns native swarm workers; replace leading swarm with canonical goal.
        line_1 = f"{goal_token} {default_summary}"
        body = cleaned_rest
    else:
        line_1 = f"{goal_token} {default_summary}"
        body, _, _ = _strip_auto_goal_directive_block(text.lstrip("\r\n"))

    eff_source = "explicit_flag" if (explicit_str or contract is None) else "mission_json"
    directive_section = _format_goal_directive_section(
        contract,
        explicit_summary=explicit_str,
        configured_l0_model=eff_l0_model,
        source=eff_source,
    )

    parts = [line_1]
    if directive_section:
        parts.append(directive_section)
    if body:
        parts.append(body)
    final_prompt = "\n\n".join(parts)
    if not final_prompt.endswith("\n"):
        final_prompt += "\n"

    meta: dict[str, Any] = {
        "goal_mode": True,
        "line_1": line_1,
        "l0_model": eff_l0_model,
        "stop_condition": explicit_str or (contract or {}).get("stop_condition") or "",
        "revision": (contract or {}).get("revision"),
        "source": eff_source,
    }
    return final_prompt, meta


def _patch_written_shift_cards(written_cards: list[pathlib.Path], extra: dict[str, Any]) -> None:
    updates = {k: v for k, v in extra.items() if v is not None and v != ""}
    if not updates:
        return
    for cp in written_cards:
        try:
            if not cp.is_file():
                continue
            data = json.loads(cp.read_text(encoding="utf-8-sig"))
            if not isinstance(data, dict):
                continue
            data.update(updates)
            _atomic_write_json(cp, data)
        except Exception as exc:
            record_degraded_organ(
                "shift_card_patch",
                exc,
                context=f"_patch_written_shift_cards:{cp.name}",
            )


class PostCreateVerificationError(RuntimeError):
    """Raised when CreateConversation returned a conversation that failed post-create checks."""

    def __init__(self, message: str, *, conversation_id: str = "", returned_model: str = "") -> None:
        super().__init__(message)
        self.conversation_id = str(conversation_id or "").strip()
        self.returned_model = str(returned_model or "").strip()


def _verify_returned_model(
    conv: dict[str, Any],
    requested: str,
    *,
    allow_l0: bool = False,
    level: str = "",
    allowed_models: set[str] | frozenset[str] | list[str] | tuple[str, ...] | None = None,
    cwd: pathlib.Path | None = None,
    snapshot: PreDispatchSnapshot | None = None,
) -> None:
    conv_d = _safe_dict(conv)
    returned = str(
        conv_d.get("model")
        or _safe_dict(conv_d.get("metadata")).get("model")
        or _safe_dict(conv_d.get("state")).get("model")
        or ""
    ).strip().lower()
    if not returned:
        return
    eff_allow_l0 = bool(allow_l0) or _is_explicit_l0_level(level)
    cfg = snapshot.load_config(cwd) if snapshot is not None else config_loader.load_config(cwd)
    banned, _ = config_loader.is_model_banned(returned, allow_l0=eff_allow_l0, cwd=cwd, cfg=cfg)
    if banned:
        cid = str(conv_d.get("id") or "").strip()
        raise PostCreateVerificationError(
            f"ConversationService returned banned model {returned!r} (requested {requested!r})"
            + (f" (conversation_id={cid!r})" if cid else "")
            + ".",
            conversation_id=cid,
            returned_model=returned,
        )
    if allowed_models is not None:
        allowset = {str(m).strip().lower() for m in allowed_models if str(m).strip()}
    else:
        base_set = ALLOWED_L0_MODELS if eff_allow_l0 else ALLOWED_CHILD_MODELS
        allowset = {str(m).strip().lower() for m in base_set if str(m).strip()}
        allowset.update(
            str(m).strip().lower()
            for m in config_loader.resolve_allowed_models(allow_l0=eff_allow_l0, cfg=cfg)
            if str(m).strip()
        )
        models_cfg = cfg.get("models") if isinstance(cfg.get("models"), dict) else {}
        extra_key = "allowed_l0_models" if eff_allow_l0 else "allowed_child_models"
        raw_extra = models_cfg.get(extra_key)
        if isinstance(raw_extra, (list, tuple, set, frozenset)):
            allowset.update(str(m).strip().lower() for m in raw_extra if str(m).strip())
        if eff_allow_l0:
            for equiv_group in (_L0_NEON_XHIGH_MODEL_EQUIVALENTS, _L0_CARBON_MODEL_EQUIVALENTS):
                if allowset & equiv_group:
                    for eq in equiv_group:
                        if not config_loader.is_model_banned(eq, allow_l0=True, cwd=cwd, cfg=cfg)[0]:
                            allowset.add(eq)
    if allowset and returned not in allowset:
        cid = str(conv_d.get("id") or "").strip()
        raise PostCreateVerificationError(
            f"ConversationService returned non-allowlisted model {returned!r} "
            f"(requested {requested!r}, allow_l0={eff_allow_l0}, allowed={sorted(allowset)})"
            + (f" (conversation_id={cid!r})" if cid else "")
            + ".",
            conversation_id=cid,
            returned_model=returned,
        )
    if eff_allow_l0 and str(requested or "").strip():
        req_resolved = config_loader.resolve_model_alias(str(requested).strip(), cfg).lower()
        ret_resolved = config_loader.resolve_model_alias(returned, cfg).lower()
        if not _l0_models_equivalent(req_resolved, ret_resolved):
            cid = str(conv_d.get("id") or "").strip()
            raise PostCreateVerificationError(
                f"ConversationService silently downgraded or mismatched L0 model: "
                f"requested {requested!r} but got {returned!r}"
                + (f" (conversation_id={cid!r})" if cid else "")
                + ".",
                conversation_id=cid,
                returned_model=returned,
            )


def _is_not_found_error(exc: BaseException) -> bool:
    """Return True if an exception indicates a missing/404 conversation."""
    msg = str(exc or "").lower()
    return "http 404" in msg or "not_found" in msg or "not found" in msg


def _should_auto_pin_level(
    level: str,
    *,
    is_sniper: bool = False,
    ephemeral: bool = False,
    cwd: str | pathlib.Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> bool:
    """Auto-pin only active non-sniper, non-ephemeral levels configured in topology.auto_pin_levels."""
    return org_bus_supervisor._should_auto_pin_level(
        level,
        is_sniper=is_sniper,
        ephemeral=ephemeral,
        cwd=cwd,
        cfg=cfg,
    )


def _apply_conversation_pin(
    cid: str,
    *,
    pinned: bool,
    archived: bool = False,
    title: str = "",
    tags: list[str] | None = None,
    call_cs_fn: Any = None,
) -> dict[str, Any]:
    """Apply pinned/archived annotations to a conversation via ConversationService."""
    ob = get_org_bus()
    return org_bus_supervisor._apply_conversation_pin(
        cid,
        pinned=pinned,
        archived=archived,
        title=title,
        tags=tags,
        call_cs_fn=call_cs_fn or ob.call_cs,
    )


def create_full_conversation(
    *,
    project_id: str,
    title: str,
    model: str,
    tags: list[str],
    prompt_text: str,
    allow_l0: bool = False,
    cwd: pathlib.Path | None = None,
    level: str = "",
    is_sniper: bool = False,
    ephemeral: bool = False,
    auto_pin: bool | None = None,
    explicit_goal: bool | str | None = None,
    snapshot: PreDispatchSnapshot | None = None,
) -> tuple[dict[str, Any], str]:
    ob = get_org_bus()
    eff_snapshot = snapshot if snapshot is not None else PreDispatchSnapshot()
    eff_allow_l0 = bool(allow_l0) or _is_explicit_l0_level(level)
    ob.validate_child_model(model, allow_l0=eff_allow_l0, cwd=cwd)
    cfg = eff_snapshot.load_config(cwd)
    wire_model = config_loader.resolve_model_alias(str(model or "").strip(), cfg)
    try:
        from fractalpus.bus._title_guard import format_sidebar_title
        clean_title = format_sidebar_title(title, level=level, prepend_level=False)
    except ValueError:
        raise
    except Exception as exc:
        record_degraded_organ(
            "title_guard",
            exc,
            context="create_full_conversation",
            emit_stderr=False,
        )
        clean_title = str(title or "").strip()
    final_prompt, _goal_meta = apply_l0_goal_prompt(
        prompt_text,
        level=level,
        allow_l0=eff_allow_l0,
        cwd=cwd,
        explicit_goal=explicit_goal,
        title=clean_title,
        configured_l0_model=wire_model if eff_allow_l0 else "",
        snapshot=eff_snapshot,
    )
    payload = {
        "projectId": project_id,
        "title": clean_title,
        "model": wire_model,
        "tags": tags,
        "prompt": [{"text": final_prompt}],
    }
    # Never silently downgrade or retry on HTTP 5xx (risks duplicate children or unverified alias routing!)
    try:
        resp = ob.call_cs("CreateConversation", payload)
    except TimeoutError as exc:
        record_degraded_organ(
            "create_conversation_timeout",
            exc,
            context=f"create_full_conversation:{project_id}; hint: run 'fractalpus bus tidy' to reap any empty untitled orphan",
            emit_stderr=False,
        )
        with contextlib.suppress(Exception):
            from fractalpus.bus.tidy import reap_empty_untitled_orphans

            reap_empty_untitled_orphans(
                repo_root=str(cwd) if cwd is not None else "",
                dry_run=False,
                min_age_seconds=120.0,
                org_bus_mod=ob,
            )
        raise
    conv = _safe_dict(resp.get("conversation")) if isinstance(resp, dict) and "conversation" in resp else _safe_dict(resp)
    try:
        ob._verify_returned_model(
            conv,
            wire_model,
            allow_l0=eff_allow_l0,
            level=level,
            cwd=cwd,
            snapshot=eff_snapshot,
        )
    except TypeError:
        ob._verify_returned_model(conv, wire_model, allow_l0=eff_allow_l0, level=level, cwd=cwd)
    if auto_pin is not None or bool(str(level or "").strip()) or bool(ephemeral):
        pin = bool(auto_pin) if auto_pin is not None else _should_auto_pin_level(
            level, is_sniper=is_sniper, ephemeral=ephemeral, cwd=cwd, cfg=cfg
        )
        cid = str(conv.get("id") or "").strip()
        if cid:
            try:
                ob._apply_conversation_pin(
                    cid,
                    pinned=pin,
                    archived=False,
                    title=clean_title,
                    tags=tags,
                    call_cs_fn=ob.call_cs,
                )
            except BaseException as pin_exc:
                if not getattr(pin_exc, "conversation_id", ""):
                    try:
                        setattr(pin_exc, "conversation_id", cid)
                    except Exception as attr_exc:
                        record_degraded_organ(
                            "conversation_pin",
                            attr_exc,
                            context="attach_cid_to_pin_exc",
                            emit_stderr=False,
                        )
                raise
    return conv, wire_model


@contextlib.contextmanager
def ephemeral_conversation(
    *,
    project_id: str,
    title: str,
    model: str,
    tags: list[str] | None = None,
    prompt_text: str,
    level: str = "L3",
    allow_l0: bool = False,
    cwd: pathlib.Path | None = None,
    prefix: str = "[EPHEMERAL-DONE]",
) -> Iterator[tuple[dict[str, Any], str]]:
    """Create an unpinned ephemeral conversation and guarantee archive+unpin on exit."""
    ob = get_org_bus()
    conv, used_model = ob.create_full_conversation(
        project_id=project_id,
        title=title,
        model=model,
        tags=list(tags or []),
        prompt_text=prompt_text,
        allow_l0=allow_l0,
        cwd=cwd,
        level=level,
        ephemeral=True,
    )
    try:
        yield conv, used_model
    finally:
        cid = str(conv.get("id") or "").strip()
        if cid:
            try:
                ann: dict[str, Any] = {"pinned": False, "archived": True}
                try:
                    d = _safe_dict(ob.call_cs("GetConversation", {"conversationId": cid}))
                    c = _safe_dict(d.get("conversation")) if "conversation" in d else d
                    old_ann = _safe_dict(c.get("annotations"))
                    old_title = str(old_ann.get("title") or title or cid)
                    ann["title"] = old_title if old_title.startswith(prefix) else f"{prefix} {old_title}"
                    old_tags = list(_safe_list(old_ann.get("tags")) or list(tags or []))
                    if "ephemeral-done" not in old_tags:
                        old_tags.append("ephemeral-done")
                    ann["tags"] = old_tags
                except Exception as exc:
                    if _is_not_found_error(exc):
                        ann = {}
                if ann:
                    ob.call_cs("UpdateConversation", {"conversationId": cid, "annotations": ann})
            except Exception as teardown_exc:
                # Teardown must never mask the caller's exception (including 404).
                if not _is_not_found_error(teardown_exc):
                    record_degraded_organ(
                        "ephemeral_conversation",
                        teardown_exc,
                        context=f"teardown:{cid}",
                    )
