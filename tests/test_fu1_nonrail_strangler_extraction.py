"""Unit and delegation tests for FU-1 #9028 non-rail strangler extraction."""

from __future__ import annotations

import re
from collections import Counter
from dataclasses import dataclass
from datetime import datetime, timezone
from pathlib import Path

from fractalpus.autophagy import prompt_retirement_auditor as pra
from fractalpus.consolidation import reflex_harvester as rh
from fractalpus.strangler_cells import reflex_and_autophagy_helpers as helpers


@dataclass(frozen=True)
class _FakeFinding:
    path: str
    line_start: int
    line_end: int
    estimated_chars: int
    estimated_tokens_saved: int


def test_utc_now_iso_format_and_delegation() -> None:
    direct = helpers.utc_now_iso()
    delegated = pra._utc_now_iso()
    assert direct.endswith("Z")
    assert delegated.endswith("Z")
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", direct)
    assert re.match(r"^\d{4}-\d{2}-\d{2}T\d{2}:\d{2}:\d{2}Z$", delegated)


def test_finite_float_edge_cases() -> None:
    assert helpers.finite_float(3) == 3.0
    assert helpers.finite_float(-2.5) == -2.5
    assert helpers.finite_float(True) is None
    assert helpers.finite_float(False) is None
    assert helpers.finite_float("1.0") is None
    assert helpers.finite_float(float("nan")) is None
    assert helpers.finite_float(float("inf")) is None
    assert helpers.finite_float(float("-inf")) is None
    assert pra._finite_float(42) == 42.0
    assert pra._finite_float(float("nan")) is None


def test_parse_semver_and_delegation() -> None:
    assert pra._parse_semver("v1.2.3") == (1, 2, 3)
    assert pra._parse_semver("2.4") == (2, 4, 0)
    assert pra._parse_semver("not-a-ver") is None
    assert helpers.parse_semver("1.0.9", pra._SEMVER_RE) == (1, 0, 9)


def test_normalize_rule_text_and_canonical_rank() -> None:
    raw = "**Always** run — `pytest`!"
    norm = pra._normalize_rule_text(raw)
    assert norm == helpers.normalize_rule_text(
        raw, pra._MARKDOWN_DECOR_RE, pra._PUNCT_WS_RE, pra._MULTI_WS_RE
    )
    assert "always" in norm
    assert pra._canonical_rank("rules/AGENTS.md") == helpers.canonical_rank(
        "rules/AGENTS.md", pra._CANONICAL_DIR_RANK
    )


def test_iter_prose_lines_skips_frontmatter_and_fences() -> None:
    doc = (
        "---\n"
        "title: demo\n"
        "---\n"
        "First line\n"
        "```python\n"
        "code_line = 1\n"
        "```\n"
        "Second <!-- hidden --> line\n"
    )
    lines = pra._iter_prose_lines(doc)
    assert lines == helpers.iter_prose_lines(doc, pra._HTML_COMMENT_RE)
    assert [text.strip() for _, text in lines] == ["First line", "Second  line"]


def test_estimate_tokens_and_normalize_artifact_identity(tmp_path: Path) -> None:
    assert pra.estimate_tokens("") == 0
    assert pra.estimate_tokens("   ") == 0
    assert pra.estimate_tokens("abcd") == 1
    assert pra.estimate_tokens("abcde") == 2
    assert helpers.estimate_tokens("abcdefgh") == 2

    target = tmp_path / "rules" / "AGENTS.md"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text("x", encoding="utf-8")
    assert pra._normalize_artifact_identity(".//rules\\AGENTS.md", tmp_path) == "rules/agents.md"
    assert pra._normalize_artifact_identity(".", tmp_path) == ""


def test_sanitize_comparative_evidence_rejects_non_live() -> None:
    assert pra._sanitize_comparative_evidence(None) is None
    assert pra._sanitize_comparative_evidence({"evaluated": False}) is None
    assert pra._sanitize_comparative_evidence({"synthetic_test": True}) is None
    assert pra._sanitize_comparative_evidence({"provenance": "synthetic"}) is None
    live = {"provenance": pra.PROVENANCE_LIVE, "evaluated": True}
    assert pra._sanitize_comparative_evidence(live) == live


def test_yaml_scalar_expiry_and_inline_reason() -> None:
    assert pra._strip_yaml_scalar("'hello'") == "hello"
    assert pra._strip_yaml_scalar("val # trailing comment") == "val"
    assert pra._strip_yaml_scalar("") == ""

    assert pra._parse_expiry_datetime("2026-05-01") == datetime(
        2026, 5, 1, 0, 0, 0, tzinfo=timezone.utc
    )
    assert pra._parse_expiry_datetime("2026-05-01T12:30:00Z") == datetime(
        2026, 5, 1, 12, 30, 0, tzinfo=timezone.utc
    )
    assert pra._parse_expiry_datetime("permanent") is None
    assert pra._parse_expiry_datetime("not-a-date") is None

    assert "legacy" in pra._extract_inline_reason("rule (reason: legacy, expires: 2026-01-01)")


def test_compute_deduped_savings_avoids_double_count() -> None:
    f1 = _FakeFinding("a.md", 1, 3, 90, 30)
    f2 = _FakeFinding("a.md", 2, 2, 50, 20)
    lines, chars, tokens = helpers.compute_deduped_savings([f1, f2])
    assert lines == 3
    assert chars == 110
    assert tokens == 40
    assert pra._compute_deduped_savings([f1, f2]) == (3, 110, 40)


def test_scar_utility_key_prefers_protected_p0() -> None:
    now = datetime(2026, 1, 1, tzinfo=timezone.utc)
    p0 = {
        "scar_id": "s-p0",
        "severity": "P0",
        "prevented_count": 2,
        "hit_count": 1,
        "created_utc": "2026-01-01T00:00:00Z",
    }
    p2 = {
        "scar_id": "s-p2",
        "severity": "P2",
        "prevented_count": 0,
        "hit_count": 5,
        "created_utc": "2026-01-01T00:00:00Z",
    }
    k0 = rh._scar_utility_key(p0, now)
    k2 = rh._scar_utility_key(p2, now)
    assert k0[0] == 1
    assert k2[0] == 0
    assert k0 > k2


def test_check_step_safety_text_and_ast_safety() -> None:
    assert rh._check_step_safety_text("") == "empty_step"
    assert rh._check_step_safety_text("echo") == "trivial_noop:echo"
    assert rh._check_step_safety_text("pytest -q") == ""

    ok, msg = rh._validate_script_ast_safety("def run(x):\n    return x + 1\n")
    assert ok is True
    assert msg == "ok"

    ok_bad_syntax, msg_bad_syntax = rh._validate_script_ast_safety("def broken(:")
    assert ok_bad_syntax is False
    assert msg_bad_syntax.startswith("ast_syntax_error:")

    ok_bad_call, msg_bad_call = rh._validate_script_ast_safety("eval('1+1')")
    assert ok_bad_call is False
    assert msg_bad_call == "forbidden_call:eval"

    ok_shell, msg_shell = rh._validate_script_ast_safety("run('ls', shell=True)")
    assert ok_shell is False
    assert msg_shell == "forbidden_shell_true"


def test_cached_label_and_workflow_matching() -> None:
    cache: dict[str, bool] = {}
    assert rh._is_safe_cached_label("pytest -q", cache) is True
    assert cache["pytest -q"] is True
    assert rh._is_safe_cached_label("", cache) is False
    assert cache[""] is False

    spec = {
        "skill_id": "custom_test_flow",
        "skeleton_groups": (("git status",), ("git diff",)),
        "match_groups": ({"run_command:git"}, {"run_command:pytest"}),
    }
    seq = rh._match_single_session_skeletons(
        toks=["run_command:git", "run_command:git"],
        skels=["git status", "git diff"],
        skel_groups=spec["skeleton_groups"],
        excludes=(),
        skel_safe_cache=cache,
    )
    assert seq == ("git status", "git diff")

    motif, count = rh._match_spec_by_motifs(
        spec,
        Counter({("run_command:git", "run_command:pytest"): 3}),
        min_occurrences=2,
        best_motif=None,
        best_count=0,
    )
    assert motif == ("run_command:git", "run_command:pytest")
    assert count == 3
