"""Behavioral tests for constitution_kernel and auto_composer modules."""
from __future__ import annotations

import graphlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import auto_composer, constitution_kernel
from fractalpus.smartscripts.auto_composer import (
    _validate_manifest_dag,
    _validate_save_slug,
    compose_goal,
    crystallize_composition,
    infer_goal_ports,
    load_crystallized_composition,
    seal_smartscript_manifest,
    verify_smartscript_manifest_seal,
)
from fractalpus.smartscripts.constitution_kernel import (
    DEPOT_AVAILABLE,
    ConstitutionError,
    ConstitutionReviewSmartScript,
    FractalpusConstitutionKernel,
    _ignored_bypasses,
    run_constitution_evolve,
    scan_artifact_findings,
)
from fractalpus.smartscripts.port_graph import PLAN_SCHEMA_VERSION


def _valid_manifest() -> dict[str, Any]:
    return {
        "schema_version": PLAN_SCHEMA_VERSION,
        "id": "demo-plan",
        "name": "demo-plan",
        "steps": [
            {"id": "step_a", "pack_id": "pack-a", "depends_on": []},
            {"id": "step_b", "pack_id": "pack-b", "depends_on": ["step_a"]},
        ],
        "edges": [{"from_node": "step_a", "to_node": "step_b", "port": "out"}],
        "layers": [["step_a"], ["step_b"]],
    }


# ---------------------------------------------------------------------------
# constitution_kernel
# ---------------------------------------------------------------------------


class TestConstitutionKernel:
    def test_scan_artifact_findings_quoted_mock_tautology(self) -> None:
        snippet = 'mock_fn.return_value = "ok"\nassert mock_fn() == "ok"\n'
        findings = scan_artifact_findings(snippet, file_label="test_sample.py")
        assert any(f.get("mode") == "mock_tautology_test" for f in findings)
        assert any(f.get("ref") == "test_sample.py:1" for f in findings)

    def test_scan_artifact_findings_clean_text(self) -> None:
        findings = scan_artifact_findings("def add(a: int, b: int) -> int:\n    return a + b\n")
        assert isinstance(findings, list)
        assert not any(f.get("mode") == "mock_tautology_test" for f in findings)

    def test_ignored_bypasses_detects_tokens(self) -> None:
        hits = _ignored_bypasses(
            "code  # allow-adhoc\n",
            env={"FRACTALPUS_ALLOW_ADHOC": "1", "SMARTSCRIPT_ALLOW_ADHOC": "1"},
        )
        assert "# allow-adhoc" in hits
        assert "FRACTALPUS_ALLOW_ADHOC=1" in hits
        assert "SMARTSCRIPT_ALLOW_ADHOC=1" in hits

    def test_ignored_bypasses_clean_inputs(self) -> None:
        assert _ignored_bypasses("plain code", env={}) == []

    def test_review_smartscript_run_rejects_non_mapping_ctx(self) -> None:
        script = ConstitutionReviewSmartScript()
        with pytest.raises(TypeError, match="ctx must be a mapping"):
            script.run("not-a-mapping")  # type: ignore[arg-type]

    def test_review_smartscript_run_rejects_non_mapping_inputs(self) -> None:
        script = ConstitutionReviewSmartScript()
        with pytest.raises(TypeError, match=r"ctx\['inputs'\] must be a mapping"):
            script.run({"inputs": ["bad"]})

    @pytest.mark.skipif(not DEPOT_AVAILABLE, reason="smartscript-depot not installed")
    def test_kernel_review_artifact_rejects_non_str_content(self, tmp_path: Path) -> None:
        kernel = FractalpusConstitutionKernel(repo_root=tmp_path)
        for bad in (None, 123, {"k": "v"}, ["a"]):
            with pytest.raises(TypeError, match="content must be a str"):
                kernel.review_artifact(bad)  # type: ignore[arg-type]

    @pytest.mark.skipif(not DEPOT_AVAILABLE, reason="smartscript-depot not installed")
    def test_run_constitution_evolve_malformed_json(self, tmp_path: Path) -> None:
        mp = tmp_path / constitution_kernel.DEFAULT_MANIFEST_REL
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text("{not valid json", encoding="utf-8")
        with pytest.raises(ConstitutionError, match="malformed substrate manifest"):
            run_constitution_evolve(tmp_path)

    @pytest.mark.skipif(not DEPOT_AVAILABLE, reason="smartscript-depot not installed")
    def test_run_constitution_evolve_non_object_manifest(self, tmp_path: Path) -> None:
        mp = tmp_path / constitution_kernel.DEFAULT_MANIFEST_REL
        mp.parent.mkdir(parents=True, exist_ok=True)
        mp.write_text(json.dumps(["not", "an", "object"]), encoding="utf-8")
        with pytest.raises(ConstitutionError, match="must be a JSON object"):
            run_constitution_evolve(tmp_path)


# ---------------------------------------------------------------------------
# auto_composer
# ---------------------------------------------------------------------------


class TestAutoComposer:
    @pytest.mark.parametrize(
        "slug",
        ["valid-slug", "valid_slug_123", "A1", "a" * 128],
    )
    def test_validate_save_slug_accepts_valid(self, slug: str) -> None:
        assert _validate_save_slug(slug) == slug

    @pytest.mark.parametrize(
        "bad_slug",
        ["", "   ", None, 42, "../escape", "a/b", "a\\b", "bad slug", "-leading-dash"],
    )
    def test_validate_save_slug_rejects_invalid(self, bad_slug: Any) -> None:
        with pytest.raises(ValueError):
            _validate_save_slug(bad_slug)

    def test_validate_manifest_dag_accepts_valid(self) -> None:
        _validate_manifest_dag(_valid_manifest())

    def test_validate_manifest_dag_rejects_non_mapping(self) -> None:
        with pytest.raises(ValueError, match="must be a mapping"):
            _validate_manifest_dag("not-a-mapping")  # type: ignore[arg-type]

    def test_validate_manifest_dag_rejects_wrong_schema_version(self) -> None:
        manifest = _valid_manifest()
        manifest["schema_version"] = "wrong.v99"
        with pytest.raises(ValueError, match="schema_version"):
            _validate_manifest_dag(manifest)

    def test_validate_manifest_dag_rejects_missing_or_non_list_steps(self) -> None:
        manifest = _valid_manifest()
        del manifest["steps"]
        with pytest.raises(ValueError, match="steps"):
            _validate_manifest_dag(manifest)
        manifest["steps"] = {"a": 1}
        with pytest.raises(ValueError, match="steps"):
            _validate_manifest_dag(manifest)

    def test_validate_manifest_dag_rejects_duplicate_ids(self) -> None:
        manifest = _valid_manifest()
        manifest["steps"] = [
            {"id": "dup", "depends_on": []},
            {"id": "dup", "depends_on": []},
        ]
        with pytest.raises(ValueError, match="Duplicate step id"):
            _validate_manifest_dag(manifest)

    def test_validate_manifest_dag_rejects_unknown_depends_on(self) -> None:
        manifest = _valid_manifest()
        manifest["steps"] = [{"id": "a", "depends_on": ["missing"]}]
        with pytest.raises(ValueError, match="unknown step"):
            _validate_manifest_dag(manifest)

    def test_validate_manifest_dag_rejects_cycle(self) -> None:
        manifest = _valid_manifest()
        manifest["steps"] = [
            {"id": "a", "depends_on": ["b"]},
            {"id": "b", "depends_on": ["a"]},
        ]
        with pytest.raises(graphlib.CycleError):
            _validate_manifest_dag(manifest)

    def test_seal_and_verify_smartscript_manifest(self) -> None:
        manifest = _valid_manifest()
        sealed = seal_smartscript_manifest(manifest)
        assert isinstance(sealed.get("content_sha256"), str)
        assert verify_smartscript_manifest_seal(sealed) is True

        tampered = dict(sealed)
        tampered["name"] = "tampered-name"
        assert verify_smartscript_manifest_seal(tampered) is False
        assert verify_smartscript_manifest_seal(manifest) is False
        assert verify_smartscript_manifest_seal("not-a-mapping") is False  # type: ignore[arg-type]

    def test_crystallize_and_load_round_trip_and_overwrite_refusal(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            auto_composer,
            "validate_manifest_via_ssdepot",
            lambda _m: {"calls_ssdepot": False, "ok": True, "errors": []},
        )
        manifest = _valid_manifest()
        saved = crystallize_composition(
            manifest,
            "my-composition",
            store_dir=tmp_path,
        )
        assert saved.is_file()
        loaded = load_crystallized_composition("my-composition", store_dir=tmp_path)
        assert loaded["id"] == "demo-plan"
        assert verify_smartscript_manifest_seal(loaded) is True

        with pytest.raises(FileExistsError):
            crystallize_composition(
                manifest,
                "my-composition",
                store_dir=tmp_path,
                overwrite=False,
            )

    def test_crystallize_composition_fail_closed_on_ssdepot_denial(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setattr(
            auto_composer,
            "validate_manifest_via_ssdepot",
            lambda _m: {"calls_ssdepot": True, "ok": False, "errors": ["bad"]},
        )
        with pytest.raises(ValueError, match="ssdepot manifest validation denied"):
            crystallize_composition(
                _valid_manifest(),
                "denied-plan",
                store_dir=tmp_path,
            )

    def test_infer_goal_ports_valid_goal(self, tmp_path: Path) -> None:
        outputs, inputs = infer_goal_ports(
            "generate a markdown security report from a git diff",
            [],
            repo_root=tmp_path,
        )
        assert isinstance(outputs, list)
        assert isinstance(inputs, list)
        assert "GitDiff" in inputs
        assert "SecurityReport" in outputs

    @pytest.mark.parametrize("goal", ["", "   ", "\t\n"])
    def test_compose_goal_empty_or_whitespace(self, goal: str) -> None:
        res = compose_goal(goal, use_jev=False, use_s2=False)
        assert res["ok"] is False
        assert res["error"] == "goal must not be empty"
