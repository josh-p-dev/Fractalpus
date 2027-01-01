"""Tests for BC-3 #8137: multi-location native binary sync and short-podcast grounding calibration."""

from __future__ import annotations

import hashlib
import os
from pathlib import Path

from fractalpus.humanizer.anti_slop_prose_gate import (
    _extract_source_anchors,
    audit_source_grounding,
)
from fractalpus.humanizer.longform_podcast_portal import (
    _calibrate_min_anchor_recall,
    _count_grounding_anchors,
    _parse_source_sections,
    produce_longform_podcast,
)
from fractalpus.native_cutover.manifest import (
    SHA256SUMS_FILENAME,
    asset_name_for,
    discover_native_sync_locations,
    installed_binary_name,
    parse_sha256sums,
    refresh_native_sha256sums_atomic,
    resolve_host_platform,
    sha256_file,
    sync_native_binary_all_locations,
)


def _make_fake_binary(path: Path, payload: bytes) -> str:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_bytes(payload)
    return hashlib.sha256(payload).hexdigest().lower()


def _build_51_anchor_dossier() -> tuple[str, list[dict[str, str]], list[str]]:
    """Construct a realistic 4-section markdown dossier with >= 51 extracted grounding anchors."""
    sections_spec = [
        ("Pipeline Throughput", "latency", 100),
        ("Cache Efficiency", "savings", 200),
        ("Queue Stability", "budget", 300),
        ("Storage Recovery", "window", 400),
    ]
    md_parts: list[str] = []
    outline: list[dict[str, str]] = []
    all_anchors: list[str] = []
    for s_idx, (title, metric, base_ms) in enumerate(sections_spec, start=1):
        lines = [f"## {title}", ""]
        body_lines: list[str] = []
        for idx in range(1, 16):
            ms = base_ms + idx * 7
            ver = f"v{s_idx}.{idx}.0"
            line = f"- Release {ver} improved {metric} to {ms}ms in stage {idx}."
            lines.append(line)
            body_lines.append(line)
        body = "\n".join(body_lines)
        md_parts.append("\n".join(lines))
        outline.append({"title": title, "source_section": body})
        all_anchors.extend(_extract_source_anchors(body, title))
    dossier = "\n\n".join(md_parts) + "\n"
    assert len(all_anchors) >= 51, f"Expected >= 51 anchors, got {len(all_anchors)}"
    return dossier, outline, all_anchors


def test_discover_native_sync_locations_covers_four_host_slots(tmp_path: Path) -> None:
    home_dir = tmp_path / "home"
    prefix_dir = tmp_path / "py_prefix"
    plugin_root = tmp_path / "plugin"
    repo_root = tmp_path / "repo"

    locations = discover_native_sync_locations(
        home_dir=home_dir,
        python_prefix=prefix_dir,
        plugin_root=plugin_root,
        repo_root=repo_root,
    )
    prefix_bin = "Scripts" if os.name == "nt" else "bin"
    expected = {
        (home_dir / ".local" / "bin").resolve(),
        (prefix_dir / prefix_bin).resolve(),
        (plugin_root / ".ops" / "native").resolve(),
        (repo_root / ".ops" / "native").resolve(),
    }
    discovered = {p.resolve() for p in locations}
    assert expected.issubset(discovered)


def test_sync_native_binary_all_locations_matches_hashes_and_refreshes_sums(
    tmp_path: Path,
) -> None:
    plat = resolve_host_platform()
    installed_name = installed_binary_name("native", plat)
    asset_name = asset_name_for("native", plat)

    # PE magic prefix on Windows, ELF on Linux, Mach-O on macOS
    magic = b"MZ" if plat.startswith("windows-") else (b"\x7fELF" if plat.startswith("linux-") else b"\xcf\xfa\xed\xfe")
    src_bin = tmp_path / "dist" / installed_name
    expected_sha = _make_fake_binary(src_bin, magic + b"fractalpus-native-bc3-test-payload-v1")

    home_dir = tmp_path / "home"
    prefix_dir = tmp_path / "py_prefix"
    plugin_root = tmp_path / "plugin"
    repo_root = tmp_path / "repo"

    # Pre-seed an older stale binary and stale checksum entry in repo .ops/native
    repo_native = repo_root / ".ops" / "native"
    _make_fake_binary(repo_native / installed_name, magic + b"stale-previous-binary")
    (repo_native / SHA256SUMS_FILENAME).write_text(
        f"{'0' * 64}  {installed_name}\n",
        encoding="utf-8",
    )

    locations = [
        home_dir / ".local" / "bin",
        prefix_dir / ("Scripts" if os.name == "nt" else "bin"),
        plugin_root / ".ops" / "native",
        repo_native,
    ]
    receipt = sync_native_binary_all_locations(
        src_bin,
        locations=locations,
        version="5.99.0",
        commit_sha="abcdef1234567",
        verify=True,
        create_missing=True,
    )

    assert receipt["ok"] is True
    assert receipt["sha256_consistent"] is True
    assert receipt["synced_count"] == 4
    assert receipt["skipped_count"] == 0
    assert receipt["failed_count"] == 0
    assert receipt["source_sha256"] == expected_sha

    for loc in locations:
        written_bin = loc / installed_name
        assert written_bin.is_file()
        assert sha256_file(written_bin) == expected_sha

        sums_path = loc / SHA256SUMS_FILENAME
        assert sums_path.is_file()
        parsed = parse_sha256sums(sums_path)
        assert parsed[installed_name] == expected_sha
        assert parsed[asset_name] == expected_sha


def test_sync_native_binary_handles_absent_optional_and_invalid_locations(
    tmp_path: Path,
) -> None:
    plat = resolve_host_platform()
    installed_name = installed_binary_name("native", plat)
    magic = b"MZ" if plat.startswith("windows-") else (b"\x7fELF" if plat.startswith("linux-") else b"\xcf\xfa\xed\xfe")
    src_bin = tmp_path / "dist" / installed_name
    expected_sha = _make_fake_binary(src_bin, magic + b"optional-locations-test")

    good_dir = tmp_path / "good_slot"
    good_dir.mkdir(parents=True)
    missing_dir = tmp_path / "missing_slot"

    # Absent location skipped cleanly when create_missing=False
    skip_receipt = sync_native_binary_all_locations(
        src_bin,
        locations=[good_dir, missing_dir],
        create_missing=False,
    )
    assert skip_receipt["ok"] is True
    assert skip_receipt["synced_count"] == 1
    assert skip_receipt["skipped_count"] == 1
    assert not missing_dir.exists()
    assert sha256_file(good_dir / installed_name) == expected_sha

    # Regular file in place of a directory fails that slot without blocking good_dir
    blocker_file = tmp_path / "not_a_dir"
    blocker_file.write_text("file-blocker", encoding="utf-8")
    partial_receipt = sync_native_binary_all_locations(
        src_bin,
        locations=[good_dir, blocker_file],
        create_missing=True,
    )
    assert partial_receipt["ok"] is False
    assert partial_receipt["synced_count"] == 1
    assert partial_receipt["failed_count"] == 1
    assert str(blocker_file) in partial_receipt["locations_failed"]

    # Missing source binary fails cleanly
    absent_receipt = sync_native_binary_all_locations(
        tmp_path / "does_not_exist.bin",
        locations=[good_dir],
    )
    assert absent_receipt["ok"] is False
    assert absent_receipt["reason"] == "source_binary_absent"


def test_refresh_native_sha256sums_atomic_updates_only_prefixed_sums(tmp_path: Path) -> None:
    plat = resolve_host_platform()
    installed_name = installed_binary_name("native", plat)
    asset_name = asset_name_for("native", plat)
    bin_path = tmp_path / installed_name
    digest = _make_fake_binary(bin_path, b"MZatomic-sums-refresh")
    unrelated_digest = _make_fake_binary(tmp_path / "helper.bin", b"unrelated-helper")
    (tmp_path / SHA256SUMS_FILENAME).write_text(
        f"{unrelated_digest}  helper.bin\n",
        encoding="utf-8",
    )

    result = refresh_native_sha256sums_atomic(tmp_path, platform_name=plat)
    assert result["ok"] is True
    assert result["sha256"] == digest
    parsed = parse_sha256sums(tmp_path / SHA256SUMS_FILENAME)
    assert parsed[installed_name] == digest
    assert parsed[asset_name] == digest
    assert parsed["helper.bin"] == unrelated_digest


def test_calibrate_min_anchor_recall_scales_short_and_preserves_full_rigor() -> None:
    # 2-minute episode (296 words) vs 51-anchor dossier: scales below 0.50 to ~0.29
    short_2m, meta_2m = _calibrate_min_anchor_recall(
        min_minutes=1,
        max_minutes=2,
        target_total_words=296,
        wpm=148,
        anchor_count=51,
    )
    assert meta_2m["mode"] == "short_budget_scaled"
    assert 0.15 < short_2m < 0.40

    # 1-minute episode (148 words) vs 51-anchor dossier: hits non-zero floor (0.15)
    short_1m, meta_1m = _calibrate_min_anchor_recall(
        min_minutes=1,
        max_minutes=1,
        target_total_words=148,
        wpm=148,
        anchor_count=51,
    )
    assert meta_1m["mode"] == "short_budget_scaled"
    assert short_1m == 0.15

    # Small dossier (8 anchors) even in 2-minute episode keeps full 0.50 rigor
    small_dossier, meta_small = _calibrate_min_anchor_recall(
        min_minutes=1,
        max_minutes=2,
        target_total_words=296,
        wpm=148,
        anchor_count=8,
    )
    assert small_dossier == 0.50
    assert meta_small["mode"] == "full_rigor"

    # Full-length episode (45 minutes) keeps full 0.50 rigor even on large dossiers
    full_len, meta_full = _calibrate_min_anchor_recall(
        min_minutes=45,
        max_minutes=50,
        target_total_words=6660,
        wpm=148,
        anchor_count=51,
    )
    assert full_len == 0.50
    assert meta_full["mode"] == "full_rigor"


def test_short_episode_source_grounding_passes_proportionally_and_rejects_ungrounded() -> None:
    dossier, outline, _ = _build_51_anchor_dossier()
    anchor_count = _count_grounding_anchors(dossier, outline=outline)
    assert anchor_count >= 51
    calibrated, _ = _calibrate_min_anchor_recall(
        min_minutes=1,
        max_minutes=2,
        target_total_words=296,
        wpm=148,
        anchor_count=anchor_count,
    )
    assert calibrated < 0.40

    # Proportionally grounded short script hitting ~40% of anchors across sections passes calibrated gate
    script_sections: list[str] = []
    ungrounded_sections: list[str] = []
    for ch in outline:
        ch_anchors = _extract_source_anchors(ch["source_section"], ch["title"])
        subset_count = max(1, int(len(ch_anchors) * 0.42))
        mentions = ", ".join(ch_anchors[:subset_count])
        script_sections.append(
            f"## {ch['title']}\n\n"
            f"**Maya:** In this short briefing we highlight {mentions}.\n\n"
            "**Leo:** Those verified measurements keep latency predictable during load spikes."
        )
        ungrounded_sections.append(
            f"## {ch['title']}\n\n"
            "**Maya:** Teams discussed abstract ideas without citing real numbers.\n\n"
            "**Leo:** Everything stayed vague with zero concrete receipts."
        )
    grounded_script = "\n\n".join(script_sections) + "\n"
    grounded_res = audit_source_grounding(
        grounded_script,
        dossier,
        outline=outline,
        min_anchor_recall=calibrated,
    )
    assert grounded_res["ok"] is True
    assert grounded_res["source_anchor_recall"] >= calibrated

    # Same script fails the uncalibrated full-length 0.50 gate
    strict_res = audit_source_grounding(
        grounded_script,
        dossier,
        outline=outline,
        min_anchor_recall=0.50,
    )
    assert strict_res["ok"] is False

    # Ungrounded short script still FAILS CLOSED against calibrated gate
    ungrounded_script = "\n\n".join(ungrounded_sections) + "\n"
    ungrounded_res = audit_source_grounding(
        ungrounded_script,
        dossier,
        outline=outline,
        min_anchor_recall=calibrated,
    )
    assert ungrounded_res["ok"] is False
    assert ungrounded_res["source_anchor_recall"] < calibrated


def test_produce_longform_podcast_short_episode_emits_calibrated_grounding(
    tmp_path: Path,
) -> None:
    dossier, _, _ = _build_51_anchor_dossier()
    assert len(_parse_source_sections(dossier)) == 4
    receipt = produce_longform_podcast(
        topic="Short BC-3 Dossier Test",
        out_dir=tmp_path / "ep_short",
        source_text=dossier,
        repo_root=tmp_path,
        min_minutes=1,
        max_minutes=2,
        wpm=148,
        render=False,
        deterministic=True,
    )
    gate = receipt["source_grounding_gate"]
    assert "recall_calibration" in gate
    assert gate["recall_calibration"]["mode"] == "short_budget_scaled"
    assert gate["min_anchor_recall"] < 0.50
    assert gate["min_anchor_recall"] >= 0.15
