"""AST regression guard ensuring scripts/ and hooks/ have no sys.path.insert/append mutations."""

from __future__ import annotations

import ast
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
HOOKS_DIR = REPO_ROOT / "hooks"
FORBIDDEN_METHODS = frozenset({"insert", "append"})


def find_sys_path_mutations(source: str, label: str = "<string>") -> list[str]:
    """Return formatted hits for any sys.path.insert/append calls in source."""
    tree = ast.parse(source, filename=label)
    hits: list[str] = []
    for node in ast.walk(tree):
        if not isinstance(node, ast.Call):
            continue
        func = node.func
        if (
            isinstance(func, ast.Attribute)
            and func.attr in FORBIDDEN_METHODS
            and isinstance(func.value, ast.Attribute)
            and func.value.attr == "path"
            and isinstance(func.value.value, ast.Name)
            and func.value.value.id == "sys"
        ):
            hits.append(f"{label}:{node.lineno}: sys.path.{func.attr}(...)")
    return hits


def _assert_no_sys_path_mutations_in_dir(target_dir: Path, dir_label: str) -> None:
    """Assert zero sys.path.insert/append mutations under target_dir."""
    assert target_dir.is_dir(), f"Missing {dir_label} directory: {target_dir}"
    offenders: list[str] = []
    for py_file in sorted(target_dir.rglob("*.py")):
        rel_path = py_file.relative_to(REPO_ROOT).as_posix()
        source = py_file.read_text(encoding="utf-8")
        offenders.extend(find_sys_path_mutations(source, label=rel_path))
    assert not offenders, (
        f"Forbidden sys.path mutations found in {dir_label}/:\n" + "\n".join(offenders)
    )


def test_no_sys_path_mutations_in_scripts() -> None:
    """Lock in zero sys.path.insert and sys.path.append mutations in scripts/."""
    _assert_no_sys_path_mutations_in_dir(SCRIPTS_DIR, "scripts")


def test_no_sys_path_mutations_in_hooks() -> None:
    """Lock in zero sys.path.insert and sys.path.append mutations in hooks/."""
    _assert_no_sys_path_mutations_in_dir(HOOKS_DIR, "hooks")


def test_find_sys_path_mutations_detector() -> None:
    """Verify the AST detector catches insert/append and ignores unrelated calls."""
    sample = (
        "import sys\n"
        "sys.path.insert(0, 'a')\n"
        "sys.path.append('b')\n"
        "paths = []\n"
        "paths.append('c')\n"
    )
    assert find_sys_path_mutations(sample, label="sample.py") == [
        "sample.py:2: sys.path.insert(...)",
        "sample.py:3: sys.path.append(...)",
    ]
