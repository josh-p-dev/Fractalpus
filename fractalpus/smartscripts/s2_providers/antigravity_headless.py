"""Antigravity headless multimodal S2 provider with ephemeral lease hygiene."""

from __future__ import annotations

import json
import os
import re
import threading
import time
import uuid
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.s2_providers.base import (
    Modality,
    MultimodalS2Provider,
    MultimodalS2Request,
    MultimodalS2Response,
    S2ProviderError,
    S2ProviderUnavailableError,
    enforce_pre_dispatch_guards,
    redact_egress_text,
)
from fractalpus.smartscripts.s2_providers.registry import register_s2_provider


def _resolve_default_model_slug() -> str:
    """Resolve the default model slug from canonical config (wheel-safe)."""
    try:
        from fractalpus._paths import load_plugin_script

        return str(load_plugin_script("config_loader").MODEL_SLUG_GEMINI_HELIUM_MEDIUM)
    except (ImportError, AttributeError):
        return ""


_DEFAULT_MODEL_SLUG = _resolve_default_model_slug()

_LEASE_LOCK = threading.Lock()
_FENCED_JSON_RE = re.compile(r"```(?:json)?\s*(\{.*?\}|\[.*?\])\s*```", re.DOTALL | re.IGNORECASE)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


def ephemeral_leases_path(repo_root: Path | str | None = None) -> Path:
    """Return the path to the ephemeral S2 conversation lease ledger."""
    root = Path(repo_root) if repo_root is not None else Path.cwd()
    return root / ".ops" / "runtime" / "ephemeral_s2_leases.json"


def _read_leases_unlocked(path: Path) -> dict[str, Any]:
    if not path.exists():
        return {"leases": {}}
    try:
        data = json.loads(path.read_text(encoding="utf-8"))
        if isinstance(data, dict) and isinstance(data.get("leases"), dict):
            return data
    except (OSError, json.JSONDecodeError):
        pass
    return {"leases": {}}


def _write_leases_atomic_unlocked(path: Path, data: dict[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path = path.parent / f".{path.name}.{os.getpid()}.{uuid.uuid4().hex}.tmp"
    payload = json.dumps(data, indent=2, sort_keys=True) + "\n"
    try:
        tmp_path.write_text(payload, encoding="utf-8")
        os.replace(tmp_path, path)
    finally:
        if tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass


def _update_lease(
    repo_root: Path | str | None,
    cid: str,
    updates: dict[str, Any],
) -> None:
    path = ephemeral_leases_path(repo_root)
    with _LEASE_LOCK:
        data = _read_leases_unlocked(path)
        leases = data.setdefault("leases", {})
        entry = leases.get(cid)
        if not isinstance(entry, dict):
            entry = {"cid": cid}
        entry.update(updates)
        leases[cid] = entry
        _write_leases_atomic_unlocked(path, data)


def _default_retire_fn(
    cid: str,
    *,
    archive: bool = True,
    repo_root: Path | str | None = None,
) -> Any:
    from fractalpus.bus.retire import fast_retire_conversation

    return fast_retire_conversation(cid, archive=archive, repo_root=repo_root)


def sweep_orphaned_ephemeral_leases(
    repo_root: Path | str | None = None,
    *,
    retire_fn: Callable[..., Any] | None = None,
) -> dict[str, Any]:
    """Archive any active ephemeral S2 conversation leases and mark them swept."""
    path = ephemeral_leases_path(repo_root)
    with _LEASE_LOCK:
        data = _read_leases_unlocked(path)
        active_cids = [
            cid
            for cid, entry in data.get("leases", {}).items()
            if isinstance(entry, dict) and entry.get("status") == "active"
        ]

    retirer = retire_fn or _default_retire_fn
    swept_cids: list[str] = []
    errors: list[dict[str, str]] = []

    for cid in active_cids:
        try:
            retirer(cid, archive=True, repo_root=repo_root)
            _update_lease(
                repo_root,
                cid,
                {"status": "swept", "swept_utc": _utc_now_iso()},
            )
            swept_cids.append(cid)
        except (OSError, RuntimeError, ValueError, TypeError, TimeoutError) as exc:  # pragma: no cover - defensive sweep error capture
            errors.append({"cid": cid, "error": redact_egress_text(str(exc))})

    with _LEASE_LOCK:
        after_data = _read_leases_unlocked(path)
        remaining_active = sum(
            1
            for entry in after_data.get("leases", {}).values()
            if isinstance(entry, dict) and entry.get("status") == "active"
        )

    return {
        "swept_count": len(swept_cids),
        "remaining_active": remaining_active,
        "swept_cids": swept_cids,
        "errors": errors,
    }


def _extract_json_payload(raw_text: str) -> dict[str, Any] | None:
    text = (raw_text or "").strip()
    if not text:
        return None
    try:
        parsed = json.loads(text)
        if isinstance(parsed, dict):
            return parsed
        return {"value": parsed}
    except json.JSONDecodeError:
        pass

    match = _FENCED_JSON_RE.search(text)
    if match:
        candidate = match.group(1)
        try:
            parsed = json.loads(candidate)
            if isinstance(parsed, dict):
                return parsed
            return {"value": parsed}
        except json.JSONDecodeError:
            pass
    return None


def _build_prompt(request: MultimodalS2Request) -> str:
    lines: list[str] = [request.prompt.strip()]
    if request.attachments:
        lines.append("")
        lines.append(
            "Inspect each local media attachment using the native read_file tool:"
        )
        for att in request.attachments:
            label_part = f" ({att.label})" if att.label else ""
            lines.append(f"- [{att.modality}]{label_part}: {att.path}")
    if request.output_schema:
        lines.append("")
        lines.append(
            "Return ONLY valid JSON conforming to the following schema:"
        )
        lines.append(json.dumps(request.output_schema, indent=2, sort_keys=True))
    return "\n".join(lines).strip()


def _extract_cid(spawn_result: Any) -> str | None:
    if isinstance(spawn_result, str):
        cid = spawn_result.strip()
        return cid or None
    if isinstance(spawn_result, dict):
        for key in ("conversation_id", "cid", "id", "ephemeral_cid"):
            val = spawn_result.get(key)
            if isinstance(val, str) and val.strip():
                return val.strip()
    for attr in ("conversation_id", "cid", "id"):
        val = getattr(spawn_result, attr, None)
        if isinstance(val, str) and val.strip():
            return val.strip()
    return None


def _extract_text(response_result: Any) -> str:
    if isinstance(response_result, str):
        return response_result
    if isinstance(response_result, dict):
        for key in ("raw_text", "text", "content", "output", "response", "message"):
            val = response_result.get(key)
            if isinstance(val, str):
                return val
        return json.dumps(response_result)
    return str(response_result)


@register_s2_provider
class AntigravityHeadlessProvider(MultimodalS2Provider):
    """Multimodal S2 provider backed by an ephemeral Antigravity conversation."""

    provider_id = "antigravity_headless"
    supported_modalities: frozenset[Modality] = frozenset(
        {"text", "image", "audio", "video"}
    )
    marginal_subscription = True
    priority = 10
    cost_usd = 0.0

    def __init__(
        self,
        *,
        spawn_fn: Callable[..., Any] | None = None,
        retire_fn: Callable[..., Any] | None = None,
        response_fn: Callable[..., Any] | None = None,
        model: str | None = None,
        repo_root: Path | str | None = None,
    ) -> None:
        self.spawn_fn = spawn_fn
        self.retire_fn = retire_fn
        self.response_fn = response_fn
        self.default_model = model or _DEFAULT_MODEL_SLUG
        self.repo_root = Path(repo_root) if repo_root is not None else None

    def is_available(self, cwd: Path | str | None = None) -> bool:
        if self.spawn_fn is not None:
            return True
        try:
            import fractalpus.bus.fast_spawn  # noqa: F401
        except ImportError:
            return False

        if os.environ.get("FRACTALPUS_CS_URL") or os.environ.get(
            "ANTIGRAVITY_RPC_URL"
        ):
            return True

        root = Path(cwd) if cwd is not None else (self.repo_root or Path.cwd())
        for rel in (
            ".ops/runtime/cs_endpoint.json",
            ".ops/runtime/rpc_endpoint.json",
        ):
            if (root / rel).exists():
                return True
        return False

    def invoke(self, request: MultimodalS2Request) -> MultimodalS2Response:
        model = request.model or self.default_model
        cwd = request.repo_root or self.repo_root or Path.cwd()
        enforce_pre_dispatch_guards(
            request,
            provider_id=self.provider_id,
            model=model,
            supported_modalities=self.supported_modalities,
            cwd=cwd,
        )

        if self.spawn_fn is None and not self.is_available(cwd=cwd):
            raise S2ProviderUnavailableError(
                f"Provider '{self.provider_id}' is unavailable (no spawn_fn or RPC endpoint configured)."
            )

        prompt = _build_prompt(request)
        slot = f"s2-ephemeral-{uuid.uuid4().hex[:8]}"
        title = f"Ephemeral S2 ({slot})"
        spawn_timeout = min(float(request.timeout_s), 30.0)
        start_t = time.monotonic()

        ephemeral_cid: str | None = None
        archived = False
        raw_text = ""
        payload: dict[str, Any] | None = None
        attachment_sha256s = [
            att.sha256 for att in request.attachments if att.sha256
        ]

        retirer = self.retire_fn or _default_retire_fn

        try:
            if self.spawn_fn is not None:
                spawn_result = self.spawn_fn(
                    slot=slot,
                    title=title,
                    prompt=prompt,
                    repo_root=cwd,
                    model=model,
                    tags=["ephemeral:s2"],
                    timeout_s=spawn_timeout,
                )
            else:
                from fractalpus.bus.fast_spawn import fast_spawn

                spawn_result = fast_spawn(
                    slot=slot,
                    title=title,
                    prompt=prompt,
                    repo_root=cwd,
                    model=model,
                    tags=["ephemeral:s2"],
                    timeout_s=spawn_timeout,
                )

            ephemeral_cid = _extract_cid(spawn_result)
            if not ephemeral_cid:
                raise S2ProviderError(
                    f"Provider '{self.provider_id}' spawn did not return a conversation id."
                )

            _update_lease(
                cwd,
                ephemeral_cid,
                {
                    "cid": ephemeral_cid,
                    "created_utc": _utc_now_iso(),
                    "provider_id": self.provider_id,
                    "pid": os.getpid(),
                    "status": "active",
                },
            )

            if self.response_fn is not None:
                response_result = self.response_fn(
                    cid=ephemeral_cid,
                    request=request,
                    prompt=prompt,
                    model=model,
                    repo_root=cwd,
                    timeout_s=float(request.timeout_s),
                )
            elif isinstance(spawn_result, dict) and any(
                k in spawn_result for k in ("raw_text", "text", "response", "output")
            ):
                response_result = spawn_result
            else:
                raise S2ProviderUnavailableError(
                    f"Provider '{self.provider_id}' cannot return a response because no "
                    "response collector (response_fn) or inline response payload "
                    "('raw_text', 'text', 'response', 'output') was provided."
                )

            raw_text = redact_egress_text(_extract_text(response_result))
            payload = _extract_json_payload(raw_text)
        except S2ProviderError:
            raise
        except Exception as exc:
            raise S2ProviderError(
                redact_egress_text(
                    f"Provider '{self.provider_id}' failed: {exc}"
                )
            ) from exc
        finally:
            if ephemeral_cid:
                try:
                    retirer(ephemeral_cid, archive=True, repo_root=cwd)
                    archived = True
                    _update_lease(
                        cwd,
                        ephemeral_cid,
                        {
                            "status": "archived",
                            "archived_utc": _utc_now_iso(),
                        },
                    )
                except (OSError, RuntimeError, ValueError, TypeError, TimeoutError):
                    archived = False

        latency_ms = (time.monotonic() - start_t) * 1000.0
        return MultimodalS2Response(
            payload=payload,
            raw_text=raw_text,
            provider_id=self.provider_id,
            model=model,
            latency_ms=latency_ms,
            cost_usd=self.cost_usd,
            marginal_subscription=self.marginal_subscription,
            ephemeral_cid=ephemeral_cid,
            archived=archived,
            status="ok",
            metadata={"attachment_sha256s": attachment_sha256s},
        )
