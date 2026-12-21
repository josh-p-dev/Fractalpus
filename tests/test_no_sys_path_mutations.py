"""AST regression guard ensuring scripts/ has no sys.path.insert/append mutations."""

from __future__ import annotations

import ast
from pathlib import Path

SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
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


def test_no_sys_path_mutations_in_scripts() -> None:
    """Lock in zero sys.path.insert and sys.path.append mutations in scripts/."""
    assert SCRIPTS_DIR.is_dir(), f"Missing scripts directory: {SCRIPTS_DIR}"
    repo_root = SCRIPTS_DIR.parent
    offenders: list[str] = []
    for py_file in sorted(SCRIPTS_DIR.rglob("*.py")):
        rel_path = py_file.relative_to(repo_root).as_posix()
        source = py_file.read_text(encoding="utf-8")
        offenders.extend(find_sys_path_mutations(source, label=rel_path))
    assert not offenders, (
        "Forbidden sys.path mutations found in scripts/:\n" + "\n".join(offenders)
    )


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
