"""Layer 1 cell: Blood workspace discovery, Rust/Blood per-file wiring checks, path helpers."""

from __future__ import annotations

import re
from collections import deque
from collections.abc import Sequence
from pathlib import Path
from typing import Any

from .policy_constants_cell import (
    _BLOOD_DEP_PATH_RE,
    _BLOOD_EMPTY_CAPS_RE,
    _BLOOD_FORMAL_VERIFY_DEP_RE,
    _BLOOD_MEMBERS_RE,
    _BLOOD_PKG_ENTRY_RE,
    _BLOOD_PKG_NAME_RE,
    _BLOOD_QUOTED_RE,
    _EXCLUDED_BLOOD_DIRS,
    _is_test_rel_path,
    _iter_files_pruned,
    _norm_path,
)

_BLOOD_COMMENT_OR_STR_RE = re.compile(r'"(?:\\.|[^"\\])*"|//[^\n]*|/\*[\s\S]*?\*/')
_BLOOD_TOP_LEVEL_DEF_RE = re.compile(
    r"(?m)^(?:(pub|priv)\s+)?(?:fn|struct|enum|type|const)\s+([A-Za-z_][A-Za-z0-9_]*)\b"
)
_BLOOD_GENERIC_SYMBOLS = frozenset(
    {"main", "init", "new", "default", "clone", "drop", "from", "into", "get", "set"}
)
_BLOOD_MANIFEST_NAMES = frozenset({"package.blood", "workspace.blood"})


def _strip_blood_comments(src: str) -> str:
    """Strip Blood // and /* ... */ comments while preserving string literals."""

    def _repl(match: re.Match[str]) -> str:
        tok = match.group(0)
        if tok.startswith('"'):
            return tok
        newlines = tok.count("\n")
        return "\n" * newlines if newlines else " "

    return _BLOOD_COMMENT_OR_STR_RE.sub(_repl, src)


def discover_blood_workspace(repo_root: Path) -> dict[str, Any]:
    """Discover Blood crates, workspace members, CLI dependency closure, and callsites."""
    native_root = repo_root / "fractalpus-native"
    crates: dict[str, dict[str, Any]] = {}
    if not native_root.is_dir():
        return {"crates": crates, "members": set(), "cli_closure": set(), "consumed_crates": set()}

    members: set[str] = set()
    ws_file = native_root / "workspace.blood"
    if ws_file.is_file():
        ws_clean = _strip_blood_comments(ws_file.read_text(encoding="utf-8", errors="ignore"))
        m = _BLOOD_MEMBERS_RE.search(ws_clean)
        if m:
            for raw_member in _BLOOD_QUOTED_RE.findall(m.group(1)):
                norm = _norm_path(raw_member)
                members.add("." if norm in {"", "."} else norm)

    path_to_crate_dir: dict[Path, str] = {}
    for pkg_file in _iter_files_pruned(
        native_root,
        suffix="package.blood",
        excluded_dirs=_EXCLUDED_BLOOD_DIRS,
    ):
        if pkg_file.name != "package.blood":
            continue
        raw = _strip_blood_comments(pkg_file.read_text(encoding="utf-8", errors="ignore"))
        name_m = _BLOOD_PKG_NAME_RE.search(raw)
        if not name_m:
            continue
        crate_name = name_m.group(1).strip()
        crate_dir = pkg_file.parent
        rel_dir = crate_dir.relative_to(native_root).as_posix()
        rel_dir = "." if rel_dir in {"", "."} else rel_dir
        deps_rel: list[tuple[str, Path]] = []
        for dep_name, dep_path in _BLOOD_DEP_PATH_RE.findall(raw):
            deps_rel.append((dep_name.strip(), (crate_dir / dep_path).resolve()))
        crates[rel_dir] = {
            "organ_id": f"native.{crate_name}",
            "crate_name": crate_name,
            "rel_dir": rel_dir,
            "rel_path": pkg_file.relative_to(repo_root).as_posix(),
            "in_workspace": rel_dir in members,
            "is_formal_verify": bool(
                _BLOOD_FORMAL_VERIFY_DEP_RE.search(raw)
                and not _BLOOD_PKG_ENTRY_RE.search(raw)
                and _BLOOD_EMPTY_CAPS_RE.search(raw)
            ),
            "deps_resolved": deps_rel,
            "dep_dirs": [],
        }
        path_to_crate_dir[crate_dir.resolve()] = rel_dir

    for info in crates.values():
        dep_dirs: list[str] = []
        for _dep_name, dep_abs in info["deps_resolved"]:
            target_dir = path_to_crate_dir.get(dep_abs)
            if target_dir:
                dep_dirs.append(target_dir)
        info["dep_dirs"] = dep_dirs

    # Transitive dependency closure from cli/package.blood
    cli_closure: set[str] = set()
    if "cli" in crates:
        q: deque[str] = deque(["cli"])
        cli_closure.add("cli")
        while q:
            cur = q.popleft()
            for dep_dir in crates[cur]["dep_dirs"]:
                if dep_dir not in cli_closure:
                    cli_closure.add(dep_dir)
                    q.append(dep_dir)

    # Check non-test .blood source consumption for every crate in cli_closure
    consumed_crates: set[str] = set()
    if "." in crates and crates["."]["in_workspace"]:
        consumed_crates.add(".")
    if "cli" in crates and crates["cli"]["in_workspace"]:
        consumed_crates.add("cli")
    # Compile-time SMT/formal-verification crates cannot link into runtime cli/package.blood;
    # listing them in workspace.blood ensures `blood check` executes their proofs.
    for rel_dir, info in crates.items():
        if info.get("is_formal_verify") and info.get("in_workspace"):
            consumed_crates.add(rel_dir)

    # Collect non-test .blood source text per crate dir
    crate_sources: dict[str, str] = {}
    for rel_dir in cli_closure:
        cdir = native_root if rel_dir == "." else native_root / rel_dir
        chunks: list[str] = []
        for bfile in sorted(cdir.glob("*.blood")):
            if bfile.name == "package.blood" or _is_test_rel_path(bfile.name):
                continue
            try:
                chunks.append(_strip_blood_comments(bfile.read_text(encoding="utf-8", errors="ignore")))
            except OSError:
                continue
        crate_sources[rel_dir] = "\n".join(chunks)

    for rel_dir in cli_closure:
        if rel_dir in {"cli", "."}:
            continue
        cname = crates[rel_dir]["crate_name"]
        # Require an executable callsite (not bare `use <crate>`).
        alt_ns = cname.replace("_", ".") if cname.startswith("fractalpus_") else cname
        pat = re.compile(
            rf"\b(?:{re.escape(cname)}|{re.escape(alt_ns)})\s*\.\s*[A-Za-z_][A-Za-z0-9_]*\s*\("
            rf"|\b{re.escape(cname.removeprefix('fractalpus_'))}_self_check\s*\("
        )
        for caller_dir in cli_closure:
            if rel_dir not in crates[caller_dir]["dep_dirs"]:
                continue
            if pat.search(crate_sources.get(caller_dir, "")):
                consumed_crates.add(rel_dir)
                break

    return {
        "crates": crates,
        "members": members,
        "cli_closure": cli_closure,
        "consumed_crates": consumed_crates,
    }


def _is_rs_test_or_entry(rel_path: str) -> bool:
    norm = _norm_path(rel_path)
    parts = [p.lower() for p in Path(norm).parts]
    if any(p in {"tests", "test", "benches", "examples", "target", "fixtures"} for p in parts):
        return True
    if any(parts[i] == "src" and parts[i + 1] == "bin" for i in range(len(parts) - 1)):
        return True
    name = Path(norm).name.lower()
    return (
        name in {"main.rs", "lib.rs", "mod.rs", "build.rs", "tests.rs"}
        or name.startswith(("test_", "tests_"))
        or name.endswith(("_test.rs", "_tests.rs"))
    )


def _check_rs_file_wiring(root: Path, rel_path: str) -> dict[str, Any]:
    """Check whether a changed Rust production module is referenced by its crate."""
    norm = _norm_path(rel_path)
    file_path = root / norm
    stem = file_path.stem
    organ_id = f"rust:{norm}"
    if _is_rs_test_or_entry(norm):
        return {
            "organ_id": organ_id,
            "layer": "rust",
            "file": norm,
            "wired": True,
            "consumed": True,
            "exempt": True,
        }
    # Find enclosing Cargo.toml directory as crate root.
    crate_root = file_path.parent
    while crate_root != root and crate_root != crate_root.parent:
        if (crate_root / "Cargo.toml").is_file():
            break
        crate_root = crate_root.parent
    if not (crate_root / "Cargo.toml").is_file():
        crate_root = file_path.parent
    # Search sibling/crate .rs files for `mod <stem>;`, `pub mod <stem>`, or `::stem`.
    mod_re = re.compile(rf"\b(?:pub(?:\([^)]*\))?\s+)?mod\s+{re.escape(stem)}\b")
    use_re = re.compile(rf"\b(?:crate|super|self)::{re.escape(stem)}\b")
    wired = False
    consumed = False
    for rs_file in _iter_files_pruned(crate_root, suffix=".rs"):
        try:
            rs_rel = rs_file.relative_to(root).as_posix()
        except ValueError:
            continue
        if rs_rel == norm or _is_test_rel_path(rs_rel):
            continue
        try:
            src = rs_file.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            continue
        if mod_re.search(src):
            wired = True
        if use_re.search(src) or re.search(rf"\b{re.escape(stem)}::", src):
            consumed = True
        if wired and consumed:
            break
    if wired and not consumed:
        # Check if parent module re-exports it via `pub mod <stem>`.
        pub_mod_re = re.compile(rf"\bpub\s+mod\s+{re.escape(stem)}\b")
        parent_mod = file_path.parent / "mod.rs"
        parent_lib = file_path.parent / "lib.rs"
        for candidate in (parent_mod, parent_lib):
            if candidate.is_file():
                try:
                    if pub_mod_re.search(candidate.read_text(encoding="utf-8", errors="ignore")):
                        consumed = True
                        break
                except OSError:
                    continue
    return {
        "organ_id": organ_id,
        "layer": "rust",
        "file": norm,
        "wired": wired,
        "consumed": consumed,
        "exempt": False,
    }


def _extract_blood_defined_symbols(src: str) -> tuple[set[str], set[str]]:
    """Return ``(pkg_symbols, pub_symbols)`` defined at top level in a .blood file."""
    cleaned = _strip_blood_comments(src)
    pkg_symbols: set[str] = set()
    pub_symbols: set[str] = set()
    for match in _BLOOD_TOP_LEVEL_DEF_RE.finditer(cleaned):
        vis = match.group(1) or ""
        sym = match.group(2)
        if len(sym) < 3 or sym in _BLOOD_GENERIC_SYMBOLS or sym.startswith("test_"):
            continue
        pkg_symbols.add(sym)
        if vis != "priv":
            pub_symbols.add(sym)
    return pkg_symbols, pub_symbols


def _find_blood_package_root(file_path: Path, root: Path) -> Path | None:
    """Locate the nearest enclosing directory containing ``package.blood`` up to ``root``."""
    cur = file_path.parent
    while True:
        if (cur / "package.blood").is_file():
            return cur
        if cur == root or cur == cur.parent:
            return None
        cur = cur.parent


def _is_within_dir(path: Path, directory: Path) -> bool:
    try:
        path.relative_to(directory)
        return True
    except ValueError:
        return False


def _check_blood_file_wiring(root: Path, rel_path: str) -> dict[str, Any]:
    """Check whether a changed non-entry .blood file is referenced by another non-test .blood file."""
    norm = _norm_path(rel_path)
    file_path = root / norm
    stem = file_path.stem
    name = file_path.name.lower()
    organ_id = f"blood_file:{norm}"
    if name in {"main.blood", "lib.blood", "package.blood", "workspace.blood", "mod.blood"}:
        return {
            "organ_id": organ_id,
            "layer": "blood_native",
            "file": norm,
            "wired": True,
            "consumed": True,
            "exempt": True,
        }
    pkg_root = _find_blood_package_root(file_path, root)
    if norm.startswith("fractalpus-native/"):
        scan_root = root / "fractalpus-native"
    else:
        scan_root = pkg_root if pkg_root is not None else file_path.parent

    pkg_sym_pat: re.Pattern[str] | None = None
    pub_sym_pat: re.Pattern[str] | None = None
    if pkg_root is not None:
        try:
            self_src = file_path.read_text(encoding="utf-8", errors="ignore")
        except OSError:
            self_src = ""
        pkg_symbols, pub_symbols = _extract_blood_defined_symbols(self_src)
        if pkg_symbols:
            pkg_sym_pat = re.compile(
                r"\b(?:" + "|".join(re.escape(s) for s in sorted(pkg_symbols)) + r")\b"
            )
        if pub_symbols:
            pub_sym_pat = re.compile(
                r"\b(?:" + "|".join(re.escape(s) for s in sorted(pub_symbols)) + r")\b"
            )

    pat = re.compile(rf"\b{re.escape(stem)}\b")
    wired = False
    for bfile in _iter_files_pruned(scan_root, suffix=".blood", excluded_dirs=_EXCLUDED_BLOOD_DIRS):
        try:
            brel = bfile.relative_to(root).as_posix()
        except ValueError:
            continue
        if brel == norm or _is_test_rel_path(brel):
            continue
        try:
            clean_src = _strip_blood_comments(bfile.read_text(encoding="utf-8", errors="ignore"))
        except OSError:
            continue
        if pat.search(clean_src):
            wired = True
            break
        if pkg_root is not None and bfile.name.lower() not in _BLOOD_MANIFEST_NAMES:
            if _is_within_dir(bfile, pkg_root):
                if pkg_sym_pat is not None and pkg_sym_pat.search(clean_src):
                    wired = True
                    break
            elif pub_sym_pat is not None and pub_sym_pat.search(clean_src):
                wired = True
                break
    return {
        "organ_id": organ_id,
        "layer": "blood_native",
        "file": norm,
        "wired": wired,
        "consumed": wired,
        "exempt": False,
    }


def _normalize_changed_files(root: Path, files: Sequence[str]) -> dict[str, str]:
    """Normalize explicit --changed-files paths to repo-relative POSIX paths."""
    result: dict[str, str] = {}
    for raw in files:
        if not raw or not raw.strip():
            continue
        cand = Path(raw.strip())
        if cand.is_absolute():
            try:
                rel = cand.resolve().relative_to(root).as_posix()
            except (OSError, ValueError):
                continue
        else:
            rel = _norm_path(raw.strip())
        if rel:
            result[rel] = "M"
    return result
