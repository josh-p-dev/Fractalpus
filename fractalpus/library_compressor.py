"""Pure-stdlib Hierarchical CEGIS Library Compressor (DreamCoder-style anti-unification).

Provides:
1. Structural anti-unification (Plotkin LGG) over bounded pure-expression ASTs.
2. Corpus compression extracting reusable CompressedPrimitive abstractions.
3. Primitive expansion and hash-pinned InventionCapsule export.

Zero external dependencies; ``python -I`` compatible.
"""

from __future__ import annotations

import argparse
import json
import sys
from dataclasses import dataclass
from pathlib import Path
from typing import Any, Mapping, Sequence

if __name__ == "__main__" and (__package__ is None or __package__ == ""):
    _repo_root = str(Path(__file__).resolve().parent.parent)
    if _repo_root not in sys.path:
        sys.path.insert(0, _repo_root)

from fractalpus.invention_synthesizer import (
    ASTNode,
    InventionCapsule,
    MAX_AST_DEPTH,
    _validate_ast_node,
    ast_from_dict,
    ast_to_dict,
    build_capsule,
    verify_capsule_integrity,
)
from fractalpus.proof_verifier import (
    Interval,
    verify_ast_node_safety,
)
from fractalpus.storage_io import atomic_write_json, sha256_canonical

__all__ = [
    "CompressedPrimitive",
    "CompressionReport",
    "LibraryCompressor",
    "normalize_ast_op",
    "primitive_from_dict",
    "primitive_to_dict",
    "save_primitives",
]

_HOLE_PREFIX = "_hole_"


def normalize_ast_op(op: str) -> str:
    """Normalize an AST operator name to canonical lowercase matching proof_carrying_capsules."""
    return str(op).strip().lower()


@dataclass(frozen=True)
class CompressedPrimitive:
    """Reusable parameterized AST abstraction extracted via anti-unification."""

    primitive_id: str
    name: str
    arity: int
    body: ASTNode
    depth_saved: int
    compression_utility: float
    source_capsule_ids: tuple[str, ...]
    certificate_sha256: str


def primitive_to_dict(primitive: CompressedPrimitive) -> dict[str, Any]:
    """Serialize a CompressedPrimitive into a JSON-compatible dictionary."""
    return {
        "primitive_id": str(primitive.primitive_id),
        "name": str(primitive.name),
        "arity": int(primitive.arity),
        "body": ast_to_dict(primitive.body),
        "depth_saved": int(primitive.depth_saved),
        "compression_utility": float(primitive.compression_utility),
        "source_capsule_ids": [str(cid) for cid in primitive.source_capsule_ids],
        "certificate_sha256": str(primitive.certificate_sha256),
    }


def primitive_from_dict(data: Mapping[str, Any]) -> CompressedPrimitive:
    """Deserialize a CompressedPrimitive from a dictionary."""
    if not isinstance(data, Mapping):
        raise ValueError("primitive data must be a mapping")
    body = ast_from_dict(data["body"])
    _validate_ast_node(body)
    return CompressedPrimitive(
        primitive_id=str(data["primitive_id"]),
        name=str(data["name"]),
        arity=int(data["arity"]),
        body=body,
        depth_saved=int(data["depth_saved"]),
        compression_utility=float(data["compression_utility"]),
        source_capsule_ids=tuple(str(cid) for cid in data.get("source_capsule_ids", ())),
        certificate_sha256=str(data["certificate_sha256"]),
    )


def save_primitives(path: str | Path, primitives: Sequence[CompressedPrimitive]) -> None:
    """Atomically persist a sequence of CompressedPrimitives as JSON."""
    payload = [primitive_to_dict(p) for p in primitives]
    atomic_write_json(Path(path), payload)


@dataclass(frozen=True)
class CompressionReport:
    """Summary metrics for a corpus compression pass."""

    corpus_size: int
    extracted_primitives: int
    total_depth_saved: int
    compression_ratio: float
    original_max_depth: int
    effective_max_depth: int
    primitive_ids: tuple[str, ...] = ()


def _ast_depth(node: ASTNode) -> int:
    if normalize_ast_op(node.op) in ("const", "var"):
        return 1
    return 1 + max(_ast_depth(arg) for arg in node.args)


def _ast_size(node: ASTNode) -> int:
    if normalize_ast_op(node.op) in ("const", "var"):
        return 1
    return 1 + sum(_ast_size(arg) for arg in node.args)


def _canonical_ast_json(node: ASTNode) -> str:
    return json.dumps(ast_to_dict(node), sort_keys=True, separators=(",", ":"))


def _canonical_sha256(payload: Mapping[str, Any]) -> str:
    return sha256_canonical(payload)


def _collect_hole_vars(node: ASTNode) -> list[str]:
    """Collect unique hole variables in deterministic pre-order."""
    seen: set[str] = set()
    ordered: list[str] = []

    def _walk(n: ASTNode) -> None:
        op = normalize_ast_op(n.op)
        if op == "var":
            name = n.args[0]
            if isinstance(name, str) and name.startswith(_HOLE_PREFIX) and name not in seen:
                seen.add(name)
                ordered.append(name)
            return
        if op == "const":
            return
        for arg in n.args:
            _walk(arg)

    _walk(node)
    return ordered


def _collect_all_vars(node: ASTNode) -> tuple[str, ...]:
    """Collect all unique VAR names in sorted order."""
    found: set[str] = set()

    def _walk(n: ASTNode) -> None:
        op = normalize_ast_op(n.op)
        if op == "var":
            found.add(str(n.args[0]))
            return
        if op == "const":
            return
        for arg in n.args:
            _walk(arg)

    _walk(node)
    return tuple(sorted(found))


def _substitute_vars(node: ASTNode, env: Mapping[str, ASTNode]) -> ASTNode:
    op = normalize_ast_op(node.op)
    if op == "var":
        name = node.args[0]
        if name in env:
            return env[name]
        return node
    if op == "const":
        return node
    return ASTNode(node.op, tuple(_substitute_vars(arg, env) for arg in node.args))


def _match_pattern(pattern: ASTNode, target: ASTNode) -> dict[str, ASTNode] | None:
    """Match a pattern AST (with _hole_* VARs) against a target AST."""
    bindings: dict[str, ASTNode] = {}

    def _walk(p: ASTNode, t: ASTNode) -> bool:
        p_op = normalize_ast_op(p.op)
        t_op = normalize_ast_op(t.op)
        if p_op == "var" and isinstance(p.args[0], str) and p.args[0].startswith(_HOLE_PREFIX):
            hole = p.args[0]
            if hole in bindings:
                return bindings[hole] == t
            bindings[hole] = t
            return True
        if p_op != t_op or len(p.args) != len(t.args):
            return False
        if p_op in ("const", "var"):
            return p.args == t.args
        return all(_walk(pa, ta) for pa, ta in zip(p.args, t.args))

    if _walk(pattern, target):
        return bindings
    return None


def _effective_depth_with_patterns(
    node: ASTNode,
    patterns: Sequence[ASTNode],
) -> int:
    """Compute effective AST depth when matched subtrees collapse to depth 1 + arg depths."""
    for pat in patterns:
        bindings = _match_pattern(pat, node)
        if bindings is not None:
            if not bindings:
                return 1
            return 1 + max(_effective_depth_with_patterns(arg, patterns) for arg in bindings.values())
    if normalize_ast_op(node.op) in ("const", "var"):
        return 1
    return 1 + max(_effective_depth_with_patterns(arg, patterns) for arg in node.args)


def _iter_subtrees(node: ASTNode, min_depth: int = 2) -> list[ASTNode]:
    """Return all subtrees of `node` with depth >= `min_depth`."""
    out: list[ASTNode] = []

    def _walk(n: ASTNode) -> int:
        if normalize_ast_op(n.op) in ("const", "var"):
            return 1
        d = 1 + max(_walk(arg) for arg in n.args)
        if d >= min_depth:
            out.append(n)
        return d

    _walk(node)
    return out


class LibraryCompressor:
    """DreamCoder-style anti-unification compressor for bounded AST corpora."""

    def __init__(
        self,
        min_utility: float = 1.5,
        max_primitives: int = 16,
        max_arity: int = 4,
    ) -> None:
        if min_utility < 0:
            raise ValueError("min_utility must be non-negative")
        if max_primitives < 1:
            raise ValueError("max_primitives must be >= 1")
        if max_arity < 0:
            raise ValueError("max_arity must be >= 0")
        self.min_utility = float(min_utility)
        self.max_primitives = int(max_primitives)
        self.max_arity = int(max_arity)

    def anti_unify(
        self,
        ast_a: ASTNode,
        ast_b: ASTNode,
    ) -> tuple[ASTNode, dict[str, ASTNode], dict[str, ASTNode]]:
        """Compute least general generalization (anti-unifier) of two ASTNodes."""
        _validate_ast_node(ast_a)
        _validate_ast_node(ast_b)

        subst_a: dict[str, ASTNode] = {}
        subst_b: dict[str, ASTNode] = {}
        memo: dict[tuple[str, str], str] = {}

        def _lgg(a: ASTNode, b: ASTNode) -> ASTNode:
            if a == b:
                return a
            a_op = normalize_ast_op(a.op)
            b_op = normalize_ast_op(b.op)
            if (
                a_op == b_op
                and len(a.args) == len(b.args)
                and a_op not in ("const", "var")
            ):
                return ASTNode(a.op, tuple(_lgg(x, y) for x, y in zip(a.args, b.args)))

            key = (_canonical_ast_json(a), _canonical_ast_json(b))
            hole_name = memo.get(key)
            if hole_name is None:
                hole_name = f"{_HOLE_PREFIX}{len(memo)}"
                memo[key] = hole_name
                subst_a[hole_name] = a
                subst_b[hole_name] = b
            return ASTNode("VAR", (hole_name,))

        pattern = _lgg(ast_a, ast_b)
        _validate_ast_node(pattern)
        return pattern, subst_a, subst_b

    def expand_primitive(
        self,
        primitive: CompressedPrimitive,
        args: Sequence[ASTNode],
    ) -> ASTNode:
        """Instantiate a CompressedPrimitive with concrete ASTNode arguments."""
        if len(args) != primitive.arity:
            raise ValueError(
                f"Primitive {primitive.name!r} expects {primitive.arity} args, got {len(args)}"
            )
        for arg in args:
            _validate_ast_node(arg)

        holes = _collect_hole_vars(primitive.body)
        if len(holes) != primitive.arity:
            raise ValueError(
                f"Primitive {primitive.name!r} body has {len(holes)} holes, expected {primitive.arity}"
            )
        env = dict(zip(holes, args))
        expanded = _substitute_vars(primitive.body, env)
        _validate_ast_node(expanded)
        return expanded

    def compress_corpus(
        self,
        programs: Sequence[ASTNode],
        source_ids: Sequence[str] = (),
        input_domains: Mapping[str, Any] | None = None,
    ) -> tuple[list[CompressedPrimitive], CompressionReport]:
        """Extract reusable primitives from a corpus of ASTNodes."""
        if not programs:
            return [], CompressionReport(
                corpus_size=0,
                extracted_primitives=0,
                total_depth_saved=0,
                compression_ratio=1.0,
                original_max_depth=0,
                effective_max_depth=0,
                primitive_ids=(),
            )

        for prog in programs:
            _validate_ast_node(prog)

        if source_ids and len(source_ids) != len(programs):
            raise ValueError("source_ids length must match programs length when provided")

        resolved_ids = (
            tuple(source_ids)
            if source_ids
            else tuple(f"prog_{idx}" for idx in range(len(programs)))
        )

        original_depths = [_ast_depth(p) for p in programs]
        original_max_depth = max(original_depths)
        original_total_size = sum(_ast_size(p) for p in programs)

        # Normalize optional input_domains to Interval objects if provided.
        intervals: dict[str, Interval] | None = None
        if input_domains is not None:
            intervals = {}
            for k, v in input_domains.items():
                if isinstance(v, Interval):
                    intervals[k] = v
                elif isinstance(v, (tuple, list)) and len(v) == 2:
                    intervals[k] = Interval(float(v[0]), float(v[1]))
                else:
                    raise ValueError(f"Unsupported domain spec for {k!r}: {v!r}")

        # Collect candidate subtrees (depth >= 2) per program.
        prog_subtrees: list[list[ASTNode]] = [_iter_subtrees(p, min_depth=2) for p in programs]
        candidates: dict[str, ASTNode] = {}

        for i in range(len(programs)):
            for j in range(i + 1, len(programs)):
                for sub_a in prog_subtrees[i]:
                    for sub_b in prog_subtrees[j]:
                        if normalize_ast_op(sub_a.op) != normalize_ast_op(sub_b.op):
                            continue
                        pat, _, _ = self.anti_unify(sub_a, sub_b)
                        pat_depth = _ast_depth(pat)
                        holes = _collect_hole_vars(pat)
                        if pat_depth < 2 or len(holes) > self.max_arity:
                            continue
                        candidates[_canonical_ast_json(pat)] = pat

        scored: list[tuple[float, int, ASTNode, tuple[str, ...]]] = []
        for pat in candidates.values():
            pat_depth = _ast_depth(pat)
            pat_size = _ast_size(pat)
            holes = _collect_hole_vars(pat)
            arity = len(holes)
            if pat_size <= arity + 1:
                continue

            matched_sources: list[str] = []
            match_count = 0
            for idx, subtrees in enumerate(prog_subtrees):
                prog_matched = False
                for sub in subtrees:
                    if _match_pattern(pat, sub) is not None:
                        match_count += 1
                        prog_matched = True
                if prog_matched:
                    matched_sources.append(resolved_ids[idx])

            if match_count < 2:
                continue

            depth_saved = max(1, pat_depth - 1)
            utility = (match_count * (pat_size - 1)) / max(1, pat_size + arity)
            if utility >= self.min_utility:
                scored.append((utility, depth_saved, pat, tuple(matched_sources)))

        # Sort deterministically by utility desc, depth_saved desc, canonical json asc.
        scored.sort(key=lambda item: (-item[0], -item[1], _canonical_ast_json(item[2])))

        primitives: list[CompressedPrimitive] = []
        selected_patterns: list[ASTNode] = []
        seen_prim_ids: set[str] = set()
        for utility, depth_saved, pat, src_ids in scored:
            if len(primitives) >= self.max_primitives:
                break
            if intervals is not None:
                # Verify safety on concrete/hole variables present in intervals.
                safety_report = verify_ast_node_safety(pat, intervals)
                if not safety_report.proved:
                    continue

            holes = _collect_hole_vars(pat)
            content_hash = sha256_canonical(
                {"arity": len(holes), "body": ast_to_dict(pat)}
            )
            prim_id = f"prim_{content_hash[:16]}"
            if prim_id in seen_prim_ids:
                continue
            seen_prim_ids.add(prim_id)
            cert_sha = sha256_canonical(
                {
                    "primitive_id": prim_id,
                    "arity": len(holes),
                    "body": ast_to_dict(pat),
                    "source_capsule_ids": list(src_ids),
                }
            )
            primitives.append(
                CompressedPrimitive(
                    primitive_id=prim_id,
                    name=f"lib_prim_{len(primitives)}",
                    arity=len(holes),
                    body=pat,
                    depth_saved=depth_saved,
                    compression_utility=round(utility, 4),
                    source_capsule_ids=src_ids,
                    certificate_sha256=cert_sha,
                )
            )
            selected_patterns.append(pat)

        effective_depths = [
            _effective_depth_with_patterns(p, selected_patterns) for p in programs
        ]
        effective_max_depth = max(effective_depths)
        total_depth_saved = sum(
            max(0, orig - eff) for orig, eff in zip(original_depths, effective_depths)
        )
        compressed_size_proxy = max(
            1,
            original_total_size - sum(p.depth_saved for p in primitives),
        )
        compression_ratio = round(original_total_size / compressed_size_proxy, 4)

        report = CompressionReport(
            corpus_size=len(programs),
            extracted_primitives=len(primitives),
            total_depth_saved=total_depth_saved,
            compression_ratio=compression_ratio,
            original_max_depth=original_max_depth,
            effective_max_depth=effective_max_depth,
            primitive_ids=tuple(p.primitive_id for p in primitives),
        )
        return primitives, report

    def to_capsule(
        self,
        primitive: CompressedPrimitive,
        *,
        repo_id: str = "fractalpus",
        domain_tags: Sequence[str] = ("compressed-primitive",),
    ) -> InventionCapsule:
        """Export a CompressedPrimitive as a hash-pinned InventionCapsule."""
        input_vars = _collect_all_vars(primitive.body)
        return build_capsule(
            name=primitive.name,
            program=primitive.body,
            input_vars=input_vars,
            repo_id=repo_id,
            domain_tags=tuple(domain_tags),
            parent_capsule_ids=primitive.source_capsule_ids,
            verification_summary={
                "primitive_id": primitive.primitive_id,
                "arity": primitive.arity,
                "depth_saved": primitive.depth_saved,
                "compression_utility": primitive.compression_utility,
                "certificate_sha256": primitive.certificate_sha256,
            },
        )

    def to_proof_carrying_capsule(
        self,
        primitive: CompressedPrimitive,
        *,
        publisher_id: str,
        golden_vectors: Sequence[Mapping[str, Any]] = (),
        input_domains: Mapping[str, Any] | None = None,
        key_id: str | None = None,
        signing_secret: bytes | None = None,
        expiry_utc: str = "",
        parent_capsule_ids: Sequence[str] = (),
        forbidden_slugs: Sequence[str] = (),
    ) -> Any:
        """Mint a ProofCarryingCapsule for a CompressedPrimitive (lazy import)."""
        from fractalpus.eval_firewall import scan_capsule_payload_zero_leakage
        from fractalpus.proof_carrying_capsules import (
            CapsuleKeyring,
            build_proof_capsule,
            sign_proof_capsule,
        )
        from fractalpus.proof_verifier import certify_compressed_primitive

        cert = certify_compressed_primitive(
            primitive,
            input_domains=input_domains,
            golden_vectors=golden_vectors,
        )
        leakage = scan_capsule_payload_zero_leakage(
            primitive_to_dict(primitive),
            forbidden_slugs=forbidden_slugs,
        )
        if not leakage.clean:
            raise ValueError(
                f"Proof-carrying capsule payload failed zero-leakage scan: {leakage.findings!r}"
            )
        resolved_parents = (
            tuple(parent_capsule_ids)
            if parent_capsule_ids
            else primitive.source_capsule_ids
        )
        capsule = build_proof_capsule(
            publisher_id=publisher_id,
            primitives=[primitive],
            proof_certificate=cert.to_dict(),
            expiry_utc=expiry_utc,
            parent_capsule_ids=resolved_parents,
            leakage_attestation_digest=leakage.digest_sha256,
        )
        if key_id and signing_secret is not None:
            keyring = CapsuleKeyring(hmac_keys={key_id: signing_secret})
            capsule = sign_proof_capsule(capsule, keyring, key_id)
        return capsule

    @classmethod
    def from_proof_carrying_capsule(
        cls,
        capsule: Any,
        *,
        trust_policy: Any | None = None,
        keyring: Any | None = None,
    ) -> tuple[CompressedPrimitive, Any]:
        """Verify a ProofCarryingCapsule and extract its CompressedPrimitive."""
        from fractalpus.proof_carrying_capsules import (
            CapsuleTrustPolicy,
            verify_and_import_capsule,
        )

        policy = trust_policy
        if policy is None:
            sig = (
                capsule.get("signature")
                if isinstance(capsule, Mapping)
                else getattr(capsule, "signature", None)
            )
            trusted_key_ids: tuple[str, ...] = ()
            if keyring is not None and isinstance(sig, Mapping) and sig.get("key_id"):
                trusted_key_ids = (str(sig["key_id"]),)
            expiry_utc = (
                capsule.get("expiry_utc", "")
                if isinstance(capsule, Mapping)
                else getattr(capsule, "expiry_utc", "")
            )
            policy = CapsuleTrustPolicy(
                trusted_key_ids=trusted_key_ids,
                require_signature=(keyring is not None),
                allow_expired=not bool(expiry_utc),
            )

        receipt, primitives = verify_and_import_capsule(
            capsule,
            policy,
            keyring=keyring,
        )
        if receipt.status != "ACCEPTED" or not primitives:
            raise ValueError(
                f"Proof-carrying capsule verification failed: {receipt.reject_reason or receipt!r}"
            )
        prim = primitives[0]
        if isinstance(prim, Mapping):
            prim = primitive_from_dict(prim)
        return prim, receipt


def _run_self_test() -> int:
    compressor = LibraryCompressor(min_utility=1.5, max_primitives=8, max_arity=4)

    # 1. Anti-unification check
    a = ASTNode("ADD", (ASTNode("MUL", (ASTNode("VAR", ("x",)), ASTNode("CONST", (2,)))), ASTNode("CONST", (1,))))
    b = ASTNode("ADD", (ASTNode("MUL", (ASTNode("VAR", ("y",)), ASTNode("CONST", (2,)))), ASTNode("CONST", (5,))))
    pat, subst_a, subst_b = compressor.anti_unify(a, b)
    assert len(subst_a) == 2 and len(subst_b) == 2, f"Expected 2 holes, got {len(subst_a)}"
    assert pat.op == "ADD"

    # 2. Corpus compression check (depth 5-6 ASTs collapsing to effective depth <= 4)
    def _shared_kernel(var_name: str, offset: int) -> ASTNode:
        # Depth 4 shared kernel: ADD(MUL(ADD(VAR, CONST(1)), CONST(2)), CONST(offset))
        return ASTNode(
            "ADD",
            (
                ASTNode(
                    "MUL",
                    (
                        ASTNode("ADD", (ASTNode("VAR", (var_name,)), ASTNode("CONST", (1,)))),
                        ASTNode("CONST", (2,)),
                    ),
                ),
                ASTNode("CONST", (offset,)),
            ),
        )

    prog1 = ASTNode("SUB", (_shared_kernel("x", 3), ASTNode("CONST", (1,))))  # depth 5
    prog2 = ASTNode("MOD", (_shared_kernel("y", 7), ASTNode("CONST", (5,))))  # depth 5
    prog3 = ASTNode("ADD", (ASTNode("MUL", (_shared_kernel("z", 9), ASTNode("CONST", (3,)))), ASTNode("CONST", (2,))))  # depth 6

    primitives, report = compressor.compress_corpus(
        [prog1, prog2, prog3],
        source_ids=["cap_1", "cap_2", "cap_3"],
    )
    assert report.extracted_primitives >= 1, "Expected at least 1 extracted primitive"
    assert report.original_max_depth >= 5, f"Expected original_max_depth >= 5, got {report.original_max_depth}"
    assert report.effective_max_depth <= 4, f"Expected effective_max_depth <= 4, got {report.effective_max_depth}"

    # 3. Expansion & capsule roundtrip check
    prim = primitives[0]
    args = [ASTNode("CONST", (i + 1,)) for i in range(prim.arity)]
    expanded = compressor.expand_primitive(prim, args)
    _validate_ast_node(expanded)

    capsule = compressor.to_capsule(prim)
    assert verify_capsule_integrity(capsule) is True

    print(
        json.dumps(
            {
                "status": "ok",
                "extracted_primitives": report.extracted_primitives,
                "original_max_depth": report.original_max_depth,
                "effective_max_depth": report.effective_max_depth,
                "capsule_id": capsule.capsule_id,
            }
        )
    )
    return 0


def main(argv: Sequence[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Hierarchical CEGIS Library Compressor")
    parser.add_argument("--self-test", action="store_true", help="Run built-in self-test")
    args = parser.parse_args(argv)
    if args.self_test:
        return _run_self_test()
    parser.print_help()
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
