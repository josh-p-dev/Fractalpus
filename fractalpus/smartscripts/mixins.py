"""Declarative ``smartscript.v2`` inheritance resolver and cooperative Python mixins."""
from __future__ import annotations

import copy
import json
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

try:
    from smartscript_depot.core.mixins import (
        AirgapSafeMixin as DepotAirgapSafeMixin, BudgetMixin, ConstitutionalMixin,
        CuriousS2Mixin as DepotCuriousS2Mixin, DoctrineGroundedMixin as DepotDoctrineGroundedMixin,
        PrivacyMixin, ReceiptingMixin, RetryMixin, StageRatchetMixin,
    )
    DEPOT_AVAILABLE = True
except ImportError:  # pragma: no cover - isolated wheel fallback without smartscript-depot
    DEPOT_AVAILABLE = False
    class PrivacyMixin:  # type: ignore[no-redef]
        airgap_safe: bool = True
        @staticmethod
        def redact_text(text: str) -> str:
            return text
        @classmethod
        def redact_value(cls, value: Any) -> Any:
            if isinstance(value, str):
                return cls.redact_text(value)
            if isinstance(value, dict):
                return {k: cls.redact_value(v) for k, v in value.items()}
            return type(value)(cls.redact_value(i) for i in value) if isinstance(value, (list, tuple)) else value
    DepotAirgapSafeMixin = type("DepotAirgapSafeMixin", (PrivacyMixin,), {"airgap_safe": True})  # type: ignore[assignment,misc]
    DepotDoctrineGroundedMixin = type("DepotDoctrineGroundedMixin", (), {"doctrine_refs": ()})  # type: ignore[assignment,misc]
    DepotCuriousS2Mixin = type("DepotCuriousS2Mixin", (), {"curiosity_enabled": True, "curiosity_threshold": 0.65})  # type: ignore[assignment,misc]
    ConstitutionalMixin = type("ConstitutionalMixin", (), {"constitution_text": ""})  # type: ignore[assignment,misc]
    ReceiptingMixin = type("ReceiptingMixin", (), {})  # type: ignore[assignment,misc]
    RetryMixin = type("RetryMixin", (), {"retry_max_attempts": 3, "retry_backoff_s": 0.05})  # type: ignore[assignment,misc]
    BudgetMixin = type("BudgetMixin", (), {"max_budget_usd": None})  # type: ignore[assignment,misc]
    StageRatchetMixin = type("StageRatchetMixin", (), {"maturity_meta": None})  # type: ignore[assignment,misc]

try:
    from fractalpus.smartscripts.cerebellum_cells.trajectory.redact import _is_sensitive_key, _redact_string, _redact_value
    _TRAJ_REDACT_VALUE: Any = _redact_value
except Exception:  # pragma: no cover - fallback delegating to depot PrivacyMixin
    _TRAJ_REDACT_VALUE = None
    _SENSITIVE_KEYS = frozenset({"api_key", "apikey", "access_token", "auth_token", "authorization", "bearer", "client_secret", "password", "passwd", "private_key", "secret", "secret_key", "token"})
    def _is_sensitive_key(key: str) -> bool:
        return key.strip().lower().replace("-", "_") in _SENSITIVE_KEYS
    def _redact_string(text: str) -> str:
        return PrivacyMixin.redact_text(text)
    def _redact_value(value: Any, *, redact_all_strings: bool = False) -> Any:
        if isinstance(value, str) and redact_all_strings:
            return "<REDACTED>" if value else ""
        if isinstance(value, dict):
            return {str(k): "<REDACTED>" if isinstance(v, str) and _is_sensitive_key(str(k)) and v else _redact_value(v, redact_all_strings=redact_all_strings or _is_sensitive_key(str(k))) for k, v in value.items()}
        return PrivacyMixin.redact_value(value)

DEFAULT_BASES_DIR: Path = Path(__file__).resolve().parents[2] / "smartscripts" / "bases"
_DEEP_MERGE_DICT_KEYS = frozenset({"params", "env", "hooks", "metadata"})
_ORDERED_LIST_KEYS = frozenset({"nodes", "steps"})

class InheritanceCycleError(ValueError):
    """Raised when ``extends`` or ``mixins`` forms a direct or transitive cycle."""
class TemplateNotFoundError(FileNotFoundError):
    """Raised when a referenced base or mixin template cannot be located."""
def _deep_merge_dicts(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = copy.deepcopy(dict(base))
    for k, v in overlay.items():
        merged[k] = _deep_merge_dicts(merged[k], v) if k in merged and isinstance(merged[k], dict) and isinstance(v, Mapping) else copy.deepcopy(v)
    return merged
def _entry_key(entry: Any) -> str | None:
    raw = (entry.get("id") if entry.get("id") is not None else entry.get("step_id")) if isinstance(entry, Mapping) else None
    return raw.strip() if isinstance(raw, str) and raw.strip() else None
def _merge_ordered_entries(base_items: Sequence[Any], overlay_items: Sequence[Any]) -> list[Any]:
    result = [copy.deepcopy(item) for item in base_items]
    idx = {k: i for i, item in enumerate(result) if (k := _entry_key(item)) is not None}
    for item in overlay_items:
        copied, key = copy.deepcopy(item), _entry_key(item)
        if key is not None and key in idx:
            result[idx[key]] = copied
        else:
            if key is not None:
                idx[key] = len(result)
            result.append(copied)
    return result
def _merge_manifests(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = copy.deepcopy(dict(base))
    for k, v in overlay.items():
        if k in ("extends", "mixins"):
            continue
        if k in _DEEP_MERGE_DICT_KEYS and isinstance(merged.get(k), dict) and isinstance(v, Mapping):
            merged[k] = _deep_merge_dicts(merged[k], v)
        elif k in _ORDERED_LIST_KEYS and isinstance(merged.get(k), list) and isinstance(v, Sequence) and not isinstance(v, (str, bytes)):
            merged[k] = _merge_ordered_entries(merged[k], v)
        else:
            merged[k] = copy.deepcopy(v)
    return merged
def _lookup_template(template_id: str, *, search_dirs: Sequence[Path], registry: Mapping[str, Mapping[str, Any]] | None) -> dict[str, Any]:
    if registry is not None and template_id in registry:
        return copy.deepcopy(dict(registry[template_id]))
    for d in search_dirs:
        for name in (template_id, f"{template_id}.smartscript.json", f"{template_id}.json"):
            if (p := d / name).is_file():
                data = json.loads(p.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError(f"SmartScript template '{template_id}' at {p} must be a JSON object")
                return copy.deepcopy(data)
    raise TemplateNotFoundError(f"SmartScript template '{template_id}' not found in registry or search dirs: [{', '.join(map(str, search_dirs)) or '<none>'}]")
def _resolve_recursive(manifest: Mapping[str, Any], *, search_dirs: Sequence[Path], registry: Mapping[str, Mapping[str, Any]] | None, stack: tuple[str, ...]) -> tuple[dict[str, Any], list[str]]:
    raw_label = manifest.get("id") or manifest.get("name")
    label = raw_label.strip() if isinstance(raw_label, str) and raw_label.strip() else "<anonymous>"
    if label in stack:
        raise InheritanceCycleError(f"SmartScript inheritance cycle detected: {' -> '.join((*stack[stack.index(label):], label))}")
    next_stack, accumulated, chain = (*stack, label), {}, []
    ext, mixins = manifest.get("extends"), manifest.get("mixins")
    deps = ([ext.strip()] if isinstance(ext, str) and ext.strip() else []) + ([m.strip() for m in mixins if isinstance(m, str) and m.strip()] if isinstance(mixins, Sequence) and not isinstance(mixins, (str, bytes)) else [])
    for dep_id in deps:
        if dep_id in next_stack:
            raise InheritanceCycleError(f"SmartScript inheritance cycle detected: {' -> '.join((*next_stack[next_stack.index(dep_id):], dep_id))}")
        dep_res, dep_chain = _resolve_recursive(_lookup_template(dep_id, search_dirs=search_dirs, registry=registry), search_dirs=search_dirs, registry=registry, stack=next_stack)
        accumulated = _merge_manifests(accumulated, dep_res)
        chain.extend(item for item in dep_chain if item not in chain)
    if label not in chain:
        chain.append(label)
    return _merge_manifests(accumulated, manifest), chain
def resolve_smartscript_inheritance(manifest: Mapping[str, Any], *, search_dirs: Sequence[Path | str] | None = None, registry: Mapping[str, Mapping[str, Any]] | None = None) -> dict[str, Any]:
    """Resolve ``extends`` and ``mixins`` inheritance without mutating inputs."""
    dirs = tuple(Path(d) for d in search_dirs) if search_dirs is not None else (DEFAULT_BASES_DIR,)
    resolved, chain = _resolve_recursive(copy.deepcopy(dict(manifest)), search_dirs=dirs, registry=registry, stack=())
    resolved["_inheritance_chain"] = list(chain)
    return resolved

class DoctrineGroundedMixin(DepotDoctrineGroundedMixin):
    """Cooperative mixin grounding execution in project doctrine and anti-flattening wisdom."""
    auto_alignment_check: bool = False
    def before_run(self, ctx: dict[str, Any]) -> Any:
        parent = getattr(super(), "before_run", None)
        result = parent(ctx) if callable(parent) else None
        doctrine = self.load_doctrine()  # type: ignore[attr-defined]
        ctx["doctrine"], ctx["generator_reasoning"], ctx["known_flattening_modes"] = doctrine, doctrine.get("generator_reasoning"), doctrine.get("known_flattening_modes")
        ctx.setdefault("hooks_fired", []).append("mixin:DoctrineGroundedMixin.before_run")
        if self.auto_alignment_check:
            ctx["alignment_verdict"] = self.evaluate_alignment(ctx.get("inputs", {}), ctx=ctx)
        return result
    def evaluate_alignment(self, state: Mapping[str, Any], *, ctx: dict[str, Any] | None = None) -> str:
        doctrine = ctx.get("doctrine") if isinstance(ctx, Mapping) else None
        return self.check_alignment(state, doctrine=doctrine if isinstance(doctrine, Mapping) else None, ctx=ctx)  # type: ignore[attr-defined]
class AirgapSafeMixin(DepotAirgapSafeMixin):
    """Cooperative mixin that redacts secrets and machine-local paths from receipts."""
    @classmethod
    def redact_payload(cls, value: Any) -> Any:
        return _TRAJ_REDACT_VALUE(value) if _TRAJ_REDACT_VALUE is not None else cls.redact_value(value)
    def after_run(self, ctx: dict[str, Any], receipt: Any) -> Any:
        hook_name = "mixin:AirgapSafeMixin.after_run"
        for field in ("outputs", "telemetry"):
            if hasattr(receipt, field):
                setattr(receipt, field, self.redact_payload(getattr(receipt, field)))
        ctx_hooks = ctx.setdefault("hooks_fired", [])
        ctx_hooks.append(hook_name)
        if hasattr(receipt, "hooks_fired") and isinstance(receipt.hooks_fired, list) and receipt.hooks_fired is not ctx_hooks:
            receipt.hooks_fired.append(hook_name)
        parent = getattr(super(), "after_run", None)
        return parent(ctx, receipt) if callable(parent) else None
class CuriousS2Mixin(DepotCuriousS2Mixin):
    """Cooperative mixin that injects curiosity context and default initial files for S2."""
    default_initial_files: tuple[str, ...] = ()
    curiosity_context: Mapping[str, Any] = {}
    def run_s2(self, step_id: str, goal: str, *, context: Mapping[str, Any] | None = None, initial_files: Sequence[str] | None = None, output_schema: Mapping[str, Any] | None = None, ctx: dict[str, Any] | None = None) -> Any:
        merged_context = copy.deepcopy(dict(self.curiosity_context))
        if context is not None:
            merged_context.update(copy.deepcopy(dict(context)))
        merged_files = list(dict.fromkeys((*self.default_initial_files, *(initial_files or ()))))
        return super().run_s2(step_id, goal, context=merged_context, initial_files=merged_files, output_schema=output_schema, ctx=ctx)  # type: ignore[misc]

__all__ = [
    "AirgapSafeMixin", "BudgetMixin", "ConstitutionalMixin", "CuriousS2Mixin",
    "DEFAULT_BASES_DIR", "DEPOT_AVAILABLE", "DepotAirgapSafeMixin", "DepotCuriousS2Mixin",
    "DepotDoctrineGroundedMixin", "DoctrineGroundedMixin", "InheritanceCycleError",
    "PrivacyMixin", "ReceiptingMixin", "RetryMixin", "StageRatchetMixin",
    "TemplateNotFoundError", "_is_sensitive_key", "_redact_string", "_redact_value",
    "resolve_smartscript_inheritance",
]
