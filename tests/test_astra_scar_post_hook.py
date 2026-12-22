"""Tests for post-Astra Pass-1 scar harvesting hook in invoke_astra_portable.py."""

from __future__ import annotations

import importlib.util
import json
import sys
import types
from pathlib import Path
from unittest import mock

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_script_module(name: str, filename: str):
    path = REPO_ROOT / "scripts" / filename
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


harvester = _load_script_module("astra_scar_harvester", "astra_scar_harvester.py")
iap = _load_script_module("invoke_astra_portable", "invoke_astra_portable.py")

_SAMPLE_FAIL_RECEIPT = """# Astra Pass-1 Audit (PR #1353)
Verdict: FAIL

## P0 findings
1. **P0 — Uncaught harvest error.** [EXECUTED]
`scripts/invoke_astra_portable.py:940` swallows harvester exceptions silently.
**Fix:** Surface errors in stderr and receipt JSON.

## P0 findings (duplicate)
1. **P0 — Uncaught harvest error.** [EXECUTED]
`scripts/invoke_astra_portable.py:940` swallows harvester exceptions silently.
**Fix:** Surface errors in stderr and receipt JSON.
"""


def _write_fake_codex_script(tmp_path: Path, report_text: str) -> Path:
    """Create a tiny Python-based fake codex executable wrapper isn't needed if we mock Popen."""
    fake_exe = tmp_path / "fake_codex.exe"
    fake_exe.write_text("", encoding="utf-8")
    return fake_exe


def _make_fake_popen(report_text: str):
    """Return a Popen factory that writes report_text to the -o temp path and exits 0."""

    def _fake_popen(cmd, **kwargs):
        if "-o" in cmd:
            out_idx = cmd.index("-o") + 1
            Path(cmd[out_idx]).write_text(report_text, encoding="utf-8")
        proc = mock.MagicMock()
        proc.returncode = 0
        proc.communicate.return_value = (b"session id: 12345678-1234-1234-1234-123456789abc\n", b"")
        return proc

    return _fake_popen


def test_dry_run_emits_valid_plan_with_zero_mutations(tmp_path: Path) -> None:
    """Dry-run emits a valid deduplicated draft-actions plan with zero GH or test-file writes."""
    fake_exe = _write_fake_codex_script(tmp_path, _SAMPLE_FAIL_RECEIPT)
    out_md = tmp_path / "astra_report.md"
    plan_json = tmp_path / "scar_plan.json"
    meta_json = tmp_path / "meta.json"

    with (
        mock.patch.object(iap.subprocess, "Popen", side_effect=_make_fake_popen(_SAMPLE_FAIL_RECEIPT)),
        mock.patch.object(harvester, "apply_draft_actions") as mock_apply,
    ):
        rc = iap.main([
            "--codex-exe", str(fake_exe),
            "--cwd", str(tmp_path),
            "--prompt", "audit diff",
            "--effort", "low",
            "--output", str(out_md),
            "--meta-json", str(meta_json),
            "--harvest-scars-out", str(plan_json),
        ])

    assert rc == 0
    assert plan_json.is_file()
    mock_apply.assert_not_called()

    plan = json.loads(plan_json.read_text(encoding="utf-8"))
    assert plan["dry_run"] is True
    assert harvester.validate_draft_actions_plan(plan) == []
    # Duplicate P0 finding is deduplicated by reused astra_scar_harvester.
    assert len(plan["actions"]) == 1

    # No test stub file should be written into cwd under dry-run.
    target_stub = tmp_path / plan["actions"][0]["target_test_path"]
    assert not target_stub.exists()

    meta = json.loads(meta_json.read_text(encoding="utf-8"))
    assert meta["scar_harvest_path"] == str(plan_json)
    assert meta["scar_harvest_count"] == 1
    assert meta["scar_harvest_error"] is None
    assert meta["scar_harvest_applied"] is False


def test_harvest_error_is_surfaced_honestly(tmp_path: Path, capsys) -> None:
    """Harvester exceptions are surfaced in both stderr and receipt JSON (never swallowed)."""
    fake_exe = _write_fake_codex_script(tmp_path, _SAMPLE_FAIL_RECEIPT)
    out_md = tmp_path / "astra_report.md"
    plan_json = tmp_path / "scar_plan.json"
    meta_json = tmp_path / "meta.json"

    failing_harvester = types.SimpleNamespace(
        parse_receipt_file=mock.Mock(side_effect=RuntimeError("boom parse failure")),
    )

    with (
        mock.patch.object(iap.subprocess, "Popen", side_effect=_make_fake_popen(_SAMPLE_FAIL_RECEIPT)),
        mock.patch.object(iap, "astra_scar_harvester", failing_harvester),
    ):
        rc = iap.main([
            "--codex-exe", str(fake_exe),
            "--cwd", str(tmp_path),
            "--prompt", "audit diff",
            "--effort", "low",
            "--output", str(out_md),
            "--meta-json", str(meta_json),
            "--harvest-scars-out", str(plan_json),
        ])

    assert rc == 0
    captured = capsys.readouterr()
    assert "boom parse failure" in captured.err

    meta = json.loads(meta_json.read_text(encoding="utf-8"))
    assert meta["scar_harvest_error"] is not None
    assert "boom parse failure" in meta["scar_harvest_error"]
    assert meta["scar_harvest_applied"] is False


def test_apply_is_strictly_gated(tmp_path: Path) -> None:
    """apply_draft_actions is called only when --harvest-scars-apply is explicitly passed."""
    fake_exe = _write_fake_codex_script(tmp_path, _SAMPLE_FAIL_RECEIPT)
    out_md = tmp_path / "astra_report.md"
    plan_json = tmp_path / "scar_plan.json"
    meta_json = tmp_path / "meta.json"

    with (
        mock.patch.object(iap.subprocess, "Popen", side_effect=_make_fake_popen(_SAMPLE_FAIL_RECEIPT)),
        mock.patch.object(harvester, "apply_draft_actions", return_value=[]) as mock_apply,
    ):
        rc = iap.main([
            "--codex-exe", str(fake_exe),
            "--cwd", str(tmp_path),
            "--prompt", "audit diff",
            "--effort", "low",
            "--output", str(out_md),
            "--meta-json", str(meta_json),
            "--harvest-scars-out", str(plan_json),
            "--harvest-scars-apply",
        ])

    assert rc == 0
    mock_apply.assert_called_once()
    called_plan = mock_apply.call_args.args[0]
    assert called_plan["dry_run"] is False

    meta = json.loads(meta_json.read_text(encoding="utf-8"))
    assert meta["scar_harvest_applied"] is True
    assert meta["scar_harvest_error"] is None
