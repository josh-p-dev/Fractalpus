"""Lightweight pre/post-edit Symbol Guard hook backed by symbol_guard and RepoGraph.

Fast-path exit for non-edit tools, non-Python files, and paths outside any
repository uses only lightweight stdlib modules (``json``, ``os``, ``sys``,
``time``). Heavy modules (``ast``, ``re``, ``sqlite3``, ``symbol_guard``,
``repo_graph``) are imported lazily only when validating a Python edit inside
a repository. Strictly fail-open: never raises and always exits 0.
"""

from __future__ import annotations

import json
import os
import sys
import time

_HOOK_DIR = os.path.dirname(os.path.abspath(__file__))
_HOOK_REPO_ROOT = os.path.dirname(_HOOK_DIR)
_ENVELOPE_CACHE: tuple[bool, object, object, object, object] | None = None
_SCRIPT_MODULE_CACHE: dict[tuple[str, str], object] = {}


def _get_envelope_helpers():
    global _ENVELOPE_CACHE
    if _ENVELOPE_CACHE is not None:
        return _ENVELOPE_CACHE
    import importlib.util

    try:
        from hooks._hook_envelope import (
            detect_harness,
            ensure_scripts_on_path,
            load_script_module,
            redact_secret_text,
        )

        _ENVELOPE_CACHE = (
            True,
            detect_harness,
            ensure_scripts_on_path,
            load_script_module,
            redact_secret_text,
        )
    except ImportError:
        try:
            _env_path = os.path.join(_HOOK_DIR, "_hook_envelope.py")
            _env_spec = importlib.util.spec_from_file_location("hooks._hook_envelope", _env_path)
            if _env_spec is None or _env_spec.loader is None:
                raise ImportError(_env_path)
            _env_mod = importlib.util.module_from_spec(_env_spec)
            sys.modules.setdefault("hooks._hook_envelope", _env_mod)
            _env_spec.loader.exec_module(_env_mod)
            _ENVELOPE_CACHE = (
                True,
                _env_mod.detect_harness,
                _env_mod.ensure_scripts_on_path,
                _env_mod.load_script_module,
                _env_mod.redact_secret_text,
            )
        except Exception:
            _ENVELOPE_CACHE = (False, None, None, None, None)
    return _ENVELOPE_CACHE

EDIT_TOOLS: frozenset[str] = frozenset(
    {
        "edit_file",
        "write_file",
        "replace_file_content",
        "multi_replace_file_content",
        "write_to_file",
        "Edit",
        "Write",
        "MultiEdit",
        "apply_patch",
    }
)
CREATE_TOOLS: frozenset[str] = frozenset({"write_file", "write_to_file", "Write"})
_CODEX_EDIT_TOOLS: frozenset[str] = frozenset({"Edit", "Write", "MultiEdit", "apply_patch"})
_PUBLIC_CTORS: frozenset[str] = frozenset({"__init__", "__new__"})
LOG_REL_PATH = ".ops/cache/symbol_guard_hook.log"
CACHE_DB_REL_PATH = ".ops/cache/code_graph.db"
DEFAULT_CODE_GRAPH_MAX_MB = 128.0
CODE_GRAPH_MAX_MB_ENV = "FRACTALPUS_CODE_GRAPH_MAX_MB"
_BYTES_PER_MB = 1024 * 1024


def _get_code_graph_max_bytes() -> int:
    """Return the configured hard DB cap in bytes (default 128 MiB)."""
    raw = os.environ.get(CODE_GRAPH_MAX_MB_ENV, "").strip()
    if raw:
        try:
            val = float(raw)
            if val > 0.0 and val == val and val != float("inf"):
                return max(1, int(val * _BYTES_PER_MB))
        except ValueError:
            pass
    return int(DEFAULT_CODE_GRAPH_MAX_MB * _BYTES_PER_MB)


def _db_exceeds_size_cap(db_path: str) -> bool:
    """Return True if ``db_path`` (plus ``-wal``/``-shm`` sidecars) exceeds the hard cap."""
    max_bytes = _get_code_graph_max_bytes()
    total = 0
    for suffix in ("", "-wal", "-shm"):
        candidate = f"{db_path}{suffix}" if suffix else db_path
        try:
            if os.path.isfile(candidate):
                total += os.path.getsize(candidate)
        except OSError:
            continue
        if total > max_bytes:
            return True
    return False

_MAX_SUMMARY_LEN = 600
_MAX_SIGNATURE_LEN = 160
_SIG_KINDS = frozenset({"function", "async_function", "class", "method", "async_method"})


def _has_repo_marker(directory: str) -> bool:
    return os.path.exists(os.path.join(directory, ".git")) or os.path.exists(
        os.path.join(directory, "pyproject.toml")
    )


def _is_inside_dir(root_dir: str, candidate_path: str) -> bool:
    root_norm = os.path.normcase(os.path.abspath(root_dir))
    cand_norm = os.path.normcase(os.path.abspath(candidate_path))
    try:
        return os.path.commonpath([root_norm, cand_norm]) == root_norm
    except ValueError:
        return False


def resolve_repo_root(target_path: str, cwd: str | None = None) -> str | None:
    """Resolve the enclosing repository root for ``target_path``, or ``None``."""
    if not isinstance(target_path, str) or not target_path.strip():
        return None

    is_rel = not os.path.isabs(target_path)
    base_cwd = os.path.abspath(cwd) if isinstance(cwd, str) and cwd.strip() else None
    if is_rel:
        base = base_cwd if base_cwd is not None else os.getcwd()
        full_candidate = os.path.abspath(os.path.join(base, target_path))
    else:
        full_candidate = os.path.abspath(target_path)

    current = os.path.dirname(full_candidate)
    while True:
        if _has_repo_marker(current):
            return os.path.abspath(current)
        parent = os.path.dirname(current)
        if parent == current:
            break
        current = parent

    if base_cwd is not None and _has_repo_marker(base_cwd):
        if is_rel or _is_inside_dir(base_cwd, full_candidate):
            return base_cwd

    return None


def _redact_text(text: str) -> str:
    _, _, _, _, redact_secret_text = _get_envelope_helpers()
    if redact_secret_text is not None:
        try:
            return " ".join(str(redact_secret_text(text)).splitlines())[:400]
        except Exception:
            pass
    import re

    redacted = re.sub(r"(?i)(bearer\s+)[A-Za-z0-9._\-+/=]+", r"\1[REDACTED]", text)
    redacted = re.sub(
        r"(?i)\b(ghp|gho|ghu|ghs|ghr|github_pat|sk)_[A-Za-z0-9_\-]{8,}",
        "[REDACTED]",
        redacted,
    )
    redacted = re.sub(
        r"(?i)\b(token|api[_-]?key|secret|password)\s*[=:]\s*\S+",
        r"\1=[REDACTED]",
        redacted,
    )
    return " ".join(redacted.splitlines())[:400]


def _log_error(repo_root: str | None, exc: BaseException) -> None:
    try:
        msg = _redact_text(f"{type(exc).__name__}: {exc}")
        line = f"[SYMBOL-GUARD] error: {msg}\n"
        try:
            sys.stderr.write(line)
        except Exception:
            pass
        if repo_root:
            try:
                log_path = os.path.join(repo_root, *LOG_REL_PATH.split("/"))
                os.makedirs(os.path.dirname(log_path), exist_ok=True)
                with open(log_path, "a", encoding="utf-8", errors="replace") as fh:
                    fh.write(f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime())} {line}")
            except OSError:
                pass
    except Exception:
        pass


def _load_script_module(module_name: str, repo_root: str):
    norm_root = os.path.normcase(os.path.abspath(repo_root))
    cache_key = (norm_root, module_name)

    hook_repo_scripts = os.path.join(_HOOK_REPO_ROOT, "scripts")
    target_repo_scripts = os.path.join(repo_root, "scripts")
    allowed_dirs = (target_repo_scripts, hook_repo_scripts)
    for existing_name in (module_name, f"scripts.{module_name}"):
        existing_mod = sys.modules.get(existing_name)
        if existing_mod is None:
            continue
        mod_file = getattr(existing_mod, "__file__", None)
        if isinstance(mod_file, str) and any(_is_inside_dir(d, mod_file) for d in allowed_dirs):
            _SCRIPT_MODULE_CACHE[cache_key] = existing_mod
            return existing_mod

    if cache_key in _SCRIPT_MODULE_CACHE:
        return _SCRIPT_MODULE_CACHE[cache_key]

    _, _, ensure_scripts_on_path, load_script_module, _ = _get_envelope_helpers()
    if ensure_scripts_on_path is not None:
        try:
            ensure_scripts_on_path(repo_root)
        except TypeError:
            try:
                ensure_scripts_on_path()
            except Exception:
                pass
        except Exception:
            pass
    if load_script_module is not None:
        try:
            mod = load_script_module(module_name, repo_root)
            _SCRIPT_MODULE_CACHE[cache_key] = mod
            return mod
        except Exception:
            pass

    import importlib.util

    for scripts_dir in (hook_repo_scripts, target_repo_scripts):
        candidate = os.path.join(scripts_dir, f"{module_name}.py")
        if os.path.isfile(candidate):
            scoped_name = f"_fp_sg_{abs(hash(norm_root))}_{module_name}"
            if scoped_name in sys.modules:
                mod = sys.modules[scoped_name]
                _SCRIPT_MODULE_CACHE[cache_key] = mod
                return mod
            spec = importlib.util.spec_from_file_location(scoped_name, candidate)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[scoped_name] = mod
                spec.loader.exec_module(mod)
                _SCRIPT_MODULE_CACHE[cache_key] = mod
                return mod
    raise ImportError(f"Could not locate {module_name}.py")


def _import_guard_modules(repo_root: str):
    symbol_guard = _load_script_module("symbol_guard", repo_root)
    repo_graph = _load_script_module("repo_graph", repo_root)
    return symbol_guard, repo_graph


def _extract_tool_call(payload: dict[str, object]) -> tuple[str | None, dict[str, object] | None]:
    tool_call = payload.get("toolCall")
    tc_dict = tool_call if isinstance(tool_call, dict) else None

    raw_name = (
        (tc_dict.get("name") if tc_dict else None)
        or payload.get("tool_name")
        or payload.get("tool")
    )
    tool_name = raw_name if isinstance(raw_name, str) else None

    raw_input = None
    if tc_dict is not None and isinstance(tc_dict.get("args"), dict):
        raw_input = tc_dict.get("args")
    elif tc_dict is not None and isinstance(tc_dict.get("args"), str):
        raw_input = {"patch": tc_dict.get("args")}
    else:
        for key in ("tool_input", "input", "parameters", "args"):
            val = payload.get(key)
            if isinstance(val, dict):
                raw_input = val
                break
            if isinstance(val, str):
                raw_input = {"patch": val}
                break

    return tool_name, raw_input


def _extract_patch_text(tool_input: dict[str, object]) -> str | None:
    for key in ("command", "input", "patch"):
        val = tool_input.get(key)
        if isinstance(val, str):
            return val
    return None


def _parse_apply_patch(patch_text: str) -> list[dict[str, object]]:
    """Parse Codex ``apply_patch`` text into per-file operations (pure string ops)."""
    ops: list[dict[str, object]] = []
    normalized = patch_text.replace("\r\n", "\n").replace("\r", "\n")
    lines = normalized.splitlines()
    i = 0
    n = len(lines)
    while i < n:
        line = lines[i]
        if line.startswith("*** Add File: "):
            path = line[len("*** Add File: ") :].strip()
            i += 1
            added: list[str] = []
            while i < n and not lines[i].startswith("*** "):
                cur = lines[i]
                if cur.startswith("+"):
                    added.append(cur[1:])
                i += 1
            ops.append(
                {
                    "op": "add",
                    "path": path,
                    "move_to": None,
                    "pairs": [],
                    "full_content": "\n".join(added),
                }
            )
            continue

        if line.startswith("*** Delete File: "):
            path = line[len("*** Delete File: ") :].strip()
            i += 1
            while i < n and not lines[i].startswith("*** "):
                i += 1
            ops.append(
                {
                    "op": "delete",
                    "path": path,
                    "move_to": None,
                    "pairs": [],
                    "full_content": None,
                }
            )
            continue

        if line.startswith("*** Update File: "):
            path = line[len("*** Update File: ") :].strip()
            i += 1
            move_to: str | None = None
            if i < n and lines[i].startswith("*** Move to: "):
                move_to = lines[i][len("*** Move to: ") :].strip()
                i += 1
            pairs: list[tuple[str, str]] = []
            tgt_lines: list[str] = []
            rep_lines: list[str] = []

            def _flush_hunk() -> None:
                if tgt_lines or rep_lines:
                    pairs.append(("\n".join(tgt_lines), "\n".join(rep_lines)))
                    tgt_lines.clear()
                    rep_lines.clear()

            while i < n:
                cur = lines[i]
                if cur.startswith("*** End of File"):
                    i += 1
                    continue
                if cur.startswith("*** "):
                    break
                if cur.startswith("@@"):
                    _flush_hunk()
                    i += 1
                    continue
                if cur.startswith(" "):
                    body = cur[1:]
                    tgt_lines.append(body)
                    rep_lines.append(body)
                elif cur.startswith("-"):
                    tgt_lines.append(cur[1:])
                elif cur.startswith("+"):
                    rep_lines.append(cur[1:])
                i += 1
            _flush_hunk()
            ops.append(
                {
                    "op": "update",
                    "path": path,
                    "move_to": move_to,
                    "pairs": pairs,
                    "full_content": None,
                }
            )
            continue

        i += 1
    return ops


def _extract_target_path(tool_input: dict[str, object]) -> str | None:
    for key in ("Path", "TargetFile", "path", "file_path", "target_file", "filePath"):
        val = tool_input.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return None


def _extract_cwd(payload: dict[str, object]) -> str | None:
    cwd = payload.get("cwd")
    if isinstance(cwd, str) and cwd.strip():
        return cwd
    wp = payload.get("workspacePaths")
    if isinstance(wp, (list, tuple)) and wp and isinstance(wp[0], str) and wp[0].strip():
        return wp[0]
    return None


def _detect_event(payload: dict[str, object], event_override: str | None) -> str:
    if event_override in ("pre", "post"):
        return event_override
    for key in ("hook_event_name", "hookEventName", "event_type", "event"):
        val = payload.get(key)
        if isinstance(val, str):
            low = val.lower()
            if "post" in low:
                return "post"
            if "pre" in low:
                return "pre"
    for key in ("toolResult", "tool_response", "response", "tool_output"):
        if key in payload:
            return "post"
    return "pre"


def _compute_rel_and_full(
    target_path: str, repo_root: str, cwd: str | None
) -> tuple[str, str]:
    posix_raw = target_path.replace("\\", "/")
    is_rel = not os.path.isabs(target_path)
    base = os.path.abspath(cwd) if cwd else repo_root
    full_path = (
        os.path.abspath(os.path.join(base, target_path))
        if is_rel
        else os.path.abspath(target_path)
    )
    if not _is_inside_dir(repo_root, full_path):
        return posix_raw, full_path
    try:
        rel = os.path.relpath(full_path, repo_root).replace("\\", "/")
    except ValueError:
        return posix_raw, full_path
    return rel, full_path


def _extract_edit_data(
    tool_input: dict[str, object],
) -> tuple[list[tuple[str, str]], str | None, list[str], int | None]:
    pairs: list[tuple[str, str]] = []
    for t_key, r_key in (
        ("Target", "Replacement"),
        ("TargetContent", "ReplacementContent"),
        ("old_string", "new_string"),
        ("old_str", "new_str"),
    ):
        t_val = tool_input.get(t_key)
        r_val = tool_input.get(r_key)
        if isinstance(t_val, str):
            pairs.append((t_val, r_val if isinstance(r_val, str) else ""))

    edit_key_pairs = (
        ("Target", "Replacement"),
        ("TargetContent", "ReplacementContent"),
        ("old_string", "new_string"),
        ("old_str", "new_str"),
    )
    for list_key in ("Edits", "edits", "ReplacementChunks", "replacement_chunks"):
        items = tool_input.get(list_key)
        if isinstance(items, list):
            for item in items:
                if not isinstance(item, dict):
                    continue
                for t_key, r_key in edit_key_pairs:
                    t_val = item.get(t_key)
                    if isinstance(t_val, str):
                        r_val = item.get(r_key)
                        pairs.append((t_val, r_val if isinstance(r_val, str) else ""))
                        break

    full_content: str | None = None
    for c_key in ("Content", "CodeContent", "content"):
        c_val = tool_input.get(c_key)
        if isinstance(c_val, str):
            full_content = c_val
            break

    symbols: list[str] = []
    sym_single = tool_input.get("symbol")
    if isinstance(sym_single, str) and sym_single.strip():
        symbols.append(sym_single.strip())
    sym_list = tool_input.get("symbols")
    if isinstance(sym_list, (list, tuple)):
        for s in sym_list:
            if isinstance(s, str) and s.strip():
                symbols.append(s.strip())

    hint_line: int | None = None
    for l_key in ("line", "StartLine"):
        l_val = tool_input.get(l_key)
        if isinstance(l_val, int) and not isinstance(l_val, bool):
            hint_line = l_val
            break

    return pairs, full_content, symbols, hint_line


def _truncate_sig(text: str, limit: int = _MAX_SIGNATURE_LEN) -> str:
    single_line = " ".join(text.split())
    if len(single_line) <= limit:
        return single_line
    return single_line[: limit - 3] + "..."


def _extract_public_signatures(source: str) -> dict[str, str] | None:
    import ast

    try:
        tree = ast.parse(source)
    except SyntaxError:
        return None

    def _safe_unparse(node: object) -> str:
        if node is None:
            return ""
        try:
            return ast.unparse(node)  # type: ignore[arg-type]
        except Exception:
            return ""

    def _func_sig(node: ast.FunctionDef | ast.AsyncFunctionDef) -> str:
        prefix = "async def" if isinstance(node, ast.AsyncFunctionDef) else "def"
        args_str = _safe_unparse(node.args)
        sig = f"{prefix} {node.name}({args_str})"
        if node.returns is not None:
            ret_str = _safe_unparse(node.returns)
            if ret_str:
                sig = f"{sig} -> {ret_str}"
        return " ".join(sig.split())

    def _class_sig(node: ast.ClassDef) -> str:
        if node.bases:
            bases = ", ".join(_safe_unparse(b) for b in node.bases if _safe_unparse(b))
            if bases:
                return " ".join(f"class {node.name}({bases})".split())
        return " ".join(f"class {node.name}".split())

    sigs: dict[str, str] = {}
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            if not node.name.startswith("_"):
                sigs[node.name] = _func_sig(node)
        elif isinstance(node, ast.ClassDef):
            if not node.name.startswith("_"):
                sigs[node.name] = _class_sig(node)
                for item in node.body:
                    if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef)):
                        if not item.name.startswith("_") or item.name in _PUBLIC_CTORS:
                            sigs[f"{node.name}.{item.name}"] = _func_sig(item)
    return sigs


def _snapshot_db_public_signatures(graph: object, rel_path: str) -> dict[str, str]:
    sigs: dict[str, str] = {}
    conn = getattr(graph, "_conn", None)
    if conn is None:
        return sigs
    try:
        rows = conn.execute(
            "SELECT s.qual_id, s.name, s.kind, COALESCE(ss.full_sig, s.signature) "
            "FROM symbols s "
            "LEFT JOIN symbol_signatures ss ON ss.qual_id = s.qual_id "
            "WHERE s.rel_path = ?",
            (rel_path,),
        ).fetchall()
    except Exception:
        rows = conn.execute(
            "SELECT qual_id, name, kind, signature FROM symbols WHERE rel_path = ?",
            (rel_path,),
        ).fetchall()
    for qual_id, name, kind, signature in rows:
        if kind not in _SIG_KINDS:
            continue
        sym_name = str(qual_id).split("::", 1)[1] if "::" in str(qual_id) else str(name)
        parts = sym_name.split(".")
        if parts[0].startswith("_"):
            continue
        if any(part.startswith("_") and part not in _PUBLIC_CTORS for part in parts[1:]):
            continue
        sigs[sym_name] = " ".join(str(signature).split())
    return sigs


def _callers_for_symbol(graph: object, rel_path: str, sym_name: str) -> list[str]:
    caller_set: set[str] = set()
    for c in graph.callers(f"{rel_path}::{sym_name}"):
        caller_set.add(str(c))
    if sym_name.endswith(".__init__") or sym_name.endswith(".__new__"):
        cls_name = sym_name.rsplit(".", 1)[0]
        if cls_name:
            for c in graph.callers(f"{rel_path}::{cls_name}"):
                caller_set.add(str(c))
    return sorted(caller_set)


def _resolve_local_module_rel(repo_root: str, from_rel: str, raw_module: str) -> str | None:
    if not raw_module:
        return None
    stripped = raw_module.lstrip(".")
    level = len(raw_module) - len(stripped)
    parts = [p for p in stripped.split(".") if p]

    candidates: list[str] = []
    if level > 0:
        from_parts = from_rel.replace("\\", "/").split("/")
        base_parts = from_parts[:-1]
        up = level - 1
        if up <= len(base_parts):
            prefix = base_parts[: len(base_parts) - up] if up > 0 else base_parts
            target_parts = prefix + parts
            if target_parts:
                joined = "/".join(target_parts)
                candidates.extend((f"{joined}.py", f"{joined}/__init__.py"))
    elif parts:
        joined = "/".join(parts)
        candidates.extend((f"{joined}.py", f"{joined}/__init__.py"))
        from_parts = from_rel.replace("\\", "/").split("/")
        if len(from_parts) > 1:
            pkg_prefix = "/".join(from_parts[:-1])
            candidates.extend(
                (f"{pkg_prefix}/{joined}.py", f"{pkg_prefix}/{joined}/__init__.py")
            )
        candidates.extend((f"scripts/{joined}.py", f"scripts/{joined}/__init__.py"))

    seen: set[str] = set()
    for cand in candidates:
        if cand in seen:
            continue
        seen.add(cand)
        full = os.path.join(repo_root, *cand.split("/"))
        if os.path.isfile(full):
            return cand
    return None


def _extract_from_imports(snippet: str) -> list[tuple[str, str]]:
    import re

    results: list[tuple[str, str]] = []
    pattern = re.compile(
        r"^\s*from\s+(\.*[A-Za-z_][A-Za-z0-9_\.]*|\.+)\s+import\s+(\([^)]*\)|[^\n#;]+)",
        re.MULTILINE,
    )
    for match in pattern.finditer(snippet):
        mod_name = match.group(1).strip()
        raw_names = match.group(2).strip()
        if raw_names.startswith("(") and raw_names.endswith(")"):
            raw_names = raw_names[1:-1]
        for entry in raw_names.split(","):
            item = entry.split("#", 1)[0].strip()
            if not item or item == "*":
                continue
            sym = item.split(" as ", 1)[0].strip()
            if sym and sym.isidentifier():
                results.append((mod_name, sym))
    return results


def _edit_may_affect_signature(
    src: str,
    pairs: list[tuple[str, str]],
    full_content: str | None,
    is_delete: bool,
) -> bool:
    """Return False when a pre-edit cannot alter any public function/class signature."""
    if is_delete or full_content is not None:
        return True
    if not pairs:
        return False

    import re

    def_re = re.compile(r"^\s*(?:async\s+)?(?:def|class)\s+", re.MULTILINE)

    def _in_sig_header(text: str, pos: int) -> bool:
        line_start = text.rfind("\n", 0, pos) + 1
        scan_pos = line_start
        for _ in range(80):
            line_end = text.find("\n", scan_pos)
            if line_end < 0:
                line_end = len(text)
            stripped = text[scan_pos:line_end].lstrip()
            if (
                stripped.startswith("def ")
                or stripped.startswith("async def ")
                or stripped.startswith("class ")
            ):
                depth = 0
                quote: str | None = None
                in_comment = False
                i = scan_pos
                limit = len(text)
                while i < limit:
                    ch = text[i]
                    if in_comment:
                        if ch == "\n":
                            in_comment = False
                        i += 1
                        continue
                    if quote is not None:
                        if ch == "\\":
                            i += 2
                            continue
                        if len(quote) == 3:
                            if text.startswith(quote, i):
                                quote = None
                                i += 3
                                continue
                        elif ch == quote:
                            quote = None
                        i += 1
                        continue
                    if ch == "#":
                        in_comment = True
                        i += 1
                        continue
                    if ch in ('"', "'"):
                        if text.startswith(ch * 3, i):
                            quote = ch * 3
                            i += 3
                            continue
                        quote = ch
                        i += 1
                        continue
                    if ch in "([{":
                        depth += 1
                    elif ch in ")]}":
                        if depth > 0:
                            depth -= 1
                    elif ch == ":" and depth == 0:
                        return i >= pos
                    i += 1
                return True
            if scan_pos == 0:
                break
            prev_nl = text.rfind("\n", 0, scan_pos - 1)
            scan_pos = prev_nl + 1
        return False

    cur_src = src
    for tgt, rep in pairs:
        if not tgt:
            continue
        if (
            def_re.search(tgt)
            or def_re.search(rep)
            or "\n@" in tgt
            or "\n@" in rep
            or tgt.startswith("@")
            or rep.startswith("@")
        ):
            return True
        pos = cur_src.find(tgt)
        if pos < 0:
            continue
        if _in_sig_header(cur_src, pos):
            return True
        cur_src = cur_src.replace(tgt, rep, 1)
    return False


def _extract_claimed_defs(snippet: str) -> list[str]:
    import re

    pattern = re.compile(
        r"^(?:async\s+)?(?:def|class)\s+([A-Za-z_][A-Za-z0-9_]*)\b",
        re.MULTILINE,
    )
    return [m.group(1) for m in pattern.finditer(snippet)]


def _check_to_finding(check: object, *, kind: str | None = None, reason: str | None = None) -> dict[str, object]:
    status = str(getattr(check, "status", "UNKNOWN"))
    return {
        "kind": kind or status,
        "symbol": getattr(check, "symbol", None),
        "status": status,
        "reason": reason if reason is not None else str(getattr(check, "reason", "")),
        "suggestions": list(getattr(check, "suggestions", []) or []),
        "callers": [],
        "impact_files": [],
    }


def _dedupe_findings(findings: list[dict[str, object]]) -> list[dict[str, object]]:
    seen: set[tuple[str, object, str, str]] = set()
    unique: list[dict[str, object]] = []
    for f in findings:
        key = (
            str(f.get("kind", "")),
            f.get("symbol"),
            str(f.get("status", "")),
            str(f.get("reason", "")),
        )
        if key in seen:
            continue
        seen.add(key)
        unique.append(f)
    return unique


def _format_summary(rel_path: str, findings: list[dict[str, object]]) -> str:
    kinds: list[str] = []
    symbols: list[str] = []
    callers: list[str] = []
    impact_files: list[str] = []
    for f in findings:
        k = str(f.get("kind", ""))
        if k and k not in kinds:
            kinds.append(k)
        s = f.get("symbol")
        if isinstance(s, str) and s and s not in symbols:
            symbols.append(s)
        for c in f.get("callers") or ():
            cs = str(c)
            if cs not in callers:
                callers.append(cs)
        for imp in f.get("impact_files") or ():
            imps = str(imp)
            if imps not in impact_files:
                impact_files.append(imps)

    parts = [f"[SYMBOL-GUARD] {rel_path}: {', '.join(kinds)}"]
    if symbols:
        parts.append(f"symbols={','.join(symbols[:6])}")
    if callers:
        preview = ",".join(callers[:4])
        if len(callers) > 4:
            preview += f",+{len(callers) - 4}"
        parts.append(f"callers({len(callers)})={preview}")
    if impact_files:
        preview = ",".join(impact_files[:4])
        if len(impact_files) > 4:
            preview += f",+{len(impact_files) - 4}"
        parts.append(f"impact({len(impact_files)})={preview}")

    summary = " | ".join(parts)
    if len(summary) > _MAX_SUMMARY_LEN:
        summary = summary[: _MAX_SUMMARY_LEN - 3] + "..."
    return summary


def _build_response(
    *,
    tool_name: str,
    payload: dict[str, object],
    event: str,
    file_label: str,
    findings: list[dict[str, object]],
    t0: float,
) -> dict[str, object]:
    summary = _format_summary(file_label, findings)
    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    response: dict[str, object] = {
        "additionalContext": summary,
        "systemMessage": summary,
        "symbolGuard": {
            "status": "warn",
            "event": event,
            "file": file_label,
            "findings": findings,
            "elapsed_ms": elapsed_ms,
        },
    }
    is_codex_or_claude = (
        tool_name in _CODEX_EDIT_TOOLS
        or payload.get("hook_event_name") in ("PreToolUse", "PostToolUse")
        or "hook_event_name" in payload
    )
    if not is_codex_or_claude:
        _, detect_harness, _, _, _ = _get_envelope_helpers()
        if detect_harness is not None:
            try:
                harness = detect_harness(payload)
                harness_val = str(getattr(harness, "value", harness)).lower()
                if harness_val in ("codex", "claude", "claude_code"):
                    is_codex_or_claude = True
            except Exception:
                pass
    if is_codex_or_claude:
        response["hookSpecificOutput"] = {
            "hookEventName": "PreToolUse" if event == "pre" else "PostToolUse",
            "additionalContext": summary,
        }
    return response


def _evaluate_file_op(
    *,
    repo_root: str,
    rel_path: str,
    full_path: str,
    is_create: bool,
    is_delete: bool,
    pairs: list[tuple[str, str]],
    full_content: str | None,
    explicit_symbols: list[str],
    hint_line: int | None,
    event: str,
    symbol_guard: object,
    graph: object,
    is_complete: bool,
) -> tuple[list[dict[str, object]], bool]:
    """Validate a single Python file edit against symbol_guard and an open RepoGraph."""
    findings: list[dict[str, object]] = []
    did_build = False

    # Path validation
    path_check = symbol_guard.validate_target(repo_root, rel_path)
    file_exists = os.path.isfile(full_path)
    if not path_check.ok:
        is_missing_create = (
            is_create
            and path_check.status == symbol_guard.STATUS_HALLUCINATED_PATH
            and str(path_check.reason).startswith("Cannot stat path:")
            and not os.path.lexists(full_path)
        )
        if not is_missing_create:
            findings.append(_check_to_finding(path_check))

    # Explicit symbol/line hints
    for sym in explicit_symbols:
        chk = symbol_guard.validate_target(repo_root, rel_path, symbol=sym, line=hint_line)
        if not chk.ok:
            findings.append(_check_to_finding(chk))

    # Target snippet claimed definitions (existing files only)
    if file_exists and path_check.ok:
        claimed_defs: list[str] = []
        for target_snip, _ in pairs:
            claimed_defs.extend(_extract_claimed_defs(target_snip))
        for def_name in claimed_defs:
            chk = symbol_guard.validate_target(repo_root, rel_path, symbol=def_name)
            if not chk.ok:
                findings.append(_check_to_finding(chk))

    # Replacement / Content imported symbols against local repo modules
    out_snippets = [rep for _, rep in pairs if rep]
    if full_content:
        out_snippets.append(full_content)
    for snip in out_snippets:
        for mod_name, imp_sym in _extract_from_imports(snip):
            mod_rel = _resolve_local_module_rel(repo_root, rel_path, mod_name)
            if mod_rel is None:
                continue
            chk = symbol_guard.validate_target(repo_root, mod_rel, symbol=imp_sym)
            if not chk.ok:
                findings.append(
                    _check_to_finding(
                        chk,
                        reason=f"{chk.reason} (imported from {mod_name} in {rel_path})",
                    )
                )

    old_disk_source: str | None = None
    if file_exists and path_check.ok:
        try:
            with open(full_path, "r", encoding="utf-8", errors="replace") as fh:
                old_disk_source = fh.read()
        except OSError:
            old_disk_source = None

    # Pre-invalidation snapshot in post mode (only when DB is complete)
    prev_db_sigs: dict[str, str] = {}
    prev_callers_by_sym: dict[str, list[str]] = {}
    prev_impact_files: list[str] | None = None
    post_new_sigs: dict[str, str] | None = None

    if is_complete and event == "post":
        prev_db_sigs = _snapshot_db_public_signatures(graph, rel_path)
        if prev_db_sigs and old_disk_source is not None:
            post_new_sigs = _extract_public_signatures(old_disk_source)
            if post_new_sigs is not None:
                changed_syms = [
                    sym_name
                    for sym_name in sorted(prev_db_sigs)
                    if sym_name not in post_new_sigs
                    or post_new_sigs[sym_name] != prev_db_sigs[sym_name]
                ]
                if changed_syms:
                    for sym_name in changed_syms:
                        prev_callers_by_sym[sym_name] = _callers_for_symbol(
                            graph, rel_path, sym_name
                        )
                    prev_impact_files = sorted(
                        graph.impact([rel_path], max_depth=3) - {rel_path}
                    )

    if is_complete:
        if _is_inside_dir(repo_root, full_path):
            graph.update_incremental([full_path])
    else:
        graph.build(repo_root)
        did_build = True

    # Public signature change detection
    old_sigs: dict[str, str] | None = None
    new_sigs: dict[str, str] | None = None
    if event == "post":
        if is_complete and prev_db_sigs and post_new_sigs is not None:
            old_sigs = prev_db_sigs
            new_sigs = post_new_sigs
    else:
        if old_disk_source is not None and _edit_may_affect_signature(
            old_disk_source, pairs, full_content, is_delete
        ):
            old_sigs = _snapshot_db_public_signatures(graph, rel_path)
            if not old_sigs:
                old_sigs = _extract_public_signatures(old_disk_source)
            if is_delete:
                new_sigs = {}
            else:
                proposed: str | None = None
                if full_content is not None:
                    proposed = full_content
                elif pairs:
                    cur_src = old_disk_source
                    applied = False
                    for tgt, rep in pairs:
                        if not tgt:
                            continue
                        if tgt in cur_src:
                            cur_src = cur_src.replace(tgt, rep, 1)
                            applied = True
                        else:
                            tgt_lf = tgt.replace("\r\n", "\n").replace("\r", "\n")
                            cur_lf = cur_src.replace("\r\n", "\n").replace("\r", "\n")
                            if tgt_lf in cur_lf:
                                rep_lf = rep.replace("\r\n", "\n").replace("\r", "\n")
                                cur_src = cur_lf.replace(tgt_lf, rep_lf, 1)
                                applied = True
                    if applied:
                        proposed = cur_src
                if proposed is not None:
                    new_sigs = _extract_public_signatures(proposed)

    if old_sigs and new_sigs is not None:
        impact_files: list[str] | None = prev_impact_files
        for sym_name in sorted(old_sigs):
            old_sig = old_sigs[sym_name]
            if sym_name not in new_sigs:
                reason = f"Public signature removed: {_truncate_sig(old_sig)}"
            elif new_sigs[sym_name] != old_sig:
                reason = (
                    f"Public signature changed: {_truncate_sig(old_sig)} -> "
                    f"{_truncate_sig(new_sigs[sym_name])}"
                )
            else:
                continue

            if event == "post" and is_complete:
                callers = prev_callers_by_sym.get(sym_name, [])
                if impact_files is None:
                    impact_files = []
            else:
                callers = _callers_for_symbol(graph, rel_path, sym_name)
                if impact_files is None:
                    impact_files = sorted(
                        graph.impact([rel_path], max_depth=3) - {rel_path}
                    )

            findings.append(
                {
                    "kind": "SIGNATURE_CHANGE",
                    "symbol": sym_name,
                    "status": "SIGNATURE_CHANGE",
                    "reason": reason,
                    "suggestions": [],
                    "callers": callers,
                    "impact_files": impact_files,
                }
            )

    return findings, did_build


def handle_payload(payload: object, *, event_override: str | None = None) -> dict[str, object]:
    """Evaluate a pre- or post-edit hook payload; returns ``{}`` on fast-path or clean edits."""
    t0 = time.perf_counter()
    repo_root: str | None = None
    try:
        if not isinstance(payload, dict):
            return {}

        tool_name, tool_input = _extract_tool_call(payload)
        if tool_name not in EDIT_TOOLS or tool_input is None:
            return {}

        cwd = _extract_cwd(payload)
        event = _detect_event(payload, event_override)

        if tool_name == "apply_patch":
            patch_text = _extract_patch_text(tool_input)
            if not patch_text or ".py" not in patch_text:
                return {}
            all_ops = _parse_apply_patch(patch_text)
            py_ops = [
                op
                for op in all_ops
                if (
                    isinstance(op.get("path"), str)
                    and str(op["path"]).lower().endswith(".py")
                )
                or (
                    isinstance(op.get("move_to"), str)
                    and str(op["move_to"]).lower().endswith(".py")
                )
            ]
            if not py_ops:
                return {}

            resolved_ops: list[tuple[dict[str, object], str, str, str]] = []
            for op in py_ops:
                raw_path = str(op.get("path") or "")
                raw_move_to = op.get("move_to")
                if raw_path.lower().endswith(".py"):
                    op_root = resolve_repo_root(raw_path, cwd)
                    if op_root is not None:
                        rel_p, full_p = _compute_rel_and_full(raw_path, op_root, cwd)
                        if _is_inside_dir(op_root, full_p):
                            resolved_ops.append((op, op_root, rel_p, full_p))
                if isinstance(raw_move_to, str) and raw_move_to.lower().endswith(".py"):
                    move_root = resolve_repo_root(raw_move_to, cwd)
                    if move_root is not None:
                        move_rel, move_full = _compute_rel_and_full(raw_move_to, move_root, cwd)
                        if _is_inside_dir(move_root, move_full):
                            move_op: dict[str, object] = {
                                "op": "add",
                                "path": raw_move_to,
                                "move_to": None,
                                "pairs": [],
                                "full_content": None,
                            }
                            resolved_ops.append((move_op, move_root, move_rel, move_full))
            if not resolved_ops:
                return {}

            ops_by_root: dict[str, list[tuple[dict[str, object], str, str]]] = {}
            for op, op_root, rel_p, full_p in resolved_ops:
                ops_by_root.setdefault(op_root, []).append((op, rel_p, full_p))

            eligible_roots = {
                op_root: root_ops
                for op_root, root_ops in ops_by_root.items()
                if not _db_exceeds_size_cap(
                    os.path.join(op_root, *CACHE_DB_REL_PATH.split("/"))
                )
            }
            if not eligible_roots:
                return {}

            repo_root = next(iter(eligible_roots))
            symbol_guard, repo_graph = _import_guard_modules(repo_root)
            all_findings: list[dict[str, object]] = []
            files_with_findings: list[str] = []

            for op_root, root_ops in eligible_roots.items():
                db_path = os.path.join(op_root, *CACHE_DB_REL_PATH.split("/"))
                db_existed = os.path.isfile(db_path)
                with repo_graph.RepoGraph.for_repo(op_root) as graph:
                    is_complete = db_existed and (
                        graph.is_build_complete()
                        if hasattr(graph, "is_build_complete")
                        else True
                    )
                    for op, rel_p, full_p in root_ops:
                        op_kind = str(op["op"])
                        op_findings, did_build = _evaluate_file_op(
                            repo_root=op_root,
                            rel_path=rel_p,
                            full_path=full_p,
                            is_create=(op_kind == "add"),
                            is_delete=(op_kind == "delete"),
                            pairs=op["pairs"],  # type: ignore[arg-type]
                            full_content=op["full_content"],  # type: ignore[arg-type]
                            explicit_symbols=[],
                            hint_line=None,
                            event=event,
                            symbol_guard=symbol_guard,
                            graph=graph,
                            is_complete=is_complete,
                        )
                        if did_build:
                            is_complete = True
                        if op_findings:
                            all_findings.extend(op_findings)
                            if rel_p not in files_with_findings:
                                files_with_findings.append(rel_p)

            all_findings = _dedupe_findings(all_findings)
            if not all_findings:
                return {}
            file_label = ",".join(files_with_findings)
            return _build_response(
                tool_name=tool_name,
                payload=payload,
                event=event,
                file_label=file_label,
                findings=all_findings,
                t0=t0,
            )

        target_path = _extract_target_path(tool_input)
        if target_path is None or not target_path.lower().endswith(".py"):
            return {}

        repo_root = resolve_repo_root(target_path, cwd)
        if repo_root is None:
            return {}

        rel_path, full_path = _compute_rel_and_full(target_path, repo_root, cwd)
        db_path = os.path.join(repo_root, *CACHE_DB_REL_PATH.split("/"))
        if _db_exceeds_size_cap(db_path):
            return {}

        pairs, full_content, explicit_symbols, hint_line = _extract_edit_data(tool_input)

        symbol_guard, repo_graph = _import_guard_modules(repo_root)
        db_existed = os.path.isfile(db_path)

        with repo_graph.RepoGraph.for_repo(repo_root) as graph:
            is_complete = db_existed and (
                graph.is_build_complete()
                if hasattr(graph, "is_build_complete")
                else True
            )
            findings, _ = _evaluate_file_op(
                repo_root=repo_root,
                rel_path=rel_path,
                full_path=full_path,
                is_create=(tool_name in CREATE_TOOLS),
                is_delete=False,
                pairs=pairs,
                full_content=full_content,
                explicit_symbols=explicit_symbols,
                hint_line=hint_line,
                event=event,
                symbol_guard=symbol_guard,
                graph=graph,
                is_complete=is_complete,
            )

        findings = _dedupe_findings(findings)
        if not findings:
            return {}

        return _build_response(
            tool_name=tool_name,
            payload=payload,
            event=event,
            file_label=rel_path,
            findings=findings,
            t0=t0,
        )
    except Exception as exc:
        _log_error(repo_root, exc)
        return {}


def _parse_event_arg(argv: list[str]) -> str | None:
    i = 0
    n = len(argv)
    while i < n:
        arg = argv[i]
        if arg == "--event" and i + 1 < n:
            val = argv[i + 1].strip().lower()
            return val if val in ("pre", "post") else None
        if arg.startswith("--event="):
            val = arg.split("=", 1)[1].strip().lower()
            return val if val in ("pre", "post") else None
        i += 1
    return None


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint reading hook JSON from stdin and emitting compact JSON to stdout."""
    try:
        args = sys.argv[1:] if argv is None else list(argv)
        event_override = _parse_event_arg(args)
        stdin_buf = getattr(sys.stdin, "buffer", None)
        if stdin_buf is not None:
            raw = stdin_buf.read().decode("utf-8-sig", errors="replace")
        else:
            raw = sys.stdin.read()
        raw = raw.strip()
        if not raw:
            sys.stdout.write("{}\n")
            return 0
        payload = json.loads(raw)
        result = handle_payload(payload, event_override=event_override)
        sys.stdout.write(json.dumps(result, ensure_ascii=False, separators=(",", ":")) + "\n")
    except Exception as exc:
        _log_error(None, exc)
        try:
            sys.stdout.write("{}\n")
        except Exception:
            pass
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
