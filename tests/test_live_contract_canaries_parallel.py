"""Behavioral tests for parallel Tier-1 live contract canaries."""

from __future__ import annotations

import json
import time
from pathlib import Path

from fractalpus.crucibles import live_contract_canaries as lcc


def _write_fake_hooks_package(
    repo_root: Path,
    *,
    pre_inv_body: str,
    pre_tool_body: str,
) -> None:
    hooks_dir = repo_root / "hooks"
    hooks_dir.mkdir(parents=True, exist_ok=True)
    (hooks_dir / "__init__.py").write_text("", encoding="utf-8")
    (hooks_dir / "pre_invocation_dispatcher.py").write_text(
        pre_inv_body,
        encoding="utf-8",
    )
    (hooks_dir / "pre_tool_use_dispatcher.py").write_text(
        pre_tool_body,
        encoding="utf-8",
    )


def test_python_parity_batch_runs_concurrently_with_deterministic_keys(tmp_path: Path) -> None:
    # Each dispatch waits on a 3-party barrier; sequential execution would time out.
    pre_inv_body = (
        "import threading\n"
        "_BARRIER = threading.Barrier(3)\n"
        "def get_barrier():\n"
        "    return _BARRIER\n"
        "def dispatch_pre_invocation(payload, allow_native=False):\n"
        "    _BARRIER.wait(timeout=5.0)\n"
        "    return {'injectSteps': []}\n"
    )
    pre_tool_body = (
        "from hooks import pre_invocation_dispatcher as pid\n"
        "def dispatch_pre_tool_use(payload, allow_native=False):\n"
        "    pid.get_barrier().wait(timeout=5.0)\n"
        "    return {'decision': 'allow'}\n"
    )
    _write_fake_hooks_package(
        tmp_path,
        pre_inv_body=pre_inv_body,
        pre_tool_body=pre_tool_body,
    )

    out, err = lcc._run_python_parity_batch(
        tmp_path,
        timeout_s=10.0,
        pre_inv_payload={"invocationNum": 2},
        inv1_payload={"invocationNum": 1},
        pre_tool_payload={"tool_name": "run_command"},
    )
    assert err is None
    assert out is not None
    for key in (
        "pre_invocation_python_parity",
        "invocation_num_1_debounce",
        "pre_tool_use_python_parity",
    ):
        assert key in out
    assert out["pre_invocation_python_parity"] == {"injectSteps": []}
    assert out["invocation_num_1_debounce"] == {"injectSteps": []}
    assert out["pre_tool_use_python_parity"] == {"decision": "allow"}


def test_python_parity_batch_wall_time_less_than_serial_sum(tmp_path: Path) -> None:
    delay_s = 0.35
    pre_inv_body = (
        "import time\n"
        f"def dispatch_pre_invocation(payload, allow_native=False):\n"
        f"    time.sleep({delay_s})\n"
        "    return {}\n"
    )
    pre_tool_body = (
        "import time\n"
        f"def dispatch_pre_tool_use(payload, allow_native=False):\n"
        f"    time.sleep({delay_s})\n"
        "    return {'decision': 'allow'}\n"
    )
    _write_fake_hooks_package(
        tmp_path,
        pre_inv_body=pre_inv_body,
        pre_tool_body=pre_tool_body,
    )

    t0 = time.perf_counter()
    out, err = lcc._run_python_parity_batch(
        tmp_path,
        timeout_s=10.0,
        pre_inv_payload={"invocationNum": 2},
        inv1_payload={"invocationNum": 1},
        pre_tool_payload={"tool_name": "run_command"},
    )
    elapsed = time.perf_counter() - t0
    assert err is None
    assert out is not None
    # Serial would be >= 3 * delay_s (1.05s) + interpreter startup.
    assert elapsed < (3 * delay_s) + 0.15


def test_python_parity_batch_fail_closed_on_subtask_exception(tmp_path: Path) -> None:
    pre_inv_body = (
        "def dispatch_pre_invocation(payload, allow_native=False):\n"
        "    if payload.get('invocationNum') == 1:\n"
        "        raise RuntimeError('boom')\n"
        "    return {}\n"
    )
    pre_tool_body = (
        "def dispatch_pre_tool_use(payload, allow_native=False):\n"
        "    return {'decision': 'allow'}\n"
    )
    _write_fake_hooks_package(
        tmp_path,
        pre_inv_body=pre_inv_body,
        pre_tool_body=pre_tool_body,
    )

    out, err = lcc._run_python_parity_batch(
        tmp_path,
        timeout_s=10.0,
        pre_inv_payload={"invocationNum": 2},
        inv1_payload={"invocationNum": 1},
        pre_tool_payload={"tool_name": "run_command"},
    )
    assert out is None
    assert err is not None
    assert "exit=" in err


def test_run_live_contract_canaries_preserves_order_and_fails_closed(
    tmp_path: Path,
    monkeypatch,
) -> None:
    (tmp_path / "README.md").write_text("# Demo\n", encoding="utf-8")
    hooks_cfg = {
        "demo": {
            "enabled": True,
            "PreInvocation": [{"command": "python -B -c \"print('{}')\""}],
            "PreToolUse": [
                {
                    "matcher": "run_command",
                    "hooks": [{"command": "python -B -c \"print('{}')\""}],
                }
            ],
        }
    }
    (tmp_path / "hooks.json").write_text(json.dumps(hooks_cfg), encoding="utf-8")

    def fake_native_subtask(
        repo_root: Path,
        timeout_s: float,
        label: str,
        cmd: str,
        payload: dict,
        disable_native: bool,
        *,
        validate_pre_inv: bool,
    ):
        if label == "pre_invocation_native_default":
            time.sleep(0.05)
        return label, {"ok": True, "returncode": 0, "keys": []}, None

    def fake_batch(*args, **kwargs):
        return None, "simulated batch failure"

    monkeypatch.setattr(lcc, "_run_one_hook_parity_subtask", fake_native_subtask)
    monkeypatch.setattr(lcc, "_run_python_parity_batch", fake_batch)

    result = lcc.run_live_contract_canaries(
        repo_root=tmp_path,
        timeout_s=5.0,
        include_cli=False,
    )
    assert result["ok"] is False
    ids = [c["id"] for c in result["checks"]]
    assert ids == [
        "invocation_num_1_debounce",
        "hooks_json_pre_invocation_parity",
        "readme_copy_paste_prompts",
    ]
