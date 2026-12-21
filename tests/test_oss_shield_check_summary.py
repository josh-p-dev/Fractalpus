"""Standalone unit tests for `oss_shield_check --summary` output mode."""

from __future__ import annotations

import json
from pathlib import Path
import sys

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))

from fractalpus.oss_shield import (
    RiskVerdict,
    VERDICT_ALLOW,
    VERDICT_BLOCK,
    VERDICT_REVIEW_REQUIRED,
)
from scripts import oss_shield_check


def _make_empty_diff(tmp_path: Path) -> Path:
    diff_file = tmp_path / "change.diff"
    diff_file.write_text("", encoding="utf-8")
    return diff_file


def _stub_verdict(
    monkeypatch: pytest.MonkeyPatch,
    *,
    verdict: str,
    requires_maintainer_signoff: bool = False,
    requires_security_audit: bool = False,
    sensitive_paths: tuple[str, ...] = (),
) -> None:
    monkeypatch.setattr(oss_shield_check, "scan_diff", lambda _text: ([], []))
    monkeypatch.setattr(
        oss_shield_check,
        "evaluate_verdict",
        lambda _findings, _sensitive: RiskVerdict(
            verdict=verdict,
            requires_maintainer_signoff=requires_maintainer_signoff,
            requires_security_audit=requires_security_audit,
            findings=(),
            sensitive_paths=sensitive_paths,
            summary=f"Stubbed verdict: {verdict}",
        ),
    )


def test_summary_allow_single_line_json(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    diff_file = _make_empty_diff(tmp_path)
    _stub_verdict(monkeypatch, verdict=VERDICT_ALLOW)

    rc = oss_shield_check.main(["--diff-file", str(diff_file), "--summary"])
    out = capsys.readouterr().out

    assert rc == 0
    raw = out.rstrip("\r\n")
    assert "\n" not in raw
    assert "\r" not in raw
    assert len(raw.encode("utf-8")) < 2048

    data = json.loads(raw)
    assert data["verdict"] == VERDICT_ALLOW
    assert data["requires_maintainer_signoff"] is False
    assert data["requires_security_audit"] is False
    assert data["finding_count"] == 0
    assert data["sensitive_path_count"] == 0


@pytest.mark.parametrize(
    ("extra_args", "expected_rc"),
    [
        ([], 0),
        (["--fail-on-review"], 2),
    ],
)
def test_summary_review_required_exit_codes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    extra_args: list[str],
    expected_rc: int,
) -> None:
    diff_file = _make_empty_diff(tmp_path)
    _stub_verdict(
        monkeypatch,
        verdict=VERDICT_REVIEW_REQUIRED,
        requires_maintainer_signoff=True,
        requires_security_audit=False,
        sensitive_paths=(".github/workflows/ci.yml",),
    )

    rc = oss_shield_check.main(["--diff-file", str(diff_file), "--summary", *extra_args])
    out = capsys.readouterr().out

    assert rc == expected_rc
    raw = out.rstrip("\r\n")
    assert "\n" not in raw
    assert "\r" not in raw
    assert len(raw.encode("utf-8")) < 2048

    data = json.loads(raw)
    assert data["verdict"] == VERDICT_REVIEW_REQUIRED
    assert data["requires_maintainer_signoff"] is True
    assert data["requires_security_audit"] is False
    assert data["finding_count"] == 0
    assert data["sensitive_path_count"] == 1


def test_summary_block_exit_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    diff_file = _make_empty_diff(tmp_path)
    _stub_verdict(
        monkeypatch,
        verdict=VERDICT_BLOCK,
        requires_maintainer_signoff=True,
        requires_security_audit=True,
    )

    rc = oss_shield_check.main(["--diff-file", str(diff_file), "--summary"])
    out = capsys.readouterr().out

    assert rc == 2
    raw = out.rstrip("\r\n")
    assert "\n" not in raw
    assert "\r" not in raw
    assert len(raw.encode("utf-8")) < 2048

    data = json.loads(raw)
    assert data["verdict"] == VERDICT_BLOCK
    assert data["requires_maintainer_signoff"] is True
    assert data["requires_security_audit"] is True
    assert data["finding_count"] == 0
    assert data["sensitive_path_count"] == 0


def test_default_text_output_unchanged(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    diff_file = _make_empty_diff(tmp_path)
    _stub_verdict(monkeypatch, verdict=VERDICT_ALLOW)

    rc = oss_shield_check.main(["--diff-file", str(diff_file)])
    out = capsys.readouterr().out

    assert rc == 0
    assert "OSS Shield verdict:" in out
    assert f"OSS Shield verdict: {VERDICT_ALLOW}" in out
