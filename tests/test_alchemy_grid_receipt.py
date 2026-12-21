"""Deterministic tests for AlchemyGrid reproducibility & evaluator-separation receipt."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from benchmarks.alchemy_grid import (  # noqa: E402
    build_reproducibility_receipt,
    generate_world,
)


def test_receipt_determinism() -> None:
    world_a = generate_world(42)
    world_b = generate_world(42)
    receipt_a = build_reproducibility_receipt(world_a)
    receipt_b = build_reproducibility_receipt(world_b)

    assert receipt_a == receipt_b
    assert receipt_a["world_seed"] == 42
    assert len(receipt_a["public_behavior_sha256"]) == 64
    assert len(receipt_a["sealed_mechanism_sha256"]) == 64


def test_receipt_seed_sensitivity() -> None:
    receipt_42 = build_reproducibility_receipt(generate_world(42))
    receipt_99 = build_reproducibility_receipt(generate_world(99))

    assert receipt_42["world_seed"] != receipt_99["world_seed"]
    assert receipt_42["public_behavior_sha256"] != receipt_99["public_behavior_sha256"]
    assert receipt_42["sealed_mechanism_sha256"] != receipt_99["sealed_mechanism_sha256"]


def test_receipt_evaluator_separation() -> None:
    receipt = build_reproducibility_receipt(generate_world(7))
    sep = receipt["evaluator_separation"]

    assert receipt["public_behavior_sha256"] != receipt["sealed_mechanism_sha256"]
    assert sep["separated"] is True
    assert sep["digests_separated"] is True
    assert sep["leaked_attrs"] == []
    assert sep["leaked_public_keys"] == []
    assert sep["oracle_ok"] is True
    assert sep["read_only"] is True


def test_receipt_json_serializable() -> None:
    receipt = build_reproducibility_receipt(generate_world(123))
    encoded = json.dumps(receipt, sort_keys=True)
    decoded = json.loads(encoded)

    assert decoded == receipt
