"""Auto-discovery and self-registration registry for Fractalpus organ probes.

Pure Python 3.10+ stdlib-only module (``python -I`` safe, zero external deps).
"""

from __future__ import annotations

import hashlib
import importlib
import importlib.util
import sys
import threading
import uuid
from pathlib import Path
from typing import Any, Callable

from ._common import OrganProbeContext

__all__ = [
    "OrganProbeContext",
    "register_organ_probe",
    "discover_organ_probes",
    "get_organ_probe_registry",
    "get_organs_registry",
]

_DISCOVERY_LOCK = threading.RLock()
_MODULE_REGISTRY: list[dict[str, Any]] = []
_ACTIVE_SCAN_BUFFER: list[dict[str, Any]] | None = None


def _build_record(
    *,
    id: str,
    name: str,
    required: bool = True,
    optional_until_merged: bool = False,
    order: int = 100,
    remediation: str | None = None,
    module_name: str = "",
    audit_fn: Callable[..., dict[str, Any]],
    dogfood_fn: Callable[[Path, Path, dict[str, Any]], dict[str, Any]] | None = None,
) -> dict[str, Any]:
    return {
        "id": str(id),
        "name": str(name),
        "required": bool(required),
        "optional_until_merged": bool(optional_until_merged),
        "order": int(order),
        "remediation": remediation,
        "module_name": str(module_name),
        "audit_fn": audit_fn,
        "dogfood_fn": dogfood_fn,
    }


def register_organ_probe(
    *,
    id: str,
    name: str,
    required: bool = True,
    optional_until_merged: bool = False,
    order: int = 100,
    remediation: str | None = None,
    dogfood_fn: Callable[[Path, Path, dict[str, Any]], dict[str, Any]] | None = None,
) -> Callable[[Callable[..., dict[str, Any]]], Callable[..., dict[str, Any]]]:
    """Decorator that attaches probe metadata and registers an organ probe."""

    def _decorator(fn: Callable[..., dict[str, Any]]) -> Callable[..., dict[str, Any]]:
        record = _build_record(
            id=id,
            name=name,
            required=required,
            optional_until_merged=optional_until_merged,
            order=order,
            remediation=remediation,
            module_name=getattr(fn, "__module__", ""),
            audit_fn=fn,
            dogfood_fn=dogfood_fn,
        )
        setattr(fn, "_organ_probe_spec", record)
        with _DISCOVERY_LOCK:
            target = _ACTIVE_SCAN_BUFFER if _ACTIVE_SCAN_BUFFER is not None else _MODULE_REGISTRY
            target.append(record)
        return fn

    return _decorator


def _load_default_module(module_name: str, *, reload: bool = False) -> Any:
    with _DISCOVERY_LOCK:
        if module_name in sys.modules:
            if reload:
                return importlib.reload(sys.modules[module_name])
            return sys.modules[module_name]
        return importlib.import_module(module_name)


def _load_custom_module(py_file: Path, package_dir: Path) -> Any:
    digest = hashlib.sha1(f"{package_dir}:{py_file}".encode("utf-8")).hexdigest()[:12]
    unique_name = f"_fractalpus_custom_organ_probe_{py_file.stem}_{digest}_{uuid.uuid4().hex[:8]}"
    existing = sys.modules.get(unique_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(unique_name, str(py_file))
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {py_file}")
    module = importlib.util.module_from_spec(spec)
    if unique_name not in sys.modules:
        sys.modules[unique_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(unique_name, None)
        raise
    return module


def discover_organ_probes(
    package_dir: Path | str | None = None,
    *,
    reload: bool = False,
) -> tuple[dict[str, Any], ...]:
    """Scan ``package_dir`` for organ probe modules and return sorted records."""
    global _ACTIVE_SCAN_BUFFER

    default_dir = Path(__file__).resolve().parent
    is_default = package_dir is None
    scan_dir = default_dir if is_default else Path(package_dir).resolve()

    if not scan_dir.is_dir():
        return ()

    py_files = sorted(
        (p for p in scan_dir.iterdir() if p.is_file() and p.suffix == ".py" and not p.stem.startswith("_")),
        key=lambda p: p.name,
    )

    with _DISCOVERY_LOCK:
        staging: list[dict[str, Any]] = []
        prev_buffer = _ACTIVE_SCAN_BUFFER
        _ACTIVE_SCAN_BUFFER = staging
        try:
            for py_file in py_files:
                before_count = len(staging)
                if is_default:
                    module_name = f"{__name__}.{py_file.stem}"
                    module = _load_default_module(module_name, reload=reload)
                    display_module_name = module_name
                else:
                    module = _load_custom_module(py_file, scan_dir)
                    display_module_name = py_file.stem

                # Normalize module_name on any decorator-registered records from this file.
                for rec in staging[before_count:]:
                    rec["module_name"] = display_module_name

                # Collect decorator-registered probes already attached to module attributes
                # (essential when the module was already in sys.modules and reload=False).
                loaded_mod_name = getattr(module, "__name__", None)
                for obj in vars(module).values():
                    attached = getattr(obj, "_organ_probe_spec", None)
                    if not isinstance(attached, dict):
                        continue
                    if loaded_mod_name is not None and getattr(obj, "__module__", None) != loaded_mod_name:
                        continue
                    audit_fn = attached.get("audit_fn")
                    if not callable(audit_fn):
                        continue
                    spec_id = str(attached["id"])
                    if not any(
                        r["id"] == spec_id and r["module_name"] == display_module_name
                        for r in staging[before_count:]
                    ):
                        rec = dict(attached)
                        rec["module_name"] = display_module_name
                        staging.append(rec)

                # Also support module-level ORGAN_PROBE_SPEC dict protocol.
                raw_spec = getattr(module, "ORGAN_PROBE_SPEC", None)
                if isinstance(raw_spec, dict):
                    audit_fn = raw_spec.get("audit_fn") or raw_spec.get("probe_fn")
                    if callable(audit_fn):
                        spec_id = str(raw_spec["id"])
                        if not any(
                            r["id"] == spec_id and r["module_name"] == display_module_name
                            for r in staging[before_count:]
                        ):
                            staging.append(
                                _build_record(
                                    id=spec_id,
                                    name=str(raw_spec["name"]),
                                    required=bool(raw_spec.get("required", True)),
                                    optional_until_merged=bool(raw_spec.get("optional_until_merged", False)),
                                    order=int(raw_spec.get("order", 100)),
                                    remediation=raw_spec.get("remediation"),
                                    module_name=display_module_name,
                                    audit_fn=audit_fn,
                                    dogfood_fn=raw_spec.get("dogfood_fn"),
                                )
                            )
        finally:
            _ACTIVE_SCAN_BUFFER = prev_buffer

        staging.sort(key=lambda rec: (int(rec.get("order", 100)), str(rec.get("module_name", "")), str(rec["id"])))

        if is_default:
            _MODULE_REGISTRY.clear()
            _MODULE_REGISTRY.extend(staging)

        return tuple(dict(rec) for rec in staging)


def get_organ_probe_registry(
    package_dir: Path | str | None = None,
    *,
    reload: bool = False,
) -> tuple[dict[str, Any], ...]:
    """Return full discovered organ probe records."""
    return discover_organ_probes(package_dir=package_dir, reload=reload)


def get_organs_registry(
    package_dir: Path | str | None = None,
    *,
    reload: bool = False,
) -> tuple[dict[str, Any], ...]:
    """Return lightweight organ spec dicts (id, name, required, optional_until_merged)."""
    records = discover_organ_probes(package_dir=package_dir, reload=reload)
    return tuple(
        {
            "id": rec["id"],
            "name": rec["name"],
            "required": rec["required"],
            "optional_until_merged": rec["optional_until_merged"],
        }
        for rec in records
    )
