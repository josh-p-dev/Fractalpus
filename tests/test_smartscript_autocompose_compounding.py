"""Behavioral tests for auto_composer and cross_project_compounding hardening."""

from __future__ import annotations

import graphlib
import math
from pathlib import Path

import pytest

from fractalpus.smartscripts import cross_project_compounding
from fractalpus.smartscripts.auto_composer import (
    _topo_layers_from_nodes,
    compose_motifs_to_smartscript_v2,
    crystallize_composition,
    load_crystallized_composition,
    seal_smartscript_manifest,
    synthesize_jev_question_pack,
    verify_smartscript_manifest_seal,
)
from fractalpus.smartscripts.cross_project_compounding import (
    CompoundingError,
    _atomic_write_json,
    compute_sha256_digest,
    execute_transferred_packs,
    export_compounding_bundle,
    import_compounding_bundle,
    measure_compounding_delta,
    verify_bundle_integrity,
)
from fractalpus.smartscripts.port_graph import PLAN_SCHEMA_VERSION

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_consent_receipt(
    *,
    source_repo_name: str,
    target_repo: str,
    pack_sha256: str,
) -> dict[str, object]:
    phrase = f"I CONSENT TO SHARE SMARTSCRIPTS FROM {source_repo_name} TO {target_repo}"
    return {
        "source_repo_name": source_repo_name,
        "target_repo": target_repo,
        "pack_sha256": pack_sha256,
        "preview_shown": True,
        "bucket_a_redacted": True,
        "typed_phrase": phrase,
    }


def _valid_raw_composition() -> dict[str, object]:
    return {
        "schema_version": PLAN_SCHEMA_VERSION,
        "strategy": "s0_deterministic",
        "goal_outputs": ["MarkdownBrief"],
        "available_inputs": ["GitState"],
        "unsatisfied_outputs": [],
        "layers": [["step_a"], ["step_b", "step_c"], ["step_d"]],
        "nodes": [
            {
                "node_id": "step_a",
                "pack_id": "pack_a",
                "layer": 0,
                "estimated_cost_usd": 0.0,
                "estimated_latency_ms": 10.0,
            },
            {
                "node_id": "step_b",
                "pack_id": "pack_b",
                "layer": 1,
                "estimated_cost_usd": 0.0,
                "estimated_latency_ms": 15.0,
            },
            {
                "node_id": "step_c",
                "pack_id": "pack_c",
                "layer": 1,
                "estimated_cost_usd": 0.0,
                "estimated_latency_ms": 20.0,
            },
            {
                "node_id": "step_d",
                "pack_id": "pack_d",
                "layer": 2,
                "estimated_cost_usd": 0.0,
                "estimated_latency_ms": 5.0,
            },
        ],
        "edges": [
            {"from_node": "step_a", "to_node": "step_b", "port": "out"},
            {"from_node": "step_a", "to_node": "step_c", "port": "out"},
            {"from_node": "step_b", "to_node": "step_d", "port": "in_b"},
            {"from_node": "step_c", "to_node": "step_d", "port": "in_c"},
        ],
        "estimated_cost_usd": 0.0,
        "estimated_latency_ms": 50.0,
        "solve_ms": 1.0,
    }


def _build_minimal_bundle(pack_id: str = "alpha-pack") -> dict[str, object]:
    pack: dict[str, object] = {
        "schema_version": "smartscript.v2",
        "pack_id": pack_id,
        "status": "graduated",
        "action": "echo",
        "message": "hello-compounding",
    }
    pack_sha = compute_sha256_digest(pack)
    bundle: dict[str, object] = {
        "schema_version": cross_project_compounding.TRANSFER_SCHEMA_VERSION,
        "created_at": "2026-01-01T00:00:00+00:00",
        "source_label": "src-repo",
        "pack_count": 1,
        "sanitization_summary": {"secrets_redacted": 0, "paths_normalized": 0},
        "packs": [
            {
                "pack_id": pack_id,
                "sha256": pack_sha,
                "sanitization": {"secrets_redacted": 0, "paths_normalized": 0},
                "pack": pack,
            }
        ],
    }
    bundle["manifest_sha256"] = compute_sha256_digest(
        {k: v for k, v in bundle.items() if k != "manifest_sha256"}
    )
    return bundle


# ---------------------------------------------------------------------------
# 1. auto_composer tests
# ---------------------------------------------------------------------------


def test_topo_layers_valid_diamond_dag() -> None:
    nodes = [
        {"id": "d", "depends_on": ["b", "c"]},
        {"id": "b", "depends_on": ["a"]},
        {"id": "c", "depends_on": ["a"]},
        {"id": "a", "depends_on": []},
    ]
    layers = _topo_layers_from_nodes(nodes)
    assert [[n["id"] for n in layer] for layer in layers] == [["a"], ["b", "c"], ["d"]]


@pytest.mark.parametrize(
    "bad_nodes",
    [
        ["not-a-mapping"],
        [{"depends_on": []}],
        [{"id": "a", "depends_on": []}, {"id": "a", "depends_on": []}],
        [{"id": "a", "depends_on": ["missing"]}],
        [{"id": "a", "depends_on": "not-a-sequence"}],
    ],
    ids=[
        "non_mapping_node",
        "missing_node_id",
        "duplicate_node_id",
        "unknown_dependency",
        "non_sequence_depends_on",
    ],
)
def test_topo_layers_rejects_invalid_inputs(bad_nodes: list[object]) -> None:
    with pytest.raises((ValueError, TypeError)):
        _topo_layers_from_nodes(bad_nodes)  # type: ignore[arg-type]


def test_topo_layers_rejects_cycle() -> None:
    nodes = [
        {"id": "a", "depends_on": ["b"]},
        {"id": "b", "depends_on": ["a"]},
    ]
    with pytest.raises(graphlib.CycleError):
        _topo_layers_from_nodes(nodes)


def test_seal_and_verify_smartscript_manifest_roundtrip() -> None:
    manifest = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "id": "roundtrip-test",
        "steps": [{"id": "s1", "depends_on": []}],
    }
    sealed = seal_smartscript_manifest(manifest)
    assert isinstance(sealed.get("content_sha256"), str)
    assert verify_smartscript_manifest_seal(sealed) is True

    tampered = dict(sealed)
    tampered["id"] = "roundtrip-tampered"
    assert verify_smartscript_manifest_seal(tampered) is False


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf")])
def test_seal_smartscript_manifest_rejects_non_finite_floats(bad_value: float) -> None:
    manifest = {
        "schema_version": PLAN_SCHEMA_VERSION,
        "id": "non-finite",
        "score": bad_value,
    }
    with pytest.raises(ValueError):
        seal_smartscript_manifest(manifest)


def test_crystallize_and_load_composition_roundtrip(tmp_path: Path) -> None:
    raw = _valid_raw_composition()
    out_path = crystallize_composition(raw, "diamond-demo", store_dir=tmp_path)
    assert out_path.is_file()

    loaded = load_crystallized_composition("diamond-demo", store_dir=tmp_path)
    assert loaded["id"] == "diamond-demo"
    assert verify_smartscript_manifest_seal(loaded) is True


def test_crystallize_composition_rejects_non_mapping_node_and_edge(tmp_path: Path) -> None:
    bad_node = _valid_raw_composition()
    bad_node["nodes"] = ["not-a-dict"]  # type: ignore[assignment]
    with pytest.raises((ValueError, TypeError)):
        crystallize_composition(bad_node, "bad-node", store_dir=tmp_path)

    bad_edge = _valid_raw_composition()
    bad_edge["edges"] = ["not-a-dict"]  # type: ignore[assignment]
    with pytest.raises((ValueError, TypeError)):
        crystallize_composition(bad_edge, "bad-edge", store_dir=tmp_path)


@pytest.mark.parametrize(
    ("field", "bad_value"),
    [
        ("estimated_cost_usd", float("nan")),
        ("estimated_cost_usd", float("inf")),
        ("estimated_latency_ms", float("nan")),
        ("estimated_latency_ms", float("inf")),
    ],
)
def test_crystallize_composition_rejects_non_finite_estimates(
    tmp_path: Path,
    field: str,
    bad_value: float,
) -> None:
    raw = _valid_raw_composition()
    nodes = [dict(n) for n in raw["nodes"]]  # type: ignore[union-attr]
    nodes[0][field] = bad_value
    raw["nodes"] = nodes
    with pytest.raises(ValueError):
        crystallize_composition(raw, "bad-estimate", store_dir=tmp_path)


def test_crystallize_composition_rejects_unknown_edge_endpoint(tmp_path: Path) -> None:
    raw = _valid_raw_composition()
    edges = list(raw["edges"])  # type: ignore[arg-type]
    edges.append({"from_node": "step_a", "to_node": "ghost_node", "port": "out"})
    raw["edges"] = edges
    with pytest.raises(ValueError):
        crystallize_composition(raw, "unknown-endpoint", store_dir=tmp_path)


@pytest.mark.parametrize(
    "kwargs",
    [
        {"mad_confidence_min": float("nan")},
        {"mad_confidence_min": float("inf")},
        {"mad_confidence_min": 0.1},
        {"pilot_prevalence": float("nan")},
    ],
    ids=["mad_nan", "mad_inf", "mad_below_min", "prevalence_nan"],
)
def test_synthesize_jev_question_pack_rejects_invalid_floats(kwargs: dict[str, float]) -> None:
    with pytest.raises(ValueError):
        synthesize_jev_question_pack("Verify patch safety", offline=True, **kwargs)


def test_compose_motifs_to_smartscript_v2_rejects_non_mapping_item() -> None:
    with pytest.raises((ValueError, TypeError)):
        compose_motifs_to_smartscript_v2(["not-a-mapping"])  # type: ignore[list-item]


# ---------------------------------------------------------------------------
# 2. cross_project_compounding tests
# ---------------------------------------------------------------------------


def test_cross_project_compounding_end_to_end(tmp_path: Path) -> None:
    source_repo = tmp_path / "source-repo"
    target_repo = tmp_path / "target-repo"
    source_repo.mkdir()
    target_repo.mkdir()

    raw_pack = {
        "schema_version": "smartscript.v2",
        "pack_id": "echo-pack",
        "status": "graduated",
        "action": "echo",
        "message": "compounded-ok",
    }

    # Compute the exact manifest_sha256 by running a dry export without consent first
    # to simulate previewing before obtaining verbatim human consent.
    expected_sanitized = dict(raw_pack)
    created_at_holder: list[str] = []
    orig_utc = cross_project_compounding._utc_now_iso

    def _fixed_utc() -> str:
        ts = "2026-01-01T00:00:00+00:00"
        created_at_holder.append(ts)
        return ts

    cross_project_compounding._utc_now_iso = _fixed_utc
    try:
        preview_bundle = {
            "schema_version": cross_project_compounding.TRANSFER_SCHEMA_VERSION,
            "created_at": _fixed_utc(),
            "source_label": "source-repo",
            "pack_count": 1,
            "sanitization_summary": {"secrets_redacted": 0, "paths_normalized": 0},
            "packs": [
                {
                    "pack_id": "echo-pack",
                    "sha256": compute_sha256_digest(expected_sanitized),
                    "sanitization": {"secrets_redacted": 0, "paths_normalized": 0},
                    "pack": expected_sanitized,
                }
            ],
        }
        expected_manifest_sha = compute_sha256_digest(preview_bundle)
        consent = _make_consent_receipt(
            source_repo_name="source-repo",
            target_repo="target-repo",
            pack_sha256=expected_manifest_sha,
        )
        bundle_path = tmp_path / "bundle.json"
        bundle = export_compounding_bundle(
            source_repo,
            output_path=bundle_path,
            packs=[raw_pack],
            source_label="source-repo",
            target_repo="target-repo",
            consent_receipt=consent,
        )
    finally:
        cross_project_compounding._utc_now_iso = orig_utc

    assert bundle_path.is_file()
    verified = verify_bundle_integrity(bundle, strict=True)
    assert verified["ok"] is True
    assert verified["verified_pack_ids"] == ["echo-pack"]

    imported = import_compounding_bundle(bundle_path, target_repo)
    assert imported["ok"] is True
    assert imported["imported_pack_ids"] == ["echo-pack"]

    executed = execute_transferred_packs(target_repo, pack_ids=["echo-pack"])
    assert executed["ok"] is True
    assert executed["executed_count"] == 1
    assert executed["zero_dollar_hits"] == 1

    delta = measure_compounding_delta(
        {"total_count": 1, "zero_dollar_hits": 0, "wall_ms": 1000.0, "tokens": 2000},
        executed,
    )
    assert delta["zero_dollar_hit_ratio_after"] == 1.0
    assert delta["tokens_saved"] == 2000
    assert math.isfinite(delta["speedup_factor"])


def test_verify_bundle_integrity_rejects_tampered_manifest_sha() -> None:
    bundle = _build_minimal_bundle()
    bundle["manifest_sha256"] = "0" * 64
    res = verify_bundle_integrity(bundle, strict=False)
    assert res["ok"] is False
    assert any("manifest_sha256_mismatch" in e for e in res["errors"])


def test_verify_bundle_integrity_rejects_tampered_pack_payload() -> None:
    bundle = _build_minimal_bundle()
    entries = bundle["packs"]
    assert isinstance(entries, list)
    entries[0]["pack"]["message"] = "tampered"
    bundle["manifest_sha256"] = compute_sha256_digest(
        {k: v for k, v in bundle.items() if k != "manifest_sha256"}
    )
    res = verify_bundle_integrity(bundle, strict=False)
    assert res["ok"] is False
    assert any("pack_sha256_mismatch" in e for e in res["errors"])


def test_verify_bundle_integrity_rejects_pack_id_mismatch() -> None:
    bundle = _build_minimal_bundle("alpha-pack")
    entries = bundle["packs"]
    assert isinstance(entries, list)
    entries[0]["pack_id"] = "other-pack"
    bundle["manifest_sha256"] = compute_sha256_digest(
        {k: v for k, v in bundle.items() if k != "manifest_sha256"}
    )
    res = verify_bundle_integrity(bundle, strict=False)
    assert res["ok"] is False
    assert any("pack_id_mismatch" in e for e in res["errors"])


def test_verify_bundle_integrity_rejects_invalid_sanitization_summary() -> None:
    bundle = _build_minimal_bundle()
    bundle["sanitization_summary"] = "not-a-mapping"
    bundle["manifest_sha256"] = compute_sha256_digest(
        {k: v for k, v in bundle.items() if k != "manifest_sha256"}
    )
    res = verify_bundle_integrity(bundle, strict=False)
    assert res["ok"] is False
    assert any("sanitization_summary" in e for e in res["errors"])


def test_verify_bundle_integrity_rejects_unsafe_pack_id() -> None:
    bundle = _build_minimal_bundle("../escape")
    res = verify_bundle_integrity(bundle, strict=False)
    assert res["ok"] is False
    assert any("unsafe_pack_id" in e for e in res["errors"])


@pytest.mark.parametrize(
    ("baseline", "execution_result", "usd_rate"),
    [
        ({"wall_ms": float("nan")}, {"executed_count": 1, "zero_dollar_hits": 1}, 0.003),
        ({"wall_ms": float("inf")}, {"executed_count": 1, "zero_dollar_hits": 1}, 0.003),
        ({"tokens": True}, {"executed_count": 1, "zero_dollar_hits": 1}, 0.003),
        ({"wall_ms": 100.0}, {"executed_count": 1, "zero_dollar_hits": 1}, float("nan")),
        ({"wall_ms": 100.0}, {"executed_count": 1, "zero_dollar_hits": 1}, True),
    ],
)
def test_measure_compounding_delta_rejects_invalid_numbers(
    baseline: dict[str, object],
    execution_result: dict[str, object],
    usd_rate: object,
) -> None:
    with pytest.raises(CompoundingError):
        measure_compounding_delta(
            baseline,
            execution_result,
            usd_per_1k_tokens=usd_rate,  # type: ignore[arg-type]
        )


def test_execute_transferred_packs_rejects_non_mapping_outcome(tmp_path: Path) -> None:
    target_repo = tmp_path / "target-repo"
    bundle = _build_minimal_bundle("bad-runner-pack")
    import_compounding_bundle(bundle, target_repo)

    with pytest.raises(CompoundingError):
        execute_transferred_packs(
            target_repo,
            pack_ids=["bad-runner-pack"],
            step_runner=lambda _pack, _root: "not-a-mapping",  # type: ignore[return-value]
        )


@pytest.mark.parametrize("bad_value", [float("nan"), float("inf")])
def test_atomic_write_json_rejects_non_finite_floats(tmp_path: Path, bad_value: float) -> None:
    out = tmp_path / "non_finite.json"
    with pytest.raises(ValueError):
        _atomic_write_json(out, {"value": bad_value})
