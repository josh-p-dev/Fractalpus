"""System-0 (S0) deterministic fact extractors with mtime-keyed caching.

Extracted from ``fractalpus/docs_sync/s0_facts.py`` via Strangler-Fig
refactoring. Pure Python 3.10+ standard library, zero network calls, zero
circular imports (must NOT import ``s0_facts``), and zero invented cache caps.
"""

from __future__ import annotations

import ast
import copy
import hashlib
import importlib.util
import json
import re
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any, TypeVar

try:
    import tomllib as _tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10 fallback
    _tomllib = None

_T = TypeVar("_T")

DEFAULT_REPO_SLUG = "josh-p-dev/Fractalpus"
DEFAULT_ROLE_COUNT = 9
DEFAULT_LEVEL_COUNT = 5
DEFAULT_SKILL_COUNT = 17
DEFAULT_SCRIPT_COUNT = 56

def _load_default_fallback_models() -> dict[str, Any]:
    """Load default model slugs from ``fractalpus.config.json`` (no shadow literals)."""
    base: dict[str, Any] = {
        "l0": "",
        "l1": "",
        "l2": "",
        "l3": "",
        "l3_subagent": "",
        "worker": "",
        "subagent": "",
        "peer_sniper": "",
        "peer_sniper_enabled": False,
        "role_overrides": {},
    }
    cfg_path = Path(__file__).resolve().parent.parent.parent / "fractalpus.config.json"
    if not cfg_path.is_file():
        return base
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
    except (OSError, UnicodeDecodeError, json.JSONDecodeError):
        return base
    models = data.get("models") if isinstance(data, dict) else None
    if isinstance(models, dict):
        for key in ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper"):
            val = models.get(key)
            if isinstance(val, str) and val.strip():
                base[key] = val.strip()
        if isinstance(models.get("peer_sniper_enabled"), bool):
            base["peer_sniper_enabled"] = models["peer_sniper_enabled"]
        if isinstance(models.get("role_overrides"), dict):
            base["role_overrides"] = dict(models["role_overrides"])
    return base


_FALLBACK_MODELS: dict[str, Any] = _load_default_fallback_models()
_FALLBACK_MODEL_L0 = str(_FALLBACK_MODELS["l0"])
_FALLBACK_MODEL_L1 = str(_FALLBACK_MODELS["l1"])
_FALLBACK_MODEL_L2 = str(_FALLBACK_MODELS["l2"])
_FALLBACK_MODEL_L3 = str(_FALLBACK_MODELS["l3"])
_FALLBACK_MODEL_WORKER = str(_FALLBACK_MODELS["worker"])
_FALLBACK_MODEL_PEER_SNIPER = str(_FALLBACK_MODELS["peer_sniper"])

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
_NEGATIVE_BLOOD_FIXTURE_DIRS: frozenset[str] = frozenset(
    {"neg_compile_test", "negative_compile"}
)
_BLOOD_NON_CRATE_DIRS: frozenset[str] = frozenset({"toolchain"})
_FRONTMATTER_RE = re.compile(r"\A---\r?\n(.*?)\r?\n---(?:\r?\n|\Z)", re.DOTALL)
_DISABLE_SLASH_CMD_RE = re.compile(
    r"^disable-slash-command\s*:\s*([^#\r\n]*)",
    re.MULTILINE | re.IGNORECASE,
)


class FileSignatureCache:
    """Deterministic mtime/size-keyed cache returning defensive deep copies."""

    def __init__(self) -> None:
        self._entries: dict[tuple[str, str], tuple[Any, Any]] = {}
        self.hits = 0
        self.misses = 0

    def get_or_compute(
        self,
        key: tuple[str, str],
        signature: Any,
        compute: Callable[[], _T],
    ) -> _T:
        cached = self._entries.get(key)
        if cached is not None and cached[0] == signature:
            self.hits += 1
            return copy.deepcopy(cached[1])
        self.misses += 1
        value = compute()
        self._entries[key] = (signature, copy.deepcopy(value))
        return value

    def clear(self) -> None:
        self._entries.clear()
        self.hits = 0
        self.misses = 0

    def stats(self) -> dict[str, int]:
        return {
            "hits": self.hits,
            "misses": self.misses,
            "entries": len(self._entries),
        }


_FACT_CACHE = FileSignatureCache()


def clear_fact_extractor_cache() -> None:
    """Clear the module-level mtime-keyed fact extractor cache."""
    _FACT_CACHE.clear()


def get_fact_extractor_cache_stats() -> dict[str, int]:
    """Return cache hit/miss/entry counts for diagnostics and tests."""
    return _FACT_CACHE.stats()


def _file_sig(path: Path) -> tuple[int, int] | None:
    try:
        st = path.stat()
    except OSError:
        return None
    return (st.st_mtime_ns, st.st_size)


def _dir_sig(dir_path: Path, pattern: str = "*.py") -> tuple[tuple[str, int, int], ...] | None:
    if not dir_path.is_dir():
        return None
    entries: list[tuple[str, int, int]] = []
    for path in sorted(dir_path.glob(pattern)):
        sig = _file_sig(path)
        if sig is not None:
            entries.append((path.name, sig[0], sig[1]))
    return tuple(entries)


def _dir_child_file_sig(
    dir_path: Path,
    child_filename: str,
) -> tuple[tuple[str, int | None, int | None], ...] | None:
    if not dir_path.is_dir():
        return None
    entries: list[tuple[str, int | None, int | None]] = []
    for entry in sorted(dir_path.iterdir()):
        if not entry.is_dir():
            continue
        child = entry / child_filename
        sig = _file_sig(child)
        if sig is not None:
            entries.append((entry.name, sig[0], sig[1]))
        else:
            entries.append((entry.name, None, None))
    return tuple(entries)


def _recursive_py_sig(pkg_dir: Path) -> tuple[tuple[str, int, int], ...] | None:
    if not pkg_dir.is_dir():
        return None
    entries: list[tuple[str, int, int]] = []
    for path in sorted(pkg_dir.rglob("*.py")):
        if "__pycache__" in path.parts:
            continue
        if not path.is_file():
            continue
        sig = _file_sig(path)
        if sig is not None:
            entries.append((str(path.relative_to(pkg_dir)), sig[0], sig[1]))
    return tuple(entries)


def _normalize_newlines(text: str) -> str:
    return text.replace("\r\n", "\n").replace("\r", "\n")


def _normalize_version(raw: str) -> str:
    cleaned = raw.strip()
    if cleaned.startswith(("v", "V")) and len(cleaned) > 1 and cleaned[1].isdigit():
        cleaned = cleaned[1:]
    return cleaned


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
    pyproject = Path(repo_root).resolve() / "pyproject.toml"
    if not pyproject.is_file():
        raise FileNotFoundError(f"Missing pyproject.toml under {repo_root}")

    def _compute() -> str:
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

    return _FACT_CACHE.get_or_compute(
        ("pyproject_version", str(pyproject)),
        _file_sig(pyproject),
        _compute,
    )


def _extract_cli_subcommands_ast(cli_path: Path) -> list[str]:
    """Extract top-level CLI subcommand names from build_parser() using stdlib AST."""
    if not cli_path.is_file():
        return []
    resolved = cli_path.resolve()

    def _compute() -> list[str]:
        try:
            source = resolved.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(resolved))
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

    return _FACT_CACHE.get_or_compute(
        ("cli_subcommands_ast", str(resolved)),
        _file_sig(resolved),
        _compute,
    )


def _extract_command_cell_subcommands_ast(commands_dir: Path) -> list[str]:
    """Extract top-level CLI subcommand names from ``fractalpus/commands/*.py`` cells via AST."""
    if not commands_dir.is_dir():
        return []
    resolved = commands_dir.resolve()

    def _compute() -> list[str]:
        commands: set[str] = set()
        for cell_path in sorted(resolved.glob("*.py")):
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
                    if (
                        kw.arg == "name"
                        and isinstance(kw.value, ast.Constant)
                        and isinstance(kw.value.value, str)
                    ):
                        cmd = kw.value.value
                if cmd and not cmd.startswith("_"):
                    commands.add(cmd)
        return sorted(commands)

    return _FACT_CACHE.get_or_compute(
        ("command_cell_subcommands_ast", str(resolved)),
        _dir_sig(resolved, "*.py"),
        _compute,
    )


def _extract_cli_cell_register_parser_subcommands_ast(cells_dir: Path) -> list[str]:
    """Extract top-level CLI subcommand names from ``cli_cells/*.py`` ``register_parser`` via AST.

    Handles direct ``subparsers.add_parser("cmd", ...)`` calls as well as
    ``for`` loops over inline or locally/module-bound tuple/list literals.
    """
    if not cells_dir.is_dir():
        return []
    resolved = cells_dir.resolve()

    def _compute() -> list[str]:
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
        for cell_path in sorted(resolved.glob("*.py")):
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

    return _FACT_CACHE.get_or_compute(
        ("cli_cell_register_parser_subcommands_ast", str(resolved)),
        _dir_sig(resolved, "*.py"),
        _compute,
    )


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
    resolved = router_path.resolve()

    def _compute() -> list[str]:
        try:
            source = resolved.read_text(encoding="utf-8")
            tree = ast.parse(source, filename=str(resolved))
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
            elif (
                isinstance(stmt, ast.AnnAssign)
                and stmt.value is not None
                and isinstance(stmt.target, ast.Name)
            ):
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

    return _FACT_CACHE.get_or_compute(
        ("primary_cli_domains_ast", str(resolved)),
        _file_sig(resolved),
        _compute,
    )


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
        except (ImportError, OSError, SyntaxError, AttributeError, TypeError, ValueError, RuntimeError):
            # Dynamic domain_router load/call may fail in isolated repos; fall back to AST extraction.
            pass
        ast_domains = _extract_primary_cli_domains_ast(router_path)
        if ast_domains:
            return ast_domains
    return discover_top_level_cli_commands(root)


def _detect_cli_count_from_docs(repo_root: Path) -> int | None:
    root = Path(repo_root).resolve()
    sig = (
        _file_sig(root / "docs" / "AGENT-SETUP.md"),
        _file_sig(root / "llms.txt"),
    )

    def _compute() -> int | None:
        for rel in ("docs/AGENT-SETUP.md", "llms.txt"):
            doc_path = root / rel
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

    return _FACT_CACHE.get_or_compute(
        ("cli_count_from_docs", str(root)),
        sig,
        _compute,
    )


def _collect_core_roles(repo_root: Path) -> tuple[list[str], int]:
    roles_dir = Path(repo_root).resolve() / "pcp" / "roles"
    if not roles_dir.is_dir():
        return [], DEFAULT_ROLE_COUNT
    registry_path = roles_dir / "registry.json"
    sig = (_dir_sig(roles_dir, "*.md"), _file_sig(registry_path))

    def _compute() -> tuple[list[str], int]:
        excluded_overlays: set[str] = set()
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

    return _FACT_CACHE.get_or_compute(
        ("core_roles", str(roles_dir)),
        sig,
        _compute,
    )


def _collect_levels(repo_root: Path) -> tuple[list[str], int]:
    levels_dir = Path(repo_root).resolve() / "pcp" / "levels"
    if not levels_dir.is_dir():
        return [], DEFAULT_LEVEL_COUNT

    def _compute() -> tuple[list[str], int]:
        levels = sorted(path.stem for path in levels_dir.glob("*.md") if path.is_file())
        if not levels:
            return [], DEFAULT_LEVEL_COUNT
        return levels, len(levels)

    return _FACT_CACHE.get_or_compute(
        ("levels", str(levels_dir)),
        _dir_sig(levels_dir, "*.md"),
        _compute,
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
    skills_dir = Path(repo_root).resolve() / "skills"
    if not skills_dir.is_dir():
        return [], DEFAULT_SKILL_COUNT

    def _compute() -> tuple[list[str], int]:
        skills = sorted(
            entry.name
            for entry in skills_dir.iterdir()
            if entry.is_dir() and (entry / "SKILL.md").is_file()
        )
        if not skills:
            return [], DEFAULT_SKILL_COUNT
        return skills, len(skills)

    return _FACT_CACHE.get_or_compute(
        ("skills", str(skills_dir)),
        _dir_child_file_sig(skills_dir, "SKILL.md"),
        _compute,
    )


def _collect_user_invocable_skills(repo_root: Path) -> tuple[list[str], int]:
    """Collect bundled skills visible in the human ``/`` slash-command picker."""
    skills_dir = Path(repo_root).resolve() / "skills"
    if not skills_dir.is_dir():
        return [], 0

    def _compute() -> tuple[list[str], int]:
        visible = sorted(
            entry.name
            for entry in skills_dir.iterdir()
            if entry.is_dir()
            and (entry / "SKILL.md").is_file()
            and not _skill_disables_slash_command(entry / "SKILL.md")
        )
        return visible, len(visible)

    return _FACT_CACHE.get_or_compute(
        ("user_invocable_skills", str(skills_dir)),
        _dir_child_file_sig(skills_dir, "SKILL.md"),
        _compute,
    )


def _collect_script_count(repo_root: Path) -> int:
    scripts_dir = Path(repo_root).resolve() / "scripts"
    if not scripts_dir.is_dir():
        return DEFAULT_SCRIPT_COUNT

    def _compute() -> int:
        count = sum(
            1
            for path in scripts_dir.glob("*.py")
            if path.is_file() and path.name != "__init__.py"
        )
        return count if count > 0 else DEFAULT_SCRIPT_COUNT

    return _FACT_CACHE.get_or_compute(
        ("script_count", str(scripts_dir)),
        _dir_sig(scripts_dir, "*.py"),
        _compute,
    )


def _collect_fractalpus_py_modules_count(repo_root: Path) -> int:
    pkg_dir = Path(repo_root).resolve() / "fractalpus"
    if not pkg_dir.is_dir():
        return 0

    def _compute() -> int:
        return sum(
            1
            for path in pkg_dir.rglob("*.py")
            if path.is_file() and "__pycache__" not in path.parts
        )

    return _FACT_CACHE.get_or_compute(
        ("fractalpus_py_modules_count", str(pkg_dir)),
        _recursive_py_sig(pkg_dir),
        _compute,
    )


def discover_blood_crates(repo_root: Path) -> list[str]:
    """Discover sorted top-level native Blood crate names from ``fractalpus-native/*/package.blood``.

    Counts strictly direct top-level directories containing ``package.blood``,
    excluding ``toolchain/``, dotfiles, and negative-compile fixture directories.
    """
    native_dir = Path(repo_root).resolve() / "fractalpus-native"
    if not native_dir.is_dir():
        return []

    def _compute() -> list[str]:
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

    return _FACT_CACHE.get_or_compute(
        ("blood_crates", str(native_dir)),
        _dir_child_file_sig(native_dir, "package.blood"),
        _compute,
    )


def _collect_blood_crates(repo_root: Path) -> tuple[list[str], int]:
    crates = discover_blood_crates(repo_root)
    return crates, len(crates)


def _read_config_defaults(repo_root: Path) -> dict[str, Any]:
    """Read live config defaults from fractalpus.config.json (offline, stdlib-only)."""
    cfg_path = Path(repo_root).resolve() / "fractalpus.config.json"

    def _compute() -> dict[str, Any]:
        defaults: dict[str, Any] = {
            "gear_default": "cruise",
            "gear_auto_transmission": True,
            "pcp_rotation_compactions": 1,
            "shift_l0_yellow_turns": 180,
            "shift_l0_red_turns": 280,
            "shift_sub_l0_yellow_turns": 180,
            "shift_sub_l0_red_turns": 280,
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
                "yellow_steps": 450,
                "red_steps": 700,
                "yellow_turns": 180,
                "red_turns": 280,
                "yellow_context_pct": 0.55,
                "red_context_pct": 0.70,
                "context_window_tokens": 1000000,
                "context_first_when_tokens_present": False,
                "yellow_age_hours": 1.5,
                "red_age_hours": 2.5,
                "yellow_transcript_mb": 1.2,
                "red_transcript_mb": 2.0,
                "pcp_rotation_compactions": 1,
                "red_compactions": 1,
            },
        }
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
            for int_key in (
                "yellow_steps",
                "red_steps",
                "yellow_turns",
                "red_turns",
                "pcp_rotation_compactions",
                "red_compactions",
            ):
                val = shift_budgets.get(int_key)
                if isinstance(val, int) and not isinstance(val, bool) and val >= 0:
                    sb_out[int_key] = val
            for num_key in (
                "yellow_transcript_mb",
                "red_transcript_mb",
                "yellow_context_pct",
                "red_context_pct",
                "yellow_age_hours",
                "red_age_hours",
            ):
                val = shift_budgets.get(num_key)
                if isinstance(val, (int, float)) and not isinstance(val, bool) and val > 0:
                    sb_out[num_key] = float(val)
            raw_cf = shift_budgets.get("context_first_when_tokens_present")
            if isinstance(raw_cf, bool):
                sb_out["context_first_when_tokens_present"] = raw_cf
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

    return _FACT_CACHE.get_or_compute(
        ("config_defaults", str(cfg_path)),
        _file_sig(cfg_path),
        _compute,
    )


def _read_repo_slug(repo_root: Path) -> str:
    root = Path(repo_root).resolve()
    sig = (
        _file_sig(root / ".ops" / "fractalpus.json"),
        _file_sig(root / "fractalpus.config.json"),
    )

    def _compute() -> str:
        for rel in (".ops/fractalpus.json", "fractalpus.config.json"):
            cfg_path = root / rel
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

    return _FACT_CACHE.get_or_compute(
        ("repo_slug", str(root)),
        sig,
        _compute,
    )


def _parse_changelog_highlights(
    repo_root: Path,
    version: str,
    *,
    max_bullets: int = 6,
) -> tuple[str | None, list[str]]:
    changelog_path = Path(repo_root).resolve() / "CHANGELOG.md"
    if not changelog_path.is_file():
        return None, []

    def _compute() -> tuple[str | None, list[str]]:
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

    return _FACT_CACHE.get_or_compute(
        ("changelog_highlights", f"{changelog_path}:{version}:{max_bullets}"),
        _file_sig(changelog_path),
        _compute,
    )
