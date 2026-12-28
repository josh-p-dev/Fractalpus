#!/usr/bin/env python3
"""Deterministic, offline living-docs generator and fail-closed drift checker.

Pure Python 3.10+ standard library, zero network calls, zero ``sys.path``
mutations, and zero bare ``scripts`` imports.

CLI usage:
    python -B scripts/sync_living_docs.py [--write | --check] [--json]
        [--repo-root PATH] [--expected-version X.Y.Z]

Exit codes:
    0  All living docs match canonical facts and truth invariants (or were synced cleanly).
    1  Drift detected, truth invariant violated, missing marker/file, or manifest error.
"""

from __future__ import annotations

import argparse
import ast
import hashlib
import importlib.util
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from typing import Any

try:
    import tomllib as _tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10 fallback
    _tomllib = None

MANIFEST_REL_PATH = "docs/LIVING_DOCS_MANIFEST.json"
REMEDIATION_COMMAND = "python -B scripts/sync_living_docs.py --write"
DEFAULT_REPO_SLUG = "josh-p-dev/Fractalpus"

DEFAULT_CLI_COUNT = 59
DEFAULT_ROLE_COUNT = 9
DEFAULT_LEVEL_COUNT = 5
DEFAULT_SKILL_COUNT = 17
DEFAULT_SCRIPT_COUNT = 56

_SEMVER_RE = re.compile(
    r"^(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)\.(?:0|[1-9]\d*)"
    r"(?:-[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_CHANGELOG_SECTION_RE = re.compile(
    r"^##\s+\[?(?P<version>\d+\.\d+\.\d+(?:-[0-9A-Za-z.-]+)?)\]?(?:\s|$)"
)
_PATH_SANITIZE_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"[A-Za-z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)[A-Za-z0-9._<>-]+", re.IGNORECASE),
    re.compile(r"(?<![A-Za-z0-9_.-])/Users/[A-Za-z0-9._<>-]+"),
    re.compile(r"(?<![A-Za-z0-9_.-])/home/[A-Za-z0-9._<>-]+"),
)
_DOC_CLI_COUNT_RES: tuple[re.Pattern[str], ...] = (
    re.compile(r"\b(\d+)\s+top-level\s+`fractalpus`\s+commands\b", re.IGNORECASE),
    re.compile(r"\bAll\s+(\d+)\s+Top-Level\s+Commands\b", re.IGNORECASE),
    re.compile(r"^##\s+(\d+)\s+Top-Level\s+CLI\s+Commands\b", re.MULTILINE),
)
_DEFAULT_TRUTH_FORBIDDEN_RE_SPECS: tuple[tuple[str, str, str], ...] = (
    (
        "no_local_jev",
        r"(?i)\blocal\s+jev\b",
        "jev-1.16.0 is a hosted API (https://api.typesafe.ai), never local.",
    ),
    (
        "no_zero_dollar_jev",
        r"(?i)\$0(?:\.00)?\s+jev\b",
        "jev-1.16.0 is a paid hosted API, never $0; only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) are $0.",
    ),
    (
        "no_in_process_jev",
        r"(?i)\bjev\b[^\n]{0,40}\bin-process\b",
        "jev-1.16.0 runs over hosted HTTPS API, not in-process.",
    ),
    (
        "no_zero_rust",
        r"(?i)\bzero[- ]rust\b",
        "Fractalpus uses a Pragmatic 3-Substrate architecture (Python orchestrator + native Blood hooks/kernel + Rust crates/fractalpus-cul/ for Win32/DXGI; experimental Mojo archived at tag archive/experimental-mojo).",
    ),
)
_SCOPED_TRUTH_FORBIDDEN_DOCS: dict[str, frozenset[str]] = {
    "no_zero_rust": frozenset(
        {
            "README.md",
            "docs/ROADMAP.md",
            "docs/CAPABILITIES-AND-ROADMAP.md",
            "docs/ARCHITECTURE.md",
        }
    ),
}
_CANONICAL_MARKER_RE = re.compile(r"^<!--\s*FRACTALPUS:AUTOGEN:(START|END)\s*-->$")
_NEGATIVE_BLOOD_FIXTURE_DIRS: frozenset[str] = frozenset(
    {"neg_compile_test", "negative_compile"}
)
_BLOOD_NON_CRATE_DIRS: frozenset[str] = frozenset({"toolchain"})
_WHEEL_URL_VERSION_RE = re.compile(
    r"releases/download/v(?P<tag_ver>\d+\.\d+\.\d+)/"
    r"fractalpus-(?P<whl_ver>\d+\.\d+\.\d+)-py3-none-any\.whl"
)
_PCP_MATRIX_CLAIM_RES: tuple[re.Pattern[str], ...] = (
    re.compile(
        r"(?i)(?:PCP|Post-Compaction\s+Prompts?|DRY\s+PCP)[^\n]{0,40}?"
        r"(?<!\d)(?P<levels>\d+)\s*[×x]\s*(?P<roles>\d+)(?!\d)"
    ),
    re.compile(
        r"(?i)(?<!\d)(?P<levels>\d+)\s*[×x]\s*(?P<roles>\d+)(?!\d)"
        r"[^\n]{0,40}?(?:DRY\s+)?(?:PCP|Post-Compaction\s+Prompts?)"
    ),
    re.compile(
        r"(?i)(?<!\d)(?P<levels>\d+)`?\s+levels?\s*[×x]\s*`?(?P<roles>\d+)`?\s+(?:core\s+)?roles?\b"
    ),
)
_PCP_HISTORICAL_PREFIX_RE = re.compile(
    r"(?i)(?:evolved\s+from|formerly|previously|upgraded\s+from)\s+`?v?\d+\.\d+\.\d+(?:'s)?\s*$"
    r"|`?v\d+\.\d+\.\d+'s\s*$"
)


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _line_number_at(text: str, offset: int) -> int:
    if offset <= 0:
        return 1
    return text.count("\n", 0, offset) + 1


def _normalize_version(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith(("v", "V")) and len(cleaned) > 1 and cleaned[1].isdigit():
        cleaned = cleaned[1:]
    return cleaned


def _parse_version_tuple(version: str) -> tuple[int, int, int]:
    core = version.split("-", 1)[0].split("+", 1)[0]
    parts = core.split(".")
    if len(parts) != 3:
        return (0, 0, 0)
    try:
        return (int(parts[0]), int(parts[1]), int(parts[2]))
    except ValueError:
        return (0, 0, 0)


def _atomic_write_lf(target: Path, content: str) -> None:
    """Atomically write UTF-8 LF text via a same-directory temporary file."""
    normalized = _normalize_newlines(content)
    encoded = normalized.encode("utf-8")
    target.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(target.parent),
        prefix=f".{target.name}.",
        suffix=".tmp",
    )
    tmp_path = Path(tmp_name)
    try:
        with os.fdopen(fd, "wb") as handle:
            handle.write(encoded)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_path, target)
    except Exception:
        try:
            tmp_path.unlink(missing_ok=True)
        except OSError:
            pass
        raise


def _sanitize_single_line(text: str, max_len: int = 220) -> str:
    cleaned = _normalize_newlines(text).replace("\n", " ")
    for pat in _PATH_SANITIZE_RES:
        cleaned = pat.sub("<local-path>", cleaned)
    cleaned = re.sub(r"\s+", " ", cleaned).strip()
    if len(cleaned) > max_len:
        cut = cleaned[: max_len - 1].rsplit(" ", 1)[0].rstrip(" ,;:-")
        if len(cut) < max_len // 2:
            cut = cleaned[: max_len - 1].rstrip()
        cleaned = cut + "…"
    return cleaned


def _parse_pyproject_version_fallback(text: str) -> str | None:
    """Stdlib Python 3.10 fallback to extract [project].version from pyproject.toml."""
    section_re = re.compile(r"^\s*\[([^\]]+)\]\s*(?:#.*)?$")
    version_re = re.compile(r'^\s*version\s*=\s*(?:"([^"]+)"|\'([^\']+)\')\s*(?:#.*)?$')
    in_project = False
    for line in text.splitlines():
        sec_match = section_re.match(line)
        if sec_match:
            in_project = sec_match.group(1).strip() == "project"
            continue
        if in_project:
            ver_match = version_re.match(line)
            if ver_match:
                return ver_match.group(1) if ver_match.group(1) is not None else ver_match.group(2)
    return None


def _read_pyproject_version(repo_root: Path) -> str:
    pyproject = repo_root / "pyproject.toml"
    if not pyproject.is_file():
        raise FileNotFoundError(f"Missing pyproject.toml under {repo_root}")
    raw = pyproject.read_bytes()
    if _tomllib is not None:
        data = _tomllib.loads(raw.decode("utf-8"))
        project = data.get("project")
        if not isinstance(project, dict):
            raise ValueError("Missing [project] table in pyproject.toml.")
        version = project.get("version")
        if not isinstance(version, str) or not version.strip():
            raise ValueError("Missing or invalid [project].version in pyproject.toml.")
        return _normalize_version(version)

    text = raw.decode("utf-8")
    version = _parse_pyproject_version_fallback(text)
    if not version or not version.strip():
        raise ValueError("Missing or invalid [project].version in pyproject.toml.")
    return _normalize_version(version)


def _extract_cli_subcommands_ast(cli_path: Path) -> list[str]:
    """Extract top-level CLI subcommand names from build_parser() using stdlib AST."""
    if not cli_path.is_file():
        return []
    try:
        source = cli_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(cli_path))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return []

    build_fn: ast.FunctionDef | None = None
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == "build_parser":
            build_fn = node
            break
    if build_fn is None:
        return []

    nodes: list[ast.AST] = []
    stack: list[ast.AST] = list(build_fn.body)
    while stack:
        cur = stack.pop()
        if isinstance(cur, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            continue
        nodes.append(cur)
        stack.extend(ast.iter_child_nodes(cur))

    parser_vars: set[str] = set()
    nested_parser_vars: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Assign):
            val = node.value
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            val = node.value
            targets = [node.target]
        else:
            continue
        if not isinstance(val, ast.Call):
            continue
        func = val.func
        is_arg_parser = (
            (isinstance(func, ast.Name) and func.id == "ArgumentParser")
            or (isinstance(func, ast.Attribute) and func.attr == "ArgumentParser")
        )
        is_add_parser = isinstance(func, ast.Attribute) and func.attr == "add_parser"
        for target in targets:
            if isinstance(target, ast.Name):
                if is_arg_parser:
                    parser_vars.add(target.id)
                elif is_add_parser:
                    nested_parser_vars.add(target.id)

    subparsers_vars: set[str] = set()
    for node in nodes:
        if isinstance(node, ast.Assign):
            val = node.value
            targets = node.targets
        elif isinstance(node, ast.AnnAssign) and node.value is not None:
            val = node.value
            targets = [node.target]
        else:
            continue
        if (
            isinstance(val, ast.Call)
            and isinstance(val.func, ast.Attribute)
            and val.func.attr == "add_subparsers"
            and isinstance(val.func.value, ast.Name)
        ):
            caller_name = val.func.value.id
            if parser_vars:
                if caller_name not in parser_vars:
                    continue
            elif caller_name in nested_parser_vars:
                continue
            for target in targets:
                if isinstance(target, ast.Name):
                    subparsers_vars.add(target.id)

    commands: set[str] = set()
    for node in nodes:
        if (
            isinstance(node, ast.Call)
            and isinstance(node.func, ast.Attribute)
            and node.func.attr == "add_parser"
            and isinstance(node.func.value, ast.Name)
            and node.func.value.id in subparsers_vars
            and node.args
        ):
            first_arg = node.args[0]
            if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                cmd = first_arg.value
                if cmd and not cmd.startswith("_"):
                    commands.add(cmd)
    return sorted(commands)


def _extract_command_cell_subcommands_ast(commands_dir: Path) -> list[str]:
    """Extract top-level CLI subcommand names from ``fractalpus/commands/*.py`` cells via AST."""
    if not commands_dir.is_dir():
        return []
    commands: set[str] = set()
    for cell_path in sorted(commands_dir.glob("*.py")):
        if cell_path.name.startswith("_"):
            continue
        try:
            source = cell_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(cell_path))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue
        for node in ast.walk(tree):
            if not isinstance(node, ast.Call):
                continue
            func = node.func
            func_name = (
                func.id
                if isinstance(func, ast.Name)
                else (func.attr if isinstance(func, ast.Attribute) else None)
            )
            if func_name != "CommandSpec":
                continue
            cmd: str | None = None
            if node.args:
                first_arg = node.args[0]
                if isinstance(first_arg, ast.Constant) and isinstance(first_arg.value, str):
                    cmd = first_arg.value
            for kw in node.keywords:
                if kw.arg == "name" and isinstance(kw.value, ast.Constant) and isinstance(kw.value.value, str):
                    cmd = kw.value.value
            if cmd and not cmd.startswith("_"):
                commands.add(cmd)
    return sorted(commands)


def _extract_cli_cell_register_parser_subcommands_ast(cells_dir: Path) -> list[str]:
    """Extract top-level CLI subcommand names from ``cli_cells/*.py`` ``register_parser`` via AST.

    Handles direct ``subparsers.add_parser("cmd", ...)`` calls as well as
    ``for`` loops over inline or locally/module-bound tuple/list literals.
    """
    if not cells_dir.is_dir():
        return []

    def _collect_sequence_bindings(stmts: list[ast.stmt]) -> dict[str, ast.Tuple | ast.List]:
        bindings: dict[str, ast.Tuple | ast.List] = {}
        for stmt in stmts:
            for node in ast.walk(stmt):
                if isinstance(node, ast.Assign) and isinstance(node.value, (ast.Tuple, ast.List)):
                    for target in node.targets:
                        if isinstance(target, ast.Name):
                            bindings[target.id] = node.value
                elif (
                    isinstance(node, ast.AnnAssign)
                    and isinstance(node.target, ast.Name)
                    and isinstance(node.value, (ast.Tuple, ast.List))
                ):
                    bindings[node.target.id] = node.value
        return bindings

    commands: set[str] = set()
    for cell_path in sorted(cells_dir.glob("*.py")):
        if cell_path.name.startswith("_"):
            continue
        try:
            source = cell_path.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(cell_path))
        except (OSError, UnicodeDecodeError, SyntaxError):
            continue

        module_seqs = _collect_sequence_bindings(tree.body)
        for top_node in tree.body:
            if not (isinstance(top_node, ast.FunctionDef) and top_node.name == "register_parser"):
                continue
            if not top_node.args.args:
                continue
            sub_param = top_node.args.args[0].arg
            seqs = dict(module_seqs)
            seqs.update(_collect_sequence_bindings(top_node.body))

            for node in ast.walk(top_node):
                if (
                    isinstance(node, ast.Call)
                    and isinstance(node.func, ast.Attribute)
                    and node.func.attr == "add_parser"
                    and isinstance(node.func.value, ast.Name)
                    and node.func.value.id == sub_param
                    and node.args
                    and isinstance(node.args[0], ast.Constant)
                    and isinstance(node.args[0].value, str)
                ):
                    cmd = node.args[0].value
                    if cmd and not cmd.startswith("_"):
                        commands.add(cmd)
                    continue

                if not isinstance(node, ast.For):
                    continue
                if isinstance(node.iter, (ast.Tuple, ast.List)):
                    iter_seq: ast.Tuple | ast.List | None = node.iter
                elif isinstance(node.iter, ast.Name):
                    iter_seq = seqs.get(node.iter.id)
                else:
                    iter_seq = None
                if iter_seq is None:
                    continue

                loop_cmd_vars: set[str] = set()
                for body_stmt in node.body:
                    for sub_node in ast.walk(body_stmt):
                        if (
                            isinstance(sub_node, ast.Call)
                            and isinstance(sub_node.func, ast.Attribute)
                            and sub_node.func.attr == "add_parser"
                            and isinstance(sub_node.func.value, ast.Name)
                            and sub_node.func.value.id == sub_param
                            and sub_node.args
                            and isinstance(sub_node.args[0], ast.Name)
                        ):
                            loop_cmd_vars.add(sub_node.args[0].id)
                if not loop_cmd_vars:
                    continue

                for var_name in loop_cmd_vars:
                    if isinstance(node.target, ast.Name) and node.target.id == var_name:
                        for elt in iter_seq.elts:
                            if isinstance(elt, ast.Constant) and isinstance(elt.value, str):
                                cmd = elt.value
                                if cmd and not cmd.startswith("_"):
                                    commands.add(cmd)
                    elif isinstance(node.target, (ast.Tuple, ast.List)):
                        for idx, tgt_elt in enumerate(node.target.elts):
                            if isinstance(tgt_elt, ast.Name) and tgt_elt.id == var_name:
                                for elt in iter_seq.elts:
                                    if (
                                        isinstance(elt, (ast.Tuple, ast.List))
                                        and idx < len(elt.elts)
                                        and isinstance(elt.elts[idx], ast.Constant)
                                        and isinstance(elt.elts[idx].value, str)
                                    ):
                                        cmd = elt.elts[idx].value
                                        if cmd and not cmd.startswith("_"):
                                            commands.add(cmd)
    return sorted(commands)


def discover_top_level_cli_commands(repo_root: Path) -> list[str]:
    """Discover sorted unique non-alias top-level CLI commands via stdlib AST."""
    root = Path(repo_root).resolve()
    commands_dir = root / "fractalpus" / "commands"
    return sorted(
        set(_extract_cli_subcommands_ast(root / "scripts" / "fractalpus_cli.py"))
        | set(_extract_cli_subcommands_ast(root / "fractalpus" / "cli.py"))
        | set(_extract_command_cell_subcommands_ast(commands_dir))
        | set(_extract_cli_cell_register_parser_subcommands_ast(commands_dir / "cli_cells"))
    )


def _extract_primary_cli_domains_ast(router_path: Path) -> list[str]:
    """Extract primary CLI domains from ``domain_router.py`` via stdlib AST."""
    if not router_path.is_file():
        return []
    try:
        source = router_path.read_text(encoding="utf-8")
        tree = ast.parse(source, filename=str(router_path))
    except (OSError, UnicodeDecodeError, SyntaxError):
        return []

    def _strings_from_node(node: ast.AST) -> list[str]:
        if isinstance(node, (ast.Tuple, ast.List, ast.Set)):
            vals = [
                elt.value.strip()
                for elt in node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value.strip()
            ]
            return vals
        if isinstance(node, ast.Dict):
            vals = [
                k.value.strip()
                for k in node.keys
                if isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value.strip()
            ]
            return vals
        return []

    bindings: dict[str, list[str]] = {}
    for stmt in tree.body:
        if isinstance(stmt, ast.Assign):
            vals = _strings_from_node(stmt.value)
            if vals:
                for tgt in stmt.targets:
                    if isinstance(tgt, ast.Name):
                        bindings[tgt.id] = vals
        elif isinstance(stmt, ast.AnnAssign) and stmt.value is not None and isinstance(stmt.target, ast.Name):
            vals = _strings_from_node(stmt.value)
            if vals:
                bindings[stmt.target.id] = vals

    for stmt in tree.body:
        if isinstance(stmt, ast.FunctionDef) and stmt.name == "get_primary_cli_domains":
            for sub in ast.walk(stmt):
                if isinstance(sub, ast.Return) and sub.value is not None:
                    direct = _strings_from_node(sub.value)
                    if direct:
                        return sorted(set(direct))
                    if isinstance(sub.value, ast.Name) and sub.value.id in bindings:
                        return sorted(set(bindings[sub.value.id]))
                    if (
                        isinstance(sub.value, ast.Call)
                        and sub.value.args
                        and isinstance(sub.value.args[0], ast.Name)
                        and sub.value.args[0].id in bindings
                    ):
                        return sorted(set(bindings[sub.value.args[0].id]))

    for key in ("PRIMARY_CLI_DOMAINS", "CLI_DOMAINS"):
        if key in bindings:
            return sorted(set(bindings[key]))
    return []


def discover_primary_cli_domains(repo_root: Path) -> list[str]:
    """Discover E3 primary CLI domains from ``fractalpus/commands/domain_router.py``.

    Safely inspects ``get_primary_cli_domains()`` via importlib/AST when present,
    falling back cleanly to ``discover_top_level_cli_commands(repo_root)`` when absent.
    """
    root = Path(repo_root).resolve()
    router_path = root / "fractalpus" / "commands" / "domain_router.py"
    if router_path.is_file():
        resolved = router_path.resolve()
        digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
        mod_key = f"_fractalpus_sync_domain_router_{digest}"
        try:
            mod = _load_module_from_file(mod_key, resolved)
            fn = getattr(mod, "get_primary_cli_domains", None)
            if callable(fn):
                raw = fn()
                if isinstance(raw, dict):
                    domains = sorted(
                        {
                            str(k).strip()
                            for k in raw.keys()
                            if isinstance(k, str) and k.strip()
                        }
                    )
                    if domains:
                        return domains
                elif isinstance(raw, (list, tuple, set)):
                    domains = sorted(
                        {
                            str(item).strip()
                            for item in raw
                            if isinstance(item, str) and item.strip()
                        }
                    )
                    if domains:
                        return domains
        except Exception:
            pass
        ast_domains = _extract_primary_cli_domains_ast(router_path)
        if ast_domains:
            return ast_domains
    return discover_top_level_cli_commands(root)


def _detect_cli_count_from_docs(repo_root: Path) -> int | None:
    for rel in ("docs/AGENT-SETUP.md", "llms.txt"):
        doc_path = repo_root / rel
        if not doc_path.is_file():
            continue
        try:
            text = _normalize_newlines(doc_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError):
            continue
        for pat in _DOC_CLI_COUNT_RES:
            match = pat.search(text)
            if match:
                try:
                    value = int(match.group(1))
                except ValueError:
                    continue
                if value > 0:
                    return value
    return None


def _collect_core_roles(repo_root: Path) -> tuple[list[str], int]:
    roles_dir = repo_root / "pcp" / "roles"
    if not roles_dir.is_dir():
        return [], DEFAULT_ROLE_COUNT

    excluded_overlays: set[str] = set()
    registry_path = roles_dir / "registry.json"
    if registry_path.is_file():
        try:
            registry_data = json.loads(registry_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            registry_data = None
        if isinstance(registry_data, dict):
            raw_overlays = registry_data.get("emergent_overlays")
            if isinstance(raw_overlays, list):
                for entry in raw_overlays:
                    if isinstance(entry, dict):
                        oid = entry.get("overlay_id")
                        if isinstance(oid, str) and oid.strip():
                            excluded_overlays.add(oid.strip())
                    elif isinstance(entry, str) and entry.strip():
                        excluded_overlays.add(entry.strip())

    roles = sorted(
        path.stem
        for path in roles_dir.glob("*.md")
        if path.is_file() and path.stem not in excluded_overlays
    )
    if not roles:
        return [], DEFAULT_ROLE_COUNT
    return roles, len(roles)


def _collect_levels(repo_root: Path) -> tuple[list[str], int]:
    levels_dir = repo_root / "pcp" / "levels"
    if not levels_dir.is_dir():
        return [], DEFAULT_LEVEL_COUNT
    levels = sorted(path.stem for path in levels_dir.glob("*.md") if path.is_file())
    if not levels:
        return [], DEFAULT_LEVEL_COUNT
    return levels, len(levels)


def _collect_skills(repo_root: Path) -> tuple[list[str], int]:
    skills_dir = repo_root / "skills"
    if not skills_dir.is_dir():
        return [], DEFAULT_SKILL_COUNT
    skills = sorted(
        entry.name
        for entry in skills_dir.iterdir()
        if entry.is_dir() and (entry / "SKILL.md").is_file()
    )
    if not skills:
        return [], DEFAULT_SKILL_COUNT
    return skills, len(skills)


def _collect_script_count(repo_root: Path) -> int:
    scripts_dir = repo_root / "scripts"
    if not scripts_dir.is_dir():
        return DEFAULT_SCRIPT_COUNT
    count = sum(
        1
        for path in scripts_dir.glob("*.py")
        if path.is_file() and path.name != "__init__.py"
    )
    return count if count > 0 else DEFAULT_SCRIPT_COUNT


def _collect_fractalpus_py_modules_count(repo_root: Path) -> int:
    pkg_dir = repo_root / "fractalpus"
    if not pkg_dir.is_dir():
        return 0
    return sum(
        1
        for path in pkg_dir.rglob("*.py")
        if path.is_file() and "__pycache__" not in path.parts
    )


def discover_blood_crates(repo_root: Path) -> list[str]:
    """Discover sorted top-level native Blood crate names from ``fractalpus-native/*/package.blood``.

    Counts strictly direct top-level directories containing ``package.blood``,
    excluding ``toolchain/``, dotfiles, and negative-compile fixture directories.
    Nested subcrate containers (e.g. ``board_ship/{browser_mcp,disjoint,lease}``)
    are excluded so all living docs agree on the single top-level crate count.
    """
    native_dir = Path(repo_root).resolve() / "fractalpus-native"
    if not native_dir.is_dir():
        return []
    crates: list[str] = []
    for entry in sorted(native_dir.iterdir()):
        if not entry.is_dir():
            continue
        name = entry.name
        if (
            name.startswith(".")
            or name in _BLOOD_NON_CRATE_DIRS
            or name in _NEGATIVE_BLOOD_FIXTURE_DIRS
        ):
            continue
        if (entry / "package.blood").is_file():
            crates.append(name)
    return crates


def _collect_blood_crates(repo_root: Path) -> tuple[list[str], int]:
    crates = discover_blood_crates(repo_root)
    return crates, len(crates)


def _read_config_defaults(repo_root: Path) -> dict[str, Any]:
    """Read live config defaults from fractalpus.config.json (offline, stdlib-only)."""
    defaults: dict[str, Any] = {
        "gear_default": "cruise",
        "gear_auto_transmission": True,
        "pcp_rotation_compactions": 1,
        "shift_l0_yellow_turns": 150,
        "shift_l0_red_turns": 175,
        "shift_sub_l0_yellow_turns": 150,
        "shift_sub_l0_red_turns": 175,
        "sniper_max_files": 20,
        "models": {
            "l0": "gemini-4-neon-xhigh",
            "l1": "gemini-helium-high",
            "l2": "gemini-helium-medium",
            "l3": "gemini-helium-medium",
            "l3_subagent": "gemini-helium-low",
            "worker": "gemini-helium-low",
            "subagent": "gemini-helium-low",
            "peer_sniper": "gpt-6.3-astra",
            "peer_sniper_enabled": False,
            "role_overrides": {},
        },
        "banned_models_universal": [
            "flash_lite",
            "flash-lite",
            "claude",
            "anthropic",
            "opus",
            "sonnet",
            "haiku",
            "hydrogen",
        ],
        "gears": {},
        "topology": {
            "max_parallel_l1": None,
            "max_parallel_l2_per_l1": None,
            "max_workers_per_l2": None,
            "max_parallel_l3_per_l2": None,
            "max_subagents_per_l3": None,
            "l2_enforce_mode": "strict",
            "l2_direct_edit_soft_limit": 0,
            "sniper_max_files": 20,
        },
        "shift_budgets": {
            "yellow_steps": 900,
            "red_steps": 1050,
            "yellow_turns": 150,
            "red_turns": 175,
            "yellow_transcript_mb": 1.5,
            "red_transcript_mb": 2.5,
            "pcp_rotation_compactions": 1,
            "by_level": {
                "L0": {"yellow_turns": 150, "red_turns": 175, "yellow_steps": 900, "red_steps": 1050},
                "L1": {"yellow_turns": 150, "red_turns": 175, "yellow_steps": 900, "red_steps": 1050},
                "L2": {"yellow_turns": 150, "red_turns": 175, "yellow_steps": 900, "red_steps": 1050},
                "L3": {"yellow_turns": 150, "red_turns": 175, "yellow_steps": 900, "red_steps": 1050},
            },
        },
    }
    cfg_path = repo_root / "fractalpus.config.json"
    if not cfg_path.is_file():
        return defaults
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return defaults
    if not isinstance(data, dict):
        return defaults

    # Models & banned_models
    models_cfg = data.get("models")
    if isinstance(models_cfg, dict):
        m_out = dict(defaults["models"])
        for key in ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper"):
            val = models_cfg.get(key)
            if isinstance(val, str) and val.strip():
                m_out[key] = val.strip()
        if isinstance(models_cfg.get("peer_sniper_enabled"), bool):
            m_out["peer_sniper_enabled"] = models_cfg["peer_sniper_enabled"]
        if isinstance(models_cfg.get("role_overrides"), dict):
            m_out["role_overrides"] = dict(models_cfg["role_overrides"])
        defaults["models"] = m_out

    banned_cfg = data.get("banned_models")
    if isinstance(banned_cfg, dict):
        univ = banned_cfg.get("universal_substrings")
        if isinstance(univ, list):
            defaults["banned_models_universal"] = [
                str(x).strip() for x in univ if isinstance(x, str) and x.strip()
            ]

    # Auto-transmission gear_state & gears
    gear_state = data.get("gear_state")
    if isinstance(gear_state, dict):
        raw_gear = gear_state.get("default")
        if isinstance(raw_gear, str) and raw_gear.strip():
            defaults["gear_default"] = raw_gear.strip()
        raw_auto = gear_state.get("auto_transmission")
        if isinstance(raw_auto, bool):
            defaults["gear_auto_transmission"] = raw_auto

    gears_cfg = data.get("gears")
    if isinstance(gears_cfg, dict):
        parsed_gears: dict[str, dict[str, Any]] = {}
        for gear_name in ("eco", "cruise", "high", "overdrive"):
            g_entry = gears_cfg.get(gear_name)
            if not isinstance(g_entry, dict):
                continue
            parsed_gears[gear_name] = {
                "models": dict(g_entry.get("models")) if isinstance(g_entry.get("models"), dict) else {},
                "fanout_cap": g_entry.get("fanout_cap"),
                "max_escalation_pct": g_entry.get("max_escalation_pct"),
                "rationale": str(g_entry.get("rationale") or "").strip(),
            }
        defaults["gears"] = parsed_gears

    # Topology & sniper_max_files
    topo_cfg = data.get("topology")
    adapt_cfg = data.get("adaptive_topology")
    topo_out = dict(defaults["topology"])
    sniper_val: int | None = None
    if isinstance(topo_cfg, dict):
        for key in (
            "max_parallel_l1",
            "max_parallel_l2_per_l1",
            "max_workers_per_l2",
            "max_parallel_l3_per_l2",
            "max_subagents_per_l3",
            "l2_enforce_mode",
            "l2_direct_edit_soft_limit",
        ):
            if key in topo_cfg:
                topo_out[key] = topo_cfg[key]
        raw_sniper = topo_cfg.get("sniper_max_files")
        if isinstance(raw_sniper, int) and not isinstance(raw_sniper, bool) and raw_sniper > 0:
            sniper_val = raw_sniper
    if sniper_val is None and isinstance(adapt_cfg, dict):
        raw_sniper = adapt_cfg.get("sniper_max_files")
        if isinstance(raw_sniper, int) and not isinstance(raw_sniper, bool) and raw_sniper > 0:
            sniper_val = raw_sniper
    if sniper_val is not None:
        defaults["sniper_max_files"] = sniper_val
        topo_out["sniper_max_files"] = sniper_val
    defaults["topology"] = topo_out

    # Shift budgets
    shift_budgets = data.get("shift_budgets")
    if isinstance(shift_budgets, dict):
        sb_out = dict(defaults["shift_budgets"])
        for int_key in ("yellow_steps", "red_steps", "yellow_turns", "red_turns", "pcp_rotation_compactions"):
            val = shift_budgets.get(int_key)
            if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                sb_out[int_key] = val
        for num_key in ("yellow_transcript_mb", "red_transcript_mb"):
            val = shift_budgets.get(num_key)
            if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                sb_out[num_key] = float(val)
        raw_comp = shift_budgets.get("pcp_rotation_compactions")
        if isinstance(raw_comp, int) and not isinstance(raw_comp, bool) and raw_comp >= 0:
            defaults["pcp_rotation_compactions"] = raw_comp
        base_yellow = shift_budgets.get("yellow_turns")
        base_red = shift_budgets.get("red_turns")
        if isinstance(base_yellow, int) and not isinstance(base_yellow, bool) and base_yellow > 0:
            defaults["shift_sub_l0_yellow_turns"] = base_yellow
        if isinstance(base_red, int) and not isinstance(base_red, bool) and base_red > 0:
            defaults["shift_sub_l0_red_turns"] = base_red
        by_level = shift_budgets.get("by_level")
        if isinstance(by_level, dict):
            sb_out["by_level"] = {
                str(k): dict(v) for k, v in by_level.items() if isinstance(v, dict)
            }
            l0_cfg = by_level.get("L0")
            if isinstance(l0_cfg, dict):
                ly = l0_cfg.get("yellow_turns")
                lr = l0_cfg.get("red_turns")
                if isinstance(ly, int) and not isinstance(ly, bool) and ly > 0:
                    defaults["shift_l0_yellow_turns"] = ly
                if isinstance(lr, int) and not isinstance(lr, bool) and lr > 0:
                    defaults["shift_l0_red_turns"] = lr
            for sub_key in ("L1", "L2", "L3"):
                sub_cfg = by_level.get(sub_key)
                if isinstance(sub_cfg, dict):
                    sy = sub_cfg.get("yellow_turns")
                    sr = sub_cfg.get("red_turns")
                    if isinstance(sy, int) and not isinstance(sy, bool) and sy > 0:
                        defaults["shift_sub_l0_yellow_turns"] = sy
                    if isinstance(sr, int) and not isinstance(sr, bool) and sr > 0:
                        defaults["shift_sub_l0_red_turns"] = sr
                    break
        defaults["shift_budgets"] = sb_out
    return defaults


def _read_repo_slug(repo_root: Path) -> str:
    for rel in (".ops/fractalpus.json", "fractalpus.config.json"):
        cfg_path = repo_root / rel
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            gh_cfg = data.get("github")
            if isinstance(gh_cfg, dict):
                repo = gh_cfg.get("repo")
                if isinstance(repo, str) and repo.strip():
                    return repo.strip()
    return DEFAULT_REPO_SLUG


def _parse_changelog_highlights(
    repo_root: Path,
    version: str,
    *,
    max_bullets: int = 6,
) -> tuple[str | None, list[str]]:
    changelog_path = repo_root / "CHANGELOG.md"
    if not changelog_path.is_file():
        return None, []
    try:
        text = _normalize_newlines(changelog_path.read_text(encoding="utf-8"))
    except (OSError, UnicodeDecodeError):
        return None, []

    sections: list[tuple[str, list[str]]] = []
    current_version: str | None = None
    current_lines: list[str] = []
    for line in text.splitlines():
        if line.startswith("## "):
            if current_version is not None:
                sections.append((current_version, current_lines))
            if "unreleased" in line.lower():
                current_version = None
                current_lines = []
                continue
            match = _CHANGELOG_SECTION_RE.match(line)
            if match:
                current_version = _normalize_version(match.group("version"))
                current_lines = []
            else:
                current_version = None
                current_lines = []
        elif current_version is not None:
            current_lines.append(line)
    if current_version is not None:
        sections.append((current_version, current_lines))

    if not sections:
        return None, []

    chosen_ver: str | None = None
    chosen_lines: list[str] = []
    for sec_ver, sec_lines in sections:
        if sec_ver == version:
            chosen_ver = sec_ver
            chosen_lines = sec_lines
            break
    if chosen_ver is None:
        chosen_ver, chosen_lines = sections[0]

    highlights: list[str] = []
    for line in chosen_lines:
        if not line.startswith("- "):
            continue
        bullet = line[2:].strip()
        if not bullet:
            continue
        sanitized = _sanitize_single_line(bullet, max_len=210)
        if sanitized:
            highlights.append(sanitized)
        if len(highlights) >= max_bullets:
            break
    return chosen_ver, highlights


def _load_module_from_file(module_name: str, file_path: Path) -> Any:
    """Safely load a Python module from file without mutating ``sys.path``."""
    existing = sys.modules.get(module_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(module_name, str(file_path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to create module spec for {file_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


def _load_matching_sys_module(module_name: str, target_file: Path) -> Any | None:
    """Return an already-imported module only if its ``__file__`` matches ``target_file``."""
    existing = sys.modules.get(module_name)
    if existing is None:
        return None
    mod_file = getattr(existing, "__file__", None)
    if not mod_file:
        return None
    try:
        if Path(mod_file).resolve() == target_file.resolve():
            return existing
    except OSError:
        return None
    return None


def _load_fractalpus_submodule(repo_root: Path, attr: str) -> Any | None:
    """Load ``fractalpus.<attr>`` strictly from ``repo_root`` (or script's repo root).

    Never accepts a stale editable-install module from a different checkout.
    """
    script_repo_root = Path(__file__).resolve().parent.parent
    for base in (repo_root, script_repo_root):
        candidate = base / "fractalpus" / f"{attr}.py"
        if not candidate.is_file():
            continue
        resolved = candidate.resolve()
        matched = _load_matching_sys_module(f"fractalpus.{attr}", resolved)
        if matched is not None:
            return matched
        digest = hashlib.sha256(str(resolved).encode("utf-8")).hexdigest()[:16]
        key = f"_fractalpus_sync_{attr}_{digest}"
        try:
            return _load_module_from_file(key, resolved)
        except Exception:
            return None
    return None


def _collect_capability_index(repo_root: Path) -> dict[str, int]:
    """Extract deterministic, sanitized summary counts from capability_discovery."""
    result = {
        "smartscripts_count": 0,
        "enabled_capabilities_count": 0,
    }
    mod = _load_fractalpus_submodule(repo_root, "capability_discovery")
    if mod is None:
        return result
    fn = getattr(mod, "build_action_time_capability_index", None)
    if not callable(fn):
        return result
    try:
        index = fn(repo_root)
    except Exception:
        return result
    if not isinstance(index, dict):
        return result

    smartscripts = index.get("smartscripts")
    if isinstance(smartscripts, list):
        result["smartscripts_count"] = len(smartscripts)
    capabilities = index.get("capabilities")
    if isinstance(capabilities, dict):
        result["enabled_capabilities_count"] = sum(1 for val in capabilities.values() if bool(val))
    return result


def _collect_organ_wiring_summary(repo_root: Path) -> dict[str, Any]:
    """Safely introspect registered organs & capabilities module offline (zero subprocesses)."""
    organ_ids: set[str] = set()
    root = Path(repo_root).resolve()

    # 1. Fast, deterministic stdlib AST scan of fractalpus/organ_probes/*.py
    probes_dir = root / "fractalpus" / "organ_probes"
    if probes_dir.is_dir():
        for probe_file in sorted(probes_dir.glob("*.py")):
            if probe_file.name.startswith("_"):
                continue
            try:
                tree = ast.parse(probe_file.read_text(encoding="utf-8"), filename=str(probe_file))
            except (OSError, UnicodeDecodeError, SyntaxError):
                continue
            for node in ast.walk(tree):
                if not isinstance(node, ast.Call):
                    continue
                func = node.func
                fname = (
                    func.id
                    if isinstance(func, ast.Name)
                    else (func.attr if isinstance(func, ast.Attribute) else None)
                )
                if fname != "register_organ_probe":
                    continue
                for kw in node.keywords:
                    if (
                        kw.arg == "id"
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                        and kw.value.value.strip()
                    ):
                        organ_ids.add(kw.value.value.strip())

    # 2. Fallback: inspect matching loaded organ_activation_audit module if present
    audit_path = root / "fractalpus" / "organ_activation_audit.py"
    if not organ_ids and audit_path.is_file():
        matched = _load_matching_sys_module("fractalpus.organ_activation_audit", audit_path)
        if matched is not None:
            reg = getattr(matched, "ORGANS_REGISTRY", None)
            if not reg:
                get_reg = getattr(matched, "get_organs_registry", None)
                if callable(get_reg):
                    try:
                        reg = get_reg()
                    except Exception:
                        reg = None
            if isinstance(reg, (list, tuple)):
                for item in reg:
                    if isinstance(item, dict) and isinstance(item.get("id"), str):
                        organ_ids.add(item["id"].strip())

    capabilities_mod_present = (root / "fractalpus" / "capabilities.py").is_file()
    sorted_ids = sorted(organ_ids)
    return {
        "registered_organs_count": len(sorted_ids),
        "organ_ids": sorted_ids,
        "capabilities_module_present": capabilities_mod_present,
    }


def _fallback_roadmap_block(version: str, repo: str, facts: dict[str, Any]) -> str:
    """Authoritative deterministic zero-network roadmap block."""
    ver = _normalize_version(version)
    ver_tuple = _parse_version_tuple(ver)
    cli_count = int(facts.get("cli_count", DEFAULT_CLI_COUNT))
    role_count = int(facts.get("role_count", DEFAULT_ROLE_COUNT))
    skill_count = int(facts.get("skill_count", DEFAULT_SKILL_COUNT))
    blood_crate_count = int(facts.get("blood_crate_count", 0))
    sniper_max_files = int(facts.get("sniper_max_files", 20))

    def _state_for(target: tuple[int, int, int], *, in_progress_when_future: bool = False) -> str:
        if target == ver_tuple:
            return "**Shipped (Current)**"
        if target < ver_tuple:
            return "Shipped"
        return "In Progress" if in_progress_when_future else "Planned"

    def _v39x_state() -> str:
        if (3, 9, 5) <= ver_tuple <= (3, 9, 8):
            return f"**Shipped (Current: v{ver})**"
        if ver_tuple > (3, 9, 8):
            return "Shipped"
        return "Planned"

    def _v400_state() -> str:
        if ver_tuple == (4, 0, 0):
            return "**Shipped (Current)**"
        if ver_tuple > (4, 0, 0):
            return "Shipped"
        if ver_tuple >= (3, 9, 0):
            return "**Active Release**"
        return "Planned"

    def _v500_state() -> str:
        if ver_tuple == (5, 0, 0):
            return "**Shipped (Current)**"
        if ver_tuple > (5, 0, 0):
            return "Shipped"
        if ver_tuple >= (3, 9, 5):
            return "In Flight"
        return "Planned"

    models = facts.get("models") or {}
    m_l0 = models.get("l0", "gemini-4-neon-xhigh")
    m_l1 = models.get("l1", "gemini-helium-high")
    m_l2 = models.get("l2", "gemini-helium-medium")
    m_l3 = models.get("l3", "gemini-helium-medium")
    m_worker = models.get("worker", "gemini-helium-low")

    rows = [
        (
            "**`v3.4.0`**",
            "Project Ghost Hands (MAX CUL v4)",
            _state_for((3, 4, 0)),
            "3-tier Windows HDESK + Watchable Virtual Desktops + Dual-Mode Real Chrome/Edge Swarm Bridge + Hard Privacy Rail, Hosted `jev-1.16.0` Auto-Transmission Default-ON, Runtime Organ-Activation Audit, `/exorcise`, Anti-TDD-Slop 1-Shard CI.",
        ),
        (
            "**`v3.5.0`**",
            "2027 Swarm-Native Cellular Architecture",
            _state_for((3, 5, 0)),
            "`fractalpus architect`, Rev 37/38 Autonomic Anti-Fossilization & Layer-4 Sleep Autophagy, SmartScripts v2 Hybrid DAG, Multi-App Ghost Hands Choreographer + 3-Axis Frontier Eval Arena.",
        ),
        (
            "**`v3.6.0`**",
            "Self-Dogfooded Cellular Monolith Surgery",
            _state_for((3, 6, 0)),
            "Cellular Monolith Surgery (`specialization_selector.py`, `fractalpus_cli.py`, `org_bus.py`), Procedural Cerebellum Auto-Compiler, Live Emergent Cracked Squads + Hosted Jev Scorer, `fractalpus architect` CLI + `init` Amdahl Scan.",
        ),
        (
            "**`v3.7.0`**",
            "Box A+Z Frontier Singularity",
            _state_for((3, 7, 0), in_progress_when_future=True),
            "`research_swarm` Main-Content Extractor & Bi-Temporal Prior-Art Pyramid, Non-Ceiling Self-Evolving Pareto Archive Loop (GEPA + Darwin Gödel Machine + AlphaEvolve), Ghost Hands 3-Tier Visual Grounding Cascade, Wave 11 Monolith Surgery.",
        ),
        (
            "**`v3.8.2`**",
            "Config-Driven Model Routing & Adaptive Sniper Baseline",
            _state_for((3, 8, 2)),
            f"Config-driven model defaults (`l0`: `{m_l0}`, `l1`: `{m_l1}`, `l2`: `{m_l2}`, `l3`: `{m_l3}`, `worker`: `{m_worker}`), `#unlimited` parallelism with `sniper_max_files: {sniper_max_files}`, and strict L0–L2 research-subagent topology enforcement.",
        ),
        (
            "**`v3.9.0`**",
            "The Awakened & Exorcised Organism",
            _state_for((3, 9, 0), in_progress_when_future=True),
            "Full repository exorcism & truth-sync, E3 CLI domain consolidation, Living-Docs v2 config/slash-command SSOT generation, fail-closed doc drift guards, and Honesty Ladder `LIVE_VERIFIED` organ-wiring receipts.",
        ),
        (
            "**`v3.9.5–v3.9.8`**",
            "Anti-Brick Shield, Native Blood Crates & Living MCP",
            _v39x_state(),
            f"3-Layer Anti-Brick Shield (`python -I -S -B` hook isolation canary, atomic A/B plugin staging + watchdog), `{blood_crate_count}`-crate `fractalpus-native/` Blood core (`v0.0.23`), Living MCP Server (`roots/list`), Day-0 Awakening, C5 Arrival Tablets, thread-safe discovery, and global `sys.modules` wipe ban.",
        ),
    ]
    known_versions = {(3, 4, 0), (3, 5, 0), (3, 6, 0), (3, 7, 0), (3, 8, 2), (3, 9, 0), (4, 0, 0), (5, 0, 0)}
    needs_current_row = (
        ver_tuple not in known_versions
        and not ((3, 9, 5) <= ver_tuple <= (3, 9, 8))
        and ver_tuple > (3, 4, 0)
    )
    current_row = (
        f"**`v{ver}`**",
        "Current Release Baseline",
        "**Shipped (Current)**",
        f"Active `v{ver}` baseline (`{cli_count}` CLI commands, `{role_count}` PCP roles, `{skill_count}` skills, `{blood_crate_count}` native Blood crates).",
    )
    if needs_current_row and ver_tuple < (4, 0, 0):
        rows.append(current_row)
    rows.append(
        (
            "**`v4.0.0`**",
            '"FOOM" (Full Octopus Online Moment)',
            _v400_state(),
            f"Unified `{blood_crate_count}`-crate 3-OS `fractalpus-native` static binary with SHA-256 verification and fail-closed Python fallback, Living MCP workspace targeting, Axis-C Clean Consumer Crucible, silent `CREATE_NO_WINDOW` Windows subprocesses, and Real-RSI closed-loop evaluator cure.",
        )
    )
    if needs_current_row and (4, 0, 0) < ver_tuple < (5, 0, 0):
        rows.append(current_row)
    rows.append(
        (
            "**`v5.0.0`**",
            '"Sovereign Yin-Yang Native-First"',
            _v500_state(),
            "Pragmatic 3-Substrate architecture (Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-cul/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`). Per `docs/FOOM_RECEIPT.md`: `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED** (12-cluster live holdout **FALSIFIED**, `e < 20`).",
        )
    )
    if needs_current_row and ver_tuple > (5, 0, 0):
        rows.append(current_row)
    rows.append(
        (
            "**`v5.x / Future`**",
            "Downstream-Validated Unlocks & Consent-Gated Federation",
            "Planned",
            "Hardware/Build Resource Leases (`gpu-render` / compiler locks), Non-Intrusive Child Milestones, Multimodal Visual/Audio QA Gates, Typed Cross-Lane Schema Contracts, and Consent-Gated Domain-Pack Federated Tablets / multi-repo federation.",
        )
    )

    lines = [
        "## Milestone Progress",
        "",
        "| Release | Codename / Focus | State | Highlights |",
        "| :--- | :--- | :--- | :--- |",
    ]
    for rel, codename, state, highlights in rows:
        lines.append(f"| {rel} | **{codename}** | {state} | {highlights} |")

    lines.extend([
        "",
        "## Roadmap Graph",
        "",
        "```mermaid",
        "flowchart LR",
        f'    V340["v3.4.0: Project Ghost Hands (MAX CUL v4 and Auto-Transmission) - {repo}"]',
        '    V350["v3.5.0: Swarm-Native Cellular Architecture and SmartScripts v2"]',
        '    V360["v3.6.0: Cellular Monolith Surgery and Procedural Cerebellum"]',
        '    V370["v3.7.0: Box A+Z Frontier Singularity and Wave 11 Surgery"]',
        '    V382["v3.8.2: Rev 40 QualityMaxx and Adaptive Sniper Baseline"]',
        '    V390["v3.9.0: The Awakened and Exorcised Organism"]',
        f'    V398["v3.9.5-v3.9.8: Anti-Brick Shield, {blood_crate_count} Blood Crates and Living MCP"]',
        '    V400["v4.0.0: FOOM - Full Octopus Online Moment"]',
        '    V500["v5.0.0: Sovereign Yin-Yang Native-First"]',
        '    VFUT["v5.x / Future: Resource Leases, QA Gates and Consent-Gated Federation"]',
        "",
        "    V340 --> V350",
        "    V350 --> V360",
        "    V360 --> V370",
        "    V370 --> V382",
        "    V382 --> V390",
        "    V390 --> V398",
        "    V398 --> V400",
        "    V400 --> V500",
        "    V500 --> VFUT",
        "```",
        "",
        "## Active Strategic Epics & Offline Provenance",
        "",
        f"- **`v4.0.0` — \"FOOM\" ({_v400_state().replace('**', '')}):** Unified `{blood_crate_count}`-crate 3-OS `fractalpus-native` static binary (`v0.0.23`, SHA-256 verified via `scripts/dual_mode_dispatch.py`, Pareto verdict gating via `fractalpus/native_cutover/dispatcher.py` + `oracle_gate.py`, fail-closed Python fallback), Living MCP Server (`roots/list`), Axis-C Clean Consumer Crucible, silent `CREATE_NO_WINDOW` Windows subprocesses, 3-Layer Anti-Brick Shield, Sharded CoS Pool, and Real-RSI evaluator cure.",
        f"- **`v5.0.0` — \"Sovereign Yin-Yang Native-First\" ({_v500_state().replace('**', '')}):** Pragmatic 3-Substrate architecture (Python orchestrator + native Blood hooks/kernel with subtractive parity cutover + Rust `crates/fractalpus-cul/` for Win32/DXGI; experimental Mojo losslessly archived at git tag `archive/experimental-mojo`). Honesty Ladder (`docs/FOOM_RECEIPT.md`): `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED** (12-cluster live holdout **FALSIFIED**, `e < 20`).",
        f"- **Unlimited Parallelism (`#unlimited` / `null` default):** Zero arbitrary slot caps across all orchestration tiers (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`); bounded only by disjoint ownership and host resources, plus `topology.sniper_max_files: {sniper_max_files}`.",
        "- **Hosted `jev-1.16.0` API vs `$0` Local Deterministic Tiers:** `jev-1.16.0` runs via the hosted HTTPS API (`https://api.typesafe.ai`, auto-transmission default-ON with deterministic offline parity). Only local deterministic tiers (UIA, DXGI, DOM, SmartScripts) execute at `$0` local.",
        "- **Hard Privacy Rail (Project Ghost Hands / `v3.4.0+`):** Real desktop and browser captures stay strictly local and private; the public repository contains approved synthetic artwork and sanitized SVGs only.",
        f"- **Offline Deterministic CI Parity (`{repo}`):** Synced offline with zero network calls via `{REMEDIATION_COMMAND}`.",
    ])
    return "\n".join(lines) + "\n"


def load_manifest(repo_root: Path) -> dict[str, Any]:
    """Load and validate ``docs/LIVING_DOCS_MANIFEST.json`` from ``repo_root``."""
    manifest_path = Path(repo_root) / MANIFEST_REL_PATH
    if not manifest_path.is_file():
        raise FileNotFoundError(f"Missing living-docs manifest: {MANIFEST_REL_PATH}")
    raw = json.loads(manifest_path.read_text(encoding="utf-8"))
    if not isinstance(raw, dict):
        raise ValueError(f"{MANIFEST_REL_PATH} must contain a JSON object.")
    docs = raw.get("docs")
    if not isinstance(docs, list) or not docs:
        raise ValueError(f"{MANIFEST_REL_PATH} must define a non-empty 'docs' list.")
    return raw


def collect_canonical_facts(
    repo_root: Path,
    *,
    expected_version: str | None = None,
) -> dict[str, Any]:
    """Collect deterministic, zero-network canonical repository facts."""
    root = Path(repo_root).resolve()
    version = (
        _normalize_version(expected_version)
        if expected_version is not None and expected_version.strip()
        else _read_pyproject_version(root)
    )
    if not _SEMVER_RE.match(version):
        raise ValueError(f"Invalid SemVer version: {version!r}")

    cli_commands = discover_top_level_cli_commands(root)
    if cli_commands:
        cli_count = len(cli_commands)
    else:
        doc_cli_count = _detect_cli_count_from_docs(root)
        cli_count = doc_cli_count if doc_cli_count is not None else DEFAULT_CLI_COUNT

    cli_domains = discover_primary_cli_domains(root)
    cli_domain_count = len(cli_domains) if cli_domains else cli_count

    core_roles, role_count = _collect_core_roles(root)
    levels, level_count = _collect_levels(root)
    skills, skill_count = _collect_skills(root)
    script_count = _collect_script_count(root)
    fractalpus_py_modules_count = _collect_fractalpus_py_modules_count(root)
    blood_crates, blood_crate_count = _collect_blood_crates(root)
    changelog_version, changelog_highlights = _parse_changelog_highlights(root, version)
    capability_index = _collect_capability_index(root)
    organ_wiring = _collect_organ_wiring_summary(root)
    repo = _read_repo_slug(root)
    config_defaults = _read_config_defaults(root)

    facts: dict[str, Any] = {
        "version": version,
        "cli_commands": cli_commands,
        "cli_count": cli_count,
        "cli_domains": cli_domains,
        "cli_domain_count": cli_domain_count,
        "core_roles": core_roles,
        "role_count": role_count,
        "levels": levels,
        "level_count": level_count,
        "skills": skills,
        "skill_count": skill_count,
        "script_count": script_count,
        "fractalpus_py_modules_count": fractalpus_py_modules_count,
        "blood_crates": blood_crates,
        "blood_crate_count": blood_crate_count,
        "registered_organs_count": organ_wiring["registered_organs_count"],
        "organ_wiring_summary": organ_wiring,
        "changelog_version": changelog_version,
        "changelog_highlights": changelog_highlights,
        "capability_index": capability_index,
        "repo": repo,
        "gear_default": config_defaults["gear_default"],
        "gear_auto_transmission": config_defaults["gear_auto_transmission"],
        "pcp_rotation_compactions": config_defaults["pcp_rotation_compactions"],
        "shift_l0_yellow_turns": config_defaults["shift_l0_yellow_turns"],
        "shift_l0_red_turns": config_defaults["shift_l0_red_turns"],
        "shift_sub_l0_yellow_turns": config_defaults["shift_sub_l0_yellow_turns"],
        "shift_sub_l0_red_turns": config_defaults["shift_sub_l0_red_turns"],
        "sniper_max_files": config_defaults["sniper_max_files"],
        "models": config_defaults["models"],
        "banned_models_universal": config_defaults["banned_models_universal"],
        "gears": config_defaults["gears"],
        "topology": config_defaults["topology"],
        "shift_budgets": config_defaults["shift_budgets"],
        "repo_root": str(repo_root),
    }

    facts["roadmap_block"] = _fallback_roadmap_block(version, repo, facts)
    return facts


def _render_capabilities_and_roadmap(facts: dict[str, Any]) -> str:
    ver = facts["version"]
    ver_tuple = _parse_version_tuple(ver)
    cli_count = facts["cli_count"]
    role_count = facts["role_count"]
    level_count = facts["level_count"]
    skill_count = facts["skill_count"]
    script_count = facts["script_count"]
    blood_crate_count = int(facts.get("blood_crate_count", 0))
    sniper_max_files = int(facts.get("sniper_max_files", 20))
    registered_organs_count = int(facts.get("registered_organs_count", 0))
    l0_y = facts.get("shift_l0_yellow_turns", 150)
    l0_r = facts.get("shift_l0_red_turns", 175)
    sub_y = facts.get("shift_sub_l0_yellow_turns", 150)
    sub_r = facts.get("shift_sub_l0_red_turns", 175)
    auto_tx = "default-ON" if facts.get("gear_auto_transmission", True) else "default-OFF"
    models = facts.get("models") or {}
    m_l0 = models.get("l0", "gemini-4-neon-xhigh")
    m_l1 = models.get("l1", "gemini-4-neon-high")
    m_l2 = models.get("l2", "gemini-4-neon-medium")
    m_l3 = models.get("l3", "gemini-helium-high")
    m_worker = models.get("worker", "gemini-helium-medium")

    lines = [
        f"## Live Today (v{ver})",
        "",
        "| Capability | What It Does & Why It's Powerful | Just Tell Your Agent... | Exact Command |",
        "| :--- | :--- | :--- | :--- |",
    ]
    if ver_tuple >= (3, 9, 2):
        lines.append(
            f"| **Unified `{blood_crate_count}`-Crate Native Blood Core (`fractalpus-native/`)** | Dual-mode native Blood (`v0.0.23`, typed `needs`/`fails` effects) across hooks, bus/comms, SmartScripts JIT, architect AST scanner, bi-temporal memory, quality gates, wire mesh, board/leases, oracle RSI (`NativeParetoOracle`), octopus brain, and MCP — SHA-256 3-OS release binaries with fail-closed Python fallback (`LIVE_VERIFIED` dual-mode cutover). | *\"Check native Blood cutover status or run the Pareto oracle gate.\"* | `fractalpus native-cutover status` |"
        )
    if ver_tuple >= (3, 9, 5):
        lines.append(
            "| **3-Layer Anti-Brick Shield (`v3.9.5+`)** | Pure-stdlib Bucket-A hook law, `python -I -S -B` hook isolation canary (`fractalpus/hook_isolation_canary.py`), atomic A/B plugin staging with auto-rollback, and out-of-band watchdog (`fractalpus/autopilot/daemon_supervisor.py`) (`UNIT_VERIFIED` / `LIVE_VERIFIED` canary). | *\"Run hook isolation diagnostics and verify plugin staging safety.\"* | `python -B -m fractalpus.hook_isolation_canary --plugin-root . --strict --json` |"
        )
    if ver_tuple >= (3, 9, 3):
        lines.append(
            "| **Living MCP Server, C5 Arrival Tablets & Day-0 Awakening (`v3.9.3+`)** | Zero-dep local MCP stdio server (`roots/list` workspace auto-resolution, unified Octopus tool surface), `<3s` `init --auto` stack profiling, C5 Arrival Tablets, and universal `.ops/capability_ledger.jsonl` telemetry (`LIVE_VERIFIED`). | *\"Start the Living MCP server, profile this repo, or inspect arrival tablets.\"* | `fractalpus mcp serve` / `fractalpus init --auto` |"
        )
        lines.append(
            "| **Sharded CoS Pool & Dual-Engine Cross-Harness Verification** | Sharded multi-LLM Chief-of-Staff pool (`fractalpus ship-sharded`) with atomic PR leases plus strictly opt-in cross-harness peer review (`codex` / `gpt-6.3-astra`; disabled by default) and Honesty-Ladder receipts (`LIVE_VERIFIED` opt-in). | *\"Inspect sharded CoS pool leases or run opt-in cross-harness verification.\"* | `fractalpus ship-sharded status` / `fractalpus peer-review run --scope pr` |"
        )
    if ver_tuple >= (3, 6, 0):
        lines.append(
            f"| **Cellular Kernel, Procedural Cerebellum & Live Organ Audit (`v3.6.0+`)** | Self-registering cellular CLI/bus/organ-probe architecture (`{registered_organs_count}` registered organ probes), Procedural Cerebellum Auto-Compiler, `fractalpus architect` Amdahl Contention Radar, and `fractalpus exorcise` brownfield repo cleanup. | *\"Run the cellular Amdahl scan, organ wiring audit, or exorcise stale drift.\"* | `fractalpus architect` / `fractalpus exorcise` |"
        )
    if ver_tuple >= (3, 5, 0):
        lines.append(
            "| **SmartScripts v2 Hybrid DAG & Frontier Eval Arena (`v3.5.0+`)** | Deterministic-first SmartScript v2 Hybrid DAG executor, Layer-4 Sleep Autophagy & Entropy Reaper, and 3-Axis Non-Ceiling Frontier Eval Arena with Honesty Ladder receipts. | *\"Run the cellular architecture audit or SmartScripts v2 DAG pipeline.\"* | `fractalpus architect` / `fractalpus script list` |"
        )
    if ver_tuple >= (3, 4, 0):
        lines.append(
            "| **Project Ghost Hands (MAX CUL v4, `v3.4.0+`)** | 3-tier Windows HDESK + Watchable Virtual Desktops + Dual-Mode Real Chrome/Edge Swarm Bridge + Pragmatic 3-Substrate stack (Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-cul/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`) + Autonomic Tier A/B policy + **Hard Privacy Rail** (private local captures only; public repo contains approved synthetic artwork/SVGs only). | *\"Drive desktop apps or parallel browsers with Ghost Hands under Tier A/B safety rails.\"* | `fractalpus hands status` / `fractalpus cul status` |"
        )
    root_path = Path(facts["repo_root"]) if facts.get("repo_root") else None
    jev_setup_link = (
        "./guide/JEV-SETUP.md"
        if root_path is None or (root_path / "docs" / "guide" / "JEV-SETUP.md").is_file()
        else "./JEV-SETUP.md"
    )
    peer_rev_link = (
        "./reference/PEER-REVIEWERS.md"
        if root_path is None or (root_path / "docs" / "reference" / "PEER-REVIEWERS.md").is_file()
        else "./PEER-REVIEWERS.md"
    )
    lines.extend([
        f"| **Config-Driven Model Routing (`fractalpus.config.json`)** | Live default tiers: L0 `{m_l0}`, L1 `{m_l1}`, L2 `{m_l2}`, L3 `{m_l3}`, Worker `{m_worker}` (`shift_budgets`: L0 `{l0_y}/{l0_r}`, L1–L3 `{sub_y}/{sub_r}` turns) with auto-transmission gears (`eco` / `cruise` / `high` / `overdrive`). | *\"Inspect active model tiers and auto-transmission gear routing.\"* | `fractalpus models show` / `fractalpus gear show` |",
        "| **Sleep Consolidation & Living Brain Engine (`v3.0–v3.3`)** | Auto-graveyard antibody injection, cognitive-trace to `$0` local SmartScript mining, GEPA evolving specialization overlays, watch/shift compaction, and post-release sleep consolidation. | *\"Run sleep consolidation and inspect recent graveyard antibodies.\"* | `fractalpus rsi cycle` / `fractalpus script list` |",
        "| **RepoGraph Co-Change Disjoint Wave Planner & Box-A/Box-Z Tournament** | Incremental AST + co-change wave planner (`0` file overlaps) paired with Box-A/Box-Z speculative patch tournaments for safe parallel execution. | *\"Plan disjoint parallel waves from the RepoGraph co-change index.\"* | `fractalpus status` / `fractalpus capabilities --json` |",
        "| **Auto-CUL Visual PR Gate & MAX CUL v4 Offline Replay Lab** | Deterministic-first UI automation (`fractalpus/cul/`), Rust `crates/fractalpus-cul/` Win32/DXGI binaries, Playwright visual QA, and offline static `docs/cul/Fractalpus-CUL-Lab.html`. | *\"Run the CUL visual QA gate or offline replay validator.\"* | `fractalpus cul visual-qa` / `node docs/cul/check.mjs --self-test` |",
        f"| **Hosted `jev-1.16.0` Auto-Transmission ({auto_tx}) + `$0` Local Deterministic Tiers** | Hosted HTTPS API (`https://api.typesafe.ai`, model `jev-1.16.0`, `gear_state.auto_transmission` {auto_tx}, with deterministic offline parity) for sub-200ms triage and vision; only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local. See [JEV-SETUP.md]({jev_setup_link}). | *\"Check hosted Jev API configuration or run deterministic offline parity.\"* | `fractalpus jev calibrate` / `fractalpus doctor --json` |",
        "| **Unlimited Parallelism (`#unlimited` / `null` Default)** | Zero arbitrary slot caps across all orchestration tiers (`max_parallel_l1: null`, `max_parallel_l2_per_l1: null`, `max_workers_per_l2: null`, `max_parallel_l3_per_l2: null`, `max_subagents_per_l3: null`). Bounded only by disjoint file ownership and host resources. | *\"Fan out all disjoint specialist slices without artificial slot caps.\"* | `fractalpus capabilities --json` |",
        f"| **Strict 4-Tier Parallel Specialists & `<={sniper_max_files}`-File Sniper Fast Path** | Hierarchical **L0 -> L1 -> L2 -> Mode A L3 -> Native `/swarm`** orchestration with strictly disjoint file ownership and isolated git worktrees, plus a 1-hop sniper fast path for focused fixes (`topology.sniper_max_files: {sniper_max_files}`). | *\"Spin up specialist workers on disjoint files, or use a 1-hop sniper for `<={sniper_max_files}` files.\"* | `fractalpus dispatch --help` / `fractalpus bus launch-sniper` |",
        f"| **Automatic Context & Shift Rotation (`{level_count}x{role_count}` DRY PCP)** | Tracks token/turn budgets (`{sub_y}/{sub_r}` turns sub-L0, `{l0_y}/{l0_r}` turns L0), rotates stale shifts losslessly via `SHIFT_HANDOFF.md`/`.json`, and renders canonical Post-Compaction Prompts (**PCP `{level_count}x{role_count}`** matrix: {level_count} levels x {role_count} roles). | *\"Check shift budgets and rotate to a fresh shift with a lossless handoff.\"* | `fractalpus pcp render` |",
        "| **Living RSI & Hash-Sealed Receipts** | Closed-loop self-improvement (`fractalpus/rsi/`) with SHA-256 / HMAC-sealed holdout receipts (`fractalpus/holdout_gate.py`) and `SingularityArena` regression gating. | *\"Check RSI status and verify hash-sealed holdout receipts.\"* | `fractalpus rsi status` / `fractalpus doctor --json` |",
        "| **GitHub Issues & Project v2 Coordination** | Syncs Epics, native Sub-Issues, `level:L0..L3` labels, PR-closing links, and GitHub Project v2 status columns directly from the CLI. | *\"Sync this epic and its sub-issues with the GitHub Project board.\"* | `fractalpus board sync` / `fractalpus project-sync` |",
        f"| **Cross-Family Peer Review (Strictly Opt-In)** | External `peer_sniper`, **Codex**, and **Claude Code** reviewers are disabled by default (`models.peer_sniper_enabled: false`, `peer_reviewers.codex.enabled: false`, `peer_reviewers.claude_code.enabled: false`) — zero silent external API calls. See [PEER-REVIEWERS.md]({peer_rev_link}). | *\"Only if explicitly opted in, run a cross-family peer review on this PR diff.\"* | `fractalpus review --cross-family` |",
        f"| **Dad-Mode CLI & Live Probes (`{cli_count}` Commands, Honesty Ladder)** | Single-command health, repair, and `LIVE_VERIFIED` capability probes across `{cli_count}` top-level CLI commands, `{skill_count}` bundled skills, `{script_count}` scripts, and `{registered_organs_count}` registered organ probes (`fractalpus status`, `doctor --fix`, `capabilities --verify-live`). | *\"Check repo status, auto-fix safe drift, and run live capability probes.\"* | `fractalpus status` / `fractalpus doctor --fix` / `fractalpus capabilities --verify-live` |",
        "",
        "---",
        "",
        "## Planned Roadmap",
        "",
        f"Items below are tracked in [ROADMAP.md](./ROADMAP.md) and open GitHub milestones — they are **not** yet shipped as default-on `v{ver}` capabilities:",
        "",
    ])
    planned_milestones: list[tuple[tuple[int, int, int], str]] = [
        (
            (3, 4, 0),
            "- **`v3.4.0` — Project Ghost Hands (MAX CUL v4)**: 3-tier Windows HDESK + Watchable Virtual Desktops + Dual-Mode Real Chrome/Edge Swarm Bridge + Hard Privacy Rail, Hosted `jev-1.16.0` Auto-Transmission Default-ON, Runtime Organ-Activation Audit, `/exorcise`, Anti-TDD-Slop 1-Shard CI.",
        ),
        (
            (3, 5, 0),
            "- **`v3.5.0` — 2027 Swarm-Native Cellular Architecture**: `fractalpus architect`, Rev 37/38 Autonomic Anti-Fossilization & Layer-4 Sleep Autophagy, SmartScripts v2 Hybrid DAG, Multi-App Ghost Hands Choreographer + 3-Axis Frontier Eval Arena.",
        ),
        (
            (3, 6, 0),
            "- **`v3.6.0` — Self-Dogfooded Cellular Monolith Surgery**: Cellular Monolith Surgery, Procedural Cerebellum Auto-Compiler, Live Emergent Cracked Squads + Hosted Jev Scorer, `fractalpus architect` CLI + `init` Amdahl Scan.",
        ),
        (
            (3, 7, 0),
            "- **`v3.7.0` — Box A+Z Frontier Singularity**: `research_swarm` Main-Content Extractor & Bi-Temporal Prior-Art Pyramid, Non-Ceiling Self-Evolving Pareto Archive Loop (GEPA + Darwin Gödel Machine + AlphaEvolve), Ghost Hands 3-Tier Visual Grounding Cascade, Wave 11 Monolith Surgery.",
        ),
        (
            (3, 8, 2),
            f"- **`v3.8.2` — Rev 40 QualityMaxx & Adaptive Sniper Baseline**: Rev 40 QualityMaxx model defaults, `#unlimited` parallelism with `sniper_max_files: {sniper_max_files}`, and strict L0–L2 research-subagent topology enforcement.",
        ),
        (
            (3, 9, 0),
            "- **`v3.9.0` — The Awakened & Exorcised Organism**: Full repository exorcism & truth-sync, E3 CLI domain consolidation, Living-Docs v2 config/slash-command SSOT generation, fail-closed doc drift guards, and Honesty Ladder `LIVE_VERIFIED` organ-wiring receipts.",
        ),
        (
            (4, 0, 0),
            f'- **`v4.0.0` — "FOOM" (Full Octopus Online Moment)**: Unified `{blood_crate_count}`-crate 3-OS `fractalpus-native` static binary with fail-closed Python fallback, Living MCP workspace targeting, Axis-C Clean Consumer Crucible, silent Windows subprocesses, and Real-RSI closed-loop evaluator cure.',
        ),
        (
            (5, 0, 0),
            '- **`v5.0.0` — "Sovereign Yin-Yang Native-First"**: Pragmatic 3-Substrate architecture (Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-cul/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`). Per `docs/FOOM_RECEIPT.md`: `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED** (12-cluster live holdout **FALSIFIED**, `e < 20`).',
        ),
    ]
    emitted_planned = [bullet for target_ver, bullet in planned_milestones if target_ver > ver_tuple]
    emitted_planned.append(
        "- **`v5.x / Future` — Downstream-Validated Unlocks & Consent-Gated Federation**: Hardware/Build Resource Leases (`gpu-render` / compiler locks), Non-Intrusive Child Milestones, Multimodal Visual/Audio QA Gates, Typed Cross-Lane Schema Contracts, and Consent-Gated Domain-Pack Federated Tablets / multi-repo federation."
    )
    lines.extend(emitted_planned)
    lines.extend([
        "",
        "For full milestone details, Mermaid roadmap graph, and architectural invariants, see [ROADMAP.md](./ROADMAP.md).",
    ])
    return "\n".join(lines)


def _render_architecture_runtime_snapshot(facts: dict[str, Any]) -> str:
    ver = facts["version"]
    cli_count = facts["cli_count"]
    role_count = facts["role_count"]
    skill_count = facts["skill_count"]
    script_count = facts["script_count"]
    py_mods = facts.get("fractalpus_py_modules_count", 0)
    blood_crate_count = int(facts.get("blood_crate_count", 0))
    organs_count = int(facts.get("registered_organs_count", 0))
    sniper_max_files = int(facts.get("sniper_max_files", 20))
    l0_y = facts.get("shift_l0_yellow_turns", 150)
    l0_r = facts.get("shift_l0_red_turns", 175)
    sub_y = facts.get("shift_sub_l0_yellow_turns", 150)
    sub_r = facts.get("shift_sub_l0_red_turns", 175)
    auto_tx = "default-ON" if facts.get("gear_auto_transmission", True) else "default-OFF"
    models = facts.get("models") or {}
    m_l0 = models.get("l0", "gemini-4-neon-xhigh")
    m_l1 = models.get("l1", "gemini-4-neon-high")
    m_l2 = models.get("l2", "gemini-4-neon-medium")
    m_l3 = models.get("l3", "gemini-helium-high")
    m_worker = models.get("worker", "gemini-helium-medium")
    return (
        f"> **Synced Snapshot (`v{ver}`):** Self-registering Cellular Kernel (`{organs_count}` registered organ probes, Honesty Ladder `LIVE_VERIFIED` receipts via `fractalpus capabilities --verify-live`), "
        f"Dual-Mode Native Blood Core (`{blood_crate_count}` crates in `fractalpus-native/`, pinned Blood `v0.0.23`, fail-closed Python fallback) + **3-Layer Anti-Brick Shield** (`python -I -S -B` hook isolation canary, atomic A/B rollback, watchdog), "
        f"Procedural Cerebellum Auto-Compiler, `fractalpus architect` Amdahl Scan, `fractalpus exorcise`, and config-driven model routing "
        f"(L0 `{m_l0}`, L1 `{m_l1}`, L2 `{m_l2}`, L3 `{m_l3}`, Worker `{m_worker}`) + **Project Ghost Hands (`MAX CUL v4`)** "
        f"(Pragmatic 3-Substrate: Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-cul/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`; Auto-CUL Visual PR Gate, Playwright Visual QA, offline replay lab) + **Hosted `jev-1.16.0` Auto-Transmission** "
        f"(`https://api.typesafe.ai`, {auto_tx}, deterministic offline parity) vs **`$0` local deterministic tiers** (UIA/DXGI/DOM/SmartScripts) + "
        f"**Shift Budgets** (`{sub_y}/{sub_r}` turns sub-L0, `{l0_y}/{l0_r}` turns L0) + **Unlimited Fractal Topology** (`#unlimited` / `null` default caps across all tiers, "
        f"`sniper_max_files: {sniper_max_files}`, `{cli_count}` top-level CLI commands, `{role_count}` core PCP roles, `{skill_count}` bundled skills, "
        f"`{script_count}` scripts, `{py_mods}` `fractalpus/` Python modules, `{blood_crate_count}` native Blood crates). Deterministically synced via `{REMEDIATION_COMMAND}`."
    )


def _wrap_inventory_items(
    prefix: str,
    items: list[str],
    *,
    max_width: int = 220,
    continuation_indent: str = "  ",
    sep: str = " · ",
) -> list[str]:
    """Wrap backtick-quoted inventory items so every line stays under ``max_width`` chars."""
    if not items:
        return []
    wrapped: list[str] = []
    current = f"{prefix}{items[0]}"
    for item in items[1:]:
        candidate = f"{current}{sep}{item}"
        if len(candidate) <= max_width:
            current = candidate
        else:
            wrapped.append(current)
            current = f"{continuation_indent}{item}"
    wrapped.append(current)
    return wrapped


def _render_readme_highlights(facts: dict[str, Any]) -> str:
    ver = facts["version"]
    blood_crate_count = int(facts.get("blood_crate_count", 0))
    lines = [
        f"## What's Live in v{ver}",
        "",
        "| Pillar | Verified Runtime Capability |",
        "| :--- | :--- |",
        f"| **Unified `{blood_crate_count}`-Crate Native Blood Core (`fractalpus-native/`)** | Pragmatic 3-Substrate architecture: Python orchestrator + dual-mode native Blood (`v0.0.23`, typed `needs`/`fails` effects, fail-closed Python fallback) + Rust `crates/fractalpus-cul/` for Win32/DXGI (experimental Mojo archived at tag `archive/experimental-mojo`). Honesty Ladder (`docs/FOOM_RECEIPT.md`): `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED** (12-cluster live holdout **FALSIFIED**, `e < 20`). |",
        "| **3-Layer Anti-Brick Shield (`v3.9.5+`)** | Pure-stdlib Bucket-A hook law, `python -I -S -B` hook isolation canary (`fractalpus/hook_isolation_canary.py`), atomic A/B plugin staging with auto-rollback, and out-of-band watchdog (`fractalpus/autopilot/daemon_supervisor.py`). |",
        "| **Living MCP Server & Day-0 Awakening (`v3.9.3–v3.9.8`)** | Zero-dep local MCP (`roots/list` workspace auto-resolution, unified Octopus tool surface), `<3s` `init --auto` stack profiling, C5 Arrival Tablets, and universal `.ops/capability_ledger.jsonl` telemetry. |",
        "| **Dual-Engine Cross-Harness Verification & Compounding RSI** | Opt-in cross-harness peer review (`codex` / `gpt-6.3-astra`), Rev-43 Push-First Comms v2 (`@role`/`#topic`, zero `bus watch` polling), Sharded Multi-LLM CoS Pool (`fractalpus ship-sharded`), and Honesty-Ladder receipts (including our Blind 3-Mind Self-Audit & active Rev-57/58 Real-RSI evaluator cure). |",
    ]
    return "\n".join(lines)


def _render_readme_live_metrics(facts: dict[str, Any]) -> str:
    ver = facts["version"]
    cli_count = facts["cli_count"]
    skill_count = facts["skill_count"]
    level_count = facts["level_count"]
    role_count = facts["role_count"]
    script_count = facts["script_count"]
    py_mods = facts.get("fractalpus_py_modules_count", 0)
    blood_crate_count = int(facts.get("blood_crate_count", 0))
    organs_count = int(facts.get("registered_organs_count", 0))
    sniper_max_files = int(facts.get("sniper_max_files", 20))
    l0_y = facts.get("shift_l0_yellow_turns", 150)
    l0_r = facts.get("shift_l0_red_turns", 175)
    sub_y = facts.get("shift_sub_l0_yellow_turns", 150)
    sub_r = facts.get("shift_sub_l0_red_turns", 175)
    gear_default = facts.get("gear_default", "cruise")
    auto_tx = "true" if facts.get("gear_auto_transmission", True) else "false"
    models = facts.get("models") or {}
    m_l0 = models.get("l0", "gemini-4-neon-xhigh")
    m_l1 = models.get("l1", "gemini-4-neon-high")
    m_l2 = models.get("l2", "gemini-4-neon-medium")
    m_l3 = models.get("l3", "gemini-helium-high")
    m_worker = models.get("worker", "gemini-helium-medium")
    lines = [
        "| Metric | Live Value | Source |",
        "| :--- | :--- | :--- |",
        f"| **Version** | `v{ver}` | `pyproject.toml` |",
        f"| **Top-Level CLI Commands** | `{cli_count}` | AST (`fractalpus_cli.py` + `fractalpus/commands/`) |",
        f"| **Bundled Skills** | `{skill_count}` | `skills/*/SKILL.md` |",
        f"| **PCP Matrix** | `{level_count} × {role_count}` (`{level_count}` levels × `{role_count}` core roles) | `pcp/levels/` × `pcp/roles/` |",
        f"| **Live Scripts** | `{script_count}` | `scripts/*.py` |",
        f"| **Core Python Modules** | `{py_mods}` | `fractalpus/**/*.py` |",
        f"| **Native Blood Crates** | `{blood_crate_count}` | `fractalpus-native/*/package.blood` |",
        f"| **Registered Organ Probes** | `{organs_count}` (`LIVE_VERIFIED` via `fractalpus capabilities --verify-live`) | `fractalpus/organ_probes/` |",
        f"| **Model Defaults (`fractalpus.config.json`)** | L0 `{m_l0}` · L1 `{m_l1}` · L2 `{m_l2}` · L3 `{m_l3}` · Worker `{m_worker}` | `fractalpus.config.json` (`models`) |",
        f"| **Shift Budgets (Turns)** | L0 `{l0_y}/{l0_r}` · L1–L3 `{sub_y}/{sub_r}` | `fractalpus.config.json` (`shift_budgets`) |",
        f"| **Gear & Auto-Transmission** | `{gear_default}` (`auto_transmission: {auto_tx}`) | `fractalpus.config.json` (`gear_state`) |",
        f"| **Topology & Sniper Fast Path** | `#unlimited` (`null` caps) · `sniper_max_files: {sniper_max_files}` | `fractalpus.config.json` (`topology`) |",
        "| **Native Hook Latency (`<5ms` target)** | `PENDING / NOT YET MEASURED` | `docs/FOOM_RECEIPT.md` |",
        "| **`#368` Holdout Status** | 24-cluster: `PENDING / NOT YET MEASURED` · 12-cluster live: `FALSIFIED` (`e < 20`) | `docs/FOOM_RECEIPT.md` |",
    ]
    core_roles = sorted(
        {str(r).strip() for r in (facts.get("core_roles") or []) if isinstance(r, str) and r.strip()}
    )
    skills = sorted(
        {str(s).strip() for s in (facts.get("skills") or []) if isinstance(s, str) and s.strip()}
    )
    cli_commands = sorted(
        {str(c).strip() for c in (facts.get("cli_commands") or []) if isinstance(c, str) and c.strip()}
    )
    blood_crates = sorted(
        {str(b).strip() for b in (facts.get("blood_crates") or []) if isinstance(b, str) and b.strip()}
    )
    if core_roles or skills or cli_commands or blood_crates:
        lines.extend([
            "",
            "<details>",
            f"<summary>Live Inventory ({cli_count} CLI commands · {role_count} PCP roles · {skill_count} skills · {blood_crate_count} Blood crates)</summary>",
            "",
        ])
        if blood_crates:
            lines.extend(
                _wrap_inventory_items(
                    f"- **Native Blood Crates ({len(blood_crates)}):** ",
                    [f"`{crate}`" for crate in blood_crates],
                )
            )
        if core_roles:
            lines.extend(
                _wrap_inventory_items(
                    f"- **PCP Roles ({len(core_roles)}):** ",
                    [f"`{role}`" for role in core_roles],
                )
            )
        if skills:
            lines.extend(
                _wrap_inventory_items(
                    f"- **Skills ({len(skills)}):** ",
                    [f"`/{skill}`" for skill in skills],
                )
            )
        if cli_commands:
            lines.extend(
                _wrap_inventory_items(
                    f"- **CLI Commands ({len(cli_commands)}):** ",
                    [f"`fractalpus {cmd}`" for cmd in cli_commands],
                )
            )
        lines.extend(["", "</details>"])
    return "\n".join(lines)


def _render_roadmap_milestones(facts: dict[str, Any]) -> str:
    return str(facts["roadmap_block"]).strip("\n")


def _render_agent_setup_live_summary(facts: dict[str, Any]) -> str:
    ver = facts["version"]
    cli_count = facts["cli_count"]
    level_count = facts["level_count"]
    role_count = facts["role_count"]
    skill_count = facts["skill_count"]
    script_count = facts["script_count"]
    organs_count = int(facts.get("registered_organs_count", 0))
    sniper_max_files = int(facts.get("sniper_max_files", 20))
    models = facts.get("models") or {}
    m_l0 = models.get("l0", "gemini-4-neon-xhigh")
    m_l1 = models.get("l1", "gemini-4-neon-high")
    m_l2 = models.get("l2", "gemini-4-neon-medium")
    m_l3 = models.get("l3", "gemini-helium-high")
    m_worker = models.get("worker", "gemini-helium-medium")
    highlights: list[str] = list(facts.get("changelog_highlights") or [])
    changelog_ver = facts.get("changelog_version")
    lines = [
        f"> **Live Release Summary (`v{ver}` — Auto-Synced):**",
        f"> - **Parallelism & Adaptive Topology:** `#unlimited` (`null`) across all tiers (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`, `default_max_l2_per_l1`) plus `topology.sniper_max_files: {sniper_max_files}` — zero arbitrary slot caps; bounded only by disjoint file ownership and physical backpressure.",
        f"> - **Rev 40 QualityMaxx Defaults:** L0 `{m_l0}` · L1 `{m_l1}` · L2 `{m_l2}` · L3 `{m_l3}` · Worker `{m_worker}` (`models.peer_sniper_enabled: {str(bool(models.get('peer_sniper_enabled', False))).lower()}`).",
        "> - **Hosted vs. Local Tier Split:** `jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`, strictly optional with deterministic offline parity); only local deterministic tiers (**UIA / DXGI / DOM / SmartScripts**) run at `$0` local.",
        f"> - **Verified Surface Parity:** `{cli_count}` top-level `fractalpus` CLI commands · `{level_count}` PCP levels × `{role_count}` core PCP roles · `{skill_count}` bundled skills · `{script_count}` scripts · `{organs_count}` registered organ probes (`LIVE_VERIFIED` via `fractalpus capabilities --verify-live`).",
    ]
    if highlights:
        label = f"v{changelog_ver}" if changelog_ver else f"v{ver}"
        lines.append(f"> - **Latest Highlights (`{label}` from `CHANGELOG.md`):**")
        for bullet in highlights[:4]:
            lines.append(f">   - {bullet}")
    lines.append(
        f"> - **Single-Source Sync Gate:** `{REMEDIATION_COMMAND}` (deterministic, offline-safe CI parity check)."
    )
    return "\n".join(lines)


def _render_llms_live_snapshot(facts: dict[str, Any]) -> str:
    ver = facts["version"]
    cli_count = facts["cli_count"]
    level_count = facts["level_count"]
    role_count = facts["role_count"]
    skill_count = facts["skill_count"]
    script_count = facts["script_count"]
    blood_crate_count = int(facts.get("blood_crate_count", 0))
    organs_count = int(facts.get("registered_organs_count", 0))
    sniper_max_files = int(facts.get("sniper_max_files", 20))
    models = facts.get("models") or {}
    m_l0 = models.get("l0", "gemini-4-neon-xhigh")
    m_l1 = models.get("l1", "gemini-4-neon-high")
    m_l2 = models.get("l2", "gemini-4-neon-medium")
    m_l3 = models.get("l3", "gemini-helium-high")
    m_worker = models.get("worker", "gemini-helium-medium")
    cap_idx = facts.get("capability_index") or {}
    smartscripts_count = int(cap_idx.get("smartscripts_count", 0))
    enabled_caps_count = int(cap_idx.get("enabled_capabilities_count", 0))
    highlights: list[str] = list(facts.get("changelog_highlights") or [])
    changelog_ver = facts.get("changelog_version") or ver

    lines = [
        f"## Live `v{ver}` Capabilities & Parity Snapshot",
        "",
        f"- **Parity & Sync:** `v{ver}` · `{cli_count}` top-level CLI commands · `{level_count}` PCP levels × `{role_count}` core PCP roles · `{skill_count}` bundled skills · `{script_count}` scripts · `{blood_crate_count}` native Blood crates (`fractalpus-native/`) · `{organs_count}` registered organ probes · synced via `scripts/sync_living_docs.py` (offline CI gate).",
        f"- **Rev 40 QualityMaxx Model Defaults:** L0 `{m_l0}` · L1 `{m_l1}` · L2 `{m_l2}` · L3 `{m_l3}` · Worker `{m_worker}` (`gear_default={facts.get('gear_default', 'cruise')}`).",
        f"- **Parallelism Default:** `#unlimited` (`null`) across all tiers (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`, `default_max_l2_per_l1`), plus `topology.sniper_max_files: {sniper_max_files}`.",
        "- **Hosted vs. Local Tier Split:** `jev-1.16.0` is a **hosted HTTPS API** (`https://api.typesafe.ai`, strictly optional with deterministic offline parity); only local deterministic tiers (**UIA / DXGI / DOM / SmartScripts**) run at `$0` local.",
        f"- **Capability Index (`fractalpus.capability_discovery`):** `smartscripts_count={smartscripts_count}`, `enabled_capabilities_count={enabled_caps_count}` (verify live receipts via `fractalpus capabilities --verify-live`).",
    ]
    if highlights:
        compact_bullets = " · ".join(_sanitize_single_line(b, max_len=140) for b in highlights[:3])
        lines.append(f"- **`v{changelog_ver}` Highlights (`CHANGELOG.md`):** {compact_bullets}")
    lines.append("- **Release History:** Older release notes live in [`CHANGELOG.md`](CHANGELOG.md).")
    return "\n".join(lines)


def _render_config_defaults(facts: dict[str, Any]) -> str:
    """Render deterministic Markdown tables for fractalpus.config.json defaults."""
    models = facts.get("models") or {}
    banned = list(facts.get("banned_models_universal") or [])
    gears = facts.get("gears") or {}
    topo = facts.get("topology") or {}
    sb = facts.get("shift_budgets") or {}
    sniper_max_files = int(facts.get("sniper_max_files", 20))

    def _fmt_cap(val: Any) -> str:
        return "`null` (`#unlimited`)" if val is None else f"`{val}`"

    lines = [
        "#### Model Tiers (Rev 40 QualityMaxx — `fractalpus.config.json`)",
        "",
        "| Tier / Key | Default |",
        "| :--- | :--- |",
        f"| `models.l0` | `{models.get('l0', 'gemini-4-neon-xhigh')}` |",
        f"| `models.l1` | `{models.get('l1', 'gemini-4-neon-high')}` |",
        f"| `models.l2` | `{models.get('l2', 'gemini-4-neon-medium')}` |",
        f"| `models.l3` | `{models.get('l3', 'gemini-helium-high')}` |",
        f"| `models.l3_subagent` | `{models.get('l3_subagent', 'gemini-helium-medium')}` |",
        f"| `models.worker` | `{models.get('worker', 'gemini-helium-medium')}` |",
        f"| `models.subagent` | `{models.get('subagent', 'gemini-helium-medium')}` |",
        f"| `models.peer_sniper` | `{models.get('peer_sniper', 'gemini-4-neon-medium')}` (`peer_sniper_enabled: {str(bool(models.get('peer_sniper_enabled', False))).lower()}`) |",
        f"| `banned_models.universal_substrings` | {', '.join(f'`{b}`' for b in banned) if banned else '`[]`'} |",
        "",
    ]

    if gears:
        lines.extend([
            "#### Auto-Transmission Gears (`gears`)",
            "",
            "| Gear | L0 / L1 / L2 / L3 / Worker | Fanout Cap | Max Escalation | Rationale |",
            "| :--- | :--- | :--- | :--- | :--- |",
        ])
        for gear_name in ("eco", "cruise", "high", "overdrive"):
            g = gears.get(gear_name)
            if not isinstance(g, dict):
                continue
            gm = g.get("models") or {}
            tier_parts = []
            for t in ("l0", "l1", "l2", "l3", "worker"):
                vals = gm.get(t)
                if isinstance(vals, list) and vals:
                    tier_parts.append(f"{t.upper()}: `{'/'.join(str(x) for x in vals)}`")
            fanout = _fmt_cap(g.get("fanout_cap"))
            esc = g.get("max_escalation_pct")
            esc_str = f"`{esc}%`" if esc is not None else "`n/a`"
            rationale = _sanitize_single_line(str(g.get("rationale") or ""), max_len=140)
            lines.append(
                f"| **`{gear_name}`** | {' · '.join(tier_parts) if tier_parts else '`default`'} | {fanout} | {esc_str} | {rationale} |"
            )
        lines.append("")

    lines.extend([
        "#### Topology & `#unlimited` Defaults (`topology`)",
        "",
        "| Setting | Default |",
        "| :--- | :--- |",
        f"| `topology.max_parallel_l1` | {_fmt_cap(topo.get('max_parallel_l1'))} |",
        f"| `topology.max_parallel_l2_per_l1` | {_fmt_cap(topo.get('max_parallel_l2_per_l1'))} |",
        f"| `topology.max_workers_per_l2` | {_fmt_cap(topo.get('max_workers_per_l2'))} |",
        f"| `topology.max_parallel_l3_per_l2` | {_fmt_cap(topo.get('max_parallel_l3_per_l2'))} |",
        f"| `topology.max_subagents_per_l3` | {_fmt_cap(topo.get('max_subagents_per_l3'))} |",
        f"| `topology.l2_enforce_mode` | `{topo.get('l2_enforce_mode', 'strict')}` |",
        f"| `topology.l2_direct_edit_soft_limit` | `{topo.get('l2_direct_edit_soft_limit', 0)}` |",
        f"| `topology.sniper_max_files` | `{sniper_max_files}` |",
        "",
        "#### Shift Budgets (`shift_budgets`)",
        "",
        "| Budget Metric | Default |",
        "| :--- | :--- |",
        f"| `yellow_steps` / `red_steps` | `{sb.get('yellow_steps', 900)}` / `{sb.get('red_steps', 1050)}` |",
        f"| `yellow_turns` / `red_turns` (default) | `{sb.get('yellow_turns', 150)}` / `{sb.get('red_turns', 175)}` |",
        f"| `by_level.L0` (`yellow_turns` / `red_turns`) | `{facts.get('shift_l0_yellow_turns', 150)}` / `{facts.get('shift_l0_red_turns', 175)}` |",
        f"| `by_level.L1–L3` (`yellow_turns` / `red_turns`) | `{facts.get('shift_sub_l0_yellow_turns', 150)}` / `{facts.get('shift_sub_l0_red_turns', 175)}` |",
        f"| `yellow_transcript_mb` / `red_transcript_mb` | `{sb.get('yellow_transcript_mb', 1.0)}` MB / `{sb.get('red_transcript_mb', 2.5)}` MB |",
        f"| `pcp_rotation_compactions` | `{facts.get('pcp_rotation_compactions', 1)}` |",
    ])
    return "\n".join(lines)


def _render_slash_commands(facts: dict[str, Any]) -> str:
    """Dynamically render all discovered ``skills/*/SKILL.md`` slash commands."""
    skills = sorted(
        {str(s).strip() for s in (facts.get("skills") or []) if isinstance(s, str) and s.strip()}
    )
    if not skills:
        return "_No bundled `skills/*/SKILL.md` commands discovered._"
    return " · ".join(f"`/{skill}`" for skill in skills)


_GENERATORS = {
    "capabilities_and_roadmap": _render_capabilities_and_roadmap,
    "architecture_runtime_snapshot": _render_architecture_runtime_snapshot,
    "roadmap_milestones": _render_roadmap_milestones,
    "agent_setup_live_summary": _render_agent_setup_live_summary,
    "llms_live_snapshot": _render_llms_live_snapshot,
    "readme_highlights": _render_readme_highlights,
    "readme_live_metrics": _render_readme_live_metrics,
    "config_defaults": _render_config_defaults,
    "slash_commands": _render_slash_commands,
}


def _compile_marker_pattern(marker: str, block_id: str) -> re.Pattern[str]:
    canon = _CANONICAL_MARKER_RE.match(marker.strip())
    if canon and block_id:
        kind = canon.group(1)
        return re.compile(
            rf"<!--\s*FRACTALPUS:AUTOGEN:{kind}(?:\s+id=[\"']?{re.escape(block_id)}[\"']?)?\s*-->"
        )
    return re.compile(re.escape(marker))


def _make_match(rel_path: str, label: str, line: int, found: str, expected: str) -> dict[str, Any]:
    return {
        "file": rel_path,
        "label": label,
        "line": max(1, int(line)),
        "found": found,
        "expected": expected,
    }


def _make_mismatch(
    rel_path: str,
    label: str,
    line: int,
    found: str,
    expected: str,
    hint: str,
) -> dict[str, Any]:
    final_hint = hint.strip()
    if REMEDIATION_COMMAND not in final_hint:
        final_hint = f"{final_hint} Run: {REMEDIATION_COMMAND}".strip()
    return {
        "file": rel_path,
        "label": label,
        "line": max(1, int(line)),
        "found": found,
        "expected": expected,
        "hint": final_hint,
    }


def _load_truth_patterns(
    manifest: dict[str, Any],
    *,
    include_scoped: bool = True,
) -> list[tuple[str, re.Pattern[str], str]]:
    specs: list[tuple[str, re.Pattern[str], str]] = []
    truth = manifest.get("truth_invariants")
    raw_phrases = truth.get("forbidden_phrases") if isinstance(truth, dict) else None
    if isinstance(raw_phrases, list) and raw_phrases:
        for entry in raw_phrases:
            if not isinstance(entry, dict):
                continue
            rule_id = str(entry.get("id") or "truth_invariant")
            pattern = entry.get("pattern")
            reason = str(entry.get("reason") or "Truth invariant violation.")
            if isinstance(pattern, str) and pattern:
                specs.append((rule_id, re.compile(pattern), reason))
    if not specs:
        for rule_id, pat_str, reason in _DEFAULT_TRUTH_FORBIDDEN_RE_SPECS:
            if not include_scoped and rule_id in _SCOPED_TRUTH_FORBIDDEN_DOCS:
                continue
            specs.append((rule_id, re.compile(pat_str), reason))
    elif include_scoped:
        existing_ids = {rid for rid, _p, _r in specs}
        for rule_id, pat_str, reason in _DEFAULT_TRUTH_FORBIDDEN_RE_SPECS:
            if rule_id in _SCOPED_TRUTH_FORBIDDEN_DOCS and rule_id not in existing_ids:
                specs.append((rule_id, re.compile(pat_str), reason))
    return specs


def load_truth_invariant_patterns(
    repo_root: Path | None = None,
) -> list[tuple[str, re.Pattern[str], str]]:
    """Load compiled global truth-invariant forbidden-phrase patterns from the manifest SSOT.

    Doc-scoped rules (such as ``no_zero_rust``) are omitted here so callers
    that lack per-file scoping metadata (e.g. ``check_release_parity``) do not
    apply them globally outside their declared target docs.
    """
    root = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    try:
        manifest = load_manifest(root)
    except Exception:
        manifest = {}
    return _load_truth_patterns(manifest, include_scoped=False)


_LLMS_DYNAMIC_SYNC_SPECS: tuple[tuple[str, re.Pattern[str], str], ...] = (
    (
        "llms.top_level_cli_heading",
        re.compile(r"(?m)^## \d+ Top-Level CLI Commands \(scripts/fractalpus_cli\.py\)$"),
        "## {cli_count} Top-Level CLI Commands (scripts/fractalpus_cli.py)",
    ),
    (
        "llms.bundled_skills_heading",
        re.compile(r"(?m)^## \d+ Bundled Skills \(`skills/\*/SKILL\.md`\)$"),
        "## {skill_count} Bundled Skills (`skills/*/SKILL.md`)",
    ),
    (
        "llms.live_scripts_count",
        re.compile(r"- \*\*Live Scripts \(`\d+` `scripts/\*\.py` modules\):\*\*"),
        "- **Live Scripts (`{script_count}` `scripts/*.py` modules):**",
    ),
    (
        "llms.gear_default",
        re.compile(r"\(`show\|set eco\|cruise\|high\|overdrive`, default `[^`]+`\)"),
        "(`show|set eco|cruise|high|overdrive`, default `{gear_default}`)",
    ),
    (
        "llms.pcp_rotation_compactions",
        re.compile(r"at `pcp_rotation_compactions: \d+`"),
        "at `pcp_rotation_compactions: {pcp_rotation_compactions}`",
    ),
)


_PLACEHOLDER_LEAK_GUARD_DOCS: frozenset[str] = frozenset(
    {
        "README.md",
        "llms.txt",
        "docs/ARCHITECTURE.md",
        "docs/CAPABILITIES-AND-ROADMAP.md",
        "docs/ROADMAP.md",
        "docs/AGENT-SETUP.md",
    }
)
_PLACEHOLDER_LEAK_RE = re.compile(r"\[(GAP|FALLBACK|PLACEHOLDER)\]")


def _check_anti_theater_invariants(
    rel_path: str,
    norm: str,
    facts: dict[str, Any],
    *,
    covered_lines: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Fail-closed anti-theater checks for stale wheel URLs and live PCP matrix drift.

    Skips lines already covered by autogen blocks or ``version_replacements`` so
    monotonic additive PCP growth stays advisory in default feature-PR parity
    while still failing closed in ``sync_living_docs.py --check`` and ``--strict``.
    """
    mismatches: list[dict[str, Any]] = []
    version = str(facts["version"])
    expected_levels = int(facts["level_count"])
    expected_roles = int(facts["role_count"])
    skip_lines = covered_lines or set()

    in_fence = False
    in_autogen = False
    for line_no, raw_line in enumerate(norm.splitlines(), start=1):
        stripped = raw_line.lstrip()
        if re.match(r"^<!--\s*FRACTALPUS:AUTOGEN(?::[A-Z0-9_]+)?:START\b", stripped):
            in_autogen = True
        if stripped.startswith(("```", "~~~")):
            in_fence = not in_fence
            continue

        # 1. Stale or mismatched release wheel URLs (even inside quickstart fenced code blocks).
        for wheel_m in _WHEEL_URL_VERSION_RE.finditer(raw_line):
            tag_ver = wheel_m.group("tag_ver")
            whl_ver = wheel_m.group("whl_ver")
            if tag_ver != version or whl_ver != version:
                mismatches.append(
                    _make_mismatch(
                        rel_path,
                        "anti_theater.stale_wheel_url",
                        line_no,
                        wheel_m.group(0)[:160],
                        f"releases/download/v{version}/fractalpus-{version}-py3-none-any.whl",
                        f"Stale release wheel URL in {rel_path}; must match v{version}.",
                    )
                )

        # 1b. Generated-doc placeholder leak guard (outside fenced code blocks).
        if not in_fence and rel_path in _PLACEHOLDER_LEAK_GUARD_DOCS:
            for ph_m in _PLACEHOLDER_LEAK_RE.finditer(raw_line):
                mismatches.append(
                    _make_mismatch(
                        rel_path,
                        "anti_theater.placeholder_leak",
                        line_no,
                        ph_m.group(0),
                        "no leaked doc-generation placeholder marker",
                        (
                            f"Leaked internal doc-generation marker {ph_m.group(0)} in "
                            f"{rel_path}:{line_no}. Replace with real content or remove before regenerating."
                        ),
                    )
                )

        if re.match(r"^<!--\s*FRACTALPUS:AUTOGEN(?::[A-Z0-9_]+)?:END\b", stripped):
            in_autogen = False
            continue

        if in_fence or in_autogen or line_no in skip_lines:
            continue

        # 2. Dynamic PCP matrix drift (compare claimed LxR against live pcp/levels x pcp/roles).
        seen_spans: set[tuple[int, int]] = set()
        for pat in _PCP_MATRIX_CLAIM_RES:
            for pcp_m in pat.finditer(raw_line):
                lvl_span = (pcp_m.start("levels"), pcp_m.end("roles"))
                if lvl_span in seen_spans:
                    continue
                seen_spans.add(lvl_span)
                prefix = raw_line[: pcp_m.start("levels")]
                if _PCP_HISTORICAL_PREFIX_RE.search(prefix):
                    continue
                claimed_l = int(pcp_m.group("levels"))
                claimed_r = int(pcp_m.group("roles"))
                if (claimed_l, claimed_r) != (expected_levels, expected_roles):
                    matched_text = pcp_m.group(0)
                    rel_l_s = pcp_m.start("levels") - pcp_m.start()
                    rel_l_e = pcp_m.end("levels") - pcp_m.start()
                    rel_r_s = pcp_m.start("roles") - pcp_m.start()
                    rel_r_e = pcp_m.end("roles") - pcp_m.start()
                    expected_text = (
                        matched_text[:rel_l_s]
                        + str(expected_levels)
                        + matched_text[rel_l_e:rel_r_s]
                        + str(expected_roles)
                        + matched_text[rel_r_e:]
                    )
                    mismatches.append(
                        _make_mismatch(
                            rel_path,
                            "version_replacement.pcp_matrix_drift",
                            line_no,
                            matched_text[:160],
                            expected_text[:160],
                            (
                                f"Stale PCP matrix claim ({claimed_l}x{claimed_r}) in {rel_path}; "
                                f"live pcp/levels x pcp/roles is {expected_levels}x{expected_roles}."
                            ),
                        )
                    )
    return mismatches


def _apply_doc_rewrites(
    text: str,
    doc_spec: dict[str, Any],
    facts: dict[str, Any],
) -> tuple[str, list[dict[str, Any]]]:
    """Apply safe deterministic rewrites to a single doc in memory."""
    rel_path = str(doc_spec["path"])
    version = facts["version"]
    fmt_vars = {
        "version": version,
        "cli_count": facts["cli_count"],
        "role_count": facts["role_count"],
        "skill_count": facts["skill_count"],
        "script_count": facts["script_count"],
        "fractalpus_py_modules_count": facts.get("fractalpus_py_modules_count", 0),
        "blood_crate_count": facts.get("blood_crate_count", 0),
        "level_count": facts["level_count"],
        "pcp_pair_count": int(facts["level_count"]) * int(facts["role_count"]),
        "gear_default": facts.get("gear_default", "cruise"),
        "pcp_rotation_compactions": facts.get("pcp_rotation_compactions", 1),
    }
    updated = _normalize_newlines(text)
    structural_errors: list[dict[str, Any]] = []

    if rel_path == "llms.txt":
        for _spec_id, dyn_re, dyn_tmpl in _LLMS_DYNAMIC_SYNC_SPECS:
            expected_val = dyn_tmpl.format(**fmt_vars)
            updated = dyn_re.sub(lambda _m, rep=expected_val: rep, updated)

    header_spec = doc_spec.get("expected_version_header")
    if isinstance(header_spec, dict):
        pat_str = header_spec.get("pattern")
        template = header_spec.get("template")
        if isinstance(pat_str, str) and isinstance(template, str):
            header_re = re.compile(pat_str, re.MULTILINE)
            expected_header = template.format(**fmt_vars)
            header_match = header_re.search(updated)
            if header_match is not None:
                start, end = header_match.span()
                updated = updated[:start] + expected_header + updated[end:]

    replacements = doc_spec.get("version_replacements")
    if isinstance(replacements, list):
        for rep_spec in replacements:
            if not isinstance(rep_spec, dict):
                continue
            pat_str = rep_spec.get("pattern")
            rep_tmpl = rep_spec.get("replacement")
            if not isinstance(pat_str, str) or not isinstance(rep_tmpl, str):
                continue
            rep_re = re.compile(pat_str)
            expected_rep = rep_tmpl.format(**fmt_vars)
            updated = rep_re.sub(lambda _m, rep=expected_rep: rep, updated)

    blocks = doc_spec.get("autogen_blocks")
    if isinstance(blocks, list):
        for block_spec in blocks:
            if not isinstance(block_spec, dict):
                continue
            block_id = str(block_spec.get("id") or "autogen")
            start_marker = str(block_spec.get("start_marker") or "")
            end_marker = str(block_spec.get("end_marker") or "")
            gen_name = str(block_spec.get("generator") or "")
            gen_fn = _GENERATORS.get(gen_name)
            if gen_fn is None:
                structural_errors.append(
                    _make_mismatch(
                        rel_path,
                        f"autogen.{block_id}.unknown_generator",
                        1,
                        gen_name,
                        "registered generator name",
                        f"Fix unknown autogen generator '{gen_name}' in {MANIFEST_REL_PATH}.",
                    )
                )
                continue
            start_re = _compile_marker_pattern(start_marker, block_id)
            end_re = _compile_marker_pattern(end_marker, block_id)
            starts = list(start_re.finditer(updated))
            ends = list(end_re.finditer(updated))
            if len(starts) != 1 or len(ends) != 1 or ends[0].start() < starts[0].end():
                continue
            rendered = _normalize_newlines(gen_fn(facts)).strip("\n")
            start_m, end_m = starts[0], ends[0]
            replacement_block = f"{start_m.group(0)}\n{rendered}\n{end_m.group(0)}"
            updated = updated[: start_m.start()] + replacement_block + updated[end_m.end() :]

    return updated, structural_errors


def _check_doc_content(
    text: str,
    doc_spec: dict[str, Any],
    facts: dict[str, Any],
    truth_patterns: list[tuple[str, re.Pattern[str], str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run all read-only parity and truth-invariant checks on a single doc."""
    rel_path = str(doc_spec["path"])
    version = facts["version"]
    escaped_ver = re.escape(version)
    fmt_vars = {
        "version": version,
        "cli_count": facts["cli_count"],
        "role_count": facts["role_count"],
        "skill_count": facts["skill_count"],
        "script_count": facts["script_count"],
        "fractalpus_py_modules_count": facts.get("fractalpus_py_modules_count", 0),
        "blood_crate_count": facts.get("blood_crate_count", 0),
        "level_count": facts["level_count"],
        "pcp_pair_count": int(facts["level_count"]) * int(facts["role_count"]),
        "gear_default": facts.get("gear_default", "cruise"),
        "pcp_rotation_compactions": facts.get("pcp_rotation_compactions", 1),
    }
    norm = _normalize_newlines(text)
    matches: list[dict[str, Any]] = []
    mismatches: list[dict[str, Any]] = []

    if rel_path == "llms.txt":
        for spec_id, dyn_re, dyn_tmpl in _LLMS_DYNAMIC_SYNC_SPECS:
            expected_val = dyn_tmpl.format(**fmt_vars)
            for dyn_match in dyn_re.finditer(norm):
                line = _line_number_at(norm, dyn_match.start())
                found_val = dyn_match.group(0)
                if found_val == expected_val:
                    matches.append(_make_match(rel_path, spec_id, line, found_val, expected_val))
                else:
                    mismatches.append(
                        _make_mismatch(
                            rel_path,
                            spec_id,
                            line,
                            found_val,
                            expected_val,
                            f"Sync {spec_id} in {rel_path} to match live repo/config SSOT.",
                        )
                    )

    # 1. expected_version_header
    header_spec = doc_spec.get("expected_version_header")
    if isinstance(header_spec, dict):
        pat_str = header_spec.get("pattern")
        template = header_spec.get("template")
        if isinstance(pat_str, str) and isinstance(template, str):
            header_re = re.compile(pat_str, re.MULTILINE)
            expected_header = template.format(**fmt_vars)
            header_match = header_re.search(norm)
            if header_match is None:
                mismatches.append(
                    _make_mismatch(
                        rel_path,
                        "expected_version_header",
                        1,
                        "<missing>",
                        expected_header,
                        f"Add or restore the expected version header in {rel_path}, then run: {REMEDIATION_COMMAND}",
                    )
                )
            else:
                line = _line_number_at(norm, header_match.start())
                found_ver = (
                    header_match.group("version")
                    if "version" in header_re.groupindex
                    else None
                )
                found_line = header_match.group(0)
                if found_ver == version:
                    matches.append(
                        _make_match(rel_path, "expected_version_header", line, found_line, expected_header)
                    )
                else:
                    mismatches.append(
                        _make_mismatch(
                            rel_path,
                            "expected_version_header",
                            line,
                            found_line,
                            expected_header,
                            f"Version header drifted in {rel_path}. Run: {REMEDIATION_COMMAND}",
                        )
                    )

    # 2. version_replacements
    replacement_covered_lines: set[int] = set()
    replacements = doc_spec.get("version_replacements")
    if isinstance(replacements, list):
        for rep_spec in replacements:
            if not isinstance(rep_spec, dict):
                continue
            rule_id = str(rep_spec.get("id") or "version_replacement")
            pat_str = rep_spec.get("pattern")
            rep_tmpl = rep_spec.get("replacement")
            required = bool(rep_spec.get("required", False))
            if not isinstance(pat_str, str) or not isinstance(rep_tmpl, str):
                continue
            rep_re = re.compile(pat_str)
            expected_rep = rep_tmpl.format(**fmt_vars)
            found_any = list(rep_re.finditer(norm))
            if not found_any:
                if required:
                    mismatches.append(
                        _make_mismatch(
                            rel_path,
                            f"version_replacement.{rule_id}",
                            1,
                            "<missing>",
                            expected_rep,
                            f"Required versioned pattern '{rule_id}' missing in {rel_path}. Run: {REMEDIATION_COMMAND}",
                        )
                    )
                continue
            for m in found_any:
                line = _line_number_at(norm, m.start())
                replacement_covered_lines.add(line)
                found_txt = m.group(0)
                if found_txt == expected_rep:
                    matches.append(
                        _make_match(rel_path, f"version_replacement.{rule_id}", line, found_txt, expected_rep)
                    )
                else:
                    mismatches.append(
                        _make_mismatch(
                            rel_path,
                            f"version_replacement.{rule_id}",
                            line,
                            found_txt,
                            expected_rep,
                            f"Stale versioned text for '{rule_id}' in {rel_path}. Run: {REMEDIATION_COMMAND}",
                        )
                    )

    # 3. autogen_blocks
    blocks = doc_spec.get("autogen_blocks")
    if isinstance(blocks, list):
        for block_spec in blocks:
            if not isinstance(block_spec, dict):
                continue
            block_id = str(block_spec.get("id") or "autogen")
            start_marker = str(block_spec.get("start_marker") or "")
            end_marker = str(block_spec.get("end_marker") or "")
            gen_name = str(block_spec.get("generator") or "")
            block_required = bool(block_spec.get("required", True))
            gen_fn = _GENERATORS.get(gen_name)
            if gen_fn is None:
                mismatches.append(
                    _make_mismatch(
                        rel_path,
                        f"autogen.{block_id}",
                        1,
                        gen_name,
                        "registered generator name",
                        f"Fix unknown autogen generator '{gen_name}' in {MANIFEST_REL_PATH}. Run: {REMEDIATION_COMMAND}",
                    )
                )
                continue

            start_re = _compile_marker_pattern(start_marker, block_id)
            end_re = _compile_marker_pattern(end_marker, block_id)
            starts = list(start_re.finditer(norm))
            ends = list(end_re.finditer(norm))
            if not starts and not ends and not block_required:
                continue
            if not starts:
                mismatches.append(
                    _make_mismatch(
                        rel_path,
                        f"autogen.{block_id}.missing_start_marker",
                        1,
                        "<missing>",
                        start_marker,
                        f"Restore missing start marker {start_marker!r} in {rel_path}, then run: {REMEDIATION_COMMAND}",
                    )
                )
                continue
            if len(starts) > 1:
                dup_line = _line_number_at(norm, starts[1].start())
                mismatches.append(
                    _make_mismatch(
                        rel_path,
                        f"autogen.{block_id}.duplicate_start_marker",
                        dup_line,
                        f"{len(starts)} occurrences",
                        "1 occurrence",
                        f"Remove duplicate start marker {start_marker!r} in {rel_path}, then run: {REMEDIATION_COMMAND}",
                    )
                )
                continue
            if not ends:
                mismatches.append(
                    _make_mismatch(
                        rel_path,
                        f"autogen.{block_id}.missing_end_marker",
                        1,
                        "<missing>",
                        end_marker,
                        f"Restore missing end marker {end_marker!r} in {rel_path}, then run: {REMEDIATION_COMMAND}",
                    )
                )
                continue
            if len(ends) > 1:
                dup_line = _line_number_at(norm, ends[1].start())
                mismatches.append(
                    _make_mismatch(
                        rel_path,
                        f"autogen.{block_id}.duplicate_end_marker",
                        dup_line,
                        f"{len(ends)} occurrences",
                        "1 occurrence",
                        f"Remove duplicate end marker {end_marker!r} in {rel_path}, then run: {REMEDIATION_COMMAND}",
                    )
                )
                continue
            start_m, end_m = starts[0], ends[0]
            if end_m.start() < start_m.end():
                inv_line = _line_number_at(norm, end_m.start())
                mismatches.append(
                    _make_mismatch(
                        rel_path,
                        f"autogen.{block_id}.inverted_markers",
                        inv_line,
                        f"{end_marker} before {start_marker}",
                        f"{start_marker} before {end_marker}",
                        f"Fix inverted autogen markers in {rel_path}, then run: {REMEDIATION_COMMAND}",
                    )
                )
                continue

            line = _line_number_at(norm, start_m.start())
            inner_actual = norm[start_m.end() : end_m.start()].strip("\n")
            inner_expected = _normalize_newlines(gen_fn(facts)).strip("\n")
            if inner_actual == inner_expected:
                matches.append(
                    _make_match(
                        rel_path,
                        f"autogen.{block_id}",
                        line,
                        f"synced ({len(inner_actual)} chars)",
                        f"synced ({len(inner_expected)} chars)",
                    )
                )
            else:
                first_diff_line = line
                actual_lines = inner_actual.splitlines()
                expected_lines = inner_expected.splitlines()
                for idx in range(max(len(actual_lines), len(expected_lines))):
                    a_line = actual_lines[idx] if idx < len(actual_lines) else "<EOF>"
                    e_line = expected_lines[idx] if idx < len(expected_lines) else "<EOF>"
                    if a_line != e_line:
                        first_diff_line = line + 1 + idx
                        found_snippet = a_line[:160]
                        expected_snippet = e_line[:160]
                        break
                else:
                    found_snippet = f"{len(inner_actual)} chars"
                    expected_snippet = f"{len(inner_expected)} chars"
                mismatch = _make_mismatch(
                    rel_path,
                    f"autogen.{block_id}",
                    first_diff_line,
                    found_snippet,
                    expected_snippet,
                    f"Autogen block '{block_id}' drifted in {rel_path}. Run: {REMEDIATION_COMMAND}",
                )
                mismatch["_actual_block"] = inner_actual
                mismatch["_expected_block"] = inner_expected
                mismatches.append(mismatch)

    # 4. forbidden_stale_live_headings
    stale_specs = doc_spec.get("forbidden_stale_live_headings")
    if isinstance(stale_specs, list):
        for stale_spec in stale_specs:
            if not isinstance(stale_spec, dict):
                continue
            rule_id = str(stale_spec.get("id") or "stale_live_heading")
            raw_pat = stale_spec.get("pattern")
            reason = str(stale_spec.get("reason") or "Stale live-version heading detected.")
            if not isinstance(raw_pat, str) or not raw_pat:
                continue
            interpolated = raw_pat.replace("{version}", escaped_ver)
            stale_re = re.compile(interpolated)
            for m in stale_re.finditer(norm):
                line = _line_number_at(norm, m.start())
                mismatches.append(
                    _make_mismatch(
                        rel_path,
                        f"stale_heading.{rule_id}",
                        line,
                        m.group(0)[:160],
                        f"no stale heading (current v{version})",
                        f"{reason} Run: {REMEDIATION_COMMAND}",
                    )
                )

    # 5. truth_invariants.forbidden_phrases
    for rule_id, pat, reason in truth_patterns:
        scoped_docs = _SCOPED_TRUTH_FORBIDDEN_DOCS.get(rule_id)
        if scoped_docs is not None and rel_path not in scoped_docs:
            continue
        for m in pat.finditer(norm):
            line = _line_number_at(norm, m.start())
            mismatches.append(
                _make_mismatch(
                    rel_path,
                    f"truth_invariant.{rule_id}",
                    line,
                    m.group(0)[:160],
                    "forbidden phrase absent",
                    f"{reason} Fix {rel_path} and run: {REMEDIATION_COMMAND}",
                )
            )

    # 6. Dynamic anti-theater checks (stale release wheel URLs & PCP matrix drift)
    mismatches.extend(
        _check_anti_theater_invariants(
            rel_path,
            norm,
            facts,
            covered_lines=replacement_covered_lines,
        )
    )

    return matches, mismatches


def sync_living_docs(
    repo_root: Path,
    *,
    write: bool = False,
    expected_version: str | None = None,
) -> dict[str, Any]:
    """Check or atomically rewrite all living docs declared in ``docs/LIVING_DOCS_MANIFEST.json``."""
    root = Path(repo_root).resolve()
    mode = "write" if write else "check"
    resolved_ver = _normalize_version(expected_version) if expected_version else ""

    try:
        manifest = load_manifest(root)
        facts = collect_canonical_facts(root, expected_version=expected_version)
        resolved_ver = facts["version"]
        truth_patterns = _load_truth_patterns(manifest)
    except Exception as exc:
        return {
            "status": "error",
            "exit_code": 1,
            "mode": mode,
            "expected_version": resolved_ver,
            "remediation": REMEDIATION_COMMAND,
            "manifest_path": MANIFEST_REL_PATH,
            "docs_checked": [],
            "updated_files": [],
            "matches": [],
            "mismatches": [
                _make_mismatch(
                    MANIFEST_REL_PATH,
                    "manifest_or_facts_error",
                    1,
                    str(exc),
                    "valid manifest and canonical facts",
                    f"Fix {MANIFEST_REL_PATH} or pyproject.toml, then run: {REMEDIATION_COMMAND}",
                )
            ],
        }

    docs_checked: list[str] = []
    updated_files: list[str] = []
    all_matches: list[dict[str, Any]] = []
    all_mismatches: list[dict[str, Any]] = []

    for doc_spec in manifest["docs"]:
        if not isinstance(doc_spec, dict) or not isinstance(doc_spec.get("path"), str):
            all_mismatches.append(
                _make_mismatch(
                    MANIFEST_REL_PATH,
                    "invalid_doc_entry",
                    1,
                    repr(doc_spec)[:120],
                    "object with string 'path'",
                    f"Fix doc entry in {MANIFEST_REL_PATH}, then run: {REMEDIATION_COMMAND}",
                )
            )
            continue

        rel_path = doc_spec["path"]
        required = bool(doc_spec.get("required", True))
        docs_checked.append(rel_path)
        doc_path = root / rel_path

        if not doc_path.is_file():
            if required:
                all_mismatches.append(
                    _make_mismatch(
                        rel_path,
                        "missing_doc",
                        1,
                        "<missing>",
                        rel_path,
                        f"Restore required living doc {rel_path}, then run: {REMEDIATION_COMMAND}",
                    )
                )
            continue

        try:
            raw_bytes = doc_path.read_bytes()
            original_text = raw_bytes.decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            all_mismatches.append(
                _make_mismatch(
                    rel_path,
                    "read_error",
                    1,
                    str(exc),
                    "readable UTF-8 file",
                    f"Fix encoding/permissions on {rel_path}, then run: {REMEDIATION_COMMAND}",
                )
            )
            continue

        active_text = original_text
        if write:
            rewritten, structural_errors = _apply_doc_rewrites(original_text, doc_spec, facts)
            all_mismatches.extend(structural_errors)
            if rewritten.encode("utf-8") != raw_bytes:
                _atomic_write_lf(doc_path, rewritten)
                updated_files.append(rel_path)
            active_text = rewritten

        doc_matches, doc_mismatches = _check_doc_content(
            active_text,
            doc_spec,
            facts,
            truth_patterns,
        )
        all_matches.extend(doc_matches)
        all_mismatches.extend(doc_mismatches)

    ok = len(all_mismatches) == 0
    return {
        "status": "ok" if ok else "drift",
        "exit_code": 0 if ok else 1,
        "mode": mode,
        "expected_version": resolved_ver,
        "remediation": REMEDIATION_COMMAND,
        "manifest_path": MANIFEST_REL_PATH,
        "docs_checked": docs_checked,
        "updated_files": updated_files,
        "matches": all_matches,
        "mismatches": all_mismatches,
    }


def check_living_docs(
    repo_root: Path,
    *,
    expected_version: str | None = None,
) -> dict[str, Any]:
    """Read-only wrapper verifying living docs match canonical facts and invariants."""
    return sync_living_docs(repo_root, write=False, expected_version=expected_version)


def _default_repo_root() -> Path:
    candidate = Path(__file__).resolve().parent.parent
    if (candidate / "pyproject.toml").is_file():
        return candidate
    return Path.cwd().resolve()


def build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Deterministic living-docs generator and fail-closed drift checker."
    )
    mode_group = parser.add_mutually_exclusive_group()
    mode_group.add_argument(
        "--write",
        action="store_true",
        help="Atomically regenerate headers, versioned lines, and autogen blocks (UTF-8 LF).",
    )
    mode_group.add_argument(
        "--check",
        action="store_true",
        help="Read-only drift verification (default).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit machine-readable JSON result to stdout.",
    )
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=None,
        help="Repository root directory (defaults to repo containing scripts/).",
    )
    parser.add_argument(
        "--expected-version",
        type=str,
        default=None,
        help="Optional SemVer override (defaults to pyproject.toml).",
    )
    return parser


def _format_text_report(result: dict[str, Any]) -> str:
    lines = [
        f"living-docs sync: status={result['status']} mode={result['mode']} "
        f"version=v{result['expected_version']} docs={len(result['docs_checked'])} "
        f"updated={len(result['updated_files'])} matches={len(result['matches'])} "
        f"mismatches={len(result['mismatches'])}"
    ]
    for path in result["updated_files"]:
        lines.append(f"  UPDATED: {path}")
    for err in result["mismatches"]:
        lines.append(
            f"  DRIFT {err['file']}:{err['line']} [{err['label']}] "
            f"found={err['found']!r} expected={err['expected']!r} | {err['hint']}"
        )
    return "\n".join(lines) + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = build_arg_parser()
    args = parser.parse_args(argv)
    repo_root = args.repo_root.resolve() if args.repo_root is not None else _default_repo_root()
    result = sync_living_docs(
        repo_root,
        write=bool(args.write),
        expected_version=args.expected_version,
    )
    if args.json:
        public_result = dict(result)
        public_result["mismatches"] = [
            {k: v for k, v in item.items() if not str(k).startswith("_")}
            if isinstance(item, dict)
            else item
            for item in result.get("mismatches", [])
        ]
        sys.stdout.write(json.dumps(public_result, indent=2) + "\n")
    else:
        sys.stdout.write(_format_text_report(result))
    return int(result["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
