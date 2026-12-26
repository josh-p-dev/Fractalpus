"""Pure-stdlib CEGIS / SyGuS Invention Synthesizer and Hash-Pinned Capsules.

Provides:
1. Bounded Pure-Expression AST (zero eval/exec, depth & step bounded).
2. CEGIS / SyGuS Synthesizer with H-4 compositional recombination.
3. Hash-Pinned Executable Capsules & Repo-Isolated CapsuleArchive.
"""

from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import time
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence

MAX_AST_DEPTH = 10
MAX_EVAL_STEPS = 512
CAPSULE_SCHEMA_VERSION = "1.0.0"

_BINARY_ARITH_OPS = frozenset({"ADD", "SUB", "MUL", "MOD"})
_BINARY_CMP_OPS = frozenset({"EQ", "NE", "LT", "LE", "GT", "GE"})
_BINARY_BOOL_OPS = frozenset({"AND", "OR"})
_UNARY_OPS = frozenset({"NOT"})
_TERNARY_OPS = frozenset({"IF"})
_LEAF_OPS = frozenset({"CONST", "VAR"})
_ALL_OPS = (
    _LEAF_OPS
    | _BINARY_ARITH_OPS
    | _BINARY_CMP_OPS
    | _BINARY_BOOL_OPS
    | _UNARY_OPS
    | _TERNARY_OPS
)

_SAFE_SLUG_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,127}$")


class CapsuleTamperError(ValueError):
    """Raised when a capsule fails SHA-256 integrity or AST validation."""


class RepoAirgapError(ValueError):
    """Raised when a capsule or archive violates repository isolation."""


@dataclass(frozen=True)
class ASTNode:
    """Bounded pure-expression AST node."""

    op: str
    args: tuple[Any, ...] = ()

    def __post_init__(self) -> None:
        if self.op not in _ALL_OPS:
            raise ValueError(f"Unsupported AST op: {self.op!r}")
        if not isinstance(self.args, tuple):
            object.__setattr__(self, "args", tuple(self.args))


def _validate_ast_node(node: ASTNode, depth: int = 1) -> None:
    if depth > MAX_AST_DEPTH:
        raise ValueError(f"AST depth {depth} exceeds MAX_AST_DEPTH ({MAX_AST_DEPTH})")
    if not isinstance(node, ASTNode):
        raise ValueError(f"Expected ASTNode, got {type(node).__name__}")
    op = node.op
    args = node.args
    if op == "CONST":
        if len(args) != 1 or not isinstance(args[0], (int, bool)):
            raise ValueError(f"CONST requires 1 int/bool arg, got {args!r}")
        return
    if op == "VAR":
        if len(args) != 1 or not isinstance(args[0], str) or not args[0]:
            raise ValueError(f"VAR requires 1 non-empty str arg, got {args!r}")
        return
    if op in _UNARY_OPS:
        if len(args) != 1:
            raise ValueError(f"{op} requires 1 arg, got {len(args)}")
        _validate_ast_node(args[0], depth + 1)
        return
    if op in (_BINARY_ARITH_OPS | _BINARY_CMP_OPS | _BINARY_BOOL_OPS):
        if len(args) != 2:
            raise ValueError(f"{op} requires 2 args, got {len(args)}")
        _validate_ast_node(args[0], depth + 1)
        _validate_ast_node(args[1], depth + 1)
        return
    if op in _TERNARY_OPS:
        if len(args) != 3:
            raise ValueError(f"{op} requires 3 args, got {len(args)}")
        _validate_ast_node(args[0], depth + 1)
        _validate_ast_node(args[1], depth + 1)
        _validate_ast_node(args[2], depth + 1)
        return
    raise ValueError(f"Unsupported AST op: {op!r}")


def ast_to_dict(node: ASTNode) -> dict[str, Any]:
    """Serialize an ASTNode to a JSON-safe dict."""
    _validate_ast_node(node)
    if node.op in _LEAF_OPS:
        return {"op": node.op, "args": [node.args[0]]}
    return {"op": node.op, "args": [ast_to_dict(arg) for arg in node.args]}


def ast_from_dict(data: Mapping[str, Any], *, _depth: int = 1) -> ASTNode:
    """Deserialize and validate an ASTNode from a dict."""
    if _depth > MAX_AST_DEPTH:
        raise ValueError(f"AST depth {_depth} exceeds MAX_AST_DEPTH ({MAX_AST_DEPTH})")
    if not isinstance(data, Mapping):
        raise ValueError("AST dict must be a mapping")
    op = data.get("op")
    raw_args = data.get("args")
    if not isinstance(op, str) or op not in _ALL_OPS:
        raise ValueError(f"Unknown or unsafe AST op: {op!r}")
    if not isinstance(raw_args, (list, tuple)):
        raise ValueError(f"AST args must be a list/tuple for op {op!r}")

    if op == "CONST":
        if len(raw_args) != 1 or not isinstance(raw_args[0], (int, bool)):
            raise ValueError(f"CONST requires 1 int/bool arg, got {raw_args!r}")
        return ASTNode("CONST", (raw_args[0],))
    if op == "VAR":
        if len(raw_args) != 1 or not isinstance(raw_args[0], str) or not raw_args[0]:
            raise ValueError(f"VAR requires 1 non-empty str arg, got {raw_args!r}")
        return ASTNode("VAR", (raw_args[0],))

    expected_arity = 1 if op in _UNARY_OPS else (3 if op in _TERNARY_OPS else 2)
    if len(raw_args) != expected_arity:
        raise ValueError(f"{op} requires {expected_arity} args, got {len(raw_args)}")

    parsed_args = tuple(ast_from_dict(a, _depth=_depth + 1) for a in raw_args)
    return ASTNode(op, parsed_args)


def eval_ast(
    node: ASTNode,
    env: Mapping[str, Any],
    *,
    max_steps: int = MAX_EVAL_STEPS,
) -> Any:
    """Evaluate a bounded pure-expression AST without eval/exec."""
    if max_steps <= 0:
        raise ValueError("max_steps must be positive")
    steps = 0

    def _eval(n: ASTNode, depth: int) -> Any:
        nonlocal steps
        if depth > MAX_AST_DEPTH:
            raise ValueError(f"AST depth {depth} exceeds MAX_AST_DEPTH ({MAX_AST_DEPTH})")
        steps += 1
        if steps > max_steps:
            raise RuntimeError(f"AST evaluation exceeded max_steps ({max_steps})")

        op = n.op
        args = n.args
        if op == "CONST":
            return args[0]
        if op == "VAR":
            name = args[0]
            if name not in env:
                raise KeyError(f"Missing variable in env: {name!r}")
            return env[name]
        if op == "NOT":
            return not bool(_eval(args[0], depth + 1))
        if op == "AND":
            left = bool(_eval(args[0], depth + 1))
            if not left:
                return False
            return bool(_eval(args[1], depth + 1))
        if op == "OR":
            left = bool(_eval(args[0], depth + 1))
            if left:
                return True
            return bool(_eval(args[1], depth + 1))
        if op == "IF":
            cond = bool(_eval(args[0], depth + 1))
            branch = args[1] if cond else args[2]
            return _eval(branch, depth + 1)

        lv = _eval(args[0], depth + 1)
        rv = _eval(args[1], depth + 1)
        if op == "ADD":
            return lv + rv
        if op == "SUB":
            return lv - rv
        if op == "MUL":
            return lv * rv
        if op == "MOD":
            if rv == 0:
                raise ZeroDivisionError("Modulo by zero in AST evaluation")
            return lv % rv
        if op == "EQ":
            return lv == rv
        if op == "NE":
            return lv != rv
        if op == "LT":
            return lv < rv
        if op == "LE":
            return lv <= rv
        if op == "GT":
            return lv > rv
        if op == "GE":
            return lv >= rv
        raise ValueError(f"Unsupported AST op: {op!r}")

    return _eval(node, 1)


@dataclass(frozen=True)
class TraceExample:
    """Input-output trace example for CEGIS synthesis."""

    inputs: dict[str, Any]
    output: Any


@dataclass(frozen=True)
class SynthesisResult:
    """Result of CEGIS synthesis."""

    program: ASTNode
    verified: bool
    iterations: int
    counterexamples_checked: int
    composed_from: tuple[str, ...] = ()


@dataclass(frozen=True)
class InventionCapsule:
    """Hash-pinned, repo-isolated executable invention capsule."""

    capsule_id: str
    name: str
    repo_id: str
    schema_version: str
    input_vars: tuple[str, ...]
    ast_dict: dict[str, Any]
    domain_tags: tuple[str, ...]
    parent_capsule_ids: tuple[str, ...]
    sha256: str
    created_utc: str
    verification_summary: dict[str, Any]


def _canonical_capsule_payload(
    *,
    capsule_id: str,
    name: str,
    repo_id: str,
    schema_version: str,
    input_vars: Sequence[str],
    ast_dict: Mapping[str, Any],
    domain_tags: Sequence[str],
    parent_capsule_ids: Sequence[str],
    created_utc: str,
    verification_summary: Mapping[str, Any],
) -> dict[str, Any]:
    return {
        "capsule_id": capsule_id,
        "name": name,
        "repo_id": repo_id,
        "schema_version": schema_version,
        "input_vars": list(input_vars),
        "ast_dict": ast_dict,
        "domain_tags": list(domain_tags),
        "parent_capsule_ids": list(parent_capsule_ids),
        "created_utc": created_utc,
        "verification_summary": dict(verification_summary),
    }


def _compute_capsule_sha256(payload: Mapping[str, Any]) -> str:
    canonical = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    return hashlib.sha256(canonical.encode("utf-8")).hexdigest()


def build_capsule(
    name: str,
    program: ASTNode,
    input_vars: Sequence[str],
    *,
    repo_id: str,
    domain_tags: Sequence[str] = (),
    parent_capsule_ids: Sequence[str] = (),
    verification_summary: Mapping[str, Any] | None = None,
) -> InventionCapsule:
    """Build a hash-pinned InventionCapsule from a verified ASTNode."""
    _safe_repo_slug(repo_id)
    ast_dict = ast_to_dict(program)
    capsule_id = f"cap_{uuid.uuid4().hex[:16]}"
    created_utc = datetime.now(timezone.utc).isoformat()
    summary = dict(verification_summary) if verification_summary is not None else {}
    payload = _canonical_capsule_payload(
        capsule_id=capsule_id,
        name=name,
        repo_id=repo_id,
        schema_version=CAPSULE_SCHEMA_VERSION,
        input_vars=tuple(input_vars),
        ast_dict=ast_dict,
        domain_tags=tuple(domain_tags),
        parent_capsule_ids=tuple(parent_capsule_ids),
        created_utc=created_utc,
        verification_summary=summary,
    )
    sha256 = _compute_capsule_sha256(payload)
    return InventionCapsule(
        capsule_id=capsule_id,
        name=name,
        repo_id=repo_id,
        schema_version=CAPSULE_SCHEMA_VERSION,
        input_vars=tuple(input_vars),
        ast_dict=ast_dict,
        domain_tags=tuple(domain_tags),
        parent_capsule_ids=tuple(parent_capsule_ids),
        sha256=sha256,
        created_utc=created_utc,
        verification_summary=summary,
    )


def verify_capsule_integrity(capsule: InventionCapsule) -> bool:
    """Verify capsule SHA-256 and AST validity; raise CapsuleTamperError on failure."""
    try:
        ast_from_dict(capsule.ast_dict)
    except Exception as exc:
        raise CapsuleTamperError(f"Invalid capsule AST: {exc}") from exc

    payload = _canonical_capsule_payload(
        capsule_id=capsule.capsule_id,
        name=capsule.name,
        repo_id=capsule.repo_id,
        schema_version=capsule.schema_version,
        input_vars=capsule.input_vars,
        ast_dict=capsule.ast_dict,
        domain_tags=capsule.domain_tags,
        parent_capsule_ids=capsule.parent_capsule_ids,
        created_utc=capsule.created_utc,
        verification_summary=capsule.verification_summary,
    )
    expected_sha = _compute_capsule_sha256(payload)
    if capsule.sha256 != expected_sha:
        raise CapsuleTamperError(
            f"Capsule {capsule.capsule_id} SHA-256 mismatch: "
            f"expected {expected_sha}, got {capsule.sha256}"
        )
    return True


def execute_capsule(
    capsule: InventionCapsule,
    env: Mapping[str, Any],
    *,
    expected_repo_id: str | None = None,
) -> Any:
    """Execute a capsule after checking repo airgap and SHA-256 integrity."""
    if expected_repo_id is not None and capsule.repo_id != expected_repo_id:
        raise RepoAirgapError(
            f"Repo airgap violation: expected {expected_repo_id!r}, "
            f"got {capsule.repo_id!r}"
        )
    verify_capsule_integrity(capsule)
    node = ast_from_dict(capsule.ast_dict)
    return eval_ast(node, env)


def _safe_repo_slug(repo_id: str) -> str:
    if not isinstance(repo_id, str) or not _SAFE_SLUG_RE.match(repo_id):
        raise RepoAirgapError(f"Invalid or unsafe repo_id: {repo_id!r}")
    if ".." in repo_id:
        raise RepoAirgapError(f"Path traversal in repo_id: {repo_id!r}")
    return repo_id


def _atomic_replace_with_retry(
    src: str | Path,
    dst: str | Path,
    *,
    attempts: int = 5,
    delay_s: float = 0.02,
) -> None:
    """Replace dst with src, retrying transient Windows PermissionError."""
    for attempt in range(attempts):
        try:
            os.replace(src, dst)
            return
        except PermissionError:
            if attempt + 1 >= attempts:
                raise
            time.sleep(delay_s * (attempt + 1))


class CapsuleArchive:
    """Repo-isolated disk archive for hash-pinned InventionCapsules."""

    def __init__(self, store_dir: Path | str, repo_id: str) -> None:
        self.store_dir = Path(store_dir)
        self.repo_id = _safe_repo_slug(repo_id)
        self.repo_dir = self.store_dir / self.repo_id

    def save_capsule(self, capsule: InventionCapsule) -> Path:
        if capsule.repo_id != self.repo_id:
            raise RepoAirgapError(
                f"Cannot save capsule for repo {capsule.repo_id!r} "
                f"into archive for {self.repo_id!r}"
            )
        verify_capsule_integrity(capsule)
        self.repo_dir.mkdir(parents=True, exist_ok=True)
        target_path = self.repo_dir / f"{capsule.capsule_id}.json"
        data = _canonical_capsule_payload(
            capsule_id=capsule.capsule_id,
            name=capsule.name,
            repo_id=capsule.repo_id,
            schema_version=capsule.schema_version,
            input_vars=capsule.input_vars,
            ast_dict=capsule.ast_dict,
            domain_tags=capsule.domain_tags,
            parent_capsule_ids=capsule.parent_capsule_ids,
            created_utc=capsule.created_utc,
            verification_summary=capsule.verification_summary,
        )
        data["sha256"] = capsule.sha256
        fd, tmp_name = tempfile.mkstemp(
            prefix=f".{capsule.capsule_id}_", suffix=".tmp", dir=str(self.repo_dir)
        )
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(data, fh, indent=2, sort_keys=True)
                fh.write("\n")
            _atomic_replace_with_retry(tmp_name, target_path)
        except Exception:
            if os.path.exists(tmp_name):
                os.unlink(tmp_name)
            raise
        return target_path

    def load_capsule(self, capsule_id: str) -> InventionCapsule:
        _safe_repo_slug(capsule_id)
        path = self.repo_dir / f"{capsule_id}.json"
        if not path.is_file():
            raise FileNotFoundError(f"Capsule not found: {capsule_id}")
        raw = json.loads(path.read_text(encoding="utf-8"))
        capsule = InventionCapsule(
            capsule_id=raw["capsule_id"],
            name=raw["name"],
            repo_id=raw["repo_id"],
            schema_version=raw["schema_version"],
            input_vars=tuple(raw["input_vars"]),
            ast_dict=raw["ast_dict"],
            domain_tags=tuple(raw.get("domain_tags", ())),
            parent_capsule_ids=tuple(raw.get("parent_capsule_ids", ())),
            sha256=raw["sha256"],
            created_utc=raw["created_utc"],
            verification_summary=dict(raw.get("verification_summary", {})),
        )
        if capsule.repo_id != self.repo_id:
            raise RepoAirgapError(
                f"Capsule {capsule_id} belongs to repo {capsule.repo_id!r}, "
                f"not {self.repo_id!r}"
            )
        verify_capsule_integrity(capsule)
        return capsule

    def list_capsules(self) -> list[InventionCapsule]:
        if not self.repo_dir.is_dir():
            return []
        capsules: list[InventionCapsule] = []
        for path in sorted(self.repo_dir.glob("*.json")):
            capsules.append(self.load_capsule(path.stem))
        return capsules


def compose_primitives(
    cap_a: InventionCapsule,
    cap_b: InventionCapsule,
    op: str = "AND",
) -> ASTNode:
    """Compose two verified InventionCapsules into a combined ASTNode."""
    if op not in ("AND", "OR"):
        raise ValueError(f"Unsupported composition op: {op!r}")
    verify_capsule_integrity(cap_a)
    verify_capsule_integrity(cap_b)
    node_a = ast_from_dict(cap_a.ast_dict)
    node_b = ast_from_dict(cap_b.ast_dict)
    return ASTNode(op, (node_a, node_b))


def _ast_depth(node: ASTNode) -> int:
    """Return AST depth where leaf nodes (CONST/VAR) have depth 0."""
    child_depths = [_ast_depth(a) for a in node.args if isinstance(a, ASTNode)]
    if not child_depths:
        return 0
    return 1 + max(child_depths)


class CEGISSynthesizer:
    """Counterexample-Guided Inductive Synthesis (CEGIS) engine."""

    def __init__(self, max_depth: int = 5, max_iterations: int = 64) -> None:
        self.max_depth = min(max_depth, MAX_AST_DEPTH)
        self.max_iterations = max_iterations

    def _matches_all(self, node: ASTNode, examples: Sequence[TraceExample]) -> bool:
        for ex in examples:
            try:
                out = eval_ast(node, ex.inputs)
            except (ZeroDivisionError, ValueError, KeyError, RuntimeError):
                return False
            if out != ex.output or type(out) is not type(ex.output):
                if not (
                    isinstance(out, bool)
                    and isinstance(ex.output, bool)
                    and out == ex.output
                ):
                    if isinstance(out, bool) != isinstance(ex.output, bool):
                        return False
                    if out != ex.output:
                        return False
        return True

    def _generate_candidates(
        self,
        examples: Sequence[TraceExample],
        input_vars: Sequence[str],
        mod_choices: Sequence[int],
        threshold_candidates: Sequence[int] | None,
        prior_capsules: Sequence[InventionCapsule],
    ) -> list[tuple[ASTNode, tuple[str, ...]]]:
        candidates: list[tuple[ASTNode, tuple[str, ...]]] = []

        # 1. H-4 Compositional recombination from prior_capsules
        for cap in prior_capsules:
            try:
                verify_capsule_integrity(cap)
                candidates.append((ast_from_dict(cap.ast_dict), (cap.capsule_id,)))
            except (CapsuleTamperError, ValueError):
                continue

        for i, cap_a in enumerate(prior_capsules):
            for cap_b in prior_capsules[i + 1 :]:
                for op in ("AND", "OR"):
                    try:
                        node = compose_primitives(cap_a, cap_b, op=op)
                        candidates.append((node, (cap_a.capsule_id, cap_b.capsule_id)))
                    except (CapsuleTamperError, ValueError):
                        continue

        # 2. Phase threshold candidates
        thresh_vals: list[int] = []
        if threshold_candidates is not None:
            thresh_vals = list(dict.fromkeys(threshold_candidates))
        else:
            seen: set[int] = {0, 1}
            for ex in examples:
                for v in input_vars:
                    val = ex.inputs.get(v)
                    if isinstance(val, int) and not isinstance(val, bool):
                        seen.update((val - 1, val, val + 1))
            thresh_vals = sorted(seen)

        # 2b. H-4 Capsule Motif Recombination (bypasses from-scratch max_depth)
        mod_motifs: list[tuple[InventionCapsule, ASTNode]] = []
        thresh_motifs: list[tuple[InventionCapsule, ASTNode]] = []
        for cap in prior_capsules:
            try:
                verify_capsule_integrity(cap)
                cap_ast = ast_from_dict(cap.ast_dict)
            except (CapsuleTamperError, ValueError):
                continue
            if (
                cap_ast.op == "EQ"
                and len(cap_ast.args) == 2
                and isinstance(cap_ast.args[0], ASTNode)
                and cap_ast.args[0].op == "MOD"
            ):
                mod_motifs.append((cap, cap_ast))
            elif cap_ast.op in ("GE", "LE", "GT", "LT"):
                thresh_motifs.append((cap, cap_ast))

        if mod_motifs and thresh_motifs:
            for cap_m, m_ast in mod_motifs:
                m_inner = m_ast.args[0]
                m_variants: list[ASTNode] = [m_ast]
                if (
                    isinstance(m_inner, ASTNode)
                    and len(m_inner.args) == 2
                    and isinstance(m_inner.args[1], ASTNode)
                    and m_inner.args[1].op == "CONST"
                    and isinstance(m_ast.args[1], ASTNode)
                    and m_ast.args[1].op == "CONST"
                ):
                    for v in input_vars:
                        for m_val in mod_choices:
                            if m_val == 0:
                                continue
                            m_node = ASTNode("CONST", (m_val,))
                            mod_expr = ASTNode("MOD", (ASTNode("VAR", (v,)), m_node))
                            for r_val in range(abs(m_val)):
                                m_variants.append(
                                    ASTNode("EQ", (mod_expr, ASTNode("CONST", (r_val,))))
                                )
                for cap_t, t_ast in thresh_motifs:
                    t_op = t_ast.op
                    for v in input_vars:
                        var_node = ASTNode("VAR", (v,))
                        for t_val in thresh_vals:
                            t_param = ASTNode(t_op, (var_node, ASTNode("CONST", (t_val,))))
                            for m_param in m_variants:
                                candidates.append(
                                    (
                                        ASTNode("AND", (m_param, t_param)),
                                        (cap_m.capsule_id, cap_t.capsule_id),
                                    )
                                )

        def _add_scratch(node: ASTNode) -> None:
            if _ast_depth(node) <= self.max_depth:
                candidates.append((node, ()))

        thresh_nodes: list[ASTNode] = []
        for v in input_vars:
            var_node = ASTNode("VAR", (v,))
            for t in thresh_vals:
                c_node = ASTNode("CONST", (t,))
                for cmp_op in ("GE", "LE", "GT", "LT", "EQ"):
                    node = ASTNode(cmp_op, (var_node, c_node))
                    thresh_nodes.append(node)
                    _add_scratch(node)

        # 3. Modular residue candidates
        mod_nodes: list[ASTNode] = []
        for m in mod_choices:
            if m == 0:
                continue
            m_node = ASTNode("CONST", (m,))
            for v in input_vars:
                mod_expr = ASTNode("MOD", (ASTNode("VAR", (v,)), m_node))
                for r in range(abs(m)):
                    eq_node = ASTNode("EQ", (mod_expr, ASTNode("CONST", (r,))))
                    mod_nodes.append(eq_node)
                    _add_scratch(eq_node)
            for i, v1 in enumerate(input_vars):
                for v2 in input_vars[i + 1 :]:
                    for arith_op in ("ADD", "SUB"):
                        sum_expr = ASTNode(
                            arith_op, (ASTNode("VAR", (v1,)), ASTNode("VAR", (v2,)))
                        )
                        mod_expr = ASTNode("MOD", (sum_expr, m_node))
                        for r in range(abs(m)):
                            eq_node = ASTNode("EQ", (mod_expr, ASTNode("CONST", (r,))))
                            mod_nodes.append(eq_node)
                            _add_scratch(eq_node)

        # 4. Constants
        _add_scratch(ASTNode("CONST", (True,)))
        _add_scratch(ASTNode("CONST", (False,)))

        # 5. Pairwise combinations of mod_nodes and thresh_nodes
        for m_node in mod_nodes[:64]:
            for t_node in thresh_nodes:
                _add_scratch(ASTNode("AND", (m_node, t_node)))
                _add_scratch(ASTNode("OR", (m_node, t_node)))

        return candidates

    def synthesize(
        self,
        examples: Sequence[TraceExample],
        input_vars: Sequence[str],
        *,
        mod_choices: Sequence[int] = (5, 7, 11),
        threshold_candidates: Sequence[int] | None = None,
        prior_capsules: Sequence[InventionCapsule] = (),
        verifier_fn: Callable[[ASTNode], TraceExample | None] | None = None,
    ) -> SynthesisResult:
        """Synthesize an ASTNode satisfying all examples and verifier_fn."""
        pool = list(examples)
        candidates = self._generate_candidates(
            pool, input_vars, mod_choices, threshold_candidates, prior_capsules
        )
        iterations = 0
        counterexamples_checked = 0

        for cand, composed_from in candidates:
            if iterations >= self.max_iterations:
                break
            if not self._matches_all(cand, pool):
                continue
            iterations += 1
            if verifier_fn is None:
                return SynthesisResult(
                    program=cand,
                    verified=True,
                    iterations=iterations,
                    counterexamples_checked=counterexamples_checked,
                    composed_from=composed_from,
                )
            ce = verifier_fn(cand)
            if ce is None:
                return SynthesisResult(
                    program=cand,
                    verified=True,
                    iterations=iterations,
                    counterexamples_checked=counterexamples_checked,
                    composed_from=composed_from,
                )
            counterexamples_checked += 1
            pool.append(ce)

        return SynthesisResult(
            program=ASTNode("CONST", (False,)),
            verified=False,
            iterations=iterations,
            counterexamples_checked=counterexamples_checked,
            composed_from=(),
        )


_TIER2_SMARTSCRIPT_PREFIX = "fractalpus/smartscripts/"


def _validate_tier2_target_path(target_path: str) -> str:
    """Validate target_path is a safe relative path under fractalpus/smartscripts/."""
    if not isinstance(target_path, str) or not target_path.strip():
        raise ValueError("target_path must be a non-empty string")
    if "\\" in target_path or ":" in target_path or target_path.startswith("/"):
        raise ValueError(f"Unsafe or absolute target_path: {target_path!r}")
    if Path(target_path).is_absolute():
        raise ValueError(f"Absolute target_path is forbidden: {target_path!r}")
    parts = target_path.split("/")
    if any(part in ("", ".", "..") for part in parts):
        raise ValueError(f"Path traversal or empty segment in target_path: {target_path!r}")
    if not target_path.startswith(_TIER2_SMARTSCRIPT_PREFIX) or len(parts) < 3:
        raise ValueError(
            f"target_path must reside under {_TIER2_SMARTSCRIPT_PREFIX!r}: {target_path!r}"
        )
    return target_path


def capsule_to_tier2_candidate_payload(
    capsule: InventionCapsule,
    *,
    target_path: str = "fractalpus/smartscripts/synthesized_gate.json",
) -> dict[str, Any]:
    """Convert a verified InventionCapsule into a Tier-2 smartscript candidate payload."""
    verify_capsule_integrity(capsule)
    safe_target = _validate_tier2_target_path(target_path)
    canonical_doc = {
        "ast_dict": capsule.ast_dict,
        "capsule_id": capsule.capsule_id,
        "domain_tags": list(capsule.domain_tags),
        "input_vars": list(capsule.input_vars),
        "sha256": capsule.sha256,
    }
    candidate_text = json.dumps(canonical_doc, sort_keys=True, separators=(",", ":"))
    return {
        "artifact_kind": "smartscript_param",
        "target_path": safe_target,
        "candidate_text": candidate_text,
        "capsule_id": capsule.capsule_id,
        "capsule_sha256": capsule.sha256,
        "verified": True,
        "ast_dict": capsule.ast_dict,
    }


def synthesize_tier2_smartscript_candidate(
    examples: Sequence[TraceExample],
    input_vars: Sequence[str],
    *,
    name: str,
    repo_id: str,
    target_path: str = "fractalpus/smartscripts/synthesized_gate.json",
    domain_tags: Sequence[str] = ("sleep_consolidation",),
    archive_dir: Path | str | None = None,
    synthesizer: CEGISSynthesizer | None = None,
) -> dict[str, Any]:
    """Synthesize a verified capsule and package it as a Tier-2 smartscript candidate."""
    engine = synthesizer if synthesizer is not None else CEGISSynthesizer()
    result = engine.synthesize(examples, input_vars)
    if not result.verified:
        return {
            "verified": False,
            "iterations": result.iterations,
            "candidate": None,
            "capsule_id": None,
        }
    capsule = build_capsule(
        name,
        result.program,
        input_vars,
        repo_id=repo_id,
        domain_tags=domain_tags,
        parent_capsule_ids=result.composed_from,
        verification_summary={
            "verified": True,
            "iterations": result.iterations,
            "counterexamples_checked": result.counterexamples_checked,
        },
    )
    if archive_dir is not None:
        CapsuleArchive(archive_dir, repo_id).save_capsule(capsule)
    return {
        "verified": True,
        "iterations": result.iterations,
        "capsule_id": capsule.capsule_id,
        "capsule_sha256": capsule.sha256,
        "candidate": capsule_to_tier2_candidate_payload(
            capsule, target_path=target_path
        ),
    }


_NETWORK_SUBSTRINGS = (
    "http://",
    "https://",
    "gh ",
    "git push",
    "git fetch",
    "git pull",
    "pip install",
)
_NETWORK_REGEX = re.compile(r"\b(?:curl|wget|https?)\b", re.IGNORECASE)

_DESTRUCTIVE_SUBSTRINGS = (
    "rm -rf",
    "rm -fr",
    "--force",
    " -f ",
    "drop ",
    "reset --hard",
)
_DESTRUCTIVE_REGEX = re.compile(r"(?:\btruncate\b|\bdelete\b|\s-f$)", re.IGNORECASE)

_AUTH_SUBSTRINGS = (
    "login",
    "token",
    "auth",
    "--password",
    "apikey",
    "secret",
)


def _infer_safety_flags(
    command_template: str,
    steps: Sequence[Mapping[str, Any]],
) -> dict[str, bool]:
    """Honestly derive safety flags from command_template and step payloads."""
    parts: list[str] = [command_template or ""]
    for step in steps:
        if isinstance(step, Mapping):
            parts.append(json.dumps(step, sort_keys=True, default=str))
        else:
            parts.append(str(step))
    blob = " ".join(parts).lower()

    touches_network = any(sub in blob for sub in _NETWORK_SUBSTRINGS) or bool(
        _NETWORK_REGEX.search(blob)
    )
    destructive = any(sub in blob for sub in _DESTRUCTIVE_SUBSTRINGS) or bool(
        _DESTRUCTIVE_REGEX.search(blob)
    )
    requires_auth = any(sub in blob for sub in _AUTH_SUBSTRINGS)

    return {
        "touches_network": touches_network,
        "destructive": destructive,
        "requires_auth": requires_auth,
    }


def _emit_organ_ledger_event(
    repo_root: Path,
    *,
    capability_id: str,
    stage: str,
    execution_id: str,
    detail: Mapping[str, Any],
) -> None:
    """Emit an organ lifecycle event via octopus_brain.ledger or pure-stdlib JSONL fallback."""
    try:
        from fractalpus.octopus_brain.ledger import emit_organ_event  # type: ignore[import-not-found]

        emit_organ_event(
            repo_root,
            capability_id=capability_id,
            stage=stage,
            execution_id=execution_id,
            detail=dict(detail),
        )
        return
    except (ImportError, TypeError):
        pass

    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    try:
        ledger_path.parent.mkdir(parents=True, exist_ok=True)
        record = {
            "schema_version": "1.0",
            "event_id": f"evt_{uuid.uuid4().hex[:16]}",
            "execution_id": execution_id,
            "capability_id": capability_id,
            "kind": "organ",
            "stage": stage,
            "state": stage,
            "provenance": "live",
            "detail": dict(detail),
            "timestamp": datetime.now(timezone.utc).isoformat(),
        }
        line = json.dumps(record, sort_keys=True) + "\n"
        with ledger_path.open("a", encoding="utf-8") as fh:
            fh.write(line)
            fh.flush()
    except OSError:
        pass


def _load_compressed_primitives(repo_root: Path) -> list[Mapping[str, Any]]:
    """Load compressed primitives from .ops/octopus_tools/compressed_primitives.json."""
    prim_path = repo_root / ".ops" / "octopus_tools" / "compressed_primitives.json"
    if not prim_path.is_file():
        return []
    try:
        raw = json.loads(prim_path.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError):
        return []
    if isinstance(raw, list):
        items = raw
    elif isinstance(raw, Mapping) and isinstance(raw.get("primitives"), list):
        items = raw["primitives"]
    else:
        return []
    return [item for item in items if isinstance(item, Mapping)]


def _slugify_candidate(value: str) -> str:
    slug = re.sub(r"[^a-z0-9]+", "_", value.lower()).strip("_")
    return (slug[:40] or "candidate")


def _extract_str_paths(raw: Any) -> list[str]:
    if isinstance(raw, str) and raw.strip():
        return [raw.strip()]
    if isinstance(raw, Sequence) and not isinstance(raw, (str, bytes)):
        return [str(item).strip() for item in raw if str(item).strip()]
    return []


def _build_invention_candidate(
    *,
    name: str,
    description: str,
    command_template: str,
    steps: list[dict[str, Any]],
    target_paths: list[str],
    source_primitive_id: str,
    kind: str,
    estimated_ms_saved: float,
    estimated_tokens_saved: int,
) -> dict[str, Any]:
    flags = _infer_safety_flags(command_template, steps)
    digest = hashlib.sha256(
        f"{source_primitive_id}|{command_template}".encode("utf-8")
    ).hexdigest()[:8]
    candidate_id = f"inv_{_slugify_candidate(source_primitive_id)}_{digest}"
    normalized_kind = kind if kind in ("smartscript", "local_tool") else (
        "smartscript" if len(steps) > 1 else "local_tool"
    )
    return {
        "candidate_id": candidate_id,
        "name": name,
        "description": description,
        "kind": normalized_kind,
        "steps": steps,
        "command_template": command_template,
        "target_paths": target_paths,
        "touches_network": flags["touches_network"],
        "destructive": flags["destructive"],
        "requires_auth": flags["requires_auth"],
        "estimated_ms_saved": round(float(estimated_ms_saved), 2),
        "estimated_tokens_saved": int(estimated_tokens_saved),
        "source_primitive_id": source_primitive_id,
    }


def _candidate_from_primitive(
    prim: Mapping[str, Any],
    idx: int,
) -> dict[str, Any]:
    raw_id = prim.get("primitive_id") or prim.get("id") or prim.get("name") or f"prim_{idx}"
    source_primitive_id = str(raw_id)
    name = str(prim.get("name") or prim.get("title") or source_primitive_id)
    description = str(
        prim.get("description")
        or prim.get("summary")
        or f"Deterministic local tool synthesized from primitive {source_primitive_id}."
    )

    raw_steps = prim.get("steps")
    steps: list[dict[str, Any]] = []
    if isinstance(raw_steps, Sequence) and not isinstance(raw_steps, (str, bytes)):
        for s_idx, step in enumerate(raw_steps):
            if isinstance(step, Mapping):
                steps.append(dict(step))
            else:
                steps.append({"step": s_idx + 1, "command": str(step)})

    raw_cmd = prim.get("command_template") or prim.get("command") or prim.get("pattern")
    if isinstance(raw_cmd, str) and raw_cmd.strip():
        command_template = raw_cmd.strip()
    elif isinstance(prim.get("commands"), Sequence) and not isinstance(
        prim.get("commands"), (str, bytes)
    ):
        cmds = [str(c).strip() for c in prim["commands"] if str(c).strip()]
        command_template = " && ".join(cmds)
        if not steps:
            steps = [{"step": i + 1, "command": c} for i, c in enumerate(cmds)]
    elif steps:
        cmd_parts = [
            str(s.get("command") or s.get("cmd") or s.get("action") or "").strip()
            for s in steps
        ]
        command_template = " && ".join(p for p in cmd_parts if p)
    else:
        command_template = ""

    if not steps and command_template:
        steps = [{"step": 1, "command": command_template}]

    target_paths = _extract_str_paths(
        prim.get("target_paths") or prim.get("paths") or prim.get("files")
    )

    raw_count = prim.get("occurrences") or prim.get("count") or prim.get("frequency") or 1
    try:
        occurrences = max(1, int(raw_count))
    except (TypeError, ValueError):
        occurrences = 1

    raw_ms = prim.get("estimated_ms_saved")
    if raw_ms is None:
        raw_ms = prim.get("ms_saved")
    if isinstance(raw_ms, (int, float)) and not isinstance(raw_ms, bool):
        est_ms = float(raw_ms)
    else:
        est_ms = float(max(1, len(steps)) * 120.0 * occurrences)

    raw_tok = prim.get("estimated_tokens_saved")
    if raw_tok is None:
        raw_tok = prim.get("tokens_saved")
    if isinstance(raw_tok, (int, float)) and not isinstance(raw_tok, bool):
        est_tokens = int(raw_tok)
    else:
        est_tokens = max(1, len(steps)) * 180 * occurrences

    raw_kind = str(prim.get("kind") or "").strip().lower()
    return _build_invention_candidate(
        name=name,
        description=description,
        command_template=command_template,
        steps=steps,
        target_paths=target_paths,
        source_primitive_id=source_primitive_id,
        kind=raw_kind,
        estimated_ms_saved=est_ms,
        estimated_tokens_saved=est_tokens,
    )


_STACK_IDIOM_SPECS: dict[str, tuple[str, str, str]] = {
    "python": (
        "python_quick_check",
        "Python syntax & targeted pytest check",
        "python -m pytest -q",
    ),
    "pytest": (
        "pytest_quick_check",
        "Targeted pytest verification suite",
        "python -m pytest -q tests/",
    ),
    "node": (
        "node_quick_check",
        "Node/JS test runner check",
        "npm test",
    ),
    "typescript": (
        "ts_quick_check",
        "TypeScript typecheck & test runner",
        "npx tsc --noEmit",
    ),
    "rust": (
        "rust_quick_check",
        "Rust cargo check",
        "cargo check",
    ),
    "go": (
        "go_quick_check",
        "Go test runner",
        "go test ./...",
    ),
}


def _candidates_from_profile(
    profile: Mapping[str, Any],
) -> list[dict[str, Any]]:
    candidates: list[dict[str, Any]] = []

    raw_hotspots = profile.get("failure_hotspots") or profile.get("hotspots")
    if isinstance(raw_hotspots, Sequence) and not isinstance(raw_hotspots, (str, bytes)):
        for idx, hs in enumerate(raw_hotspots):
            if isinstance(hs, Mapping):
                hs_path = str(
                    hs.get("path")
                    or hs.get("file")
                    or hs.get("name")
                    or hs.get("signature")
                    or hs.get("tool")
                    or f"hotspot_{idx}"
                )
                hs_cmd = str(hs.get("command") or hs.get("command_template") or "").strip()
                target_paths = _extract_str_paths(
                    hs.get("target_paths")
                    or hs.get("paths")
                    or (hs_path if ("/" in hs_path or "." in hs_path) else [])
                )
                steps = [{"step": 1, "action": "inspect_hotspot", "path": hs_path}]
                if hs_cmd:
                    steps.append({"step": 2, "command": hs_cmd})
                candidates.append(
                    _build_invention_candidate(
                        name=f"hotspot_{_slugify_candidate(hs_path)}",
                        description=str(hs.get("description") or f"Deterministic check for hotspot {hs_path}."),
                        command_template=hs_cmd or f"python -m pytest -q {hs_path}",
                        steps=steps,
                        target_paths=target_paths,
                        source_primitive_id=f"profile_hotspot_{idx}_{_slugify_candidate(hs_path)}",
                        kind="smartscript" if len(steps) > 1 else "local_tool",
                        estimated_ms_saved=float(hs.get("estimated_ms_saved", 150.0)),
                        estimated_tokens_saved=int(hs.get("estimated_tokens_saved", 200)),
                    )
                )
            elif isinstance(hs, str) and hs.strip():
                hs_path = hs.strip()
                candidates.append(
                    _build_invention_candidate(
                        name=f"hotspot_{_slugify_candidate(hs_path)}",
                        description=f"Deterministic check for hotspot {hs_path}.",
                        command_template=f"python -m pytest -q {hs_path}",
                        steps=[{"step": 1, "action": "inspect_hotspot", "path": hs_path}],
                        target_paths=[hs_path],
                        source_primitive_id=f"profile_hotspot_{idx}_{_slugify_candidate(hs_path)}",
                        kind="local_tool",
                        estimated_ms_saved=150.0,
                        estimated_tokens_saved=200,
                    )
                )

    raw_langs = (
        profile.get("stack_idioms")
        or profile.get("languages")
        or profile.get("stack")
    )
    lang_items: list[str] = []
    if isinstance(raw_langs, str) and raw_langs.strip():
        lang_items = [raw_langs.strip().lower()]
    elif isinstance(raw_langs, Mapping):
        lang_items = [str(k).strip().lower() for k, v in raw_langs.items() if v]
    elif isinstance(raw_langs, Sequence) and not isinstance(raw_langs, (str, bytes)):
        lang_items = [str(item).strip().lower() for item in raw_langs if str(item).strip()]

    seen_specs: set[str] = set()
    for lang in lang_items:
        base_lang = lang.split(":", 1)[0].strip()
        spec = _STACK_IDIOM_SPECS.get(lang) or _STACK_IDIOM_SPECS.get(base_lang)
        if spec is None:
            continue
        idiom_name, idiom_desc, idiom_cmd = spec
        if idiom_name in seen_specs:
            continue
        seen_specs.add(idiom_name)
        candidates.append(
            _build_invention_candidate(
                name=idiom_name,
                description=idiom_desc,
                command_template=idiom_cmd,
                steps=[{"step": 1, "command": idiom_cmd}],
                target_paths=[],
                source_primitive_id=f"profile_stack_{_slugify_candidate(lang)}",
                kind="local_tool",
                estimated_ms_saved=250.0,
                estimated_tokens_saved=300,
            )
        )

    return candidates


def synthesize_repo_inventions(
    repo_root: Path | str,
    *,
    profile: Mapping[str, Any] | None = None,
    primitives: Sequence[Mapping[str, Any]] | None = None,
    execution_id: str = "",
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Synthesize deterministic $0 SmartScript and local tool candidate specs for a repo."""
    root = Path(repo_root).expanduser().resolve()
    exec_id = execution_id.strip() if isinstance(execution_id, str) and execution_id.strip() else f"synth_{uuid.uuid4().hex[:12]}"

    loaded_primitives: list[Mapping[str, Any]]
    if primitives is None:
        loaded_primitives = _load_compressed_primitives(root)
    else:
        loaded_primitives = [p for p in primitives if isinstance(p, Mapping)]

    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for idx, prim in enumerate(loaded_primitives):
        cand = _candidate_from_primitive(prim, idx)
        if cand["candidate_id"] not in seen_ids:
            seen_ids.add(cand["candidate_id"])
            candidates.append(cand)

    if isinstance(profile, Mapping):
        for cand in _candidates_from_profile(profile):
            if cand["candidate_id"] not in seen_ids:
                seen_ids.add(cand["candidate_id"])
                candidates.append(cand)

    candidate_count = len(candidates)
    tokens_saved_est = sum(int(c["estimated_tokens_saved"]) for c in candidates)
    ms_saved = round(sum(float(c["estimated_ms_saved"]) for c in candidates), 2)
    effective = candidate_count > 0

    if emit_ledger:
        detail = {
            "tokens_saved_est": tokens_saved_est,
            "ms_saved": ms_saved,
            "candidate_count": candidate_count,
        }
        _emit_organ_ledger_event(
            root,
            capability_id="invention_synthesizer",
            stage="invoked",
            execution_id=exec_id,
            detail=detail,
        )
        if effective:
            _emit_organ_ledger_event(
                root,
                capability_id="invention_synthesizer",
                stage="effective",
                execution_id=exec_id,
                detail=detail,
            )

    return {
        "organ": "invention_synthesizer",
        "candidates": candidates,
        "candidate_count": candidate_count,
        "tokens_saved_est": tokens_saved_est,
        "ms_saved": ms_saved,
        "effective": effective,
    }


def get_library_compressor(*args: Any, **kwargs: Any) -> Any:
    """Lazily import and instantiate LibraryCompressor."""
    from fractalpus.library_compressor import LibraryCompressor

    return LibraryCompressor(*args, **kwargs)


def __getattr__(name: str) -> Any:
    if name == "LibraryCompressor":
        from fractalpus.library_compressor import LibraryCompressor

        return LibraryCompressor
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")
