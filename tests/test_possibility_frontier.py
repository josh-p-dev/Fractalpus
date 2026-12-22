"""Unit tests for scripts/possibility_frontier.py."""

from __future__ import annotations

import importlib.util
import json
from pathlib import Path

import pytest


def _load_module():
    script_path = Path(__file__).resolve().parent.parent / "scripts" / "possibility_frontier.py"
    spec = importlib.util.spec_from_file_location("possibility_frontier", script_path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


pf = _load_module()


def test_parse_git_log_output_parses_records():
    raw = (
        "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa\x1faaaaaaa\x1ffeat: add sqlite index\x1e"
        "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb\x1fbbbbbbb\x1ffix: harden hook validation\x1e"
    )
    parsed = pf.parse_git_log_output(raw)
    assert parsed == [
        {
            "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "short_sha": "aaaaaaa",
            "subject": "feat: add sqlite index",
        },
        {
            "sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "short_sha": "bbbbbbb",
            "subject": "fix: harden hook validation",
        },
    ]


def test_parse_git_log_output_handles_empty():
    assert pf.parse_git_log_output("") == []
    assert pf.parse_git_log_output("   \n\t  ") == []


def test_load_issues_from_json(tmp_path: Path):
    issues = [
        {"number": 101, "title": "Add fast search", "body": "Need sqlite index", "state": "OPEN", "url": "https://example.com/101"},
        {"number": 102, "title": "Docs polish", "body": "Update readme", "state": "OPEN", "url": "https://example.com/102"},
    ]
    issues_file = tmp_path / "issues.json"
    issues_file.write_text(json.dumps(issues), encoding="utf-8")

    loaded = pf.load_issues_from_json(issues_file)
    assert loaded == issues


def test_extract_capabilities_from_commits_and_explicit():
    assert isinstance(pf.PRIMITIVE_RULES, (list, tuple, dict)) and len(pf.PRIMITIVE_RULES) > 0

    commits = [
        {
            "sha": "1111111111111111111111111111111111111111",
            "short_sha": "1111111",
            "subject": "feat: add parser cache and hook validation",
        }
    ]
    explicit = ["custom capability token"]
    caps = pf.extract_capabilities(commits, explicit)
    assert caps is not None
    # Verify explicit capability is represented in some form
    caps_text = json.dumps(caps, sort_keys=True, default=str).lower()
    assert "custom" in caps_text or "capability" in caps_text


def test_rank_hypotheses_contract_and_determinism():
    required_fields = {
        "issue_number",
        "issue_title",
        "issue_url",
        "issue_state",
        "unlock_commits",
        "matched_primitives",
        "matched_tokens",
        "score",
        "confidence",
        "estimated_cost_before",
        "estimated_cost_after",
        "falsification_check",
    }

    commits = [
        {
            "sha": "aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa",
            "short_sha": "aaaaaaa",
            "subject": "feat: add ast cache index for fast symbol lookup and hook schema validation",
        },
        {
            "sha": "bbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbbb",
            "short_sha": "bbbbbbb",
            "subject": "feat: add sqlite ledger audit replay",
        },
    ]
    issues = [
        {
            "number": 20,
            "title": "Enable fast symbol lookup with ast cache index",
            "body": "Use ast cache index to cut search latency and add sqlite ledger audit replay.",
            "state": "OPEN",
            "url": "https://github.com/example/repo/issues/20",
        },
        {
            "number": 10,
            "title": "Enable fast symbol lookup with ast cache index",
            "body": "Use ast cache index to cut search latency and add sqlite ledger audit replay.",
            "state": "OPEN",
            "url": "https://github.com/example/repo/issues/10",
        },
        {
            "number": 30,
            "title": "Unrelated typo fix in marketing banner",
            "body": "Change one comma on homepage.",
            "state": "OPEN",
            "url": "https://github.com/example/repo/issues/30",
        },
    ]

    ranked = pf.rank_hypotheses(commits, issues, top_n=5)
    assert isinstance(ranked, list)
    assert len(ranked) >= 1
    for item in ranked:
        assert required_fields.issubset(item.keys())

    # Deterministic ordering: (-score, issue_number)
    keys = [(-item["score"], item["issue_number"]) for item in ranked]
    assert keys == sorted(keys)

    # Tie-break check when issues 10 and 20 match identically
    numbers = [item["issue_number"] for item in ranked if item["issue_number"] in (10, 20)]
    if len(numbers) == 2:
        assert numbers == [10, 20]

    # Respects top_n
    top_one = pf.rank_hypotheses(commits, issues, top_n=1)
    assert len(top_one) == 1
    assert top_one[0]["issue_number"] == ranked[0]["issue_number"]


def test_rank_hypotheses_empty_inputs():
    sample_commit = [{"sha": "a" * 40, "short_sha": "aaaaaaa", "subject": "feat: add cache"}]
    sample_issue = [{"number": 1, "title": "Add cache", "body": "cache", "state": "OPEN", "url": "https://example.com/1"}]

    assert pf.rank_hypotheses([], [], top_n=5) == []
    assert pf.rank_hypotheses([], sample_issue, top_n=5) == []
    assert pf.rank_hypotheses(sample_commit, [], top_n=5) == []

    unrelated_issue = [{"number": 2, "title": "zzzzqqqqxxxx", "body": "vvvvwwwwjjjj", "state": "OPEN", "url": "https://example.com/2"}]
    assert pf.rank_hypotheses(sample_commit, unrelated_issue, top_n=5) == []


def test_render_markdown_non_empty_and_empty():
    empty_md = pf.render_markdown({"hypotheses": []})
    assert isinstance(empty_md, str)
    assert empty_md.strip() != ""

    hypotheses = [
        {
            "issue_number": 42,
            "issue_title": "Cache symbol graph",
            "issue_url": "https://github.com/example/repo/issues/42",
            "issue_state": "OPEN",
            "unlock_commits": [{"sha": "abc1234", "subject": "feat: add cache"}],
            "matched_primitives": ["cache"],
            "matched_tokens": ["cache", "symbol"],
            "score": 4.5,
            "confidence": "medium",
            "estimated_cost_before": "high",
            "estimated_cost_after": "low",
            "falsification_check": "Run benchmark with cache disabled vs enabled.",
        }
    ]
    md = pf.render_markdown({"hypotheses": hypotheses})
    assert isinstance(md, str)
    assert "42" in md
    assert "Cache symbol graph" in md


def test_main_cli_json_and_markdown(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    issues = [
        {
            "number": 7,
            "title": "Add cache index lookup",
            "body": "Reuse cache index for fast lookup.",
            "state": "OPEN",
            "url": "https://github.com/example/repo/issues/7",
        },
        {
            "number": 8,
            "title": "Add cache index lookup v2",
            "body": "Reuse cache index for fast lookup.",
            "state": "OPEN",
            "url": "https://github.com/example/repo/issues/8",
        },
    ]
    issues_file = tmp_path / "issues.json"
    issues_file.write_text(json.dumps(issues), encoding="utf-8")

    rc_json = pf.main([
        "--range",
        "HEAD..HEAD",
        "--issues-json",
        str(issues_file),
        "--capabilities",
        "cache index lookup",
        "--format",
        "json",
        "--top",
        "1",
    ])
    assert rc_json == 0
    out_json = capsys.readouterr().out
    payload = json.loads(out_json)
    if isinstance(payload, dict):
        items = payload.get("hypotheses", [])
    else:
        items = payload
    assert len(items) <= 1

    rc_md = pf.main([
        "--range",
        "HEAD..HEAD",
        "--issues-json",
        str(issues_file),
        "--capabilities",
        "cache index lookup",
        "--format",
        "markdown",
        "--top",
        "1",
    ])
    assert rc_md == 0
    out_md = capsys.readouterr().out
    assert isinstance(out_md, str) and out_md.strip() != ""


def test_addendum_iv_fields_and_feedback_rerank(tmp_path: Path, capsys: pytest.CaptureFixture[str]):
    issues = [
        {
            "number": 101,
            "title": "Add CI triage classifier",
            "body": "Automate deterministic CI failure triage.",
            "state": "OPEN",
            "labels": [{"name": "ci"}],
            "url": "https://example.com/issues/101",
        },
        {
            "number": 202,
            "title": "Add holdout regression eval",
            "body": "Track regression eval pack scores.",
            "state": "OPEN",
            "labels": [{"name": "eval"}],
            "url": "https://example.com/issues/202",
        },
    ]
    issues_file = tmp_path / "issues.json"
    issues_file.write_text(json.dumps(issues), encoding="utf-8")

    # Baseline without feedback
    rc = pf.main([
        "--range",
        "HEAD..HEAD",
        "--issues-json",
        str(issues_file),
        "--capabilities",
        "ci_triage",
        "--format",
        "json",
        "--top",
        "2",
    ])
    assert rc == 0
    data = json.loads(capsys.readouterr().out)
    assert data["feedback_applied"] is False
    assert data["experimental_capabilities"] == []
    h = data["hypotheses"][0]
    for field in (
        "problem_id",
        "old_blocker",
        "candidate_change",
        "cheapest_falsifying_experiment",
        "predicted_cost_delta",
        "predicted_speedup_ratio",
        "rank_delta",
        "score_delta",
        "experimental_capabilities",
    ):
        assert field in h
    assert h["problem_id"] == f"issue-{h['issue_number']}"
    assert isinstance(h["predicted_speedup_ratio"], float)
    assert h["predicted_speedup_ratio"] >= 1.0
    assert h["rank_delta"] == 0
    assert h["score_delta"] == 0.0

    # With feedback-json reranking
    feedback = {
        "experimental_capabilities": ["eval_pack"],
        "cost_deltas": {"202": 0.6},
        "penalized_issues": [101],
    }
    feedback_file = tmp_path / "feedback.json"
    feedback_file.write_text(json.dumps(feedback), encoding="utf-8")
    rc_fb = pf.main([
        "--range",
        "HEAD..HEAD",
        "--issues-json",
        str(issues_file),
        "--capabilities",
        "ci_triage",
        "--feedback-json",
        str(feedback_file),
        "--format",
        "json",
        "--top",
        "2",
    ])
    assert rc_fb == 0
    data_fb = json.loads(capsys.readouterr().out)
    assert data_fb["feedback_applied"] is True
    assert data_fb["experimental_capabilities"] == ["eval_pack"]
    assert data_fb["explicit_capabilities"] == ["ci_triage"]
    top_fb = data_fb["hypotheses"][0]
    assert top_fb["issue_number"] == 202
    assert top_fb["rank_delta"] > 0
    assert top_fb["score_delta"] > 0
    assert top_fb["experimental_capabilities"] == ["eval_pack"]
