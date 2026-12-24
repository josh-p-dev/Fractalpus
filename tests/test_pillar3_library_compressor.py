"""Tests for Pillar 3 LibraryCompressor (D16: determinism, op casing, atomic writes)."""

from __future__ import annotations

import json
import time
from pathlib import Path

from fractalpus.invention_synthesizer import ASTNode
from fractalpus.library_compressor import (
    LibraryCompressor,
    normalize_ast_op,
    primitive_from_dict,
    save_primitives,
)
from fractalpus.proof_carrying_capsules import _eval_ast_sandboxed


def _shared_kernel(var_name: str, offset: int) -> ASTNode:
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


def _sample_corpus() -> list[ASTNode]:
    return [
        ASTNode("SUB", (_shared_kernel("x", 3), ASTNode("CONST", (1,)))),
        ASTNode("MOD", (_shared_kernel("y", 7), ASTNode("CONST", (5,)))),
        ASTNode(
            "ADD",
            (
                ASTNode("MUL", (_shared_kernel("z", 9), ASTNode("CONST", (3,)))),
                ASTNode("CONST", (2,)),
            ),
        ),
    ]


def test_deterministic_content_hash_ids_and_dedup() -> None:
    compressor = LibraryCompressor(min_utility=1.5, max_primitives=8, max_arity=4)
    corpus = _sample_corpus()

    prims_a, report_a = compressor.compress_corpus(
        corpus, source_ids=["cap_1", "cap_2", "cap_3"]
    )
    prims_b, report_b = compressor.compress_corpus(
        corpus, source_ids=["cap_1", "cap_2", "cap_3"]
    )

    assert len(prims_a) >= 1
    assert [p.primitive_id for p in prims_a] == [p.primitive_id for p in prims_b]
    assert [p.certificate_sha256 for p in prims_a] == [
        p.certificate_sha256 for p in prims_b
    ]
    assert report_a.primitive_ids == report_b.primitive_ids
    # Content-hash format: prim_<16 hex chars>
    for prim in prims_a:
        assert prim.primitive_id.startswith("prim_")
        assert len(prim.primitive_id) == len("prim_") + 16
    # Deduplicated IDs
    assert len({p.primitive_id for p in prims_a}) == len(prims_a)


def test_ast_op_casing_normalization_matches_sandbox() -> None:
    assert normalize_ast_op("ADD") == "add"
    assert normalize_ast_op("add") == "add"
    assert normalize_ast_op("  Mul ") == "mul"
    assert normalize_ast_op("VAR") == normalize_ast_op("var") == "var"

    compressor = LibraryCompressor(min_utility=1.5, max_primitives=8, max_arity=4)
    prims, _ = compressor.compress_corpus(
        _sample_corpus(), source_ids=["cap_1", "cap_2", "cap_3"]
    )
    assert len(prims) >= 1
    prim = prims[0]

    env = {f"_hole_{i}": float(i + 2) for i in range(prim.arity)}
    result = _eval_ast_sandboxed(
        prim.body,
        env,
        max_steps=100,
        deadline_ns=time.perf_counter_ns() + 50_000_000,
    )
    assert isinstance(result, float)


def test_atomic_save_primitives_roundtrip(tmp_path: Path) -> None:
    compressor = LibraryCompressor(min_utility=1.5, max_primitives=8, max_arity=4)
    prims, _ = compressor.compress_corpus(
        _sample_corpus(), source_ids=["cap_1", "cap_2", "cap_3"]
    )
    assert len(prims) >= 1

    out_path = tmp_path / "primitives.json"
    save_primitives(out_path, prims)

    assert out_path.exists()
    leftover_tmps = list(tmp_path.glob("*.tmp"))
    assert leftover_tmps == []

    loaded_raw = json.loads(out_path.read_text(encoding="utf-8"))
    assert isinstance(loaded_raw, list)
    loaded = [primitive_from_dict(item) for item in loaded_raw]
    assert [p.primitive_id for p in loaded] == [p.primitive_id for p in prims]
    assert [p.certificate_sha256 for p in loaded] == [
        p.certificate_sha256 for p in prims
    ]
