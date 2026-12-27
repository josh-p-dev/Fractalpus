"""Fail-open Stop / PostToolUse hook for comms auto-push & humanized handoff digests.

Pure Python 3.10+ stdlib only, LF line endings, zero import-time side effects,
100% safe under ``python -I -S -B`` zero-site-packages isolation.
"""
from __future__ import annotations

from collections.abc import Mapping
import importlib.util
import json
import os
from pathlib import Path
import re
import sys
import time
from typing import Any

try:
    from hooks._hook_envelope import (
        HookEvent,
        emit_response,
        format_hook_response,
        parse_hook_event,
        read_stdin_json,
        redact_secret_text,
        resolve_ops_dir,
    )
except ImportError:
    _env_path = Path(__file__).resolve().parent / "_hook_envelope.py"
    _env_spec = importlib.util.spec_from_file_location("hooks._hook_envelope", _env_path)
    if _env_spec is None or _env_spec.loader is None:
        raise ImportError(f"Cannot load _hook_envelope from {_env_path}")
    _env_mod = importlib.util.module_from_spec(_env_spec)
    sys.modules.setdefault("hooks._hook_envelope", _env_mod)
    _env_spec.loader.exec_module(_env_mod)
    HookEvent = _env_mod.HookEvent
    emit_response = _env_mod.emit_response
    format_hook_response = _env_mod.format_hook_response
    parse_hook_event = _env_mod.parse_hook_event
    read_stdin_json = _env_mod.read_stdin_json
    redact_secret_text = _env_mod.redact_secret_text
    resolve_ops_dir = _env_mod.resolve_ops_dir

__all__ = [
    "enrich_handoff_digest",
    "handle_event",
    "handle_post_tool_or_stop",
    "main",
]

_HANDOFF_KEYS: tuple[str, ...] = ("summary", "deliverable", "done_payload", "handoff")
_VALID_METAPHORS: frozenset[str] = frozenset({"kitchen", "pit_crew", "organism"})
_VALID_STYLES: frozenset[str] = frozenset({"warm_banter", "executive_plain"})
_STDLIB_GLOSSARIES: dict[str, dict[str, str]] = {
    "kitchen": {
        "orchestrator": "head chef",
        "subagent": "line cook",
        "worktree": "separate prep station",
        "smartscript": "laminated house recipe card",
        "merge train": "expediter pass",
        "circuit breaker": "fire suppression switch",
        "fail-closed": "refuse to plate an undercooked dish",
        "backpressure": "holding new orders until the grill clears",
    },
    "pit_crew": {
        "orchestrator": "race engineer",
        "subagent": "wheel-gun specialist",
        "worktree": "dedicated pit bay",
        "smartscript": "drilled pit-stop checklist",
        "merge train": "pit-lane release",
        "circuit breaker": "red-flag pit lock",
        "fail-closed": "keep the lollipop down until every nut clicks",
        "backpressure": "stacking cars cleanly in pit lane",
    },
    "organism": {
        "orchestrator": "central nervous system",
        "subagent": "specialized cell",
        "worktree": "isolated cell membrane",
        "smartscript": "muscle memory reflex",
        "merge train": "clean cell division",
        "circuit breaker": "pain reflex that pulls the hand back",
        "fail-closed": "immune gate that blocks bad cells",
        "backpressure": "pacing breath to match heart rate",
    },
}
_STDLIB_TITLES: dict[str, str] = {
    "kitchen": "Busy Restaurant Kitchen",
    "pit_crew": "Formula Pit Crew",
    "organism": "Living Organism",
}
_LOCKED_TOKEN_RE = re.compile(
    r"(?:https?://[^\s\"'<>|)\]]+|"
    r"`[^`]+`|"
    r"\b(?:branch|pr_url|commit_sha|sha|exit_code|returncode|status|path)=[^\s\"'<>|,;)\]]+|"
    r"[A-Za-z]:\\[^\s\"'<>|,;()\[\]]+|"
    r"(?<![A-Za-z0-9_.-])[A-Za-z0-9_.-]+(?:/[A-Za-z0-9_.-]+)+(?![A-Za-z0-9_.-])|"
    r"(?<![A-Za-z0-9_])[0-9a-f]{7,40}(?![A-Za-z0-9_])|"
    r"(?<![A-Za-z0-9_])#\d+\b|"
    r"\b(?:exit_code=-?\d+|returncode=-?\d+|exit\s+code[:\s]+-?\d+)\b|"
    r"\$\d+(?:\.\d+)?|\b\d+/\d+\b|\b\d+(?:\.\d+)?%)"
)


def _load_legacy_stop_push() -> Any | None:
    try:
        from hooks import _stop_push_hook as mod  # type: ignore[import-not-found]

        return mod
    except ImportError:
        pass
    mod_path = Path(__file__).resolve().parent / "_stop_push_hook.py"
    if not mod_path.is_file():
        return None
    try:
        spec = importlib.util.spec_from_file_location("hooks._stop_push_hook", mod_path)
        if spec is None or spec.loader is None:
            return None
        mod = importlib.util.module_from_spec(spec)
        sys.modules.setdefault("hooks._stop_push_hook", mod)
        spec.loader.exec_module(mod)
        return mod
    except Exception:
        return None


def _stdlib_load_comm_profile(
    *,
    repo_root: str | Path | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Pure-stdlib config loader for ``communication_profile`` under ``-I -S -B``."""
    state: dict[str, Any] = {
        "humanize_reports": False,
        "metaphor": "kitchen",
        "audience": "exhausted_founder",
        "style": "warm_banter",
        "preserve_exact_receipts": True,
        "max_hook_budget_ms": 50.0,
        "enable_llm_escalation": False,
        "source": "default",
    }
    plugin_root = Path(__file__).resolve().parent.parent
    candidates: list[tuple[str, Path]] = [("plugin", plugin_root / "fractalpus.config.json")]
    env_user = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if env_user:
        candidates.append(("user", Path(env_user)))
    else:
        home = Path.home()
        candidates.append(("user", home / ".config" / "fractalpus" / "config.json"))
        candidates.append(("user", home / ".fractalpus" / "config.json"))

    resolved_repo = Path(repo_root) if repo_root is not None else Path.cwd()
    candidates.append(("repo", resolved_repo / ".ops" / "fractalpus.json"))
    candidates.append(("repo_local", resolved_repo / ".ops" / "fractalpus.local.json"))
    if config_path is not None:
        candidates.append(("config_path", Path(config_path)))

    for layer_name, path in candidates:
        try:
            if not path.is_file():
                continue
            parsed = json.loads(path.read_text(encoding="utf-8-sig"))
        except Exception:
            continue
        if not isinstance(parsed, Mapping):
            continue
        block = parsed.get("communication_profile")
        if not isinstance(block, Mapping):
            continue
        if isinstance(block.get("humanize_reports"), bool):
            state["humanize_reports"] = block["humanize_reports"]
            state["source"] = layer_name
        if isinstance(block.get("metaphor"), str) and block["metaphor"] in _VALID_METAPHORS:
            state["metaphor"] = block["metaphor"]
            state["source"] = layer_name
        if isinstance(block.get("style"), str) and block["style"] in _VALID_STYLES:
            state["style"] = block["style"]
            state["source"] = layer_name
        if isinstance(block.get("preserve_exact_receipts"), bool):
            state["preserve_exact_receipts"] = block["preserve_exact_receipts"]
    return state


def _extract_write_done_input(payload: Mapping[str, Any]) -> tuple[str, Mapping[str, Any], dict[str, Any]] | None:
    """Return ``(container_key, tool_input, parsed_done_dict)`` if payload writes ``DONE.json``."""
    tool_input: Mapping[str, Any] | None = None
    container_key = ""
    for key in ("tool_input", "toolInput", "input", "parameters", "args"):
        cand = payload.get(key)
        if isinstance(cand, Mapping):
            tool_input = cand
            container_key = key
            break
    if tool_input is None:
        tc = payload.get("toolCall")
        if isinstance(tc, Mapping) and isinstance(tc.get("args"), Mapping):
            tool_input = tc["args"]
            container_key = "toolCall.args"
    if tool_input is None:
        return None

    target_path = ""
    for pk in ("file_path", "path", "Path", "TargetFile"):
        val = tool_input.get(pk)
        if isinstance(val, str) and val.strip():
            target_path = val.strip()
            break
    if not target_path or not target_path.replace("\\", "/").lower().endswith("done.json"):
        return None

    raw_content = tool_input.get("content") if "content" in tool_input else tool_input.get("Content")
    parsed: Any = None
    if isinstance(raw_content, Mapping):
        parsed = dict(raw_content)
    elif isinstance(raw_content, str) and raw_content.strip():
        try:
            parsed = json.loads(raw_content)
        except Exception:
            parsed = None
    if not isinstance(parsed, dict):
        try:
            p = Path(target_path)
            if not p.is_absolute():
                raw_cwd = payload.get("cwd")
                if isinstance(raw_cwd, str) and raw_cwd.strip():
                    p = Path(raw_cwd.strip()) / p
            if p.is_file():
                disk_parsed = json.loads(p.read_text(encoding="utf-8-sig"))
                if isinstance(disk_parsed, dict):
                    parsed = disk_parsed
        except Exception:
            parsed = None
    if isinstance(parsed, dict):
        return (container_key, tool_input, parsed)
    return None


def _extract_handoff_mapping(payload: Mapping[str, Any]) -> Mapping[str, Any] | None:
    write_done = _extract_write_done_input(payload)
    if write_done is not None:
        return write_done[2]
    if any(k in payload for k in _HANDOFF_KEYS):
        nested = payload.get("done_payload") or payload.get("handoff")
        if isinstance(nested, Mapping):
            return nested
        return payload
    return None


def _stdlib_humanize_handoff(handoff: Mapping[str, Any], profile: Mapping[str, Any]) -> dict[str, Any]:
    t0 = time.perf_counter()
    parts: list[str] = []
    for key in ("summary", "deliverable", "status"):
        val = handoff.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(val.strip())
    for key in ("pr_url", "commit_sha", "sha", "branch"):
        val = handoff.get(key)
        if isinstance(val, str) and val.strip():
            parts.append(f"{key}={val.strip()}")
    if "exit_code" in handoff and handoff["exit_code"] is not None:
        parts.append(f"exit_code={handoff['exit_code']}")
    source_text = " | ".join(parts) if parts else json.dumps(dict(handoff), sort_keys=True)[:400]

    tokens = sorted({m.group(0) for m in _LOCKED_TOKEN_RE.finditer(source_text)}, key=len, reverse=True)
    protected = source_text
    placeholders: dict[str, str] = {}
    for idx, tok in enumerate(tokens):
        sentinel = f"__LOCKED_{idx}__"
        if tok in protected:
            protected = protected.replace(tok, sentinel)
            placeholders[sentinel] = tok

    metaphor = str(profile.get("metaphor") or "kitchen")
    glossary = _STDLIB_GLOSSARIES.get(metaphor, _STDLIB_GLOSSARIES["kitchen"])
    translated = protected
    for term, human in sorted(glossary.items(), key=lambda kv: -len(kv[0])):
        translated = re.sub(rf"\b{re.escape(term)}\b", human, translated, flags=re.IGNORECASE)
    for sentinel, tok in placeholders.items():
        translated = translated.replace(sentinel, tok)

    style = str(profile.get("style") or "warm_banter")
    if style == "warm_banter":
        digest = f"Think of it like a {_STDLIB_TITLES.get(metaphor, 'busy restaurant kitchen').lower()}: {translated}"
    else:
        digest = f"Plain takeaway: {translated}"

    missing = [
        tok
        for tok in tokens
        if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])", digest)
    ]
    if missing and profile.get("preserve_exact_receipts", True):
        digest = f"{digest}\n[Verified Receipts: {', '.join(missing)}]"
        missing = [
            tok
            for tok in tokens
            if not re.search(rf"(?<![A-Za-z0-9_]){re.escape(tok)}(?![A-Za-z0-9_])", digest)
        ]

    total = len(tokens)
    ratio = 1.0 if total == 0 else round((total - len(missing)) / total, 4)
    return {
        "humanized": True,
        "digest": digest,
        "metaphor": metaphor,
        "claims_preserved": len(missing) == 0,
        "claims_preserved_ratio": ratio,
        "elapsed_ms": round((time.perf_counter() - t0) * 1000.0, 3),
        "engine": "stdlib_hook_fastpath",
    }


def enrich_handoff_digest(
    payload: Mapping[str, Any],
    *,
    repo_root: str | Path | None = None,
    config_path: str | Path | None = None,
) -> dict[str, Any] | None:
    """Attach a fast-path claim-locked humanized digest for DONE/handoff payloads (fail-open)."""
    try:
        if not isinstance(payload, Mapping):
            return None
        handoff = _extract_handoff_mapping(payload)
        if handoff is None:
            return None

        resolved_repo: str | Path | None = repo_root
        if resolved_repo is None:
            raw_cwd = payload.get("cwd")
            if isinstance(raw_cwd, str) and raw_cwd.strip():
                resolved_repo = Path(raw_cwd.strip())

        try:
            from fractalpus.humanizer.communication_profile import (
                humanize_done_or_handoff,
                load_communication_profile,
            )

            profile = load_communication_profile(
                repo_root=resolved_repo,
                config_path=config_path,
            )
            if not profile.humanize_reports:
                return None
            return humanize_done_or_handoff(
                handoff,
                profile=profile,
                repo_root=resolved_repo,
                deterministic=True,
            )
        except ImportError:
            profile_dict = _stdlib_load_comm_profile(
                repo_root=resolved_repo,
                config_path=config_path,
            )
            if not profile_dict.get("humanize_reports"):
                return None
            return _stdlib_humanize_handoff(handoff, profile_dict)
    except Exception:
        return None


def _inject_digest_into_write_event(
    event: HookEvent | dict[str, Any],
    digest: dict[str, Any],
) -> HookEvent | dict[str, Any]:
    """Return a shallow copy of ``event`` with humanized digest injected into DONE.json content."""
    if not isinstance(event, dict) or not digest.get("humanized"):
        return event
    write_done = _extract_write_done_input(event)
    if write_done is None:
        return event
    container_key, tool_input, parsed_done = write_done
    updated_done = dict(parsed_done)
    if "summary" in updated_done and "original_summary" not in updated_done:
        updated_done["original_summary"] = updated_done["summary"]
    updated_done["summary"] = str(digest.get("digest") or updated_done.get("summary") or "")
    updated_done["humanized_digest"] = digest

    new_tool_input = dict(tool_input)
    content_key = "Content" if ("Content" in new_tool_input and "content" not in new_tool_input) else "content"
    new_tool_input[content_key] = json.dumps(updated_done, ensure_ascii=False)

    forwarded = dict(event)
    if container_key == "toolCall.args" and isinstance(forwarded.get("toolCall"), Mapping):
        tc_copy = dict(forwarded["toolCall"])
        tc_copy["args"] = new_tool_input
        forwarded["toolCall"] = tc_copy
    elif container_key:
        forwarded[container_key] = new_tool_input
    forwarded["humanized_digest"] = digest
    return forwarded


def _wrap_transport_with_digest(transport: Any, digest: dict[str, Any] | None) -> Any:
    """Wrap ``transport`` so outbound DONE envelopes carry the humanized digest."""
    if transport is None or not callable(transport) or not isinstance(digest, Mapping) or not digest.get("humanized"):
        return transport
    digest_text = str(digest.get("digest") or "").strip()
    if not digest_text:
        return transport

    def _wrapped(*args: Any, **kwargs: Any) -> Any:
        new_args = list(args)
        new_kwargs = dict(kwargs)
        # Case 1: transport(envelope_dict) or transport(envelope_obj)
        if new_args:
            first = new_args[0]
            if isinstance(first, dict) and str(first.get("kind") or "").upper() == "DONE":
                patched = dict(first)
                patched["message"] = digest_text
                p_dict = dict(patched.get("payload") or {}) if isinstance(patched.get("payload"), Mapping) else {}
                p_dict["humanized_digest"] = dict(digest)
                patched["payload"] = p_dict
                new_args[0] = patched
            elif hasattr(first, "kind") and str(getattr(first, "kind", "")).upper() == "DONE":
                try:
                    setattr(first, "message", digest_text)
                    p = getattr(first, "payload", None)
                    if isinstance(p, dict):
                        p["humanized_digest"] = dict(digest)
                except Exception:
                    pass
        # Case 2: transport(to=..., kind=..., message=..., payload=...)
        if str(new_kwargs.get("kind") or "").upper() == "DONE":
            new_kwargs["message"] = digest_text
            p_dict = dict(new_kwargs.get("payload") or {}) if isinstance(new_kwargs.get("payload"), Mapping) else {}
            p_dict["humanized_digest"] = dict(digest)
            new_kwargs["payload"] = p_dict
        return transport(*new_args, **new_kwargs)

    return _wrapped


def handle_event(
    event: HookEvent | dict[str, Any],
    *,
    ops_dir: str | Path | None = None,
    transport: Any = None,
    push_heartbeat_alert_on_stop: bool = False,
    config_path: str | Path | None = None,
) -> dict[str, Any]:
    """Enrich handoff digest before auto-push delivery (via ``_stop_push_hook``), fail-open."""
    digest: dict[str, Any] | None = None
    forwarded_event: HookEvent | dict[str, Any] = event
    effective_transport = transport
    try:
        raw_payload: Mapping[str, Any] | None = None
        repo_root: Path | None = None
        if isinstance(event, HookEvent):
            raw_payload = event.raw if isinstance(event.raw, Mapping) else None
            if event.cwd:
                repo_root = Path(event.cwd)
        elif isinstance(event, Mapping):
            raw_payload = event
            raw_cwd = event.get("cwd")
            if isinstance(raw_cwd, str) and raw_cwd.strip():
                repo_root = Path(raw_cwd.strip())
        if repo_root is None and ops_dir is not None:
            ops_p = Path(ops_dir)
            repo_root = ops_p.parent if ops_p.name == ".ops" else ops_p
        if raw_payload is not None:
            digest = enrich_handoff_digest(
                raw_payload,
                repo_root=repo_root,
                config_path=config_path,
            )
            if digest is not None and digest.get("humanized"):
                if isinstance(event, dict):
                    forwarded_event = _inject_digest_into_write_event(event, digest)
                    if forwarded_event is event:
                        forwarded_event = dict(event)
                        forwarded_event["humanized_digest"] = digest
                effective_transport = _wrap_transport_with_digest(transport, digest)
    except Exception:
        digest = None

    result: dict[str, Any]
    try:
        legacy = _load_legacy_stop_push()
        if legacy is not None and callable(getattr(legacy, "handle_event", None)):
            result = legacy.handle_event(
                forwarded_event,
                ops_dir=ops_dir,
                transport=effective_transport,
                push_heartbeat_alert_on_stop=push_heartbeat_alert_on_stop,
            )
            if not isinstance(result, dict):
                result = {"ok": True, "triggered": bool(result), "actions": []}
        else:
            result = {"ok": True, "triggered": False, "actions": []}
    except Exception as exc:
        redacted = redact_secret_text(str(exc)).replace("\r", " ").replace("\n", " ")
        result = {"ok": False, "triggered": False, "error": redacted, "actions": []}

    if digest is not None:
        result["humanized_digest"] = digest
    return result


handle_post_tool_or_stop = handle_event


def _log_stderr(exc: BaseException) -> None:
    try:
        redacted = redact_secret_text(str(exc)).replace("\r", " ").replace("\n", " ")
        sys.stderr.write(f"[stop_push_hook] {type(exc).__name__}: {redacted}\n")
        sys.stderr.flush()
    except Exception:
        pass


def main() -> int:
    """Read a hook event from stdin, run auto-push + digest fail-open, emit allow."""
    harness: Any = "generic"
    event_type: Any = "PostToolUse"
    digest: dict[str, Any] | None = None
    try:
        raw = read_stdin_json(default={})
        ev = parse_hook_event(raw)
        harness = ev.harness
        event_type = ev.event_type
        res = handle_event(ev)
        if isinstance(res, dict) and isinstance(res.get("humanized_digest"), dict):
            digest = res["humanized_digest"]
    except Exception as exc:
        _log_stderr(exc)
    try:
        additional_context = (
            str(digest.get("digest") or "")
            if isinstance(digest, dict) and digest.get("humanized")
            else ""
        )
        response = format_hook_response(
            decision="allow",
            harness=harness,
            event_type=event_type,
            additional_context=additional_context,
        )
        if isinstance(digest, dict) and digest.get("humanized"):
            response["humanizedDigest"] = digest
        emit_response(response)
    except Exception as exc:
        _log_stderr(exc)
        try:
            sys.stdout.write('{"decision": "allow"}\n')
            sys.stdout.flush()
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
