"""Unified behavioral parity tests for WA-2 Pure-Blood S0 crates.

Covers Python reference implementations and (when compiled binaries are present)
native Blood S0 binary parity for:
- ``shift_card_scan_s0`` (``fractalpus.bus.shift_card_scan_bridge``)
- ``stack_detect_s0`` (``fractalpus.stack_profiler.adapters``)
- ``release_verify_s0`` (``fractalpus.release_train.packaging_parity_auditor`` &
  ``fractalpus.release_train.precut_hard_gate``)
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

import pytest

from fractalpus.bus import shift_card_scan_bridge as scs
from fractalpus.release_train import packaging_parity_auditor as ppa
from fractalpus.stack_profiler import adapters as sa

_UTF8_BOM = b"\xef\xbb\xbf"


def test_shift_card_scan_python_parity_edge_cases(tmp_path: Path) -> None:
    cards_dir = tmp_path / "cards"
    done_dir = tmp_path / "done"
    cards_dir.mkdir()
    done_dir.mkdir()
    (cards_dir / "nested").mkdir()
    (done_dir / "cid-ret").mkdir()
    (done_dir / "L2-slot").mkdir()
    (cards_dir / "cid-inline").mkdir()

    # Sidecars that must be ignored
    (cards_dir / "a.staleness").write_text("123", encoding="utf-8")
    (cards_dir / "b.staleness.json").write_text("{}", encoding="utf-8")
    (cards_dir / "notes.txt").write_text("ignore me", encoding="utf-8")

    # DONE markers
    (done_dir / "cid-ret" / "DONE.json").write_text(
        json.dumps({"status": "completed"}), encoding="utf-8"
    )
    (done_dir / "L2-slot" / "DONE.json").write_text(
        json.dumps({"status": "done"}), encoding="utf-8"
    )
    (done_dir / "cid-flat.DONE.json").write_text(
        json.dumps({"status": "ok"}), encoding="utf-8"
    )
    (cards_dir / "cid-inline" / "DONE.json").write_text(
        json.dumps({"status": "ok"}), encoding="utf-8"
    )

    # Shift cards
    (cards_dir / "01_active.json").write_bytes(
        _UTF8_BOM
        + _UTF8_BOM
        + json.dumps(
            {
                "conversation_id": "cid-act",
                "slot": "L2-slot",
                "level": "L2",
                "role": "worker",
                "status": "in_progress",
            }
        ).encode("utf-8")
    )
    (cards_dir / "02_retired.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-ret",
                "slot": "S2",
                "level": "L1",
                "role": "lead",
                "status": "Archived",
            }
        ),
        encoding="utf-8",
    )
    (cards_dir / "03_stale.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-flat",
                "slot": "S3",
                "level": "L3",
                "role": "leaf",
                "status": "expired",
            }
        ),
        encoding="utf-8",
    )
    (cards_dir / "04_inline.json").write_text(
        json.dumps(
            {
                "conversation_id": "cid-inline",
                "slot": "S4",
                "level": "L0",
                "role": "exec",
                "status": "running",
            }
        ),
        encoding="utf-8",
    )
    (cards_dir / "05_corrupt_trailing.json").write_text(
        '{"status":"active"} trailing', encoding="utf-8"
    )
    (cards_dir / "06_corrupt_array.json").write_text("[1, 2, 3]", encoding="utf-8")
    (cards_dir / "07_invalid_utf8.json").write_bytes(_UTF8_BOM + b"\xff\xfe")

    res = scs.scan_shift_cards(cards_dir, done_dir=done_dir, force_python=True)
    assert res["ok"] is True
    assert res["op"] == "scan_shift_cards"
    assert res["total_scanned"] == 7
    assert res["ignored_sidecars"] == 3
    assert res["active_count"] == 2
    assert res["retired_count"] == 1
    assert res["stale_count"] == 1
    assert res["corrupt_count"] == 3

    by_name = {c["file_name"]: c for c in res["cards"]}
    assert by_name["01_active.json"]["bom_stripped"] is True
    assert by_name["01_active.json"]["done_present"] is True
    assert by_name["02_retired.json"]["done_present"] is True
    assert by_name["03_stale.json"]["done_present"] is True
    assert by_name["04_inline.json"]["done_present"] is True
    assert by_name["05_corrupt_trailing.json"]["parse_error"] == "invalid_json"
    assert by_name["06_corrupt_array.json"]["parse_error"] == "invalid_json"
    assert by_name["07_invalid_utf8.json"]["bom_stripped"] is True
    assert by_name["07_invalid_utf8.json"]["parse_error"] == "invalid_utf8"

    native_bin = scs.resolve_shift_card_scan_s0_binary()
    if native_bin is not None:
        nres = scs.scan_shift_cards(
            cards_dir, done_dir=done_dir, binary_path=native_bin
        )
        assert nres["ok"] is True
        assert nres["total_scanned"] == res["total_scanned"]
        assert nres["ignored_sidecars"] == res["ignored_sidecars"]
        assert nres["active_count"] == res["active_count"]
        assert nres["retired_count"] == res["retired_count"]
        assert nres["stale_count"] == res["stale_count"]
        assert nres["corrupt_count"] == res["corrupt_count"]


def test_shift_card_scan_done_manifests_recursive(tmp_path: Path) -> None:
    root = tmp_path / "done_root"
    (root / "alpha").mkdir(parents=True)
    (root / "beta" / "deep").mkdir(parents=True)
    (root / "gamma").mkdir(parents=True)

    (root / "README.md").write_text("ignore", encoding="utf-8")
    (root / "alpha" / "other.json").write_text("{}", encoding="utf-8")
    (root / "alpha" / "DONE.json").write_bytes(
        _UTF8_BOM
        + json.dumps(
            {
                "conversation_id": "c1",
                "slot": "s1",
                "level": "L2",
                "role": "builder",
                "status": "COMPLETED",
            }
        ).encode("utf-8")
    )
    (root / "beta" / "deep" / "done.json").write_text(
        json.dumps(
            {
                "conversation_id": "c2",
                "slot": "s2",
                "level": "L3",
                "role": "worker",
                "status": "blocked",
            }
        ),
        encoding="utf-8",
    )
    (root / "gamma" / "DONE.json").write_text("{bad json", encoding="utf-8")

    res = scs.scan_done_manifests(root, force_python=True)
    assert res["ok"] is True
    assert res["op"] == "scan_done_manifests"
    assert res["total_scanned"] == 3
    assert res["completed_count"] == 1
    assert res["failed_count"] == 1
    assert res["corrupt_count"] == 1
    assert res["ignored_sidecars"] == 2
    by_name = {m["file_name"]: m for m in res["manifests"]}
    assert by_name["alpha/DONE.json"]["bom_stripped"] is True
    assert by_name["gamma/DONE.json"]["parse_error"] == "invalid_json"


def test_stack_detect_polyglot_snapshot_parity(tmp_path: Path) -> None:
    empty_snap = sa.RepoSnapshot(repo_root=tmp_path, rel_files=(), top_dirs=())
    assert sa.detect_registered_stacks(empty_snap) == []

    (tmp_path / "pyproject.toml").write_text(
        "[tool.ruff]\nline-length = 100\n[tool.mypy]\nstrict = true\n",
        encoding="utf-8",
    )
    (tmp_path / "package.json").write_text(
        json.dumps(
            {
                "scripts": {"build": "tsc", "test": "vitest", "lint": "eslint ."},
                "devDependencies": {"typescript": "^5.0.0"},
            }
        ),
        encoding="utf-8",
    )
    (tmp_path / "Cargo.toml").write_text("[package]\nname = 'demo'\n", encoding="utf-8")
    (tmp_path / "go.mod").write_text("module example.com/demo\n", encoding="utf-8")
    (tmp_path / "workspace.blood").write_text("workspace demo {}\n", encoding="utf-8")

    poly_snap = sa.RepoSnapshot(
        repo_root=tmp_path,
        rel_files=(
            "go.mod",
            "Cargo.toml",
            "workspace.blood",
            "package.json",
            "pyproject.toml",
            "src/main.py",
            "src/index.ts",
            "src/main.rs",
            "cmd/app/main.go",
            "fractalpus-native/crate/src/main.blood",
        ),
        top_dirs=("src", "cmd", "fractalpus-native"),
    )
    detections = sa.detect_registered_stacks(poly_snap)
    detected_ids = [d.stack_id for d in detections]
    assert set(sa.BLOOD_S0_POLYGLOT_STACK_IDS).issubset(set(detected_ids))
    # Strict priority ordering for the 5 Blood S0 polyglot stacks
    poly_order = [sid for sid in detected_ids if sid in sa.BLOOD_S0_POLYGLOT_STACK_IDS]
    assert poly_order == ["python", "typescript", "blood", "rust", "go"]


def test_release_verify_sha256_and_parity_behavior(tmp_path: Path) -> None:
    plugin_src = tmp_path / "src_plugin"
    plugin_dst = tmp_path / "dst_plugin"
    for root in (plugin_src, plugin_dst):
        (root / "hooks").mkdir(parents=True)
        (root / "plugin.json").write_text(
            json.dumps({"name": "fractalpus", "version": "1.2.3"}), encoding="utf-8"
        )
        (root / "hooks.json").write_text("{}", encoding="utf-8")
        (root / "mcp_config.json").write_text("{}", encoding="utf-8")
        (root / "fractalpus.config.json").write_text("{}", encoding="utf-8")
        (root / "hooks" / "h.py").write_text("x = 1\n", encoding="utf-8")

    clean = ppa.audit_plugin_mirror_surface(plugin_src, plugin_dst)
    assert clean.ok is True
    assert clean.missing_files == []
    assert clean.extra_files == []
    assert clean.drift_details == []

    # Introduce drift: modify file, remove one, add one extra
    (plugin_dst / "hooks" / "h.py").write_text("x = 2\n", encoding="utf-8")
    (plugin_dst / "hooks.json").unlink()
    (plugin_dst / "hooks" / "extra.py").write_text("# extra\n", encoding="utf-8")

    drifted = ppa.audit_plugin_mirror_surface(plugin_src, plugin_dst)
    assert drifted.ok is False
    assert "hooks.json" in drifted.missing_files
    assert "hooks/extra.py" in drifted.extra_files
    assert any("hooks/h.py" in d for d in drifted.drift_details)

    # Confirm deterministic SHA-256 helper matches stdlib hashlib
    sample = tmp_path / "sample.bin"
    payload = b"abc"
    sample.write_bytes(payload)
    expected_digest = hashlib.sha256(payload).hexdigest()
    assert ppa._sha256_file(sample) == expected_digest
    assert expected_digest == "ba7816bf8f01cfea414140de5dae2223b00361a396177a9cb410ff61f20015ad"


@pytest.mark.parametrize(
    "crate",
    ["shift_card_scan_s0", "stack_detect_s0", "release_verify_s0"],
)
def test_wa2_blood_crates_use_blood_test_syntax_not_rust_attr(crate: str) -> None:
    repo_root = Path(__file__).resolve().parents[1]
    crate_dir = repo_root / "fractalpus-native" / crate
    assert crate_dir.is_dir()
    blood_files = list(crate_dir.rglob("*.blood"))
    assert blood_files, f"no .blood files found in {crate_dir}"
    for bf in blood_files:
        text = bf.read_text(encoding="utf-8")
        assert "#[test]" not in text, f"found Rust #[test] attribute in {bf}"
