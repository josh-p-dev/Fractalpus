"""Default DAG executor S2 handler backed by ``S2ProviderRegistry``."""

from __future__ import annotations

from collections.abc import Callable, Mapping
from pathlib import Path
from typing import Any

from .base import (
    SUPPORTED_MODALITIES,
    Modality,
    MultimodalMediaAttachment,
    MultimodalS2Request,
)
from .registry import S2ProviderRegistry, get_default_registry


def _coerce_attachments(raw: Any) -> tuple[MultimodalMediaAttachment, ...]:
    if not raw:
        return ()
    if isinstance(raw, (str, Path, MultimodalMediaAttachment)):
        items = [raw]
    else:
        items = list(raw)
    result: list[MultimodalMediaAttachment] = []
    for item in items:
        if isinstance(item, MultimodalMediaAttachment):
            result.append(item)
        elif isinstance(item, Mapping):
            result.append(
                MultimodalMediaAttachment(
                    path=Path(str(item["path"])),
                    modality=item.get("modality"),
                    mime_type=str(item.get("mime_type", "")),
                    label=str(item.get("label", "")),
                    size_bytes=item.get("size_bytes"),
                    sha256=item.get("sha256"),
                )
            )
        else:
            result.append(MultimodalMediaAttachment(path=Path(str(item))))
    return tuple(result)


def _coerce_modalities(raw: Any) -> tuple[Modality, ...]:
    if not raw:
        return ()
    if isinstance(raw, str):
        items = [raw]
    else:
        items = list(raw)
    mods: list[Modality] = []
    for item in items:
        text = str(item).strip().lower()
        if text in SUPPORTED_MODALITIES:
            mods.append(text)  # type: ignore[arg-type]
    return tuple(mods)


def _pick(
    key: str,
    spec: Mapping[str, Any],
    context: Mapping[str, Any],
    route_info: Mapping[str, Any],
    default: Any = None,
) -> Any:
    if key in spec and spec[key] is not None:
        return spec[key]
    if key in route_info and route_info[key] is not None:
        return route_info[key]
    if key in context and context[key] is not None:
        return context[key]
    return default


def build_default_s2_handler(
    *,
    registry: S2ProviderRegistry | None = None,
    repo_root: Path | str | None = None,
    default_provider: str | None = None,
) -> Callable[[Any, Mapping[str, Any], Mapping[str, Any]], dict[str, Any]]:
    """Build a DAG-compatible S2 handler ``(node, context, route_info) -> dict``."""
    resolved_root = Path(repo_root) if repo_root is not None else None

    def handler(
        node: Any,
        context: Mapping[str, Any],
        route_info: Mapping[str, Any],
    ) -> dict[str, Any]:
        spec_obj = getattr(node, "spec", None)
        spec: Mapping[str, Any] = spec_obj if isinstance(spec_obj, Mapping) else {}

        prompt = str(_pick("prompt", spec, context, route_info, "") or "")
        raw_attachments = _pick("attachments", spec, context, route_info, None)
        if raw_attachments is None:
            raw_attachments = _pick("media_paths", spec, context, route_info, None)
        attachments = _coerce_attachments(raw_attachments)

        output_schema = _pick("output_schema", spec, context, route_info, None)
        preferred_provider = _pick(
            "preferred_provider", spec, context, route_info, default_provider
        )
        model = _pick("model", spec, context, route_info, None)
        timeout_s = float(_pick("timeout_s", spec, context, route_info, 120.0))
        require_modalities = _coerce_modalities(
            _pick("require_modalities", spec, context, route_info, None)
        )

        req = MultimodalS2Request(
            prompt=prompt,
            attachments=attachments,
            output_schema=output_schema if isinstance(output_schema, dict) else None,
            preferred_provider=str(preferred_provider) if preferred_provider else None,
            model=str(model) if model else None,
            timeout_s=timeout_s,
            require_modalities=require_modalities,
            repo_root=resolved_root,
        )

        active_registry = registry or get_default_registry(cwd=resolved_root)
        response = active_registry.dispatch(req)
        return {
            "status": response.status,
            "provider_id": response.provider_id,
            "model": response.model,
            "payload": response.payload,
            "raw_text": response.raw_text,
            "latency_ms": float(response.latency_ms),
            "cost_usd": float(response.cost_usd),
            "marginal_subscription": bool(response.marginal_subscription),
            "ephemeral_cid": response.ephemeral_cid,
            "archived": bool(response.archived),
            "receipt_sha256": response.receipt_sha256,
            "error": response.error,
        }

    return handler
