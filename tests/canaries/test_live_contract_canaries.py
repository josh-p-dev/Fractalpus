"""Unit and live contract canary tests for Swarm-ASI W1-4 (#5586)."""

from __future__ import annotations

import hashlib
import importlib.util
import json
import os
import sys
import time
import types
from pathlib import Path

import pytest

from fractalpus import live_probes
from fractalpus.crucibles import live_contract_canaries, win32_popup_canary

REPO_ROOT = Path(__file__).resolve().parents[2]


def _load_guard_universal_safety() -> types.ModuleType:
    """Load hooks/guard_universal_safety.py without requiring hooks on sys.path."""
    hook_path = REPO_ROOT / "hooks" / "guard_universal_safety.py"
    spec = importlib.util.spec_from_file_location("guard_universal_safety_test", hook_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_receipt(path: Path, payload: dict) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _status_from_probe_result(result: object) -> str:
    """Extract status string from either a tuple return or dict return."""
    if isinstance(result, tuple) and result:
        return str(result[0])
    if isinstance(result, dict):
        return str(result.get("status", ""))
    return str(getattr(result, "status", ""))


# ---------------------------------------------------------------------------
# 1. validate_pre_invocation_hook_result
# ---------------------------------------------------------------------------


def test_validate_pre_invocation_hook_result_rejects_additional_context() -> None:
    ok, errors = live_contract_canaries.validate_pre_invocation_hook_result(
        {"additionalContext": "oops"}
    )
    assert ok is False
    assert errors


def test_validate_pre_invocation_hook_result_accepts_inject_steps() -> None:
    ok, errors = live_contract_canaries.validate_pre_invocation_hook_result(
        {"injectSteps": [{"systemMessage": {"metadata": {"user_markdown": "ok"}}}]}
    )
    assert ok is True
    assert errors == []


def test_validate_pre_invocation_hook_result_accepts_empty_dict() -> None:
    ok, errors = live_contract_canaries.validate_pre_invocation_hook_result({})
    assert ok is True
    assert errors == []


# ---------------------------------------------------------------------------
# 2. Live Tier 1 run_live_contract_canaries
# ---------------------------------------------------------------------------


def test_run_live_contract_canaries_fast_and_includes_debounce() -> None:
    start = time.monotonic()
    result = live_contract_canaries.run_live_contract_canaries(repo_root=REPO_ROOT)
    elapsed = time.monotonic() - start

    assert elapsed < 5.0, f"Tier 1 canaries exceeded 5.0s budget: {elapsed:.2f}s"
    assert result["ok"] is True

    checks = result.get("checks", [])
    debounce_checks = [c for c in checks if c.get("id") == "invocation_num_1_debounce"]
    assert len(debounce_checks) == 1
    assert debounce_checks[0]["ok"] is True


# ---------------------------------------------------------------------------
# 3. _probe_core_bus_roundtrip
# ---------------------------------------------------------------------------


def test_probe_core_bus_roundtrip_fails_on_empty_bus_module(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    real_loader = live_probes._load_module_from_path

    def _patched_loader(name: str, path: Path) -> types.ModuleType:
        if name == "_lp_org_bus":
            return types.SimpleNamespace()
        return real_loader(name, path)

    monkeypatch.setattr(live_probes, "_load_module_from_path", _patched_loader)
    status, _code, _msg = live_probes._probe_core_bus_roundtrip(REPO_ROOT, tmp_path, {}, 2.0)
    assert status == "FAILED"


def test_probe_core_bus_roundtrip_passes_real_org_bus(tmp_path: Path) -> None:
    status, _code, _msg = live_probes._probe_core_bus_roundtrip(REPO_ROOT, tmp_path, {}, 5.0)
    assert status == "LIVE_VERIFIED"


# ---------------------------------------------------------------------------
# 4. _probe_smartscript_pre_pr_verify
# ---------------------------------------------------------------------------


def _make_smartscript_fixture(
    tmp_path: Path,
    *,
    manifest: dict | None = None,
    script_content: str | None = None,
) -> Path:
    ss_dir = tmp_path / ".ops" / "smartscripts" / "pre-pr-verify"
    ss_dir.mkdir(parents=True, exist_ok=True)
    if script_content is not None:
        (ss_dir / "v1_script.py").write_text(script_content, encoding="utf-8")
    if manifest is not None:
        (ss_dir / "v1.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    return tmp_path


def test_probe_smartscript_pre_pr_verify_rejects_empty_manifest(tmp_path: Path) -> None:
    fake_repo = _make_smartscript_fixture(tmp_path / "repo", manifest={})
    status, _code, _msg = live_probes._probe_smartscript_pre_pr_verify(
        fake_repo, tmp_path / "work", {}, 5.0
    )
    assert status == "FAILED"


def test_probe_smartscript_pre_pr_verify_rejects_missing_entrypoint(tmp_path: Path) -> None:
    fake_repo = _make_smartscript_fixture(
        tmp_path / "repo",
        manifest={
            "entrypoint": "v1_script.py",
            "script_sha256": "0" * 64,
        },
        script_content=None,
    )
    status, _code, _msg = live_probes._probe_smartscript_pre_pr_verify(
        fake_repo, tmp_path / "work", {}, 5.0
    )
    assert status == "FAILED"


def test_probe_smartscript_pre_pr_verify_rejects_sha256_mismatch(tmp_path: Path) -> None:
    fake_repo = _make_smartscript_fixture(
        tmp_path / "repo",
        manifest={
            "entrypoint": "v1_script.py",
            "script_sha256": "deadbeef" * 8,
        },
        script_content="print('ok')\n",
    )
    status, _code, _msg = live_probes._probe_smartscript_pre_pr_verify(
        fake_repo, tmp_path / "work", {}, 5.0
    )
    assert status == "FAILED"


def test_probe_smartscript_pre_pr_verify_passes_valid_manifest(tmp_path: Path) -> None:
    script_text = "print('pre-pr-verify ok')\n"
    sha = hashlib.sha256(script_text.encode("utf-8")).hexdigest()
    fake_repo = _make_smartscript_fixture(
        tmp_path / "repo",
        manifest={
            "entrypoint": "v1_script.py",
            "script_sha256": sha,
        },
        script_content=script_text,
    )
    work_dir = tmp_path / "work"
    work_dir.mkdir()
    status, _code, _msg = live_probes._probe_smartscript_pre_pr_verify(
        fake_repo, work_dir, {}, 5.0
    )
    assert status == "LIVE_VERIFIED"


# ---------------------------------------------------------------------------
# 5. Mandatory UNAVAILABLE probe cannot escape as exit code 0
# ---------------------------------------------------------------------------


def test_mandatory_unavailable_probe_fails_report_and_cli(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    target_id = next(iter(sorted(live_probes.MANDATORY_PROBE_IDS)))

    def _unavailable_runner(*_args: object, **_kwargs: object) -> tuple[str, str, dict]:
        return ("UNAVAILABLE", "INJECTED_UNAVAILABLE", {"reason": "negative control"})

    monkeypatch.setitem(live_probes._PROBE_RUNNERS, target_id, _unavailable_runner)

    report = live_probes.run_live_probes(
        repo_root=REPO_ROOT,
        probe_ids=[target_id],
        skip_live=False,
    )
    assert target_id in report.get("mandatory_failures", [])

    exit_code = live_probes.main(["--json", "--probe", target_id])
    assert exit_code == 1


# ---------------------------------------------------------------------------
# 6. guard_universal_safety._has_valid_pre_pr_receipt
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        (
            {
                "head_sha": "abc123",
                "timestamp_utc": "2026-12-30T00:00:00Z",
                "all_passed": True,
                "checks": [],
            },
            False,
        ),
        (
            {
                "head_sha": "abc123",
                "timestamp_utc": "2026-12-30T00:00:00Z",
                "all_passed": True,
                "executed_checks": 0,
            },
            False,
        ),
        (
            {
                "head_sha": "abc123",
                "timestamp_utc": "2026-12-30T00:00:00Z",
                "all_passed": True,
            },
            False,
        ),
        (
            {
                "head_sha": "abc123",
                "timestamp_utc": "2026-12-30T00:00:00Z",
                "all_passed": True,
                "executed_checks": 2,
                "checks": [{"name": "pytest", "ok": True}],
            },
            True,
        ),
        (
            {
                "head_sha": "abc123",
                "timestamp_utc": "2026-12-30T00:00:00Z",
                "all_passed": True,
                "no_applicable_tests": True,
                "no_applicable_tests_reason": "docs-only diff",
            },
            True,
        ),
    ],
)
def test_has_valid_pre_pr_receipt(
    tmp_path: Path, payload: dict, expected: bool
) -> None:
    guard = _load_guard_universal_safety()
    receipt = _write_receipt(tmp_path / "pre_pr_receipt.json", payload)
    assert guard._has_valid_pre_pr_receipt([receipt], "abc123") is expected


# ---------------------------------------------------------------------------
# 7. win32_popup_canary
# ---------------------------------------------------------------------------


def test_win32_popup_canary_detects_injected_console_popup() -> None:
    calls = 0

    def _enum_windows() -> list[dict]:
        nonlocal calls
        calls += 1
        if calls == 1:
            return []
        return [
            {
                "hwnd": 99999,
                "pid": os.getpid() + 1000,
                "class_name": "ConsoleWindowClass",
                "visible": True,
                "image_name": "conhost.exe",
            }
        ]

    child_pid = os.getpid() + 1000
    direct = win32_popup_canary.detect_console_popups(
        baseline_hwnds=set(),
        current_windows=[
            {
                "hwnd": 99999,
                "pid": child_pid,
                "class_name": "ConsoleWindowClass",
                "visible": True,
                "image_name": "conhost.exe",
            }
        ],
        descendant_pids={os.getpid(), child_pid},
    )
    assert len(direct) == 1
    assert direct[0]["hwnd"] == 99999

    result = win32_popup_canary.run_win32_popup_canary(
        repo_root=REPO_ROOT,
        duration_s=0.1,
        sample_interval_s=0.02,
        enum_windows_fn=_enum_windows,
        get_descendant_pids_fn=lambda pid: {pid, child_pid},
        run_workload=False,
    )
    assert result["ok"] is False
    assert result["popups"]
    assert result["verification_mode"] == "win32_live_enum_windows"


def test_win32_popup_canary_clean_run() -> None:
    result = win32_popup_canary.run_win32_popup_canary(
        repo_root=REPO_ROOT,
        duration_s=0.1,
        sample_interval_s=0.02,
        enum_windows_fn=list,
        get_descendant_pids_fn=lambda pid: {pid},
        run_workload=False,
    )
    assert result["ok"] is True
    assert result["popups"] == []
    assert result["verification_mode"] == "win32_live_enum_windows"


def test_win32_popup_canary_posix_static_check_when_non_nt(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(win32_popup_canary, "_is_windows", lambda: False)
    result = win32_popup_canary.run_win32_popup_canary(
        repo_root=REPO_ROOT,
        duration_s=0.05,
        enum_windows_fn=None,
        run_workload=False,
    )
    assert result["verification_mode"] == "posix_static_check"
