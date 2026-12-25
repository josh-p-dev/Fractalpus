"""Unit tests for hooks/post_tool_use.py (Wave 10 K1 / Issue #207)."""
from __future__ import annotations

import json
import subprocess
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_DIR = REPO_ROOT / "hooks"
HOOK_SCRIPT = HOOKS_DIR / "post_tool_use.py"

if str(HOOKS_DIR) not in sys.path:
    sys.path.insert(0, str(HOOKS_DIR))

import post_tool_use  # noqa: E402


def _run_hook(stdin_text: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=stdin_text,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
    )


def test_non_matching_tool_is_noop(tmp_path: Path) -> None:
    done = tmp_path / "DONE.json"
    done.write_text(json.dumps({"parent_conversation_id": "parent-1"}), encoding="utf-8")
    calls: list[tuple[str, str]] = []

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "read_file", "tool_input": {"Path": str(done)}},
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired is False
    assert calls == []


def test_matching_tool_non_done_path_is_noop(tmp_path: Path) -> None:
    other = tmp_path / "notes.md"
    other.write_text("hello", encoding="utf-8")
    calls: list[tuple[str, str]] = []

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"Path": str(other)}},
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired is False
    assert calls == []


def test_done_json_with_parent_cid_invokes_notifier(tmp_path: Path) -> None:
    done = tmp_path / "DONE.json"
    done.write_text(
        json.dumps({
            "schema_version": "1.0",
            "slot": "l3_demo",
            "conversation_id": "child-123",
            "parent_conversation_id": "parent-456",
            "level": "L3",
            "role": "builder",
            "status": "completed",
            "deliverable_path": str(tmp_path / "deliverable.md"),
        }),
        encoding="utf-8",
    )
    calls: list[tuple[str, str]] = []

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"Path": str(done)}},
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired is True
    assert len(calls) == 1
    cid, msg = calls[0]
    assert cid == "parent-456"
    assert "[DONE]" in msg
    assert "slot=l3_demo" in msg
    assert "conversation_id=child-123" in msg


def test_fallback_to_sibling_pcp_card_json(tmp_path: Path) -> None:
    done = tmp_path / "DONE.json"
    done.write_text(
        json.dumps({
            "schema_version": "1.0",
            "slot": "l3_card",
            "conversation_id": "child-789",
            "level": "L3",
            "role": "builder",
            "status": "completed",
        }),
        encoding="utf-8",
    )
    card = tmp_path / "pcp_card.json"
    card.write_text(json.dumps({"parent_conversation_id": "parent-from-card"}), encoding="utf-8")
    calls: list[tuple[str, str]] = []

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "edit_file", "tool_input": {"TargetFile": str(done)}},
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired is True
    assert len(calls) == 1
    assert calls[0][0] == "parent-from-card"
    assert "[DONE]" in calls[0][1]


def test_malformed_json_stdin_fails_open() -> None:
    proc = _run_hook("{not valid json")
    assert proc.returncode == 0


def test_empty_stdin_fails_open() -> None:
    proc = _run_hook("")
    assert proc.returncode == 0


def test_missing_done_file_is_graceful_noop(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist" / "DONE.json"
    calls: list[tuple[str, str]] = []

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"file_path": str(missing)}},
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired is False
    assert calls == []


def test_notifier_error_is_non_blocking(tmp_path: Path) -> None:
    done = tmp_path / "DONE.json"
    done.write_text(json.dumps({"parent_conversation_id": "parent-err"}), encoding="utf-8")

    def boom(_cid: str, _msg: str) -> None:
        raise RuntimeError("bus down")

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_to_file", "tool_input": {"path": str(done)}},
        notify_fn=boom,
    )
    assert fired is False


def test_hooks_json_registers_post_tool_use() -> None:
    data = json.loads((REPO_ROOT / "hooks.json").read_text(encoding="utf-8"))
    entry = data["fractalpus-post-tool-use-done"]
    assert entry["enabled"] is True
    post_hooks = entry["PostToolUse"]
    matchers = {item["matcher"] for item in post_hooks}
    assert {
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
    }.issubset(matchers)
    for item in post_hooks:
        cmds = [h["command"] for h in item["hooks"]]
        assert "python ./hooks/post_tool_use.py" in cmds


def test_dispatches_tool_output_spooled_filter(tmp_path: Path, monkeypatch) -> None:
    import sys

    hooks_dir = str(REPO_ROOT / "hooks")
    if hooks_dir not in sys.path:
        sys.path.insert(0, hooks_dir)
    import tool_output_spooled_filter

    assert callable(getattr(tool_output_spooled_filter, "handle_post_tool_use", None))

    captured: list[dict] = []
    monkeypatch.setattr(
        tool_output_spooled_filter,
        "handle_post_tool_use",
        lambda payload: captured.append(payload),
    )

    payload = {
        "tool_name": "run_command",
        "tool_output": "x" * 5000,
    }
    fired = post_tool_use.handle_post_tool_use(payload)
    assert fired is False
    assert len(captured) == 1
    assert captured[0] == payload

    # Also verify DONE.json wake-up still works alongside the wired filter.
    done = tmp_path / "DONE.json"
    done.write_text(json.dumps({"parent_conversation_id": "parent-1"}), encoding="utf-8")
    calls: list[tuple[str, str]] = []
    fired_done = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"Path": str(done)}},
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired_done is True
    assert len(calls) == 1
    assert calls[0][0] == "parent-1"


def test_e2e_run_command_emits_spool_receipt_stdout(tmp_path: Path) -> None:
    """Mutant M261-3: E2E post_tool_use.py on >4KB run_command emits [SPOOL RECEIPT]."""
    import os

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    env = dict(os.environ)
    env["HOME"] = str(home_dir)
    env["USERPROFILE"] = str(home_dir)
    env["XDG_CONFIG_HOME"] = str(home_dir / ".config")
    env.pop("JEV_API_KEY", None)

    body = (
        ("INFO routine build output line\n" * 200)
        + "Command exited with code 1\n"
        + "AssertionError: boom\n"
    )
    assert len(body.encode("utf-8")) > 4096
    payload = json.dumps({"tool_name": "run_command", "tool_output": body})

    proc = subprocess.run(
        [sys.executable, str(HOOK_SCRIPT)],
        input=payload,
        text=True,
        capture_output=True,
        timeout=10,
        check=False,
        cwd=str(tmp_path),
        env=env,
    )
    assert proc.returncode == 0
    assert "[SPOOL RECEIPT]" in proc.stdout


def test_done_json_invokes_audit_done_receipt_when_enabled(tmp_path: Path, monkeypatch) -> None:
    """DONE.json notifies parent FIRST, then runs audit_done_receipt with real contract."""
    import types

    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home_dir / ".config"))
    monkeypatch.delenv("FRACTALPUS_USER_CONFIG", raising=False)
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"jev": {"enabled": True, "live_hooks": {"done_audit": True}}}),
        encoding="utf-8",
    )

    done = tmp_path / "DONE.json"
    done.write_text(
        json.dumps({
            "schema_version": "1.0",
            "slot": "l3_audit_test",
            "conversation_id": "child-audit-1",
            "parent_conversation_id": "parent-audit-1",
            "level": "L3",
            "role": "builder",
            "status": "completed",
        }),
        encoding="utf-8",
    )

    call_order: list[str] = []
    audit_calls: list[tuple[dict, bool]] = []
    fake_gates = types.ModuleType("jev_gates")

    def _fake_audit(data: dict, *, live: bool = False) -> dict:
        call_order.append("audit")
        audit_calls.append((dict(data), live))
        return {
            "gate": "done_audit",
            "mode": "live" if live else "dry_run",
            "jev_invoked": True,
            "jev_status": "ok",
            "verdicts": {
                "claims_match_receipts": 0.95,
                "unit_only_claiming_live": 0.05,
            },
            "claims_match_receipts": True,
            "unit_only_claiming_live": False,
        }

    fake_gates.audit_done_receipt = _fake_audit  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jev_gates", fake_gates)

    notify_calls: list[tuple[str, str]] = []

    def _notify(cid: str, msg: str) -> None:
        call_order.append("notify")
        notify_calls.append((cid, msg))

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"Path": str(done)}},
        notify_fn=_notify,
    )
    assert fired is True
    assert call_order == ["audit", "notify"]
    assert len(audit_calls) == 1
    assert audit_calls[0][1] is True
    assert audit_calls[0][0]["slot"] == "l3_audit_test"
    assert len(notify_calls) == 1
    cid, msg = notify_calls[0]
    assert cid == "parent-audit-1"
    assert "[DONE]" in msg
    assert "slot=l3_audit_test" in msg
    assert "conversation_id=child-audit-1" in msg

    dedup_path = ops_dir / "done_audit_dedup.jsonl"
    assert dedup_path.is_file()
    recs = [json.loads(line) for line in dedup_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(recs) == 1
    assert recs[0]["status"] == "pass"
    assert recs[0]["jev_status"] == "ok"
    assert recs[0]["conversation_id"] == "child-audit-1"
    assert len(recs[0]["done_sha256"]) == 64

    # Duplicate trigger for the same 5-tuple key is dedup-skipped.
    notify_calls.clear()
    call_order.clear()
    fired_dup = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"Path": str(done)}},
        notify_fn=_notify,
    )
    assert fired_dup is True
    assert call_order == ["notify"]
    assert len(audit_calls) == 1
    assert len(notify_calls) == 1
    assert "[DONE]" in notify_calls[0][1]

    # Fail-open when audit_done_receipt raises (use distinct slot/rubric so dedup allows invocation).
    done_err = tmp_path / "err_dir" / "DONE.json"
    done_err.parent.mkdir(parents=True, exist_ok=True)
    done_err.write_text(
        json.dumps({
            "schema_version": "1.0",
            "slot": "l3_audit_err",
            "rubric": "v2",
            "conversation_id": "child-audit-2",
            "parent_conversation_id": "parent-audit-1",
            "level": "L3",
            "role": "builder",
            "status": "completed",
        }),
        encoding="utf-8",
    )

    def _boom_audit(data: dict, *, live: bool = False) -> dict:
        raise RuntimeError("jev audit offline")

    fake_gates.audit_done_receipt = _boom_audit  # type: ignore[attr-defined]
    notify_calls.clear()
    call_order.clear()
    fired_err = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"Path": str(done_err)}},
        notify_fn=_notify,
    )
    assert fired_err is True
    assert call_order == ["notify"]
    assert len(notify_calls) == 1
    assert "[DONE]" in notify_calls[0][1]


def _setup_done_audit_env(tmp_path: Path, monkeypatch, cfg: dict | None = None) -> tuple[Path, Path]:
    home_dir = tmp_path / "home"
    home_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home_dir / ".config"))
    monkeypatch.delenv("FRACTALPUS_USER_CONFIG", raising=False)
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.chdir(tmp_path)

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(exist_ok=True)
    if cfg is not None:
        (ops_dir / "fractalpus.json").write_text(json.dumps(cfg), encoding="utf-8")

    done = tmp_path / "DONE.json"
    done.write_text(
        json.dumps({
            "schema_version": "1.0",
            "slot": "l3_reg",
            "conversation_id": "child-reg-1",
            "parent_conversation_id": "parent-reg-1",
            "level": "L3",
            "role": "builder",
            "status": "completed",
        }),
        encoding="utf-8",
    )
    return ops_dir, done


def test_done_audit_unavailable_not_ok_and_retryable(tmp_path: Path, monkeypatch) -> None:
    """#10: jev_status='unavailable' + claims_match_receipts=False is NOT ok and retries."""
    import types

    ops_dir, done = _setup_done_audit_env(
        tmp_path, monkeypatch, {"jev": {"enabled": True, "live_hooks": {"done_audit": True}}}
    )
    done_data = json.loads(done.read_text(encoding="utf-8"))
    attempts = 0
    fake_gates = types.ModuleType("jev_gates")

    def _unavail(data: dict, *, live: bool = False) -> dict:
        nonlocal attempts
        attempts += 1
        return {
            "jev_status": "unavailable",
            "fallback_reason": "offline",
            "claims_match_receipts": False,
        }

    fake_gates.audit_done_receipt = _unavail  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jev_gates", fake_gates)

    res1 = post_tool_use._maybe_audit_done_receipt(done, done_data)
    assert isinstance(res1, dict)
    assert res1["status"] == "unavailable"
    assert res1["status"] != "ok"
    assert not (ops_dir / "done_audit_dedup.jsonl").exists()

    res2 = post_tool_use._maybe_audit_done_receipt(done, done_data)
    assert isinstance(res2, dict)
    assert res2["status"] == "unavailable"
    assert attempts == 2


def test_done_audit_ok_with_false_claims_reports_mismatch(tmp_path: Path, monkeypatch) -> None:
    """#10: jev_status='ok' + claims_match_receipts=False must report 'mismatch', never 'ok'."""
    import types

    ops_dir, done = _setup_done_audit_env(
        tmp_path, monkeypatch, {"jev": {"enabled": True, "live_hooks": {"done_audit": True}}}
    )
    done_data = json.loads(done.read_text(encoding="utf-8"))
    fake_gates = types.ModuleType("jev_gates")
    fake_gates.audit_done_receipt = lambda data, *, live=False: {  # type: ignore[attr-defined]
        "jev_status": "ok",
        "claims_match_receipts": False,
        "unit_only_claiming_live": True,
    }
    monkeypatch.setitem(sys.modules, "jev_gates", fake_gates)

    res = post_tool_use._maybe_audit_done_receipt(done, done_data)
    assert isinstance(res, dict)
    assert res["status"] == "mismatch"
    assert res["status"] not in ("ok", "pass")
    assert res["unit_only_claiming_live"] is True
    assert (ops_dir / "done_audit_dedup.jsonl").is_file()


def test_done_audit_non_mapping_returns_invalid_response_and_not_cached(tmp_path: Path, monkeypatch) -> None:
    """#10: non-mapping return from audit_fn yields 'invalid_response' and is not cached."""
    import types

    ops_dir, done = _setup_done_audit_env(
        tmp_path, monkeypatch, {"jev": {"enabled": True, "live_hooks": {"done_audit": True}}}
    )
    done_data = json.loads(done.read_text(encoding="utf-8"))
    fake_gates = types.ModuleType("jev_gates")
    fake_gates.audit_done_receipt = lambda data, *, live=False: "not-a-dict"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jev_gates", fake_gates)

    res = post_tool_use._maybe_audit_done_receipt(done, done_data)
    assert isinstance(res, dict)
    assert res["status"] == "invalid_response"
    assert res["jev_status"] == "invalid_response"
    assert not (ops_dir / "done_audit_dedup.jsonl").exists()


def test_done_audit_disabled_when_jev_enabled_false(tmp_path: Path, monkeypatch) -> None:
    """#11: jev.enabled=False disables done_audit even when live_hooks.done_audit=True."""
    _, done = _setup_done_audit_env(
        tmp_path, monkeypatch, {"jev": {"enabled": False, "live_hooks": {"done_audit": True}}}
    )
    assert post_tool_use._is_done_audit_enabled(done) is False


def test_done_audit_rejects_string_true(tmp_path: Path, monkeypatch) -> None:
    """#11: string 'true' in done_audit must NOT enable auditing (strict bool only)."""
    monkeypatch.setattr(post_tool_use, "_resolve_plugin_root", lambda: tmp_path)
    _, done = _setup_done_audit_env(
        tmp_path, monkeypatch, {"jev": {"enabled": True, "live_hooks": {"done_audit": "true"}}}
    )
    assert post_tool_use._is_done_audit_enabled(done) is False


def test_done_audit_local_config_false_overrides_repo_true(tmp_path: Path, monkeypatch) -> None:
    """#11: .ops/fractalpus.local.json False overrides .ops/fractalpus.json True."""
    ops_dir, done = _setup_done_audit_env(
        tmp_path, monkeypatch, {"jev": {"enabled": True, "live_hooks": {"done_audit": True}}}
    )
    (ops_dir / "fractalpus.local.json").write_text(
        json.dumps({"jev": {"live_hooks": {"done_audit": False}}}),
        encoding="utf-8",
    )
    assert post_tool_use._is_done_audit_enabled(done) is False


def test_done_audit_local_non_bool_override_resets_inherited_true(
    tmp_path: Path, monkeypatch
) -> None:
    """Explicit non-bool override in higher-precedence config resets inherited True to False."""
    for idx, override_val in enumerate(("false", "0", "no", "off", None)):
        case_dir = tmp_path / f"case_{idx}"
        case_dir.mkdir()
        ops_dir, done = _setup_done_audit_env(
            case_dir, monkeypatch, {"jev": {"enabled": True, "live_hooks": {"done_audit": True}}}
        )
        (ops_dir / "fractalpus.local.json").write_text(
            json.dumps({"jev": {"live_hooks": {"done_audit": override_val}}}),
            encoding="utf-8",
        )
        assert post_tool_use._is_done_audit_enabled(done) is False, f"Failed for override={override_val!r}"


def test_done_audit_timeout_does_not_delay_notify_or_cache(tmp_path: Path, monkeypatch) -> None:
    """#12: slow audit_fn does not delay notification and hook finishes within bounded time."""
    import time
    import types

    ops_dir, done = _setup_done_audit_env(
        tmp_path, monkeypatch, {"jev": {"enabled": True, "live_hooks": {"done_audit": True}}}
    )
    fake_gates = types.ModuleType("jev_gates")

    def _slow_audit(data: dict, *, live: bool = False) -> dict:
        time.sleep(5.0)
        return {"jev_status": "ok", "claims_match_receipts": True}

    fake_gates.audit_done_receipt = _slow_audit  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jev_gates", fake_gates)

    t0 = time.monotonic()
    notify_time: float | None = None

    def _notify(cid: str, msg: str) -> None:
        nonlocal notify_time
        notify_time = time.monotonic() - t0

    fired = post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"Path": str(done)}},
        notify_fn=_notify,
    )
    total = time.monotonic() - t0
    assert fired is True
    assert notify_time is not None and notify_time < 4.0
    assert total < 4.0
    assert not (ops_dir / "done_audit_dedup.jsonl").exists()


def test_done_audit_dedup_key_separates_cid_and_content(tmp_path: Path, monkeypatch) -> None:
    """#25: two completions sharing slot with different conversation_id or content both audit."""
    import types

    ops_dir, done = _setup_done_audit_env(
        tmp_path, monkeypatch, {"jev": {"enabled": True, "live_hooks": {"done_audit": True}}}
    )
    calls: list[str] = []
    fake_gates = types.ModuleType("jev_gates")

    def _ok_audit(data: dict, *, live: bool = False) -> dict:
        calls.append(str(data.get("conversation_id") or ""))
        return {"jev_status": "ok", "claims_match_receipts": True}

    fake_gates.audit_done_receipt = _ok_audit  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "jev_gates", fake_gates)

    data1 = json.loads(done.read_text(encoding="utf-8"))
    res1 = post_tool_use._maybe_audit_done_receipt(done, data1)
    assert isinstance(res1, dict) and res1["status"] == "pass"

    # Same slot, different conversation_id & file content.
    done2 = tmp_path / "run2" / "DONE.json"
    done2.parent.mkdir()
    data2 = dict(data1, conversation_id="child-reg-2")
    done2.write_text(json.dumps(data2), encoding="utf-8")
    res2 = post_tool_use._maybe_audit_done_receipt(done2, data2)
    assert isinstance(res2, dict) and res2["status"] == "pass"

    # Same slot & conversation_id, different file content (sha256).
    done3 = tmp_path / "run3" / "DONE.json"
    done3.parent.mkdir()
    data3 = dict(data1, summary="updated receipt")
    done3.write_text(json.dumps(data3), encoding="utf-8")
    res3 = post_tool_use._maybe_audit_done_receipt(done3, data3)
    assert isinstance(res3, dict) and res3["status"] == "pass"

    recs = [
        json.loads(line)
        for line in (ops_dir / "done_audit_dedup.jsonl").read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    assert {r["conversation_id"] for r in recs} == {"child-reg-1", "child-reg-2"}
    assert len(calls) == len(recs)
    assert len({r["dedup_key"] for r in recs}) == len(recs)
    assert len({r["done_sha256"] for r in recs}) == len(recs)


def test_done_audit_observer_eligible_and_witnessed_only_on_completion(tmp_path: Path, monkeypatch) -> None:
    """#14: producer records eligible always and witnessed ONLY on clean completed audit."""
    import types

    ops_dir, done = _setup_done_audit_env(
        tmp_path, monkeypatch, {"jev": {"enabled": True, "live_hooks": {"done_audit": True}}}
    )
    done_data = json.loads(done.read_text(encoding="utf-8"))

    witnessed_calls: list[dict] = []
    import org_vitals as real_org_vitals

    def _fake_witness(event_id: str, **kwargs) -> dict:
        rec = {"event_id": event_id, **kwargs}
        witnessed_calls.append(rec)
        return rec

    monkeypatch.setattr(real_org_vitals, "record_witnessed_event", _fake_witness, raising=False)

    fake_gates = types.ModuleType("jev_gates")
    fake_gates.audit_done_receipt = lambda data, *, live=False: {  # type: ignore[attr-defined]
        "jev_status": "unavailable",
        "claims_match_receipts": False,
    }
    monkeypatch.setitem(sys.modules, "jev_gates", fake_gates)

    res_fail = post_tool_use._maybe_audit_done_receipt(done, done_data)
    assert isinstance(res_fail, dict) and res_fail["status"] == "unavailable"
    expected_path = ops_dir / "observer_expected.jsonl"
    assert expected_path.is_file()
    expected_lines = [line for line in expected_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    first_expected_count = len(expected_lines)
    assert first_expected_count >= 1
    assert witnessed_calls == []

    # Now succeed: second eligible entry + witnessed call.
    fake_gates.audit_done_receipt = lambda data, *, live=False: {  # type: ignore[attr-defined]
        "jev_status": "ok",
        "claims_match_receipts": True,
    }
    res_ok = post_tool_use._maybe_audit_done_receipt(done, done_data)
    assert isinstance(res_ok, dict) and res_ok["status"] == "pass"
    expected_lines = [line for line in expected_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(expected_lines) == first_expected_count + 1
    assert len(witnessed_calls) == 1
    assert witnessed_calls[0]["effect_witnessed"] is True
    assert witnessed_calls[0]["valid_response"] is True
    assert witnessed_calls[0]["stage"] == "witnessed_effect"


def test_default_notify_passes_timeout_le_5_and_fail_open(tmp_path: Path, monkeypatch) -> None:
    """Mutant M261-3: _default_notify passes timeout <= 5.0 and hook stays fail-open."""
    import types

    seen: list[tuple[str, str, float | None]] = []
    fake_bus = types.ModuleType("org_bus")

    def _fake_send(cid: str, msg: str, *, timeout: float | None = None) -> dict:
        seen.append((cid, msg, timeout))
        return {"ok": True}

    fake_bus.send_conversation_message = _fake_send  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "org_bus", fake_bus)

    res = post_tool_use._default_notify("parent-t", "[DONE] hello")
    assert res == {"ok": True}
    assert len(seen) == 1
    assert seen[0][0] == "parent-t"
    assert seen[0][2] is not None
    assert 0 < seen[0][2] <= 5.0

    # When send_conversation_message raises, handle_post_tool_use stays fail-open.
    def _boom_send(cid: str, msg: str, *, timeout: float | None = None) -> dict:
        raise TimeoutError("bus timed out")

    fake_bus.send_conversation_message = _boom_send  # type: ignore[attr-defined]
    done = tmp_path / "DONE.json"
    done.write_text(json.dumps({"parent_conversation_id": "parent-t"}), encoding="utf-8")
    assert post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"Path": str(done)}}
    ) is False


def test_antigravity_tool_call_triggers_done_wakeup(tmp_path: Path) -> None:
    done = tmp_path / "DONE.json"
    done.write_text(
        json.dumps({
            "schema_version": "1.0",
            "slot": "l3_ag_test",
            "parent_conversation_id": "parent-ag-1",
            "level": "L3",
            "role": "builder",
            "status": "completed",
        }),
        encoding="utf-8",
    )
    calls: list[tuple[str, str]] = []

    fired = post_tool_use.handle_post_tool_use(
        {
            "toolCall": {"name": "write_file", "args": {"Path": str(done)}},
            "conversationId": "child-ag",
        },
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired is True
    assert len(calls) == 1
    assert calls[0][0] == "parent-ag-1"
    assert "[DONE]" in calls[0][1]


def test_done_json_utf8_bom_and_relative_cwd_resolution(tmp_path: Path) -> None:
    done = tmp_path / "DONE.json"
    done.write_text(
        json.dumps({
            "schema_version": "1.0",
            "slot": "l3_bom_rel",
            "parent_conversation_id": "parent-bom-1",
            "level": "L3",
            "role": "builder",
            "status": "completed",
        }),
        encoding="utf-8-sig",
    )
    calls: list[tuple[str, str]] = []

    fired = post_tool_use.handle_post_tool_use(
        {
            "tool_name": "write_file",
            "tool_input": {"Path": "DONE.json"},
            "cwd": str(tmp_path),
        },
        notify_fn=lambda cid, msg: calls.append((cid, msg)),
    )
    assert fired is True
    assert len(calls) == 1
    assert calls[0][0] == "parent-bom-1"
    assert "[DONE]" in calls[0][1]


def test_reread_spool_occurred_emitted(tmp_path: Path) -> None:
    digest = "a" * 64
    spool_file = tmp_path / ".ops" / "tool_spools" / f"{digest}.txt"
    spool_file.parent.mkdir(parents=True, exist_ok=True)
    spool_file.write_text("spooled output body", encoding="utf-8")

    fired = post_tool_use.handle_post_tool_use(
        {
            "tool_name": "read_file",
            "tool_input": {"Path": str(spool_file)},
            "cwd": str(tmp_path),
        }
    )
    assert fired is False

    ledger = tmp_path / ".ops" / "routing_ledger.jsonl"
    assert ledger.is_file()
    entries = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    reread = [e for e in entries if e.get("event") == "reread_spool_occurred"]
    assert len(reread) == 1
    assert reread[0]["spool_sha256"] == digest
    assert reread[0]["tool_name"] == "read_file"


def test_spooled_filter_dispatched_on_run_command_only(tmp_path: Path, monkeypatch) -> None:
    calls: list[dict] = []
    monkeypatch.setattr(
        post_tool_use,
        "_dispatch_optional_tool_output_filter",
        lambda payload: calls.append(dict(payload)),
    )

    non_done = tmp_path / "notes.md"
    non_done.write_text("hello", encoding="utf-8")
    post_tool_use.handle_post_tool_use(
        {"tool_name": "write_file", "tool_input": {"Path": str(non_done)}}
    )
    assert calls == []

    rc_payload = {"tool_name": "run_command", "tool_output": "ok"}
    post_tool_use.handle_post_tool_use(rc_payload)
    assert len(calls) == 1
    assert calls[0] == rc_payload
