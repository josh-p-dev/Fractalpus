"""Edge-case behavioral tests for fractalpus.bus.directory and fractalpus.bus.finish."""

from __future__ import annotations

import argparse
import json
import math
from pathlib import Path

import pytest

from fractalpus.bus.directory import (
    FORWARDING_ALIASES_FILENAME,
    _atomic_write_json,
    list_bus_directory,
    load_forwarding_aliases,
    register_forwarding_alias,
    resolve_forwarding_alias,
)
from fractalpus.bus.finish import (
    _parse_receipts,
    atomic_write_done_json,
    cmd_finish,
    validate_done_payload,
)


def _valid_done_payload(**overrides: object) -> dict[str, object]:
    payload: dict[str, object] = {
        "status": "done",
        "issue": 42,
        "pr_number": 99,
        "pr_url": "https://example.com/org/repo/pull/99",
        "commit_sha": "abcdef1234567",
        "gh_issue_updated": True,
        "completed_at_utc": "2026-01-01T00:00:00Z",
        "epic": 10,
        "l3_subagents_count": 0,
        "receipts": {"pytest": "passed"},
    }
    payload.update(overrides)
    return payload


def _finish_args(output: Path, **overrides: object) -> argparse.Namespace:
    defaults: dict[str, object] = {
        "output": str(output),
        "status": "done",
        "issue": 42,
        "pr_number": 99,
        "pr_url": "https://example.com/org/repo/pull/99",
        "commit_sha": "abcdef1234567",
        "gh_issue_updated": True,
        "completed_at_utc": "2026-01-01T00:00:00Z",
        "epic": None,
        "branch": "",
        "summary": "",
        "receipts": None,
        "l3_subagents_count": None,
        "dry_run": False,
        "json": True,
        "sync_board": False,
        "close": False,
        "board_status": "in-review",
        "repo": "",
        "ops_dir": None,
    }
    defaults.update(overrides)
    return argparse.Namespace(**defaults)


# ---------------------------------------------------------------------------
# fractalpus.bus.directory
# ---------------------------------------------------------------------------


def test_list_bus_directory_missing_dir(tmp_path: Path) -> None:
    missing = tmp_path / "does_not_exist"
    result = list_bus_directory(missing, binary_path=tmp_path / "no_binary")
    assert result["ok"] is True
    assert result["exists"] is False
    assert result["entries"] == []
    assert result["count"] == 0
    assert result["used_native"] is False


def test_list_bus_directory_filters_noise_files(tmp_path: Path) -> None:
    (tmp_path / "shift_a.json").write_text("{}", encoding="utf-8")
    (tmp_path / "shift_b.json").write_text("{}", encoding="utf-8")
    (tmp_path / "shift_a.staleness").write_text("", encoding="utf-8")
    (tmp_path / "shift_a.staleness.json").write_text("{}", encoding="utf-8")
    (tmp_path / "DONE.json").write_text("{}", encoding="utf-8")
    (tmp_path / ".hidden.json").write_text("{}", encoding="utf-8")
    (tmp_path / "notes.txt").write_text("hello", encoding="utf-8")
    (tmp_path / "subdir.json").mkdir()

    result = list_bus_directory(tmp_path, binary_path=tmp_path / "no_binary")
    assert result["ok"] is True
    assert result["exists"] is True
    assert result["entries"] == ["shift_a.json", "shift_b.json"]
    assert result["count"] == 2


@pytest.mark.parametrize("raw", ["{corrupt json", "[1, 2, 3]", '"just a string"'])
def test_load_forwarding_aliases_corrupt_and_non_dict(tmp_path: Path, raw: str) -> None:
    (tmp_path / FORWARDING_ALIASES_FILENAME).write_text(raw, encoding="utf-8")

    assert load_forwarding_aliases(tmp_path, strict=False) == {}
    with pytest.raises(ValueError):
        load_forwarding_aliases(tmp_path, strict=True)


@pytest.mark.parametrize("raw", ['{"a": NaN}', '{"a": Infinity}', '{"a": -Infinity}'])
def test_load_forwarding_aliases_non_finite_strict_raises(tmp_path: Path, raw: str) -> None:
    (tmp_path / FORWARDING_ALIASES_FILENAME).write_text(raw, encoding="utf-8")

    assert load_forwarding_aliases(tmp_path, strict=False) == {}
    with pytest.raises(ValueError):
        load_forwarding_aliases(tmp_path, strict=True)


@pytest.mark.parametrize(
    ("old_cid", "new_cid"),
    [
        ("", "cid-2"),
        ("   ", "cid-2"),
        ("cid-1", ""),
        ("cid-1", "   "),
        ("cid-1", "cid-1"),
        ("cid-1", " cid-1 "),
    ],
)
def test_register_forwarding_alias_rejects_invalid_ids(
    tmp_path: Path, old_cid: str, new_cid: str
) -> None:
    with pytest.raises(ValueError):
        register_forwarding_alias(tmp_path, old_cid, new_cid)


def test_forwarding_alias_chain_and_cycle_safe(tmp_path: Path) -> None:
    register_forwarding_alias(tmp_path, "cid-1", "cid-2")
    register_forwarding_alias(tmp_path, "cid-2", "cid-3")
    assert resolve_forwarding_alias(tmp_path, "cid-1") == "cid-3"
    assert resolve_forwarding_alias(tmp_path, "cid-unknown") == "cid-unknown"

    # Introduce a cycle: cid-3 -> cid-1
    register_forwarding_alias(tmp_path, "cid-3", "cid-1")
    resolved = resolve_forwarding_alias(tmp_path, "cid-1")
    assert resolved in {"cid-1", "cid-2", "cid-3"}


@pytest.mark.parametrize("bad_val", [math.nan, math.inf, -math.inf])
def test_atomic_write_json_rejects_non_finite_and_cleans_tmp(
    tmp_path: Path, bad_val: float
) -> None:
    target = tmp_path / "payload.json"
    with pytest.raises(ValueError):
        _atomic_write_json(target, {"val": bad_val})

    assert not target.exists()
    leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


# ---------------------------------------------------------------------------
# fractalpus.bus.finish
# ---------------------------------------------------------------------------


def test_validate_done_payload_accepts_valid_payload() -> None:
    assert validate_done_payload(_valid_done_payload()) == []


@pytest.mark.parametrize(
    "bad_payload",
    [
        "not-a-mapping",
        _valid_done_payload(status=""),
        _valid_done_payload(status=None),
        _valid_done_payload(issue=0),
        _valid_done_payload(issue=-1),
        _valid_done_payload(issue=True),
        _valid_done_payload(pr_number=0),
        _valid_done_payload(pr_number=False),
        _valid_done_payload(pr_url="ftp://example.com/pr/1"),
        _valid_done_payload(pr_url="https://example.com/has space"),
        _valid_done_payload(pr_url="https://"),
        _valid_done_payload(commit_sha="abc123"),
        _valid_done_payload(commit_sha="zzzzzzz"),
        _valid_done_payload(gh_issue_updated="true"),
        _valid_done_payload(completed_at_utc="2026-01-01"),
        _valid_done_payload(completed_at_utc="2026-01-01T00:00:00+02:00"),
        _valid_done_payload(l3_subagents_count=-1),
        _valid_done_payload(receipts={"score": math.nan}),
        _valid_done_payload(receipts={"score": math.inf}),
        _valid_done_payload(extra={"nested": [1, {"x": -math.inf}]}),
    ],
)
def test_validate_done_payload_rejects_invalid_inputs(bad_payload: object) -> None:
    errors = validate_done_payload(bad_payload)  # type: ignore[arg-type]
    assert errors


def test_atomic_write_done_json_bomless_utf8_lf_and_rejects_nan(tmp_path: Path) -> None:
    good = tmp_path / "DONE.json"
    atomic_write_done_json(good, _valid_done_payload())
    raw = good.read_bytes()
    assert not raw.startswith(b"\xef\xbb\xbf")
    assert b"\r\n" not in raw
    assert json.loads(raw.decode("utf-8"))["issue"] == 42

    bad = tmp_path / "BAD.json"
    with pytest.raises(ValueError):
        atomic_write_done_json(bad, _valid_done_payload(receipts={"x": math.nan}))
    assert not bad.exists()
    leftovers = [p for p in tmp_path.iterdir() if p.name.endswith(".tmp")]
    assert leftovers == []


def test_parse_receipts_json_and_csv() -> None:
    assert _parse_receipts("pytest ok, ruff ok") == ["pytest ok", "ruff ok"]
    assert _parse_receipts('{"a": 1}') == {"a": 1}
    assert _parse_receipts("   ") is None
    with pytest.raises(ValueError):
        _parse_receipts('{"x": NaN}')
    with pytest.raises(ValueError):
        _parse_receipts('{"x": Infinity}')


def test_cmd_finish_dry_run_and_invalid_payload(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    target = tmp_path / "DONE.json"

    rc_dry = cmd_finish(_finish_args(target, dry_run=True))
    assert rc_dry == 0
    assert not target.exists()
    out = json.loads(capsys.readouterr().out)
    assert out["ok"] is True
    assert out["dry_run"] is True

    rc_bad = cmd_finish(_finish_args(target, issue=0, commit_sha="bad"))
    assert rc_bad == 2
    assert not target.exists()
    err_out = json.loads(capsys.readouterr().out)
    assert err_out["ok"] is False
    assert err_out["validation_errors"]
