"""Behavioral tests for fractalpus.eval.prior_art_gate and its CLI entrypoint."""

from __future__ import annotations

import json
from pathlib import Path
import subprocess
import sys

from fractalpus.commands import discover_commands
from fractalpus.eval import (
    verify_plan_contract_prior_art,
    verify_prior_art_artifact,
    verify_prior_art_text,
)
from fractalpus.eval.prior_art_gate import main as prior_art_main


def test_shallow_skimmed_markdown_fails_closed() -> None:
    shallow = """# Implementation Plan

## Prior Art
- AlphaCode (arXiv:2203.07814) — cool code generation approach
- ReAct framework https://github.com/ysymyth/ReAct
- Inspired by SWE-agent style prompting for autonomous edits
"""
    report = verify_prior_art_text(shallow, source_artifact="plan.md")
    assert report.passed is False
    assert report.ok is False
    assert report.summary["total"] == 3
    assert report.summary["shallow_skim"] == 3
    assert report.summary["verified"] == 0
    assert all(c.status == "shallow_skim" for c in report.citations)
    assert any("missing_primary_source_receipt" in v for v in report.violations)


def test_primary_source_receipts_pass() -> None:
    grounded = """# Research Notes

## Prior Art
- Consequential perturbation suite: verified counterfactual flip harness in
  `fractalpus/eval/perturbation_sweep.py:114-148` with explicit non-mutation check.
- Upstream planner contract reference: https://github.com/org/repo/commit/e5814998b1b6312c078c4d7aa637e05ba0c63b27
  (sha e5814998) — canonical digest excludes `approval_receipt.contract_sha256`.
- Banded abstention paper arXiv:2401.12345 (Eq. 3, tau >= 0.75, alpha = 0.05)
  with worst-case complexity O(n log n).
- Legacy speculative pruning heuristic: NOT_FOUND: searched fractalpus/eval/ and scripts/ with no match.
"""
    report = verify_prior_art_text(grounded, source_artifact="research.md")
    assert report.passed is True, report.violations
    assert report.summary["total"] == 4
    assert report.summary["verified"] == 3
    assert report.summary["verified_not_found"] == 1
    assert report.summary["shallow_skim"] == 0
    kinds_per_item = [{r.kind for r in c.receipts} for c in report.citations]
    assert "file_line" in kinds_per_item[0]
    assert "commit_sha" in kinds_per_item[1]
    assert "equation_or_param" in kinds_per_item[2]
    assert "verified_not_found" in kinds_per_item[3]


def test_bare_not_found_without_scope_is_rejected() -> None:
    doc = """## References
- Mysterious upstream algorithm: NOT_FOUND
"""
    report = verify_prior_art_text(doc, source_artifact="research.md")
    assert report.passed is False
    assert any("bare_not_found_missing_scope" in v for v in report.violations)


def test_inline_skim_outside_prior_art_section_is_caught() -> None:
    doc = """# Design

We want to build a router inspired by RouteLLM (arXiv:2406.18665) for dynamic dispatch.
"""
    report = verify_prior_art_text(doc, source_artifact="plan.md")
    assert report.passed is False
    assert report.summary["shallow_skim"] == 1


def test_code_fences_are_ignored() -> None:
    doc = """# Notes

```markdown
## Prior Art
- Fake example arXiv:2301.00001 with no receipt
```
"""
    report = verify_prior_art_text(doc, source_artifact="notes.md")
    assert report.passed is True
    assert report.summary["total"] == 0


def test_markdown_table_rows_in_prior_art_section() -> None:
    doc = """## Prior Art

| Source | Receipt |
| --- | --- |
| arXiv:2305.12345 | Eq. 2, lr=1e-4 |
| https://github.com/acme/tool | vague hand wave |
"""
    report = verify_prior_art_text(doc, source_artifact="research.md")
    assert report.passed is False
    assert report.summary["total"] == 2
    assert report.summary["verified"] == 1
    assert report.summary["shallow_skim"] == 1


def test_plan_contract_v1_prior_art_verification() -> None:
    contract_bad = {
        "schema_version": "PlanContractV1",
        "work_id": "sw10-test",
        "intent": "Adopt routing inspired by RouteLLM arXiv:2406.18665",
        "alternatives_rejected": ["Keep static router"],
        "invariants": ["No invented caps"],
    }
    bad_report = verify_plan_contract_prior_art(contract_bad)
    assert bad_report.passed is False
    assert bad_report.summary["shallow_skim"] == 1

    contract_good = {
        "schema_version": "PlanContractV1",
        "work_id": "sw10-test",
        "intent": "Verify prior-art receipts deterministically",
        "alternatives_rejected": [
            "Abstract-only LLM skim check rejected (based on fractalpus/eval/perturbation_sweep.py:1-40)"
        ],
        "prior_art_citations": [
            {
                "source": "internal_contract",
                "file_line": "fractalpus/planner_council/contract.py:1-30",
                "mechanism": "Pure stdlib PlanContractV1 verification",
            },
            {
                "source": "external_heuristic",
                "status": "NOT_FOUND",
                "reason": "no matching upstream implementation found in repo",
            },
        ],
    }
    good_report = verify_plan_contract_prior_art(contract_good)
    assert good_report.passed is True, good_report.violations
    assert good_report.summary["verified"] == 2
    assert good_report.summary["verified_not_found"] == 1

    clean_contract = {
        "schema_version": "PlanContractV1",
        "work_id": "internal-refactor",
        "intent": "Rename local helper variable",
    }
    assert verify_plan_contract_prior_art(clean_contract).passed is True
    assert verify_plan_contract_prior_art(clean_contract, require_citations=True).passed is False


def test_verify_paths_checks_real_file_and_line_bounds(tmp_path: Path) -> None:
    sample = tmp_path / "src" / "algo.py"
    sample.parent.mkdir(parents=True)
    sample.write_text("line1\nline2\nline3\n", encoding="utf-8")

    ok_doc = "## Prior Art\n- Verified mechanism at `src/algo.py:1-3`\n"
    ok_report = verify_prior_art_text(ok_doc, repo_root=tmp_path, verify_paths=True)
    assert ok_report.passed is True, ok_report.violations
    assert ok_report.citations[0].receipts[0].path_verified is True

    oob_doc = "## Prior Art\n- Bad line range at `src/algo.py:1-99`\n"
    oob_report = verify_prior_art_text(oob_doc, repo_root=tmp_path, verify_paths=True)
    assert oob_report.passed is False
    assert oob_report.citations[0].status == "dangling_receipt"
    assert any("line_out_of_bounds" in v for v in oob_report.violations)

    missing_doc = "## Prior Art\n- Missing file at `src/does_not_exist.py:10`\n"
    missing_report = verify_prior_art_text(missing_doc, repo_root=tmp_path, verify_paths=True)
    assert missing_report.passed is False
    assert missing_report.citations[0].status == "dangling_receipt"
    assert any("dangling_file_line" in v for v in missing_report.violations)


def test_optional_jev_depth_callback_fails_closed() -> None:
    doc = "## Prior Art\n- Paper arXiv:2401.12345 (Eq. 2)\n"

    pass_report = verify_prior_art_text(
        doc,
        jev_fn=lambda _c: {"ok": True, "shallow_skim": False, "probability": 0.92},
    )
    assert pass_report.passed is True
    assert pass_report.jev_enabled is True
    assert pass_report.citations[0].jev_depth["probability"] == 0.92

    skim_report = verify_prior_art_text(
        doc,
        jev_fn=lambda _c: {"ok": False, "shallow_skim": True, "probability": 0.12},
    )
    assert skim_report.passed is False
    assert skim_report.citations[0].status == "jev_abstract_skim"

    def _boom(_c: object) -> dict[str, object]:
        raise RuntimeError("network_down")

    err_report = verify_prior_art_text(doc, jev_fn=_boom)
    assert err_report.passed is False
    assert err_report.citations[0].status == "jev_abstract_skim"
    assert any("jev_check_error:RuntimeError" in v for v in err_report.violations)

    ambiguous_report = verify_prior_art_text(doc, jev_fn=lambda _c: {"note": "unclear"})
    assert ambiguous_report.passed is False
    assert ambiguous_report.citations[0].status == "jev_abstract_skim"


def test_live_cli_and_module_entrypoint(tmp_path: Path, capsys: object) -> None:
    good_file = tmp_path / "good_plan.md"
    good_file.write_text(
        "## Prior Art\n- Verified mechanism in `src/mod.py:12` (commit abc1234)\n",
        encoding="utf-8",
    )
    bad_json = tmp_path / "bad_contract.json"
    bad_json.write_text(
        json.dumps(
            {
                "schema_version": "PlanContractV1",
                "prior_art_citations": ["AlphaCode arXiv:2203.07814"],
            }
        ),
        encoding="utf-8",
    )

    # Verify cellular CLI registration
    commands = discover_commands()
    spec = commands.get("prior-art-gate")
    assert spec is not None
    assert spec.name == "prior-art-gate"

    # Direct module CLI exit codes + JSON contract
    assert prior_art_main([str(good_file), "--json"]) == 0
    assert prior_art_main([str(bad_json), "--json"]) == 1

    # Subprocess live invocation under isolated python -m
    proc = subprocess.run(
        [sys.executable, "-m", "fractalpus.eval.prior_art_gate", str(good_file), "--json"],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["passed"] is True
    assert payload["schema_version"] == "PriorArtGateReportV1"

    # Missing file fails closed
    missing_report = verify_prior_art_artifact(tmp_path / "nope.md")
    assert missing_report.passed is False
    assert any("artifact_missing" in v for v in missing_report.violations)
