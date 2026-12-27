"""Domain tests for Jev 1.16.0 vendored docs, skills/jev/SKILL.md, craft_advisor, and jev-craft CLI."""

from __future__ import annotations

import io
import json
from pathlib import Path
import pytest

from fractalpus.commands.jev_craft_cmd import COMMAND_SPEC, _dispatch_jev_craft
from fractalpus.jev_cells.craft_advisor import (
    JEV_1_16_MODEL,
    JEV_1_16_PROMO_END_UTC,
    JEV_1_16_PROMO_INPUT_USD_PER_1M,
    JEV_1_16_STD_INPUT_USD_PER_1M,
    design_jev_pack,
    estimate_jev116_cost_breakdown,
    estimate_jev116_cost_usd,
    lint_jev_pack,
    permute_choice_options,
    recommend_jev_pattern,
    reduce_permuted_choice,
)

REPO_ROOT = Path(__file__).resolve().parents[1]

VENDORED_JEV_DOCS = (
    "LICENSE-typesafe.txt",
    "README.md",
    "api-reference.md",
    "primitives-and-confidence.md",
    "images-and-box.md",
    "patterns-and-cookbooks.md",
    "jaggedness-and-craft.md",
    "rank.md",
    "vision-search-playbook.md",
    "llms.txt",
)


def test_vendored_jev_docs_and_mit_license_present() -> None:
    doc_dir = REPO_ROOT / "docs" / "reference" / "jev"
    for filename in VENDORED_JEV_DOCS:
        path = doc_dir / filename
        assert path.is_file(), f"Missing vendored Jev doc: {path}"
        content = path.read_text(encoding="utf-8")
        assert len(content.strip()) > 100, f"Vendored doc unexpectedly short: {filename}"

    license_text = (doc_dir / "LICENSE-typesafe.txt").read_text(encoding="utf-8")
    assert "MIT License" in license_text
    assert "TypeSafe" in license_text


def test_jev_skill_contains_ltsafe_facts_and_progressive_links() -> None:
    skill_path = REPO_ROOT / "skills" / "jev" / "SKILL.md"
    assert skill_path.is_file()
    text = skill_path.read_text(encoding="utf-8")
    for token in (
        "jev-1.16.0",
        "2028-12-16",
        "$0.021",
        "$0.042",
        "2026-12-31",
        "fractalpus jev-craft",
        "docs/reference/jev/jaggedness-and-craft.md",
        "docs/reference/jev/LICENSE-typesafe.txt",
    ):
        assert token in text, f"Missing expected token {token!r} in skills/jev/SKILL.md"


def test_estimate_jev116_cost_switches_honestly_at_promo_boundary() -> None:
    assert JEV_1_16_PROMO_INPUT_USD_PER_1M == 0.021
    assert JEV_1_16_STD_INPUT_USD_PER_1M == 0.042
    assert JEV_1_16_PROMO_END_UTC == "2026-12-31T23:59:59Z"

    promo_cost = estimate_jev116_cost_usd(1_000_000, now_utc="2026-12-31T23:59:59Z")
    assert promo_cost == pytest.approx(0.021)

    std_cost = estimate_jev116_cost_usd(1_000_000, now_utc="2027-01-01T00:00:00Z")
    assert std_cost == pytest.approx(0.042)

    breakdown = estimate_jev116_cost_breakdown(500_000, now_utc="2026-12-27T00:00:00Z")
    assert breakdown["tier"] == "promo"
    assert breakdown["output_usd_per_1m"] == 0.0
    assert breakdown["estimated_usd"] == pytest.approx(0.0105)

    with pytest.raises(ValueError):
        estimate_jev116_cost_usd(-1)


def test_lint_jev_pack_detects_all_seven_jaggedness_traps() -> None:
    bad_pack = {
        "model": "jev-1.14.0",
        "state": {"blob": "x" * 35_000},
        "questions": {
            "q_count": {
                "type": "noul",
                "instructions": "Count the number of items and calculate the sum.",
                "criteria": {"true": "Yes", "false": "No"},
            },
            "q_date": {
                "type": "noul",
                "instructions": "Is the invoice date before or after the due date?",
                "criteria": {"true": "Yes", "false": "No"},
            },
            "q_inverted": {
                "type": "noul",
                "instructions": "Check if the record is valid.",
                "criteria": {"true": "No, the record is missing.", "false": "Yes, valid."},
            },
            "q_gen": {
                "type": "text",
                "instructions": "Write a summary paragraph in your own words.",
                "criteria": {},
            },
            "q_choice": {
                "type": "choice",
                "instructions": "Pick the best category.",
                "criteria": {"alpha": "A", "beta": "B", "gamma": "C"},
            },
        },
    }
    report = lint_jev_pack(bad_pack)
    codes = {f["code"] for f in report["findings"]}
    assert not report["ok"]
    assert {
        "deprecated_model_pin",
        "oversized_state",
        "counting_or_arithmetic",
        "date_comparison",
        "inverted_noul",
        "invalid_wire_type",
        "open_ended_generation",
        "unpermuted_choice_order_bias",
    }.issubset(codes)


def test_lint_jev_pack_passes_clean_jev116_pack() -> None:
    clean_pack = {
        "model": JEV_1_16_MODEL,
        "state": {"snippet": "def add(a, b): return a + b"},
        "questions": {
            "has_addition": {
                "type": "noul",
                "instructions": "Does `state.snippet` define a function that adds two inputs?",
                "criteria": {"true": "Yes, it returns a + b.", "false": "No."},
            },
            "lang": {
                "type": "choice",
                "permuted": True,
                "instructions": "Which programming language is shown?",
                "criteria": {"python": "Python", "rust": "Rust", "other": "Other"},
            },
        },
    }
    report = lint_jev_pack(clean_pack)
    assert report["ok"] is True
    assert report["findings"] == []


def test_permute_choice_options_and_reduce_consensus() -> None:
    question = {
        "type": "choice",
        "instructions": "Pick the best match.",
        "criteria": {"opt_a": "First", "opt_b": "Second", "opt_c": "Third"},
    }
    variants = permute_choice_options(question)
    assert len(variants) == 3
    assert [v["_permutation_meta"]["option_order"] for v in variants] == [
        ["opt_a", "opt_b", "opt_c"],
        ["opt_b", "opt_c", "opt_a"],
        ["opt_c", "opt_a", "opt_b"],
    ]

    reduced = reduce_permuted_choice(
        [
            {"choice": "opt_a", "probabilities": {"opt_a": 0.55, "opt_b": 0.40, "opt_c": 0.05}},
            {"choice": "opt_b", "probabilities": {"opt_a": 0.25, "opt_b": 0.70, "opt_c": 0.05}},
            {"choice": "opt_b", "probabilities": {"opt_a": 0.20, "opt_b": 0.75, "opt_c": 0.05}},
        ]
    )
    assert reduced["choice"] == "opt_b"
    assert reduced["order_sensitive"] is True
    assert reduced["view_count"] == 3
    assert reduced["mean_probabilities"]["opt_b"] == pytest.approx(0.616667, abs=1e-5)
    assert reduced["agreement_ratio"] == pytest.approx(2 / 3, abs=1e-5)


def test_recommend_jev_pattern_and_fail_open_design(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)

    rec_count = recommend_jev_pattern("count how many items in this batch pass the audit checklist")
    assert rec_count["recommended"]["id"] == "single_request_noul_fanout"

    rec_box = recommend_jev_pattern("locate the UI element bounding box coordinates in a large tile")
    assert rec_box["recommended"]["id"] == "hierarchical_beam_box"

    designed = design_jev_pack("triage PR diffs for security regressions")
    assert designed["source"] == "deterministic_fallback"
    assert designed["pack"]["model"] == JEV_1_16_MODEL
    assert designed["lint"]["ok"] is True


def test_jev_craft_cli_command_spec_and_subcommands(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    assert COMMAND_SPEC.name == "jev-craft"

    # cost subcommand
    rc = _dispatch_jev_craft(["cost", "--input-tokens", "1000000", "--now-utc", "2026-12-27T00:00:00Z", "--json"])
    assert rc == 0
    cost_out = json.loads(capsys.readouterr().out)
    assert cost_out["tier"] == "promo"
    assert cost_out["estimated_usd"] == pytest.approx(0.021)

    # patterns subcommand
    rc = _dispatch_jev_craft(["patterns", "--task", "compare logo image crops", "--json"])
    assert rc == 0
    pat_out = json.loads(capsys.readouterr().out)
    assert pat_out["recommended"]["id"] == "images_in_criteria_choice"

    # lint via file
    pack_file = tmp_path / "pack.json"
    pack_file.write_text(
        json.dumps(
            {
                "model": JEV_1_16_MODEL,
                "state": {"text": "ok"},
                "questions": {
                    "ok_q": {
                        "type": "noul",
                        "instructions": "Is `state.text` equal to ok?",
                        "criteria": {"true": "Yes", "false": "No"},
                    }
                },
            }
        ),
        encoding="utf-8",
    )
    rc = _dispatch_jev_craft(["lint", "--input", str(pack_file), "--json"])
    assert rc == 0
    lint_out = json.loads(capsys.readouterr().out)
    assert lint_out["ok"] is True

    # permute via stdin
    choice_json = json.dumps(
        {"type": "choice", "instructions": "Pick one", "criteria": {"x": "X", "y": "Y"}}
    )
    monkeypatch.setattr("sys.stdin", io.StringIO(choice_json))
    rc = _dispatch_jev_craft(["permute", "--input", "-", "--json"])
    assert rc == 0
    perm_out = json.loads(capsys.readouterr().out)
    assert perm_out["count"] == 2

    # design via --prompt --no-openrouter
    rc = _dispatch_jev_craft(["design", "--prompt", "verify policy compliance", "--no-openrouter", "--json"])
    assert rc == 0
    design_out = json.loads(capsys.readouterr().out)
    assert design_out["source"] == "deterministic_fallback"
    assert design_out["lint"]["ok"] is True


def test_jev_craft_live_entrypoint_discovery_and_dispatch(
    capsys: pytest.CaptureFixture[str],
) -> None:
    import fractalpus.commands as commands_pkg

    registry = commands_pkg.discover_commands()
    assert "jev-craft" in registry
    spec = registry["jev-craft"]
    assert spec.dispatch is not None

    rc = spec.dispatch(["cost", "--input-tokens", "2000000", "--now-utc", "2027-01-01T00:00:00Z", "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["tier"] == "standard"
    assert payload["estimated_usd"] == pytest.approx(0.084)
