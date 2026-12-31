"""System-0 (S0) deterministic factual extractor and exact lexical/structural checker.

Pure Python 3.10+ standard library, zero network calls, zero ``sys.path``
mutations, and zero bare ``scripts`` imports. Semantic doc-truth checks belong
to System-1 (Jev) — this module handles only exact factual extraction,
autogen rendering, version/header/marker parity, anti-theater invariants
(release wheel URL version equality and live PCP matrix counts), and optional
manifest-declared ``truth_invariants.forbidden_phrases`` patterns.
"""

from __future__ import annotations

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

_FALLBACK_MODEL_L0 = "gemini-4-neon-xhigh"
_FALLBACK_MODEL_L1 = "gemini-4-neon-medium"
_FALLBACK_MODEL_L2 = "gemini-helium-high"
_FALLBACK_MODEL_L3 = "gemini-helium-medium"
_FALLBACK_MODEL_WORKER = "gemini-helium-low"
_FALLBACK_MODEL_PEER_SNIPER = "gpt-6.3-astra"

_FALLBACK_MODELS: dict[str, Any] = {
    "l0": _FALLBACK_MODEL_L0,
    "l1": _FALLBACK_MODEL_L1,
    "l2": _FALLBACK_MODEL_L2,
    "l3": _FALLBACK_MODEL_L3,
    "l3_subagent": _FALLBACK_MODEL_WORKER,
    "worker": _FALLBACK_MODEL_WORKER,
    "subagent": _FALLBACK_MODEL_WORKER,
    "peer_sniper": _FALLBACK_MODEL_PEER_SNIPER,
    "peer_sniper_enabled": False,
    "role_overrides": {},
}

_DEFAULT_BANNED_MODELS_UNIVERSAL: tuple[str, ...] = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
)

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
_VOLATILE_MODULE_COUNT_SPEC_IDS: frozenset[str] = frozenset(
    {
        "llms.live_scripts_count",
    }
)
_VOLATILE_MODULE_COUNT_RES: tuple[tuple[re.Pattern[str], str], ...] = (
    (
        re.compile(r"`\d+`\s+`fractalpus/`\s+Python\s+modules"),
        "`<N>` `fractalpus/` Python modules",
    ),
    (
        re.compile(r"`\d+`\s+scripts\b"),
        "`<N>` scripts",
    ),
    (
        re.compile(r"\|\s*\*\*Live Scripts\*\*\s*\|\s*`\d+`\s*\|\s*`scripts/\*\.py`\s*\|"),
        "| **Live Scripts** | `<N>` | `scripts/*.py` |",
    ),
)


def _normalize_volatile_module_counts(text: str) -> str:
    """Normalize volatile exact `.py` module/script count literals for `--check` comparisons.

    Exact total `.py` file counts churn on every parallel PR under `#unlimited`
    swarms (Amdahl serialization bottleneck). `--write` still refreshes exact
    counts for releases, while `--check` treats pure module-count drift as
    non-blocking advisory without weakening version/CLI/skill/role/marker checks.
    """
    normalized = text
    for pat, replacement in _VOLATILE_MODULE_COUNT_RES:
        normalized = pat.sub(replacement, normalized)
    return normalized


def _model_default(facts: dict[str, Any], tier: str) -> str:
    models = facts.get("models") or {}
    val = models.get(tier)
    if isinstance(val, str) and val.strip():
        return val.strip()
    return str(_FALLBACK_MODELS.get(tier, ""))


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

        for sub_node in ast.walk(tree):
            if not isinstance(sub_node, ast.Call):
                continue
            func = sub_node.func
            func_name = (
                func.id
                if isinstance(func, ast.Name)
                else (func.attr if isinstance(func, ast.Attribute) else "")
            )
            if func_name not in ("CommandSpec", "register_cli_cell", "register_command"):
                continue
            cmd_val: str | None = None
            if (
                sub_node.args
                and isinstance(sub_node.args[0], ast.Constant)
                and isinstance(sub_node.args[0].value, str)
            ):
                cmd_val = sub_node.args[0].value
            else:
                for kw in sub_node.keywords:
                    if (
                        kw.arg == "name"
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                    ):
                        cmd_val = kw.value.value
                        break
            if cmd_val and not cmd_val.startswith("_"):
                commands.add(cmd_val)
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
            return [
                elt.value.strip()
                for elt in node.elts
                if isinstance(elt, ast.Constant) and isinstance(elt.value, str) and elt.value.strip()
            ]
        if isinstance(node, ast.Dict):
            return [
                k.value.strip()
                for k in node.keys
                if isinstance(k, ast.Constant) and isinstance(k.value, str) and k.value.strip()
            ]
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


_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)
_DISABLE_SLASH_CMD_RE = re.compile(
    r"^disable-slash-command\s*:\s*([^#\r\n]*)",
    re.MULTILINE | re.IGNORECASE,
)


def _skill_disables_slash_command(skill_md: Path) -> bool:
    """Return True when a SKILL.md YAML frontmatter sets ``disable-slash-command: true``."""
    try:
        text = skill_md.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return False
    fm_match = _FRONTMATTER_RE.match(text)
    if fm_match is None:
        return False
    key_match = _DISABLE_SLASH_CMD_RE.search(fm_match.group(1))
    if key_match is None:
        return False
    raw_val = key_match.group(1).strip().strip('"').strip("'").lower()
    return raw_val in {"true", "yes", "on", "1"}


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


def _collect_user_invocable_skills(repo_root: Path) -> tuple[list[str], int]:
    """Collect bundled skills visible in the human ``/`` slash-command picker."""
    skills_dir = repo_root / "skills"
    if not skills_dir.is_dir():
        return [], 0
    visible = sorted(
        entry.name
        for entry in skills_dir.iterdir()
        if entry.is_dir()
        and (entry / "SKILL.md").is_file()
        and not _skill_disables_slash_command(entry / "SKILL.md")
    )
    return visible, len(visible)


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
        "models": dict(_FALLBACK_MODELS),
        "banned_models_universal": list(_DEFAULT_BANNED_MODELS_UNIVERSAL),
        "gears": {},
        "topology": {
            "max_parallel_l1": None,
            "max_parallel_l2_per_l1": None,
            "max_workers_per_l2": None,
            "max_parallel_l3_per_l2": None,
            "max_subagents_per_l3": None,
            "l2_enforce_mode": "strict",
            "l2_direct_edit_soft_limit": 0,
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

    topo_cfg = data.get("topology")
    topo_out = dict(defaults["topology"])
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
    defaults["topology"] = topo_out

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


def _default_repo_root() -> Path:
    candidate = Path(__file__).resolve().parent.parent.parent
    if (candidate / "pyproject.toml").is_file():
        return candidate
    return Path.cwd().resolve()


def _load_fractalpus_submodule(repo_root: Path, attr: str) -> Any | None:
    """Load ``fractalpus.<attr>`` strictly from ``repo_root`` (or module's repo root).

    Never accepts a stale editable-install module from a different checkout.
    """
    pkg_repo_root = Path(__file__).resolve().parent.parent.parent
    for base in (repo_root, pkg_repo_root):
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

    def _v400_state() -> str:
        if ver_tuple == (4, 0, 0):
            return "**Shipped (Current)**"
        if ver_tuple > (4, 0, 0):
            return "Shipped"
        return "Planned"

    def _v500_state() -> str:
        if ver_tuple == (5, 0, 0):
            return "**Shipped (Current)**"
        if ver_tuple > (5, 0, 0):
            return "Shipped"
        if ver_tuple >= (3, 9, 5):
            return "In Flight"
        return "Planned"

    peer_sniper_enabled = bool((facts.get("models") or {}).get("peer_sniper_enabled", False))
    peer_sniper_status = "enabled by default" if peer_sniper_enabled else "disabled by default; opt-in only"
    shift_budgets = facts.get("shift_budgets") if isinstance(facts.get("shift_budgets"), dict) else {}
    yellow_turns = int(facts.get("shift_l0_yellow_turns", shift_budgets.get("yellow_turns", 150)))
    red_turns = int(facts.get("shift_l0_red_turns", shift_budgets.get("red_turns", 175)))
    yellow_steps = int(shift_budgets.get("yellow_steps", 900))
    red_steps = int(shift_budgets.get("red_steps", 1050))
    pcp_rotations = int(facts.get("pcp_rotation_compactions", shift_budgets.get("pcp_rotation_compactions", 1)))
    banned_universal = facts.get("banned_models_universal") or list(_DEFAULT_BANNED_MODELS_UNIVERSAL)
    banned_str = ", ".join(f"`{item}`" for item in banned_universal)

    rows = []
    if ver_tuple < (4, 0, 0):
        rows.append(
            (
                f"**`v{ver}`**",
                "Current Release Baseline",
                "**Shipped (Current)**",
                f"Active `v{ver}` baseline (`{cli_count}` CLI commands, `{role_count}` PCP roles, `{skill_count}` skills, `{blood_crate_count}` native Blood crates).",
            )
        )
    rows.extend([
        (
            "**`v4.0.0`**",
            '"FOOM" (Full Octopus Online Moment)',
            _v400_state(),
            f"Unified `{blood_crate_count}`-crate 3-OS `fractalpus-native` static binary with SHA-256 verification and fail-closed Python fallback, Living MCP workspace targeting (`roots/list`), 3-Layer Anti-Brick Shield (`python -I -S -B` hook isolation canary, atomic A/B rollback, watchdog), silent `CREATE_NO_WINDOW` Windows subprocesses, and Real-RSI closed-loop evaluator cure.",
        ),
        (
            "**`v5.0.0`**",
            '"Sovereign Yin-Yang Native-First"',
            _v500_state(),
            "Pragmatic 3-Substrate architecture (Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-ghost-hands/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`). Per `docs/FOOM_RECEIPT.md`: `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED** (12-cluster live holdout **FALSIFIED**, `e < 20`).",
        ),
    ])
    if (4, 0, 0) < ver_tuple < (5, 0, 0) or ver_tuple > (5, 0, 0):
        rows.append(
            (
                f"**`v{ver}`**",
                "3-OS Native Ghost Hands & Gen-2 Release Baseline",
                "**Shipped (Current)**",
                f"Active `v{ver}` baseline (`{cli_count}` CLI commands, `{role_count}` PCP roles, `{skill_count}` skills, `{blood_crate_count}` native Blood crates; 3-OS native Ghost Hands; config-driven model tiers in `fractalpus.config.json`, coupling-based 1-hop sniper fast path).",
            )
        )
    rows.extend([
        (
            "**`v6.5.0`**",
            "Autonomic Self-Driving Loop",
            "Planned",
            "Closed-loop autonomous wave execution, self-healing CI and merge-train v2, adaptive gear transmission, non-intrusive child milestones, and zero-babysitting shift rotations.",
        ),
        (
            "**`v6.6.0`**",
            "Ghost Hands Unleashed (1,000+ Hz)",
            "Planned",
            "Ultra-low-latency 3-OS native desktop and browser perception/actuation at 1,000+ Hz, hardware-accelerated capture, multimodal visual/audio QA gates, and hyper-parallel isolated session lanes.",
        ),
        (
            "**`v6.7.0`**",
            "Multi-Repo Federation & Adoption",
            "Planned",
            "Consent-gated Domain-Pack Federated Tablets, cross-repo wave coordination, Hardware/Build Resource Leases (`gpu-render` / compiler locks), and frictionless org onboarding.",
        ),
        (
            "**`v7.0.0`**",
            "Pure-Blood S0 `<50ms` Core",
            "Planned",
            "Full native Blood System-0 kernel and hook cutover targeting `<50ms` deterministic latency, typed cross-lane schema contracts, and zero-overhead local verification.",
        ),
    ])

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
        f'    V4X["v4.x: FOOM - {blood_crate_count} Blood Crates, Anti-Brick Shield and Living MCP ({repo})"]',
        '    V50["v5.0: Pragmatic 3-Substrate (Python + Blood + Rust Ghost Hands)"]',
        f'    VCUR["v{ver}: 3-OS Native Ghost Hands & Gen-2 Baseline"]',
        '    V65["v6.5.0: Autonomic Self-Driving Loop"]',
        '    V66["v6.6.0: Ghost Hands Unleashed (1,000+ Hz)"]',
        '    V67["v6.7.0: Multi-Repo Federation & Adoption"]',
        '    V70["v7.0.0: Pure-Blood S0 <50ms Core"]',
        "",
        "    V4X --> V50",
        "    V50 --> VCUR",
        "    VCUR --> V65",
        "    V65 --> V66",
        "    V66 --> V67",
        "    V67 --> V70",
        "```",
        "",
        "## Active Strategic Epics & Offline Provenance",
        "",
        f"- **`v4.x` — \"FOOM\" ({_v400_state().replace('**', '')}):** Unified `{blood_crate_count}`-crate 3-OS `fractalpus-native` static binary (`v0.0.23`, SHA-256 verified via `scripts/dual_mode_dispatch.py`, Pareto verdict gating via `fractalpus/native_cutover/dispatcher.py` + `oracle_gate.py`, fail-closed Python fallback), Living MCP Server (`roots/list`), silent `CREATE_NO_WINDOW` Windows subprocesses, 3-Layer Anti-Brick Shield, Sharded CoS Pool, and Real-RSI evaluator cure.",
        f"- **`v5.0` — \"Sovereign Yin-Yang Native-First\" ({_v500_state().replace('**', '')}):** Pragmatic 3-Substrate architecture (Python orchestrator + native Blood hooks/kernel with subtractive parity cutover + Rust `crates/fractalpus-ghost-hands/` for Win32/DXGI; experimental Mojo losslessly archived at git tag `archive/experimental-mojo`). Honesty Ladder (`docs/FOOM_RECEIPT.md`): `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED** (12-cluster live holdout **FALSIFIED**, `e < 20`).",
        "- **Unlimited Parallelism (`#unlimited` / `null` default):** Zero arbitrary slot caps across all orchestration tiers (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`); bounded only by disjoint ownership and host resources.",
        "- **Coupling & Risk-Based Intelligence Routing:** Topology selection (1-hop sniper fast path vs. strict 4-tier `L0 -> L1 -> L2 -> L3 -> /swarm`) is decided by task coupling, blast radius, and risk — never by arbitrary integer file-count cutoffs.",
        "- **Hosted `jev-1.16.0` API vs `$0` Local Deterministic Tiers:** `jev-1.16.0` runs via the hosted HTTPS API (`https://api.typesafe.ai`, strictly optional with deterministic offline parity). Only local deterministic tiers (UIA, DXGI, DOM, SmartScripts) execute at `$0` local.",
        "- **Hard Privacy Rail (Project Ghost Hands):** Real desktop and browser captures stay strictly local and private; the public repository contains approved synthetic artwork and sanitized SVGs only.",
        f"- **Offline Deterministic CI Parity (`{repo}`):** Synced offline with zero network calls via `{REMEDIATION_COMMAND}`.",
        "",
        "## Authoritative Runtime Defaults ([`fractalpus.config.json`](../fractalpus.config.json))",
        "",
        f"- **Model Defaults:** Resolved from [`fractalpus.config.json`](../fractalpus.config.json) (`models.l0`, `models.l1`, `models.l2`, `models.l3`, `models.l3_subagent` / `models.worker` / `models.subagent`; `models.peer_sniper` {peer_sniper_status}).",
        "- **Topology Routing:** Intelligence-driven by coupling and blast radius (`#unlimited` / `null` concurrency caps across all tiers; zero file-count heuristics).",
        f"- **Shift Budgets:** `{yellow_turns}/{red_turns}` turns (`{yellow_steps}/{red_steps}` steps); `pcp_rotation_compactions`: `{pcp_rotations}`.",
        f"- **Universal Banned Substrings:** {banned_str}.",
        "- **Pragmatic 3-Substrate Architecture:** Python orchestrator + native Blood hooks/kernel (`fractalpus-native/`) + Rust `crates/fractalpus-ghost-hands/` for Win32/DXGI; experimental Mojo losslessly archived at git tag `archive/experimental-mojo`.",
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
    user_invocable_skills, user_invocable_skill_count = _collect_user_invocable_skills(root)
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
        "user_invocable_skills": user_invocable_skills,
        "user_invocable_skill_count": user_invocable_skill_count,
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
        "models": config_defaults["models"],
        "banned_models_universal": config_defaults["banned_models_universal"],
        "gears": config_defaults["gears"],
        "topology": config_defaults["topology"],
        "shift_budgets": config_defaults["shift_budgets"],
        "repo_root": str(repo_root),
    }

    facts["roadmap_block"] = _fallback_roadmap_block(version, repo, facts)
    return facts


def _compute_facts_sha256(facts: dict[str, Any]) -> str:
    canonical = {k: v for k, v in facts.items() if k != "repo_root"}
    payload = json.dumps(canonical, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
    return hashlib.sha256(payload.encode("utf-8")).hexdigest()


def diff_s0_facts(
    expected_facts: dict[str, Any],
    actual_facts: dict[str, Any],
    *,
    ignore_keys: tuple[str, ...] = ("repo_root",),
) -> dict[str, Any]:
    """Deterministically diff two S0 fact dictionaries and report exact mismatched keys.

    Pure stdlib, zero network calls. Ignores host-specific keys such as ``repo_root``
    by default so comparisons across checkouts stay reproducible.
    """
    ignored = set(ignore_keys)
    expected_keys = {k for k in expected_facts if k not in ignored}
    actual_keys = {k for k in actual_facts if k not in ignored}

    added: dict[str, Any] = {
        k: actual_facts[k] for k in sorted(actual_keys - expected_keys)
    }
    removed: dict[str, Any] = {
        k: expected_facts[k] for k in sorted(expected_keys - actual_keys)
    }
    changed: dict[str, dict[str, Any]] = {}
    for k in sorted(expected_keys & actual_keys):
        exp_val = expected_facts[k]
        act_val = actual_facts[k]
        if json.dumps(exp_val, sort_keys=True, ensure_ascii=False) != json.dumps(
            act_val, sort_keys=True, ensure_ascii=False
        ):
            changed[k] = {"expected": exp_val, "actual": act_val}

    mismatched_keys = sorted(set(added) | set(removed) | set(changed))
    return {
        "ok": not mismatched_keys,
        "added": added,
        "removed": removed,
        "changed": changed,
        "mismatched_keys": mismatched_keys,
    }


def _render_capabilities_and_roadmap(facts: dict[str, Any]) -> str:
    ver = facts["version"]
    ver_tuple = _parse_version_tuple(ver)
    cli_count = facts["cli_count"]
    role_count = facts["role_count"]
    level_count = facts["level_count"]
    skill_count = facts["skill_count"]
    script_count = facts["script_count"]
    blood_crate_count = int(facts.get("blood_crate_count", 0))
    registered_organs_count = int(facts.get("registered_organs_count", 0))
    l0_y = facts.get("shift_l0_yellow_turns", 150)
    l0_r = facts.get("shift_l0_red_turns", 175)
    sub_y = facts.get("shift_sub_l0_yellow_turns", 150)
    sub_r = facts.get("shift_sub_l0_red_turns", 175)
    auto_tx = "default-ON" if facts.get("gear_auto_transmission", True) else "default-OFF"
    m_l0 = _model_default(facts, "l0")
    m_l1 = _model_default(facts, "l1")
    m_l2 = _model_default(facts, "l2")
    m_l3 = _model_default(facts, "l3")
    m_worker = _model_default(facts, "worker")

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
            "| **3-Layer Anti-Brick Shield** | Pure-stdlib Bucket-A hook law, `python -I -S -B` hook isolation canary (`fractalpus/hook_isolation_canary.py`), atomic A/B plugin staging with auto-rollback, and out-of-band watchdog (`fractalpus/autopilot/daemon_supervisor.py`) (`UNIT_VERIFIED` / `LIVE_VERIFIED` canary). | *\"Run hook isolation diagnostics and verify plugin staging safety.\"* | `python -B -m fractalpus.hook_isolation_canary --plugin-root . --strict --json` |"
        )
    if ver_tuple >= (3, 9, 3):
        m_peer_sniper = _model_default(facts, "peer_sniper")
        lines.append(
            "| **Living MCP Server, C5 Arrival Tablets & Day-0 Awakening** | Zero-dep local MCP stdio server (`roots/list` workspace auto-resolution, unified Octopus tool surface), `<3s` `init --auto` stack profiling, C5 Arrival Tablets, and universal `.ops/capability_ledger.jsonl` telemetry (`LIVE_VERIFIED`). | *\"Start the Living MCP server, profile this repo, or inspect arrival tablets.\"* | `fractalpus mcp serve` / `fractalpus init --auto` |"
        )
        lines.append(
            f"| **Sharded CoS Pool & Dual-Engine Cross-Harness Verification** | Sharded multi-LLM Chief-of-Staff pool (`fractalpus ship-sharded`) with atomic PR leases plus strictly opt-in cross-harness peer review (`codex` / `{m_peer_sniper}`; disabled by default — never blocks users without Codex) and Honesty-Ladder receipts (`LIVE_VERIFIED` opt-in). | *\"Inspect sharded CoS pool leases or run opt-in cross-harness verification.\"* | `fractalpus ship-sharded status` / `fractalpus peer-review run --scope pr` |"
        )
    if ver_tuple >= (3, 6, 0):
        lines.append(
            f"| **Cellular Kernel, Procedural Cerebellum & Live Organ Audit** | Self-registering cellular CLI/bus/organ-probe architecture (`{registered_organs_count}` registered organ probes), Procedural Cerebellum Auto-Compiler, `fractalpus architect` Amdahl Contention Radar, and `fractalpus exorcise` brownfield repo cleanup. | *\"Run the cellular Amdahl scan, organ wiring audit, or exorcise stale drift.\"* | `fractalpus architect` / `fractalpus exorcise` |"
        )
    if ver_tuple >= (3, 5, 0):
        lines.append(
            "| **SmartScripts v2 Hybrid DAG & Frontier Eval Arena** | Deterministic-first SmartScript v2 Hybrid DAG executor, Layer-4 Sleep Autophagy & Entropy Reaper, and 3-Axis Non-Ceiling Frontier Eval Arena with Honesty Ladder receipts. | *\"Run the cellular architecture audit or SmartScripts v2 DAG pipeline.\"* | `fractalpus architect` / `fractalpus script list` |"
        )
    if ver_tuple >= (3, 4, 0):
        lines.append(
            "| **Project Ghost Hands** | 3-tier Windows HDESK + Watchable Virtual Desktops + Dual-Mode Real Chrome/Edge Swarm Bridge + Pragmatic 3-Substrate stack (Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-ghost-hands/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`) + Autonomic Tier A/B policy + **Hard Privacy Rail** (private local captures only; public repo contains approved synthetic artwork/SVGs only). | *\"Drive desktop apps or parallel browsers with Ghost Hands under Tier A/B safety rails.\"* | `fractalpus hands status` |"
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
        "| **Sleep Consolidation & Living Brain Engine** | Auto-graveyard antibody injection, cognitive-trace to `$0` local SmartScript mining, GEPA evolving specialization overlays, watch/shift compaction, and post-release sleep consolidation. | *\"Run sleep consolidation and inspect recent graveyard antibodies.\"* | `fractalpus rsi cycle` / `fractalpus script list` |",
        "| **RepoGraph Co-Change Disjoint Wave Planner & Box-A/Box-Z Tournament** | Incremental AST + co-change wave planner (`0` file overlaps) paired with Box-A/Box-Z speculative patch tournaments for safe parallel execution. | *\"Plan disjoint parallel waves from the RepoGraph co-change index.\"* | `fractalpus status` / `fractalpus capabilities --json` |",
        "| **Auto-Ghost-Hands Visual PR Gate & Offline Replay Lab** | Deterministic-first UI automation (`fractalpus/ghost_hands/`), Rust `crates/fractalpus-ghost-hands/` Win32/DXGI binaries, Playwright visual QA, and offline static `docs/ghost-hands/Fractalpus-Ghost-Hands-Lab.html`. | *\"Run the Ghost Hands visual QA gate or offline replay validator.\"* | `fractalpus hands visual-qa` / `node docs/ghost-hands/check.mjs --self-test` |",
        f"| **Hosted `jev-1.16.0` Auto-Transmission ({auto_tx}) + `$0` Local Deterministic Tiers** | Hosted HTTPS API (`https://api.typesafe.ai`, model `jev-1.16.0`, `gear_state.auto_transmission` {auto_tx}, with deterministic offline parity) for sub-200ms triage and vision; only local deterministic tiers (UIA/DXGI/DOM/SmartScripts) run at `$0` local. See [JEV-SETUP.md]({jev_setup_link}). | *\"Check hosted Jev API configuration or run deterministic offline parity.\"* | `fractalpus jev calibrate` / `fractalpus doctor --json` |",
        "| **Unlimited Parallelism (`#unlimited` / `null` Default)** | Zero arbitrary slot caps across all orchestration tiers (`max_parallel_l1: null`, `max_parallel_l2_per_l1: null`, `max_workers_per_l2: null`, `max_parallel_l3_per_l2: null`, `max_subagents_per_l3: null`). Bounded only by disjoint file ownership and host resources. | *\"Fan out all disjoint specialist slices without artificial slot caps.\"* | `fractalpus capabilities --json` |",
        "| **Strict 4-Tier Parallel Specialists & 1-Hop Sniper Fast Path** | Hierarchical **L0 -> L1 -> L2 -> Mode A L3 -> Native `/swarm`** orchestration with strictly disjoint file ownership and isolated git worktrees, plus a coupling-based 1-hop sniper fast path for isolated/single-subsystem fixes (`#unlimited` — no file-count cap). | *\"Spin up specialist workers on disjoint files, or use a 1-hop sniper for isolated fixes.\"* | `fractalpus dispatch --help` / `fractalpus bus launch-sniper` |",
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
            (4, 0, 0),
            f'- **`v4.x` — "FOOM" (Full Octopus Online Moment)**: Unified `{blood_crate_count}`-crate 3-OS `fractalpus-native` static binary with fail-closed Python fallback, Living MCP workspace targeting, Axis-C Clean Consumer Crucible, silent Windows subprocesses, and Real-RSI closed-loop evaluator cure.',
        ),
        (
            (5, 0, 0),
            '- **`v5.0` — "Sovereign Yin-Yang Native-First"**: Pragmatic 3-Substrate architecture (Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-ghost-hands/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`). Per `docs/FOOM_RECEIPT.md`: `<5ms` native hook latency **PENDING / NOT YET MEASURED**; 24-cluster `#368` holdout **PENDING / NOT YET MEASURED** (12-cluster live holdout **FALSIFIED**, `e < 20`).',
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
    l0_y = facts.get("shift_l0_yellow_turns", 150)
    l0_r = facts.get("shift_l0_red_turns", 175)
    sub_y = facts.get("shift_sub_l0_yellow_turns", 150)
    sub_r = facts.get("shift_sub_l0_red_turns", 175)
    auto_tx = "default-ON" if facts.get("gear_auto_transmission", True) else "default-OFF"
    m_l0 = _model_default(facts, "l0")
    m_l1 = _model_default(facts, "l1")
    m_l2 = _model_default(facts, "l2")
    m_l3 = _model_default(facts, "l3")
    m_worker = _model_default(facts, "worker")
    return (
        f"> **Synced Snapshot (`v{ver}`):** Self-registering Cellular Kernel (`{organs_count}` registered organ probes, Honesty Ladder `LIVE_VERIFIED` receipts via `fractalpus capabilities --verify-live`), "
        f"Dual-Mode Native Blood Core (`{blood_crate_count}` crates in `fractalpus-native/`, pinned Blood `v0.0.23`, fail-closed Python fallback) + **3-Layer Anti-Brick Shield** (`python -I -S -B` hook isolation canary, atomic A/B rollback, watchdog), "
        f"Procedural Cerebellum Auto-Compiler, `fractalpus architect` Amdahl Scan, `fractalpus exorcise`, and config-driven model routing "
        f"(L0 `{m_l0}`, L1 `{m_l1}`, L2 `{m_l2}`, L3 `{m_l3}`, Worker `{m_worker}`) + **Project Ghost Hands** "
        f"(Pragmatic 3-Substrate: Python orchestrator + native Blood hooks/kernel + Rust `crates/fractalpus-ghost-hands/` for Win32/DXGI; experimental Mojo archived at tag `archive/experimental-mojo`; Auto-Ghost-Hands Visual PR Gate, Playwright Visual QA, offline replay lab) + **Hosted `jev-1.16.0` Auto-Transmission** "
        f"(`https://api.typesafe.ai`, {auto_tx}, deterministic offline parity) vs **`$0` local deterministic tiers** (UIA/DXGI/DOM/SmartScripts) + "
        f"**Shift Budgets** (`{sub_y}/{sub_r}` turns sub-L0, `{l0_y}/{l0_r}` turns L0) + **Unlimited Fractal Topology** (`#unlimited` / `null` default caps across all tiers, "
        f"coupling-based 1-hop sniper fast path, `{cli_count}` top-level CLI commands, `{role_count}` core PCP roles, `{skill_count}` bundled skills, "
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
        "| Capability | Summary |",
        "| :--- | :--- |",
        f"| **Native & Python Runtime** | Pure Python 3.10+ control plane with `{blood_crate_count}` native Blood crates (dual-mode parity with fail-closed Python fallback) and optional Rust desktop actuation. |",
        "| **Optional Accelerators** | Optional OpenRouter `:floor` routing, optional hosted `jev-1.16.0` API (`https://api.typesafe.ai`), and optional cross-family Codex peer review — never required and never blocks offline users. |",
        "| **Parallel Worktrees & Handoffs** | Disjoint file ownership across isolated git worktrees, lossless shift handoffs, and hook isolation canaries with atomic A/B plugin staging. |",
        "| **Honest Verification** | Feature branches, green CI, and real end-to-end verification instead of stubs or mock-tautologies. |",
    ]
    return "\n".join(lines)


def _render_readme_live_metrics(facts: dict[str, Any]) -> str:
    ver = facts["version"]
    cli_count = facts["cli_count"]
    skill_count = facts["skill_count"]
    user_invocable_skill_count = int(facts.get("user_invocable_skill_count", 0))
    level_count = facts["level_count"]
    role_count = facts["role_count"]
    script_count = facts["script_count"]
    py_mods = facts.get("fractalpus_py_modules_count", 0)
    blood_crate_count = int(facts.get("blood_crate_count", 0))
    organs_count = int(facts.get("registered_organs_count", 0))
    l0_y = facts.get("shift_l0_yellow_turns", 150)
    l0_r = facts.get("shift_l0_red_turns", 175)
    sub_y = facts.get("shift_sub_l0_yellow_turns", 150)
    sub_r = facts.get("shift_sub_l0_red_turns", 175)
    gear_default = facts.get("gear_default", "cruise")
    auto_tx = "true" if facts.get("gear_auto_transmission", True) else "false"
    m_l0 = _model_default(facts, "l0")
    m_l1 = _model_default(facts, "l1")
    m_l2 = _model_default(facts, "l2")
    m_l3 = _model_default(facts, "l3")
    m_worker = _model_default(facts, "worker")
    lines = [
        "| Metric | Live Value | Source |",
        "| :--- | :--- | :--- |",
        f"| **Version** | `v{ver}` | `pyproject.toml` |",
        f"| **Top-Level CLI Commands** | `{cli_count}` | AST (`fractalpus_cli.py` + `fractalpus/commands/`) |",
        f"| **Bundled Skills** | `{skill_count}` (`{user_invocable_skill_count}` human `/` commands) | `skills/*/SKILL.md` |",
        f"| **Roles & Levels** | `{level_count}` levels × `{role_count}` core roles | `pcp/levels/` × `pcp/roles/` |",
        f"| **Live Scripts** | `{script_count}` | `scripts/*.py` |",
        f"| **Core Python Modules** | `{py_mods}` | `fractalpus/**/*.py` |",
        f"| **Native Blood Crates** | `{blood_crate_count}` | `fractalpus-native/*/package.blood` |",
        f"| **Registered Organ Probes** | `{organs_count}` (`LIVE_VERIFIED` via `fractalpus capabilities --verify-live`) | `fractalpus/organ_probes/` |",
        f"| **Model Defaults (`fractalpus.config.json`)** | L0 `{m_l0}` · L1 `{m_l1}` · L2 `{m_l2}` · L3 `{m_l3}` · Worker `{m_worker}` | `fractalpus.config.json` (`models`) |",
        f"| **Shift Budgets (Turns)** | L0 `{l0_y}/{l0_r}` · L1–L3 `{sub_y}/{sub_r}` | `fractalpus.config.json` (`shift_budgets`) |",
        f"| **Gear & Auto-Transmission** | `{gear_default}` (`auto_transmission: {auto_tx}`) | `fractalpus.config.json` (`gear_state`) |",
        "| **Topology & Sniper Fast Path** | `#unlimited` (`null` caps) · coupling-based 1-hop sniper | `fractalpus.config.json` (`topology`) |",
    ]
    core_roles = sorted(
        {str(r).strip() for r in (facts.get("core_roles") or []) if isinstance(r, str) and r.strip()}
    )
    skills = sorted(
        {str(s).strip() for s in (facts.get("skills") or []) if isinstance(s, str) and s.strip()}
    )
    blood_crates = sorted(
        {str(b).strip() for b in (facts.get("blood_crates") or []) if isinstance(b, str) and b.strip()}
    )
    if core_roles or skills or blood_crates:
        lines.extend([
            "",
            "<details>",
            f"<summary>Compact Inventory ({role_count} PCP roles · {skill_count} skills · {blood_crate_count} Blood crates)</summary>",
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
        lines.extend(["", "</details>"])
    root_path = Path(facts["repo_root"]) if facts.get("repo_root") else None
    if root_path is None or (root_path / "docs" / "CAPABILITIES-AND-ROADMAP.md").is_file():
        inv_line = (
            f"Full CLI inventory ({cli_count} commands): see [`llms.txt`](llms.txt) "
            "and [`docs/CAPABILITIES-AND-ROADMAP.md`](docs/CAPABILITIES-AND-ROADMAP.md)."
        )
    else:
        inv_line = f"Full CLI inventory ({cli_count} commands): see [`llms.txt`](llms.txt)."
    lines.extend(["", inv_line])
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
    models = facts.get("models") or {}
    m_l0 = _model_default(facts, "l0")
    m_l1 = _model_default(facts, "l1")
    m_l2 = _model_default(facts, "l2")
    m_l3 = _model_default(facts, "l3")
    m_worker = _model_default(facts, "worker")
    highlights: list[str] = list(facts.get("changelog_highlights") or [])
    changelog_ver = facts.get("changelog_version")
    lines = [
        f"> **Live Release Summary (`v{ver}` — Auto-Synced):**",
        "> - **Parallelism & Adaptive Topology:** `#unlimited` (`null`) across all tiers (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`, `default_max_l2_per_l1`) plus coupling-based 1-hop sniper fast path — zero arbitrary slot or file-count caps; bounded only by disjoint file ownership and physical backpressure.",
        f"> - **Model Tier Defaults (`fractalpus.config.json`):** L0 `{m_l0}` · L1 `{m_l1}` · L2 `{m_l2}` · L3 `{m_l3}` · Worker `{m_worker}` (`models.peer_sniper_enabled: {str(bool(models.get('peer_sniper_enabled', False))).lower()}`).",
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
    m_l0 = _model_default(facts, "l0")
    m_l1 = _model_default(facts, "l1")
    m_l2 = _model_default(facts, "l2")
    m_l3 = _model_default(facts, "l3")
    m_worker = _model_default(facts, "worker")
    cap_idx = facts.get("capability_index") or {}
    smartscripts_count = int(cap_idx.get("smartscripts_count", 0))
    enabled_caps_count = int(cap_idx.get("enabled_capabilities_count", 0))
    highlights: list[str] = list(facts.get("changelog_highlights") or [])
    changelog_ver = facts.get("changelog_version") or ver

    lines = [
        f"## Live `v{ver}` Capabilities & Parity Snapshot",
        "",
        f"- **Parity & Sync:** `v{ver}` · `{cli_count}` top-level CLI commands · `{level_count}` PCP levels × `{role_count}` core PCP roles · `{skill_count}` bundled skills · `{script_count}` scripts · `{blood_crate_count}` native Blood crates (`fractalpus-native/`) · `{organs_count}` registered organ probes · synced via `scripts/sync_living_docs.py` (offline CI gate).",
        f"- **Model Tier Defaults (`fractalpus.config.json`):** L0 `{m_l0}` · L1 `{m_l1}` · L2 `{m_l2}` · L3 `{m_l3}` · Worker `{m_worker}` (`gear_default={facts.get('gear_default', 'cruise')}`).",
        "- **Parallelism Default:** `#unlimited` (`null`) across all tiers (`max_parallel_l1`, `max_parallel_l2_per_l1`, `max_workers_per_l2`, `max_parallel_l3_per_l2`, `max_subagents_per_l3`, `default_max_l2_per_l1`), plus coupling-based 1-hop sniper fast path.",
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

    def _fmt_cap(val: Any) -> str:
        return "`null` (`#unlimited`)" if val is None else f"`{val}`"

    lines = [
        "#### Model Tiers (`fractalpus.config.json`)",
        "",
        "| Tier / Key | Default |",
        "| :--- | :--- |",
        f"| `models.l0` | `{_model_default(facts, 'l0')}` |",
        f"| `models.l1` | `{_model_default(facts, 'l1')}` |",
        f"| `models.l2` | `{_model_default(facts, 'l2')}` |",
        f"| `models.l3` | `{_model_default(facts, 'l3')}` |",
        f"| `models.l3_subagent` | `{_model_default(facts, 'l3_subagent')}` |",
        f"| `models.worker` | `{_model_default(facts, 'worker')}` |",
        f"| `models.subagent` | `{_model_default(facts, 'subagent')}` |",
        f"| `models.peer_sniper` | `{_model_default(facts, 'peer_sniper')}` (`peer_sniper_enabled: {str(bool(models.get('peer_sniper_enabled', False))).lower()}`) |",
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
    """Dynamically render user-invocable ``skills/*/SKILL.md`` slash commands."""
    raw_skills = (
        facts.get("user_invocable_skills")
        if "user_invocable_skills" in facts
        else facts.get("skills")
    )
    skills = sorted(
        {str(s).strip() for s in (raw_skills or []) if isinstance(s, str) and s.strip()}
    )
    if not skills:
        return "_No user-invocable `skills/*/SKILL.md` commands discovered._"
    return " · ".join(f"[{skill}](slashCommand;{skill})" for skill in skills)


def _render_cli_commands_index(facts: dict[str, Any]) -> str:
    """Dynamically render all discovered top-level ``fractalpus <cmd>`` CLI subcommands."""
    raw_cmds = facts.get("cli_commands") or []
    cmds = sorted(
        {
            str(cmd).strip()
            for cmd in raw_cmds
            if isinstance(cmd, str) and cmd.strip() and not cmd.strip().startswith("_")
        }
    )
    if not cmds:
        return "_No top-level `fractalpus` CLI commands discovered._"
    lines = [
        f"### Complete Auto-Generated CLI Command Index (`{len(cmds)}` Commands)",
        "",
        *_wrap_inventory_items(
            "",
            [f"`fractalpus {cmd}`" for cmd in cmds],
            max_width=200,
            continuation_indent="",
            sep=" · ",
        ),
    ]
    return "\n".join(lines)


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
    "cli_commands_index": _render_cli_commands_index,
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
) -> list[tuple[str, re.Pattern[str], str]]:
    """Compile patterns declared in ``manifest['truth_invariants']['forbidden_phrases']`` only."""
    specs: list[tuple[str, re.Pattern[str], str]] = []
    truth = manifest.get("truth_invariants")
    raw_phrases = truth.get("forbidden_phrases") if isinstance(truth, dict) else None
    if isinstance(raw_phrases, list):
        for entry in raw_phrases:
            if not isinstance(entry, dict):
                continue
            rule_id = str(entry.get("id") or "truth_invariant")
            pattern = entry.get("pattern")
            reason = str(entry.get("reason") or "Truth invariant violation.")
            if isinstance(pattern, str) and pattern:
                specs.append((rule_id, re.compile(pattern), reason))
    return specs


def load_truth_invariant_patterns(
    repo_root: Path | None = None,
) -> list[tuple[str, re.Pattern[str], str]]:
    """Load compiled truth-invariant forbidden-phrase patterns from the manifest SSOT only."""
    root = Path(repo_root).resolve() if repo_root is not None else _default_repo_root()
    try:
        manifest = load_manifest(root)
    except Exception:
        return []
    return _load_truth_patterns(manifest)


def _check_anti_theater_invariants(
    rel_path: str,
    norm: str,
    facts: dict[str, Any],
    *,
    covered_lines: set[int] | None = None,
) -> list[dict[str, Any]]:
    """Fail-closed anti-theater checks for stale wheel URLs and live PCP matrix drift."""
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


def check_s0_doc_content(
    text: str,
    doc_spec: dict[str, Any],
    facts: dict[str, Any],
    truth_patterns: list[tuple[str, re.Pattern[str], str]] | None = None,
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Run exact S0 header/version/autogen/marker/llms-dynamic/wheel/PCP checks on one doc.

    Manifest-declared ``truth_patterns`` are checked ONLY when explicitly passed.
    """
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
                elif spec_id in _VOLATILE_MODULE_COUNT_SPEC_IDS:
                    matches.append(
                        _make_match(
                            rel_path,
                            f"{spec_id}.advisory",
                            line,
                            found_val,
                            expected_val,
                        )
                    )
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
            elif _normalize_volatile_module_counts(inner_actual) == _normalize_volatile_module_counts(inner_expected):
                matches.append(
                    _make_match(
                        rel_path,
                        f"autogen.{block_id}.volatile_count_advisory",
                        line,
                        f"synced ({len(inner_actual)} chars; volatile .py count advisory)",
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

    # 5. Optional manifest-declared truth_invariants.forbidden_phrases (only if explicitly passed)
    if truth_patterns:
        for rule_id, pat, reason in truth_patterns:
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


def extract_s0_bundle(
    repo_root: Path,
    *,
    write: bool = False,
    expected_version: str | None = None,
    include_manifest_truth_patterns: bool = True,
) -> dict[str, Any]:
    """Run S0 factual extraction and exact lexical/structural checks across all manifest docs.

    Returns a deterministic bundle dict suitable for downstream S1 (Jev) and S2
    verification without re-reading repository files from disk.
    """
    root = Path(repo_root).resolve()
    mode = "write" if write else "check"
    resolved_ver = _normalize_version(expected_version) if expected_version else ""

    try:
        manifest = load_manifest(root)
        facts = collect_canonical_facts(root, expected_version=expected_version)
        resolved_ver = facts["version"]
        facts_sha256 = _compute_facts_sha256(facts)
        truth_patterns = _load_truth_patterns(manifest) if include_manifest_truth_patterns else None
    except Exception as exc:
        return {
            "ok": False,
            "mode": mode,
            "manifest_path": MANIFEST_REL_PATH,
            "manifest": {},
            "facts": {},
            "facts_sha256": "",
            "expected_version": resolved_ver,
            "docs_checked": [],
            "updated_files": [],
            "doc_digests": {},
            "doc_texts": {},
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
            "mismatched_keys": ["manifest_or_facts_error"],
            "engine": "s0_facts",
        }

    docs_checked: list[str] = []
    updated_files: list[str] = []
    doc_digests: dict[str, str] = {}
    doc_texts: dict[str, str] = {}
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

        doc_texts[rel_path] = active_text
        doc_digests[rel_path] = hashlib.sha256(active_text.encode("utf-8")).hexdigest()

        doc_matches, doc_mismatches = check_s0_doc_content(
            active_text,
            doc_spec,
            facts,
            truth_patterns=truth_patterns,
        )
        all_matches.extend(doc_matches)
        all_mismatches.extend(doc_mismatches)

    mismatched_keys = sorted(
        {
            str(m.get("label"))
            for m in all_mismatches
            if isinstance(m, dict) and m.get("label")
        }
    )
    return {
        "ok": len(all_mismatches) == 0,
        "mode": mode,
        "manifest_path": MANIFEST_REL_PATH,
        "manifest": manifest,
        "facts": facts,
        "facts_sha256": facts_sha256,
        "expected_version": resolved_ver,
        "docs_checked": docs_checked,
        "updated_files": updated_files,
        "doc_digests": doc_digests,
        "doc_texts": doc_texts,
        "matches": all_matches,
        "mismatches": all_mismatches,
        "mismatched_keys": mismatched_keys,
        "engine": "s0_facts",
    }
