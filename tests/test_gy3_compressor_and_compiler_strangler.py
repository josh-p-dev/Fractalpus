"""GY-3 #9224: Strangler-fig extraction tests for lossless_handoff_compressor.py
and smartscripts/compiler.py helper cells.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.consolidation import lossless_handoff_compressor as lhc
from fractalpus.smartscripts import compiler as sc
from fractalpus.smartscripts._primitives import CompilationGateError
from fractalpus.strangler_cells import handoff_compressor_helpers as hch
from fractalpus.strangler_cells import smartscript_compiler_helpers as sch

REPO_ROOT = Path(__file__).resolve().parent.parent


def _loc(rel_path: str) -> int:
    return len((REPO_ROOT / rel_path).read_text(encoding="utf-8").splitlines())


class TestStructureAndCircularImports:
    def test_new_cells_under_800_loc(self) -> None:
        assert _loc("fractalpus/strangler_cells/handoff_compressor_helpers.py") < 800
        assert _loc("fractalpus/strangler_cells/smartscript_compiler_helpers.py") < 800

    def test_monoliths_reduced_below_original_sizes(self) -> None:
        assert _loc("fractalpus/consolidation/lossless_handoff_compressor.py") < 1600
        assert _loc("fractalpus/smartscripts/compiler.py") < 1650

    @pytest.mark.parametrize(
        "module_name",
        [
            "fractalpus.strangler_cells.handoff_compressor_helpers",
            "fractalpus.strangler_cells.smartscript_compiler_helpers",
            "fractalpus.consolidation.lossless_handoff_compressor",
            "fractalpus.smartscripts.compiler",
        ],
    )
    def test_standalone_import_no_cycle(self, module_name: str) -> None:
        proc = subprocess.run(
            [sys.executable, "-c", f"import {module_name}"],
            cwd=str(REPO_ROOT),
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"Failed importing {module_name}: {proc.stderr}"

    def test_monolith_reexports_match_cells(self) -> None:
        assert lhc.extract_irreducible_anchors is hch.extract_irreducible_anchors
        assert lhc.compute_anchor_digest is hch.compute_anchor_digest
        assert lhc.ANCHOR_CATEGORIES is hch.ANCHOR_CATEGORIES
        assert lhc._score_summary_line is hch._score_summary_line
        assert lhc._anchor_present_in_text is hch._anchor_present_in_text

        assert sc.validate_step_safety is sch.validate_step_safety
        assert sc.generate_script_source is sch.generate_script_source
        assert sc.default_fractalpus_version_compat is sch.default_fractalpus_version_compat
        assert sc._atomic_write_text is sch._atomic_write_text
        assert sc._parameterize_value_v2 is sch._parameterize_value_v2


class TestHandoffCompressorHelpers:
    def test_extract_all_seven_categories_and_uuid_masking(self) -> None:
        sample = "\n".join(
            [
                "Founder Ruling: Never drop irreducible anchors.",
                "Conversation: 12345678-1234-5678-1234-567812345678",
                "commit: deadbeef1234",
                "Tracking PR #9224 and Issue #9211",
                "Updated fractalpus/consolidation/lossless_handoff_compressor.py.",
                "pytest exit_code=0",
                "Tension: latency might be higher under cold cache.",
            ]
        )
        anchors = hch.extract_irreducible_anchors(sample)
        assert anchors["founder_rulings"]
        assert "12345678-1234-5678-1234-567812345678" in anchors["uuids"]
        assert "deadbeef1234" in anchors["commit_shas"]
        assert "#9211" in anchors["issue_pr_refs"]
        assert "#9224" in anchors["issue_pr_refs"]
        assert "fractalpus/consolidation/lossless_handoff_compressor.py" in anchors["file_paths"]
        assert "exit_code=0" in anchors["exit_codes"]
        assert anchors["tensions_and_hedges"]

    def test_compute_anchor_digest_deterministic(self) -> None:
        a1 = {"uuids": ["u1"], "commit_shas": ["abc1234"]}
        a2 = {"commit_shas": ["abc1234"], "uuids": ["u1"]}
        assert hch.compute_anchor_digest(a1) == hch.compute_anchor_digest(a2)

    def test_anchor_present_in_text_matching(self) -> None:
        hay = "commit abc12345 #42 exit_code=0 12345678-1234-5678-1234-567812345678"
        hay_low = hay.lower()
        assert hch._anchor_present_in_text("commit_shas", "ABC12345", hay, hay_low)
        assert hch._anchor_present_in_text("issue_pr_refs", "#42", hay, hay_low)
        assert not hch._anchor_present_in_text("issue_pr_refs", "#4", hay, hay_low)
        assert hch._anchor_present_in_text("exit_codes", "exit_code=0", hay, hay_low)
        assert not hch._anchor_present_in_text("exit_codes", "exit_code=1", hay, hay_low)

    def test_summary_line_scoring_filters_boilerplate(self) -> None:
        assert hch._score_summary_line("debug keepalive heartbeat tick") < 0
        assert hch._score_summary_line("## Decision: verified 42 tests passed") > 0

    def test_compress_and_verify_parity_through_monolith(self) -> None:
        payload = (
            "Founder Ruling: Keep 100% anchor fidelity.\n"
            "commit: cafebabe1234\n"
            "Issue #9224 exit_code=0\n"
            "Updated fractalpus/strangler_cells/handoff_compressor_helpers.py\n"
            "Caveat: needs live verification after merge.\n"
        )
        capsule = lhc.compress_handoff(payload, offline=True)
        res = lhc.verify_claim_preservation(payload, capsule, strict=True)
        assert res.passed is True
        assert res.digest_match is True
        assert res.missing_anchors == {}


class TestSmartScriptCompilerHelpers:
    def test_atomic_write_and_safe_read_json(self, tmp_path: Path) -> None:
        target = tmp_path / "sub" / "state.json"
        sch._atomic_write_text(target, '{"ok": true}\n')
        assert sch._safe_read_json_dict(target) == {"ok": True}
        assert sch._safe_read_json_dict(tmp_path / "missing.json") is None

    def test_validate_generated_script_ast_blocks_unsafe_code(self) -> None:
        sch._validate_generated_script_ast("x = 1 + 2\n")
        with pytest.raises(CompilationGateError):
            sch._validate_generated_script_ast("eval('1+1')\n")
        with pytest.raises(CompilationGateError):
            sch._validate_generated_script_ast("import ctypes\n")
        with pytest.raises(CompilationGateError):
            sch._validate_generated_script_ast("subprocess.run(['ls'], shell=True)\n")

    def test_primitive_validators_and_version_compat(self) -> None:
        assert sch._require_finite_float(1.5, "x", positive=True) == 1.5
        assert sch._require_non_neg_int(0, "n") == 0
        assert sch._require_non_empty_str("abc", "s") == "abc"
        with pytest.raises(ValueError):
            sch._require_finite_float(True, "x")
        with pytest.raises(ValueError):
            sch._require_non_neg_int(True, "n")
        with pytest.raises(ValueError):
            sch._require_non_empty_str("   ", "s")
        assert sch._parse_version_tuple("3.2.1-alpha") == (3, 2, 1)
        assert sch.default_fractalpus_version_compat("3.1.0").startswith(">=3.0.0,<")

    def test_validate_playbook_dir_rejects_traversal(self, tmp_path: Path) -> None:
        good_dir, good_id = sch._validate_playbook_dir(tmp_path, "valid_pb")
        assert good_id == "valid_pb"
        assert good_dir == (tmp_path / "valid_pb").resolve()
        for bad in ("", "  ", "../escape", "a/b", "pb "):
            with pytest.raises(ValueError):
                sch._validate_playbook_dir(tmp_path, bad)

    def test_lcs_and_string_pattern_and_parameterize(self) -> None:
        a = [("shell", "a"), ("shell", "b"), ("shell", "c")]
        b = [("shell", "a"), ("shell", "x"), ("shell", "c")]
        assert sch._lcs_indices(a, b) == [(0, 0), (2, 2)]
        assert sch._infer_string_pattern(["prefix_one", "prefix_two"]) == "^prefix_.*$"

        class _FakeTraj:
            def __init__(self, inputs: dict[str, str]) -> None:
                self.inputs = inputs

        trajs = [_FakeTraj({"name": "alpha"}), _FakeTraj({"name": "beta"})]
        assert sch._parameterize_value_v2(["alpha", "beta"], trajs, []) == "{{name}}"
        assert sch._parameterize_value_v2(["hi alpha", "hi beta"], trajs, []) == "hi {{name}}"

    def test_generate_script_source_parity_through_monolith(self) -> None:
        step = sc.SmartScriptStep(
            step_index=0,
            step_kind="shell",
            modality="cli",
            action="run_check",
            params={"argv": ["python", "-V"]},
        )
        ok, reason = sc.validate_step_safety(step)
        assert ok is True and reason == "ok"
        manifest = sc.SmartScriptManifest(
            skill_id="gy3-parity-skill",
            workflow_name="gy3-parity",
            version=1,
            steps=[step],
        )
        src = sc.generate_script_source(manifest)
        assert "SKILL_ID: str = 'gy3-parity-skill'" in src
        assert "def run(" in src
