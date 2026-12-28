"""Behavioral contract tests for Two-Layer TemporalConstitutionV2 in docs/DOCTRINE.json."""

from __future__ import annotations

import json
import re
from datetime import datetime, timedelta, timezone
from pathlib import Path

from fractalpus.doctrine.loader import load_doctrine_registry

REPO_ROOT = Path(__file__).resolve().parent.parent
DOCTRINE_JSON = REPO_ROOT / "docs" / "DOCTRINE.json"
DOCTRINE_MD = REPO_ROOT / "docs" / "DOCTRINE.md"

FORBIDDEN_LAYER1_SUBSTRINGS = (
    "jev-1.16.0",
    "jev",
    "deepseek",
    "gemini",
    "gpt",
    "claude",
    "opus",
    "sonnet",
    "haiku",
    "openai",
    "anthropic",
    "1m-token",
    "1000000",
    "128k",
    "smartscriptagenticengine",
    "openrouter",
)
FORBIDDEN_LAYER1_WORD_PATTERNS = (
    re.compile(r"\b1m\b", re.IGNORECASE),
    re.compile(r"\bblood\b", re.IGNORECASE),
    re.compile(r"\bpython\b", re.IGNORECASE),
    re.compile(r"\d+\s*ms\b", re.IGNORECASE),
)

REQUIRED_AXIOM_KEYS = {
    "schema_version",
    "axiom_id",
    "slug",
    "title",
    "end_ux_invariant",
    "generator_reasoning",
    "armor_anti_flattening_modes",
    "authority",
    "status",
    "created_utc",
}
REQUIRED_BINDING_KEYS = {
    "schema_version",
    "binding_id",
    "implements_axioms",
    "target_organs",
    "current_mechanism",
    "assumed_substrate_constraints",
    "last_verified_substrate",
    "supersession_triggers",
    "reason_and_expiry",
    "risk_tier",
    "auto_apply_eligible",
}


def _load_raw() -> dict:
    return json.loads(DOCTRINE_JSON.read_text(encoding="utf-8"))


def _parse_utc(value: str) -> datetime:
    dt = datetime.fromisoformat(value.replace("Z", "+00:00"))
    assert dt.tzinfo is not None, f"Timestamp must be timezone-aware: {value}"
    return dt.astimezone(timezone.utc)


def test_backward_compatible_doctrine_registry_loader() -> None:
    registry = load_doctrine_registry(DOCTRINE_JSON)
    assert registry.schema_version == "DoctrineRegistryV1"
    assert len(registry.principles) == 16


def test_layer1_axioms_are_timeless_and_substrate_free() -> None:
    data = _load_raw()
    assert data["temporal_constitution_version"] == "TemporalConstitutionV2"

    axioms = data["axioms"]
    assert isinstance(axioms, list) and len(axioms) == 16

    seen_ids: set[str] = set()
    for idx, axiom in enumerate(axioms):
        missing = REQUIRED_AXIOM_KEYS - set(axiom.keys())
        assert not missing, f"Axiom[{idx}] missing keys: {sorted(missing)}"
        assert axiom["schema_version"] == "ConstitutionalAxiomV2"

        ax_id = axiom["axiom_id"]
        assert ax_id.startswith("AX-"), f"Unexpected axiom_id: {ax_id}"
        assert ax_id not in seen_ids, f"Duplicate axiom_id: {ax_id}"
        seen_ids.add(ax_id)

        assert axiom["authority"] == "founder_anchored"
        assert axiom["status"] == "active"
        assert isinstance(axiom["armor_anti_flattening_modes"], list)
        assert len(axiom["armor_anti_flattening_modes"]) >= 1

        # Strict Layer 1 substrate-independence check across all prose fields
        prose_blobs = [
            axiom["slug"],
            axiom["title"],
            axiom["end_ux_invariant"],
            axiom["generator_reasoning"],
            *axiom["armor_anti_flattening_modes"],
        ]
        combined = " ".join(prose_blobs)
        lowered = combined.lower()
        for token in FORBIDDEN_LAYER1_SUBSTRINGS:
            assert token not in lowered, f"Forbidden Layer 1 token {token!r} in {ax_id}"
        for pattern in FORBIDDEN_LAYER1_WORD_PATTERNS:
            assert not pattern.search(combined), f"Forbidden Layer 1 pattern {pattern.pattern!r} in {ax_id}"


def test_layer2_mechanism_bindings_contract_and_expiry() -> None:
    data = _load_raw()
    axiom_ids = {ax["axiom_id"] for ax in data["axioms"]}
    bindings = data["mechanism_bindings"]
    assert isinstance(bindings, list) and len(bindings) >= 4

    seen_bindings: set[str] = set()
    for idx, binding in enumerate(bindings):
        missing = REQUIRED_BINDING_KEYS - set(binding.keys())
        assert not missing, f"Binding[{idx}] missing keys: {sorted(missing)}"
        assert binding["schema_version"] == "MechanismBindingV2"

        bind_id = binding["binding_id"]
        assert bind_id.startswith("BIND-"), f"Unexpected binding_id: {bind_id}"
        assert bind_id not in seen_bindings, f"Duplicate binding_id: {bind_id}"
        seen_bindings.add(bind_id)

        impl = binding["implements_axioms"]
        assert isinstance(impl, list) and len(impl) >= 1
        unknown = [ax_id for ax_id in impl if ax_id not in axiom_ids]
        assert not unknown, f"{bind_id} references unknown axioms: {unknown}"

        constraints = binding["assumed_substrate_constraints"]
        assert isinstance(constraints, list) and len(constraints) >= 1
        for constraint in constraints:
            for key in ("constraint_id", "metric", "assumption", "why_it_matters"):
                assert isinstance(constraint.get(key), str) and constraint[key].strip()

        triggers = binding["supersession_triggers"]
        assert isinstance(triggers, list) and len(triggers) >= 1
        for trigger in triggers:
            for key in ("trigger_id", "metric", "operator", "action_hint"):
                assert isinstance(trigger.get(key), str) and trigger[key].strip()

        verified_utc = _parse_utc(binding["last_verified_substrate"]["verified_utc"])
        hard_expiry_utc = _parse_utc(binding["reason_and_expiry"]["hard_expiry_utc"])
        assert hard_expiry_utc > verified_utc, f"{bind_id} hard_expiry_utc must be after verified_utc"
        assert hard_expiry_utc <= verified_utc + timedelta(days=90), (
            f"{bind_id} hard_expiry_utc exceeds 90 days after verified_utc"
        )

        assert binding["risk_tier"] in {"low", "medium", "high"}
        assert isinstance(binding["auto_apply_eligible"], bool)


def test_doctrine_md_documents_both_layers_and_all_ids() -> None:
    data = _load_raw()
    md_text = DOCTRINE_MD.read_text(encoding="utf-8")

    assert "TemporalConstitutionV2" in md_text
    assert "Layer 1" in md_text and "Axioms" in md_text
    assert "Layer 2" in md_text and "Mechanism Bindings" in md_text

    for axiom in data["axioms"]:
        assert axiom["axiom_id"] in md_text, f"Missing {axiom['axiom_id']} in DOCTRINE.md"
    for binding in data["mechanism_bindings"]:
        assert binding["binding_id"] in md_text, f"Missing {binding['binding_id']} in DOCTRINE.md"
