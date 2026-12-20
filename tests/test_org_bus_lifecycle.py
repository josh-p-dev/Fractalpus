"""Focused lifecycle tests for Wave 8.5 / Epic F2 (#185)."""

from __future__ import annotations

import argparse
import json
import pathlib
import sys
import time

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import org_bus  # noqa: E402
import org_bus_supervisor  # noqa: E402


def test_bus_status_never_hangs_with_many_unreachable_cards(tmp_path, monkeypatch, capsys):
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    for i in range(60):
        card = {
            "conversation_id": f"cid-{i:04d}",
            "slot": f"l2_test_{i:04d}",
            "level": "L2",
            "role": "builder",
            "done_sentinel": str(tmp_path / f"missing_{i}.json"),
        }
        (shifts_dir / f"card-{i:04d}.json").write_text(json.dumps(card), encoding="utf-8")

    def fake_slow_call_cs(method, payload, timeout=None):
        time.sleep(0.15)
        raise RuntimeError("unreachable")

    monkeypatch.setattr(org_bus, "call_cs", fake_slow_call_cs)
    monkeypatch.setenv("FRACTALPUS_STATUS_TIMEOUT_S", "1.0")

    args = argparse.Namespace(
        manifest="",
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        include_retired=False,
        all=False,
        max_age_hours=24.0,
        tree=False,
        json=True,
        ascii=False,
    )
    t0 = time.monotonic()
    rc = org_bus.cmd_status(args)
    elapsed = time.monotonic() - t0

    assert rc == 0
    assert elapsed < 3.0, f"cmd_status took too long: {elapsed:.2f}s"
    rows = json.loads(capsys.readouterr().out)
    assert len(rows) == 60
    assert rows[0]["run_state"].startswith("ERR(")
    assert rows[-1]["run_state"] == "UNKNOWN"


def test_notify_and_maybe_retire_on_terminal_done_no_children(tmp_path):
    sent = []
    retired = []
    done_path = tmp_path / "DONE.json"
    done_data = {
        "status": "completed",
        "summary": "All lifecycle fixes verified.",
        "parent_conversation_id": "parent-1",
    }
    res = org_bus_supervisor.notify_and_maybe_retire_on_done(
        cid="child-1",
        slot="l2_f2",
        done_data=done_data,
        done_path=done_path,
        send_fn=lambda p, m: sent.append((p, m)),
        active_children_fn=lambda c: [],
        retire_fn=lambda c, archive=False: retired.append((c, archive)),
    )
    assert res["notified_parent"] is True
    assert res["retired"] is True
    assert len(sent) == 1
    assert sent[0][0] == "parent-1"
    assert "[DONE]" in sent[0][1]
    assert "completed" in sent[0][1]
    assert str(done_path) in sent[0][1]
    assert retired == [("child-1", True)]


def test_notify_and_maybe_retire_skips_retire_with_live_children(tmp_path):
    sent = []
    retired = []
    res = org_bus_supervisor.notify_and_maybe_retire_on_done(
        cid="child-2",
        slot="l1_f",
        done_data={"status": "failed", "summary": "Blocked", "parent_conversation_id": "l0-root"},
        done_path=tmp_path / "DONE.json",
        send_fn=lambda p, m: sent.append((p, m)),
        active_children_fn=lambda c: ["grandchild-9"],
        retire_fn=lambda c, archive=False: retired.append((c, archive)),
    )
    assert res["notified_parent"] is True
    assert res["retired"] is False
    assert res["active_children"] == ["grandchild-9"]
    assert retired == []


def test_notify_and_maybe_retire_ignores_non_terminal_status(tmp_path):
    sent = []
    retired = []
    res = org_bus_supervisor.notify_and_maybe_retire_on_done(
        cid="child-3",
        slot="l2_f3",
        done_data={"status": "in_progress", "summary": "Working", "parent_conversation_id": "p"},
        done_path=tmp_path / "DONE.json",
        send_fn=lambda p, m: sent.append((p, m)),
        active_children_fn=lambda c: [],
        retire_fn=lambda c, archive=False: retired.append((c, archive)),
    )
    assert res["notified_parent"] is False
    assert res["retired"] is False
    assert sent == []
    assert retired == []


def test_idle_stall_alert_formatting_and_event():
    evt = org_bus_supervisor.evaluate_stall_idle(
        "l2_quiet",
        "cid-quiet",
        conv_state="IDLE",
        last_progress_ts=100.0,
        now_ts=450.0,
        stall_seconds=300.0,
        liveness={"busy": False},
    )
    assert evt is not None
    assert evt["event"] == org_bus_supervisor.EVENT_STALL_IDLE
    alert = org_bus_supervisor.format_idle_stall_alert("l2_quiet", "cid-quiet", 350.0, 300.0)
    assert "[IDLE-STALL]" in alert
    assert "l2_quiet" in alert
    assert "cid-quiet" in alert


def test_version_bump_matches_1_5_2():
    pyproject = (REPO_ROOT / "pyproject.toml").read_text(encoding="utf-8")
    plugin = json.loads((REPO_ROOT / "plugin.json").read_text(encoding="utf-8"))
    assert 'version = "1.5.2"' in pyproject
    assert plugin["version"] == "1.5.2"


def test_no_founder_wording_in_org_bus():
    legacy_term = "f" + "ounder"
    src = (SCRIPTS_DIR / "org_bus.py").read_text(encoding="utf-8")
    assert legacy_term not in src.lower()
