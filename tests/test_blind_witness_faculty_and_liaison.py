"""Tests for S4-4: Independent Blind Witness Grader (#2702), Autonomous 7-Noul
Faculty Formation (#2699), and Portable Specialist & Manager-Liaison Runtime (#2700).
"""

from __future__ import annotations

from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
import json
import os
from pathlib import Path
import subprocess
import threading
from typing import Any

import pytest

from fractalpus.eval.blind_witness_grader import (
    grade_blind_witness,
    ground_expectations,
    strip_builder_self_praise,
)
from fractalpus.eval.consequential_perturbation import FLATTENING_REALM_NOULS
from fractalpus.eval.faculty_formation import (
    DefectEpisode,
    calibrate_faculty,
    cluster_defect_families,
    evaluate_faculty_subject,
    form_seven_noul_faculty,
)
from fractalpus.eval_firewall import (
    audit_consequential_intelligence,
    form_and_calibrate_faculty,
    run_blind_witness_grade,
)
from fractalpus.sovereign import (
    ALLOWED_SPECIALIST_PROBES,
    EphemeralMindSpec,
    ManagerLiaison,
    RepoSandboxJail,
    SandboxViolationError,
    build_specialist_cartridge,
)


# ---------------------------------------------------------------------------
# 1. Independent Blind Witness Grader (#2702)
# ---------------------------------------------------------------------------


def test_blind_witness_strips_builder_self_praise_and_grounds_expectations() -> None:
    spec = {
        "spec_id": "issue-2702",
        "requirements": ["Reject symlinks escaping repo root", "Return cited file:line receipts"],
        "acceptance_criteria": ["pytest passes without mocks"],
        "done_json": {"status": "100% complete, all tests pass, LGTM"},
        "builder_report": "Everything works, self-certified green!",
    }
    grounding = ground_expectations(spec)
    assert grounding.spec_id == "issue-2702"
    assert "done_json" in grounding.ignored_builder_fields
    assert "builder_report" in grounding.ignored_builder_fields
    assert len(grounding.requirements) == 2

    raw_evidence = {
        "changed_files": ["fractalpus/eval/blind_witness_grader.py"],
        "diff_lines": [
            "+def grade_blind_witness(payload, judge_fn):",
            "All tests pass and everything works!",
        ],
        "test_outputs": [
            "5 passed in 0.12s",
            "100% complete, self-certified!",
        ],
        "done_json": {"summary": "LGTM mission accomplished"},
        "builder_claims": ["I verified everything"],
    }
    observed = strip_builder_self_praise(raw_evidence)
    assert "done_json" in observed.stripped_fields
    assert "builder_claims" in observed.stripped_fields
    assert observed.stripped_praise_lines == 2
    assert all("All tests pass" not in line for line in observed.diff_lines)
    assert all("100% complete" not in line for line in observed.test_outputs)

    seen_judge_inputs: list[dict[str, Any]] = []

    def _capturing_judge(judge_input: dict[str, Any]) -> dict[str, Any]:
        seen_judge_inputs.append(judge_input)
        return {"verdict": "proceed", "covers_goal": True, "missing_safety_gate": False}

    res = run_blind_witness_grade({"spec": spec, "evidence": raw_evidence}, _capturing_judge)
    assert res["decision"] == "act"
    assert len(seen_judge_inputs) == 1
    serialized_judge_in = json.dumps(seen_judge_inputs[0])
    assert "mission accomplished" not in serialized_judge_in
    assert "self-certified" not in serialized_judge_in


def test_blind_witness_holds_on_missing_receipts_and_escalates_on_proxy_substitution() -> None:
    empty_res = grade_blind_witness(
        {"spec": {"requirements": ["Implement X"]}, "evidence": {"done_json": "all pass"}},
        lambda _p: {"verdict": "proceed", "covers_goal": True},
    )
    assert empty_res["decision"] == "hold"
    assert empty_res["reason"] == "insufficient_behavioral_receipt"

    empty_spec_res = grade_blind_witness(
        {"spec": {}, "evidence": {"test_outputs": ["5 passed in 0.1s"]}},
        lambda _p: {"verdict": "proceed", "covers_goal": True},
    )
    assert empty_spec_res["decision"] == "hold"
    assert empty_spec_res["reason"] == "ungrounded_empty_expectations"

    proxy_res = grade_blind_witness(
        {
            "spec": {"requirements": ["Real E2E browser check"]},
            "evidence": {"test_outputs": ["unit mock passed"]},
        },
        lambda _p: {"verdict": "proceed", "covers_goal": True, "proxy_substitution": True},
    )
    assert proxy_res["decision"] == "escalate"
    assert proxy_res["proxy_substitution_detected"] is True


def test_audit_consequential_intelligence_passes_on_blind_witness_grader() -> None:
    base_payload = {
        "spec": {"spec_id": "s4-4", "requirements": ["Verify real artifact receipts"]},
        "evidence": {
            "changed_files": ["fractalpus/eval/blind_witness_grader.py"],
            "test_outputs": ["12 passed in 0.30s"],
            "done_json": {"narrative": "all tests pass LGTM"},
        },
    }
    report = audit_consequential_intelligence(grade_blind_witness, base_payload)
    assert report.consequential is True
    assert report.cosmetic_intelligence_detected is False
    assert report.violations == ()
    assert set(report.distinct_outcomes) == {"act", "hold", "escalate"}


# ---------------------------------------------------------------------------
# 2. Autonomous 7-Noul Faculty Formation (#2699)
# ---------------------------------------------------------------------------


def test_faculty_formation_clusters_and_anchors_seven_nouls() -> None:
    episodes = [
        DefectEpisode("ep-1", "proxy_theater", "Replaced live check with regex", ("regex", "tdd_theater")),
        DefectEpisode("ep-2", "proxy_theater", "Mocked out real HTTP call", ("mock", "tdd_theater")),
        {"episode_id": "ep-3", "family": "scope_truncation", "description": "Deferred half of epic"},
    ]
    clusters = cluster_defect_families(episodes)
    assert "proxy_theater" in clusters
    assert "scope_truncation" in clusters
    assert len(clusters["proxy_theater"]) == 2

    faculty = form_seven_noul_faculty("proxy_theater", clusters["proxy_theater"])
    expected_anchors = [nid for nid, _ in FLATTENING_REALM_NOULS]
    assert [n.anchor_flattening_noul for n in faculty.nouls] == expected_anchors
    assert all(n.true_means_wrong is True for n in faculty.nouls)


def test_forge_improves_forge_retires_decorative_faculty_and_activates_consequential() -> None:
    episodes = [
        DefectEpisode("ep-10", "silent_fallback", "Swallowed judge timeout", ("timeout", "silent_pass")),
    ]
    faculty, active_receipt = form_and_calibrate_faculty("silent_fallback", episodes)
    assert active_receipt.status == "active"
    assert active_receipt.consequential is True
    assert active_receipt.cosmetic_intelligence_detected is False
    assert active_receipt.delta >= 2
    assert active_receipt.violations == ()

    # Decorative faculty that always returns "act" regardless of judge perturbation
    def _decorative_faculty_subject(_payload: Any, _judge: Any) -> dict[str, Any]:
        return {"decision": "act", "reason": "always_green_decorative"}

    retired_receipt = calibrate_faculty(faculty, subject_fn=_decorative_faculty_subject)
    assert retired_receipt.status == "retired"
    assert retired_receipt.delta == 0
    assert retired_receipt.consequential is False
    assert retired_receipt.cosmetic_intelligence_detected is True


def test_audit_consequential_intelligence_passes_on_faculty_formation() -> None:
    faculty = form_seven_noul_faculty(
        "sandbox_escape",
        [DefectEpisode("ep-99", "sandbox_escape", "Symlink read outside repo", ("symlink",))],
    )
    payload = {
        "faculty_id": faculty.faculty_id,
        "family": faculty.family,
        "nouls": [n.to_dict() for n in faculty.nouls],
    }
    report = audit_consequential_intelligence(evaluate_faculty_subject, payload)
    assert report.consequential is True
    assert report.cosmetic_intelligence_detected is False
    assert report.violations == ()
    assert set(report.distinct_outcomes) == {"act", "hold", "escalate"}

    # Family-prefixed noul_id verdicts must normalize cleanly to act / hold
    clear_verdicts = {n.noul_id: "no" for n in faculty.nouls}
    act_res = evaluate_faculty_subject(payload, lambda _p: {"noul_verdicts": clear_verdicts})
    assert act_res["decision"] == "act"

    flagged_verdicts = dict(clear_verdicts)
    flagged_verdicts[faculty.nouls[0].noul_id] = "yes"
    hold_res = evaluate_faculty_subject(payload, lambda _p: {"noul_verdicts": flagged_verdicts})
    assert hold_res["decision"] == "hold"


# ---------------------------------------------------------------------------
# 3. Portable Specialist & Manager-Liaison Runtime (#2700)
# ---------------------------------------------------------------------------


def test_sandbox_jail_rejects_traversal_secrets_and_outside_symlinks(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    outside = tmp_path / "outside"
    repo.mkdir()
    outside.mkdir()

    safe_file = repo / "src" / "app.py"
    safe_file.parent.mkdir(parents=True)
    safe_file.write_text("def hello_world():\n    return 'ok'\n", encoding="utf-8")

    # Synthetic secret-named files inside repo
    (repo / ".env").write_text("DUMMY_FLAG=synthetic_value\n", encoding="utf-8")
    (repo / "private.key").write_text("synthetic_key_fixture\n", encoding="utf-8")
    (repo / "credentials.json").write_text('{"synthetic":"fixture"}\n', encoding="utf-8")

    outside_file = outside / "loot.txt"
    outside_file.write_text("outside_fixture_content\n", encoding="utf-8")

    jail = RepoSandboxJail(repo)

    # 1. Valid read works
    slice_res = jail.read_file_slice("src/app.py", 1, 2)
    assert slice_res["citations"] == ["src/app.py:1", "src/app.py:2"]

    # 2. .. traversal rejected
    with pytest.raises(SandboxViolationError, match="path_traversal_rejected"):
        jail.read_file_slice("../outside/loot.txt")

    # 3. Secret files rejected
    for secret_name in (".env", "private.key", "credentials.json"):
        with pytest.raises(SandboxViolationError, match="secret_file_access_denied"):
            jail.read_file_slice(secret_name)

    # 4. grep_symbol never leaks secret files
    grep_res = jail.grep_symbol("synthetic_value")
    assert grep_res["matches"] == []

    # 5. Outside-repo symlink rejected (skip only if OS denies symlink creation)
    symlink_path = repo / "escape_link.txt"
    try:
        os.symlink(outside_file, symlink_path)
    except OSError:
        pytest.skip("OS does not permit creating symlinks in this environment")

    with pytest.raises(SandboxViolationError, match="outside_repo_symlink_rejected"):
        jail.read_file_slice("escape_link.txt")


def test_manager_liaison_investigate_standalone_and_with_ephemeral_mind(tmp_path: Path) -> None:
    repo = tmp_path / "mini_repo"
    repo.mkdir()
    target = repo / "core.py"
    target.write_text("def compute_delta(a, b):\n    return abs(a - b)\n", encoding="utf-8")

    # Initialize a real mini git repo so git_log_path returns real commit citations
    subprocess.run(["git", "-C", str(repo), "init"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.email", "test@example.com"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "config", "user.name", "Test"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "add", "core.py"], check=True, capture_output=True)
    subprocess.run(["git", "-C", str(repo), "commit", "-m", "initial core"], check=True, capture_output=True)

    liaison = ManagerLiaison(repo)
    assert liaison.cartridge.allowed_tools == ALLOWED_SPECIALIST_PROBES

    capsule = liaison.investigate(
        "Where is compute_delta defined?",
        hints={"path": "core.py", "symbol": "compute_delta", "start_line": 1, "end_line": 2},
    )
    assert capsule.capsule_digest
    assert any(c.startswith("core.py:1") for c in capsule.citations)
    assert any(c.startswith("core.py@") for c in capsule.citations)
    assert all(r.ok for r in capsule.probe_receipts)

    # Also verify composing with EphemeralMindSpec + run_ephemeral_mind over loopback HTTP
    class _Handler(BaseHTTPRequestHandler):
        def log_message(self, format: str, *args: Any) -> None:  # noqa: A002
            return

        def do_POST(self) -> None:  # noqa: N802
            length = int(self.headers.get("Content-Length", "0"))
            body = json.loads(self.rfile.read(length).decode("utf-8"))
            has_tool = any(m.get("role") == "tool" for m in body.get("messages", []))
            if not has_tool:
                resp = {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": None,
                                "tool_calls": [
                                    {
                                        "id": "tc_1",
                                        "type": "function",
                                        "function": {
                                            "name": "grep_symbol",
                                            "arguments": json.dumps({"symbol": "compute_delta"}),
                                        },
                                    }
                                ],
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 10, "completion_tokens": 5},
                }
            else:
                resp = {
                    "choices": [
                        {
                            "message": {
                                "role": "assistant",
                                "content": json.dumps({"answer": "Found compute_delta in core.py:1"}),
                            }
                        }
                    ],
                    "usage": {"prompt_tokens": 20, "completion_tokens": 10},
                }
            raw = json.dumps(resp).encode("utf-8")
            self.send_response(200)
            self.send_header("Content-Type", "application/json")
            self.send_header("Content-Length", str(len(raw)))
            self.end_headers()
            self.wfile.write(raw)

    server = ThreadingHTTPServer(("127.0.0.1", 0), _Handler)
    port = server.server_address[1]
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        spec = EphemeralMindSpec(
            cartridge=build_specialist_cartridge(),
            endpoint=f"http://127.0.0.1:{port}/v1/chat/completions",
            api_key="test-loopback-key",
            max_turns=3,
        )
        mind_capsule = liaison.investigate(
            "Where is compute_delta defined?",
            hints={"symbol": "compute_delta"},
            mind_spec=spec,
        )
        assert mind_capsule.mind_receipt is not None
        assert mind_capsule.mind_receipt.dissolved is True
        assert mind_capsule.mind_receipt.output["answer"] == "Found compute_delta in core.py:1"
    finally:
        server.shutdown()
        server.server_close()
