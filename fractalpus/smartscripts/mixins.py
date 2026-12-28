"""Declarative ``smartscript.v2`` inheritance resolver and cooperative Python mixins."""

from __future__ import annotations

import copy
import json
import re
from pathlib import Path
from typing import Any, Mapping, Sequence

from smartscript_depot.core.mixins import (
    AirgapSafeMixin as DepotAirgapSafeMixin,
    ConstitutionalMixin,
    CuriousS2Mixin as DepotCuriousS2Mixin,
    DoctrineGroundedMixin as DepotDoctrineGroundedMixin,
)

DEFAULT_BASES_DIR: Path = Path(__file__).resolve().parents[2] / "smartscripts" / "bases"

_DEEP_MERGE_DICT_KEYS: frozenset[str] = frozenset({"params", "env", "hooks", "metadata"})
_ORDERED_LIST_KEYS: frozenset[str] = frozenset({"nodes", "steps"})

try:
    from fractalpus.smartscripts.cerebellum_cells.trajectory.redact import (
        _is_sensitive_key,
        _redact_string,
        _redact_value,
    )
except Exception:  # pragma: no cover - standalone fallback
    _FB_WIN_USER_PATH_RE = re.compile(r"[A-Za-z]:\\Users\\[^\\/:*?\"<>|\s]+")
    _FB_MAC_USER_PATH_RE = re.compile(r"/Users/[^/\s]+")
    _FB_LINUX_HOME_PATH_RE = re.compile(r"/home/[^/\s]+")
    _FB_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
        (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}\b"), "<REDACTED_SECRET>"),
        (re.compile(r"\bgh[pousr]_[A-Za-z0-9_]{8,}\b"), "<REDACTED_SECRET>"),
        (re.compile(r"(?i)\b(bearer)\s+[A-Za-z0-9._~+/=-]{8,}"), r"\1 <REDACTED_SECRET>"),
        (
            re.compile(r"(?i)\b(api[_-]?key|token|secret|password)\s*[:=]\s*['\"]?([^\s'\";,]{6,})['\"]?"),
            r"\1=<REDACTED_SECRET>",
        ),
    )
    _FB_SENSITIVE_KEY_NAMES: frozenset[str] = frozenset(
        {
            "api_key",
            "apikey",
            "access_token",
            "auth_token",
            "authorization",
            "bearer",
            "client_secret",
            "password",
            "passwd",
            "private_key",
            "secret",
            "secret_key",
            "token",
        }
    )

    def _is_sensitive_key(key: str) -> bool:
        norm = key.strip().lower().replace("-", "_")
        return norm in _FB_SENSITIVE_KEY_NAMES

    def _redact_string(text: str) -> str:
        out = _FB_WIN_USER_PATH_RE.sub("<USER_HOME>", text)
        out = _FB_MAC_USER_PATH_RE.sub("<USER_HOME>", out)
        out = _FB_LINUX_HOME_PATH_RE.sub("<USER_HOME>", out)
        for pattern, repl in _FB_SECRET_PATTERNS:
            out = pattern.sub(repl, out)
        return out

    def _redact_value(value: Any, *, redact_all_strings: bool = False) -> Any:
        if isinstance(value, str):
            if redact_all_strings:
                return "<REDACTED>" if value else ""
            return _redact_string(value)
        if isinstance(value, dict):
            result: dict[str, Any] = {}
            for k, v in value.items():
                key_str = str(k)
                if isinstance(v, str) and _is_sensitive_key(key_str) and v:
                    result[key_str] = "<REDACTED>"
                else:
                    result[key_str] = _redact_value(
                        v,
                        redact_all_strings=redact_all_strings or _is_sensitive_key(key_str),
                    )
            return result
        if isinstance(value, list):
            return [_redact_value(item, redact_all_strings=redact_all_strings) for item in value]
        if isinstance(value, tuple):
            return tuple(_redact_value(item, redact_all_strings=redact_all_strings) for item in value)
        return copy.deepcopy(value)


class InheritanceCycleError(ValueError):
    """Raised when ``extends`` or ``mixins`` forms a direct or transitive cycle."""


class TemplateNotFoundError(FileNotFoundError):
    """Raised when a referenced base or mixin template cannot be located."""


def _manifest_label(manifest: Mapping[str, Any], fallback: str = "<anonymous>") -> str:
    raw = manifest.get("id") or manifest.get("name")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return fallback


def _deep_merge_dicts(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in overlay.items():
        if key in merged and isinstance(merged[key], dict) and isinstance(value, Mapping):
            merged[key] = _deep_merge_dicts(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _entry_key(entry: Any) -> str | None:
    if isinstance(entry, Mapping):
        raw = entry.get("id")
        if raw is None:
            raw = entry.get("step_id")
        if isinstance(raw, str) and raw.strip():
            return raw.strip()
    return None


def _merge_ordered_entries(base_items: Sequence[Any], overlay_items: Sequence[Any]) -> list[Any]:
    result: list[Any] = [copy.deepcopy(item) for item in base_items]
    index_by_key: dict[str, int] = {}
    for idx, item in enumerate(result):
        key = _entry_key(item)
        if key is not None:
            index_by_key[key] = idx

    for item in overlay_items:
        copied = copy.deepcopy(item)
        key = _entry_key(copied)
        if key is not None and key in index_by_key:
            result[index_by_key[key]] = copied
        else:
            if key is not None:
                index_by_key[key] = len(result)
            result.append(copied)
    return result


def _merge_manifests(base: Mapping[str, Any], overlay: Mapping[str, Any]) -> dict[str, Any]:
    merged: dict[str, Any] = copy.deepcopy(dict(base))
    for key, value in overlay.items():
        if key in ("extends", "mixins"):
            continue
        if key in _DEEP_MERGE_DICT_KEYS and isinstance(merged.get(key), dict) and isinstance(value, Mapping):
            merged[key] = _deep_merge_dicts(merged[key], value)
        elif (
            key in _ORDERED_LIST_KEYS
            and isinstance(merged.get(key), list)
            and isinstance(value, Sequence)
            and not isinstance(value, (str, bytes))
        ):
            merged[key] = _merge_ordered_entries(merged[key], value)
        else:
            merged[key] = copy.deepcopy(value)
    return merged


def _lookup_template(
    template_id: str,
    *,
    search_dirs: Sequence[Path],
    registry: Mapping[str, Mapping[str, Any]] | None,
) -> dict[str, Any]:
    if registry is not None and template_id in registry:
        return copy.deepcopy(dict(registry[template_id]))

    candidates = (template_id, f"{template_id}.smartscript.json", f"{template_id}.json")
    for directory in search_dirs:
        for name in candidates:
            candidate_path = directory / name
            if candidate_path.is_file():
                data = json.loads(candidate_path.read_text(encoding="utf-8"))
                if not isinstance(data, dict):
                    raise ValueError(
                        f"SmartScript template '{template_id}' at {candidate_path} must be a JSON object"
                    )
                return copy.deepcopy(data)

    searched = ", ".join(str(d) for d in search_dirs) or "<none>"
    raise TemplateNotFoundError(
        f"SmartScript template '{template_id}' not found in registry or search dirs: [{searched}]"
    )


def _resolve_recursive(
    manifest: Mapping[str, Any],
    *,
    search_dirs: Sequence[Path],
    registry: Mapping[str, Mapping[str, Any]] | None,
    stack: tuple[str, ...],
) -> tuple[dict[str, Any], list[str]]:
    self_label = _manifest_label(manifest)
    if self_label in stack:
        cycle_start = stack.index(self_label)
        cycle_path = " -> ".join((*stack[cycle_start:], self_label))
        raise InheritanceCycleError(f"SmartScript inheritance cycle detected: {cycle_path}")

    next_stack = (*stack, self_label)
    accumulated: dict[str, Any] = {}
    chain: list[str] = []

    extends_id = manifest.get("extends")
    if isinstance(extends_id, str) and extends_id.strip():
        target_id = extends_id.strip()
        if target_id in next_stack:
            cycle_start = next_stack.index(target_id)
            cycle_path = " -> ".join((*next_stack[cycle_start:], target_id))
            raise InheritanceCycleError(f"SmartScript inheritance cycle detected: {cycle_path}")
        base_raw = _lookup_template(target_id, search_dirs=search_dirs, registry=registry)
        base_resolved, base_chain = _resolve_recursive(
            base_raw,
            search_dirs=search_dirs,
            registry=registry,
            stack=next_stack,
        )
        accumulated = _merge_manifests(accumulated, base_resolved)
        for item in base_chain:
            if item not in chain:
                chain.append(item)

    mixins = manifest.get("mixins")
    if isinstance(mixins, Sequence) and not isinstance(mixins, (str, bytes)):
        for mixin_entry in mixins:
            if not isinstance(mixin_entry, str) or not mixin_entry.strip():
                continue
            mixin_id = mixin_entry.strip()
            if mixin_id in next_stack:
                cycle_start = next_stack.index(mixin_id)
                cycle_path = " -> ".join((*next_stack[cycle_start:], mixin_id))
                raise InheritanceCycleError(f"SmartScript inheritance cycle detected: {cycle_path}")
            mixin_raw = _lookup_template(mixin_id, search_dirs=search_dirs, registry=registry)
            mixin_resolved, mixin_chain = _resolve_recursive(
                mixin_raw,
                search_dirs=search_dirs,
                registry=registry,
                stack=next_stack,
            )
            accumulated = _merge_manifests(accumulated, mixin_resolved)
            for item in mixin_chain:
                if item not in chain:
                    chain.append(item)

    resolved = _merge_manifests(accumulated, manifest)
    resolved.pop("extends", None)
    resolved.pop("mixins", None)

    if self_label not in chain:
        chain.append(self_label)
    return resolved, chain


def resolve_smartscript_inheritance(
    manifest: Mapping[str, Any],
    *,
    search_dirs: Sequence[Path | str] | None = None,
    registry: Mapping[str, Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Resolve ``extends`` and ``mixins`` inheritance without mutating inputs."""
    resolved_dirs = (
        tuple(Path(d) for d in search_dirs)
        if search_dirs is not None
        else (DEFAULT_BASES_DIR,)
    )
    resolved, chain = _resolve_recursive(
        copy.deepcopy(dict(manifest)),
        search_dirs=resolved_dirs,
        registry=registry,
        stack=(),
    )
    resolved["_inheritance_chain"] = list(chain)
    resolved.pop("extends", None)
    resolved.pop("mixins", None)
    return resolved


class DoctrineGroundedMixin:
    """Cooperative mixin grounding execution in project doctrine and anti-flattening wisdom."""

    auto_alignment_check: bool = False

    def before_run(self, ctx: dict[str, Any]) -> Any:
        result = super().before_run(ctx)  # type: ignore[misc]
        doctrine = self.load_doctrine()  # type: ignore[attr-defined]
        ctx["doctrine"] = doctrine
        ctx["generator_reasoning"] = doctrine.get("generator_reasoning")
        ctx["known_flattening_modes"] = doctrine.get("known_flattening_modes")
        ctx.setdefault("hooks_fired", []).append("mixin:DoctrineGroundedMixin.before_run")
        if self.auto_alignment_check:
            ctx["alignment_verdict"] = self.evaluate_alignment(
                ctx.get("inputs", {}),
                ctx=ctx,
            )
        return result

    def evaluate_alignment(
        self,
        state: Mapping[str, Any],
        *,
        ctx: dict[str, Any] | None = None,
    ) -> str:
        """Evaluate 3-outcome constituent alignment against loaded doctrine."""
        doctrine = ctx.get("doctrine") if isinstance(ctx, Mapping) else None
        return self.check_alignment(  # type: ignore[attr-defined]
            state,
            doctrine=doctrine if isinstance(doctrine, Mapping) else None,
            ctx=ctx,
        )


class AirgapSafeMixin:
    """Cooperative mixin that redacts secrets and machine-local paths from receipts."""

    @staticmethod
    def redact_payload(value: Any) -> Any:
        """Scrub secrets and host user paths from ``value``."""
        return _redact_value(value)

    def after_run(self, ctx: dict[str, Any], receipt: Any) -> Any:
        hook_name = "mixin:AirgapSafeMixin.after_run"
        if hasattr(receipt, "outputs"):
            receipt.outputs = self.redact_payload(receipt.outputs)
        if hasattr(receipt, "telemetry"):
            receipt.telemetry = self.redact_payload(receipt.telemetry)
        ctx_hooks = ctx.setdefault("hooks_fired", [])
        ctx_hooks.append(hook_name)
        if hasattr(receipt, "hooks_fired") and isinstance(receipt.hooks_fired, list):
            if receipt.hooks_fired is not ctx_hooks:
                receipt.hooks_fired.append(hook_name)
        return super().after_run(ctx, receipt)  # type: ignore[misc]


class CuriousS2Mixin:
    """Cooperative mixin that injects curiosity context and default initial files for S2."""

    default_initial_files: tuple[str, ...] = ()
    curiosity_context: Mapping[str, Any] = {}

    def run_s2(
        self,
        step_id: str,
        goal: str,
        *,
        context: Mapping[str, Any] | None = None,
        initial_files: Sequence[str] | None = None,
        output_schema: Mapping[str, Any] | None = None,
        ctx: dict[str, Any] | None = None,
    ) -> Any:
        merged_context: dict[str, Any] = copy.deepcopy(dict(self.curiosity_context))
        if context is not None:
            merged_context.update(copy.deepcopy(dict(context)))

        merged_files: list[str] = []
        seen: set[str] = set()
        for entry in (*self.default_initial_files, *(initial_files or ())):
            if entry not in seen:
                seen.add(entry)
                merged_files.append(entry)

        return super().run_s2(  # type: ignore[misc]
            step_id,
            goal,
            context=merged_context,
            initial_files=merged_files,
            output_schema=output_schema,
            ctx=ctx,
        )


__all__ = [
    "DEFAULT_BASES_DIR",
    "InheritanceCycleError",
    "TemplateNotFoundError",
    "resolve_smartscript_inheritance",
    "ConstitutionalMixin",
    "DepotAirgapSafeMixin",
    "DepotCuriousS2Mixin",
    "DepotDoctrineGroundedMixin",
    "DoctrineGroundedMixin",
    "AirgapSafeMixin",
    "CuriousS2Mixin",
    "_is_sensitive_key",
    "_redact_string",
    "_redact_value",
]
