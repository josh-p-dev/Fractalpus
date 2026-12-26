"""Real behavioral tests for R49-2 Self-Tooling & Evolutionary Brain core.

Covers:
- fractalpus.octopus_brain.ledger
- fractalpus.octopus_brain.promote_gate
- fractalpus.octopus_brain.cycle
"""

from __future__ import annotations

import hashlib
import hmac
import json
import os
import secrets
import subprocess
import sys
import tempfile
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from threading import Barrier

import pytest

from fractalpus.octopus_brain import promote_gate as gate

from fractalpus.octopus_brain import (
    ORGAN_CAPABILITY_IDS,
    TIER_A_SAFE,
    TIER_B_CONFIRM,
    VALID_ORGAN_STATES,
    approve_tier_b_candidate,
    classify_invention,
    emit_organ_event,
    execute_promoted_tool,
    read_ledger_events,
    rollback_promotion,
    run_self_tooling_cycle,
    shadow_verify_and_promote,
    summarize_organ_ledger,
)


# ---------------------------------------------------------------------------
# ledger.py
# ---------------------------------------------------------------------------


def test_ledger_constants_match_contract() -> None:
    expected_organs = (
        "cognitive_profiler",
        "library_compressor",
        "invention_synthesizer",
        "map_elites",
        "evolution",
        "autophagy",
    )
    assert tuple(ORGAN_CAPABILITY_IDS) == expected_organs
    assert tuple(VALID_ORGAN_STATES) == (
        "available",
        "enabled",
        "invoked",
        "effective",
    )


def test_emit_organ_event_atomic_jsonl_and_schema(tmp_path: Path) -> None:
    caller_detail = {"note": "profiled repo", "items": [1, 2]}
    record = emit_organ_event(
        tmp_path,
        capability_id="cognitive_profiler",
        state="effective",
        kind="organ",
        tokens_saved_est=120,
        ms_saved=45.5,
        detail=caller_detail,
        execution_id="exec-001",
        parent_event_id="parent-abc",
        provenance="live",
    )

    # Caller dict must not be mutated.
    assert "tokens_saved_est" not in caller_detail
    assert "ms_saved" not in caller_detail

    required_keys = {
        "schema_version",
        "timestamp_utc",
        "event_id",
        "execution_id",
        "parent_event_id",
        "capability_id",
        "kind",
        "state",
        "provenance",
        "detail",
    }
    assert required_keys.issubset(record.keys())
    assert record["schema_version"] == "1.0"
    assert record["execution_id"] == "exec-001"
    assert record["parent_event_id"] == "parent-abc"
    assert record["capability_id"] == "cognitive_profiler"
    assert record["kind"] == "organ"
    assert record["state"] == "effective"
    assert record["provenance"] == "live"
    assert record["detail"]["note"] == "profiled repo"
    assert record["detail"]["items"] == [1, 2]
    assert record["detail"]["tokens_saved_est"] == 120
    assert record["detail"]["ms_saved"] == pytest.approx(45.5)
    assert record["timestamp_utc"].endswith("Z")
    assert len(record["event_id"]) >= 8

    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file()
    lines = ledger_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    persisted = json.loads(lines[0])
    assert persisted == record


@pytest.mark.parametrize("bad_state", ["", "unknown", "promoted", "EFFECTIVE"])
def test_emit_organ_event_invalid_state_raises_value_error(
    tmp_path: Path, bad_state: str
) -> None:
    with pytest.raises(ValueError):
        emit_organ_event(
            tmp_path,
            capability_id="cognitive_profiler",
            state=bad_state,
        )


def test_read_ledger_events_missing_skips_malformed_and_filters(
    tmp_path: Path,
) -> None:
    # Missing file returns [].
    assert read_ledger_events(tmp_path) == []

    first = emit_organ_event(
        tmp_path,
        capability_id="cognitive_profiler",
        state="invoked",
        execution_id="w1",
    )
    second = emit_organ_event(
        tmp_path,
        capability_id="autophagy",
        state="effective",
        execution_id="w1",
    )

    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    with ledger_path.open("a", encoding="utf-8") as fh:
        fh.write("\n")
        fh.write("   \n")
        fh.write("{not-valid-json\n")
        fh.write("12345\n")

    all_events = read_ledger_events(tmp_path)
    event_ids = [e["event_id"] for e in all_events]
    assert first["event_id"] in event_ids
    assert second["event_id"] in event_ids
    assert len([e for e in all_events if isinstance(e, dict) and "event_id" in e]) == 2

    filtered = read_ledger_events(tmp_path, capability_id="autophagy")
    assert len(filtered) == 1
    assert filtered[0]["event_id"] == second["event_id"]


def test_summarize_organ_ledger_aggregates_counts_savings_waves_and_timestamps(
    tmp_path: Path,
) -> None:
    assert summarize_organ_ledger(tmp_path) == {}

    e1 = emit_organ_event(
        tmp_path,
        capability_id="library_compressor",
        state="invoked",
        tokens_saved_est=10,
        ms_saved=1.5,
        execution_id="wave-1",
    )
    emit_organ_event(
        tmp_path,
        capability_id="library_compressor",
        state="effective",
        tokens_saved_est=90,
        ms_saved=8.5,
        execution_id="wave-1",
    )
    e3 = emit_organ_event(
        tmp_path,
        capability_id="library_compressor",
        state="effective",
        tokens_saved_est=50,
        ms_saved=5.0,
        execution_id="wave-2",
    )
    # Events with empty execution_id count as observation_waves == 1.
    emit_organ_event(
        tmp_path,
        capability_id="evolution",
        state="invoked",
        tokens_saved_est=5,
        ms_saved=2.0,
        execution_id="",
    )
    emit_organ_event(
        tmp_path,
        capability_id="evolution",
        state="effective",
        tokens_saved_est=15,
        ms_saved=3.0,
        execution_id="",
    )

    summary = summarize_organ_ledger(tmp_path)
    lc = summary["library_compressor"]
    assert lc["available"] == 0
    assert lc["enabled"] == 0
    assert lc["invoked"] == 1
    assert lc["effective"] == 2
    assert lc["tokens_saved_est"] == 140
    assert lc["ms_saved"] == pytest.approx(13.5)
    assert lc["observation_waves"] == 2
    assert lc["first_ts"] == e1["timestamp_utc"]
    assert lc["last_ts"] == e3["timestamp_utc"]
    assert lc["first_ts"] <= lc["last_ts"]

    evo = summary["evolution"]
    assert evo["invoked"] == 1
    assert evo["effective"] == 1
    assert evo["tokens_saved_est"] == 15
    assert evo["ms_saved"] == pytest.approx(3.0)
    assert evo["observation_waves"] == 1


# ---------------------------------------------------------------------------
# promote_gate.py
# ---------------------------------------------------------------------------


def test_classify_invention_tier_a_safe_cases(tmp_path: Path) -> None:
    transform_cand = {
        "candidate_id": "dedupe-local",
        "kind": "tool",
        "transform": "dedupe_lines",
        "side_effects": "local_transform",
    }
    res1 = classify_invention(transform_cand, tmp_path)
    assert res1["tier"] == TIER_A_SAFE
    assert res1["safe"] is True
    assert res1["reasons"] == []

    ast_cand = {
        "candidate_id": "local-add",
        "ast": {"op": "ADD", "args": [{"op": "CONST", "args": [1]}, {"op": "VAR", "args": ["x"]}]},
        "sample_input": {"x": 2},
        "side_effects": "read_only",
    }
    assert shadow_verify_and_promote(ast_cand, tmp_path)["tier"] == TIER_A_SAFE
    assert execute_promoted_tool("local-add", tmp_path, inputs={"x": 4})["output"] == 5


@pytest.mark.parametrize("spec", [
    {"command": [sys.executable, "--version"]},
    {"commands": [[sys.executable, "--version"]]},
    {"steps": [{"command": [sys.executable, "--version"]}]},
    {"command_template": "echo hello"},
    {"transform": "upper", "shell": "echo hello"},
    {"transform": "upper", "command": [sys.executable, "--version"]},
    {"transform": "upper", "side_effects": None},
    {"transform": "upper", "side_effects": []},
    {"transform": "unknown"},
    {"ast": {"op": "EXEC", "args": []}},
    {"ast": {"op": "CONST", "args": [1], "command": "echo hello"}},
])
def test_unsafe_spec_never_reaches_shadow(tmp_path: Path, spec: dict, monkeypatch) -> None:
    monkeypatch.setattr(
        tempfile, "TemporaryDirectory", lambda *a, **kw: pytest.fail("shadow temp dir created")
    )
    monkeypatch.setattr(subprocess, "run", lambda *a, **kw: pytest.fail("subprocess ran"))
    candidate = {"candidate_id": "fenced", "side_effects": "pure", **spec}
    receipt = shadow_verify_and_promote(candidate, tmp_path)
    assert receipt["tier"] == TIER_B_CONFIRM
    assert json.loads(Path(receipt["pending_path"]).read_bytes())["candidate"] == candidate
    assert not (tmp_path / ".ops" / "octopus_tools" / "active" / "fenced.json").exists()
    assert not (tmp_path / ".ops" / "octopus_tools" / "rollback" / "fenced.json").exists()


def test_undeclared_effects_always_require_confirmation(tmp_path: Path) -> None:
    for operation in ({"command": [sys.executable, "--version"]}, {"transform": "strip"}):
        assert classify_invention(operation, tmp_path)["tier"] == TIER_B_CONFIRM


def test_exit_five_never_retries_in_repo(tmp_path: Path, monkeypatch) -> None:
    # Pure Tier-A candidates fail via real invalid input (subprocesses are fenced to TIER_B_CONFIRM).
    real_tempdir = tempfile.TemporaryDirectory
    seen: list[Path] = []

    def tracking_tempdir(*args, **kwargs):
        td = real_tempdir(*args, **kwargs)
        seen.append(Path(td.name))
        return td

    monkeypatch.setattr(tempfile, "TemporaryDirectory", tracking_tempdir)
    result = shadow_verify_and_promote(
        {
            "candidate_id": "exit5",
            "transform": "json_format",
            "sample_input": {"text": "{invalid"},
            "side_effects": "pure",
        },
        tmp_path,
    )
    assert result["status"] == "rejected"
    assert result["shadow_receipt"]["run1_exit_code"] != 0
    assert result["shadow_receipt"]["run2_exit_code"] != 0
    assert len(seen) == len(set(seen)) == 2
    assert tmp_path.resolve() not in {p.resolve() for p in seen}
    assert not (tmp_path / ".ops" / "octopus_tools" / "active" / "exit5.json").exists()


@pytest.mark.parametrize("name", [
    "CON", "prn.log", "AUX", "nUl", "COM1", "com9.ext", "lpt1", "LPT9",
    "report:old", "../other", "x\\y", "bad.", "CON .txt",
])
def test_unsafe_candidate_names_fail_before_writes(tmp_path: Path, name: str) -> None:
    with pytest.raises(ValueError, match="candidate_id"):
        shadow_verify_and_promote({"candidate_id": name, "command": ["echo"]}, tmp_path)
    assert not (tmp_path / ".ops").exists()


@pytest.mark.parametrize(
    "label,candidate",
    [
        (
            "network_curl",
            {"candidate_id": "net-1", "command": "curl https://example.com"},
        ),
        (
            "network_url",
            {"candidate_id": "net-2", "script": "url = 'https://api.example.com/v1'"},
        ),
        (
            "network_flag",
            {
                "candidate_id": "net-3",
                "transform": "dedupe_lines",
                "touches_network": True,
            },
        ),
        (
            "destructive_rm",
            {"candidate_id": "del-1", "command": "rm -rf /tmp/scratch"},
        ),
        (
            "destructive_git_reset",
            {"candidate_id": "del-2", "command": "git reset --hard HEAD~1"},
        ),
        (
            "destructive_flag",
            {
                "candidate_id": "del-3",
                "transform": "sort_lines",
                "destructive": True,
            },
        ),
        (
            "auth_dotenv",
            {"candidate_id": "auth-1", "target_paths": [".env"]},
        ),
        (
            "auth_ssh",
            {"candidate_id": "auth-2", "command": "cat ~/.ssh/id_rsa"},
        ),
        (
            "auth_flag",
            {
                "candidate_id": "auth-3",
                "transform": "strip",
                "requires_auth": True,
            },
        ),
        (
            "path_traversal",
            {
                "candidate_id": "trav-1",
                "transform": "sort_lines",
                "target_paths": ["../outside.txt"],
            },
        ),
        (
            "unknown_side_effects",
            {
                "candidate_id": "se-1",
                "transform": "sort_lines",
                "side_effects": "sends_webhook_alert",
            },
        ),
    ],
)
def test_classify_invention_tier_b_confirm_cases(
    tmp_path: Path, label: str, candidate: dict
) -> None:
    res = classify_invention(candidate, tmp_path)
    assert res["tier"] == TIER_B_CONFIRM, f"Expected TIER_B_CONFIRM for {label}: {res}"
    assert res["safe"] is False
    assert isinstance(res["reasons"], list) and len(res["reasons"]) >= 1


def test_shadow_verify_and_promote_tier_a_regular_tool(tmp_path: Path) -> None:
    candidate = {
        "candidate_id": "sort-lines-tool",
        "kind": "tool",
        "transform": "sort_lines",
        "sample_input": "b\na\nc\n",
        "side_effects": "local_transform",
    }
    res = shadow_verify_and_promote(candidate, tmp_path, execution_id="exec-a1")

    assert res["status"] == "promoted"
    assert res["tier"] == TIER_A_SAFE
    assert res["candidate_id"] == "sort-lines-tool"
    assert res["smartscript_path"] is None
    assert isinstance(res["toast"], str) and len(res["toast"]) > 0
    assert isinstance(res["shadow_receipt"], dict)

    active_path = tmp_path / ".ops" / "octopus_tools" / "active" / "sort-lines-tool.json"
    rollback_path = (
        tmp_path / ".ops" / "octopus_tools" / "rollback" / "sort-lines-tool.json"
    )
    smartscript_path = tmp_path / ".ops" / "smartscripts" / "sort-lines-tool.json"

    assert active_path.is_file()
    assert rollback_path.is_file()
    assert not smartscript_path.exists()

    rb = json.loads(rollback_path.read_text(encoding="utf-8"))
    assert rb["rolled_back"] is False


def test_shadow_verify_and_promote_tier_a_smartscript(tmp_path: Path) -> None:
    candidate = {
        "candidate_id": "dedupe-smart",
        "kind": "smartscript",
        "transform": "dedupe_lines",
        "side_effects": "deterministic",
    }
    res = shadow_verify_and_promote(candidate, tmp_path, execution_id="exec-ss1")

    assert res["status"] == "promoted"
    assert res["tier"] == TIER_A_SAFE
    assert res["smartscript_path"] is not None

    active_path = tmp_path / ".ops" / "octopus_tools" / "active" / "dedupe-smart.json"
    smartscript_path = tmp_path / ".ops" / "smartscripts" / "dedupe-smart.json"
    rollback_path = tmp_path / ".ops" / "octopus_tools" / "rollback" / "dedupe-smart.json"

    assert active_path.is_file()
    assert smartscript_path.is_file()
    assert rollback_path.is_file()


@pytest.fixture
def operator_key(monkeypatch) -> bytes:
    key = secrets.token_bytes(32)
    monkeypatch.setenv("FRACTALPUS_OCTOPUS_APPROVAL_KEY_HEX", key.hex())
    return key


def _sign(key: bytes, repo: Path, queued: dict, reason: str = "") -> str:
    # Independent operator side of the wire format. Check the content before signing.
    candidate = json.loads(Path(queued["pending_path"]).read_bytes())["candidate"]
    canonical = json.dumps(candidate, sort_keys=True, separators=(",", ":")).encode()
    digest = hashlib.sha256(canonical).hexdigest()
    assert digest == queued["candidate_sha256"]
    message = json.dumps([
        "octopus-tier-b-v1", "approve", str(repo.resolve()), queued["candidate_id"],
        digest, queued["approval_nonce"], "maintainer-1", reason,
    ], separators=(",", ":"))
    return hmac.digest(key, message.encode(), "sha256").hex()


def test_signed_string_command_still_requires_structured_argv(tmp_path: Path, operator_key: bytes) -> None:
    candidate = {"candidate_id": "quoted", "command": f'"{sys.executable}" --version'}
    queued = shadow_verify_and_promote(candidate, tmp_path)
    with pytest.raises(ValueError, match="structured argv"):
        approve_tier_b_candidate(
            "quoted", tmp_path, approved_by="maintainer-1",
            approval_token=_sign(operator_key, tmp_path, queued),
        )
    assert Path(queued["pending_path"]).is_file()
    assert not (tmp_path / ".ops/octopus_tools/active/quoted.json").exists()


def test_execute_promoted_tool_transform_and_command(tmp_path: Path, operator_key: bytes) -> None:
    # 1. Transform tool
    transform_cand = {
        "candidate_id": "exec-dedupe",
        "kind": "tool",
        "transform": "dedupe_lines",
        "side_effects": "local_transform",
    }
    promoted_t = shadow_verify_and_promote(transform_cand, tmp_path)
    assert promoted_t["status"] == "promoted"

    res_t = execute_promoted_tool(
        "exec-dedupe",
        tmp_path,
        inputs={"text": "alpha\nbeta\nalpha\ngamma\n", "stdin": "alpha\nbeta\nalpha\ngamma\n"},
    )
    assert res_t["status"] == "ok"
    assert res_t["exit_code"] == 0
    assert res_t["output"] is not None
    assert "alpha" in str(res_t["output"])
    assert str(res_t["output"]).count("alpha") == 1
    assert isinstance(res_t["output_sha256"], str) and len(res_t["output_sha256"]) == 64

    # 2. Command tool
    cmd_cand = {
        "candidate_id": "exec-cmd",
        "kind": "tool",
        "command": [
            sys.executable,
            "-c",
            "import sys; print('ECHO:' + sys.stdin.read().strip())",
        ],
        "side_effects": "local_read",
    }
    promoted_c = shadow_verify_and_promote(cmd_cand, tmp_path)
    assert promoted_c["status"] == "pending_approval"
    approve_tier_b_candidate(
        "exec-cmd", tmp_path, approved_by="maintainer-1",
        approval_token=_sign(operator_key, tmp_path, promoted_c),
    )

    res_c = execute_promoted_tool(
        "exec-cmd",
        tmp_path,
        inputs={"stdin": "hello-brain"},
    )
    assert res_c["status"] == "ok"
    assert res_c["exit_code"] == 0
    assert "ECHO:hello-brain" in str(res_c["output"])
    assert "ECHO:hello-brain" in res_c["stdout"]
    assert isinstance(res_c["output_sha256"], str) and len(res_c["output_sha256"]) == 64
    assert res_c["output_sha256"] == hashlib.sha256(
        str(res_c["output"]).encode("utf-8")
    ).hexdigest()


def test_rollback_promotion_removes_created_and_restores_overwritten(
    tmp_path: Path,
) -> None:
    # Case A: newly created tool + smartscript are removed on rollback.
    new_cand = {
        "candidate_id": "rb-new",
        "kind": "smartscript",
        "transform": "sort_lines",
        "side_effects": "pure",
    }
    promoted_new = shadow_verify_and_promote(new_cand, tmp_path)
    assert promoted_new["status"] == "promoted"

    active_new = tmp_path / ".ops" / "octopus_tools" / "active" / "rb-new.json"
    smart_new = tmp_path / ".ops" / "smartscripts" / "rb-new.json"
    rb_new_path = tmp_path / ".ops" / "octopus_tools" / "rollback" / "rb-new.json"
    assert active_new.is_file()
    assert smart_new.is_file()

    rb_res_new = rollback_promotion("rb-new", tmp_path)
    assert rb_res_new["status"] == "rolled_back"
    assert not active_new.exists()
    assert not smart_new.exists()
    assert json.loads(rb_new_path.read_text(encoding="utf-8"))["rolled_back"] is True

    # Case B: previously existing overwritten files are restored byte-for-byte.
    active_ov = tmp_path / ".ops" / "octopus_tools" / "active" / "rb-overwrite.json"
    smart_ov = tmp_path / ".ops" / "smartscripts" / "rb-overwrite.json"
    active_ov.parent.mkdir(parents=True, exist_ok=True)
    smart_ov.parent.mkdir(parents=True, exist_ok=True)
    prior_active = '{"sentinel": "prior-active-v1"}\n'
    prior_smart = '{"sentinel": "prior-smart-v1"}\n'
    active_ov.write_text(prior_active, encoding="utf-8")
    smart_ov.write_text(prior_smart, encoding="utf-8")

    ov_cand = {
        "candidate_id": "rb-overwrite",
        "kind": "smartscript",
        "transform": "dedupe_lines",
        "side_effects": "pure",
    }
    promoted_ov = shadow_verify_and_promote(ov_cand, tmp_path)
    assert promoted_ov["status"] == "promoted"
    assert active_ov.read_text(encoding="utf-8") != prior_active
    assert smart_ov.read_text(encoding="utf-8") != prior_smart

    rb_res_ov = rollback_promotion("rb-overwrite", tmp_path)
    assert rb_res_ov["status"] == "rolled_back"
    assert active_ov.read_text(encoding="utf-8") == prior_active
    assert smart_ov.read_text(encoding="utf-8") == prior_smart
    rb_ov_path = tmp_path / ".ops" / "octopus_tools" / "rollback" / "rb-overwrite.json"
    assert json.loads(rb_ov_path.read_text(encoding="utf-8"))["rolled_back"] is True


def test_shadow_verify_and_promote_tier_b_fail_closed(tmp_path: Path) -> None:
    tier_b_cand = {
        "candidate_id": "net-fetch-tool",
        "kind": "tool",
        "command": "curl https://example.com/data.json",
        "touches_network": True,
    }
    res = shadow_verify_and_promote(tier_b_cand, tmp_path, execution_id="exec-b1")

    assert res["status"] == "pending_approval"
    assert res["tier"] == TIER_B_CONFIRM
    assert res["candidate_id"] == "net-fetch-tool"
    assert isinstance(res["reasons"], list) and len(res["reasons"]) >= 1

    pending_path = (
        tmp_path / ".ops" / "octopus_tools" / "pending_approval" / "net-fetch-tool.json"
    )
    active_path = tmp_path / ".ops" / "octopus_tools" / "active" / "net-fetch-tool.json"
    assert pending_path.is_file()
    assert not active_path.exists()


def test_approve_tier_b_candidate_validation_and_promotion(tmp_path: Path, operator_key: bytes) -> None:
    # Valid approval promotes pending -> active and records rollback manifest.
    cand = {
        "candidate_id": "gated-tool",
        "kind": "tool",
        "command": [sys.executable, "--version"],
    }
    queued = shadow_verify_and_promote(cand, tmp_path, execution_id="exec-b2")
    assert queued["status"] == "pending_approval"

    pending_path = (
        tmp_path / ".ops" / "octopus_tools" / "pending_approval" / "gated-tool.json"
    )
    active_path = tmp_path / ".ops" / "octopus_tools" / "active" / "gated-tool.json"
    rollback_path = tmp_path / ".ops" / "octopus_tools" / "rollback" / "gated-tool.json"
    assert pending_path.is_file()
    assert not active_path.exists()

    reason = "Reviewed exact argv"
    token = _sign(operator_key, tmp_path, queued, reason)
    for kwargs in (
        {}, {"approved_by": "human"},
        {"approved_by": "maintainer-1", "approval_token": queued["candidate_sha256"]},
        {"approved_by": "someone-else", "approval_token": token},
    ):
        with pytest.raises(PermissionError, match="Operator confirmation required"):
            approve_tier_b_candidate("gated-tool", tmp_path, reason=reason, **kwargs)
    original = pending_path.read_bytes()
    altered = json.loads(original)
    altered["candidate"]["command"] = [sys.executable, "-V"]
    pending_path.write_text(json.dumps(altered), encoding="utf-8")
    with pytest.raises(PermissionError):
        approve_tier_b_candidate(
            "gated-tool", tmp_path, approved_by="maintainer-1", reason=reason, approval_token=token,
        )
    assert not active_path.exists()
    pending_path.write_bytes(original)

    approved = approve_tier_b_candidate(
        "gated-tool",
        tmp_path,
        approved_by="maintainer-1",
        reason=reason,
        approval_token=token,
    )
    assert approved["status"] == "promoted"
    assert approved["tier"] == TIER_B_CONFIRM
    assert approved["approved_by"] == "maintainer-1"
    assert approved["reason"] == reason
    assert not pending_path.exists()
    assert active_path.is_file()
    assert rollback_path.is_file()

    rb = json.loads(rollback_path.read_text(encoding="utf-8"))
    assert rb["approved_by"] == "maintainer-1"
    assert rb["reason"] == reason
    assert token not in active_path.read_text(encoding="utf-8")
    shadow_verify_and_promote(cand, tmp_path)
    with pytest.raises(PermissionError):
        approve_tier_b_candidate(
            "gated-tool", tmp_path, approved_by="maintainer-1", reason=reason, approval_token=token,
        )
    active = json.loads(active_path.read_bytes())
    active["candidate"]["command"] = [sys.executable, "-V"]
    active_path.write_text(json.dumps(active), encoding="utf-8")
    with pytest.raises(PermissionError):
        execute_promoted_tool("gated-tool", tmp_path)
    active["tier"] = TIER_A_SAFE
    active_path.write_text(json.dumps(active), encoding="utf-8")
    with pytest.raises(PermissionError):
        execute_promoted_tool("gated-tool", tmp_path)


# ---------------------------------------------------------------------------
# Promotion and rollback transactions
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("tier_b", [False, True])
@pytest.mark.parametrize("failure", ["rollback", "smartscripts"])
def test_promotion_compensates_failure(
    tmp_path: Path, monkeypatch, operator_key: bytes, tier_b: bool, failure: str,
) -> None:
    old = {"candidate_id": "txn", "kind": "smartscript", "transform": "strip", "side_effects": "pure"}
    original = shadow_verify_and_promote(old, tmp_path)
    paths = [Path(original[key]) for key in ("active_path", "smartscript_path", "rollback_path")]
    previous = {path: path.read_bytes() for path in paths}
    replacement = dict(old, transform="upper")
    if tier_b:
        replacement["requires_auth"] = True
        queued = shadow_verify_and_promote(replacement, tmp_path)
        pending = Path(queued["pending_path"])
        previous[pending] = pending.read_bytes()
        token = _sign(operator_key, tmp_path, queued)

    real_write = gate._write_json_atomic
    writes = []

    def inject(path, data):
        writes.append(path)
        if path.parent.name == failure and path.suffix == ".json":
            assert paths[2].with_suffix(".journal").is_file()
            if failure == "smartscripts":
                assert paths[0].read_bytes() != previous[paths[0]]
            raise OSError("injected failure")
        real_write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(gate, "_write_json_atomic", inject)
        with pytest.raises(OSError, match="injected failure"):
            if tier_b:
                approve_tier_b_candidate(
                    "txn", tmp_path, approved_by="maintainer-1", approval_token=token,
                )
            else:
                shadow_verify_and_promote(replacement, tmp_path)
    assert writes[:2] == [paths[2].with_suffix(".journal"), paths[2]]
    assert {p: p.read_bytes() for p in previous} == previous
    assert not paths[2].with_suffix(".journal").exists()
    assert rollback_promotion("txn", tmp_path)["status"] == "rolled_back"
    assert not paths[0].exists() and not paths[1].exists()


def test_two_writers_leave_one_coherent_rollback(tmp_path: Path) -> None:
    start = Barrier(2)

    def promote(transform):
        candidate = {
            "candidate_id": "shared", "transform": transform,
            "side_effects": "pure", "kind": "smartscript",
        }
        start.wait(timeout=10)
        return shadow_verify_and_promote(candidate, tmp_path)

    with ThreadPoolExecutor(max_workers=2) as pool:
        first, second = pool.map(promote, ("upper", "lower"))
    active = Path(first["active_path"])
    smart = Path(second["smartscript_path"])
    assert active.read_bytes() == smart.read_bytes()
    latest = json.loads(active.read_bytes())["candidate"]["transform"]
    rollback_promotion("shared", tmp_path)
    assert active.read_bytes() == smart.read_bytes()
    previous = json.loads(active.read_bytes())["candidate"]["transform"]
    assert {latest, previous} == {"upper", "lower"}


def test_interrupted_compensation_recovered_before_next_read(tmp_path: Path, monkeypatch) -> None:
    old = {"candidate_id": "recover", "kind": "smartscript", "transform": "lower", "side_effects": "pure"}
    prior = shadow_verify_and_promote(old, tmp_path)
    paths = [Path(prior[k]) for k in ("active_path", "smartscript_path", "rollback_path")]
    before = [p.read_bytes() for p in paths]
    write = gate._write_atomic
    failed = False

    def interrupt(path, data):
        nonlocal failed
        if path == paths[1]:
            failed = True
        if failed:
            raise OSError("storage unavailable")
        write(path, data)

    with monkeypatch.context() as patch:
        patch.setattr(gate, "_write_atomic", interrupt)
        with pytest.raises(OSError, match="storage unavailable"):
            shadow_verify_and_promote(dict(old, transform="upper"), tmp_path)
    journal = paths[2].with_suffix(".journal")
    assert journal.is_file()
    assert paths[0].read_bytes() != before[0]
    assert execute_promoted_tool("recover", tmp_path, inputs={"text": "HELLO"})["output"] == "hello"
    assert [p.read_bytes() for p in paths] == before
    assert not journal.exists()


def test_rollback_preflights_all_destinations_and_compensates(tmp_path: Path, monkeypatch) -> None:
    candidate = {"candidate_id": "foo", "kind": "smartscript", "transform": "strip", "side_effects": "pure"}
    receipt = shadow_verify_and_promote(candidate, tmp_path)
    manifest = Path(receipt["rollback_path"])
    active = Path(receipt["active_path"])
    script = Path(receipt["smartscript_path"])
    other = tmp_path / "outside.json"
    other.write_bytes(b"untouched")
    original = manifest.read_bytes()
    for invalid in (other, script.with_name("other.json"), script.parent / ".." / script.parent.name / script.name):
        corrupted = json.loads(original)
        corrupted["files"][1]["path"] = str(invalid)
        manifest.write_text(json.dumps(corrupted), encoding="utf-8")
        with pytest.raises(ValueError, match="destination"):
            rollback_promotion("foo", tmp_path)
        assert active.read_bytes() == script.read_bytes()
        assert other.read_bytes() == b"untouched"
    manifest.write_bytes(original)
    before = active.read_bytes()
    real_replace = os.replace
    failed = False

    def fail_commit(src, dst):
        nonlocal failed
        if not failed and Path(dst) == manifest:
            failed = True
            assert not active.exists() and not script.exists()
            raise OSError("rollback commit failed")
        return real_replace(src, dst)

    monkeypatch.setattr(os, "replace", fail_commit)
    with pytest.raises(OSError, match="rollback commit failed"):
        rollback_promotion("foo", tmp_path)
    assert failed is True
    assert active.read_bytes() == script.read_bytes() == before
    assert manifest.read_bytes() == original
    assert not manifest.with_suffix(".journal").exists()


# ---------------------------------------------------------------------------
# cycle.py
# ---------------------------------------------------------------------------


def test_run_self_tooling_cycle_end_to_end(tmp_path: Path) -> None:
    trajectories = [
        {
            "trajectory_id": "t1",
            "steps": ["read_logs", "dedupe_lines", "summarize"],
            "tokens": 420,
            "duration_ms": 110.0,
            "status": "ok",
        },
        {
            "trajectory_id": "t2",
            "steps": ["read_logs", "dedupe_lines", "summarize"],
            "tokens": 390,
            "duration_ms": 95.0,
            "status": "ok",
        },
    ]
    outcomes = [
        {
            "candidate_id": "seed-a",
            "fitness": 0.92,
            "behavior": "fast_local",
            "status": "ok",
            "tokens_saved_est": 80,
            "ms_saved": 25.0,
        },
        {
            "candidate_id": "seed-b",
            "fitness": 0.74,
            "behavior": "thorough",
            "status": "ok",
            "tokens_saved_est": 40,
            "ms_saved": 10.0,
        },
    ]
    extra_candidates = [
        {
            "candidate_id": "extra-tier-a",
            "kind": "tool",
            "transform": "sort_lines",
            "side_effects": "local_transform",
        },
        {
            "candidate_id": "extra-tier-b",
            "kind": "tool",
            "command": "curl https://example.com/mutate",
            "touches_network": True,
        },
    ]

    report = run_self_tooling_cycle(
        tmp_path,
        trajectories=trajectories,
        outcomes=outcomes,
        extra_candidates=extra_candidates,
        min_observation_waves=1,
        execution_id="cycle-test-001",
    )

    assert report["execution_id"] == "cycle-test-001"
    assert isinstance(report["timestamp_utc"], str) and report["timestamp_utc"]

    # All 6 organs present in report["organs"].
    for organ_id in ORGAN_CAPABILITY_IDS:
        assert organ_id in report["organs"]

    # Each organ owns one invocation in this execution. An empty repo has no profile evidence.
    ledger_summary = summarize_organ_ledger(tmp_path)
    for organ_id in ORGAN_CAPABILITY_IDS:
        assert organ_id in ledger_summary
        assert ledger_summary[organ_id]["invoked"] == 1
        assert ledger_summary[organ_id]["observation_waves"] == 1
        assert ledger_summary[organ_id]["effective"] == int(organ_id != "cognitive_profiler")

    # last_cycle.json written and valid JSON.
    last_cycle_path = tmp_path / ".ops" / "octopus_tools" / "last_cycle.json"
    assert last_cycle_path.is_file()
    persisted_cycle = json.loads(last_cycle_path.read_text(encoding="utf-8"))
    assert persisted_cycle["execution_id"] == "cycle-test-001"
    for organ_id in ORGAN_CAPABILITY_IDS:
        assert organ_id in persisted_cycle["organs"]

    # Extra Tier-A candidate promoted and actually executable.
    promoted_ids = [item["candidate_id"] for item in report["promoted"]]
    assert "extra-tier-a" in promoted_ids
    exec_res = execute_promoted_tool(
        "extra-tier-a",
        tmp_path,
        inputs={"text": "c\na\nb\n", "stdin": "c\na\nb\n"},
    )
    assert exec_res["status"] == "ok"
    assert exec_res["exit_code"] == 0

    # Extra Tier-B candidate safely queued in pending_approval, NOT active.
    pending_ids = [item["candidate_id"] for item in report["pending_approval"]]
    assert "extra-tier-b" in pending_ids
    assert (
        tmp_path / ".ops" / "octopus_tools" / "pending_approval" / "extra-tier-b.json"
    ).is_file()
    assert not (
        tmp_path / ".ops" / "octopus_tools" / "active" / "extra-tier-b.json"
    ).exists()
