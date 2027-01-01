"""Behavioral & adversarial tests for O(1) mtime-keyed capability index cache (DK-3 #8571)."""

from __future__ import annotations

import hashlib
import json
import os
import time
from pathlib import Path
from typing import Any

from fractalpus import capability_discovery as cd
from fractalpus.octopus_ledger import (
    CACHE_SCHEMA_VERSION,
    CapabilityIndexCache,
    FileFingerprint,
    HeadTextCache,
    LedgerSummaryCache,
    MtimeJsonCache,
    compute_file_fingerprint,
    load_or_build_capability_index,
    manifest_matches_disk,
    snapshot_manifest,
    stat_matches_fingerprint,
)


def _write_json(path: Path, data: Any) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")


def _make_repo(tmp_path: Path) -> Path:
    repo = tmp_path / "repo"
    (repo / ".git").mkdir(parents=True, exist_ok=True)
    (repo / ".ops").mkdir(parents=True, exist_ok=True)
    (repo / "AGENTS.md").write_text("# Agents\n", encoding="utf-8")
    _write_json(
        repo / ".ops" / "fractalpus.json",
        {"capabilities": {"fast_search": True}},
    )
    ss_dir = repo / ".ops" / "smartscripts" / "alpha-pack"
    ss_dir.mkdir(parents=True, exist_ok=True)
    _write_json(
        ss_dir / "active.json",
        {"enabled": True, "version": 1, "description": "alpha pack workflow"},
    )
    skill_dir = repo / ".agents" / "skills" / "alpha-skill"
    skill_dir.mkdir(parents=True, exist_ok=True)
    (skill_dir / "SKILL.md").write_text(
        "---\nname: alpha-skill\ndescription: Alpha skill helper\n---\n",
        encoding="utf-8",
    )
    return repo


def _bump_mtime(path: Path, delta_ns: int = 2_000_000_000) -> None:
    st = path.stat()
    os.utime(path, ns=(st.st_atime_ns, st.st_mtime_ns + delta_ns))


def test_file_fingerprint_detects_same_size_same_mtime_content_change(tmp_path: Path) -> None:
    target = tmp_path / "probe.txt"
    payload_a = b"alpha-0001"
    payload_b = b"alpha-0002"
    assert len(payload_a) == len(payload_b)

    target.write_bytes(payload_a)
    st_a = target.stat()
    fp = compute_file_fingerprint(target, sha384_prefix_len=16, read_bytes_for_hash=True)
    assert isinstance(fp, FileFingerprint)
    assert fp.mtime_ns == st_a.st_mtime_ns
    assert fp.size == len(payload_a)
    assert fp.sha384_prefix == hashlib.sha384(payload_a).hexdigest()[:16]
    assert stat_matches_fingerprint(target, fp, verify_hash=False) is True
    assert stat_matches_fingerprint(target, fp, verify_hash=True) is True

    # Overwrite with identical byte length and restore identical mtime_ns.
    target.write_bytes(payload_b)
    os.utime(target, ns=(st_a.st_atime_ns, st_a.st_mtime_ns))

    # Stat-only check passes (same mtime_ns & size), hash-verified check catches tampering.
    assert stat_matches_fingerprint(target, fp, verify_hash=False) is True
    assert stat_matches_fingerprint(target, fp, verify_hash=True) is False


def test_action_index_warm_hit_is_sub_10ms_and_skips_content_reread(
    tmp_path: Path,
) -> None:
    repo = _make_repo(tmp_path)
    cd._CAPABILITY_INDEX_CACHE.clear()
    cd._JSON_CACHE.clear()
    cd._HEAD_TEXT_CACHE.clear()

    # Cold build (generous budget so one-time cold imports never truncate skill scan)
    cold = cd.build_action_time_capability_index(
        repo, task_context="alpha workflow", budget_ms=500.0
    )
    assert any(s["skill_id"] == "alpha-pack" for s in cold["smartscripts"])
    assert any(r["capability_id"] == "alpha-skill" for r in cold["ranked_capabilities"])
    cold_stats = cd._CAPABILITY_INDEX_CACHE.stats()
    assert cold_stats["misses"] == 1
    assert cold_stats["hits"] == 0
    assert cold_stats["entries"] >= 1
    json_misses_after_cold = cd._JSON_CACHE.misses
    head_misses_after_cold = cd._HEAD_TEXT_CACHE.misses

    # Warm hit uses the cached index directly with zero content rereads/rebuilds.
    t0 = time.perf_counter()
    warm = cd.build_action_time_capability_index(repo, task_context="alpha workflow")
    warm_ms = (time.perf_counter() - t0) * 1000.0

    warm_stats = cd._CAPABILITY_INDEX_CACHE.stats()
    assert warm_stats["hits"] == 1
    assert warm_stats["misses"] == cold_stats["misses"]
    assert cd._JSON_CACHE.misses == json_misses_after_cold
    assert cd._HEAD_TEXT_CACHE.misses == head_misses_after_cold
    assert warm_ms < 10.0, f"expected <10ms warm hit, got {warm_ms:.2f}ms"
    assert warm["smartscripts"] == cold["smartscripts"]
    assert warm["capabilities"] == cold["capabilities"]
    assert warm["ranked_capabilities"] == cold["ranked_capabilities"]
    assert warm["hints"] == cold["hints"]


def test_modifying_skill_or_smartscript_invalidates_and_refreshes(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    cd._CAPABILITY_INDEX_CACHE.clear()
    cd._JSON_CACHE.clear()
    cd._HEAD_TEXT_CACHE.clear()

    first = cd.build_action_time_capability_index(repo, task_context="alpha quantum")
    assert not any(
        r["capability_id"] == "alpha-skill" and "quantum" in " ".join(r["match_reasons"])
        for r in first["ranked_capabilities"]
    )

    # Modify SKILL.md to include "quantum"
    skill_md = repo / ".agents" / "skills" / "alpha-skill" / "SKILL.md"
    skill_md.write_text(
        "---\nname: alpha-skill\ndescription: Alpha quantum solver helper\n---\n",
        encoding="utf-8",
    )
    _bump_mtime(skill_md)

    second = cd.build_action_time_capability_index(repo, task_context="alpha quantum")
    assert any(
        r["capability_id"] == "alpha-skill" and "quantum" in " ".join(r["match_reasons"])
        for r in second["ranked_capabilities"]
    )

    # Modify SmartScript active.json to disable alpha-pack
    active_json = repo / ".ops" / "smartscripts" / "alpha-pack" / "active.json"
    _write_json(
        active_json,
        {"enabled": False, "version": 2, "description": "alpha pack disabled now"},
    )
    _bump_mtime(active_json)

    third = cd.build_action_time_capability_index(repo, task_context="alpha quantum")
    alpha = next(s for s in third["smartscripts"] if s["skill_id"] == "alpha-pack")
    assert alpha["enabled"] is False
    assert alpha["active_version"] == 2


def test_adding_and_deleting_file_invalidates_surface_and_action_cache(tmp_path: Path) -> None:
    repo = _make_repo(tmp_path)
    plugin_root = tmp_path / "plugin"
    (plugin_root / "skills" / "core-skill").mkdir(parents=True, exist_ok=True)
    (plugin_root / "skills" / "core-skill" / "SKILL.md").write_text(
        "---\nname: core-skill\ndescription: Core plugin skill\n---\n",
        encoding="utf-8",
    )
    (plugin_root / "fractalpus" / "commands").mkdir(parents=True, exist_ok=True)
    (plugin_root / "fractalpus" / "commands" / "status_cmd.py").write_text(
        '"""Status command."""\n',
        encoding="utf-8",
    )
    cd._SURFACE_CATALOG_CACHE.clear()
    cd._CAPABILITY_INDEX_CACHE.clear()

    cat1 = cd.build_surface_catalog(repo, plugin_root=plugin_root)
    assert [s["name"] for s in cat1["skills"]] == ["core-skill"]
    assert cat1["cli_commands"] == ["status"]

    # Add a new CLI command and a new SmartScript
    extra_cmd = plugin_root / "fractalpus" / "commands" / "turbo_cmd.py"
    extra_cmd.write_text('"""Turbo command."""\n', encoding="utf-8")
    extra_ss = repo / ".ops" / "smartscripts" / "beta-pack.json"
    _write_json(extra_ss, {"slug": "beta-pack", "status": "enabled", "description": "beta tool"})

    cat2 = cd.build_surface_catalog(repo, plugin_root=plugin_root)
    assert cat2["cli_commands"] == ["status", "turbo"]
    assert "beta-pack" in cat2["smartscripts"]

    idx_with_beta = cd.build_action_time_capability_index(repo)
    assert any(s["skill_id"] == "beta-pack" for s in idx_with_beta["smartscripts"])

    # Delete both newly added files
    extra_cmd.unlink()
    extra_ss.unlink()

    cat3 = cd.build_surface_catalog(repo, plugin_root=plugin_root)
    assert cat3["cli_commands"] == ["status"]
    assert "beta-pack" not in cat3["smartscripts"]

    idx_after_delete = cd.build_action_time_capability_index(repo)
    assert not any(s["skill_id"] == "beta-pack" for s in idx_after_delete["smartscripts"])


def test_atomic_disk_cache_roundtrip_and_corrupt_recovery(tmp_path: Path) -> None:
    tracked = tmp_path / "source.json"
    _write_json(tracked, {"k": "v1"})
    disk_path = tmp_path / "cache" / "capability_index_cache.json"

    cache1 = CapabilityIndexCache(disk_cache_path=disk_path)
    builds = {"n": 0}

    def _manifest() -> dict[str, FileFingerprint]:
        return snapshot_manifest((tracked,), read_bytes_for_hash=True)

    def _build() -> dict[str, Any]:
        builds["n"] += 1
        return {"value": "built-1", "count": builds["n"]}

    out1 = cache1.get_or_build("k1", manifest_fn=_manifest, build_fn=_build, persist=True)
    assert out1 == {"value": "built-1", "count": 1}
    assert disk_path.is_file()
    persisted = json.loads(disk_path.read_text(encoding="utf-8"))
    assert persisted["schema_version"] == CACHE_SCHEMA_VERSION
    assert manifest_matches_disk(cache1._entries["k1"].manifest, verify_hash=True)

    # Fresh instance loads from disk and hits warm cache without calling build_fn
    cache2 = CapabilityIndexCache(disk_cache_path=disk_path)
    out2 = load_or_build_capability_index(
        "k1",
        manifest_fn=_manifest,
        build_fn=_build,
        cache=cache2,
        verify_hash=True,
    )
    assert out2 == {"value": "built-1", "count": 1}
    assert builds["n"] == 1
    assert cache2.stats()["hits"] == 1

    # Corrupt disk JSON degrades gracefully and rebuilds cleanly
    disk_path.write_text("{not valid json!!!", encoding="utf-8")
    cache3 = CapabilityIndexCache(disk_cache_path=disk_path)
    out3 = cache3.get_or_build("k1", manifest_fn=_manifest, build_fn=_build, persist=True)
    assert out3 == {"value": "built-1", "count": 2}
    assert builds["n"] == 2

    # Wrong schema version degrades gracefully and rebuilds cleanly
    disk_path.write_text(
        json.dumps({"schema_version": "0.0-old", "entries": {}}),
        encoding="utf-8",
    )
    cache4 = CapabilityIndexCache(disk_cache_path=disk_path)
    out4 = cache4.get_or_build("k1", manifest_fn=_manifest, build_fn=_build, persist=True)
    assert out4 == {"value": "built-1", "count": 3}


def test_strangler_fig_caches_cold_warm_invalidation_and_lru(tmp_path: Path) -> None:
    # 1. MtimeJsonCache
    jcache = MtimeJsonCache(max_entries=2)
    j1 = tmp_path / "a.json"
    j2 = tmp_path / "b.json"
    j3 = tmp_path / "c.json"
    _write_json(j1, {"n": 1})
    _write_json(j2, {"n": 2})
    _write_json(j3, {"n": 3})

    assert jcache.get(j1) == {"n": 1}
    assert jcache.misses == 1 and jcache.hits == 0
    assert jcache.get(j1) == {"n": 1}
    assert jcache.misses == 1 and jcache.hits == 1

    # Mutate j1 -> invalidates on mtime/size change
    _write_json(j1, {"n": 100})
    _bump_mtime(j1)
    assert jcache.get(j1) == {"n": 100}
    assert jcache.misses == 2

    # LRU eviction keeps max_entries=2
    jcache.get(j2)
    jcache.get(j3)
    assert len(jcache) == 2
    assert str(j1) not in jcache

    # 2. HeadTextCache
    hcache = HeadTextCache(max_entries=4)
    tf = tmp_path / "head.txt"
    tf.write_text("hello world 1234567890", encoding="utf-8")
    assert hcache.get(tf, max_bytes=5) == "hello"
    assert hcache.misses == 1 and hcache.hits == 0
    assert hcache.get(tf, max_bytes=5) == "hello"
    assert hcache.hits == 1
    assert hcache.get(tf, max_bytes=11) == "hello world"
    assert hcache.misses == 2

    tf.write_text("GOODBYE world", encoding="utf-8")
    _bump_mtime(tf)
    assert hcache.get(tf, max_bytes=7) == "GOODBYE"

    # 3. LedgerSummaryCache
    lcache = LedgerSummaryCache(max_entries=4)
    ledger = tmp_path / "ledger.jsonl"
    ledger.write_text(
        json.dumps({"state": "available"}) + "\n" + json.dumps({"state": "invoked"}) + "\n",
        encoding="utf-8",
    )
    parse_calls = {"n": 0}
    states = ("available", "invoked")

    def _parse(p: Path, _tail: int) -> dict[str, int]:
        parse_calls["n"] += 1
        counts = {s: 0 for s in states}
        for line in p.read_text(encoding="utf-8").splitlines():
            if line.strip():
                st = json.loads(line).get("state")
                if st in counts:
                    counts[st] += 1
        return counts

    s1 = lcache.get(ledger, parse_fn=_parse, states=states)
    s2 = lcache.get(ledger, parse_fn=_parse, states=states)
    assert s1 == {"available": 1, "invoked": 1}
    assert s2 == s1
    assert parse_calls["n"] == 1

    # Explicit invalidation forces re-parse
    lcache.invalidate(ledger)
    s3 = lcache.get(ledger, parse_fn=_parse, states=states)
    assert s3 == s1
    assert parse_calls["n"] == 2
