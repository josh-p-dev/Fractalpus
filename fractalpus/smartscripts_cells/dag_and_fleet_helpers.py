"""Pure stdlib helpers extracted from dag_executor.py and fleet_ops.py."""

from __future__ import annotations

import importlib.util
import inspect
import json
import logging
import os
import re
import shutil
import site
import tempfile
from collections.abc import Callable, Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

logger = logging.getLogger(__name__)


def _utc_now_iso() -> str:
    return datetime.now(timezone.utc).isoformat()


# ---------------------------------------------------------------------------
# Helpers extracted from fractalpus.smartscripts.dag_executor
# ---------------------------------------------------------------------------

EMBEDDED_S2_INPUT_USD_PER_1M: float = 0.02
EMBEDDED_S2_OUTPUT_USD_PER_1M: float = 0.10

_EMBEDDED_S2_SECRET_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"\bsk-[A-Za-z0-9_-]{8,}"), "REDACTED"),
    (re.compile(r"\bAIza[0-9A-Za-z_-]{16,}"), "REDACTED"),
    (re.compile(r"\bghp_[A-Za-z0-9]{16,}"), "REDACTED"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{16,}"), "REDACTED"),
    (re.compile(r"(?i)\b(Bearer\s+)[A-Za-z0-9._~+/=-]{8,}"), r"\1REDACTED"),
)


def estimate_embedded_s2_cost_usd(
    input_tokens: int,
    output_tokens: int = 0,
    *,
    cache_hit: bool = False,
) -> float:
    """Estimate embedded S2 (OpenRouter DeepSeek V4.1/1214) cost in USD."""
    if cache_hit:
        return 0.0
    in_tok, out_tok = max(0, int(input_tokens)), max(0, int(output_tokens))
    return round(
        (in_tok * EMBEDDED_S2_INPUT_USD_PER_1M + out_tok * EMBEDDED_S2_OUTPUT_USD_PER_1M)
        / 1_000_000.0,
        10,
    )


def _redact_embedded_s2_text(text: str) -> str:
    for pat, repl in _EMBEDDED_S2_SECRET_PATTERNS:
        text = pat.sub(repl, text)
    return text


def _load_openrouter_api_key() -> str | None:
    env_key = os.environ.get("OPENROUTER_API_KEY")
    if isinstance(env_key, str) and env_key.strip():
        return env_key.strip()
    secrets_path = Path.home() / ".fractalpus" / "secrets.json"
    if secrets_path.is_file():
        try:
            data = json.loads(secrets_path.read_text(encoding="utf-8"))
            if isinstance(data, Mapping):
                for key_name in ("OPENROUTER_API_KEY", "openrouter_api_key"):
                    val = data.get(key_name)
                    if isinstance(val, str) and val.strip():
                        return val.strip()
        except (OSError, ValueError):
            pass
    return None


def _invoke_callable(fn: Callable[..., Any], context: Mapping[str, Any]) -> Any:
    try:
        return fn(context)
    except TypeError:
        return fn()


def _invoke_portal_verb_handler(fn: Callable[..., Any], params: Mapping[str, Any], context: Mapping[str, Any]) -> Any:
    try:
        sig = inspect.signature(fn)
    except (TypeError, ValueError):
        return fn(params, context)
    plist = list(sig.parameters.values())
    if any(p.kind == inspect.Parameter.VAR_POSITIONAL for p in plist):
        return fn(params, context)
    pos = [p for p in plist if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)]
    if len(pos) >= 2:
        return fn(params, context)
    if len(pos) == 1:
        return fn(params)
    return fn()


def _extract_portal_verb_params(spec: Mapping[str, Any]) -> dict[str, Any]:
    params: dict[str, Any] = {}
    for key in ("inputs", "input_bindings", "params"):
        if isinstance(spec.get(key), Mapping):
            params.update(spec[key])
    return params


def _extract_g8_verdicts(value: Any) -> list[str]:
    if not isinstance(value, Mapping):
        return []
    valid = {"proceed", "escalate", "hold", "revise"}
    found = [str(value[k]).lower() for k in ("g8_verdict", "verdict") if isinstance(value.get(k), str) and value[k].lower() in valid]
    vs = value.get("verdicts")
    if isinstance(vs, Sequence) and not isinstance(vs, (str, bytes)):
        found.extend(item.lower() for item in vs if isinstance(item, str) and item.lower() in valid)
    return found


def _evaluate_condition(cond: Any, context: Mapping[str, Any], outputs: Mapping[str, Any]) -> Any:
    if callable(cond):
        try:
            return cond(context, outputs)
        except TypeError:
            return cond(context)
    if isinstance(cond, str):
        return context[cond] if cond in context else outputs.get(cond, cond)
    return cond


def _emit_smartscript_live_receipt(
    *,
    script_id: str,
    status: str,
    cost_usd: float = 0.0,
    tokens_used: int = 0,
    native_blood: bool = False,
    elapsed_ms: float = 0.0,
    timestamp_utc: str | None = None,
    store_dir: Path | str | None = None,
    repo_root: Path | str | None = None,
) -> Path | None:
    """Append a structured live SmartScript receipt to ``.ops/smartscripts/receipts.jsonl``."""
    try:
        if store_dir is not None:
            target = Path(store_dir) / "receipts.jsonl"
        elif repo_root is not None:
            target = Path(repo_root) / ".ops" / "smartscripts" / "receipts.jsonl"
        else:
            target = Path(".ops") / "smartscripts" / "receipts.jsonl"
        payload = {
            "script_id": str(script_id),
            "status": "ok" if status == "ok" else "error",
            "cost_usd": float(cost_usd),
            "tokens_used": int(tokens_used),
            "native_blood": bool(native_blood),
            "elapsed_ms": round(float(elapsed_ms), 4),
            "dry_run": False,
            "timestamp_utc": timestamp_utc or _utc_now_iso(),
        }
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n")
        return target
    except OSError:
        return None


_MISSING = object()


def _normalize_sha256(value: str) -> str:
    raw = str(value or "").strip()
    return raw[7:].strip().lower() if raw.lower().startswith("sha256:") else raw.lower()


def _resolve_dotted_path(expr: str, context: Mapping[str, Any]) -> Any:
    current: Any = context
    for seg in (s.strip() for s in expr.split(".") if s.strip()):
        if isinstance(current, Mapping) and seg in current:
            current = current[seg]
        elif isinstance(current, (list, tuple)) and seg.isdigit() and 0 <= int(seg) < len(current):
            current = current[int(seg)]
        else:
            return _MISSING
    return current


def detect_call_graph_cycles(edges: Mapping[str, Sequence[str]]) -> list[tuple[str, ...]]:
    nodes = sorted(set(edges.keys()) | {dst for dsts in edges.values() for dst in dsts})
    seen_cycles: set[tuple[str, ...]] = set()
    cycles: list[tuple[str, ...]] = []
    state: dict[str, int] = {n: 0 for n in nodes}
    stack: list[str] = []

    def _dfs(node: str) -> None:
        state[node] = 1
        stack.append(node)
        for neighbor in sorted(edges.get(node, ())):
            if state.get(neighbor, 0) == 1:
                core = stack[stack.index(neighbor):]
                min_idx = min(range(len(core)), key=lambda i: core[i])
                rotated = core[min_idx:] + core[:min_idx]
                norm = tuple(rotated) + (rotated[0],)
                if norm not in seen_cycles:
                    seen_cycles.add(norm)
                    cycles.append(norm)
            elif state.get(neighbor, 0) == 0:
                _dfs(neighbor)
        stack.pop()
        state[node] = 2

    for node in nodes:
        if state[node] == 0:
            _dfs(node)
    return cycles


def _runner_accepts_child_invoker(runner: Callable[..., Any]) -> bool:
    try:
        params = list(inspect.signature(runner).parameters.values())
    except (TypeError, ValueError):
        return False
    if any(p.kind is inspect.Parameter.VAR_POSITIONAL for p in params):
        return True
    return sum(1 for p in params if p.kind in (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)) >= 2


# ---------------------------------------------------------------------------
# Helpers extracted from fractalpus.smartscripts.fleet_ops
# ---------------------------------------------------------------------------


def _atomic_write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp_name = tempfile.mkstemp(
        dir=str(path.parent),
        prefix=f".{path.name}.",
        suffix=".tmp",
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as fh:
            fh.write(content)
            fh.flush()
            os.fsync(fh.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _atomic_write_json(path: Path, payload: dict[str, Any]) -> None:
    _atomic_write_text(path, json.dumps(payload, indent=2, sort_keys=True) + "\n")


def _validate_repo_root(repo_root: Any) -> tuple[Path | None, dict[str, Any] | None]:
    if not isinstance(repo_root, str) or not repo_root.strip():
        return None, {
            "exit_code": 1,
            "error": "repo_root must be a non-empty string",
        }
    root = Path(repo_root)
    if not root.exists() or not root.is_dir():
        return None, {
            "exit_code": 1,
            "error": f"repo_root does not exist or is not a directory: {repo_root}",
        }
    return root, None


def _extract_p0_count(data: Any) -> tuple[int | None, str | None]:
    if not isinstance(data, dict):
        return None, "audit JSON missing required 'p0_count' or 'summary.by_severity.P0' field"
    summary = data.get("summary")
    by_severity = summary.get("by_severity") if isinstance(summary, dict) else None
    count = None
    for source, key, field_name in (
        (data, "p0_count", "p0_count"),
        (by_severity, "P0", "summary.by_severity.P0"),
    ):
        if not isinstance(source, dict) or key not in source:
            continue
        raw = source[key]
        if isinstance(raw, bool) or not isinstance(raw, int) or raw < 0:
            return None, f"invalid '{field_name}' (must be a non-negative integer)"
        if count is not None and raw != count:
            return None, "conflicting audit counts for 'p0_count' and 'summary.by_severity.P0'"
        count = raw
    if count is None:
        return None, "audit JSON missing required 'p0_count' or 'summary.by_severity.P0' field"
    return count, None


_SAFE_EPHEMERAL_ROOT_FILES: frozenset[str] = frozenset(
    {
        "DONE.json",
        "deliverable.md",
        "SHIFT_HANDOFF.md",
        "SHIFT_HANDOFF.json",
    }
)
_SAFE_EPHEMERAL_CACHE_DIRS: frozenset[str] = frozenset(
    {
        "__pycache__",
        ".pytest_cache",
        ".ruff_cache",
        ".mypy_cache",
    }
)


def _is_safe_ephemeral_worktree_path(rel_path: str) -> bool:
    """Return True if an untracked worktree-relative path is a safe ephemeral artifact."""
    norm = str(rel_path).strip().replace("\\", "/")
    if norm.startswith('"') and norm.endswith('"') and len(norm) >= 2:
        norm = norm[1:-1]
    while norm.startswith("./"):
        norm = norm[2:]
    norm = norm.rstrip("/")
    if not norm:
        return False
    if norm in _SAFE_EPHEMERAL_ROOT_FILES:
        return True
    if norm == ".ops" or norm.startswith(".ops/"):
        return True
    return any(part in _SAFE_EPHEMERAL_CACHE_DIRS for part in norm.split("/"))


def _classify_worktree_dirty_entries(status_output: str) -> tuple[list[str], list[str]]:
    """Classify ``git status --porcelain`` lines into ``(safe_ephemeral, unsafe_dirty)``."""
    safe_ephemeral: list[str] = []
    unsafe_dirty: list[str] = []
    for raw_line in status_output.splitlines():
        line = raw_line.rstrip("\r\n")
        if not line:
            continue
        if len(line) < 4:
            unsafe_dirty.append(line)
            continue
        status_code = line[:2]
        rel_path = line[3:]
        if status_code == "??" and _is_safe_ephemeral_worktree_path(rel_path):
            safe_ephemeral.append(rel_path)
        else:
            unsafe_dirty.append(line)
    return safe_ephemeral, unsafe_dirty


def _norm_rel_test_path(path_str: str) -> str:
    norm = str(path_str).strip().replace("\\", "/")
    while norm.startswith("./"):
        norm = norm[2:]
    return norm


def _is_changed_test_file(rel_path: str) -> bool:
    norm = _norm_rel_test_path(rel_path)
    if not norm.startswith("tests/") or norm.startswith("tests/fixtures/"):
        return False
    name = norm.rsplit("/", 1)[-1]
    return (name.startswith("test_") and name.endswith(".py")) or name.endswith("_test.py")


_PYTEST_SCAN_SKIP_DIRS: frozenset[str] = frozenset(
    {
        ".git",
        ".hg",
        ".svn",
        ".ops",
        ".venv",
        "venv",
        "env",
        "node_modules",
        "__pycache__",
        ".pytest_cache",
        ".mypy_cache",
        ".ruff_cache",
        ".tox",
        ".nox",
        "build",
        "dist",
        "target",
        "site-packages",
    }
)
_WINDOWS_VALID_EXEC_EXTS: frozenset[str] = frozenset({".exe", ".cmd", ".bat", ".com"})
_ISOLATED_PYTEST_RUNNER_CODE = (
    "import pytest, sys; "
    "repo_root = sys.argv.pop(1); "
    "sys.path.insert(0, repo_root); "
    "raise SystemExit(pytest.main(sys.argv[1:]))"
)
_PYTEST_PYTHONPATH_RE = re.compile(r"(?m)^\s*pythonpath\s*=")


def _is_within_path(candidate: Path, parent: Path) -> bool:
    try:
        candidate.resolve().relative_to(parent.resolve())
        return True
    except (OSError, ValueError):
        return False


def _is_in_consumer_venv(candidate: Path, abs_root: Path) -> bool:
    return any(_is_within_path(candidate, abs_root / v) for v in (".venv", "venv"))


def _is_valid_executable_file(path: Path) -> bool:
    if not path.is_file():
        return False
    if os.name == "nt":
        raw_pathext = os.environ.get("PATHEXT", ".COM;.EXE;.BAT;.CMD")
        env_exts = {
            ext.strip().lower()
            for ext in raw_pathext.split(";")
            if ext.strip().startswith(".")
        }
        allowed = (env_exts & _WINDOWS_VALID_EXEC_EXTS) or _WINDOWS_VALID_EXEC_EXTS
        return path.suffix.lower() in allowed
    return os.access(path, os.X_OK)


def _has_python_tests(root: Path) -> bool:
    """Return True if a consumer repo has discoverable Python pytest files (including nested layouts)."""
    for _dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        dirnames[:] = [
            d for d in dirnames
            if d not in _PYTEST_SCAN_SKIP_DIRS and not d.endswith(".egg-info")
        ]
        for fname in filenames:
            if (fname.startswith("test_") and fname.endswith(".py")) or fname.endswith("_test.py"):
                return True
    return False


def _has_installed_pytest(root: Path) -> bool:
    """Return True iff the active interpreter has an isolated-safe installed ``pytest``."""
    spec = importlib.util.find_spec("pytest")
    if spec is None:
        return False
    origin = getattr(spec, "origin", None)
    if not origin:
        return False
    resolved_origin = Path(origin).resolve()
    abs_root = root.resolve()
    if _is_within_path(resolved_origin, abs_root) and not _is_in_consumer_venv(resolved_origin, abs_root):
        return False
    # Under `python -I`, user site-packages and PYTHONPATH entries are excluded.
    user_site = getattr(site, "USER_SITE", None)
    if user_site and _is_within_path(resolved_origin, Path(user_site)):
        return False
    raw_pypath = os.environ.get("PYTHONPATH", "")
    if raw_pypath:
        site_roots: list[Path] = []
        try:
            site_roots.extend(Path(p) for p in site.getsitepackages() if p)
        except (AttributeError, OSError) as exc:
            logger.debug("site.getsitepackages() unavailable: %s", exc)
        if not any(_is_within_path(resolved_origin, sp) for sp in site_roots):
            pypath_dirs = [Path(p) for p in raw_pypath.split(os.pathsep) if p.strip()]
            if any(_is_within_path(resolved_origin, pp) for pp in pypath_dirs):
                return False
    return True


def _consumer_configures_pytest_pythonpath(root: Path) -> bool:
    """Return True if the consumer repo explicitly configures pytest ``pythonpath``."""
    for fname in ("pyproject.toml", "pytest.ini", "setup.cfg", "tox.ini"):
        cfg_path = root / fname
        if not cfg_path.is_file():
            continue
        try:
            text = cfg_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if _PYTEST_PYTHONPATH_RE.search(text):
            return True
    return False


def _resolve_external_pytest_bin(root: Path) -> str | None:
    """Locate a verified platform-native ``pytest`` executable in the repo venv or on ``PATH``."""
    abs_root = root.resolve()
    rel_candidates = (
        (
            Path("Scripts") / "pytest.exe",
            Path("Scripts") / "pytest.cmd",
            Path("Scripts") / "pytest.bat",
        )
        if os.name == "nt"
        else (Path("bin") / "pytest",)
    )
    for venv_name in (".venv", "venv"):
        for rel in rel_candidates:
            cand = (abs_root / venv_name / rel).resolve()
            if _is_valid_executable_file(cand):
                return str(cand)
    found = shutil.which("pytest")
    if not found:
        return None
    resolved = Path(found).resolve()
    if _is_within_path(resolved, abs_root) and not _is_in_consumer_venv(resolved, abs_root):
        return None
    if _is_valid_executable_file(resolved):
        return str(resolved)
    return None


_PRE_PR_MIN_TIMEOUT_S: float = 180.0
_PRE_PR_MAX_TIMEOUT_S: float = 600.0


def _compute_pre_pr_timeout_s(
    check_count: int,
    *,
    min_timeout_s: float = _PRE_PR_MIN_TIMEOUT_S,
) -> float:
    """Scale pre-PR subprocess timeout dynamically under parallel load (floor 180s)."""
    cpu_count = max(1, os.cpu_count() or 4)
    load_factor = max(1.0, float(max(1, check_count)) / max(1.0, cpu_count / 2.0))
    return min(_PRE_PR_MAX_TIMEOUT_S, max(float(min_timeout_s), round(float(min_timeout_s) * load_factor, 1)))


def _is_python_or_packaging_path(rel_path: str) -> bool:
    """Return True when a changed path affects Python code, packaging, or CI workflows."""
    norm = str(rel_path).replace("\\", "/").lstrip("./")
    low = norm.lower()
    base = low.rsplit("/", 1)[-1]
    if low.endswith((".py", ".pyi")):
        return True
    if base == "pyproject.toml" or base.startswith(("setup.", "requirements")):
        return True
    return low.startswith(".github/workflows/")
