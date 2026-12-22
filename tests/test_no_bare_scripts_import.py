"""AST guard preventing unguarded ``import scripts`` / ``from scripts import`` in tests/.

Under ``PYTHONPATH=""``, pytest does not add the repository root to ``sys.path``
unless a test file explicitly bootstraps it (e.g., ``sys.path.insert(0, ...)``)
or uses ``importlib.util.spec_from_file_location``.
"""

from __future__ import annotations

import ast
from pathlib import Path

TESTS_DIR = Path(__file__).resolve().parent


def _is_sys_path_bootstrap(node: ast.AST) -> bool:
    """Return True if *node* is a ``sys.path.insert(...)`` or ``sys.path.append(...)`` call."""
    if not isinstance(node, ast.Call):
        return False
    func = node.func
    if not isinstance(func, ast.Attribute) or func.attr not in {"insert", "append"}:
        return False
    value = func.value
    return (
        isinstance(value, ast.Attribute)
        and value.attr == "path"
        and isinstance(value.value, ast.Name)
        and value.value.id == "sys"
    )


def _catches_import_error(handlers: list[ast.ExceptHandler]) -> bool:
    """Return True if any handler catches ImportError, ModuleNotFoundError, or all exceptions."""
    for handler in handlers:
        exc = handler.type
        if exc is None:
            return True
        if isinstance(exc, ast.Name) and exc.id in {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}:
            return True
        if isinstance(exc, ast.Tuple):
            for elt in exc.elts:
                if isinstance(elt, ast.Name) and elt.id in {"ImportError", "ModuleNotFoundError", "Exception", "BaseException"}:
                    return True
    return False


def _scripts_import_description(node: ast.AST) -> str | None:
    """Return a short description if *node* imports from ``scripts``, else None."""
    if isinstance(node, ast.Import):
        for alias in node.names:
            if alias.name == "scripts" or alias.name.startswith("scripts."):
                return f"import {alias.name}"
    elif isinstance(node, ast.ImportFrom):
        if node.level == 0 and node.module and (
            node.module == "scripts" or node.module.startswith("scripts.")
        ):
            names = ", ".join(alias.name for alias in node.names)
            return f"from {node.module} import {names}"
    return None


def find_unguarded_scripts_imports(source: str, filename: str = "<string>") -> list[str]:
    """Return violation strings for unguarded ``scripts`` imports in *source*."""
    tree = ast.parse(source, filename=filename)

    earliest_bootstrap: int | None = None
    for node in ast.walk(tree):
        if _is_sys_path_bootstrap(node):
            lineno = getattr(node, "lineno", None)
            if lineno is not None and (earliest_bootstrap is None or lineno < earliest_bootstrap):
                earliest_bootstrap = lineno

    violations: list[str] = []

    def _visit(node: ast.AST, in_import_guard: bool = False) -> None:
        if isinstance(node, ast.Try):
            guarded = in_import_guard or _catches_import_error(node.handlers)
            for stmt in node.body:
                _visit(stmt, guarded)
            for stmt in node.handlers + node.orelse + node.finalbody:
                _visit(stmt, in_import_guard)
            return

        desc = _scripts_import_description(node)
        if desc is not None:
            lineno = getattr(node, "lineno", 0)
            bootstrapped = earliest_bootstrap is not None and earliest_bootstrap < lineno
            if not in_import_guard and not bootstrapped:
                violations.append(f"{filename}:{lineno}: unguarded '{desc}'")
            return

        for child in ast.iter_child_nodes(node):
            _visit(child, in_import_guard)

    _visit(tree)
    return violations


def test_no_unguarded_scripts_imports_in_tests_dir() -> None:
    """Every ``*.py`` under ``tests/`` must guard or bootstrap ``scripts`` imports."""
    violations: list[str] = []
    for path in sorted(TESTS_DIR.rglob("*.py")):
        rel = path.relative_to(TESTS_DIR.parent).as_posix()
        source = path.read_text(encoding="utf-8")
        violations.extend(find_unguarded_scripts_imports(source, filename=rel))

    assert not violations, (
        "Found unguarded `scripts` imports that fail under PYTHONPATH=\"\":\n"
        + "\n".join(violations)
    )


def test_guard_flags_bare_and_allows_bootstrapped(tmp_path: Path) -> None:
    """Self-test: bare ``from scripts import foo`` fails; ``sys.path.insert`` passes."""
    bad = tmp_path / "test_bad.py"
    bad.write_text("from scripts import foo\n", encoding="utf-8")
    bad_hits = find_unguarded_scripts_imports(bad.read_text(encoding="utf-8"), filename=bad.name)
    assert len(bad_hits) == 1
    assert "from scripts import foo" in bad_hits[0]

    good = tmp_path / "test_good.py"
    good.write_text(
        "import sys\n"
        "from pathlib import Path\n"
        "sys.path.insert(0, str(Path(__file__).resolve().parent.parent))\n"
        "from scripts import foo\n",
        encoding="utf-8",
    )
    assert find_unguarded_scripts_imports(good.read_text(encoding="utf-8"), filename=good.name) == []

    try_guarded = tmp_path / "test_try.py"
    try_guarded.write_text(
        "try:\n"
        "    from scripts import foo\n"
        "except ModuleNotFoundError:\n"
        "    foo = None\n",
        encoding="utf-8",
    )
    assert find_unguarded_scripts_imports(
        try_guarded.read_text(encoding="utf-8"), filename=try_guarded.name
    ) == []
