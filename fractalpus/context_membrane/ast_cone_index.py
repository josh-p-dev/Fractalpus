"""AST cone indexer and pure-Python Merkle freshness verifier.

Pure Python 3.10+ stdlib only (zero third-party dependencies, zero git subprocesses).
"""

from __future__ import annotations

import ast
import fnmatch
import hashlib
import os
import re
import time
from collections import deque
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

CONTEXT_FRESH: str = "CONTEXT_FRESH"
CONTEXT_STALE: str = "CONTEXT_STALE"

_HEX_SHA_RE = re.compile(r"^[0-9a-fA-F]{7,64}$")
_BLOOD_SYMBOL_RE = re.compile(
    r"^\s*(?:pub(?:\([^)]*\))?\s+)?(?:async\s+|unsafe\s+)*(?:fn|struct|enum|effect|const)\s+([A-Za-z_][A-Za-z0-9_]*)",
    re.MULTILINE,
)
_BLOOD_IMPORT_RE = re.compile(
    r"^\s*(?:use|import)\s+([A-Za-z0-9_./:-]+)",
    re.MULTILINE,
)
# Content-addressed parse cache keyed by (root_str, rel_path, language, sha256).
# Bounded to avoid unbounded memory growth; security fences are always applied per call.
_PARSE_CACHE: dict[
    tuple[str, str, str, str],
    tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]],
] = {}
_PARSE_CACHE_MAX_ENTRIES: int = 2048


@dataclass(frozen=True)
class FileConeNode:
    """Single file node inside an AST dependency cone."""

    rel_path: str
    sha256: str
    language: str
    hop: int
    symbols: tuple[str, ...]
    imports: tuple[str, ...]
    git_recency_rank: int = 0
    byte_size: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "rel_path": self.rel_path,
            "sha256": self.sha256,
            "language": self.language,
            "hop": self.hop,
            "symbols": list(self.symbols),
            "imports": list(self.imports),
            "git_recency_rank": self.git_recency_rank,
            "byte_size": self.byte_size,
        }


@dataclass(frozen=True)
class MerkleStampV1:
    """Deterministic Merkle stamp over git HEAD and stamped file hashes."""

    schema_version: str = "MerkleStampV1"
    git_head_sha: str = "UNKNOWN"
    file_hashes: Mapping[str, str] = field(default_factory=dict)
    merkle_root: str = ""
    built_at_epoch_ms: int = 0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "git_head_sha": self.git_head_sha,
            "file_hashes": dict(sorted(self.file_hashes.items())),
            "merkle_root": self.merkle_root,
            "built_at_epoch_ms": self.built_at_epoch_ms,
        }


@dataclass(frozen=True)
class AstConeResultV1:
    """Result returned by build_ast_cone."""

    schema_version: str = "AstConeResultV1"
    repo_root: str = ""
    seed_paths: tuple[str, ...] = ()
    nodes: tuple[FileConeNode, ...] = ()
    all_symbols: frozenset[str] = field(default_factory=frozenset)
    all_paths: frozenset[str] = field(default_factory=frozenset)
    merkle: MerkleStampV1 = field(default_factory=MerkleStampV1)
    read_count: int = 0
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "repo_root": self.repo_root,
            "seed_paths": list(self.seed_paths),
            "nodes": [node.to_dict() for node in self.nodes],
            "all_symbols": sorted(self.all_symbols),
            "all_paths": sorted(self.all_paths),
            "merkle": self.merkle.to_dict(),
            "read_count": self.read_count,
            "elapsed_ms": round(self.elapsed_ms, 3),
        }


@dataclass(frozen=True)
class MerkleFreshnessResultV1:
    """Result returned by verify_merkle_freshness."""

    schema_version: str = "MerkleFreshnessResultV1"
    fresh: bool = False
    status: str = CONTEXT_STALE
    head_changed: bool = False
    expected_head_sha: str = "UNKNOWN"
    actual_head_sha: str = "UNKNOWN"
    mutated_files: tuple[str, ...] = ()
    missing_files: tuple[str, ...] = ()
    elapsed_ms: float = 0.0

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "fresh": self.fresh,
            "status": self.status,
            "head_changed": self.head_changed,
            "expected_head_sha": self.expected_head_sha,
            "actual_head_sha": self.actual_head_sha,
            "mutated_files": list(self.mutated_files),
            "missing_files": list(self.missing_files),
            "elapsed_ms": round(self.elapsed_ms, 3),
        }


def _to_posix_rel(raw_path: str | Path) -> str:
    """Normalize a path string to a clean POSIX relative path."""
    text = str(raw_path).replace("\\", "/").strip()
    while text.startswith("./"):
        text = text[2:]
    return text.lstrip("/")


def _is_safe_rel_path(rel_path: str) -> bool:
    """Reject empty paths and parent-directory traversal."""
    if not rel_path:
        return False
    parts = rel_path.split("/")
    if any(part == ".." for part in parts):
        return False
    # Reject Windows drive-prefixed paths like "C:/..."
    if len(parts[0]) >= 2 and parts[0][1] == ":":
        return False
    return True


def _normalize_target_path(repo_root: Path, raw_path: str | Path) -> str | None:
    """Convert an absolute or relative target path to a safe POSIX repo-relative path."""
    raw_str = str(raw_path).strip()
    if not raw_str:
        return None
    candidate = Path(raw_str)
    if candidate.is_absolute():
        try:
            rel = candidate.resolve().relative_to(repo_root.resolve())
            posix = rel.as_posix()
        except ValueError:
            return None
    else:
        posix = _to_posix_rel(raw_str)
    if not _is_safe_rel_path(posix):
        return None
    return posix


def _match_path_pattern(rel_path: str, pattern: str) -> bool:
    """Match a POSIX relative path against a glob or directory prefix pattern."""
    norm_pat = _to_posix_rel(pattern)
    if not norm_pat:
        return False
    pat_stripped = norm_pat.rstrip("/")
    if rel_path == pat_stripped:
        return True
    if rel_path.startswith(pat_stripped + "/"):
        return True
    if fnmatch.fnmatchcase(rel_path, norm_pat):
        return True
    # Handle leading "**/..." matching root-level files as well.
    if norm_pat.startswith("**/") and fnmatch.fnmatchcase(rel_path, norm_pat[3:]):
        return True
    # Handle trailing "/**" matching directory contents.
    if norm_pat.endswith("/**"):
        prefix = norm_pat[:-3].rstrip("/")
        if rel_path == prefix or rel_path.startswith(prefix + "/"):
            return True
    return False


def _is_path_permitted(
    rel_path: str,
    allowed_paths: Sequence[str] | None,
    forbidden_paths: Sequence[str] | None,
) -> bool:
    """Pre-exposure security fence evaluated BEFORE any filesystem read."""
    if not _is_safe_rel_path(rel_path):
        return False
    if forbidden_paths:
        for pattern in forbidden_paths:
            if _match_path_pattern(rel_path, pattern):
                return False
    if allowed_paths is not None:
        return any(_match_path_pattern(rel_path, pattern) for pattern in allowed_paths)
    return True


def _detect_language(rel_path: str) -> str:
    lower = rel_path.lower()
    if lower.endswith((".py", ".pyi")):
        return "python"
    if lower.endswith(".blood"):
        return "blood"
    return "other"


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def compute_merkle_root(git_head_sha: str, file_hashes: Mapping[str, str]) -> str:
    """Compute deterministic SHA-256 over git_head_sha and sorted (rel_path, sha256) pairs."""
    hasher = hashlib.sha256()
    hasher.update(f"HEAD:{git_head_sha}\n".encode("utf-8"))
    normalized_items = sorted((_to_posix_rel(k), str(v)) for k, v in file_hashes.items())
    for rel_path, digest in normalized_items:
        hasher.update(f"{rel_path}:{digest}\n".encode("utf-8"))
    return hasher.hexdigest()


def _read_text_safe(path: Path) -> str | None:
    try:
        return path.read_text(encoding="utf-8")
    except (OSError, UnicodeDecodeError):
        return None


def _lookup_packed_ref(git_dir: Path, ref_name: str) -> str | None:
    packed = git_dir / "packed-refs"
    text = _read_text_safe(packed)
    if not text:
        return None
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#") or stripped.startswith("^"):
            continue
        parts = stripped.split(None, 1)
        if len(parts) == 2 and parts[1].strip() == ref_name:
            candidate = parts[0].strip()
            if _HEX_SHA_RE.match(candidate):
                return candidate
    return None


def resolve_git_head_sha(repo_root: str | Path) -> str:
    """Resolve current git HEAD SHA purely via filesystem reads (zero subprocesses).

    Supports:
    - standard `.git/` directories
    - worktree/submodule `.git` files (`gitdir: ...` + optional `commondir`)
    - detached HEAD
    - loose symbolic refs
    - `packed-refs`
    Returns `"UNKNOWN"` if not a git repository or HEAD cannot be resolved.
    """
    root = Path(repo_root)
    dot_git = root / ".git"
    if not dot_git.exists():
        return "UNKNOWN"

    if dot_git.is_dir():
        gitdir = dot_git
        commondir = dot_git
    elif dot_git.is_file():
        pointer_text = _read_text_safe(dot_git)
        if not pointer_text:
            return "UNKNOWN"
        gitdir_raw: str | None = None
        for line in pointer_text.splitlines():
            stripped = line.strip()
            if stripped.lower().startswith("gitdir:"):
                gitdir_raw = stripped.split(":", 1)[1].strip()
                break
        if not gitdir_raw:
            return "UNKNOWN"
        gitdir_path = Path(gitdir_raw)
        if not gitdir_path.is_absolute():
            gitdir_path = (root / gitdir_path).resolve()
        gitdir = gitdir_path

        commondir = gitdir
        commondir_file = gitdir / "commondir"
        if commondir_file.is_file():
            common_text = _read_text_safe(commondir_file)
            if common_text:
                common_raw = common_text.strip()
                if common_raw:
                    common_path = Path(common_raw)
                    if not common_path.is_absolute():
                        common_path = (gitdir / common_path).resolve()
                    commondir = common_path
    else:
        return "UNKNOWN"

    head_text = _read_text_safe(gitdir / "HEAD")
    if not head_text:
        return "UNKNOWN"
    head_line = head_text.strip()
    if not head_line:
        return "UNKNOWN"

    if head_line.startswith("ref:"):
        ref_name = head_line[4:].strip()
        if not ref_name or ".." in ref_name.split("/"):
            return "UNKNOWN"
        # Check loose ref in gitdir first, then commondir.
        for base in (gitdir, commondir) if commondir != gitdir else (gitdir,):
            ref_file = base / ref_name
            if ref_file.is_file():
                ref_text = _read_text_safe(ref_file)
                if ref_text:
                    candidate = ref_text.strip()
                    if _HEX_SHA_RE.match(candidate):
                        return candidate
        # Fall back to packed-refs in gitdir, then commondir.
        for base in (gitdir, commondir) if commondir != gitdir else (gitdir,):
            packed_sha = _lookup_packed_ref(base, ref_name)
            if packed_sha:
                return packed_sha
        return "UNKNOWN"

    if _HEX_SHA_RE.match(head_line):
        return head_line
    return "UNKNOWN"


def _list_dir_cached(
    root_str: str,
    rel_dir: str,
    dir_cache: dict[str, frozenset[str]],
) -> frozenset[str]:
    """Return cached directory entry names for a single relative directory (no walk)."""
    cached = dir_cache.get(rel_dir)
    if cached is not None:
        return cached
    target = os.path.join(root_str, rel_dir) if rel_dir else root_str
    try:
        entries = frozenset(os.listdir(target))
    except OSError:
        entries = frozenset()
    dir_cache[rel_dir] = entries
    return entries


def _resolve_module_rel_path(
    root_str: str,
    base_dir_rel: str,
    module_parts: list[str],
    extensions: tuple[str, ...] = (".py",),
    dir_cache: dict[str, frozenset[str]] | None = None,
) -> str | None:
    """Directly resolve module path segments to an existing repo-relative file."""
    if not module_parts:
        return None
    cache = dir_cache if dir_cache is not None else {}

    # Walk segments using cached os.listdir to skip external/stdlib modules in O(1).
    current_dir = base_dir_rel
    for idx, part in enumerate(module_parts):
        if not part or part == ".." or part == ".":
            return None
        entries = _list_dir_cached(root_str, current_dir, cache)
        is_last = idx == len(module_parts) - 1
        if is_last:
            for ext in extensions:
                fname = f"{part}{ext}"
                if fname in entries:
                    cand = f"{current_dir}/{fname}" if current_dir else fname
                    if _is_safe_rel_path(cand):
                        full = os.path.join(root_str, cand)
                        if os.path.isfile(full):
                            return cand
            if ".py" in extensions and part in entries:
                sub_dir = f"{current_dir}/{part}" if current_dir else part
                sub_entries = _list_dir_cached(root_str, sub_dir, cache)
                if "__init__.py" in sub_entries:
                    init_cand = f"{sub_dir}/__init__.py"
                    if _is_safe_rel_path(init_cand):
                        return init_cand
            return None
        if part not in entries:
            return None
        current_dir = f"{current_dir}/{part}" if current_dir else part
    return None


def _parent_rel(rel_path: str, levels_up: int = 1) -> str | None:
    """Return POSIX parent directory moved up `levels_up` segments, or None if escaping root."""
    parts = [p for p in rel_path.split("/") if p]
    if levels_up > len(parts):
        return None
    remaining = parts[: len(parts) - levels_up]
    return "/".join(remaining)


def _extract_python_symbols_and_imports(
    source_text: str,
    rel_path: str,
    root_str: str,
    allowed_paths: Sequence[str] | None,
    forbidden_paths: Sequence[str] | None,
    dir_cache: dict[str, frozenset[str]],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Return (symbols, imports, resolved_neighbor_rel_paths) for a Python file."""
    try:
        tree = ast.parse(source_text, filename=rel_path)
    except (SyntaxError, ValueError):
        return (), (), ()

    symbols: list[str] = []
    seen_symbols: set[str] = set()

    def _add_symbol(name: str) -> None:
        if name and name not in seen_symbols:
            seen_symbols.add(name)
            symbols.append(name)

    def _extract_target_names(target: ast.AST) -> None:
        if isinstance(target, ast.Name):
            _add_symbol(target.id)
        elif isinstance(target, (ast.Tuple, ast.List)):
            for elt in target.elts:
                _extract_target_names(elt)

    for node in tree.body:
        if isinstance(node, ast.ClassDef):
            _add_symbol(node.name)
            for item in node.body:
                if isinstance(item, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
                    _add_symbol(item.name)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
            _add_symbol(node.name)
        elif isinstance(node, ast.Assign):
            for target in node.targets:
                _extract_target_names(target)
        elif isinstance(node, ast.AnnAssign):
            _extract_target_names(node.target)

    imports: list[str] = []
    seen_imports: set[str] = set()
    neighbors: list[str] = []
    seen_neighbors: set[str] = set()

    def _record_import(entry: str) -> None:
        if entry and entry not in seen_imports:
            seen_imports.add(entry)
            imports.append(entry)

    def _record_neighbor(resolved_rel: str) -> None:
        if not _is_path_permitted(resolved_rel, allowed_paths, forbidden_paths):
            return
        _record_import(resolved_rel)
        if resolved_rel not in seen_neighbors:
            seen_neighbors.add(resolved_rel)
            neighbors.append(resolved_rel)

    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                mod_name = alias.name
                parts = [p for p in mod_name.split(".") if p]
                resolved = _resolve_module_rel_path(root_str, "", parts, dir_cache=dir_cache)
                if resolved is not None:
                    _record_neighbor(resolved)
                else:
                    _record_import(mod_name)
        elif isinstance(node, ast.ImportFrom):
            mod_name = node.module or ""
            mod_parts = [p for p in mod_name.split(".") if p]
            if node.level > 0:
                base_rel = _parent_rel(rel_path, levels_up=node.level)
                if base_rel is None:
                    continue
                found_any = False
                if mod_parts:
                    resolved = _resolve_module_rel_path(
                        root_str, base_rel, mod_parts, dir_cache=dir_cache
                    )
                    if resolved is not None:
                        _record_neighbor(resolved)
                        found_any = True
                for alias in node.names:
                    if alias.name == "*":
                        continue
                    sub_resolved = _resolve_module_rel_path(
                        root_str, base_rel, [*mod_parts, alias.name], dir_cache=dir_cache
                    )
                    if sub_resolved is not None:
                        _record_neighbor(sub_resolved)
                        found_any = True
                if not found_any and mod_name:
                    _record_import("." * node.level + mod_name)
            else:
                found_any = False
                if mod_parts:
                    # Fast reject: if top-level package/module doesn't exist in repo root, skip all aliases.
                    top_entries = _list_dir_cached(root_str, "", dir_cache)
                    top = mod_parts[0]
                    if top not in top_entries and f"{top}.py" not in top_entries:
                        _record_import(mod_name)
                        continue
                    resolved = _resolve_module_rel_path(
                        root_str, "", mod_parts, dir_cache=dir_cache
                    )
                    if resolved is not None:
                        _record_neighbor(resolved)
                        found_any = True
                    for alias in node.names:
                        if alias.name == "*":
                            continue
                        sub_resolved = _resolve_module_rel_path(
                            root_str, "", [*mod_parts, alias.name], dir_cache=dir_cache
                        )
                        if sub_resolved is not None:
                            _record_neighbor(sub_resolved)
                            found_any = True
                if not found_any and mod_name:
                    _record_import(mod_name)

    return tuple(symbols), tuple(imports), tuple(neighbors)


def _extract_blood_symbols_and_imports(
    source_text: str,
    rel_path: str,
    root_str: str,
    allowed_paths: Sequence[str] | None,
    forbidden_paths: Sequence[str] | None,
    dir_cache: dict[str, frozenset[str]],
) -> tuple[tuple[str, ...], tuple[str, ...], tuple[str, ...]]:
    """Return (symbols, imports, resolved_neighbor_rel_paths) for a Blood file."""
    symbols: list[str] = []
    seen_symbols: set[str] = set()
    for match in _BLOOD_SYMBOL_RE.finditer(source_text):
        sym = match.group(1)
        if sym not in seen_symbols:
            seen_symbols.add(sym)
            symbols.append(sym)

    imports: list[str] = []
    seen_imports: set[str] = set()
    neighbors: list[str] = []
    seen_neighbors: set[str] = set()
    base_rel = _parent_rel(rel_path, levels_up=1) or ""

    for match in _BLOOD_IMPORT_RE.finditer(source_text):
        raw_mod = match.group(1).strip()
        if not raw_mod:
            continue
        cleaned = raw_mod.replace("::", "/").strip("/")
        parts = [p for p in cleaned.split("/") if p and p != "."]
        if not parts:
            continue
        resolved = _resolve_module_rel_path(
            root_str, base_rel, parts, extensions=(".blood",), dir_cache=dir_cache
        )
        if resolved is None:
            resolved = _resolve_module_rel_path(
                root_str, "", parts, extensions=(".blood",), dir_cache=dir_cache
            )
        if resolved is not None:
            if _is_path_permitted(resolved, allowed_paths, forbidden_paths):
                if resolved not in seen_imports:
                    seen_imports.add(resolved)
                    imports.append(resolved)
                if resolved not in seen_neighbors:
                    seen_neighbors.add(resolved)
                    neighbors.append(resolved)
        elif raw_mod not in seen_imports:
            seen_imports.add(raw_mod)
            imports.append(raw_mod)

    return tuple(symbols), tuple(imports), tuple(neighbors)


def build_ast_cone(
    repo_root: str | Path,
    target_paths: Sequence[str],
    *,
    max_hops: int = 2,
    max_files: int = 64,
    include_git_recency: bool = False,
    allowed_paths: Sequence[str] | None = None,
    forbidden_paths: Sequence[str] | None = None,
) -> AstConeResultV1:
    """Build a bounded AST dependency cone around `target_paths` with pre-read fencing."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    root_str = str(root)
    dir_cache: dict[str, frozenset[str]] = {}
    effective_max_hops = max(0, int(max_hops))
    effective_max_files = max(0, int(max_files))

    seed_list: list[str] = []
    seen_seeds: set[str] = set()
    queue: deque[tuple[str, int]] = deque()
    enqueued: set[str] = set()

    for raw in target_paths:
        norm = _normalize_target_path(root, raw)
        if norm is None:
            continue
        if not _is_path_permitted(norm, allowed_paths, forbidden_paths):
            continue
        if norm not in seen_seeds:
            seen_seeds.add(norm)
            seed_list.append(norm)
        if norm not in enqueued:
            enqueued.add(norm)
            queue.append((norm, 0))

    nodes: list[FileConeNode] = []
    all_symbols: set[str] = set()
    all_paths: set[str] = set()
    file_hashes: dict[str, str] = {}
    read_count = 0

    while queue and len(nodes) < effective_max_files:
        rel_path, hop = queue.popleft()
        if not _is_path_permitted(rel_path, allowed_paths, forbidden_paths):
            continue
        full_path = os.path.join(root_str, rel_path)
        if not os.path.isfile(full_path):
            continue
        try:
            with open(full_path, "rb") as fh:
                raw_bytes = fh.read()
        except OSError:
            continue
        read_count += 1

        digest = _sha256_hex(raw_bytes)
        byte_size = len(raw_bytes)
        language = _detect_language(rel_path)

        symbols: tuple[str, ...] = ()
        imports: tuple[str, ...] = ()
        neighbors: tuple[str, ...] = ()

        if language in ("python", "blood"):
            cache_key = (root_str, rel_path, language, digest)
            cached = _PARSE_CACHE.get(cache_key)
            if cached is not None:
                symbols, raw_imports, raw_neighbors = cached
                if allowed_paths is None and not forbidden_paths:
                    imports = raw_imports
                    neighbors = raw_neighbors
                else:
                    neighbors = tuple(
                        n
                        for n in raw_neighbors
                        if _is_path_permitted(n, allowed_paths, forbidden_paths)
                    )
                    allowed_neighbors = set(neighbors)
                    raw_neighbor_set = set(raw_neighbors)
                    imports = tuple(
                        imp
                        for imp in raw_imports
                        if imp not in raw_neighbor_set or imp in allowed_neighbors
                    )
            else:
                text = raw_bytes.decode("utf-8", errors="replace")
                if language == "python":
                    raw_symbols, raw_imports, raw_neighbors = _extract_python_symbols_and_imports(
                        text, rel_path, root_str, None, None, dir_cache
                    )
                else:
                    raw_symbols, raw_imports, raw_neighbors = _extract_blood_symbols_and_imports(
                        text, rel_path, root_str, None, None, dir_cache
                    )
                if len(_PARSE_CACHE) >= _PARSE_CACHE_MAX_ENTRIES:
                    _PARSE_CACHE.clear()
                _PARSE_CACHE[cache_key] = (raw_symbols, raw_imports, raw_neighbors)
                symbols = raw_symbols
                if allowed_paths is None and not forbidden_paths:
                    imports = raw_imports
                    neighbors = raw_neighbors
                else:
                    neighbors = tuple(
                        n
                        for n in raw_neighbors
                        if _is_path_permitted(n, allowed_paths, forbidden_paths)
                    )
                    allowed_neighbors = set(neighbors)
                    raw_neighbor_set = set(raw_neighbors)
                    imports = tuple(
                        imp
                        for imp in raw_imports
                        if imp not in raw_neighbor_set or imp in allowed_neighbors
                    )

        node = FileConeNode(
            rel_path=rel_path,
            sha256=digest,
            language=language,
            hop=hop,
            symbols=symbols,
            imports=imports,
            git_recency_rank=0,
            byte_size=byte_size,
        )
        nodes.append(node)
        all_paths.add(rel_path)
        all_symbols.update(symbols)
        file_hashes[rel_path] = digest

        if hop < effective_max_hops:
            for neighbor_rel in neighbors:
                if neighbor_rel not in enqueued:
                    enqueued.add(neighbor_rel)
                    queue.append((neighbor_rel, hop + 1))

    if include_git_recency and nodes:
        # Preserve deterministic ordering without spawning subprocesses.
        nodes = [
            FileConeNode(
                rel_path=n.rel_path,
                sha256=n.sha256,
                language=n.language,
                hop=n.hop,
                symbols=n.symbols,
                imports=n.imports,
                git_recency_rank=idx,
                byte_size=n.byte_size,
            )
            for idx, n in enumerate(nodes)
        ]

    head_sha = resolve_git_head_sha(root)
    merkle_root = compute_merkle_root(head_sha, file_hashes)
    merkle = MerkleStampV1(
        schema_version="MerkleStampV1",
        git_head_sha=head_sha,
        file_hashes=dict(sorted(file_hashes.items())),
        merkle_root=merkle_root,
        built_at_epoch_ms=int(time.time() * 1000),
    )

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return AstConeResultV1(
        schema_version="AstConeResultV1",
        repo_root=str(root),
        seed_paths=tuple(seed_list),
        nodes=tuple(nodes),
        all_symbols=frozenset(all_symbols),
        all_paths=frozenset(all_paths),
        merkle=merkle,
        read_count=read_count,
        elapsed_ms=elapsed_ms,
    )


def _extract_stamp_and_root(
    slice_or_stamp: Any,
    repo_root: str | Path | None,
) -> tuple[str, dict[str, str], Path]:
    """Extract (expected_head_sha, file_hashes, resolved_root) from accepted stamp forms."""
    inferred_root: str | Path | None = repo_root

    if isinstance(slice_or_stamp, MerkleStampV1):
        expected_head = slice_or_stamp.git_head_sha
        raw_hashes = slice_or_stamp.file_hashes
    elif isinstance(slice_or_stamp, AstConeResultV1):
        expected_head = slice_or_stamp.merkle.git_head_sha
        raw_hashes = slice_or_stamp.merkle.file_hashes
        if inferred_root is None and slice_or_stamp.repo_root:
            inferred_root = slice_or_stamp.repo_root
    elif isinstance(slice_or_stamp, Mapping):
        if inferred_root is None and slice_or_stamp.get("repo_root"):
            inferred_root = str(slice_or_stamp["repo_root"])
        nested = slice_or_stamp.get("merkle")
        if isinstance(nested, MerkleStampV1):
            expected_head = nested.git_head_sha
            raw_hashes = nested.file_hashes
        elif isinstance(nested, Mapping):
            expected_head = str(nested.get("git_head_sha", "UNKNOWN"))
            raw_hashes = nested.get("file_hashes", {}) or {}
        else:
            expected_head = str(slice_or_stamp.get("git_head_sha", "UNKNOWN"))
            raw_hashes = slice_or_stamp.get("file_hashes", {}) or {}
    elif hasattr(slice_or_stamp, "merkle"):
        merkle_obj = slice_or_stamp.merkle
        if inferred_root is None and getattr(slice_or_stamp, "repo_root", None):
            inferred_root = getattr(slice_or_stamp, "repo_root")
        if isinstance(merkle_obj, Mapping):
            expected_head = str(merkle_obj.get("git_head_sha", "UNKNOWN"))
            raw_hashes = merkle_obj.get("file_hashes", {}) or {}
        else:
            expected_head = str(getattr(merkle_obj, "git_head_sha", "UNKNOWN"))
            raw_hashes = getattr(merkle_obj, "file_hashes", {}) or {}
    else:
        raise TypeError(f"Unsupported stamp/slice type: {type(slice_or_stamp).__name__}")

    root = Path(inferred_root).resolve() if inferred_root is not None else Path.cwd().resolve()
    normalized_hashes = {_to_posix_rel(k): str(v) for k, v in raw_hashes.items()}
    return expected_head, normalized_hashes, root


def verify_merkle_freshness(
    slice_or_stamp: Any,
    repo_root: str | Path | None = None,
) -> MerkleFreshnessResultV1:
    """Verify freshness of a Merkle stamp or cone/slice without spawning subprocesses."""
    t0 = time.perf_counter()
    expected_head_sha, file_hashes, root = _extract_stamp_and_root(slice_or_stamp, repo_root)
    actual_head_sha = resolve_git_head_sha(root)
    head_changed = actual_head_sha != expected_head_sha

    mutated: list[str] = []
    missing: list[str] = []

    for rel_path in sorted(file_hashes.keys()):
        expected_hash = file_hashes[rel_path]
        if not _is_safe_rel_path(rel_path):
            mutated.append(rel_path)
            missing.append(rel_path)
            continue
        full_path = root / rel_path
        if not full_path.is_file():
            mutated.append(rel_path)
            missing.append(rel_path)
            continue
        try:
            actual_hash = _sha256_hex(full_path.read_bytes())
        except OSError:
            mutated.append(rel_path)
            missing.append(rel_path)
            continue
        if actual_hash != expected_hash:
            mutated.append(rel_path)

    fresh = (not head_changed) and (len(mutated) == 0)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return MerkleFreshnessResultV1(
        schema_version="MerkleFreshnessResultV1",
        fresh=fresh,
        status=CONTEXT_FRESH if fresh else CONTEXT_STALE,
        head_changed=head_changed,
        expected_head_sha=expected_head_sha,
        actual_head_sha=actual_head_sha,
        mutated_files=tuple(mutated),
        missing_files=tuple(missing),
        elapsed_ms=elapsed_ms,
    )
