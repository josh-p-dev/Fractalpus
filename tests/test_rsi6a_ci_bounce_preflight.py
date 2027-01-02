"""Unmocked tests for fractalpus.rsi.ci_bounce_preflight (RSI-6A #9692)."""

from __future__ import annotations

import argparse
import json
from pathlib import Path

from fractalpus.commands import pre_pr_antibodies_cmd
from fractalpus.rsi.ci_bounce_preflight import main, run_ci_bounce_preflight


def _make_pkg_file(root: Path, rel: str, content: str = "x = 1\n") -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def test_missing_init_py_detected_and_present_passes(tmp_path: Path) -> None:
    _make_pkg_file(tmp_path, "mypkg/__init__.py", "")
    _make_pkg_file(tmp_path, "mypkg/sub/mod.py")

    res_fail = run_ci_bounce_preflight(tmp_path, paths=["mypkg/sub/mod.py"])
    assert not res_fail.ok
    assert len(res_fail.findings) == 1
    finding = res_fail.findings[0]
    assert finding.rule_id == "missing_init_py"
    assert finding.path == "mypkg/sub/__init__.py"
    assert "mypkg/sub/mod.py" in finding.message

    _make_pkg_file(tmp_path, "mypkg/sub/__init__.py", "")
    res_ok = run_ci_bounce_preflight(tmp_path, paths=["mypkg/sub/mod.py"])
    assert res_ok.ok
    assert res_ok.findings == []


def test_json_utf8_bom_detected_and_clean_passes(tmp_path: Path) -> None:
    bom_file = tmp_path / "bom.json"
    bom_file.write_bytes(b"\xef\xbb\xbf{}")
    clean_file = tmp_path / "clean.json"
    clean_file.write_bytes(b"{}\n")

    res_fail = run_ci_bounce_preflight(tmp_path, paths=["bom.json"])
    assert not res_fail.ok
    assert len(res_fail.findings) == 1
    finding = res_fail.findings[0]
    assert finding.rule_id == "json_utf8_bom"
    assert finding.path == "bom.json"
    assert finding.byte_offset == 0

    res_ok = run_ci_bounce_preflight(tmp_path, paths=["clean.json"])
    assert res_ok.ok
    assert res_ok.findings == []


def test_pytest_collect_only_broken_and_valid(tmp_path: Path) -> None:
    _make_pkg_file(tmp_path, "tests/test_broken.py", "import nonexistent_module_xyz_12345\n")
    _make_pkg_file(tmp_path, "tests/test_valid.py", "def test_ok():\n    assert True\n")

    res_fail = run_ci_bounce_preflight(tmp_path, paths=["tests/test_broken.py"])
    assert not res_fail.ok
    assert len(res_fail.findings) == 1
    assert res_fail.findings[0].rule_id == "pytest_collect_failed"
    assert "tests/test_broken.py" in res_fail.findings[0].path

    res_ok = run_ci_bounce_preflight(tmp_path, paths=["tests/test_valid.py"])
    assert res_ok.ok
    assert res_ok.findings == []


def test_cli_main_json_and_exit_codes(tmp_path: Path, capsys: object) -> None:
    bad = tmp_path / "bad.json"
    bad.write_bytes(b"\xef\xbb\xbf{}")
    good = tmp_path / "good.json"
    good.write_bytes(b'{"ok": true}\n')

    rc_fail = main(["--repo-root", str(tmp_path), "--paths", "bad.json", "--json"])
    out_fail = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert rc_fail == 1
    assert out_fail["ok"] is False
    assert out_fail["findings"][0]["rule_id"] == "json_utf8_bom"
    assert out_fail["findings"][0]["byte_offset"] == 0

    rc_ok = main(["--repo-root", str(tmp_path), "--paths", "good.json", "--json"])
    out_ok = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert rc_ok == 0
    assert out_ok["ok"] is True
    assert out_ok["findings"] == []


def test_pre_pr_antibodies_cmd_ci_bounce_wiring(tmp_path: Path, capsys: object) -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    pre_pr_antibodies_cmd.register_parser(sub)

    args = parser.parse_args(["pre-pr-antibodies", "--ci-bounce", "--repo-root", str(tmp_path), "--json"])
    assert args.ci_bounce is True
    rc = pre_pr_antibodies_cmd.cmd_pre_pr_antibodies(args)
    out = json.loads(capsys.readouterr().out)  # type: ignore[attr-defined]
    assert rc == 0
    assert out["ok"] is True
    assert out["mode"] == "ci-bounce"


def test_live_repo_preflight_fast_under_2s() -> None:
    repo_root = Path(__file__).resolve().parents[1]
    res = run_ci_bounce_preflight(repo_root, paths=["fractalpus/rsi/ci_bounce_preflight.py"])
    assert res.ok
    assert res.elapsed_ms < 2000.0
