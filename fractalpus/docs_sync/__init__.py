"""3-Gear Living Docs synchronization package (S0 facts, S1 Jev gate, S2 DeepSeek repair)."""

from __future__ import annotations

from fractalpus.docs_sync.pipeline import run_living_docs_pipeline
from fractalpus.docs_sync.s0_facts import extract_s0_bundle
from fractalpus.docs_sync.s1_jev_gate import evaluate_docs_semantic_truth
from fractalpus.docs_sync.s2_deepseek_repair import repair_semantic_doc_drift

__all__ = [
    "extract_s0_bundle",
    "evaluate_docs_semantic_truth",
    "repair_semantic_doc_drift",
    "run_living_docs_pipeline",
]
