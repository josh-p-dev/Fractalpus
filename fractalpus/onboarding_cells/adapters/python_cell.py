"""Drop-in Python polyglot stack adapter cell."""

from __future__ import annotations

from fractalpus.onboarding_cells.adapters import (
    PolyglotStackDetection,
    RepoFileIndex,
    register_stack_adapter_cell,
)


@register_stack_adapter_cell("python", display_name="Python", priority=10)
def detect_python(index: RepoFileIndex) -> PolyglotStackDetection | None:
    """Detect Python repositories from manifests and source files."""
    pyprojects = index.find_files_named("pyproject.toml")
    setup_pys = index.find_files_named("setup.py")
    setup_cfgs = index.find_files_named("setup.cfg")
    reqs = index.find_files_named("requirements.txt")
    uv_locks = index.find_files_named("uv.lock")
    poetry_locks = index.find_files_named("poetry.lock")
    pipfiles = index.find_files_named("Pipfile")

    manifests = pyprojects + setup_pys + setup_cfgs + reqs + uv_locks + poetry_locks + pipfiles
    py_count = index.ext_count(".py")

    if not manifests and py_count == 0:
        return None

    evidence = (manifests[:5] if manifests else index.files_with_ext(".py", limit=5))
    confidence = 0.97 if pyprojects else (0.93 if manifests else 0.74)

    pyproject_text = index.read_text_safe(pyprojects[0]).lower() if pyprojects else ""
    req_text = index.read_text_safe(reqs[0]).lower() if reqs else ""
    combined_cfg = pyproject_text + "\n" + req_text

    tools: list[str] = ["python"]
    test_cmds: list[str] = []
    lint_cmds: list[str] = []
    build_cmds: list[str] = []

    if uv_locks or "tool.uv" in pyproject_text:
        tools.append("uv")
    elif poetry_locks or "tool.poetry" in pyproject_text:
        tools.append("poetry")
    else:
        tools.append("pip")

    if "pytest" in combined_cfg or index.find_files_named("pytest.ini") or index.find_files_named("conftest.py"):
        tools.append("pytest")
        test_cmds.append("pytest -q")
    else:
        tools.append("pytest")
        test_cmds.append("pytest -q")

    if "ruff" in combined_cfg or index.find_files_named("ruff.toml") or index.find_files_named(".ruff.toml"):
        tools.append("ruff")
        lint_cmds.append("ruff check .")
    else:
        tools.append("ruff")
        lint_cmds.append("ruff check .")

    if "mypy" in combined_cfg or index.find_files_named("mypy.ini"):
        tools.append("mypy")
        lint_cmds.append("mypy .")

    if pyprojects or setup_pys:
        build_cmds.append("python -m build")

    return PolyglotStackDetection(
        stack_id="python",
        display_name="Python",
        confidence=confidence,
        detected_tools=tools,
        test_commands=test_cmds,
        lint_commands=lint_cmds,
        build_commands=build_cmds,
        marker_evidence=evidence[:5],
        source="onboarding_cell:python_cell",
    )
