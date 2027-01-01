"""Universal repository auto-profiler for Fractalpus (pure Python 3.10+ stdlib).

Detects languages, frameworks, package managers, monorepo layout, Docker files,
CI providers/workflows, canonical build/test/lint/typecheck commands, primary
stack summary, and suggested project rules without executing arbitrary repo code.

CLI usage:
    python -B scripts/repo_profiler.py [--repo PATH] [--json] [--summary] [--pre-pr-plan]
"""
from __future__ import annotations

import argparse
import json
import os
import re
import subprocess
import sys
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

try:
    from scripts._sibling_loader import (
        load_sibling_module as _load_sibling_module,
        try_load_sibling_module as _try_load_sibling_module,
    )
except ImportError:
    try:
        from _sibling_loader import (  # type: ignore[no-redef]
            load_sibling_module as _load_sibling_module,
            try_load_sibling_module as _try_load_sibling_module,
        )
    except ImportError:
        import importlib.util as _importlib_util

        _sl_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        _sl_spec = _importlib_util.spec_from_file_location("scripts._sibling_loader", _sl_path)
        if _sl_spec is None or _sl_spec.loader is None:
            raise ImportError(f"Unable to load _sibling_loader from {_sl_path}")
        _sl_mod = _importlib_util.module_from_spec(_sl_spec)
        sys.modules.setdefault("scripts._sibling_loader", _sl_mod)
        _sl_spec.loader.exec_module(_sl_mod)
        _load_sibling_module = _sl_mod.load_sibling_module
        _try_load_sibling_module = _sl_mod.try_load_sibling_module

try:
    from fractalpus.polyglot_onboard import (
        detect_python_test_command as _detect_python_test_command,
        preview_onboarding as _preview_onboarding,
    )
except ImportError:  # pragma: no cover - direct script invocation or stale wheel fallback
    _po_mod = _load_sibling_module(
        "polyglot_onboard",
        base_dir=Path(__file__).resolve().parent.parent / "fractalpus",
        cache_name="_fractalpus_local_polyglot_onboard",
    )
    _detect_python_test_command = _po_mod.detect_python_test_command
    _preview_onboarding = _po_mod.preview_onboarding

try:
    from scripts.summary_emitter import emit_summary
except ImportError:
    try:
        from summary_emitter import emit_summary
    except ImportError:
        _se_mod = _try_load_sibling_module("summary_emitter")
        if _se_mod is not None:
            emit_summary = _se_mod.emit_summary
        else:
            def emit_summary(payload: Any, stream: Any = None) -> None:
                (stream or sys.stdout).write(json.dumps(payload, separators=(",", ":"), sort_keys=True) + "\n")

try:
    import tomllib as _tomllib  # Python 3.11+
except ModuleNotFoundError:  # Python 3.10 fallback
    _tomllib = None

SKIP_DIRS: frozenset[str] = frozenset({
    ".git",
    "node_modules",
    ".venv",
    "venv",
    "target",
    "dist",
    "build",
    "__pycache__",
    ".pytest_cache",
    ".next",
    ".tox",
    ".worktrees",
    "worktrees",
})


def _is_worktree_rel_path(rel_path: str) -> bool:
    parts = [p for p in rel_path.replace("\\", "/").split("/") if p]
    if any(p in {".worktrees", "worktrees"} for p in parts):
        return True
    return any(parts[i] == ".ops" and parts[i + 1] == "worktrees" for i in range(len(parts) - 1))

_DOCKER_COMPOSE_RE = re.compile(
    r"^(?:docker-)?compose(?:[.-][A-Za-z0-9_-]+)?\.ya?ml$",
    re.IGNORECASE,
)
_REQ_FILE_RE = re.compile(r"^requirements(?:[.-][A-Za-z0-9_-]+)?\.txt$", re.IGNORECASE)
_DEP_NAME_RE = re.compile(r"^\s*([A-Za-z0-9][A-Za-z0-9._-]*)")
_PY_TEST_FILE_RE = re.compile(r"^(?:test_.+\.py|.+_test\.py)$")
_GITHUB_SCP_RE = re.compile(
    r"^[^/@\s:]+@(?P<host>github\.com):(?P<path>[^?\s#]+)$",
    re.IGNORECASE,
)
_GITHUB_URL_SCHEMES: frozenset[str] = frozenset({"https", "http", "ssh", "git"})

_PYTHON_FRAMEWORK_MAP: dict[str, str] = {
    "django": "django",
    "fastapi": "fastapi",
    "flask": "flask",
    "flax": "jax",
    "jax": "jax",
    "jaxlib": "jax",
    "keras": "tensorflow",
    "lightning": "pytorch",
    "mkdocs": "mkdocs",
    "mkdocs-material": "mkdocs",
    "pytorch": "pytorch",
    "pytorch-lightning": "pytorch",
    "scikit-learn": "scikit-learn",
    "sklearn": "scikit-learn",
    "sphinx": "sphinx",
    "tensorflow": "tensorflow",
    "tensorflow-cpu": "tensorflow",
    "tensorflow-gpu": "tensorflow",
    "torch": "pytorch",
    "transformers": "transformers",
}

_JS_FRAMEWORK_MAP: dict[str, str] = {
    "@biomejs/biome": "biome",
    "@cloudflare/vitest-pool-workers": "cloudflare-workers",
    "@cloudflare/workers-types": "cloudflare-workers",
    "@docusaurus/core": "docusaurus",
    "@playwright/test": "playwright",
    "@sveltejs/kit": "sveltekit",
    "astro": "astro",
    "docusaurus": "docusaurus",
    "eslint": "eslint",
    "hono": "hono",
    "jest": "jest",
    "miniflare": "cloudflare-workers",
    "next": "nextjs",
    "playwright": "playwright",
    "react": "react",
    "vite": "vite",
    "vitest": "vitest",
    "vue": "vue",
    "wrangler": "cloudflare-workers",
}

_ML_FRAMEWORKS: frozenset[str] = frozenset({
    "jax",
    "pytorch",
    "scikit-learn",
    "tensorflow",
    "transformers",
})

_DOCS_FRAMEWORKS: frozenset[str] = frozenset({
    "docusaurus",
    "mkdocs",
    "sphinx",
})

_FRAMEWORK_DISPLAY: dict[str, str] = {
    "astro": "Astro",
    "biome": "Biome",
    "cloudflare-workers": "Cloudflare Workers",
    "django": "Django",
    "docusaurus": "Docusaurus",
    "eslint": "ESLint",
    "fastapi": "FastAPI",
    "flask": "Flask",
    "hono": "Hono",
    "jax": "JAX",
    "jest": "Jest",
    "mkdocs": "MkDocs",
    "nextjs": "Next.js",
    "playwright": "Playwright",
    "pytorch": "PyTorch",
    "react": "React",
    "scikit-learn": "scikit-learn",
    "sphinx": "Sphinx",
    "sveltekit": "SvelteKit",
    "tensorflow": "TensorFlow",
    "transformers": "Transformers",
    "vite": "Vite",
    "vitest": "Vitest",
    "vue": "Vue",
}

_WRANGLER_FILES: frozenset[str] = frozenset({"wrangler.toml", "wrangler.jsonc", "wrangler.json"})

_MODERN_CONFIG_FRAMEWORK_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"^wrangler\.(?:toml|jsonc|json)$"), "cloudflare-workers"),
    (re.compile(r"^astro\.config\.(?:js|mjs|cjs|ts)$"), "astro"),
    (re.compile(r"^svelte\.config\.(?:js|mjs|cjs|ts)$"), "sveltekit"),
    (re.compile(r"^vitest\.config\.(?:js|mjs|cjs|ts|mts|cts)$"), "vitest"),
    (re.compile(r"^jest\.config\.(?:js|mjs|cjs|ts|mts|cts)$"), "jest"),
    (re.compile(r"^playwright\.config\.(?:js|mjs|cjs|ts|mts|cts)$"), "playwright"),
    (re.compile(r"^biome\.jsonc?$"), "biome"),
    (re.compile(r"^eslint\.config\.(?:js|mjs|cjs|ts|mts|cts)$"), "eslint"),
    (re.compile(r"^\.eslintrc"), "eslint"),
)

_TS_EXTS: frozenset[str] = frozenset({".ts", ".tsx", ".mts", ".cts"})
_JS_EXTS: frozenset[str] = frozenset({".js", ".jsx", ".mjs", ".cjs"})
_CPP_EXTS: frozenset[str] = frozenset({".cpp", ".cc", ".cxx", ".hpp", ".hh", ".hxx", ".c", ".h"})
_DOC_EXTS: frozenset[str] = frozenset({".md", ".mdx", ".rst"})


def _read_text_safe(path: Path) -> str:
    try:
        return path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return ""


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    raw = _read_text_safe(path)
    if not raw.strip():
        return None
    try:
        data = json.loads(raw)
    except (json.JSONDecodeError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _strip_toml_comment(line: str) -> str:
    """Strip trailing `# ...` comments outside quoted strings."""
    in_single = False
    in_double = False
    escaped = False
    for idx, ch in enumerate(line):
        if escaped:
            escaped = False
            continue
        if ch == "\\" and in_double:
            escaped = True
            continue
        if ch == "'" and not in_double:
            in_single = not in_single
        elif ch == '"' and not in_single:
            in_double = not in_double
        elif ch == "#" and not in_single and not in_double:
            return line[:idx]
    return line


def _parse_toml_string_items(raw_items: str) -> list[str]:
    return [m.group(1) if m.group(1) is not None else m.group(2) for m in re.finditer(r'"([^"]*)"|\'([^\']*)\'', raw_items)]


def _parse_toml_fallback(text: str) -> dict[str, Any]:
    """Minimal stdlib Python 3.10 TOML parser for pyproject.toml & Cargo.toml."""
    root: dict[str, Any] = {}
    current: dict[str, Any] = root
    lines = text.splitlines()
    idx = 0
    while idx < len(lines):
        raw_line = _strip_toml_comment(lines[idx]).strip()
        idx += 1
        if not raw_line:
            continue

        sec_match = re.match(r"^\[\[?([^\[\]]+)\]\]?$", raw_line)
        if sec_match:
            sec_path = [part.strip().strip('"').strip("'") for part in sec_match.group(1).split(".") if part.strip()]
            node: dict[str, Any] = root
            for part in sec_path:
                existing = node.get(part)
                if not isinstance(existing, dict):
                    existing = {}
                    node[part] = existing
                node = existing
            current = node
            continue

        kv_match = re.match(r'^([A-Za-z0-9_.-]+|"[^"]+"|\'[^\']+\')\s*=\s*(.*)$', raw_line)
        if not kv_match:
            continue
        key = kv_match.group(1).strip().strip('"').strip("'")
        val = kv_match.group(2).strip()
        if not val:
            continue

        if val.startswith("["):
            buf = val
            while "]" not in buf and idx < len(lines):
                buf += " " + _strip_toml_comment(lines[idx]).strip()
                idx += 1
            if "]" in buf:
                inner = buf[1 : buf.rfind("]")]
                current[key] = _parse_toml_string_items(inner)
            else:
                current[key] = []
        elif val.startswith('"') or val.startswith("'"):
            items = _parse_toml_string_items(val)
            current[key] = items[0] if items else ""
        elif val.startswith("{"):
            # Record table presence for keys like `torch = {version = "^2.0"}`
            current[key] = {"_inline": True}
        elif val.lower() in ("true", "false"):
            current[key] = val.lower() == "true"
        else:
            current[key] = val
    return root


def _load_toml(path: Path) -> dict[str, Any]:
    text = _read_text_safe(path)
    if not text.strip():
        return {}
    if _tomllib is not None:
        try:
            data = _tomllib.loads(text)
            if isinstance(data, dict):
                return data
        except Exception:
            pass
    return _parse_toml_fallback(text)


def _normalize_py_dep(spec: str) -> str:
    m = _DEP_NAME_RE.match(spec)
    if not m:
        return ""
    return re.sub(r"[-_.]+", "-", m.group(1).lower())


def _collect_python_deps_from_pyproject(data: dict[str, Any]) -> set[str]:
    deps: set[str] = set()
    project = data.get("project")
    if isinstance(project, dict):
        raw_deps = project.get("dependencies")
        if isinstance(raw_deps, list):
            for item in raw_deps:
                if isinstance(item, str):
                    name = _normalize_py_dep(item)
                    if name:
                        deps.add(name)
        opt_deps = project.get("optional-dependencies")
        if isinstance(opt_deps, dict):
            for group_items in opt_deps.values():
                if isinstance(group_items, list):
                    for item in group_items:
                        if isinstance(item, str):
                            name = _normalize_py_dep(item)
                            if name:
                                deps.add(name)

    dep_groups = data.get("dependency-groups")
    if isinstance(dep_groups, dict):
        for group_items in dep_groups.values():
            if isinstance(group_items, list):
                for item in group_items:
                    if isinstance(item, str):
                        name = _normalize_py_dep(item)
                        if name:
                            deps.add(name)

    tool = data.get("tool")
    if isinstance(tool, dict):
        poetry = tool.get("poetry")
        if isinstance(poetry, dict):
            for section in ("dependencies", "dev-dependencies"):
                sec_map = poetry.get(section)
                if isinstance(sec_map, dict):
                    for key in sec_map:
                        name = _normalize_py_dep(str(key))
                        if name and name != "python":
                            deps.add(name)
            groups = poetry.get("group")
            if isinstance(groups, dict):
                for grp in groups.values():
                    if isinstance(grp, dict) and isinstance(grp.get("dependencies"), dict):
                        for key in grp["dependencies"]:
                            name = _normalize_py_dep(str(key))
                            if name and name != "python":
                                deps.add(name)
    return deps


def _collect_python_deps_from_requirements(path: Path) -> set[str]:
    deps: set[str] = set()
    for line in _read_text_safe(path).splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("-"):
            continue
        name = _normalize_py_dep(stripped)
        if name:
            deps.add(name)
    return deps


def _collect_python_deps_from_setup_cfg(path: Path) -> set[str]:
    deps: set[str] = set()
    in_install = False
    for line in _read_text_safe(path).splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_install = False
            continue
        if stripped.startswith("install_requires"):
            in_install = True
            _, sep, after = stripped.partition("=")
            if sep and after.strip():
                name = _normalize_py_dep(after)
                if name:
                    deps.add(name)
            continue
        if in_install:
            if not line.startswith((" ", "\t")):
                in_install = False
                continue
            if stripped and not stripped.startswith("#"):
                name = _normalize_py_dep(stripped)
                if name:
                    deps.add(name)
    return deps


def _collect_python_deps_from_setup_py(path: Path) -> set[str]:
    deps: set[str] = set()
    text = _read_text_safe(path)
    for m in re.finditer(r"install_requires\s*=\s*\[([^\]]*)\]", text, re.DOTALL):
        for item in _parse_toml_string_items(m.group(1)):
            name = _normalize_py_dep(item)
            if name:
                deps.add(name)
    return deps


def _parse_pnpm_workspaces(path: Path) -> list[str]:
    items: list[str] = []
    in_packages = False
    for line in _read_text_safe(path).splitlines():
        stripped = _strip_toml_comment(line).strip()
        if not stripped:
            continue
        if re.match(r"^packages\s*:\s*$", stripped):
            in_packages = True
            continue
        if in_packages:
            m = re.match(r"^-\s*(.+)$", stripped)
            if m:
                val = m.group(1).strip().strip('"').strip("'")
                if val:
                    items.append(val)
            elif not line.startswith((" ", "\t")):
                in_packages = False
    return items


def _parse_go_work(path: Path) -> list[str]:
    items: list[str] = []
    in_use_block = False
    for raw in _read_text_safe(path).splitlines():
        line = raw.split("//", 1)[0].strip()
        if not line:
            continue
        if in_use_block:
            if line == ")":
                in_use_block = False
                continue
            val = line.strip('"').strip("'")
            if val:
                items.append(val)
            continue
        if re.match(r"^use\s*\($", line):
            in_use_block = True
            continue
        m = re.match(r"^use\s+(.+)$", line)
        if m:
            val = m.group(1).strip().strip('"').strip("'")
            if val and not val.startswith("("):
                items.append(val)
    return items


def _walk_repo_files(root: Path, max_depth: int) -> list[str]:
    """Return sorted repo-relative POSIX paths up to max_depth, skipping SKIP_DIRS."""
    rel_files: list[str] = []
    depth_limit = max(0, int(max_depth))
    for dirpath, dirnames, filenames in os.walk(root, followlinks=False):
        rel_dir = Path(dirpath).relative_to(root)
        rel_parts = () if str(rel_dir) == "." else rel_dir.parts
        cur_depth = len(rel_parts)
        if cur_depth >= depth_limit:
            dirnames[:] = []
        else:
            dirnames[:] = sorted(
                d
                for d in dirnames
                if d not in SKIP_DIRS
                and not (d == "worktrees" and rel_parts and rel_parts[-1] == ".ops")
            )
        for name in sorted(filenames):
            if str(rel_dir) == ".":
                rel_files.append(name)
            else:
                rel_files.append((rel_dir / name).as_posix())
    return sorted(rel_files)


def _is_dockerfile(filename: str) -> bool:
    if filename == "Dockerfile" or filename.startswith("Dockerfile."):
        return True
    if filename.lower().endswith(".dockerfile"):
        return True
    return False


def parse_github_remote(url: str) -> str | None:
    """Parse a GitHub remote URL strictly into canonical `owner/repo`, or None."""
    if not isinstance(url, str):
        return None
    raw = url.strip()
    if not raw or any(ch.isspace() for ch in raw):
        return None

    scp_match = _GITHUB_SCP_RE.match(raw)
    if scp_match:
        rel_path = scp_match.group("path")
    else:
        parsed = urlsplit(raw)
        if parsed.scheme.lower() not in _GITHUB_URL_SCHEMES:
            return None
        try:
            _ = parsed.port
        except ValueError:
            return None
        if (parsed.hostname or "").lower() != "github.com":
            return None
        rel_path = parsed.path

    cleaned = rel_path.strip("/")
    if cleaned.endswith(".git"):
        cleaned = cleaned[:-4]
    parts = [p for p in cleaned.split("/") if p]
    if len(parts) < 2:
        return None
    owner, repo = parts[0], parts[1]
    if owner in {".", ".."} or repo in {".", ".."}:
        return None
    if ":" in owner or ":" in repo or any(ch.isspace() for ch in owner) or any(ch.isspace() for ch in repo):
        return None
    return f"{owner}/{repo}"


def detect_github_repo(repo_dir: str | Path) -> str | None:
    """Detect `owner/repo` from `git remote get-url origin` if it points at GitHub."""
    root = Path(repo_dir)
    try:
        proc = subprocess.run(
            ["git", "-C", str(root), "remote", "get-url", "origin"],
            capture_output=True,
            text=True,
            timeout=5,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    return parse_github_remote(proc.stdout.strip())


_PRE_PR_STAGES: tuple[str, ...] = ("lint", "typecheck", "test", "build")
_MACHINE_LOCAL_WIN_RE = re.compile(r"[A-Za-z]:(?:\\{1,2}|/)Users(?:\\{1,2}|/)", re.IGNORECASE)
_MACHINE_LOCAL_POSIX_RE = re.compile(r"(?:^|[\s'\"=])/(?:Users|home)/", re.IGNORECASE)
_FRACTALPUS_DRIVE_RE = re.compile(r"[A-Za-z]:(?:\\{1,2}|/)fractalpus(?=$|[\\/])", re.IGNORECASE)
_FRACTALPUS_ORG_BUS_RE = re.compile(r"scripts(?:\\{1,2}|/)org_bus\.py", re.IGNORECASE)
_FRACTALPUS_INTERNAL_SCRIPTS: tuple[str, ...] = (
    "borax_stub_audit.py",
    "anti_theater_guard.py",
    "check_public_hygiene.py",
    "oss_shield_check.py",
)


def is_fractalpus_repo(repo_root: str | Path) -> bool:
    """Return True only when repo_root is the Fractalpus repository itself."""
    root = Path(repo_root).expanduser().resolve()
    plugin_json = root / "plugin.json"
    if not plugin_json.is_file():
        return False
    data = _read_json_safe(plugin_json)
    if not data or str(data.get("name") or "").strip().lower() != "fractalpus":
        return False
    return (
        (root / "fractalpus" / "_build_backend.py").is_file()
        or (root / "scripts" / "org_bus.py").is_file()
    )


def _is_leaked_command(cmd: str, *, is_self: bool) -> bool:
    if _MACHINE_LOCAL_WIN_RE.search(cmd) or _MACHINE_LOCAL_POSIX_RE.search(cmd):
        return True
    if not is_self:
        if _FRACTALPUS_DRIVE_RE.search(cmd) or _FRACTALPUS_ORG_BUS_RE.search(cmd):
            return True
        lower_cmd = cmd.lower()
        if any(script in lower_cmd for script in _FRACTALPUS_INTERNAL_SCRIPTS):
            return True
    return False


def build_pre_pr_verify_plan(
    profile: dict[str, Any],
    *,
    is_self: bool = False,
) -> dict[str, Any]:
    """Build a deterministic, stack-adaptive pre-PR verification plan."""
    raw_cmds = profile.get("commands") if isinstance(profile.get("commands"), dict) else {}
    raw_pkgs = profile.get("packages") if isinstance(profile.get("packages"), list) else []

    steps: list[dict[str, Any]] = []
    commands: list[str] = []
    seen: set[str] = set()

    for stage in _PRE_PR_STAGES:
        stage_set: set[str] = set()
        stage_vals = raw_cmds.get(stage)
        if isinstance(stage_vals, list):
            for item in stage_vals:
                if isinstance(item, str):
                    cmd = item.strip()
                    if cmd and not _is_leaked_command(cmd, is_self=is_self):
                        stage_set.add(cmd)
        pkg_key = f"{stage}_cmd"
        for pkg in raw_pkgs:
            if isinstance(pkg, dict):
                item = pkg.get(pkg_key)
                if isinstance(item, str):
                    cmd = item.strip()
                    if cmd and not _is_leaked_command(cmd, is_self=is_self):
                        stage_set.add(cmd)
        for cmd in sorted(stage_set):
            if cmd not in seen:
                seen.add(cmd)
                steps.append({"stage": stage, "command": cmd, "required": True})
                commands.append(cmd)

    return {
        "schema_version": "1.0",
        "is_fractalpus_self": bool(is_self),
        "primary_stack": str(profile.get("primary_stack") or "Generic"),
        "steps": steps,
        "commands": commands,
    }


def _detect_ci(root: Path) -> dict[str, list[str]]:
    providers: set[str] = set()
    workflows: set[str] = set()

    gh_wf_dir = root / ".github" / "workflows"
    if gh_wf_dir.is_dir():
        for entry in sorted(gh_wf_dir.iterdir()):
            if entry.is_file() and entry.suffix.lower() in (".yml", ".yaml"):
                providers.add("github-actions")
                workflows.add(entry.relative_to(root).as_posix())

    for gitlab_name in (".gitlab-ci.yml", ".gitlab-ci.yaml"):
        if (root / gitlab_name).is_file():
            providers.add("gitlab-ci")
            workflows.add(gitlab_name)

    for circle_name in (".circleci/config.yml", ".circleci/config.yaml"):
        if (root / circle_name).is_file():
            providers.add("circleci")
            workflows.add(circle_name)

    return {
        "providers": sorted(providers),
        "workflows": sorted(workflows),
    }


def _build_primary_stack(
    *,
    languages: list[str],
    frameworks: list[str],
    package_managers: list[str],
    commands: dict[str, list[str]],
) -> str:
    segments: list[str] = []
    fw_set = set(frameworks)
    pm_set = set(package_managers)
    all_cmds = " ".join(cmd for group in commands.values() for cmd in group)

    if "python" in languages:
        py_notes: list[str] = []
        for fw in ("fastapi", "django", "flask", "pytorch", "transformers", "tensorflow", "jax", "scikit-learn"):
            if fw in fw_set:
                py_notes.append(_FRAMEWORK_DISPLAY[fw])
        for tool in ("pytest", "ruff", "mypy", "pyright"):
            if tool in all_cmds:
                py_notes.append(tool)
        if not py_notes:
            for pm in ("uv", "poetry"):
                if pm in pm_set:
                    py_notes.append(pm)
        # Cap parenthetical tokens to stay crisp
        if py_notes:
            segments.append(f"Python ({', '.join(py_notes[:4])})")
        else:
            segments.append("Python")

    if "typescript" in languages or "javascript" in languages:
        js_label = "TypeScript" if "typescript" in languages else "JavaScript"
        js_fws = [_FRAMEWORK_DISPLAY[fw] for fw in ("nextjs", "react", "vue", "vite", "docusaurus") if fw in fw_set]
        if js_fws:
            js_label = f"{js_label} / {js_fws[0]}"
        js_pm = next((pm for pm in ("pnpm", "yarn", "bun", "npm") if pm in pm_set), "")
        if js_pm:
            js_label = f"{js_label} ({js_pm})"
        segments.append(js_label)

    if "rust" in languages:
        segments.append("Rust (cargo)" if "cargo" in pm_set else "Rust")

    if "go" in languages:
        segments.append("Go")

    if "java" in languages:
        java_pm = next((pm for pm in ("gradle", "maven") if pm in pm_set), "")
        segments.append(f"Java ({java_pm})" if java_pm else "Java")

    if "cpp" in languages:
        segments.append("C++ (cmake)" if "cmake" in pm_set else "C++")

    if "ml" in languages and "python" not in languages:
        ml_fws = [_FRAMEWORK_DISPLAY[fw] for fw in sorted(_ML_FRAMEWORKS) if fw in fw_set]
        segments.append(f"ML ({', '.join(ml_fws[:3])})" if ml_fws else "ML")

    if "docs" in languages and not segments:
        doc_fws = [_FRAMEWORK_DISPLAY[fw] for fw in sorted(_DOCS_FRAMEWORKS) if fw in fw_set]
        segments.append(f"Docs ({', '.join(doc_fws)})" if doc_fws else "Docs")
    elif "docs" in languages and ("mkdocs" in fw_set or "sphinx" in fw_set):
        doc_fws = [_FRAMEWORK_DISPLAY[fw] for fw in ("mkdocs", "sphinx") if fw in fw_set]
        if doc_fws:
            segments.append(f"Docs ({', '.join(doc_fws)})")

    return " + ".join(segments) if segments else "Generic"


def _build_suggested_rules(
    *,
    languages: list[str],
    frameworks: list[str],
    commands: dict[str, list[str]],
    monorepo: dict[str, Any],
    docker: dict[str, Any],
    ci: dict[str, list[str]],
) -> list[str]:
    rules: list[str] = []
    if commands["test"]:
        rules.append(f"Run tests before opening a PR: `{'`, `'.join(commands['test'])}`.")
    if commands["lint"]:
        rules.append(f"Keep linting green: `{'`, `'.join(commands['lint'])}`.")
    if commands["typecheck"]:
        rules.append(f"Run typechecking for typed changes: `{'`, `'.join(commands['typecheck'])}`.")
    if commands["build"]:
        rules.append(f"Verify build passes cleanly: `{'`, `'.join(commands['build'])}`.")
    if monorepo.get("is_monorepo"):
        tool = monorepo.get("tool") or "workspace"
        rules.append(f"Respect `{tool}` monorepo workspace boundaries and keep cross-package changes minimal.")
    if docker.get("present"):
        rules.append("Keep Dockerfile and Compose configs reproducible; verify container build changes explicitly.")
    if ci.get("providers"):
        providers_txt = ", ".join(ci["providers"])
        rules.append(f"Align local checks with configured CI ({providers_txt}) before requesting review.")
    if "ml" in languages or any(fw in _ML_FRAMEWORKS for fw in frameworks):
        rules.append("Pin seeds, datasets, and metric definitions in ML experiments; never commit raw model weights or checkpoints.")
    if "docs" in languages:
        rules.append("Verify docs build cleanly with zero broken internal links after documentation edits.")
    if not rules:
        rules.append("Attach exact verification command receipts to every PR and keep edits scoped to one writer per file.")
    return rules


def _strip_jsonc_comments(text: str) -> str:
    """Strip // and /* */ comments outside JSON strings (lightweight stdlib helper)."""
    out: list[str] = []
    i = 0
    n = len(text)
    in_str = False
    escaped = False
    while i < n:
        ch = text[i]
        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue
        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "/":
            i += 2
            while i < n and text[i] != "\n":
                i += 1
        elif ch == "/" and i + 1 < n and text[i + 1] == "*":
            i += 2
            while i + 1 < n and not (text[i] == "*" and text[i + 1] == "/"):
                i += 1
            i += 2
        else:
            out.append(ch)
            i += 1
    return "".join(out)


def _read_wrangler_name(pkg_dir: Path) -> str:
    for fname in ("wrangler.toml", "wrangler.jsonc", "wrangler.json"):
        fpath = pkg_dir / fname
        if not fpath.is_file():
            continue
        if fname.endswith(".toml"):
            data = _load_toml(fpath)
            name = data.get("name")
            if isinstance(name, str) and name.strip():
                return name.strip()
        else:
            raw = _read_text_safe(fpath)
            if not raw.strip():
                continue
            try:
                data = json.loads(_strip_jsonc_comments(raw))
                if isinstance(data, dict):
                    name = data.get("name")
                    if isinstance(name, str) and name.strip():
                        return name.strip()
            except (json.JSONDecodeError, ValueError):
                continue
    return ""


def _parse_go_mod_name(path: Path) -> str:
    for raw in _read_text_safe(path).splitlines():
        line = raw.split("//", 1)[0].strip()
        m = re.match(r"^module\s+(\S+)", line)
        if m:
            mod_path = m.group(1).strip().strip('"').strip("'")
            if mod_path:
                return mod_path.rsplit("/", 1)[-1]
    return ""


def _detect_modern_config_frameworks(filename: str) -> set[str]:
    found: set[str] = set()
    for pat, fw in _MODERN_CONFIG_FRAMEWORK_PATTERNS:
        if pat.match(filename):
            found.add(fw)
    return found


def _build_nested_js_cmds(
    rel_dir: str,
    js_pm: str,
    scripts: dict[str, Any],
    has_tsconfig: bool,
) -> tuple[str, str, str, str]:
    if js_pm == "pnpm":
        flag = f"pnpm --dir {rel_dir}"
        run_prefix = f"{flag} run"
        tsc_fallback = f"{flag} exec tsc --noEmit"
    elif js_pm == "yarn":
        flag = f"yarn --cwd {rel_dir}"
        run_prefix = flag
        tsc_fallback = f"{flag} tsc --noEmit"
    elif js_pm == "bun":
        flag = f"bun --cwd {rel_dir}"
        run_prefix = f"{flag} run"
        tsc_fallback = f"{flag} tsc --noEmit"
    else:
        flag = f"npm --prefix {rel_dir}"
        run_prefix = f"{flag} run"
        tsc_fallback = f"{flag} exec -- tsc --noEmit"

    test_cmd = f"{flag} test" if isinstance(scripts.get("test"), str) and scripts["test"].strip() else ""
    lint_cmd = f"{run_prefix} lint" if isinstance(scripts.get("lint"), str) and scripts["lint"].strip() else ""
    build_cmd = f"{run_prefix} build" if isinstance(scripts.get("build"), str) and scripts["build"].strip() else ""
    typecheck_cmd = ""
    for tc_key in ("typecheck", "type-check", "check-types"):
        if isinstance(scripts.get(tc_key), str) and scripts[tc_key].strip():
            typecheck_cmd = f"{run_prefix} {tc_key}"
            break
    if not typecheck_cmd and has_tsconfig:
        typecheck_cmd = tsc_fallback
    return test_cmd, lint_cmd, typecheck_cmd, build_cmd


def _detect_nested_packages(
    root: Path,
    rel_files: list[str],
    root_js_pm: str,
) -> tuple[list[dict[str, str]], set[str], set[str], set[str]]:
    """Scan nested manifests at depth 1..max_depth and return (packages, langs, pms, frameworks)."""
    dir_files: dict[str, set[str]] = {}
    for rel in rel_files:
        if "/" not in rel:
            continue
        parent, fname = rel.rsplit("/", 1)
        dir_files.setdefault(parent, set()).add(fname)

    packages: list[dict[str, str]] = []
    extra_langs: set[str] = set()
    extra_pms: set[str] = set()
    extra_fws: set[str] = set()

    for rel_dir in sorted(dir_files):
        if _is_worktree_rel_path(rel_dir):
            continue
        files = dir_files[rel_dir]
        pkg_dir = root / rel_dir
        dir_base = rel_dir.rsplit("/", 1)[-1]
        has_wrangler = bool(files & _WRANGLER_FILES)
        if has_wrangler:
            extra_fws.add("cloudflare-workers")

        for fname in files:
            extra_fws.update(_detect_modern_config_frameworks(fname))

        has_pkg_json = "package.json" in files
        if has_pkg_json:
            pkg_json = _read_json_safe(pkg_dir / "package.json") or {}
            raw_name = pkg_json.get("name")
            name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else dir_base

            all_deps: set[str] = set()
            for dep_key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
                sec = pkg_json.get(dep_key)
                if isinstance(sec, dict):
                    all_deps.update(str(k).lower() for k in sec.keys())
            for dep_name in all_deps:
                mapped = _JS_FRAMEWORK_MAP.get(dep_name)
                if mapped:
                    extra_fws.add(mapped)

            has_tsconfig = any(
                f == "tsconfig.json" or (f.startswith("tsconfig.") and f.endswith(".json"))
                for f in files
            )
            prefix = f"{rel_dir}/"
            has_ts_under = any(
                r.startswith(prefix) and Path(r).suffix.lower() in _TS_EXTS
                for r in rel_files
            )
            lang = "typescript" if (has_tsconfig or has_ts_under or "typescript" in all_deps) else "javascript"

            js_pm = ""
            raw_pm = pkg_json.get("packageManager")
            if isinstance(raw_pm, str):
                pm_head = raw_pm.split("@", 1)[0].strip().lower()
                if pm_head in ("pnpm", "yarn", "bun", "npm"):
                    js_pm = pm_head
            if not js_pm:
                if "pnpm-lock.yaml" in files or "pnpm-workspace.yaml" in files:
                    js_pm = "pnpm"
                elif "yarn.lock" in files:
                    js_pm = "yarn"
                elif "bun.lockb" in files or "bun.lock" in files:
                    js_pm = "bun"
                elif "package-lock.json" in files:
                    js_pm = "npm"
                elif root_js_pm:
                    js_pm = root_js_pm
                else:
                    js_pm = "npm"

            scripts = pkg_json.get("scripts") if isinstance(pkg_json.get("scripts"), dict) else {}
            test_cmd, lint_cmd, typecheck_cmd, build_cmd = _build_nested_js_cmds(
                rel_dir, js_pm, scripts, has_tsconfig,
            )
            packages.append({
                "name": name,
                "path": rel_dir,
                "language": lang,
                "package_manager": js_pm,
                "test_cmd": test_cmd,
                "lint_cmd": lint_cmd,
                "typecheck_cmd": typecheck_cmd,
                "build_cmd": build_cmd,
            })
            extra_langs.add(lang)
            extra_pms.add(js_pm)
        elif has_wrangler:
            # Standalone Cloudflare Workers package without package.json
            w_name = _read_wrangler_name(pkg_dir) or dir_base
            prefix = f"{rel_dir}/"
            has_ts_under = any(
                r.startswith(prefix) and Path(r).suffix.lower() in _TS_EXTS
                for r in rel_files
            )
            lang = "typescript" if has_ts_under else "javascript"
            js_pm = root_js_pm or "npm"
            packages.append({
                "name": w_name,
                "path": rel_dir,
                "language": lang,
                "package_manager": js_pm,
                "test_cmd": "",
                "lint_cmd": "",
                "typecheck_cmd": "",
                "build_cmd": "",
            })
            extra_langs.add(lang)
            extra_pms.add(js_pm)

        if "Cargo.toml" in files:
            cargo_data = _load_toml(pkg_dir / "Cargo.toml")
            pkg_sec = cargo_data.get("package")
            raw_name = pkg_sec.get("name") if isinstance(pkg_sec, dict) else None
            name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else dir_base
            manifest_path = f"{rel_dir}/Cargo.toml"
            packages.append({
                "name": name,
                "path": rel_dir,
                "language": "rust",
                "package_manager": "cargo",
                "test_cmd": f"cargo test --manifest-path {manifest_path}",
                "lint_cmd": f"cargo clippy --manifest-path {manifest_path} --all-targets",
                "typecheck_cmd": f"cargo check --manifest-path {manifest_path}",
                "build_cmd": f"cargo build --manifest-path {manifest_path}",
            })
            extra_langs.add("rust")
            extra_pms.add("cargo")

        if "go.mod" in files:
            name = _parse_go_mod_name(pkg_dir / "go.mod") or dir_base
            packages.append({
                "name": name,
                "path": rel_dir,
                "language": "go",
                "package_manager": "go",
                "test_cmd": f"go -C {rel_dir} test ./...",
                "lint_cmd": f"go -C {rel_dir} vet ./...",
                "typecheck_cmd": "",
                "build_cmd": f"go -C {rel_dir} build ./...",
            })
            extra_langs.add("go")
            extra_pms.add("go")

        if "pyproject.toml" in files:
            py_data = _load_toml(pkg_dir / "pyproject.toml")
            proj_sec = py_data.get("project")
            raw_name = proj_sec.get("name") if isinstance(proj_sec, dict) else None
            name = raw_name.strip() if isinstance(raw_name, str) and raw_name.strip() else dir_base
            py_deps = _collect_python_deps_from_pyproject(py_data)
            py_tool = py_data.get("tool") if isinstance(py_data.get("tool"), dict) else {}
            for dep in py_deps:
                mapped = _PYTHON_FRAMEWORK_MAP.get(dep)
                if mapped:
                    extra_fws.add(mapped)

            if "uv.lock" in files or "uv" in py_tool:
                py_pm = "uv"
                py_prefix = "uv run "
            elif "poetry.lock" in files or "poetry" in py_tool:
                py_pm = "poetry"
                py_prefix = "poetry run "
            else:
                py_pm = "pip"
                py_prefix = ""

            prefix = f"{rel_dir}/"
            has_py_tests_under = any(
                r.startswith(prefix) and _PY_TEST_FILE_RE.match(r.rsplit("/", 1)[-1])
                for r in rel_files
            )
            has_pytest = (
                "pytest" in py_deps
                or "pytest" in py_tool
                or "pytest.ini" in files
                or "conftest.py" in files
                or has_py_tests_under
            )
            test_cmd = f"{py_prefix}pytest {rel_dir}" if has_pytest else ""
            lint_cmd = (
                f"{py_prefix}ruff check {rel_dir}"
                if ("ruff" in py_deps or "ruff" in py_tool or "ruff.toml" in files or ".ruff.toml" in files)
                else ""
            )
            if "mypy" in py_deps or "mypy" in py_tool or "mypy.ini" in files or ".mypy.ini" in files:
                typecheck_cmd = f"{py_prefix}mypy {rel_dir}"
            elif "pyright" in py_deps or "pyright" in py_tool or "pyrightconfig.json" in files:
                typecheck_cmd = f"{py_prefix}pyright {rel_dir}"
            else:
                typecheck_cmd = ""

            packages.append({
                "name": name,
                "path": rel_dir,
                "language": "python",
                "package_manager": py_pm,
                "test_cmd": test_cmd,
                "lint_cmd": lint_cmd,
                "typecheck_cmd": typecheck_cmd,
                "build_cmd": "",
            })
            extra_langs.add("python")
            extra_pms.add(py_pm)

    packages.sort(key=lambda p: (p["path"], p["language"], p["name"]))
    return packages, extra_langs, extra_pms, extra_fws


def _build_risk_globs(
    rel_files: list[str],
    frameworks: set[str],
    root: Path | None = None,
) -> list[str]:
    globs: set[str] = {
        "**/migrations/**",
        "**/auth/**",
        ".github/workflows/**",
    }
    basenames = {r.rsplit("/", 1)[-1] for r in rel_files}
    if "cloudflare-workers" in frameworks or bool(basenames & _WRANGLER_FILES):
        globs.update({"wrangler.*", "**/wrangler.*"})
    if "package.json" in basenames:
        globs.update({"package.json", "**/package.json"})
    if "Cargo.toml" in basenames:
        globs.update({"Cargo.toml", "**/Cargo.toml"})
    if "go.mod" in basenames:
        globs.update({"go.mod", "**/go.mod"})
    if "pyproject.toml" in basenames:
        globs.update({"pyproject.toml", "**/pyproject.toml"})
    if root is not None:
        if (root / "hooks").is_dir():
            globs.add("hooks/**")
        if (root / "contract.sha256").is_file():
            globs.add("contract.sha256")
        for rel in (
            "scripts/fractalpus_cli.py",
            "scripts/org_bus.py",
            "scripts/config_loader.py",
            "scripts/pcp_engine.py",
            "scripts/invoke_astra_portable.py",
            "scripts/merge_train.py",
            "scripts/rsi_propose.py",
        ):
            if (root / rel).is_file():
                globs.add(rel)
    return sorted(globs)


def profile_repo(repo_root: str | Path, *, max_depth: int = 3) -> dict[str, Any]:
    """Profile a repository directory using pure stdlib inspection.

    Returns a deterministic JSON-serializable dictionary with sorted lists.
    """
    root = Path(repo_root).expanduser().resolve()
    rel_files = _walk_repo_files(root, max_depth=max_depth)
    rel_set = set(rel_files)
    root_files = {p for p in rel_files if "/" not in p}

    languages: set[str] = set()
    frameworks: set[str] = set()
    package_managers: set[str] = set()
    docker_files: set[str] = set()

    cmds_build: set[str] = set()
    cmds_test: set[str] = set()
    cmds_lint: set[str] = set()
    cmds_typecheck: set[str] = set()

    has_py_tests = False
    has_non_readme_docs = False
    doc_file_count = 0
    has_ts_files = False
    has_js_files = False

    # First pass over discovered relative paths
    for rel in rel_files:
        name = rel.rsplit("/", 1)[-1]
        lower_name = name.lower()
        suffix = Path(name).suffix.lower()

        if _is_dockerfile(name) or _DOCKER_COMPOSE_RE.match(name):
            docker_files.add(rel)

        if suffix == ".py":
            languages.add("python")
            if _PY_TEST_FILE_RE.match(name):
                has_py_tests = True
        elif suffix in _TS_EXTS:
            languages.add("typescript")
            has_ts_files = True
        elif suffix in _JS_EXTS:
            has_js_files = True
        elif suffix == ".rs":
            languages.add("rust")
        elif suffix == ".go":
            languages.add("go")
        elif suffix == ".java":
            languages.add("java")
        elif suffix in _CPP_EXTS:
            languages.add("cpp")
        elif suffix == ".ipynb":
            languages.add("ml")

        if suffix in _DOC_EXTS:
            doc_file_count += 1
            if suffix == ".rst" or rel.startswith("docs/") or "/docs/" in rel:
                has_non_readme_docs = True

    # Python signals & manifest parsing
    py_deps: set[str] = set()
    pyproject_path = root / "pyproject.toml"
    pyproject_data: dict[str, Any] = {}
    pyproject_tool: dict[str, Any] = {}
    if pyproject_path.is_file():
        languages.add("python")
        pyproject_data = _load_toml(pyproject_path)
        py_deps.update(_collect_python_deps_from_pyproject(pyproject_data))
        raw_tool = pyproject_data.get("tool")
        if isinstance(raw_tool, dict):
            pyproject_tool = raw_tool

    if (root / "uv.lock").is_file() or "uv" in pyproject_tool:
        package_managers.add("uv")
        languages.add("python")
    if (root / "poetry.lock").is_file() or "poetry" in pyproject_tool:
        package_managers.add("poetry")
        languages.add("python")

    req_files = [rel for rel in rel_files if _REQ_FILE_RE.match(rel.rsplit("/", 1)[-1])]
    for req_rel in req_files:
        languages.add("python")
        package_managers.add("pip")
        py_deps.update(_collect_python_deps_from_requirements(root / req_rel))

    if (root / "setup.cfg").is_file():
        languages.add("python")
        package_managers.add("pip")
        py_deps.update(_collect_python_deps_from_setup_cfg(root / "setup.cfg"))

    if (root / "setup.py").is_file():
        languages.add("python")
        package_managers.add("pip")
        py_deps.update(_collect_python_deps_from_setup_py(root / "setup.py"))

    if (root / "Pipfile").is_file():
        languages.add("python")
        package_managers.add("pip")

    if "python" in languages and pyproject_path.is_file() and not ({"uv", "poetry"} & package_managers):
        package_managers.add("pip")

    for dep in py_deps:
        mapped = _PYTHON_FRAMEWORK_MAP.get(dep)
        if mapped:
            frameworks.add(mapped)

    if (root / "manage.py").is_file():
        manage_txt = _read_text_safe(root / "manage.py").lower()
        if "django" in manage_txt:
            languages.add("python")
            frameworks.add("django")

    # Python commands
    if "python" in languages:
        if "uv" in package_managers:
            py_prefix = "uv run "
        elif "poetry" in package_managers:
            py_prefix = "poetry run "
        else:
            py_prefix = ""

        has_pytest = (
            "pytest" in py_deps
            or "pytest" in pyproject_tool
            or (root / "pytest.ini").is_file()
            or (root / "conftest.py").is_file()
            or (root / "tests" / "conftest.py").is_file()
        )
        if has_pytest:
            cmds_test.add(f"{py_prefix}pytest")
        elif has_py_tests:
            detected_py_test = _detect_python_test_command(root, root)
            if detected_py_test == "python -m pytest":
                cmds_test.add(f"{py_prefix}python -m pytest")
            else:
                cmds_test.add(detected_py_test)

        if (
            "ruff" in py_deps
            or "ruff" in pyproject_tool
            or (root / "ruff.toml").is_file()
            or (root / ".ruff.toml").is_file()
        ):
            cmds_lint.add(f"{py_prefix}ruff check .")
        elif "flake8" in py_deps or (root / ".flake8").is_file():
            cmds_lint.add(f"{py_prefix}flake8")

        if (
            "mypy" in py_deps
            or "mypy" in pyproject_tool
            or (root / "mypy.ini").is_file()
            or (root / ".mypy.ini").is_file()
        ):
            cmds_typecheck.add(f"{py_prefix}mypy .")
        if (
            "pyright" in py_deps
            or "pyright" in pyproject_tool
            or (root / "pyrightconfig.json").is_file()
        ):
            cmds_typecheck.add(f"{py_prefix}pyright")

        if "build-system" in pyproject_data:
            if "uv" in package_managers:
                cmds_build.add("uv build")
            elif "poetry" in package_managers:
                cmds_build.add("poetry build")
            else:
                cmds_build.add("python -m build")

    # JavaScript / TypeScript signals
    has_tsconfig = any(
        p == "tsconfig.json" or (p.startswith("tsconfig.") and p.endswith(".json"))
        for p in root_files
    )
    if has_tsconfig:
        languages.add("typescript")

    pkg_json_path = root / "package.json"
    pkg_json = _read_json_safe(pkg_json_path) if pkg_json_path.is_file() else None

    if has_js_files or (root / "jsconfig.json").is_file() or (pkg_json is not None and "typescript" not in languages):
        languages.add("javascript")

    js_pm = ""
    if (root / "pnpm-lock.yaml").is_file() or (root / "pnpm-workspace.yaml").is_file():
        package_managers.add("pnpm")
        js_pm = "pnpm"
    if (root / "yarn.lock").is_file():
        package_managers.add("yarn")
        js_pm = js_pm or "yarn"
    if (root / "bun.lockb").is_file() or (root / "bun.lock").is_file():
        package_managers.add("bun")
        js_pm = js_pm or "bun"
    if (root / "package-lock.json").is_file():
        package_managers.add("npm")
        js_pm = js_pm or "npm"

    if pkg_json is not None:
        raw_pm_field = pkg_json.get("packageManager")
        if isinstance(raw_pm_field, str):
            pm_head = raw_pm_field.split("@", 1)[0].strip().lower()
            if pm_head in ("pnpm", "yarn", "bun", "npm"):
                package_managers.add(pm_head)
                js_pm = pm_head
        if not js_pm:
            package_managers.add("npm")
            js_pm = "npm"

        all_js_deps: set[str] = set()
        for dep_key in ("dependencies", "devDependencies", "peerDependencies", "optionalDependencies"):
            sec = pkg_json.get(dep_key)
            if isinstance(sec, dict):
                all_js_deps.update(str(k).lower() for k in sec.keys())
        for dep_name in all_js_deps:
            mapped = _JS_FRAMEWORK_MAP.get(dep_name)
            if mapped:
                frameworks.add(mapped)

        scripts = pkg_json.get("scripts")
        if isinstance(scripts, dict):
            run_prefix = "npm run" if js_pm == "npm" else js_pm
            if isinstance(scripts.get("build"), str) and scripts["build"].strip():
                cmds_build.add(f"{run_prefix} build")
            if isinstance(scripts.get("test"), str) and scripts["test"].strip():
                cmds_test.add(f"{js_pm} test")
            if isinstance(scripts.get("lint"), str) and scripts["lint"].strip():
                cmds_lint.add(f"{run_prefix} lint")
            for tc_key in ("typecheck", "type-check", "check-types"):
                if isinstance(scripts.get(tc_key), str) and scripts[tc_key].strip():
                    cmds_typecheck.add(f"{run_prefix} {tc_key}")
                    break

    if has_tsconfig and not any("tsc" in c or "typecheck" in c or "type-check" in c for c in cmds_typecheck):
        if js_pm == "pnpm":
            cmds_typecheck.add("pnpm exec tsc --noEmit")
        elif js_pm == "yarn":
            cmds_typecheck.add("yarn tsc --noEmit")
        elif js_pm == "bun":
            cmds_typecheck.add("bunx tsc --noEmit")
        else:
            cmds_typecheck.add("npx tsc --noEmit")

    for p in root_files:
        frameworks.update(_detect_modern_config_frameworks(p))
        if re.match(r"^next\.config\.(?:js|mjs|cjs|ts)$", p):
            frameworks.add("nextjs")
        elif re.match(r"^vite\.config\.(?:js|mjs|cjs|ts)$", p):
            frameworks.add("vite")
        elif re.match(r"^docusaurus\.config\.(?:js|mjs|cjs|ts)$", p):
            frameworks.add("docusaurus")
            languages.add("docs")
        elif p in ("mkdocs.yml", "mkdocs.yaml"):
            frameworks.add("mkdocs")
            languages.add("docs")

    # Rust signals
    cargo_data: dict[str, Any] = {}
    cargo_path = root / "Cargo.toml"
    if cargo_path.is_file() or (root / "Cargo.lock").is_file():
        languages.add("rust")
        package_managers.add("cargo")
        if cargo_path.is_file():
            cargo_data = _load_toml(cargo_path)
        cmds_build.add("cargo build")
        cmds_test.add("cargo test")
        cmds_lint.add("cargo clippy --all-targets")
        cmds_typecheck.add("cargo check")

    # Go signals
    if (root / "go.mod").is_file() or (root / "go.work").is_file():
        languages.add("go")
        package_managers.add("go")
        cmds_build.add("go build ./...")
        cmds_test.add("go test ./...")
        cmds_lint.add("go vet ./...")
        if (root / ".golangci.yml").is_file() or (root / ".golangci.yaml").is_file():
            cmds_lint.add("golangci-lint run")

    # Java signals
    if (root / "pom.xml").is_file():
        languages.add("java")
        package_managers.add("maven")
        cmds_build.add("mvn -B package -DskipTests")
        cmds_test.add("mvn -B test")
    if any((root / g).is_file() for g in ("build.gradle", "build.gradle.kts", "settings.gradle", "settings.gradle.kts")):
        languages.add("java")
        package_managers.add("gradle")
        g_cmd = "./gradlew" if (root / "gradlew").is_file() else "gradle"
        cmds_build.add(f"{g_cmd} build -x test")
        cmds_test.add(f"{g_cmd} test")
        cmds_lint.add(f"{g_cmd} check")

    # C++ signals
    if (root / "CMakeLists.txt").is_file():
        languages.add("cpp")
        package_managers.add("cmake")
        cmds_build.add("cmake -B build")
        cmds_build.add("cmake --build build")
        cmds_test.add("ctest --test-dir build --output-on-failure")

    # ML & Research signals
    if (frameworks & _ML_FRAMEWORKS) or (root / "dvc.yaml").is_file() or (root / "MLproject").is_file():
        languages.add("ml")

    # Docs signals
    for conf_rel in ("conf.py", "docs/conf.py"):
        conf_path = root / conf_rel
        if conf_path.is_file():
            conf_txt = _read_text_safe(conf_path).lower()
            if "sphinx" in conf_txt or "html_theme" in conf_txt or "extensions" in conf_txt:
                frameworks.add("sphinx")
                languages.add("docs")
                src_dir = "docs" if conf_rel.startswith("docs/") else "."
                cmds_build.add(f"sphinx-build -b html {src_dir} docs/_build/html")
                break

    if "mkdocs" in frameworks:
        cmds_build.add("mkdocs build --strict")

    if (frameworks & _DOCS_FRAMEWORKS) or has_non_readme_docs or (root / "book.toml").is_file():
        languages.add("docs")
    elif doc_file_count >= 2 and not (languages - {"docs"}):
        languages.add("docs")

    # Monorepo detection
    mono_tool = ""
    mono_workspaces: set[str] = set()
    if (root / "pnpm-workspace.yaml").is_file():
        mono_tool = mono_tool or "pnpm"
        mono_workspaces.update(_parse_pnpm_workspaces(root / "pnpm-workspace.yaml"))
    if (root / "turbo.json").is_file():
        mono_tool = "turbo"
    if (root / "nx.json").is_file():
        mono_tool = mono_tool or "nx"
    if (root / "lerna.json").is_file():
        mono_tool = mono_tool or "lerna"
        lerna = _read_json_safe(root / "lerna.json")
        if lerna and isinstance(lerna.get("packages"), list):
            mono_workspaces.update(str(p) for p in lerna["packages"] if isinstance(p, str) and p.strip())

    if pkg_json is not None and "workspaces" in pkg_json:
        ws_val = pkg_json.get("workspaces")
        ws_list: list[str] = []
        if isinstance(ws_val, list):
            ws_list = [str(p) for p in ws_val if isinstance(p, str) and p.strip()]
        elif isinstance(ws_val, dict) and isinstance(ws_val.get("packages"), list):
            ws_list = [str(p) for p in ws_val["packages"] if isinstance(p, str) and p.strip()]
        if ws_list:
            mono_workspaces.update(ws_list)
            if not mono_tool:
                mono_tool = js_pm if js_pm in ("pnpm", "yarn", "bun", "npm") else "npm"

    cargo_ws = cargo_data.get("workspace")
    if isinstance(cargo_ws, dict):
        members = cargo_ws.get("members")
        mono_tool = mono_tool or "cargo"
        if isinstance(members, list):
            mono_workspaces.update(str(m) for m in members if isinstance(m, str) and m.strip())

    if (root / "go.work").is_file():
        mono_tool = mono_tool or "go"
        mono_workspaces.update(_parse_go_work(root / "go.work"))

    docker: dict[str, Any] = {
        "present": bool(docker_files),
        "files": sorted(docker_files),
    }

    # Nested manifest scan (depth 1..max_depth)
    packages, nested_langs, nested_pms, nested_fws = _detect_nested_packages(
        root, rel_files, js_pm,
    )
    languages.update(nested_langs)
    package_managers.update(nested_pms)
    frameworks.update(nested_fws)
    for pkg in packages:
        if pkg["test_cmd"]:
            cmds_test.add(pkg["test_cmd"])
        if pkg["lint_cmd"]:
            cmds_lint.add(pkg["lint_cmd"])
        if pkg["typecheck_cmd"]:
            cmds_typecheck.add(pkg["typecheck_cmd"])
        if pkg["build_cmd"]:
            cmds_build.add(pkg["build_cmd"])

    nested_pkg_paths = sorted({pkg["path"] for pkg in packages if pkg.get("path")})
    if not mono_workspaces and len(nested_pkg_paths) >= 2:
        mono_workspaces.update(nested_pkg_paths)
        if not mono_tool:
            nested_pkg_langs = {pkg.get("language") for pkg in packages if pkg.get("language")}
            mono_tool = "polyglot-nested" if len(nested_pkg_langs) >= 2 else "nested"

    is_monorepo = bool(mono_tool) or bool(mono_workspaces) or len(nested_pkg_paths) >= 2
    monorepo: dict[str, Any] = {
        "is_monorepo": is_monorepo,
        "tool": mono_tool,
        "workspaces": sorted(mono_workspaces),
    }

    risk_globs = _build_risk_globs(rel_files, frameworks, root=root)

    ci = _detect_ci(root)

    sorted_languages = sorted(languages)
    sorted_frameworks = sorted(frameworks)
    sorted_pms = sorted(package_managers)
    commands: dict[str, list[str]] = {
        "build": sorted(cmds_build),
        "test": sorted(cmds_test),
        "lint": sorted(cmds_lint),
        "typecheck": sorted(cmds_typecheck),
    }

    primary_stack = _build_primary_stack(
        languages=sorted_languages,
        frameworks=sorted_frameworks,
        package_managers=sorted_pms,
        commands=commands,
    )
    suggested_rules = _build_suggested_rules(
        languages=sorted_languages,
        frameworks=sorted_frameworks,
        commands=commands,
        monorepo=monorepo,
        docker=docker,
        ci=ci,
    )

    is_self = is_fractalpus_repo(root)
    pre_pr_verify = build_pre_pr_verify_plan(
        {
            "primary_stack": primary_stack,
            "commands": commands,
            "packages": packages,
        },
        is_self=is_self,
    )

    return {
        "repo_root": root.as_posix(),
        "repo_name": root.name,
        "github_repo": detect_github_repo(root),
        "languages": sorted_languages,
        "frameworks": sorted_frameworks,
        "package_managers": sorted_pms,
        "monorepo": monorepo,
        "docker": docker,
        "ci": ci,
        "commands": commands,
        "packages": packages,
        "risk_globs": risk_globs,
        "primary_stack": primary_stack,
        "suggested_rules": suggested_rules,
        "is_fractalpus_self": is_self,
        "pre_pr_verify": pre_pr_verify,
        "polyglot_onboarding": _filter_worktree_onboarding(_preview_onboarding(root)),
    }


def _filter_worktree_onboarding(value: Any) -> Any:
    """Drop orphan worktree entries leaked from polyglot_onboard preview."""
    if isinstance(value, dict):
        return {
            key: _filter_worktree_onboarding(item)
            for key, item in value.items()
            if not (
                isinstance(key, str)
                and (_is_worktree_rel_path(key) or _is_worktree_rel_path(key.split(":", 1)[-1]))
            )
        }
    if isinstance(value, list):
        filtered: list[Any] = []
        for item in value:
            if isinstance(item, dict):
                marker = item.get("root") or item.get("path")
                if isinstance(marker, str) and _is_worktree_rel_path(marker):
                    continue
                filtered.append(_filter_worktree_onboarding(item))
            elif isinstance(item, str) and (
                _is_worktree_rel_path(item)
                or ".worktrees" in item
                or "worktrees/" in item.replace("\\", "/")
            ):
                continue
            else:
                filtered.append(_filter_worktree_onboarding(item))
        return filtered
    return value


def compact_profile_summary(profile: dict[str, Any]) -> dict[str, Any]:
    """Return a portable, machine-local-free profile subset for .ops/fractalpus.json."""
    mono = profile.get("monorepo") if isinstance(profile.get("monorepo"), dict) else {}
    cmds = profile.get("commands") if isinstance(profile.get("commands"), dict) else {}
    raw_pre_pr = profile.get("pre_pr_verify")
    if isinstance(raw_pre_pr, dict):
        pre_pr_copy: dict[str, Any] = {
            "schema_version": str(raw_pre_pr.get("schema_version") or "1.0"),
            "is_fractalpus_self": bool(raw_pre_pr.get("is_fractalpus_self", False)),
            "primary_stack": str(raw_pre_pr.get("primary_stack") or profile.get("primary_stack") or "Generic"),
            "steps": [dict(s) for s in (raw_pre_pr.get("steps") or []) if isinstance(s, dict)],
            "commands": [str(c) for c in (raw_pre_pr.get("commands") or []) if isinstance(c, str)],
        }
    else:
        pre_pr_copy = build_pre_pr_verify_plan(
            profile,
            is_self=bool(profile.get("is_fractalpus_self", False)),
        )
    return {
        "primary_stack": str(profile.get("primary_stack") or "Generic"),
        "languages": list(profile.get("languages") or []),
        "frameworks": list(profile.get("frameworks") or []),
        "package_managers": list(profile.get("package_managers") or []),
        "commands": {
            "build": list(cmds.get("build") or []),
            "test": list(cmds.get("test") or []),
            "lint": list(cmds.get("lint") or []),
            "typecheck": list(cmds.get("typecheck") or []),
        },
        "monorepo": {
            "is_monorepo": bool(mono.get("is_monorepo", False)),
            "tool": str(mono.get("tool") or ""),
            "workspaces": list(mono.get("workspaces") or []),
        },
        "packages": [dict(p) for p in (profile.get("packages") or []) if isinstance(p, dict)],
        "risk_globs": list(profile.get("risk_globs") or []),
        "pre_pr_verify": pre_pr_copy,
    }


def render_project_pcp_md(profile: dict[str, Any]) -> str:
    """Render a portable `.ops/pcp/project.md` overlay with zero machine-local paths."""
    repo_name = str(profile.get("repo_name") or "project")
    primary_stack = str(profile.get("primary_stack") or "Generic")
    languages = list(profile.get("languages") or [])
    frameworks = list(profile.get("frameworks") or [])
    pms = list(profile.get("package_managers") or [])
    commands = profile.get("commands") if isinstance(profile.get("commands"), dict) else {}
    monorepo = profile.get("monorepo") if isinstance(profile.get("monorepo"), dict) else {}
    docker = profile.get("docker") if isinstance(profile.get("docker"), dict) else {}
    ci = profile.get("ci") if isinstance(profile.get("ci"), dict) else {}
    rules = list(profile.get("suggested_rules") or [])

    lines: list[str] = [
        f"# Project PCP Overlay — {repo_name}",
        "",
        f"> **Primary Stack:** {primary_stack}",
        "",
        "## Detected Stack",
        f"- **Languages:** {', '.join(languages) if languages else 'none detected'}",
        f"- **Frameworks:** {', '.join(frameworks) if frameworks else 'none detected'}",
        f"- **Package Managers:** {', '.join(pms) if pms else 'none detected'}",
        "",
        "## Verification Commands",
    ]

    for label, key in (("Build", "build"), ("Test", "test"), ("Lint", "lint"), ("Typecheck", "typecheck")):
        items = list(commands.get(key) or [])
        if items:
            formatted = ", ".join(f"`{cmd}`" for cmd in items)
            lines.append(f"- **{label}:** {formatted}")
        else:
            lines.append(f"- **{label}:** *(none detected)*")
    pre_pr = profile.get("pre_pr_verify") if isinstance(profile.get("pre_pr_verify"), dict) else {}
    pre_pr_cmds = [str(c) for c in (pre_pr.get("commands") or []) if isinstance(c, str) and c.strip()]
    if pre_pr_cmds:
        lines.append(f"- **Pre-PR Verify:** {' -> '.join(f'`{cmd}`' for cmd in pre_pr_cmds)}")

    lines.extend(["", "## Repository Topology & Ops"])
    if monorepo.get("is_monorepo"):
        ws_list = list(monorepo.get("workspaces") or [])
        ws_txt = ", ".join(f"`{w}`" for w in ws_list) if ws_list else "detected"
        tool_txt = str(monorepo.get("tool") or "workspace")
        lines.append(f"- **Monorepo:** yes (`{tool_txt}`; workspaces: {ws_txt})")
    else:
        lines.append("- **Monorepo:** no")

    if docker.get("present"):
        files_txt = ", ".join(f"`{f}`" for f in (docker.get("files") or []))
        lines.append(f"- **Docker:** yes ({files_txt})")
    else:
        lines.append("- **Docker:** no")

    ci_providers = list(ci.get("providers") or [])
    ci_workflows = list(ci.get("workflows") or [])
    if ci_providers:
        wf_txt = ", ".join(f"`{w}`" for w in ci_workflows)
        lines.append(f"- **CI:** {', '.join(ci_providers)} ({wf_txt})")
    else:
        lines.append("- **CI:** none detected")

    if rules:
        lines.extend(["", "## Project Rules"])
        for rule in rules:
            lines.append(f"- {rule}")

    return "\n".join(lines).rstrip() + "\n"


def render_agents_project_rules(profile: dict[str, Any]) -> str:
    """Render a concise `## 3. Project-Specific Rules` block with zero machine-local paths."""
    primary_stack = str(profile.get("primary_stack") or "Generic")
    commands = profile.get("commands") if isinstance(profile.get("commands"), dict) else {}
    rules = list(profile.get("suggested_rules") or [])

    lines: list[str] = [
        "## 3. Project-Specific Rules",
        f"- **Detected Stack:** {primary_stack}",
    ]
    for label, key in (("Build", "build"), ("Test", "test"), ("Lint", "lint"), ("Typecheck", "typecheck")):
        items = list(commands.get(key) or [])
        if items:
            lines.append(f"- **{label}:** {', '.join(f'`{cmd}`' for cmd in items)}")
    pre_pr = profile.get("pre_pr_verify") if isinstance(profile.get("pre_pr_verify"), dict) else {}
    pre_pr_cmds = [str(c) for c in (pre_pr.get("commands") or []) if isinstance(c, str) and c.strip()]
    if pre_pr_cmds:
        lines.append(f"- **Pre-PR Verify:** {' -> '.join(f'`{cmd}`' for cmd in pre_pr_cmds)}")
    for rule in rules:
        # Avoid repeating command bullets verbatim
        if rule.startswith(("Run tests before opening a PR:", "Keep linting green:", "Run typechecking for typed changes:", "Verify build passes cleanly:")):
            continue
        lines.append(f"- {rule}")
    return "\n".join(lines).rstrip() + "\n"


def _format_human_summary(profile: dict[str, Any]) -> str:
    lines = [
        f"Repository Profile: {profile['repo_name']}",
        f"  primary_stack   : {profile['primary_stack']}",
        f"  languages       : {', '.join(profile['languages']) or '(none)'}",
        f"  frameworks      : {', '.join(profile['frameworks']) or '(none)'}",
        f"  package_managers: {', '.join(profile['package_managers']) or '(none)'}",
        f"  monorepo        : {profile['monorepo']['is_monorepo']}"
        + (f" ({profile['monorepo']['tool']})" if profile["monorepo"]["tool"] else ""),
        f"  docker          : {profile['docker']['present']}",
        f"  ci_providers    : {', '.join(profile['ci']['providers']) or '(none)'}",
    ]
    for key in ("build", "test", "lint", "typecheck"):
        cmds = profile["commands"][key]
        if cmds:
            lines.append(f"  cmd.{key:9s}: {', '.join(cmds)}")
    return "\n".join(lines)


def _format_compact_summary(profile: dict[str, Any]) -> dict[str, Any]:
    mono = profile.get("monorepo") if isinstance(profile.get("monorepo"), dict) else {}
    docker = profile.get("docker") if isinstance(profile.get("docker"), dict) else {}
    ci = profile.get("ci") if isinstance(profile.get("ci"), dict) else {}
    cmds = profile.get("commands") if isinstance(profile.get("commands"), dict) else {}
    return {
        "repo_name": profile.get("repo_name"),
        "github_repo": profile.get("github_repo"),
        "primary_stack": profile.get("primary_stack"),
        "languages_count": len(profile.get("languages") or []),
        "frameworks_count": len(profile.get("frameworks") or []),
        "package_managers_count": len(profile.get("package_managers") or []),
        "is_monorepo": bool(mono.get("is_monorepo", False)),
        "docker_present": bool(docker.get("present", False)),
        "ci_providers_count": len(ci.get("providers") or []),
        "ci_workflows_count": len(ci.get("workflows") or []),
        "build_cmds_count": len(cmds.get("build") or []),
        "test_cmds_count": len(cmds.get("test") or []),
        "lint_cmds_count": len(cmds.get("lint") or []),
        "typecheck_cmds_count": len(cmds.get("typecheck") or []),
        "packages_count": len(profile.get("packages") or []),
        "risk_globs_count": len(profile.get("risk_globs") or []),
    }


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="Auto-profile a repository's languages, frameworks, tools, and commands.",
    )
    parser.add_argument("--repo", default=".", help="Repository root directory (default: .).")
    parser.add_argument("--max-depth", type=int, default=3, help="Maximum directory scan depth (default: 3).")
    parser.add_argument("--json", action="store_true", help="Emit JSON profile to stdout.")
    parser.add_argument("--summary", action="store_true", help="Emit compact single-line JSON summary of key repo profile stats (<2KB).")
    parser.add_argument("--pre-pr-plan", action="store_true", help="Emit deterministic stack-adaptive pre-PR verification plan JSON.")
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(argv)
    target = Path(args.repo).expanduser().resolve()
    if not target.exists() or not target.is_dir():
        print(f"error: repository path does not exist or is not a directory: {target}", file=sys.stderr)
        return 2
    profile = profile_repo(target, max_depth=args.max_depth)
    if args.pre_pr_plan:
        print(json.dumps(profile["pre_pr_verify"], indent=2, ensure_ascii=False))
    elif args.summary:
        emit_summary(_format_compact_summary(profile))
    elif args.json:
        print(json.dumps(profile, indent=2, ensure_ascii=False))
    else:
        print(_format_human_summary(profile))
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
