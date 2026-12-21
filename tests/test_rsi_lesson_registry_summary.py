"""Tests for scripts/rsi_lesson_registry.py --summary compact output flag."""

from __future__ import annotations

import importlib.util
import json
import sys
from pathlib import Path

import pytest

_HELPER_PATH = Path(__file__).resolve().parent.parent / "scripts" / "_sibling_loader.py"
_HELPER_SPEC = importlib.util.spec_from_file_location("_sibling_loader", _HELPER_PATH)
assert _HELPER_SPEC is not None and _HELPER_SPEC.loader is not None
_HELPER_MOD = sys.modules.get("_sibling_loader")
if _HELPER_MOD is None:
    _HELPER_MOD = importlib.util.module_from_spec(_HELPER_SPEC)
    sys.modules["_sibling_loader"] = _HELPER_MOD
    _HELPER_SPEC.loader.exec_module(_HELPER_MOD)

rlr = _HELPER_MOD.load_sibling_module("rsi_lesson_registry")


def _write_json(path: Path, data: dict) -> Path:
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _sample_live_receipt(verdict: str = "revert") -> dict:
    return {
        "generated_at_utc": "2026-12-01T00:00:00Z",
        "summary": {
            "verdict": verdict,
            "paired": {"wins": 0, "losses": 2, "ties": 1},
        },
    }


def _run(capsys: pytest.CaptureFixture[str], argv: list[str]) -> tuple[int, str]:
    rc = rlr.main(argv)
    out = capsys.readouterr().out
    return rc, out


def test_default_output_remains_json(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    receipt = _write_json(tmp_path / "live_receipt.json", _sample_live_receipt())
    reg_path = tmp_path / "registry.json"
    manifest_path = tmp_path / "manifest.json"

    rc, out = _run(capsys, ["bootstrap", "--live-receipt", str(receipt), "--out", str(reg_path)])
    assert rc == 0
    boot_obj = json.loads(out)
    assert boot_obj["out"] == str(reg_path)
    assert "registry_sha256" in boot_obj

    rc, out = _run(
        capsys,
        [
            "resolve",
            "--registry",
            str(reg_path),
            "--domain",
            rlr.DEFAULT_DOMAIN,
            "--tags",
            "account_ledger,transfer",
            "--worker-generation",
            "gen-1",
            "--out",
            str(manifest_path),
        ],
    )
    assert rc == 0
    man_obj = json.loads(out)
    assert man_obj["worker_generation"] == "gen-1"

    rc, out = _run(
        capsys,
        [
            "verify",
            "--registry",
            str(reg_path),
            "--manifest",
            str(manifest_path),
            "--live-receipt",
            str(receipt),
        ],
    )
    assert rc == 0
    ver_obj = json.loads(out)
    assert ver_obj["valid"] is True


@pytest.mark.parametrize("flag_pos", ["before", "after"])
def test_summary_all_subcommands_single_line(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    flag_pos: str,
) -> None:
    receipt = _write_json(tmp_path / "live_receipt.json", _sample_live_receipt())
    reg_path = tmp_path / f"registry_{flag_pos}.json"
    manifest_path = tmp_path / f"manifest_{flag_pos}.json"

    def cmd(sub: list[str]) -> list[str]:
        if flag_pos == "before":
            return ["--summary", *sub]
        return [*sub, "--summary"]

    # bootstrap
    rc, out = _run(capsys, cmd(["bootstrap", "--live-receipt", str(receipt), "--out", str(reg_path)]))
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "bootstrap" in lines[0]
    assert "registry_sha256=" in lines[0]

    # ingest (duplicate receipt -> exit 0, duplicate=True)
    rc, out = _run(capsys, cmd(["ingest", "--registry", str(reg_path), "--receipt", str(receipt)]))
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "ingest" in lines[0]
    assert "duplicate=True" in lines[0]

    # resolve
    rc, out = _run(
        capsys,
        cmd(
            [
                "resolve",
                "--registry",
                str(reg_path),
                "--domain",
                rlr.DEFAULT_DOMAIN,
                "--tags",
                "account_ledger",
                "--worker-generation",
                "gen-2",
                "--out",
                str(manifest_path),
            ]
        ),
    )
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "resolve" in lines[0]
    assert "injected=1" in lines[0]
    assert "excluded=1" in lines[0]
    assert "manifest_sha256=" in lines[0]

    # verify (valid)
    rc, out = _run(
        capsys,
        cmd(
            [
                "verify",
                "--registry",
                str(reg_path),
                "--manifest",
                str(manifest_path),
                "--live-receipt",
                str(receipt),
            ]
        ),
    )
    assert rc == 0
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "verify" in lines[0]
    assert "valid=True" in lines[0]
    assert "violations=0" in lines[0]


def test_verify_error_path_summary_exit_1(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    rc, out = _run(
        capsys,
        [
            "verify",
            "--summary",
            "--registry",
            str(tmp_path / "missing_reg.json"),
            "--manifest",
            str(tmp_path / "missing_man.json"),
            "--live-receipt",
            str(tmp_path / "missing_rcpt.json"),
        ],
    )
    assert rc == 1
    lines = out.strip().splitlines()
    assert len(lines) == 1
    assert "verify valid=False" in lines[0]
    assert "violations=1" in lines[0]


def test_format_registry_summary_collapses_newlines() -> None:
    summary = rlr.format_registry_summary(
        "ingest",
        {
            "lesson_id": "l-1\nline2",
            "status": "reverted",
            "accepted": False,
            "duplicate_ignored": False,
            "policy_revision": 2,
            "rejected_reason": "bad\nreason",
        },
    )
    assert "\n" not in summary
    assert "reason=bad reason" in summary
