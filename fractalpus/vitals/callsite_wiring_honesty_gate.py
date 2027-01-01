"""Live Call-Site Verifier Dispatch Coverage & Zero-Laundering Vitals AST Gate (GP-3 #9164).

Pure Python 3.10+ stdlib AST auditor that verifies runtime imports actually
have genuine ``ast.Call`` invocation sites rather than bare unused re-exports
or bottom-of-file import laundering.
"""

from __future__ import annotations

import ast
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.vitals.zero_drift_import_cycle_gate import audit_import_cycles

CALLSITE_WIRING_HONESTY_SCHEMA_VERSION: str = "gp3.callsite_wiring_honesty_gate.v1"


@dataclass(frozen=True)
class LaunderedImportFinding:
    """Single imported symbol lacking any genuine live call-site invocation."""

    symbol: str
    module: str
    line: int
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "symbol": self.symbol,
            "module": self.module,
            "line": self.line,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class CallSiteHonestyReport:
    """Fail-closed report emitted by :func:`audit_callsite_wiring_honesty`."""

    schema_version: str
    honest: bool
    status: str
    target_path: str
    imported_symbols: tuple[str, ...]
    called_symbols: tuple[str, ...]
    laundered_findings: tuple[LaunderedImportFinding, ...]
    errors: tuple[str, ...]
    created_at: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "honest": self.honest,
            "status": self.status,
            "target_path": self.target_path,
            "imported_symbols": list(self.imported_symbols),
            "called_symbols": list(self.called_symbols),
            "laundered_findings": [f.to_dict() for f in self.laundered_findings],
            "errors": list(self.errors),
            "created_at": self.created_at,
        }


@dataclass(frozen=True)
class _TrackedImport:
    symbol: str
    local_name: str
    module: str
    line: int
    dotted_name: str | None = None

    @property
    def display_name(self) -> str:
        if self.local_name != self.symbol:
            return f"{self.symbol} as {self.local_name}"
        return self.symbol


def _is_type_checking_if(node: ast.If) -> bool:
    test = node.test
    if isinstance(test, ast.Name) and test.id == "TYPE_CHECKING":
        return True
    return isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"


def _iter_runtime_nodes(tree: ast.AST) -> Iterable[ast.AST]:
    """Yield AST nodes while skipping ``if TYPE_CHECKING:`` branches."""
    stack: list[ast.AST] = [tree]
    while stack:
        current = stack.pop()
        if isinstance(current, ast.If) and _is_type_checking_if(current):
            stack.extend(current.orelse)
            continue
        yield current
        stack.extend(ast.iter_child_nodes(current))


def _dotted_chain(node: ast.AST) -> list[str]:
    """Return dotted prefix names for a ``Name`` / ``Attribute`` call target."""
    parts: list[str] = []
    cur: ast.AST = node
    while isinstance(cur, ast.Attribute):
        parts.append(cur.attr)
        cur = cur.value
    if not isinstance(cur, ast.Name):
        return []
    parts.append(cur.id)
    parts.reverse()
    chains: list[str] = []
    for idx in range(1, len(parts) + 1):
        chains.append(".".join(parts[:idx]))
    return chains


def _matches_module_prefixes(module: str, prefixes: tuple[str, ...]) -> bool:
    if not prefixes:
        return True
    for prefix in prefixes:
        if module == prefix or module.startswith(f"{prefix}."):
            return True
        if prefix.endswith(".") and module.startswith(prefix):
            return True
    return False


def _load_source(
    source_or_path: str | Path,
    path_label: str,
) -> tuple[str | None, str, str | None]:
    """Return ``(source_text, display_path, error_message)``."""
    if isinstance(source_or_path, Path):
        label = path_label or str(source_or_path)
        try:
            return source_or_path.read_text(encoding="utf-8"), label, None
        except (OSError, UnicodeDecodeError) as exc:
            return None, label, f"failed to read {label}: {type(exc).__name__}: {exc}"

    raw = str(source_or_path)
    if "\n" in raw or "\r" in raw:
        return raw, path_label or "<source>", None

    candidate = Path(raw)
    looks_like_path = raw.endswith(".py")
    try:
        exists = candidate.is_file()
    except OSError:
        exists = False

    if exists or looks_like_path:
        label = path_label or raw
        try:
            return candidate.read_text(encoding="utf-8"), label, None
        except (OSError, UnicodeDecodeError) as exc:
            return None, label, f"failed to read {label}: {type(exc).__name__}: {exc}"

    return raw, path_label or "<source>", None


def _collect_tracked_imports(
    tree: ast.Module,
    *,
    target_symbol_set: frozenset[str] | None,
    module_prefix_tuple: tuple[str, ...],
) -> list[_TrackedImport]:
    tracked: list[_TrackedImport] = []
    seen: set[tuple[str, str, int]] = set()

    for node in _iter_runtime_nodes(tree):
        if isinstance(node, ast.ImportFrom):
            raw_mod = node.module or ""
            full_mod = f"{'.' * node.level}{raw_mod}" if node.level else raw_mod
            if full_mod == "__future__":
                continue
            if not _matches_module_prefixes(full_mod, module_prefix_tuple):
                continue
            for alias in node.names:
                if alias.name == "*":
                    continue
                local_name = alias.asname or alias.name
                if (
                    target_symbol_set is not None
                    and alias.name not in target_symbol_set
                    and local_name not in target_symbol_set
                ):
                    continue
                key = (local_name, full_mod, node.lineno)
                if key in seen:
                    continue
                seen.add(key)
                tracked.append(
                    _TrackedImport(
                        symbol=alias.name,
                        local_name=local_name,
                        module=full_mod,
                        line=node.lineno,
                    )
                )
        elif isinstance(node, ast.Import):
            for alias in node.names:
                mod_name = alias.name
                if mod_name == "__future__":
                    continue
                if not _matches_module_prefixes(mod_name, module_prefix_tuple):
                    continue
                local_name = alias.asname or mod_name.split(".", 1)[0]
                if (
                    target_symbol_set is not None
                    and mod_name not in target_symbol_set
                    and local_name not in target_symbol_set
                ):
                    continue
                key = (local_name, mod_name, node.lineno)
                if key in seen:
                    continue
                seen.add(key)
                tracked.append(
                    _TrackedImport(
                        symbol=mod_name,
                        local_name=local_name,
                        module=mod_name,
                        line=node.lineno,
                        dotted_name=mod_name if alias.asname is None else None,
                    )
                )

    tracked.sort(key=lambda item: (item.line, item.local_name, item.module))
    return tracked


def _collect_called_refs(tree: ast.Module) -> set[str]:
    called: set[str] = set()
    for node in _iter_runtime_nodes(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if isinstance(func, ast.Name):
            called.add(func.id)
        elif isinstance(func, ast.Attribute):
            called.update(_dotted_chain(func))
    return called


def audit_callsite_wiring_honesty(
    source_or_path: str | Path,
    *,
    target_symbols: Iterable[str] | None = None,
    module_prefixes: Iterable[str] | None = None,
    path_label: str = "",
) -> CallSiteHonestyReport:
    """Audit Python source/file for runtime imports lacking live ``ast.Call`` sites.

    Fails closed (``honest=False``) on unreadable files, syntax errors, or any
    tracked imported symbol that has zero genuine runtime call sites.
    """
    created_at = datetime.now(timezone.utc).isoformat()
    source, resolved_path, read_err = _load_source(source_or_path, path_label)
    if read_err is not None or source is None:
        return CallSiteHonestyReport(
            schema_version=CALLSITE_WIRING_HONESTY_SCHEMA_VERSION,
            honest=False,
            status="error",
            target_path=resolved_path,
            imported_symbols=(),
            called_symbols=(),
            laundered_findings=(),
            errors=(read_err or f"failed to load {resolved_path}",),
            created_at=created_at,
        )

    try:
        tree = ast.parse(source, filename=resolved_path)
    except (SyntaxError, ValueError) as exc:
        return CallSiteHonestyReport(
            schema_version=CALLSITE_WIRING_HONESTY_SCHEMA_VERSION,
            honest=False,
            status="error",
            target_path=resolved_path,
            imported_symbols=(),
            called_symbols=(),
            laundered_findings=(),
            errors=(f"syntax error in {resolved_path}: {type(exc).__name__}: {exc}",),
            created_at=created_at,
        )

    target_symbol_set = (
        frozenset(target_symbols) if target_symbols is not None else None
    )
    module_prefix_tuple = (
        tuple(p for p in module_prefixes if p) if module_prefixes is not None else ()
    )

    tracked = _collect_tracked_imports(
        tree,
        target_symbol_set=target_symbol_set,
        module_prefix_tuple=module_prefix_tuple,
    )
    called_refs = _collect_called_refs(tree)

    imported_names: set[str] = set()
    called_tracked: set[str] = set()
    findings: list[LaunderedImportFinding] = []

    for item in tracked:
        imported_names.add(item.local_name)
        is_called = item.local_name in called_refs or (
            item.dotted_name is not None and item.dotted_name in called_refs
        )
        if is_called:
            called_tracked.add(item.local_name)
        else:
            findings.append(
                LaunderedImportFinding(
                    symbol=item.local_name,
                    module=item.module,
                    line=item.line,
                    reason=(
                        f"imported symbol '{item.display_name}' from '{item.module}' "
                        "has zero live ast.Call sites (possible bare re-export or "
                        "import laundering)"
                    ),
                )
            )

    honest = len(findings) == 0
    return CallSiteHonestyReport(
        schema_version=CALLSITE_WIRING_HONESTY_SCHEMA_VERSION,
        honest=honest,
        status="ok" if honest else "fail",
        target_path=resolved_path,
        imported_symbols=tuple(sorted(imported_names)),
        called_symbols=tuple(sorted(called_tracked)),
        laundered_findings=tuple(findings),
        errors=(),
        created_at=created_at,
    )


def audit_callsite_and_import_cycles(
    source_or_path: str | Path,
    cycle_root: str | Path | None = None,
    *,
    target_symbols: Iterable[str] | None = None,
    module_prefixes: Iterable[str] | None = None,
    package_name: str = "",
    path_label: str = "",
) -> dict[str, Any]:
    """Run call-site wiring honesty together with AST import-cycle regression audit."""
    callsite_report = audit_callsite_wiring_honesty(
        source_or_path,
        target_symbols=target_symbols,
        module_prefixes=module_prefixes,
        path_label=path_label,
    )
    resolved_cycle_root: Path | None = None
    if cycle_root is not None:
        resolved_cycle_root = Path(cycle_root)
    elif isinstance(source_or_path, Path):
        resolved_cycle_root = (
            source_or_path if source_or_path.is_dir() else source_or_path.parent
        )
    else:
        candidate = Path(str(source_or_path))
        if "\n" not in str(source_or_path) and candidate.exists():
            resolved_cycle_root = candidate if candidate.is_dir() else candidate.parent

    cycle_report = (
        audit_import_cycles(resolved_cycle_root, package_name=package_name)
        if resolved_cycle_root is not None
        else None
    )
    ok = callsite_report.honest and (cycle_report is None or cycle_report.cycle_free)
    return {
        "ok": ok,
        "callsite": callsite_report.to_dict(),
        "import_cycles": cycle_report.to_dict() if cycle_report is not None else None,
    }


__all__ = [
    "CALLSITE_WIRING_HONESTY_SCHEMA_VERSION",
    "CallSiteHonestyReport",
    "LaunderedImportFinding",
    "audit_callsite_and_import_cycles",
    "audit_callsite_wiring_honesty",
]
