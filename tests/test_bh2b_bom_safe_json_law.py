"""Tests for BH-2B (#9477): Universal BOM-safe utf-8-sig JSON reader & non-wiping config writes."""

from __future__ import annotations

import json
import os
import sys
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus import bus_io
from scripts import peer_reviewer

UTF8_BOM = b"\xef\xbb\xbf"


def test_bus_io_is_lock_stale_parses_bom_prefixed_json(tmp_path: Path) -> None:
    lock_path = tmp_path / "state.json.lock"
    dead_pid = 999_999_999
    lock_path.write_bytes(
        UTF8_BOM + json.dumps({"pid": dead_pid, "ts": 9999999999.0}).encode("utf-8")
    )
    assert bus_io._is_lock_stale(lock_path, stale_s=60.0) is True

    lock_path.write_bytes(
        UTF8_BOM + json.dumps({"pid": os.getpid(), "ts": 9999999999.0}).encode("utf-8")
    )
    assert bus_io._is_lock_stale(lock_path, stale_s=60.0) is False


def test_bus_io_read_json_file_handles_bom_and_raises_on_errors(tmp_path: Path) -> None:
    bom_obj = tmp_path / "bom_obj.json"
    bom_obj.write_bytes(UTF8_BOM + json.dumps({"ok": True, "n": 7}).encode("utf-8"))
    assert bus_io.read_json_file(bom_obj, require_dict=True) == {"ok": True, "n": 7}

    bom_list = tmp_path / "bom_list.json"
    bom_list.write_bytes(UTF8_BOM + json.dumps([1, 2, 3]).encode("utf-8"))
    assert bus_io.read_json_file(bom_list) == [1, 2, 3]
    with pytest.raises(ValueError, match="Expected JSON object"):
        bus_io.read_json_file(bom_list, require_dict=True)

    corrupt = tmp_path / "corrupt.json"
    corrupt.write_bytes(b"{not valid json")
    with pytest.raises(json.JSONDecodeError):
        bus_io.read_json_file(corrupt)

    missing = tmp_path / "missing.json"
    with pytest.raises(FileNotFoundError):
        bus_io.read_json_file(missing)


def test_bus_io_atomic_write_json_is_bom_free(tmp_path: Path) -> None:
    target = tmp_path / "out.json"
    bus_io.atomic_write_json(target, {"hello": "world"})
    raw = target.read_bytes()
    assert not raw.startswith(UTF8_BOM)
    assert json.loads(raw.decode("utf-8")) == {"hello": "world"}


def test_peer_reviewer_read_json_dict_parses_bom(tmp_path: Path) -> None:
    cfg = tmp_path / "cfg.json"
    cfg.write_bytes(UTF8_BOM + json.dumps({"alpha": 1}).encode("utf-8"))
    assert peer_reviewer._read_json_dict(cfg) == {"alpha": 1}


def test_peer_reviewer_set_enabled_reads_bom_and_writes_bom_free(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cfg_path = ops_dir / "fractalpus.json"
    existing = {"existing_key": "keep_me", "peer_reviewers": {"codex": {"enabled": False}}}
    cfg_path.write_bytes(UTF8_BOM + json.dumps(existing).encode("utf-8"))

    res = peer_reviewer.set_peer_reviewer_enabled(
        tmp_path,
        "codex",
        True,
        model="test-model",
        effort="medium",
    )
    assert res["ok"] is True
    assert res["enabled"] is True

    raw = cfg_path.read_bytes()
    assert not raw.startswith(UTF8_BOM)
    updated = json.loads(raw.decode("utf-8"))
    assert updated["existing_key"] == "keep_me"
    assert updated["peer_reviewers"]["codex"]["enabled"] is True
    assert updated["peer_reviewers"]["codex"]["default_model"] == "test-model"
    assert updated["peer_reviewers"]["codex"]["effort"] == "medium"


@pytest.mark.parametrize(
    "raw_bytes",
    [
        b'{"broken": ',
        UTF8_BOM + b'{"broken": ',
        b"[1, 2, 3]",
        UTF8_BOM + b'"a string"',
        b"\xff\xfe\x00\x01",
    ],
)
def test_peer_reviewer_set_enabled_fails_closed_without_wiping(
    tmp_path: Path, raw_bytes: bytes
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cfg_path = ops_dir / "fractalpus.json"
    cfg_path.write_bytes(raw_bytes)

    with pytest.raises(ValueError, match="Refusing to overwrite"):
        peer_reviewer.set_peer_reviewer_enabled(tmp_path, "codex", True)

    assert cfg_path.read_bytes() == raw_bytes


def test_peer_reviewer_set_enabled_propagates_oserror_without_wiping(
    tmp_path: Path,
) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cfg_path = ops_dir / "fractalpus.json"
    original = b'{"existing": true}\n'
    cfg_path.write_bytes(original)

    orig_read_text = Path.read_text

    def _fail_on_cfg(self: Path, *args: object, **kwargs: object) -> str:
        if self == cfg_path:
            raise PermissionError("simulated read lock")
        return orig_read_text(self, *args, **kwargs)  # type: ignore[arg-type]

    with (
        patch.object(Path, "read_text", _fail_on_cfg),
        pytest.raises(PermissionError, match="simulated read lock"),
    ):
        peer_reviewer.set_peer_reviewer_enabled(tmp_path, "codex", True)

    assert cfg_path.read_bytes() == original


def test_peer_reviewer_ledger_readers_handle_bom(tmp_path: Path) -> None:
    ledger = tmp_path / "peer_review_ledger.jsonl"
    rec = {"pr": "9477", "diff_hash": "abc123", "exit_code": 0, "status": "ok"}
    ledger.write_bytes(UTF8_BOM + (json.dumps(rec) + "\n").encode("utf-8"))

    assert peer_reviewer._count_prior_passes(ledger, pr="9477", diff_hash=None) == 1
    assert peer_reviewer._count_prior_passes(ledger, pr=None, diff_hash="abc123") == 1
    latest = peer_reviewer._latest_prior_pass_record(ledger, pr="9477", diff_hash=None)
    assert latest is not None
    assert latest["diff_hash"] == "abc123"


def test_peer_reviewer_codex_meta_and_output_readers_use_utf8_sig(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Verify BOM-prefixed output/meta files are read cleanly during codex dispatch.
    class _FakeAstra:
        @staticmethod
        def main(argv: list[str]) -> int:
            out_idx = argv.index("-o") + 1
            meta_idx = argv.index("--meta-json") + 1
            Path(argv[out_idx]).write_bytes(UTF8_BOM + b"Verdict: PASS\nLGTM")
            Path(argv[meta_idx]).write_bytes(
                UTF8_BOM
                + json.dumps(
                    {
                        "input_tokens": 42,
                        "output_tokens": 11,
                        "token_source": "usage_json",
                    }
                ).encode("utf-8")
            )
            return 0

    fake_det = {
        "ok": True,
        "max_passes_per_pr": 1,
        "auto_leverage_when_enabled": True,
        "providers": {
            "codex": {
                "enabled": True,
                "available": True,
                "cli": "codex",
                "default_model": "gpt-test",
                "effort": "low",
            },
            "claude_code": {
                "enabled": False,
                "available": False,
                "cli": "claude",
                "default_model": None,
                "effort": "auto",
            },
        },
        "any_enabled": True,
        "any_available": True,
        "preferred_provider": "codex",
    }

    monkeypatch.setitem(sys.modules, "invoke_astra_portable", _FakeAstra())
    with patch.object(peer_reviewer, "detect_peer_reviewers", return_value=fake_det):
        result = peer_reviewer.run_peer_review(
            cwd=tmp_path,
            provider="codex",
            prompt="Review this",
            pr="9477",
            diff_files=["scripts/peer_reviewer.py"],
            diff_hash="deadbeef",
        )

    assert result["exit_code"] == 0
    assert result["output"] == "Verdict: PASS\nLGTM"
    assert result.get("input_tokens") == 42
    assert result.get("output_tokens") == 11
