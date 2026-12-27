"""Pre-execution AST/semantic novelty rejection-sampling and UCB1 operator bandit.

Implements WN2-08 (ShinkaEvolve-inspired):
1. ``ShinkaNoveltyFilter``: fast (<2 ms) pure-stdlib AST canonicalization (docstring
   stripping + scope-aware alpha-normalization), Weisfeiler-Lehman (WL) subtree
   hashing, and normalized token-shingle cosine similarity with graceful fallback
   for non-Python / syntax-error text and an optional injectable semantic callback.
2. ``UCB1OperatorBandit``: discounted sliding-window UCB1 mutation-operator bandit
   with cold-start arm coverage, deterministic tie-breaking, regime-shift adaptation,
   and ``DecisionContractV1`` / ``DecisionEffectV1`` / ``e_value`` outcome extraction.
"""

from __future__ import annotations

import ast
from collections import Counter, deque
from dataclasses import dataclass
from functools import lru_cache
from hashlib import blake2b, sha256
import math
import re
import time
from typing import Any, Callable, Mapping

__all__ = (
    "BANDIT_SCHEMA_VERSION",
    "DEFAULT_MUTATION_OPERATORS",
    "NOVELTY_SCHEMA_VERSION",
    "BanditConfig",
    "NoveltyDecision",
    "ShinkaNoveltyConfig",
    "ShinkaNoveltyFilter",
    "UCB1OperatorBandit",
    "extract_e_value_delta",
)

NOVELTY_SCHEMA_VERSION = "ShinkaNoveltyV1"
BANDIT_SCHEMA_VERSION = "UCB1OperatorBanditV1"

DEFAULT_MUTATION_OPERATORS: tuple[str, ...] = (
    "algorithmic_rewrite",
    "boundary_hardening",
    "vectorization_blood_demotion",
    "portal_composition",
    "strangler_split",
)

# Curated core builtins preserved across alpha-normalization so distinct builtin
# calls (e.g. len vs sum vs min vs max) never collapse to identical WL labels,
# while remaining stable across Python minor versions.
_PRESERVED_BUILTINS: frozenset[str] = frozenset(
    {
        "abs",
        "all",
        "any",
        "bool",
        "bytes",
        "callable",
        "chr",
        "dict",
        "divmod",
        "enumerate",
        "filter",
        "float",
        "frozenset",
        "getattr",
        "hasattr",
        "hash",
        "int",
        "isinstance",
        "issubclass",
        "iter",
        "len",
        "list",
        "map",
        "max",
        "min",
        "next",
        "object",
        "ord",
        "pow",
        "print",
        "range",
        "repr",
        "reversed",
        "round",
        "set",
        "setattr",
        "slice",
        "sorted",
        "str",
        "sum",
        "super",
        "tuple",
        "type",
        "zip",
        "True",
        "False",
        "None",
        "Exception",
        "ValueError",
        "TypeError",
        "KeyError",
        "IndexError",
        "RuntimeError",
        "ZeroDivisionError",
        "AttributeError",
        "NotImplementedError",
        "StopIteration",
        "OSError",
        "FileNotFoundError",
    }
)

_IGNORED_CONTEXT_TYPES = (ast.Load, ast.Store, ast.Del)

# Non-backtracking regexes for fallback (non-Python / SyntaxError) tokenization.
_BLOCK_COMMENT_RE = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT_RE = re.compile(r"(?:#|//|--)[^\n]*")
_FALLBACK_TOKEN_RE = re.compile(
    r"[A-Za-z_][A-Za-z0-9_]*|\d+(?:\.\d+)?|[^\sA-Za-z0-9_]+"
)

_NESTED_CONTAINER_KEYS = (
    "decision_effect",
    "decision_contract",
    "effect",
    "contract",
)
_DELTA_CONTAINER_KEYS = (
    "behavioral_delta",
    "behavioral_delta_receipt",
    "downstream_receipt",
)
_NUMERIC_DELTA_KEYS = ("e_value_delta", "e_value", "fitness_delta", "delta", "reward")
_PRIMITIVE_TYPES = (
    type(None),
    bool,
    int,
    float,
    str,
    bytes,
    list,
    tuple,
    set,
    frozenset,
)


_MASK64 = (1 << 64) - 1
_FNV_OFFSET = 14695981039346656037
_FNV_PRIME = 1099511628211


@lru_cache(maxsize=4096)
def _hash64_str(payload: str) -> int:
    """Deterministic C-accelerated 64-bit blake2b digest for structural labels."""
    digest = blake2b(payload.encode("utf-8"), digest_size=8).digest()
    return int.from_bytes(digest, "little")


def _hash64_ints(depth: int, base: int, kids: list[int], values: list[int]) -> int:
    """Deterministic fast 64-bit hash combining WL node depth, label, and children."""
    h = (_FNV_OFFSET ^ (depth * 0x9E3779B97F4A7C15)) & _MASK64
    h = ((h ^ base) * _FNV_PRIME) & _MASK64
    for k in kids:
        h = ((h ^ values[k]) * _FNV_PRIME) & _MASK64
    return h


def _vector_norm(counts: Counter[int]) -> float:
    if not counts:
        return 0.0
    total = 0
    for val in counts.values():
        total += val * val
    return math.sqrt(total)


def _cosine_similarity(
    left: Counter[int],
    left_norm: float,
    right: Counter[int],
    right_norm: float,
) -> float:
    if left_norm == 0.0 or right_norm == 0.0:
        return 0.0
    if len(left) > len(right):
        left, right = right, left
    dot = 0
    get = right.get
    for key, lval in left.items():
        rval = get(key)
        if rval is not None:
            dot += lval * rval
    if dot == 0:
        return 0.0
    sim = dot / (left_norm * right_norm)
    if sim > 1.0:
        return 1.0
    if sim < 0.0:
        return 0.0
    return sim


def _finite_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        num = float(value)
    except OverflowError:
        return None
    return num if math.isfinite(num) else None


def _signature_from_counts(counts: Counter[int], prefix: str) -> str:
    payload = prefix + ";".join(f"{k:x}:{counts[k]}" for k in sorted(counts))
    return sha256(payload.encode("ascii")).hexdigest()


def _strip_leading_docstring(body: list[ast.stmt]) -> None:
    """Remove a leading string-literal docstring from a module/class/function body."""
    if not body:
        return
    first = body[0]
    if (
        isinstance(first, ast.Expr)
        and isinstance(first.value, ast.Constant)
        and isinstance(first.value.value, str)
    ):
        body.pop(0)
        if not body:
            body.append(ast.Pass())


class _Scope:
    __slots__ = ("mapping", "counter", "is_comprehension", "depth", "preserved")

    def __init__(self, *, is_comprehension: bool = False, depth: int = 0) -> None:
        self.mapping: dict[str, str] = {}
        self.counter: int = 0
        self.is_comprehension: bool = is_comprehension
        self.depth: int = depth
        self.preserved: set[str] = set()

    def bind(self, name: str) -> str:
        if name in _PRESERVED_BUILTINS or name in self.preserved:
            return name
        existing = self.mapping.get(name)
        if existing is not None:
            return existing
        canonical = f"s{self.depth}_v{self.counter}"
        self.counter += 1
        self.mapping[name] = canonical
        return canonical

    def bind_fresh(self, name: str) -> tuple[str | None, str]:
        if name in _PRESERVED_BUILTINS or name in self.preserved:
            return None, name
        previous = self.mapping.get(name)
        canonical = f"s{self.depth}_v{self.counter}"
        self.counter += 1
        self.mapping[name] = canonical
        return previous, canonical


class _AlphaNormalizer(ast.NodeTransformer):
    """Scope-aware alpha-normalizer for local variables, parameters, and bindings."""

    def __init__(self) -> None:
        self._scopes: list[_Scope] = [_Scope(is_comprehension=False, depth=0)]

    def _current(self) -> _Scope:
        return self._scopes[-1]

    def _lookup(self, name: str) -> str:
        if name in _PRESERVED_BUILTINS:
            return name
        for scope in reversed(self._scopes):
            if name in scope.preserved:
                return name
            mapped = scope.mapping.get(name)
            if mapped is not None:
                return mapped
        return name

    def _bind_walrus(self, name: str) -> str:
        # Per PEP 572, walrus targets bind in the nearest enclosing non-comprehension scope.
        for scope in reversed(self._scopes):
            if not scope.is_comprehension:
                return scope.bind(name)
        return self._current().bind(name)

    def _collect_declared_globals(self, body: list[ast.stmt], scope: _Scope) -> None:
        for stmt in body:
            if isinstance(stmt, (ast.Global, ast.Nonlocal)):
                scope.preserved.update(stmt.names)

    def _bind_arguments(self, args: ast.arguments, scope: _Scope) -> None:
        for arg in args.posonlyargs:
            arg.arg = scope.bind(arg.arg)
        for arg in args.args:
            arg.arg = scope.bind(arg.arg)
        if args.vararg is not None:
            args.vararg.arg = scope.bind(args.vararg.arg)
        for arg in args.kwonlyargs:
            arg.arg = scope.bind(arg.arg)
        if args.kwarg is not None:
            args.kwarg.arg = scope.bind(args.kwarg.arg)

    def _visit_args_annotations_and_defaults(self, args: ast.arguments) -> None:
        args.defaults = [self.visit(d) for d in args.defaults]
        args.kw_defaults = [
            self.visit(d) if d is not None else None for d in args.kw_defaults
        ]
        for group in (args.posonlyargs, args.args, args.kwonlyargs):
            for arg in group:
                if arg.annotation is not None:
                    arg.annotation = self.visit(arg.annotation)
        if args.vararg is not None and args.vararg.annotation is not None:
            args.vararg.annotation = self.visit(args.vararg.annotation)
        if args.kwarg is not None and args.kwarg.annotation is not None:
            args.kwarg.annotation = self.visit(args.kwarg.annotation)

    def visit_Module(self, node: ast.Module) -> ast.Module:
        _strip_leading_docstring(node.body)
        self._collect_declared_globals(node.body, self._current())
        node.body = [self.visit(stmt) for stmt in node.body]
        return node

    def _visit_function(
        self, node: ast.FunctionDef | ast.AsyncFunctionDef
    ) -> ast.FunctionDef | ast.AsyncFunctionDef:
        _strip_leading_docstring(node.body)
        node.decorator_list = [self.visit(d) for d in node.decorator_list]
        self._visit_args_annotations_and_defaults(node.args)
        if node.returns is not None:
            node.returns = self.visit(node.returns)

        scope = _Scope(is_comprehension=False, depth=len(self._scopes))
        self._collect_declared_globals(node.body, scope)
        self._scopes.append(scope)
        try:
            self._bind_arguments(node.args, scope)
            node.body = [self.visit(stmt) for stmt in node.body]
        finally:
            self._scopes.pop()
        return node

    def visit_FunctionDef(self, node: ast.FunctionDef) -> ast.FunctionDef:
        return self._visit_function(node)  # type: ignore[return-value]

    def visit_AsyncFunctionDef(
        self, node: ast.AsyncFunctionDef
    ) -> ast.AsyncFunctionDef:
        return self._visit_function(node)  # type: ignore[return-value]

    def visit_ClassDef(self, node: ast.ClassDef) -> ast.ClassDef:
        _strip_leading_docstring(node.body)
        node.decorator_list = [self.visit(d) for d in node.decorator_list]
        node.bases = [self.visit(b) for b in node.bases]
        node.keywords = [self.visit(kw) for kw in node.keywords]
        scope = _Scope(is_comprehension=False, depth=len(self._scopes))
        self._scopes.append(scope)
        try:
            node.body = [self.visit(stmt) for stmt in node.body]
        finally:
            self._scopes.pop()
        return node

    def visit_Lambda(self, node: ast.Lambda) -> ast.Lambda:
        self._visit_args_annotations_and_defaults(node.args)
        scope = _Scope(is_comprehension=False, depth=len(self._scopes))
        self._scopes.append(scope)
        try:
            self._bind_arguments(node.args, scope)
            node.body = self.visit(node.body)
        finally:
            self._scopes.pop()
        return node

    def visit_Assign(self, node: ast.Assign) -> ast.Assign:
        node.value = self.visit(node.value)
        node.targets = [self.visit(t) for t in node.targets]
        return node

    def visit_AnnAssign(self, node: ast.AnnAssign) -> ast.AnnAssign:
        node.annotation = self.visit(node.annotation)
        if node.value is not None:
            node.value = self.visit(node.value)
        node.target = self.visit(node.target)
        return node

    def visit_AugAssign(self, node: ast.AugAssign) -> ast.AugAssign:
        node.value = self.visit(node.value)
        node.target = self.visit(node.target)
        return node

    def visit_For(self, node: ast.For) -> ast.For:
        node.iter = self.visit(node.iter)
        node.target = self.visit(node.target)
        node.body = [self.visit(s) for s in node.body]
        node.orelse = [self.visit(s) for s in node.orelse]
        return node

    def visit_AsyncFor(self, node: ast.AsyncFor) -> ast.AsyncFor:
        node.iter = self.visit(node.iter)
        node.target = self.visit(node.target)
        node.body = [self.visit(s) for s in node.body]
        node.orelse = [self.visit(s) for s in node.orelse]
        return node

    def visit_With(self, node: ast.With) -> ast.With:
        for item in node.items:
            item.context_expr = self.visit(item.context_expr)
            if item.optional_vars is not None:
                item.optional_vars = self.visit(item.optional_vars)
        node.body = [self.visit(s) for s in node.body]
        return node

    def visit_AsyncWith(self, node: ast.AsyncWith) -> ast.AsyncWith:
        for item in node.items:
            item.context_expr = self.visit(item.context_expr)
            if item.optional_vars is not None:
                item.optional_vars = self.visit(item.optional_vars)
        node.body = [self.visit(s) for s in node.body]
        return node

    def visit_NamedExpr(self, node: ast.NamedExpr) -> ast.NamedExpr:
        node.value = self.visit(node.value)
        if isinstance(node.target, ast.Name):
            node.target.id = self._bind_walrus(node.target.id)
        else:
            node.target = self.visit(node.target)
        return node

    def _visit_comprehension_node(
        self,
        node: ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp,
    ) -> ast.AST:
        generators = node.generators
        if not generators:
            return self.generic_visit(node)
        generators[0].iter = self.visit(generators[0].iter)
        scope = _Scope(is_comprehension=True, depth=len(self._scopes))
        self._scopes.append(scope)
        try:
            generators[0].target = self.visit(generators[0].target)
            generators[0].ifs = [self.visit(cond) for cond in generators[0].ifs]
            for gen in generators[1:]:
                gen.iter = self.visit(gen.iter)
                gen.target = self.visit(gen.target)
                gen.ifs = [self.visit(cond) for cond in gen.ifs]
            if isinstance(node, ast.DictComp):
                node.key = self.visit(node.key)
                node.value = self.visit(node.value)
            else:
                node.elt = self.visit(node.elt)
        finally:
            self._scopes.pop()
        return node

    def visit_ListComp(self, node: ast.ListComp) -> ast.AST:
        return self._visit_comprehension_node(node)

    def visit_SetComp(self, node: ast.SetComp) -> ast.AST:
        return self._visit_comprehension_node(node)

    def visit_DictComp(self, node: ast.DictComp) -> ast.AST:
        return self._visit_comprehension_node(node)

    def visit_GeneratorExp(self, node: ast.GeneratorExp) -> ast.AST:
        return self._visit_comprehension_node(node)

    def visit_ExceptHandler(self, node: ast.ExceptHandler) -> ast.ExceptHandler:
        if node.type is not None:
            node.type = self.visit(node.type)
        scope = self._current()
        orig_name = node.name
        previous: str | None = None
        bound = False
        if orig_name is not None:
            previous, canonical = scope.bind_fresh(orig_name)
            node.name = canonical
            bound = (
                orig_name not in _PRESERVED_BUILTINS
                and orig_name not in scope.preserved
            )
        try:
            node.body = [self.visit(s) for s in node.body]
        finally:
            if bound and orig_name is not None:
                if previous is None:
                    scope.mapping.pop(orig_name, None)
                else:
                    scope.mapping[orig_name] = previous
        return node

    def visit_Name(self, node: ast.Name) -> ast.Name:
        if isinstance(node.ctx, ast.Store):
            node.id = self._current().bind(node.id)
        else:
            node.id = self._lookup(node.id)
        return node


def _node_label(node: ast.AST) -> str:
    """Return a canonical structural label for an already alpha-normalized AST node."""
    if isinstance(node, ast.Constant):
        return f"C:{type(node.value).__name__}:{node.value!r}"
    if isinstance(node, ast.Name):
        return f"N:{node.id}"
    if isinstance(node, ast.Attribute):
        return f"A:{node.attr}"
    if isinstance(node, ast.arg):
        return f"P:{node.arg}"
    if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef)):
        return f"{type(node).__name__}:{node.name}"
    if isinstance(node, ast.ClassDef):
        return f"ClassDef:{node.name}"
    if isinstance(node, ast.keyword):
        return f"KW:{node.arg}"
    if isinstance(node, ast.alias):
        return f"AL:{node.name}:{node.asname or ''}"
    if isinstance(node, ast.ImportFrom):
        return f"IF:{node.level}:{node.module or ''}"
    if isinstance(node, ast.ExceptHandler):
        return f"EH:{node.name or ''}"
    return type(node).__name__


def _build_shingles_from_hashes(
    token_hashes: list[int], shingle_size: int
) -> Counter[int]:
    n = len(token_hashes)
    if n == 0:
        return Counter()
    if n <= shingle_size:
        h = _FNV_OFFSET
        for th in token_hashes:
            h = ((h ^ th) * _FNV_PRIME) & _MASK64
        return Counter({h: 1})
    counts: Counter[int] = Counter()
    prime = _FNV_PRIME
    mask = _MASK64
    offset = _FNV_OFFSET
    for i in range(n - shingle_size + 1):
        h = offset
        for j in range(i, i + shingle_size):
            h = ((h ^ token_hashes[j]) * prime) & mask
        counts[h] += 1
    return counts


def _build_shingles(tokens: list[str], shingle_size: int) -> Counter[int]:
    if not tokens:
        return Counter()
    return _build_shingles_from_hashes([_hash64_str(t) for t in tokens], shingle_size)


def _tokenize_fallback(source: str) -> list[str]:
    """Lightweight comment-stripping tokenizer for non-Python or syntactically invalid text."""
    cleaned = _BLOCK_COMMENT_RE.sub(" ", source)
    cleaned = _LINE_COMMENT_RE.sub(" ", cleaned)
    return [tok.lower() for tok in _FALLBACK_TOKEN_RE.findall(cleaned)]


def _extract_ast_features(
    tree: ast.AST,
    *,
    wl_iterations: int,
    shingle_size: int,
) -> tuple[Counter[int], Counter[int], str]:
    """Extract WL subtree multiset, normalized token shingles, and canonical signature."""
    labels: list[str] = []
    children_list: list[list[int]] = []

    _AST = ast.AST
    _ignored = _IGNORED_CONTEXT_TYPES
    _hash = _hash64_str
    _node_lbl = _node_label

    def _collect(node: ast.AST, field_name: str = "") -> int:
        idx = len(labels)
        base_lbl = _node_lbl(node)
        nd = node.__dict__
        absent: list[str] = []
        field_entries: list[tuple[str, Any]] = []
        for field in node._fields:
            val = nd.get(field)
            if val is None:
                absent.append(f"!{field}")
            else:
                field_entries.append((field, val))
        if absent:
            base_lbl = f"{base_lbl}|{','.join(absent)}"
        if field_name:
            base_lbl = f"{field_name}:{base_lbl}"
        labels.append(base_lbl)
        kids: list[int] = []
        children_list.append(kids)
        for field, val in field_entries:
            vt = type(val)
            if vt is list:
                for item in val:
                    if isinstance(item, _AST) and not isinstance(item, _ignored):
                        kids.append(_collect(item, field))
            elif isinstance(val, _AST) and not isinstance(val, _ignored):
                kids.append(_collect(val, field))
        return idx

    _collect(tree)

    label_hashes = [_hash(lbl) for lbl in labels]
    shingles = _build_shingles_from_hashes(label_hashes, shingle_size)

    cur = label_hashes
    wl_counts: Counter[int] = Counter(cur)

    for depth in range(1, wl_iterations + 1):
        nxt: list[int] = [0] * len(cur)
        for i, base_label in enumerate(cur):
            nxt[i] = _hash64_ints(depth, base_label, children_list[i], cur)
        wl_counts.update(nxt)
        cur = nxt

    wl_signature = _signature_from_counts(wl_counts, "wl:")
    return wl_counts, shingles, wl_signature


@dataclass(frozen=True)
class NoveltyDecision:
    """Result of evaluating a mutation candidate for pre-execution novelty."""

    accepted: bool
    similarity: float
    nearest_id: str | None
    wl_signature: str
    latency_ms: float
    reason: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": NOVELTY_SCHEMA_VERSION,
            "accepted": self.accepted,
            "similarity": self.similarity,
            "nearest_id": self.nearest_id,
            "wl_signature": self.wl_signature,
            "latency_ms": self.latency_ms,
            "reason": self.reason,
        }


@dataclass(frozen=True)
class ShinkaNoveltyConfig:
    """Configuration for ``ShinkaNoveltyFilter``."""

    similarity_threshold: float = 0.92
    wl_iterations: int = 2
    shingle_size: int = 3
    wl_weight: float = 0.65
    shingle_weight: float = 0.35
    semantic_tiebreak_band: float = 0.08
    max_archive_size: int | None = None

    def __post_init__(self) -> None:
        if not math.isfinite(self.similarity_threshold) or not (
            0.0 <= self.similarity_threshold <= 1.0
        ):
            raise ValueError("similarity_threshold must be finite and in [0.0, 1.0]")
        if isinstance(self.wl_iterations, bool) or self.wl_iterations < 0:
            raise ValueError("wl_iterations must be a non-negative integer")
        if isinstance(self.shingle_size, bool) or self.shingle_size < 1:
            raise ValueError("shingle_size must be >= 1")
        if not math.isfinite(self.wl_weight) or self.wl_weight < 0.0:
            raise ValueError("wl_weight must be finite and >= 0.0")
        if not math.isfinite(self.shingle_weight) or self.shingle_weight < 0.0:
            raise ValueError("shingle_weight must be finite and >= 0.0")
        if (self.wl_weight + self.shingle_weight) <= 0.0:
            raise ValueError("wl_weight + shingle_weight must be > 0.0")
        if (
            not math.isfinite(self.semantic_tiebreak_band)
            or self.semantic_tiebreak_band < 0.0
        ):
            raise ValueError("semantic_tiebreak_band must be finite and >= 0.0")
        if self.max_archive_size is not None and (
            isinstance(self.max_archive_size, bool) or self.max_archive_size < 1
        ):
            raise ValueError("max_archive_size must be None or >= 1")


@dataclass(slots=True)
class _ArchiveEntry:
    candidate_id: str
    source: str
    wl_counts: Counter[int]
    wl_norm: float
    shingles: Counter[int]
    shingle_norm: float
    wl_signature: str
    ast_mode: bool


class ShinkaNoveltyFilter:
    """Fast AST + Weisfeiler-Lehman + token-shingle novelty rejection sampler."""

    def __init__(
        self,
        config: ShinkaNoveltyConfig | None = None,
        *,
        similarity_threshold: float | None = None,
        wl_iterations: int | None = None,
        shingle_size: int | None = None,
        wl_weight: float | None = None,
        shingle_weight: float | None = None,
        semantic_tiebreak_band: float | None = None,
        max_archive_size: int | None = None,
        semantic_callback: Callable[[str, str], float] | None = None,
        auto_archive: bool = True,
    ) -> None:
        base = config or ShinkaNoveltyConfig()
        self.config = ShinkaNoveltyConfig(
            similarity_threshold=(
                base.similarity_threshold
                if similarity_threshold is None
                else similarity_threshold
            ),
            wl_iterations=(
                base.wl_iterations if wl_iterations is None else wl_iterations
            ),
            shingle_size=base.shingle_size if shingle_size is None else shingle_size,
            wl_weight=base.wl_weight if wl_weight is None else wl_weight,
            shingle_weight=(
                base.shingle_weight if shingle_weight is None else shingle_weight
            ),
            semantic_tiebreak_band=(
                base.semantic_tiebreak_band
                if semantic_tiebreak_band is None
                else semantic_tiebreak_band
            ),
            max_archive_size=(
                base.max_archive_size if max_archive_size is None else max_archive_size
            ),
        )
        self._semantic_callback = semantic_callback
        self._auto_archive = auto_archive
        self._archive: list[_ArchiveEntry] = []
        self._by_id: dict[str, _ArchiveEntry] = {}
        self._by_signature: dict[str, _ArchiveEntry] = {}
        self._auto_seq = 0

        self._total_evaluated = 0
        self._accepted_count = 0
        self._rejected_count = 0
        self._fallback_count = 0
        self._semantic_calls = 0
        self._total_latency_ms = 0.0

    @property
    def total_evaluated(self) -> int:
        return self._total_evaluated

    @property
    def accepted_count(self) -> int:
        return self._accepted_count

    @property
    def rejected_count(self) -> int:
        return self._rejected_count

    @property
    def rejection_rate(self) -> float:
        if self._total_evaluated == 0:
            return 0.0
        return self._rejected_count / self._total_evaluated

    @property
    def archive_size(self) -> int:
        return len(self._archive)

    def _featurize(self, candidate_id: str, source: str) -> _ArchiveEntry:
        try:
            tree = ast.parse(source)
        except SyntaxError:
            tokens = _tokenize_fallback(source)
            shingles = _build_shingles(tokens, self.config.shingle_size)
            shingle_norm = _vector_norm(shingles)
            sig = _signature_from_counts(shingles, "fb:")
            return _ArchiveEntry(
                candidate_id=candidate_id,
                source=source,
                wl_counts=Counter(),
                wl_norm=0.0,
                shingles=shingles,
                shingle_norm=shingle_norm,
                wl_signature=sig,
                ast_mode=False,
            )

        _AlphaNormalizer().visit(tree)
        wl_counts, shingles, wl_signature = _extract_ast_features(
            tree,
            wl_iterations=self.config.wl_iterations,
            shingle_size=self.config.shingle_size,
        )
        return _ArchiveEntry(
            candidate_id=candidate_id,
            source=source,
            wl_counts=wl_counts,
            wl_norm=_vector_norm(wl_counts),
            shingles=shingles,
            shingle_norm=_vector_norm(shingles),
            wl_signature=wl_signature,
            ast_mode=True,
        )

    def _pair_similarity(self, query: _ArchiveEntry, ref: _ArchiveEntry) -> float:
        if query.ast_mode and ref.ast_mode:
            if query.wl_signature == ref.wl_signature:
                return 1.0
            wl_sim = _cosine_similarity(
                query.wl_counts, query.wl_norm, ref.wl_counts, ref.wl_norm
            )
            sh_sim = _cosine_similarity(
                query.shingles, query.shingle_norm, ref.shingles, ref.shingle_norm
            )
            total_w = self.config.wl_weight + self.config.shingle_weight
            return (
                self.config.wl_weight * wl_sim + self.config.shingle_weight * sh_sim
            ) / total_w
        return _cosine_similarity(
            query.shingles, query.shingle_norm, ref.shingles, ref.shingle_norm
        )

    def _append_entry(self, entry: _ArchiveEntry) -> None:
        if entry.candidate_id in self._by_id:
            old = self._by_id[entry.candidate_id]
            try:
                self._archive.remove(old)
            except ValueError:
                pass
            if self._by_signature.get(old.wl_signature) is old:
                self._by_signature.pop(old.wl_signature, None)
        self._archive.append(entry)
        self._by_id[entry.candidate_id] = entry
        if entry.wl_signature not in self._by_signature:
            self._by_signature[entry.wl_signature] = entry
        cap = self.config.max_archive_size
        if cap is not None:
            while len(self._archive) > cap:
                evicted = self._archive.pop(0)
                if self._by_id.get(evicted.candidate_id) is evicted:
                    self._by_id.pop(evicted.candidate_id, None)
                if self._by_signature.get(evicted.wl_signature) is evicted:
                    self._by_signature.pop(evicted.wl_signature, None)

    def register(self, candidate_id: str, source: str) -> str:
        """Archive a candidate directly and return its canonical WL signature."""
        entry = self._featurize(candidate_id, source)
        self._append_entry(entry)
        return entry.wl_signature

    def add(self, candidate_id: str, source: str) -> str:
        """Alias for ``register``."""
        return self.register(candidate_id, source)

    def evaluate(
        self,
        source: str,
        *,
        candidate_id: str | None = None,
        record: bool = True,
    ) -> NoveltyDecision:
        """Evaluate a candidate against archived programs before execution."""
        t0 = time.perf_counter()
        if candidate_id is None:
            while True:
                self._auto_seq += 1
                cid = f"cand-{self._auto_seq}"
                if cid not in self._by_id:
                    break
        else:
            cid = candidate_id

        entry = self._featurize(cid, source)
        best_sim = 0.0
        nearest: _ArchiveEntry | None = self._by_signature.get(entry.wl_signature)
        if nearest is not None:
            best_sim = 1.0
        else:
            for ref in self._archive:
                sim = self._pair_similarity(entry, ref)
                if sim > best_sim:
                    best_sim = sim
                    nearest = ref
                    if best_sim >= 1.0:
                        break

        threshold = self.config.similarity_threshold
        band = self.config.semantic_tiebreak_band
        used_semantic = False

        if (
            self._semantic_callback is not None
            and nearest is not None
            and abs(best_sim - threshold) <= band
        ):
            raw_sem = self._semantic_callback(source, nearest.source)
            sem_num = _finite_number(raw_sem)
            if sem_num is not None:
                best_sim = min(1.0, max(0.0, sem_num))
                used_semantic = True
                self._semantic_calls += 1

        accepted = best_sim < threshold
        if not entry.ast_mode:
            if accepted:
                reason = "fallback_shingle_accepted"
            else:
                reason = "fallback_shingle_duplicate"
        elif used_semantic:
            reason = (
                "semantic_tiebreak_accepted"
                if accepted
                else "semantic_tiebreak_duplicate"
            )
        elif nearest is None:
            reason = "novel_empty_archive"
        elif accepted:
            reason = "novel_structural_candidate"
        elif entry.wl_signature == nearest.wl_signature:
            reason = "duplicate_exact_canonical_ast"
        else:
            reason = "duplicate_near_structural_match"

        if self._auto_archive and accepted:
            self._append_entry(entry)

        latency_ms = (time.perf_counter() - t0) * 1000.0
        if record:
            self._total_evaluated += 1
            self._total_latency_ms += latency_ms
            if not entry.ast_mode:
                self._fallback_count += 1
            if accepted:
                self._accepted_count += 1
            else:
                self._rejected_count += 1

        return NoveltyDecision(
            accepted=accepted,
            similarity=best_sim,
            nearest_id=nearest.candidate_id if nearest is not None else None,
            wl_signature=entry.wl_signature,
            latency_ms=latency_ms,
            reason=reason,
        )

    def telemetry(self) -> dict[str, Any]:
        avg_ms = (
            self._total_latency_ms / self._total_evaluated
            if self._total_evaluated > 0
            else 0.0
        )
        return {
            "schema_version": NOVELTY_SCHEMA_VERSION,
            "archive_size": len(self._archive),
            "similarity_threshold": self.config.similarity_threshold,
            "total_evaluated": self._total_evaluated,
            "accepted_count": self._accepted_count,
            "rejected_count": self._rejected_count,
            "rejection_rate": self.rejection_rate,
            "fallback_count": self._fallback_count,
            "semantic_callback_calls": self._semantic_calls,
            "avg_latency_ms": avg_ms,
        }


def _is_traversable(obj: Any) -> bool:
    if isinstance(obj, Mapping):
        return True
    if isinstance(obj, _PRIMITIVE_TYPES):
        return False
    if isinstance(obj, type) or callable(obj):
        return False
    return True


def _get_container_value(src: Any, key: str) -> Any:
    if isinstance(src, Mapping):
        return src.get(key)
    return getattr(src, key, None)


def _collect_containers(raw_sources: list[Any]) -> tuple[list[Any], list[Any]]:
    all_containers: list[Any] = []
    delta_containers: list[Any] = []
    seen_all: set[int] = set()
    seen_delta: set[int] = set()
    queue: deque[tuple[Any, bool]] = deque()

    for src in raw_sources:
        if _is_traversable(src):
            queue.append((src, False))

    while queue:
        cur, is_delta = queue.popleft()
        obj_id = id(cur)
        if is_delta and obj_id not in seen_delta:
            seen_delta.add(obj_id)
            delta_containers.append(cur)
        if obj_id in seen_all:
            continue
        seen_all.add(obj_id)
        all_containers.append(cur)

        for nested_key in _NESTED_CONTAINER_KEYS:
            child = _get_container_value(cur, nested_key)
            if _is_traversable(child):
                queue.append((child, False))
        for delta_key in _DELTA_CONTAINER_KEYS:
            child = _get_container_value(cur, delta_key)
            if _is_traversable(child):
                queue.append((child, True))

    return all_containers, delta_containers


def _has_crash_signal(containers: list[Any]) -> bool:
    for src in containers:
        if _get_container_value(src, "crashed") is True:
            return True
        if any(
            isinstance(v, str) and v.strip()
            for v in (
                _get_container_value(src, k) for k in ("error_type", "crash_reason")
            )
        ):
            return True
        for k in ("crash_count", "crashes"):
            val = _finite_number(_get_container_value(src, k))
            if val is not None and val > 0.0:
                return True
        ec = _finite_number(_get_container_value(src, "exit_code"))
        if ec is not None and ec != 0.0:
            return True
    return False


def _extract_numeric_from_mapping(src: Any) -> float | None:
    for key in _NUMERIC_DELTA_KEYS:
        num = _finite_number(_get_container_value(src, key))
        if num is not None:
            return num
    before = _finite_number(_get_container_value(src, "before"))
    after = _finite_number(_get_container_value(src, "after"))
    if before is not None and after is not None:
        return after - before
    return None


def extract_e_value_delta(
    outcome: float | int | Mapping[str, Any] | Any = None,
    *,
    contract: Mapping[str, Any] | Any | None = None,
    effect: Mapping[str, Any] | Any | None = None,
) -> float:
    """Extract a finite reward / ``e_value_delta`` from numeric or contract outcomes.

    Supports:
    - Direct finite ``int`` / ``float`` (rejects ``bool``, ``NaN``, ``inf``).
    - ``DecisionContractV1`` / ``DecisionEffectV1`` dicts (including nested
      ``decision_contract`` / ``decision_effect`` and ``behavioral_delta`` dicts with
      ``e_value_delta``, ``e_value``, ``fitness_delta``, ``delta``, or numeric
      ``after - before``).
    - Objects exposing ``.e_value_delta``, ``.e_value``, ``.fitness_delta``, or
      ``.behavioral_delta`` attributes.

    Fail-closed crash handling: if any inspected container signals a crash
    (``crashed is True``, ``crash_count > 0``, ``crashes > 0``, non-zero
    ``exit_code``, or non-empty ``error_type`` / ``crash_reason``), the extracted
    reward is clamped to ``min(0.0, raw)`` (so crashes never earn positive credit,
    while explicit negative penalties are preserved).
    """
    if outcome is None and contract is None and effect is None:
        raise ValueError(
            "Unable to extract finite e_value_delta from outcome/contract/effect"
        )
    if isinstance(outcome, bool):
        raise ValueError("bool is not a valid e_value_delta")

    explicit_reward: float | None = None
    if isinstance(outcome, (int, float)):
        num = _finite_number(outcome)
        if num is None:
            raise ValueError(f"e_value_delta must be finite, got {outcome!r}")
        if contract is None and effect is None:
            return num
        explicit_reward = num

    raw_sources: list[Any] = []
    if explicit_reward is None and outcome is not None:
        raw_sources.append(outcome)
    if effect is not None:
        raw_sources.append(effect)
    if contract is not None:
        raw_sources.append(contract)

    all_containers, delta_containers = _collect_containers(raw_sources)
    crashed = _has_crash_signal(all_containers)

    if explicit_reward is not None:
        return min(0.0, explicit_reward) if crashed else explicit_reward

    extracted: float | None = None
    for src in delta_containers:
        val = _extract_numeric_from_mapping(src)
        if val is not None:
            extracted = val
            break

    if extracted is None:
        for src in all_containers:
            val = _extract_numeric_from_mapping(src)
            if val is not None:
                extracted = val
                break

    if extracted is None:
        if crashed:
            return 0.0
        raise ValueError(
            "Unable to extract finite e_value_delta from outcome/contract/effect"
        )

    if crashed:
        return min(0.0, extracted)
    return extracted


@dataclass(frozen=True)
class BanditConfig:
    """Configuration for ``UCB1OperatorBandit``."""

    operators: tuple[str, ...] = DEFAULT_MUTATION_OPERATORS
    discount_gamma: float = 0.9
    window_size: int = 50
    exploration_c: float = math.sqrt(2.0)

    def __post_init__(self) -> None:
        if not self.operators:
            raise ValueError("operators must be non-empty")
        if len(set(self.operators)) != len(self.operators):
            raise ValueError("operators must be unique")
        if any(not isinstance(op, str) or not op.strip() for op in self.operators):
            raise ValueError("every operator must be a non-empty string")
        if not math.isfinite(self.discount_gamma) or not (
            0.0 < self.discount_gamma <= 1.0
        ):
            raise ValueError("discount_gamma must be finite and in (0.0, 1.0]")
        if isinstance(self.window_size, bool) or self.window_size < 1:
            raise ValueError("window_size must be >= 1")
        if not math.isfinite(self.exploration_c) or self.exploration_c < 0.0:
            raise ValueError("exploration_c must be finite and >= 0.0")


class UCB1OperatorBandit:
    """Discounted Sliding-Window UCB1 bandit over mutation operators."""

    def __init__(
        self,
        operators: tuple[str, ...] | list[str] | None = None,
        *,
        config: BanditConfig | None = None,
        discount_gamma: float | None = None,
        window_size: int | None = None,
        exploration_c: float | None = None,
    ) -> None:
        base = config or BanditConfig()
        ops = tuple(operators) if operators is not None else base.operators
        self.config = BanditConfig(
            operators=ops,
            discount_gamma=(
                base.discount_gamma if discount_gamma is None else discount_gamma
            ),
            window_size=base.window_size if window_size is None else window_size,
            exploration_c=(
                base.exploration_c if exploration_c is None else exploration_c
            ),
        )
        self._operators: tuple[str, ...] = self.config.operators
        self._window: deque[tuple[str, float]] = deque(maxlen=self.config.window_size)
        self._cumulative_pulls: dict[str, int] = {op: 0 for op in self._operators}
        self._last_reward: dict[str, float | None] = {
            op: None for op in self._operators
        }
        self._last_pull_step: dict[str, int] = {op: -1 for op in self._operators}
        self._total_steps = 0

    @property
    def operators(self) -> tuple[str, ...]:
        return self._operators

    @property
    def total_steps(self) -> int:
        return self._total_steps

    def _window_stats(self) -> tuple[dict[str, float], dict[str, float], float]:
        """Compute per-arm discounted pulls, discounted means, and total effective pulls."""
        gamma = self.config.discount_gamma
        eff_pulls: dict[str, float] = {op: 0.0 for op in self._operators}
        weighted_sum: dict[str, float] = {op: 0.0 for op in self._operators}

        # Most recent observation has weight 1.0; older observations decay by gamma^age.
        weight = 1.0
        for op, reward in reversed(self._window):
            eff_pulls[op] += weight
            weighted_sum[op] += weight * reward
            weight *= gamma

        means: dict[str, float] = {}
        total_eff = 0.0
        for op in self._operators:
            n_i = eff_pulls[op]
            total_eff += n_i
            means[op] = (weighted_sum[op] / n_i) if n_i > 0.0 else 0.0
        return eff_pulls, means, total_eff

    def ucb_scores(self) -> dict[str, float]:
        """Return current discounted sliding-window UCB1 score for each operator."""
        eff_pulls, means, total_eff = self._window_stats()
        scores: dict[str, float] = {}
        c = self.config.exploration_c
        log_total = math.log(max(total_eff, 1.0))

        for op in self._operators:
            n_i = eff_pulls[op]
            if n_i == 0.0:
                scores[op] = float("inf")
            else:
                bonus = c * math.sqrt(log_total / n_i)
                scores[op] = means[op] + bonus
        return scores

    def select_operator(self) -> str:
        """Select the highest-scoring operator with starvation-free tie-breaking."""
        scores = self.ucb_scores()
        inf_ops = [
            (idx, op)
            for idx, op in enumerate(self._operators)
            if math.isinf(scores[op])
        ]
        if inf_ops:
            _, best_op = min(
                inf_ops,
                key=lambda item: (
                    self._cumulative_pulls[item[1]] > 0,
                    self._last_pull_step[item[1]],
                    self._cumulative_pulls[item[1]],
                    item[0],
                ),
            )
            return best_op

        best_op = self._operators[0]
        best_score = scores[best_op]
        for op in self._operators[1:]:
            score = scores[op]
            if score > best_score:
                best_score = score
                best_op = op
        return best_op

    def record_outcome(
        self,
        operator: str,
        e_value_delta: float | int | Mapping[str, Any] | Any = None,
        *,
        contract: Mapping[str, Any] | Any | None = None,
        effect: Mapping[str, Any] | Any | None = None,
    ) -> float:
        """Record an execution outcome for ``operator`` and return the realized delta."""
        if operator not in self._cumulative_pulls:
            raise ValueError(
                f"Unknown operator {operator!r}; expected one of {self._operators}"
            )
        reward = extract_e_value_delta(e_value_delta, contract=contract, effect=effect)
        if not math.isfinite(reward):
            raise ValueError(f"Realized reward must be finite, got {reward!r}")

        self._window.append((operator, reward))
        self._cumulative_pulls[operator] += 1
        self._last_reward[operator] = reward
        self._last_pull_step[operator] = self._total_steps
        self._total_steps += 1
        return reward

    def summary(self) -> dict[str, Any]:
        """Return a JSON-serializable telemetry snapshot of bandit state."""
        eff_pulls, means, total_eff = self._window_stats()
        scores = self.ucb_scores()
        arms: dict[str, dict[str, Any]] = {}
        for op in self._operators:
            score = scores[op]
            arms[op] = {
                "cumulative_pulls": self._cumulative_pulls[op],
                "discounted_pulls": eff_pulls[op],
                "discounted_mean_reward": means[op],
                "last_reward": self._last_reward[op],
                "ucb_score": "inf" if math.isinf(score) else score,
            }
        return {
            "schema_version": BANDIT_SCHEMA_VERSION,
            "operators": list(self._operators),
            "discount_gamma": self.config.discount_gamma,
            "window_size": self.config.window_size,
            "exploration_c": self.config.exploration_c,
            "total_steps": self._total_steps,
            "window_count": len(self._window),
            "total_discounted_pulls": total_eff,
            "arms": arms,
        }
