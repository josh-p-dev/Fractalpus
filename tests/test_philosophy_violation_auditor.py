"""Behavioral tests for the autonomic Programs-vs-Intelligence Philosophy Auditor (#3692)."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.auditor_cells.anti_fossilization_jev import judge_anti_fossilization_diff
from fractalpus.auditor_cells.philosophy_violation_auditor import (
    SCHEMA_VERSION,
    audit_philosophy_violations,
)
from fractalpus.consolidation.contradiction_detector import detect_contradictions


def _write_dec28_fixture(root: Path) -> None:
    """Create a synthetic repo mirroring the Dec 28 philosophy rot failure mode."""
    (root / "rules").mkdir(parents=True, exist_ok=True)
    (root / "fractalpus").mkdir(parents=True, exist_ok=True)

    (root / "rules" / "AGENTS.md").write_text(
        "\n".join(
            [
                "# Org Constitution",
                "- Zero invented caps: Intelligence owns meaning and Experience should continuously improve routing.",
                "- Mandate 4-tier hierarchy for changes exceeding 20 files.",
                "- Hard Safety Rail: Never commit secrets or credentials, never force-push main, enforce disjoint file locks.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    (root / "fractalpus" / "router.py").write_text(
        "\n".join(
            [
                "class SniperLimitExceeded(RuntimeError):",
                "    pass",
                "",
                "def route_lane(files: list[str], diff_lines: int) -> str:",
                "    if len(files) > 20:",
                "        raise SniperLimitExceeded('too many files for sniper')",
                "    if diff_lines > 500:",
                "        return 'l0_l1_l2_hierarchy'",
                "    return 'sniper'",
            ]
        )
        + "\n",
        encoding="utf-8",
    )


def test_dec28_fixture_catches_constitution_contradiction_and_code_amputator(tmp_path: Path) -> None:
    _write_dec28_fixture(tmp_path)

    report = audit_philosophy_violations(tmp_path, mode="offline")
    assert report.schema_version == SCHEMA_VERSION
    assert report.engine == "deterministic_structural_probe"
    assert report.receipts["jev_s1_invoked"] is False
    assert report.receipts["s2_openrouter_invoked"] is False

    kinds = {v.kind for v in report.violations}
    assert "CONSTITUTION_CONTRADICTION" in kinds
    assert "DISCOVERY_SPACE_AMPUTATOR" in kinds
    assert "HEURISTIC_ORG_DECIDER" in kinds

    const_v = next(v for v in report.violations if v.kind == "CONSTITUTION_CONTRADICTION")
    assert const_v.path == "rules/AGENTS.md"
    assert const_v.line == 3
    assert "Zero invented caps" in const_v.contradicting_clause
    assert const_v.engine == "deterministic_structural_probe"

    amp_v = next(v for v in report.violations if v.kind == "DISCOVERY_SPACE_AMPUTATOR")
    assert amp_v.path == "fractalpus/router.py"
    assert amp_v.line == 5
    assert "SniperLimitExceeded" in amp_v.contradicting_clause


def test_negative_control_legitimate_safety_rails_not_flagged(tmp_path: Path) -> None:
    (tmp_path / "rules").mkdir(parents=True, exist_ok=True)
    (tmp_path / "fractalpus").mkdir(parents=True, exist_ok=True)

    (tmp_path / "rules" / "AGENTS.md").write_text(
        "\n".join(
            [
                "# Org Constitution",
                "- Zero invented caps: Intelligence owns meaning.",
                "- Zero secrets: never commit API keys, tokens, or credentials.",
                "- No force-push to main and never bypass hooks with --no-verify.",
                "- Disjoint ownership: one writer per file via disjoint file locks.",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    (tmp_path / "fractalpus" / "safety_guards.py").write_text(
        "\n".join(
            [
                "def guard_commit(secret_count: int, overlapping_writers: int, blob_mb: float) -> None:",
                "    if secret_count > 0:",
                "        raise ValueError('secret detected in staged diff')",
                "    if overlapping_writers > 1:",
                "        raise RuntimeError('disjoint file_lock violation')",
                "    if blob_mb > 10:",
                "        raise ValueError('max_staged_blob_mb exceeded')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    report = audit_philosophy_violations(tmp_path, mode="offline")
    assert report.violations == ()
    assert sum(report.counts_by_kind.values()) == 0


def test_semantic_mode_with_jev_s1_and_openrouter_s2_clients(tmp_path: Path) -> None:
    _write_dec28_fixture(tmp_path)

    s1_calls: list[dict[str, Any]] = []
    s2_calls: list[dict[str, Any]] = []

    def fake_s1(cand: dict[str, Any]) -> dict[str, Any]:
        s1_calls.append(dict(cand))
        return {
            "is_violation": True,
            "kind": cand["kind"],
            "confidence": 0.91,
            "model": "jev-1.16.0",
        }

    def fake_s2(cand: dict[str, Any]) -> dict[str, Any]:
        s2_calls.append(dict(cand))
        return {
            "is_violation": True,
            "kind": cand["kind"],
            "severity": "critical",
            "explanation": f"S2 verified: {cand['kind']} violates Programs-vs-Intelligence.",
            "suggested_root_collapse": "Move decision to S1/S2 + bandit feedback.",
            "confidence": 0.96,
            "model": "deepseek/deepseek-v4.1-flash-1214:floor",
        }

    report = audit_philosophy_violations(
        tmp_path,
        mode="auto",
        s1_client=fake_s1,
        s2_client=fake_s2,
    )
    assert report.engine == "jev_s1+s2_openrouter"
    assert report.receipts["jev_s1_invoked"] is True
    assert report.receipts["s2_openrouter_invoked"] is True
    assert len(s1_calls) == len(report.violations)
    assert len(s2_calls) == len(report.violations)
    assert all(v.engine == "jev_s1+s2_openrouter" for v in report.violations)
    assert all(v.severity == "critical" for v in report.violations)
    assert all("S2 verified:" in v.explanation for v in report.violations)


def test_wired_into_contradiction_detector_and_anti_fossilization_jev(tmp_path: Path) -> None:
    _write_dec28_fixture(tmp_path)

    # 1. Contradiction detector wiring
    c_report = detect_contradictions(
        ["Always keep parallelism unbounded."],
        repo_root=tmp_path,
        mode="offline",
    )
    c_dict = c_report.to_dict()
    assert len(c_dict["philosophy_violations"]) >= 2
    assert c_dict["summary"]["philosophy_violations"] == len(c_dict["philosophy_violations"])

    # 2. Anti-fossilization Jev wiring (diff mode & repo_root mode)
    diff_text = "\n".join(
        [
            "diff --git a/fractalpus/router.py b/fractalpus/router.py",
            "+++ b/fractalpus/router.py",
            "@@ -1,2 +1,4 @@",
            "+if len(files) > 20:",
            "+    raise RuntimeError('blocked')",
        ]
    )
    af_res = judge_anti_fossilization_diff(diff_text, live_jev=False)
    assert "philosophy_violations" in af_res
    assert len(af_res["philosophy_violations"]) == 1
    assert af_res["philosophy_violations"][0]["kind"] == "HEURISTIC_ORG_DECIDER"


def test_false_positive_patterns_yield_zero_findings_while_real_rot_is_caught(tmp_path: Path) -> None:
    """Regression test for Shift 10 live dogfooding false positives + real gh_portal rot."""
    (tmp_path / "fractalpus").mkdir(parents=True, exist_ok=True)

    # 1. All 4 real-world false-positive patterns must yield 0 findings.
    (tmp_path / "fractalpus" / "clean_helpers.py").write_text(
        "\n".join(
            [
                "def check_bounds(line_no: int, lines: list[str]) -> bool:",
                "    if not (1 <= line_no <= len(lines)):",
                "        return False",
                "    return True",
                "",
                "def check_subset(norm_changed: list[str], allowed: list[str]) -> bool:",
                "    if set(norm_changed) <= set(allowed):",
                "        return True",
                "    return False",
                "",
                "def validate_positive(max_tabs: int, max_workers: int | None) -> None:",
                "    if max_tabs <= 0:",
                "        raise ValueError('max_tabs must be positive')",
                "    if max_workers is not None and max_workers < 1:",
                "        raise ValueError('max_workers must be >= 1')",
                "",
                "def check_multi_lane(lanes: list[str], ast_edge_count: int) -> bool:",
                "    if len(lanes) > 1 and ast_edge_count:",
                "        return True",
                "    return False",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    clean_report = audit_philosophy_violations(tmp_path, mode="offline")
    assert clean_report.violations == ()
    assert sum(clean_report.counts_by_kind.values()) == 0

    # 2. Real hidden heuristic rot (like gh_portal's old file_count > 20 clamp) MUST be caught.
    (tmp_path / "fractalpus" / "rot_example.py").write_text(
        "\n".join(
            [
                "def clamp_atomicity(file_count: int, atom_prob: float) -> float:",
                "    if file_count > 20:",
                "        atom_prob = min(atom_prob, 0.25)",
                "    return atom_prob",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    rot_report = audit_philosophy_violations(tmp_path, mode="offline")
    assert len(rot_report.violations) == 1
    assert rot_report.violations[0].kind == "HEURISTIC_ORG_DECIDER"
    assert rot_report.violations[0].path == "fractalpus/rot_example.py"
    assert rot_report.violations[0].line == 2


def test_min_lower_bound_sanity_guard_not_flagged_as_amputator(tmp_path: Path) -> None:
    """Lower-bound sanity checks like ``int(max_tabs) < MIN_SWARM_TABS`` are NOT amputators."""
    (tmp_path / "fractalpus").mkdir(parents=True, exist_ok=True)
    (tmp_path / "fractalpus" / "swarm_guard.py").write_text(
        "\n".join(
            [
                "MIN_SWARM_TABS = 1",
                "def init_swarm(max_tabs: int | None) -> None:",
                "    if max_tabs is not None and int(max_tabs) < MIN_SWARM_TABS:",
                "        raise ValueError(f'max_tabs must be >= {MIN_SWARM_TABS}')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    report = audit_philosophy_violations(tmp_path, mode="offline")
    assert report.violations == ()


def test_default_s2_openrouter_client_uses_real_ask_json_method(monkeypatch: Any) -> None:
    """Verify _default_s2_openrouter_client invokes the real OpenRouterClient.ask_json interface."""
    from fractalpus.auditor_cells.philosophy_violation_auditor import _default_s2_openrouter_client
    from fractalpus.intel.openrouter_client import IntelResult, OpenRouterClient

    assert hasattr(OpenRouterClient, "ask_json")
    assert not hasattr(OpenRouterClient, "chat_json")

    captured: dict[str, Any] = {}

    def fake_ask_json(self: Any, prompt: str, *, system: str | None = None, model: str | None = None, **kwargs: Any) -> IntelResult:
        captured["prompt"] = prompt
        captured["system"] = system
        captured["model"] = model
        return IntelResult(
            ok=True,
            text='{"is_violation": true}',
            parsed_json={
                "is_violation": True,
                "kind": "HEURISTIC_ORG_DECIDER",
                "severity": "high",
                "explanation": "Confirmed by S2.",
                "suggested_root_collapse": "Use S1/S2.",
                "confidence": 0.93,
            },
            model=model or "deepseek/deepseek-v4.1-flash-1214:floor",
        )

    monkeypatch.setattr(OpenRouterClient, "has_api_key", lambda self: True)
    monkeypatch.setattr(OpenRouterClient, "ask_json", fake_ask_json)

    res = _default_s2_openrouter_client({"kind": "HEURISTIC_ORG_DECIDER", "path": "a.py", "line": 1})
    assert res["is_violation"] is True
    assert res["severity"] == "high"
    assert res["explanation"] == "Confirmed by S2."
    assert captured["system"] is not None


def test_jev_gates_does_not_escalate_effort_on_file_count_or_diff_loc_alone(monkeypatch: Any) -> None:
    """Verify #3692: resolve_proportional_effort does not override needs_astra < 0.50 via diff_loc > 80 or file_count > 3."""
    from fractalpus._paths import load_plugin_script

    jev_gates = load_plugin_script("jev_gates")

    monkeypatch.setattr(
        jev_gates,
        "evaluate_pr_gate",
        lambda **kwargs: {
            "verdicts": {
                "needs_astra_sniper": 0.40,
                "has_secret_or_leak": 0.0,
                "slop_or_bloat_score": 0.5,
            }
        },
    )

    large_diff = "\n".join(f"+line {i}" for i in range(120))
    res = jev_gates.resolve_proportional_effort(
        files=[f"docs/f{i}.md" for i in range(10)],
        diff_text=large_diff,
        issue_contract="update docs",
        live=False,
        active_gear="cruise",
        pass_index=1,
        ledger_path=None,
    )
    assert res["effort"] == "low"
    assert res["reason"] == "pass1_low_default"


