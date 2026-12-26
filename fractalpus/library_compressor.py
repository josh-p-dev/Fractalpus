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
import re
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timezone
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
    "compress_repo_trajectories",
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


_PATH_SUFFIX_RE = re.compile(
    r"\.(?:py|pyi|json|jsonl|md|txt|toml|ya?ml|ini|cfg|ts|tsx|js|jsx|mjs|rs|go|sh|ps1|bat|sql|html|css|xml|csv)$",
    re.IGNORECASE,
)
_NUMBER_RE = re.compile(r"^-?\d+(?:\.\d+)?$")
_NON_ALNUM_RE = re.compile(r"[^a-z0-9]+")
_MAX_MOTIF_STEPS = 5
_MAX_COMPRESSED_PRIMITIVES = 32


def _format_step_value(value: Any) -> str:
    """Format a step dict or raw value into a compact single-line command/tool string."""
    if isinstance(value, str):
        return " ".join(value.strip().split())
    if isinstance(value, Mapping):
        for cmd_key in ("command", "cmd"):
            raw_cmd = value.get(cmd_key)
            if isinstance(raw_cmd, str) and raw_cmd.strip():
                return " ".join(raw_cmd.strip().split())
        tool = ""
        for tool_key in ("tool", "name", "action", "op"):
            raw_tool = value.get(tool_key)
            if isinstance(raw_tool, str) and raw_tool.strip():
                tool = " ".join(raw_tool.strip().split())
                break
        args_val = None
        for args_key in ("args", "arguments", "params"):
            if args_key in value and value[args_key] is not None:
                args_val = value[args_key]
                break
        parts: list[str] = []
        if tool:
            parts.append(tool)
        if isinstance(args_val, str) and args_val.strip():
            parts.append(" ".join(args_val.strip().split()))
        elif isinstance(args_val, (list, tuple)):
            for item in args_val:
                item_s = str(item).strip()
                if item_s:
                    parts.append(" ".join(item_s.split()))
        elif isinstance(args_val, Mapping):
            for k in sorted(args_val.keys(), key=lambda x: str(x)):
                v = args_val[k]
                if v is None:
                    continue
                parts.append(f"{k}={v}")
        if parts:
            return " ".join(parts)
        for fallback_key in ("signature", "step", "summary"):
            raw_fb = value.get(fallback_key)
            if isinstance(raw_fb, str) and raw_fb.strip():
                return " ".join(raw_fb.strip().split())
        return ""
    if value is None:
        return ""
    return " ".join(str(value).strip().split())


def _read_jsonl_rows(path: Path) -> list[dict[str, Any]]:
    """Read valid JSON object rows from a JSONL file (pure stdlib)."""
    if not path.is_file():
        return []
    rows: list[dict[str, Any]] = []
    try:
        with path.open("r", encoding="utf-8", errors="ignore") as fh:
            for line in fh:
                stripped = line.strip()
                if not stripped:
                    continue
                try:
                    obj = json.loads(stripped)
                except json.JSONDecodeError:
                    continue
                if isinstance(obj, Mapping):
                    rows.append(dict(obj))
    except OSError:
        return []
    return rows


def _extract_trajectory_sequences(rows: Sequence[Mapping[str, Any]]) -> list[list[str]]:
    """Normalize heterogeneous trajectory/trace rows into lists of step strings."""
    sequences: list[list[str]] = []
    grouped: dict[tuple[str, str], list[str]] = {}
    group_order: list[tuple[str, str]] = []

    for row in rows:
        if not isinstance(row, Mapping):
            continue

        extracted_list: list[str] | None = None
        for list_key in ("steps", "commands", "tool_calls"):
            raw_seq = row.get(list_key)
            if isinstance(raw_seq, (list, tuple)) and raw_seq:
                steps = [s for s in (_format_step_value(item) for item in raw_seq) if s]
                if steps:
                    extracted_list = steps
                    break

        if extracted_list is not None:
            sequences.append(extracted_list)
            continue

        step_str = _format_step_value(row)
        if not step_str:
            continue

        grouped_key: tuple[str, str] | None = None
        for gkey in ("task_id", "session_id", "signature"):
            raw_gval = row.get(gkey)
            if raw_gval is not None and str(raw_gval).strip():
                grouped_key = (gkey, str(raw_gval).strip())
                break

        if grouped_key is not None:
            if grouped_key not in grouped:
                grouped[grouped_key] = []
                group_order.append(grouped_key)
            grouped[grouped_key].append(step_str)
        else:
            sequences.append([step_str])

    for gkey in group_order:
        seq = grouped[gkey]
        if seq:
            sequences.append(seq)

    return sequences


def _infer_slot_kind(values: Sequence[str]) -> str:
    """Infer a readable parameter slot prefix from varying token values."""
    non_empty = [v for v in values if v]
    if not non_empty:
        return "arg"
    if all(_NUMBER_RE.match(v) for v in non_empty):
        return "num"
    if all(("/" in v or "\\" in v or bool(_PATH_SUFFIX_RE.search(v))) for v in non_empty):
        return "path"
    if all(v.startswith("-") for v in non_empty):
        return "flag"
    return "arg"


def _anti_unify_step_sequences(
    occurrences: Sequence[tuple[tuple[str, ...], ...]],
) -> tuple[list[str], list[str]]:
    """Anti-unify aligned tokenized step sequences into template steps and parameter names."""
    num_steps = len(occurrences[0])
    step_lengths = [len(occurrences[0][s]) for s in range(num_steps)]
    memo: dict[tuple[str, ...], str] = {}
    parameters: list[str] = []
    template_steps: list[str] = []

    for s_idx in range(num_steps):
        tok_out: list[str] = []
        for t_idx in range(step_lengths[s_idx]):
            col = tuple(occ[s_idx][t_idx] for occ in occurrences)
            if len(set(col)) == 1:
                tok_out.append(col[0])
            else:
                slot_name = memo.get(col)
                if slot_name is None:
                    kind = _infer_slot_kind(col)
                    slot_name = f"{kind}_{len(parameters)}"
                    memo[col] = slot_name
                    parameters.append(slot_name)
                tok_out.append("{" + slot_name + "}")
        template_steps.append(" ".join(tok_out))

    return template_steps, parameters


def _extract_compressed_primitives(
    sequences: Sequence[Sequence[str]],
    *,
    min_occurrences: int = 2,
) -> list[dict[str, Any]]:
    """Extract reusable parameterized sequence motifs via structural anti-unification."""
    threshold = max(2, int(min_occurrences))
    tokenized_seqs: list[list[tuple[str, ...]]] = []
    for seq in sequences:
        toks = [tuple(step.split()) for step in seq if step.strip()]
        if toks:
            tokenized_seqs.append(toks)

    if not tokenized_seqs:
        return []

    # Bucket contiguous step subsequences by (head_0, len_0, head_1, len_1, ...).
    buckets: dict[tuple[tuple[str, int], ...], list[tuple[int, int, tuple[tuple[str, ...], ...]]]] = {}
    for seq_idx, toks in enumerate(tokenized_seqs):
        n_steps = len(toks)
        max_len = min(_MAX_MOTIF_STEPS, n_steps)
        for length in range(1, max_len + 1):
            for start in range(0, n_steps - length + 1):
                window = tuple(toks[start : start + length])
                skeleton = tuple((step[0].lower(), len(step)) for step in window)
                buckets.setdefault(skeleton, []).append((seq_idx, start, window))

    candidates: list[dict[str, Any]] = []
    seen_ids: set[str] = set()

    for skeleton, entries in buckets.items():
        # Filter overlapping windows within the same sequence to avoid double-counting.
        length = len(skeleton)
        non_overlapping: list[tuple[tuple[str, ...], ...]] = []
        last_end_by_seq: dict[int, int] = {}
        for seq_idx, start, window in entries:
            if start < last_end_by_seq.get(seq_idx, -1):
                continue
            last_end_by_seq[seq_idx] = start + length
            non_overlapping.append(window)

        occ_count = len(non_overlapping)
        if occ_count < threshold:
            continue

        template_steps, parameters = _anti_unify_step_sequences(non_overlapping)
        # Ensure we keep at least one concrete literal token per step.
        template_tokens = [tok for step in template_steps for tok in step.split()]
        literal_tokens = [
            tok for tok in template_tokens if not (tok.startswith("{") and tok.endswith("}"))
        ]
        if not literal_tokens:
            continue

        motif_token_weight = max(
            1,
            sum(len(t) for t in template_tokens) // 4 + len(template_tokens),
        )
        tokens_saved_est = max(
            1,
            (occ_count - 1) * max(1, motif_token_weight - len(parameters)),
        )
        ms_saved = round(
            float((occ_count - 1) * len(template_steps) * 5.0 + tokens_saved_est * 0.5),
            2,
        )

        pattern_str = " ; ".join(template_steps)
        content_hash = sha256_canonical(
            {
                "pattern": pattern_str,
                "parameters": parameters,
                "steps": template_steps,
            }
        )
        prim_id = f"cprim_{content_hash[:16]}"
        if prim_id in seen_ids:
            continue
        seen_ids.add(prim_id)

        head_slug = _NON_ALNUM_RE.sub("_", skeleton[0][0]).strip("_") or "step"
        name = f"seq_{head_slug}_{len(template_steps)}step_{content_hash[:6]}"
        candidates.append(
            {
                "primitive_id": prim_id,
                "name": name,
                "pattern": pattern_str,
                "template": pattern_str,
                "parameters": parameters,
                "steps": template_steps,
                "occurrences": occ_count,
                "tokens_saved_est": int(tokens_saved_est),
                "ms_saved": ms_saved,
            }
        )

    # Sort longest/highest-savings first, then drop strictly subsumed sub-motifs
    # that appear no more often than a super-motif containing them.
    candidates.sort(
        key=lambda item: (
            -len(item["steps"]),
            -item["occurrences"],
            -item["tokens_saved_est"],
            item["primitive_id"],
        )
    )
    selected: list[dict[str, Any]] = []
    for cand in candidates:
        subsumed = False
        cand_steps = cand["steps"]
        cand_len = len(cand_steps)
        for kept in selected:
            kept_steps = kept["steps"]
            if len(kept_steps) <= cand_len:
                continue
            if cand["occurrences"] > kept["occurrences"]:
                continue
            # Check contiguous step containment
            for offset in range(len(kept_steps) - cand_len + 1):
                if kept_steps[offset : offset + cand_len] == cand_steps:
                    subsumed = True
                    break
            if subsumed:
                break
        if not subsumed:
            selected.append(cand)

    selected.sort(
        key=lambda item: (
            -item["tokens_saved_est"],
            -len(item["steps"]),
            -item["occurrences"],
            item["primitive_id"],
        )
    )
    return selected[:_MAX_COMPRESSED_PRIMITIVES]


def _emit_organ_ledger_event(
    repo_root: Path,
    *,
    stage: str,
    execution_id: str,
    detail: Mapping[str, Any],
) -> None:
    """Emit a capability ledger event via shared helper or pure-stdlib JSONL fallback."""
    try:
        from fractalpus.octopus_brain.ledger import emit_organ_event  # type: ignore[import-not-found]

        try:
            emit_organ_event(
                repo_root,
                capability_id="library_compressor",
                stage=stage,
                execution_id=execution_id,
                provenance="live",
                detail=dict(detail),
            )
            return
        except TypeError:
            pass
    except ImportError:
        pass

    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    ledger_path.parent.mkdir(parents=True, exist_ok=True)
    record: dict[str, Any] = {
        "schema_version": "1.0",
        "event_id": f"evt_{uuid.uuid4().hex[:16]}",
        "execution_id": execution_id,
        "capability_id": "library_compressor",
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


def compress_repo_trajectories(
    repo_root: Path | str,
    *,
    trajectories: Sequence[Mapping[str, Any]] | None = None,
    min_occurrences: int = 2,
    execution_id: str = "",
    emit_ledger: bool = True,
) -> dict[str, Any]:
    """Compress repeated command/tool trajectories into reusable parameterized primitives.

    Reads trajectories from the ``trajectories`` argument and/or
    ``<repo_root>/.ops/trajectories.jsonl`` and ``<repo_root>/.ops/cognitive_traces.jsonl``,
    extracts DreamCoder-style parameterized abstractions with ``count >= min_occurrences``,
    atomically persists them to ``<repo_root>/.ops/octopus_tools/compressed_primitives.json``,
    and emits capability ledger events when ``emit_ledger=True``.
    """
    root = Path(repo_root).expanduser().resolve()
    exec_id = execution_id.strip() if isinstance(execution_id, str) and execution_id.strip() else f"exec_{uuid.uuid4().hex[:16]}"

    raw_rows: list[Mapping[str, Any]] = []
    if trajectories is not None:
        for item in trajectories:
            if isinstance(item, Mapping):
                raw_rows.append(item)

    ops_dir = root / ".ops"
    raw_rows.extend(_read_jsonl_rows(ops_dir / "trajectories.jsonl"))
    raw_rows.extend(_read_jsonl_rows(ops_dir / "cognitive_traces.jsonl"))

    sequences = _extract_trajectory_sequences(raw_rows)
    primitives = _extract_compressed_primitives(sequences, min_occurrences=min_occurrences)

    primitive_count = len(primitives)
    trajectories_analyzed = len(sequences)
    tokens_saved_est = int(sum(p["tokens_saved_est"] for p in primitives))
    ms_saved = round(float(sum(p["ms_saved"] for p in primitives)), 2)
    effective = primitive_count > 0

    out_path = ops_dir / "octopus_tools" / "compressed_primitives.json"
    out_path.parent.mkdir(parents=True, exist_ok=True)
    atomic_write_json(
        out_path,
        {
            "organ": "library_compressor",
            "schema_version": "1.0",
            "execution_id": exec_id,
            "min_occurrences": max(2, int(min_occurrences)),
            "trajectories_analyzed": trajectories_analyzed,
            "primitive_count": primitive_count,
            "tokens_saved_est": tokens_saved_est,
            "ms_saved": ms_saved,
            "primitives": primitives,
        },
    )

    if emit_ledger:
        detail = {
            "tokens_saved_est": tokens_saved_est,
            "ms_saved": ms_saved,
            "primitive_count": primitive_count,
            "trajectories_analyzed": trajectories_analyzed,
        }
        _emit_organ_ledger_event(
            root,
            stage="invoked",
            execution_id=exec_id,
            detail=detail,
        )
        if effective:
            _emit_organ_ledger_event(
                root,
                stage="effective",
                execution_id=exec_id,
                detail=detail,
            )

    return {
        "organ": "library_compressor",
        "primitives": primitives,
        "primitive_count": primitive_count,
        "trajectories_analyzed": trajectories_analyzed,
        "persisted_path": str(out_path),
        "tokens_saved_est": tokens_saved_est,
        "ms_saved": ms_saved,
        "effective": effective,
    }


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
