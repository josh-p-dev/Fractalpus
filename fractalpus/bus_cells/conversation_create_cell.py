"""Conversation creation, post-create verification, pinning, and ephemeral context manager."""
from __future__ import annotations

import contextlib
import json
import pathlib
from typing import Any, Iterator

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
    eff_allow_l0 = bool(allow_l0) or (
        bool(str(level or "").strip()) and normalize_bus_level(level) == "l0"
    )
    cfg = config_loader.load_config(cwd)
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
) -> tuple[dict[str, Any], str]:
    ob = get_org_bus()
    ob.validate_child_model(model, allow_l0=allow_l0, cwd=cwd)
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
    payload = {
        "projectId": project_id,
        "title": clean_title,
        "model": model,
        "tags": tags,
        "prompt": [{"text": prompt_text}],
    }
    # Never silently downgrade or retry on HTTP 5xx (risks duplicate children or unverified alias routing!)
    resp = ob.call_cs("CreateConversation", payload)
    conv = _safe_dict(resp.get("conversation")) if isinstance(resp, dict) and "conversation" in resp else _safe_dict(resp)
    ob._verify_returned_model(conv, model, allow_l0=allow_l0, level=level, cwd=cwd)
    if auto_pin is not None or bool(str(level or "").strip()) or bool(ephemeral):
        pin = bool(auto_pin) if auto_pin is not None else _should_auto_pin_level(
            level, is_sniper=is_sniper, ephemeral=ephemeral, cwd=cwd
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
    return conv, model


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
