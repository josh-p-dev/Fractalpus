"""Adversarial falsification tests for shadow eviction parity verifier (IB-3 #9444)."""
from __future__ import annotations

from pathlib import Path

from fractalpus.upgrade_cells.shadow_eviction_parity_verifier import (
    compute_file_sha384,
    compute_tree_sha384,
    detect_duplicate_shims,
    verify_parity_receipt,
    verify_shadow_eviction_parity,
)


def _create_live_plugin(plugins_dir: Path, payload: str = "live-v1") -> Path:
    live = plugins_dir / "fractalpus"
    live.mkdir(parents=True, exist_ok=True)
    (live / "plugin.json").write_text(
        f'{{"name":"fractalpus","payload":"{payload}"}}\n',
        encoding="utf-8",
    )
    return live


def test_clean_eviction_preserves_canonical_and_verifies_receipt(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    live = _create_live_plugin(plugins_dir, "canonical")
    shadow = plugins_dir / ".fractalpus.staging"
    shadow.mkdir(parents=True)
    (shadow / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")

    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    canon_bin = bin_dir / "fractalpus"
    canon_bin.write_bytes(b"#!/usr/bin/env python3\nprint('ok')\n")

    expected_tree = compute_tree_sha384(live)
    expected_bin = compute_file_sha384(canon_bin)

    receipt = verify_shadow_eviction_parity(
        plugins_dir,
        canonical_binary=canon_bin,
        search_dirs=[bin_dir],
        dry_run=False,
    )

    assert receipt["ok"] is True
    assert receipt["converged"] is True
    assert receipt["violations"] == []
    assert receipt["evicted_count"] == 1
    assert not shadow.exists()
    assert receipt["canonical_plugin_sha384_before"] == expected_tree
    assert receipt["canonical_plugin_sha384_after"] == expected_tree
    assert receipt["canonical_binary_sha384_before"] == expected_bin
    assert receipt["canonical_binary_sha384_after"] == expected_bin
    assert verify_parity_receipt(receipt)["ok"] is True


def test_fail_closed_on_missing_canonical_plugin_or_binary(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    plugins_dir.mkdir()
    missing_bin = tmp_path / "bin" / "fractalpus"

    receipt = verify_shadow_eviction_parity(
        plugins_dir,
        canonical_binary=missing_bin,
        dry_run=False,
    )

    assert receipt["ok"] is False
    assert "canonical_plugin_missing_before" in receipt["violations"]
    assert "canonical_binary_missing_before" in receipt["violations"]
    assert verify_parity_receipt(receipt)["ok"] is True


def test_fail_closed_on_residual_shadow_and_deferred_eviction(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _create_live_plugin(plugins_dir)
    shadow = plugins_dir / ".fractalpus.locked"
    shadow.mkdir(parents=True)
    (shadow / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")

    def _always_locked(src: Path, dest: Path) -> None:
        raise PermissionError(13, "locked")

    receipt = verify_shadow_eviction_parity(
        plugins_dir,
        dry_run=False,
        max_attempts=1,
        retry_delay_s=0.0,
        move_fn=_always_locked,
    )

    assert receipt["ok"] is False
    assert receipt["converged"] is False
    assert "eviction_deferred" in receipt["violations"]
    assert "shadow_eviction_not_converged" in receipt["violations"]
    assert ".fractalpus.locked" in receipt["remaining_shadows"]
    assert shadow.exists()


def test_fail_closed_on_canonical_mutation_during_eviction(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    live = _create_live_plugin(plugins_dir, "original")
    shadow = plugins_dir / ".fractalpus.old"
    shadow.mkdir(parents=True)
    (shadow / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")

    def _mutating_move(src: Path, dest: Path) -> None:
        (live / "plugin.json").write_text('{"name":"fractalpus","tampered":true}\n', encoding="utf-8")
        src.rename(dest)

    receipt = verify_shadow_eviction_parity(
        plugins_dir,
        dry_run=False,
        move_fn=_mutating_move,
    )

    assert receipt["ok"] is False
    assert "canonical_plugin_sha384_mutated" in receipt["violations"]
    assert receipt["canonical_plugin_sha384_before"] != receipt["canonical_plugin_sha384_after"]


def test_fail_closed_on_duplicate_shims_across_path_dirs(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _create_live_plugin(plugins_dir)
    dir_a = tmp_path / "bin_a"
    dir_b = tmp_path / "bin_b"
    dir_a.mkdir()
    dir_b.mkdir()
    (dir_a / "fractalpus").write_text("#!/bin/sh\necho a\n", encoding="utf-8")
    (dir_b / "fractalpus").write_text("#!/bin/sh\necho b\n", encoding="utf-8")

    dups = detect_duplicate_shims([dir_a, dir_b])
    assert dups["ok"] is False
    assert len(dups["duplicates"]["fractalpus"]) == 2

    receipt = verify_shadow_eviction_parity(
        plugins_dir,
        search_dirs=[dir_a, dir_b],
        dry_run=False,
    )
    assert receipt["ok"] is False
    assert "duplicate_shims_detected" in receipt["violations"]


def test_dry_run_does_not_mutate_and_tampered_receipt_fails(tmp_path: Path) -> None:
    plugins_dir = tmp_path / "plugins"
    _create_live_plugin(plugins_dir)
    shadow = plugins_dir / ".fractalpus.dry"
    shadow.mkdir(parents=True)
    (shadow / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")

    receipt = verify_shadow_eviction_parity(plugins_dir, dry_run=True)

    assert receipt["ok"] is True
    assert receipt["dry_run"] is True
    assert receipt["planned_count"] == 1
    assert shadow.exists()
    assert verify_parity_receipt(receipt)["ok"] is True

    tampered = dict(receipt)
    tampered["evicted_count"] = 999
    check = verify_parity_receipt(tampered)
    assert check["ok"] is False
    assert "receipt_sha384_mismatch" in check["violations"]


def test_live_shadow_eviction_wrapper_returns_verified_sha384_receipt(tmp_path: Path) -> None:
    from fractalpus.upgrade_cells import shadow_eviction

    plugins_dir = tmp_path / "plugins"
    live = _create_live_plugin(plugins_dir, "live-wrapper")
    shadow = plugins_dir / ".fractalpus.stale"
    shadow.mkdir(parents=True)
    (shadow / "plugin.json").write_text('{"name":"fractalpus"}\n', encoding="utf-8")

    expected_tree = compute_tree_sha384(live)
    receipt = shadow_eviction.verify_shadow_eviction_parity(
        plugins_dir,
        dry_run=False,
    )

    assert receipt["ok"] is True
    assert receipt["converged"] is True
    assert receipt["evicted_count"] == 1
    assert receipt["canonical_plugin_sha384_before"] == expected_tree
    assert receipt["canonical_plugin_sha384_after"] == expected_tree
    assert len(receipt["receipt_sha384"]) == 96
    assert verify_parity_receipt(receipt)["ok"] is True
    assert not shadow.exists()
