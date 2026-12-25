"""Unit tests for `org_bus.py status` filtering flags (--active-only, --only-active, --summary, --format table)."""
from __future__ import annotations

import json
import pathlib
import subprocess
import sys

REPO_ROOT = pathlib.Path(__file__).resolve().parents[1]
ORG_BUS = REPO_ROOT / "scripts" / "org_bus.py"


def _write_manifest(tmp_path: pathlib.Path) -> pathlib.Path:
    manifest = {
        "conversations": [
            {
                "slot": "active_l1",
                "conversation_id": "11111111-1111-1111-1111-111111111111",
                "level": "L1",
                "role": "builder",
                "model": "gemini-helium-low",
                "steps": 12,
                "status": "IDLE",
                "retired": False,
            },
            {
                "slot": "retired_l2",
                "conversation_id": "22222222-2222-2222-2222-222222222222",
                "level": "L2",
                "role": "builder",
                "model": "gemini-helium-low",
                "steps": 45,
                "status": "DONE",
                "retired": True,
            },
        ]
    }
    p = tmp_path / "manifest.json"
    p.write_text(json.dumps(manifest), encoding="utf-8")
    return p


def _write_custom_manifest(
    tmp_path: pathlib.Path,
    name: str,
    conversations: list[dict],
    *,
    parent_conversation_id: str | None = None,
) -> pathlib.Path:
    manifest: dict = {"conversations": conversations}
    if parent_conversation_id is not None:
        manifest["parent_conversation_id"] = parent_conversation_id
    p = tmp_path / name
    p.write_text(json.dumps(manifest), encoding="utf-8")
    return p


def _empty_shifts_dir(tmp_path: pathlib.Path) -> str:
    d = tmp_path / "empty_shifts"
    d.mkdir(parents=True, exist_ok=True)
    return str(d)


def _run_status(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, str(ORG_BUS), "status", *args],
        capture_output=True,
        text=True,
        check=False,
    )


def test_default_status_backwards_compatible(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest))
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    assert isinstance(rows, list)
    assert [r["slot"] for r in rows] == ["active_l1"]


def test_include_retired_shows_all(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest), "--include-retired")
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    assert [r["slot"] for r in rows] == ["active_l1", "retired_l2"]


def test_active_only_filters_retired(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest), "--active-only")
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    assert [r["slot"] for r in rows] == ["active_l1"]
    assert all(not r.get("retired") for r in rows)


def test_active_only_overrides_include_retired(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest), "--include-retired", "--active-only")
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    assert [r["slot"] for r in rows] == ["active_l1"]


def test_summary_compact_json(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest), "--summary")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["total"] == 1
    assert data["active"] == 1
    assert data["retired"] == 0
    assert "by_level" in data
    assert "elapsed_ms" in data


def test_active_only_summary_combined(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest), "--active-only", "--summary")
    assert proc.returncode == 0, proc.stderr
    data = json.loads(proc.stdout)
    assert data["total"] == 1
    assert data["active"] == 1
    assert data["retired"] == 0


def test_format_table_compact(tmp_path: pathlib.Path) -> None:
    manifest = _write_manifest(tmp_path)
    proc = _run_status("--manifest", str(manifest), "--active-only", "--format", "table")
    assert proc.returncode == 0, proc.stderr
    assert "active_l1" in proc.stdout
    assert "retired_l2" not in proc.stdout
    assert "slot" in proc.stdout
    assert "level" in proc.stdout
    assert "state" in proc.stdout


def test_single_manifest_preserves_parent_fallback(tmp_path: pathlib.Path) -> None:
    m1 = _write_custom_manifest(
        tmp_path,
        "m_single.json",
        [
            {
                "slot": "l2_child",
                "conversation_id": "aaaa1111-1111-1111-1111-111111111111",
                "level": "L2",
                "role": "builder",
                "status": "RUNNING",
                "retired": False,
            }
        ],
        parent_conversation_id="parent-single",
    )
    proc = _run_status("--manifest", str(m1), "--shifts-dir", _empty_shifts_dir(tmp_path))
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    assert len(rows) == 1
    assert rows[0]["slot"] == "l2_child"
    assert rows[0]["parent_cid"] == "parent-single"


def test_repeatable_manifest_preserves_per_manifest_parent_fallback(tmp_path: pathlib.Path) -> None:
    m1 = _write_custom_manifest(
        tmp_path,
        "m1.json",
        [
            {
                "slot": "lane_a",
                "conversation_id": "aaaa0001-0000-0000-0000-000000000001",
                "level": "L2",
                "role": "builder",
                "status": "RUNNING",
                "retired": False,
            },
            {
                "slot": "lane_a_override",
                "conversation_id": "aaaa0002-0000-0000-0000-000000000002",
                "level": "L3",
                "role": "verifier",
                "parent_conversation_id": "explicit-parent-override",
                "status": "IDLE",
                "retired": False,
            },
        ],
        parent_conversation_id="parent-m1",
    )
    m2 = _write_custom_manifest(
        tmp_path,
        "m2.json",
        [
            {
                "slot": "lane_b",
                "conversation_id": "bbbb0001-0000-0000-0000-000000000001",
                "level": "L2",
                "role": "builder",
                "status": "DONE",
                "retired": False,
            }
        ],
        parent_conversation_id="parent-m2",
    )
    proc = _run_status(
        "--manifest",
        str(m1),
        "--manifest",
        str(m2),
        "--shifts-dir",
        _empty_shifts_dir(tmp_path),
    )
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    by_slot = {r["slot"]: r for r in rows}
    assert list(by_slot.keys()) == ["lane_a", "lane_a_override", "lane_b"]
    assert by_slot["lane_a"]["parent_cid"] == "parent-m1"
    assert by_slot["lane_a_override"]["parent_cid"] == "explicit-parent-override"
    assert by_slot["lane_b"]["parent_cid"] == "parent-m2"


def test_mixed_manifest_and_registry_json(tmp_path: pathlib.Path) -> None:
    m1 = _write_custom_manifest(
        tmp_path,
        "m_mix1.json",
        [
            {
                "slot": "from_manifest",
                "conversation_id": "cccc0001-0000-0000-0000-000000000001",
                "level": "L1",
                "role": "coordinator",
                "status": "RUNNING",
                "retired": False,
            }
        ],
        parent_conversation_id="parent-mix1",
    )
    m2 = _write_custom_manifest(
        tmp_path,
        "m_mix2.json",
        [
            {
                "slot": "from_registry",
                "conversation_id": "cccc0002-0000-0000-0000-000000000002",
                "level": "L2",
                "role": "builder",
                "status": "IDLE",
                "retired": False,
            }
        ],
        parent_conversation_id="parent-mix2",
    )
    proc = _run_status(
        "--manifest",
        str(m1),
        "--registry-json",
        str(m2),
        "--shifts-dir",
        _empty_shifts_dir(tmp_path),
    )
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    by_slot = {r["slot"]: r for r in rows}
    assert set(by_slot.keys()) == {"from_manifest", "from_registry"}
    assert by_slot["from_manifest"]["parent_cid"] == "parent-mix1"
    assert by_slot["from_registry"]["parent_cid"] == "parent-mix2"


def test_repeatable_manifest_deduplicates_by_cid_and_empty_cid_slot(tmp_path: pathlib.Path) -> None:
    shared_cid = "dddd0001-0000-0000-0000-000000000001"
    m1 = _write_custom_manifest(
        tmp_path,
        "dup1.json",
        [
            {
                "slot": "shared_cid_first",
                "conversation_id": shared_cid,
                "level": "L2",
                "role": "builder",
                "status": "RUNNING",
                "retired": False,
            },
            {
                "slot": "unlaunched_slot",
                "conversation_id": "",
                "level": "L3",
                "role": "builder",
                "retired": False,
            },
            {
                "slot": "unique_m1",
                "conversation_id": "dddd0002-0000-0000-0000-000000000002",
                "level": "L2",
                "role": "verifier",
                "status": "IDLE",
                "retired": False,
            },
        ],
        parent_conversation_id="parent-dup1",
    )
    m2 = _write_custom_manifest(
        tmp_path,
        "dup2.json",
        [
            {
                "slot": "shared_cid_duplicate",
                "conversation_id": shared_cid,
                "level": "L2",
                "role": "builder",
                "status": "DONE",
                "retired": False,
            },
            {
                "slot": "unlaunched_slot",
                "conversation_id": "",
                "level": "L3",
                "role": "verifier",
                "retired": False,
            },
            {
                "slot": "unique_m2",
                "conversation_id": "dddd0003-0000-0000-0000-000000000003",
                "level": "L2",
                "role": "builder",
                "status": "RUNNING",
                "retired": False,
            },
        ],
        parent_conversation_id="parent-dup2",
    )
    proc = _run_status(
        "--manifest",
        str(m1),
        "--manifest",
        str(m2),
        "--shifts-dir",
        _empty_shifts_dir(tmp_path),
    )
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    cids = [r["conversation_id"] for r in rows]
    slots = [r["slot"] for r in rows]
    assert cids.count(shared_cid) == 1
    assert slots.count("unlaunched_slot") == 1
    assert len(rows) == 4
    assert set(slots) == {"shared_cid_first", "unlaunched_slot", "unique_m1", "unique_m2"}


def test_repeatable_manifest_tree_json_and_ascii(tmp_path: pathlib.Path) -> None:
    m1 = _write_custom_manifest(
        tmp_path,
        "tree1.json",
        [
            {
                "slot": "root_a",
                "conversation_id": "eeee0001-0000-0000-0000-000000000001",
                "level": "L1",
                "role": "coordinator",
                "status": "RUNNING",
                "retired": False,
            },
            {
                "slot": "child_a",
                "conversation_id": "eeee0002-0000-0000-0000-000000000002",
                "level": "L2",
                "role": "builder",
                "status": "RUNNING",
                "retired": False,
            },
        ],
        parent_conversation_id="eeee0001-0000-0000-0000-000000000001",
    )
    m2 = _write_custom_manifest(
        tmp_path,
        "tree2.json",
        [
            {
                "slot": "root_b",
                "conversation_id": "ffff0001-0000-0000-0000-000000000001",
                "level": "L1",
                "role": "coordinator",
                "status": "IDLE",
                "retired": False,
            },
            {
                "slot": "child_b",
                "conversation_id": "ffff0002-0000-0000-0000-000000000002",
                "level": "L2",
                "role": "verifier",
                "status": "DONE",
                "retired": False,
            },
        ],
        parent_conversation_id="ffff0001-0000-0000-0000-000000000001",
    )
    shifts_dir = _empty_shifts_dir(tmp_path)

    proc_json = _run_status(
        "--manifest",
        str(m1),
        "--manifest",
        str(m2),
        "--tree",
        "--json",
        "--shifts-dir",
        shifts_dir,
    )
    assert proc_json.returncode == 0, proc_json.stderr
    tree = json.loads(proc_json.stdout)
    assert tree["total_nodes"] == 4
    assert tree["max_depth"] == 1
    roots_by_slot = {r["slot"]: r for r in tree["roots"]}
    assert set(roots_by_slot.keys()) == {"root_a", "root_b"}
    assert [c["slot"] for c in roots_by_slot["root_a"]["children"]] == ["child_a"]
    assert [c["slot"] for c in roots_by_slot["root_b"]["children"]] == ["child_b"]

    proc_ascii = _run_status(
        "--manifest",
        str(m1),
        "--manifest",
        str(m2),
        "--tree",
        "--shifts-dir",
        shifts_dir,
    )
    assert proc_ascii.returncode == 0, proc_ascii.stderr
    assert "root_a | L1/coordinator" in proc_ascii.stdout
    assert "`-- child_a | L2/builder" in proc_ascii.stdout
    assert "root_b | L1/coordinator" in proc_ascii.stdout
    assert "`-- child_b | L2/verifier" in proc_ascii.stdout


def test_repeatable_manifest_summary_table_and_active_retired_filters(tmp_path: pathlib.Path) -> None:
    m1 = _write_custom_manifest(
        tmp_path,
        "flt1.json",
        [
            {
                "slot": "m1_active",
                "conversation_id": "1111aaaa-0000-0000-0000-000000000001",
                "level": "L1",
                "role": "coordinator",
                "status": "RUNNING",
                "retired": False,
            },
            {
                "slot": "m1_retired",
                "conversation_id": "1111aaaa-0000-0000-0000-000000000002",
                "level": "L2",
                "role": "builder",
                "status": "DONE",
                "retired": True,
            },
        ],
    )
    m2 = _write_custom_manifest(
        tmp_path,
        "flt2.json",
        [
            {
                "slot": "m2_done",
                "conversation_id": "2222bbbb-0000-0000-0000-000000000001",
                "level": "L2",
                "role": "verifier",
                "status": "DONE",
                "retired": False,
            },
            {
                "slot": "m2_retired",
                "conversation_id": "2222bbbb-0000-0000-0000-000000000002",
                "level": "L3",
                "role": "builder",
                "status": "DONE",
                "retired": True,
            },
        ],
    )
    shifts_dir = _empty_shifts_dir(tmp_path)

    # --summary (default excludes retired)
    proc_sum = _run_status(
        "--manifest",
        str(m1),
        "--manifest",
        str(m2),
        "--summary",
        "--shifts-dir",
        shifts_dir,
    )
    assert proc_sum.returncode == 0, proc_sum.stderr
    summary = json.loads(proc_sum.stdout)
    assert summary["total"] == 2
    assert summary["active"] == 1
    assert summary["done"] == 1
    assert summary["retired"] == 0
    assert summary["by_level"] == {"L1": 1, "L2": 1}

    # --format table
    proc_tbl = _run_status(
        "--manifest",
        str(m1),
        "--manifest",
        str(m2),
        "--format",
        "table",
        "--shifts-dir",
        shifts_dir,
    )
    assert proc_tbl.returncode == 0, proc_tbl.stderr
    assert "slot" in proc_tbl.stdout
    assert "state" in proc_tbl.stdout
    assert "m1_active" in proc_tbl.stdout
    assert "m2_done" in proc_tbl.stdout
    assert "m1_retired" not in proc_tbl.stdout
    assert "m2_retired" not in proc_tbl.stdout

    # --include-retired shows all 4 rows across both manifests
    proc_all = _run_status(
        "--manifest",
        str(m1),
        "--manifest",
        str(m2),
        "--include-retired",
        "--shifts-dir",
        shifts_dir,
    )
    assert proc_all.returncode == 0, proc_all.stderr
    rows_all = json.loads(proc_all.stdout)
    assert [r["slot"] for r in rows_all] == ["m1_active", "m1_retired", "m2_done", "m2_retired"]

    # Both --only-active and --active-only override --include-retired across repeatable manifests
    for flag in ("--only-active", "--active-only"):
        proc_act = _run_status(
            "--manifest",
            str(m1),
            "--manifest",
            str(m2),
            "--include-retired",
            flag,
            "--shifts-dir",
            shifts_dir,
        )
        assert proc_act.returncode == 0, proc_act.stderr
        rows_act = json.loads(proc_act.stdout)
        assert [r["slot"] for r in rows_act] == ["m1_active", "m2_done"]
        assert all(not r.get("retired") for r in rows_act)


def test_repeatable_manifest_mixed_parented_and_unparented_no_parent_bleed(
    tmp_path: pathlib.Path,
) -> None:
    m_parented = _write_custom_manifest(
        tmp_path,
        "m_parented.json",
        [
            {
                "slot": "child_of_a",
                "conversation_id": "aaaa9999-0000-0000-0000-000000000001",
                "level": "L2",
                "role": "builder",
                "status": "RUNNING",
                "retired": False,
            }
        ],
        parent_conversation_id="cid-parent-a",
    )
    m_unparented = _write_custom_manifest(
        tmp_path,
        "m_unparented.json",
        [
            {
                "slot": "orphan_in_b",
                "conversation_id": "bbbb9999-0000-0000-0000-000000000001",
                "level": "L2",
                "role": "builder",
                "status": "IDLE",
                "retired": False,
            }
        ],
    )
    proc = _run_status(
        "--manifest",
        str(m_parented),
        "--manifest",
        str(m_unparented),
        "--shifts-dir",
        _empty_shifts_dir(tmp_path),
    )
    assert proc.returncode == 0, proc.stderr
    rows = json.loads(proc.stdout)
    by_slot = {r["slot"]: r for r in rows}
    assert list(by_slot.keys()) == ["child_of_a", "orphan_in_b"]
    assert by_slot["child_of_a"]["parent_cid"] == "cid-parent-a"
    assert by_slot["orphan_in_b"]["parent_cid"] == ""

