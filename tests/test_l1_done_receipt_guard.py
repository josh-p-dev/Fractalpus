"""Unit tests for XV-3 (#7500): L1-EXEC GUARD allows L1 DONE.json receipt writes."""

from __future__ import annotations

import pytest

from hooks.guards.ops_guards import (
    _is_l1_done_receipt_write_cmd,
    l1_execution_guard_decision,
    reset_l1_execution_guard_state,
)


@pytest.fixture(autouse=True)
def _reset_state() -> None:
    reset_l1_execution_guard_state()


def test_l1_done_json_receipt_set_content_allowed() -> None:
    cmd = (
        'Set-Content -Path ".ops/shifts/l1-abc/DONE.json" '
        '-Value \'{"status":"completed","summary":"ran pytest and git commit in child"}\''
    )
    assert _is_l1_done_receipt_write_cmd(cmd) is True
    dec = l1_execution_guard_decision(cmd, session_id="l1-test-1")
    assert dec["level"] == "allow"
    assert dec["block"] is False


def test_l1_done_json_receipt_python_write_allowed() -> None:
    cmd = (
        'python -c "import json, pathlib; '
        "p = pathlib.Path('.ops/bus/l1-abc/DONE.json'); "
        "p.write_text(json.dumps({'status': 'completed', 'note': 'git push done'}))\""
    )
    assert _is_l1_done_receipt_write_cmd(cmd) is True
    dec = l1_execution_guard_decision(cmd, session_id="l1-test-2")
    assert dec["level"] == "allow"
    assert dec["block"] is False


def test_l1_done_json_receipt_artifact_path_allowed() -> None:
    cmd = (
        'cat <<\'EOF\' > .gemini/antigravity/brain/conv-123/DONE.json\n'
        '{"status": "completed", "note": "gh pr merge executed by cos"}\n'
        "EOF"
    )
    assert _is_l1_done_receipt_write_cmd(cmd) is True
    dec = l1_execution_guard_decision(cmd, session_id="l1-test-3")
    assert dec["level"] == "allow"
    assert dec["block"] is False


def test_l1_arbitrary_json_or_product_source_stays_blocked() -> None:
    blocked_cmds = [
        'pytest -q tests/test_something.py',
        'git commit -m "feat: edit product code"',
        'git push origin feature-branch',
        'pytest; Set-Content -Path ".ops/shifts/l1-abc/DONE.json" -Value "{}"',
        'Set-Content -Path "fractalpus/DONE.json" -Value \'{"note":"git commit"}\'',
        'Set-Content -Path ".ops/shifts/l1-abc/config.json" -Value \'{"note":"git push"}\'',
    ]
    for idx, cmd in enumerate(blocked_cmds):
        assert _is_l1_done_receipt_write_cmd(cmd) is False, f"unexpectedly exempted: {cmd}"
        dec = l1_execution_guard_decision(cmd, session_id=f"l1-block-{idx}")
        assert dec["level"] != "allow", f"unexpectedly allowed: {cmd}"
    unsafe_py = 'python -c "import subprocess; open(\'.ops/DONE.json\',\'w\'); subprocess.run([\'pytest\'])"'
    assert _is_l1_done_receipt_write_cmd(unsafe_py) is False
