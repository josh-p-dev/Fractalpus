"""Tests for Wave 7D-2 (`scripts/graveyard_graph.py`, Issue #116 / Epic #114).

Covers:
1. Module isolation (zero circular import from `org_bus.py`).
2. Append-only `.ops/graveyard.jsonl` persistence & schema validation.
3. Bi-temporal filtering (excludes non-`receipt_verified`, superseded, and `invalid_at` scars).
4. Glob/prefix & case-insensitive tag matching + relevance/newest-first ordering.
5. Strict injection caps (`<= 3` scars and strictly `< 800` chars even for huge scar texts).
6. Extracted blackboard functions + Astra P1-C4 atomic `blackboard_post --supersedes` rollback.
"""
from __future__ import annotations

import argparse
import json
import os
import pathlib
import subprocess
import sys
from unittest import mock

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import graveyard_graph as gg  # noqa: E402


# ---------------------------------------------------------------------------
# 1. Zero circular imports / module isolation
# ---------------------------------------------------------------------------

def test_graveyard_graph_imports_without_org_bus() -> None:
    code = (
        f"import sys; sys.path.insert(0, {str(_SCRIPTS_DIR)!r}); "
        "import graveyard_graph; "
        "assert 'org_bus' not in sys.modules, f'unexpected org_bus import: {list(sys.modules)}'"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        capture_output=True,
        text=True,
        timeout=15,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"


# ---------------------------------------------------------------------------
# 2. Append-only .ops/graveyard.jsonl persistence & schema validation
# ---------------------------------------------------------------------------

def test_record_graveyard_scar_creates_ops_jsonl_and_validates_schema(tmp_path: pathlib.Path) -> None:
    rec = gg.record_graveyard_scar(
        tmp_path,
        summary="Polling loops burn tokens",
        trust_tier="receipt_verified",
        falsifying_receipt="pytest exit=1: timeout after 30s",
        owned_globs=["./scripts\\org_bus.py", "scripts/org_bus.py"],
        tags=["Bus", "polling", "bus"],
        do_instead="Use reactive watch",
        boundary_conditions="Windows PowerShell 5.1",
        author="l2_tester",
    )
    gy_path = tmp_path / ".ops" / "graveyard.jsonl"
    assert gy_path.is_file()
    lines = gy_path.read_text(encoding="utf-8").splitlines()
    assert len(lines) == 1
    stored = json.loads(lines[0])
    assert stored == rec
    assert stored["trust_tier"] == "receipt_verified"
    assert stored["receipt_verified"] is True
    assert stored["falsifying_receipt"] == "pytest exit=1: timeout after 30s"
    assert stored["valid_from"] == stored["created_utc"]
    assert stored["invalid_at"] is None
    assert stored["superseded_by"] is None
    assert stored["owned_globs"] == ["scripts/org_bus.py"]
    assert stored["tags"] == ["Bus", "polling"]
    assert stored["do_instead"] == "Use reactive watch"


def test_record_graveyard_scar_validation_errors(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="summary"):
        gg.record_graveyard_scar(tmp_path, summary="   ", falsifying_receipt="exit=1")

    with pytest.raises(ValueError, match="trust_tier"):
        gg.record_graveyard_scar(
            tmp_path, summary="bad tier", trust_tier="rumor", falsifying_receipt="exit=1"
        )

    with pytest.raises(ValueError, match="falsifying_receipt"):
        gg.record_graveyard_scar(
            tmp_path, summary="no receipt", trust_tier="receipt_verified", falsifying_receipt=""
        )

    with pytest.raises(ValueError, match="valid_from"):
        gg.record_graveyard_scar(
            tmp_path,
            summary="bad vf",
            falsifying_receipt="exit=1",
            valid_from="not-a-timestamp",
        )

    with pytest.raises(ValueError, match="invalid_at"):
        gg.record_graveyard_scar(
            tmp_path,
            summary="bad ia",
            falsifying_receipt="exit=1",
            invalid_at="tomorrow",
        )

    with pytest.raises(ValueError, match="absolute"):
        gg.record_graveyard_scar(
            tmp_path,
            summary="abs glob",
            falsifying_receipt="exit=1",
            owned_globs=["C:/Windows/System32/cmd.exe"],
        )

    with pytest.raises(ValueError, match="\\.\\."):
        gg.record_graveyard_scar(
            tmp_path,
            summary="traversal glob",
            falsifying_receipt="exit=1",
            owned_globs=["scripts/../secret.py"],
        )

    assert not (tmp_path / ".ops" / "graveyard.jsonl").exists()


def test_record_graveyard_scar_unverified_and_list_receipt(tmp_path: pathlib.Path) -> None:
    unv = gg.record_graveyard_scar(
        tmp_path,
        summary="Unverified intuition",
        trust_tier="unverified_note",
    )
    assert unv["trust_tier"] == "unverified_note"
    assert unv["receipt_verified"] is False
    assert unv["falsifying_receipt"] == ""

    verified = gg.record_graveyard_scar(
        tmp_path,
        summary="List receipt verified",
        trust_tier="receipt_verified",
        falsifying_receipt=["pytest exit=1", "  ", "sha256:deadbeef"],
        owned_globs=["scripts/*.py"],
    )
    assert verified["receipt_verified"] is True
    assert verified["falsifying_receipt"] == ["pytest exit=1", "sha256:deadbeef"]


def test_supersede_graveyard_scar_is_strictly_append_only(tmp_path: pathlib.Path) -> None:
    s1 = gg.record_graveyard_scar(
        tmp_path,
        summary="Original scar",
        falsifying_receipt="exit=1",
        owned_globs=["scripts/org_bus.py"],
    )
    gy_path = gg.resolve_graveyard_path(tmp_path)
    before_bytes = gy_path.read_bytes()

    s2 = gg.record_graveyard_scar(
        tmp_path,
        summary="Replacement scar",
        falsifying_receipt="exit=2",
        owned_globs=["scripts/org_bus.py"],
    )
    after_s2_bytes = gy_path.read_bytes()
    assert after_s2_bytes.startswith(before_bytes)

    ev = gg.supersede_graveyard_scar(
        tmp_path,
        old_id=s1["id"],
        superseded_by=s2["id"],
        reason="Newer receipt",
    )
    after_sup_bytes = gy_path.read_bytes()
    assert after_sup_bytes.startswith(after_s2_bytes)
    assert ev["event"] == "supersede"
    assert ev["target_id"] == s1["id"]
    assert ev["superseded_by"] == s2["id"]
    assert len(after_sup_bytes.decode("utf-8").splitlines()) == 3

    active = gg.query_active_scars(tmp_path, owned_globs=["scripts/org_bus.py"])
    assert [s["id"] for s in active] == [s2["id"]]

    # Validation checks on supersede_graveyard_scar
    with pytest.raises(ValueError, match="not found"):
        gg.supersede_graveyard_scar(tmp_path, old_id="missing-scar", superseded_by=s2["id"])
    with pytest.raises(ValueError, match="cannot supersede itself"):
        gg.supersede_graveyard_scar(tmp_path, old_id=s2["id"], superseded_by=s2["id"])
    with pytest.raises(ValueError, match="old_id"):
        gg.supersede_graveyard_scar(tmp_path, old_id=" ", superseded_by=s2["id"])
    with pytest.raises(ValueError, match="superseded_by"):
        gg.supersede_graveyard_scar(tmp_path, old_id=s2["id"], superseded_by="")


def test_record_graveyard_scar_inline_supersedes(tmp_path: pathlib.Path) -> None:
    with pytest.raises(ValueError, match="missing"):
        gg.record_graveyard_scar(
            tmp_path,
            summary="Dangling supersede",
            falsifying_receipt="exit=1",
            supersedes="scar-does-not-exist",
        )

    s1 = gg.record_graveyard_scar(
        tmp_path,
        summary="V1 scar",
        falsifying_receipt="exit=1",
        tags=["wave7"],
    )
    s2 = gg.record_graveyard_scar(
        tmp_path,
        summary="V2 scar",
        falsifying_receipt="exit=2",
        tags=["wave7"],
        supersedes=s1["id"],
    )
    active = gg.query_active_scars(tmp_path, tags=["wave7"])
    assert [s["id"] for s in active] == [s2["id"]]


def test_corrupt_lines_skipped_resiliently(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    s1 = gg.record_graveyard_scar(
        tmp_path,
        summary="Valid scar survives corrupt lines",
        falsifying_receipt="exit=1",
        tags=["resilience"],
    )
    gy_path = gg.resolve_graveyard_path(tmp_path)
    with gy_path.open("a", encoding="utf-8") as fh:
        fh.write("\n")
        fh.write("{not valid json\n")
        fh.write('["json", "list", "not", "dict"]\n')
        fh.write("42\n")

    active = gg.query_active_scars(tmp_path, tags=["resilience"])
    err = capsys.readouterr().err
    assert [s["id"] for s in active] == [s1["id"]]
    assert "skipping corrupt line" in err

    formatted = gg.format_scars_for_launch(tmp_path, tags=["resilience"])
    assert s1["id"] in formatted


# ---------------------------------------------------------------------------
# 3. Bi-temporal filtering & provenance discipline
# ---------------------------------------------------------------------------

def test_query_active_scars_filters_tiers_and_closed_entries(tmp_path: pathlib.Path) -> None:
    assert gg.query_active_scars(tmp_path) == []
    assert gg.format_scars_for_launch(tmp_path) == ""

    gg.record_graveyard_scar(
        tmp_path, summary="Unverified rumor", trust_tier="unverified_note", tags=["x"]
    )
    gg.record_graveyard_scar(
        tmp_path,
        summary="Already superseded at write time",
        falsifying_receipt="exit=1",
        superseded_by="scar-future",
        tags=["x"],
    )
    gg.record_graveyard_scar(
        tmp_path,
        summary="Already invalid_at",
        falsifying_receipt="exit=1",
        invalid_at="2026-12-19T00:00:00Z",
        tags=["x"],
    )
    good = gg.record_graveyard_scar(
        tmp_path,
        summary="Active receipt-verified scar",
        falsifying_receipt="pytest exit=1",
        tags=["x"],
    )

    # Hand-crafted spoofed line claiming receipt_verified=True without falsifying_receipt
    gy_path = gg.resolve_graveyard_path(tmp_path)
    with gy_path.open("a", encoding="utf-8") as fh:
        fh.write(
            json.dumps({
                "id": "scar-spoofed",
                "summary": "Spoofed receiptless line",
                "trust_tier": "receipt_verified",
                "receipt_verified": True,
                "falsifying_receipt": "",
                "superseded_by": None,
                "invalid_at": None,
                "tags": ["x"],
            })
            + "\n"
        )

    active = gg.query_active_scars(tmp_path, tags=["x"])
    assert [s["id"] for s in active] == [good["id"]]


# ---------------------------------------------------------------------------
# 4. Glob/prefix & tag matching + ordering
# ---------------------------------------------------------------------------

def test_query_active_scars_glob_tag_matching_and_ranking(tmp_path: pathlib.Path) -> None:
    s_tag_only = gg.record_graveyard_scar(
        tmp_path,
        summary="Tag only match",
        falsifying_receipt="exit=1",
        owned_globs=["docs/*.md"],
        tags=["windows"],
        valid_from="2026-12-01T00:00:00Z",
    )
    s_glob_only = gg.record_graveyard_scar(
        tmp_path,
        summary="Glob only match",
        falsifying_receipt="exit=1",
        owned_globs=["scripts/*.py"],
        tags=["linux"],
        valid_from="2026-12-02T00:00:00Z",
    )
    s_both = gg.record_graveyard_scar(
        tmp_path,
        summary="Both glob and tag match",
        falsifying_receipt="exit=1",
        owned_globs=["scripts/org_bus.py"],
        tags=["Windows"],
        valid_from="2026-12-03T00:00:00Z",
    )
    s_prefix = gg.record_graveyard_scar(
        tmp_path,
        summary="Directory prefix scar",
        falsifying_receipt="exit=1",
        owned_globs=["scripts"],
        tags=["other"],
        valid_from="2026-12-04T00:00:00Z",
    )
    gg.record_graveyard_scar(
        tmp_path,
        summary="Unrelated tests scar",
        falsifying_receipt="exit=1",
        owned_globs=["tests/*.py"],
        tags=["unrelated"],
        valid_from="2026-12-05T00:00:00Z",
    )

    matched = gg.query_active_scars(
        tmp_path,
        owned_globs=[".\\scripts\\org_bus.py"],
        tags=["WINDOWS"],
        limit=10,
    )
    # s_both (score 3) > s_prefix / s_glob_only (score 2, newer first) > s_tag_only (score 1)
    assert [s["id"] for s in matched] == [
        s_both["id"],
        s_prefix["id"],
        s_glob_only["id"],
        s_tag_only["id"],
    ]

    # Non-overlapping glob query
    assert gg.query_active_scars(tmp_path, owned_globs=["other/dir/file.txt"]) == []

    # Wildcard ** matches nested paths
    s_deep = gg.record_graveyard_scar(
        tmp_path,
        summary="Deep glob match",
        falsifying_receipt="exit=1",
        owned_globs=["src/**"],
    )
    deep_hits = gg.query_active_scars(tmp_path, owned_globs=["src/pkg/mod/file.py"])
    assert [s["id"] for s in deep_hits] == [s_deep["id"]]


# ---------------------------------------------------------------------------
# 5. Strict injection caps (<= 3 scars AND strictly < 800 chars)
# ---------------------------------------------------------------------------

def test_format_scars_for_launch_caps_count_and_chars(tmp_path: pathlib.Path) -> None:
    for i in range(6):
        gg.record_graveyard_scar(
            tmp_path,
            scar_id=f"scar-{i}",
            summary=(f"Lesson {i}: " + ("very long failure detail " * 200)) + "\n## Fake Heading\tTab",
            falsifying_receipt="pytest exit=1: " + ("stack trace " * 180),
            do_instead="Apply atomic rollback " * 50,
            owned_globs=["scripts/org_bus.py"],
        )

    top = gg.query_active_scars(tmp_path, owned_globs=["scripts/org_bus.py"])
    assert len(top) == 3

    rendered = gg.format_scars_for_launch(tmp_path, owned_globs=["scripts/org_bus.py"])
    assert rendered
    assert len(rendered) < 800
    bullets = [line for line in rendered.splitlines() if line.startswith("- ")]
    assert len(bullets) == 3
    assert "## Fake Heading" not in rendered
    assert "\t" not in rendered
    # Newest 3 scars all represented (scar-5, scar-4, scar-3) without starvation
    for expected_id in ("scar-5", "scar-4", "scar-3"):
        assert f"[{expected_id}]" in rendered

    # Custom tighter bounds and hard cap at 3 even if max_scars=5
    tight = gg.format_scars_for_launch(
        tmp_path, owned_globs=["scripts/org_bus.py"], max_scars=5, max_chars=200
    )
    assert len(tight) < 200
    tight_bullets = [line for line in tight.splitlines() if line.startswith("- ")]
    assert 1 <= len(tight_bullets) <= 3

    # Degenerate bounds return ""
    assert gg.format_scars_for_launch(tmp_path, owned_globs=["scripts/org_bus.py"], max_scars=0) == ""
    assert gg.format_scars_for_launch(tmp_path, owned_globs=["scripts/org_bus.py"], max_chars=1) == ""
    assert gg.format_scars_for_launch(tmp_path, owned_globs=["nonexistent/file.py"]) == ""


# ---------------------------------------------------------------------------
# 6. Extracted blackboard functions + Astra P1-C4 atomic rollback
# ---------------------------------------------------------------------------

def test_blackboard_roundtrip_provenance_and_cli(
    tmp_path: pathlib.Path, capsys: pytest.CaptureFixture[str]
) -> None:
    bb_dir = tmp_path / "bb"

    # Rejects missing receipt when strict_schema or receipt_verified
    with pytest.raises(ValueError, match="falsifying_receipt"):
        gg.blackboard_post(
            scope="wave7",
            kind="graveyard",
            message="No receipt",
            payload={"hypothesis": "skip lock"},
            strict_schema=True,
            blackboard_dir=str(bb_dir),
        )

    e1 = gg.blackboard_post(
        scope="wave7",
        kind="graveyard",
        message="TTL 0 failed",
        payload={"hypothesis_tested": "TTL 0", "falsifying_receipt": "exit=1"},
        strict_schema=True,
        blackboard_dir=str(bb_dir),
    )
    e_unv = gg.blackboard_post(
        scope="wave7",
        kind="graveyard",
        message="Rumor",
        payload={"hypothesis": "flaky?"},
        trust_tier="unverified_note",
        blackboard_dir=str(bb_dir),
    )
    e2 = gg.blackboard_post(
        scope="wave7",
        kind="graveyard",
        message="TTL 0 updated",
        payload={"hypothesis_tested": "TTL 0 v2", "falsifying_receipt": "exit=2"},
        supersedes=e1["id"],
        blackboard_dir=str(bb_dir),
    )

    assert len(list((bb_dir / "wave7").glob("*.json"))) == 3
    inj = gg.blackboard_read(
        scope="wave7", kind="graveyard", for_injection=True, blackboard_dir=str(bb_dir)
    )
    assert [x["id"] for x in inj] == [e2["id"]]
    default_entries = gg.blackboard_read(scope="wave7", kind="graveyard", blackboard_dir=str(bb_dir))
    assert [x["id"] for x in default_entries] == [e_unv["id"], e2["id"]]
    all_entries = gg.blackboard_read(
        scope="wave7", kind="graveyard", include_superseded=True, blackboard_dir=str(bb_dir)
    )
    by_id = {x["id"]: x for x in all_entries}
    assert by_id[e1["id"]]["status"] == "superseded"
    assert by_id[e1["id"]]["superseded_by"] == e2["id"]

    # CLI handlers roundtrip
    ns_post = argparse.Namespace(
        scope="cli",
        kind="note",
        message="hello",
        author="tester",
        key="k1",
        tags="a,b",
        status="",
        payload_json="",
        strict_schema=False,
        valid_from="",
        invalid_at="",
        superseded_by="",
        trust_tier="",
        receipt_verified=None,
        supersedes="",
        ops_dir="",
        blackboard_dir=str(bb_dir),
    )
    assert gg.cmd_board_post(ns_post) == 0
    posted = json.loads(capsys.readouterr().out)

    ns_read = argparse.Namespace(
        scope="cli",
        kind="",
        entry_type="",
        status="",
        key="k1",
        since_utc="",
        limit=0,
        for_injection=False,
        include_superseded=False,
        ops_dir="",
        blackboard_dir=str(bb_dir),
    )
    assert gg.cmd_board_read(ns_read) == 0
    read_out = json.loads(capsys.readouterr().out)
    assert [x["id"] for x in read_out] == [posted["id"]]

    ns_clear = argparse.Namespace(
        scope="cli",
        key="k1",
        dry_run=False,
        ops_dir="",
        blackboard_dir=str(bb_dir),
    )
    assert gg.cmd_board_clear(ns_clear) == 0
    assert json.loads(capsys.readouterr().out)["cleared"] == 1


def test_blackboard_scope_traversal_and_corrupt_files(tmp_path: pathlib.Path) -> None:
    bb_dir = tmp_path / "bb"
    for bad in ("../evil", "a/b", "a\\b", "..", "."):
        with pytest.raises(ValueError):
            gg.blackboard_post(scope=bad, kind="note", message="nope", blackboard_dir=str(bb_dir))
        with pytest.raises(ValueError):
            gg.blackboard_read(scope=bad, blackboard_dir=str(bb_dir))
        with pytest.raises(ValueError):
            gg.blackboard_clear(scope=bad, blackboard_dir=str(bb_dir))

    valid = gg.blackboard_post(scope="w7", kind="note", message="ok", blackboard_dir=str(bb_dir))
    (bb_dir / "w7" / "corrupt.json").write_text("{bad", encoding="utf-8")
    (bb_dir / "w7" / ".hidden.json").write_text('{"id":"x"}', encoding="utf-8")
    entries = gg.blackboard_read(scope="w7", blackboard_dir=str(bb_dir))
    assert [e["id"] for e in entries] == [valid["id"]]


def test_blackboard_same_second_monotonic_ordering(tmp_path: pathlib.Path) -> None:
    bb_dir = tmp_path / "bb"
    fixed_ns = 1_700_000_000_123_456_789
    with mock.patch.object(gg, "_BLACKBOARD_LAST_NS", 0), mock.patch.object(
        gg, "_BLACKBOARD_SEQ", 0
    ), mock.patch.object(gg.time, "time_ns", return_value=fixed_ns):
        ids = [
            gg.blackboard_post(
                scope="tick", kind="note", message=f"m{i}", blackboard_dir=str(bb_dir)
            )["id"]
            for i in range(5)
        ]
    read_ids = [e["id"] for e in gg.blackboard_read(scope="tick", blackboard_dir=str(bb_dir))]
    assert read_ids == ids


def test_astra_p1_c4_atomic_supersede_rollback_on_second_replace_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bb_dir = tmp_path / "bb"
    e1 = gg.blackboard_post(
        scope="atomic",
        kind="graveyard",
        message="Original",
        payload={"falsifying_receipt": "exit=1"},
        blackboard_dir=str(bb_dir),
    )
    scope_dir = bb_dir / "atomic"
    orig_files = sorted(scope_dir.iterdir())
    assert len(orig_files) == 1
    orig_bytes = orig_files[0].read_bytes()

    real_replace = os.replace
    calls = {"n": 0}

    def flaky_replace(src: str, dst: str) -> None:
        calls["n"] += 1
        if calls["n"] >= 2:
            raise PermissionError("simulated NTFS lock on superseded entry")
        real_replace(src, dst)

    monkeypatch.setattr(gg.os, "replace", flaky_replace)

    with pytest.raises(PermissionError, match="simulated NTFS lock"):
        gg.blackboard_post(
            scope="atomic",
            kind="graveyard",
            message="New replacement",
            payload={"falsifying_receipt": "exit=2"},
            supersedes=e1["id"],
            blackboard_dir=str(bb_dir),
        )

    after_files = sorted(scope_dir.iterdir())
    assert after_files == orig_files
    assert orig_files[0].read_bytes() == orig_bytes
    assert not any(p.name.endswith(".tmp") for p in after_files)
    entries = gg.blackboard_read(scope="atomic", kind="graveyard", blackboard_dir=str(bb_dir))
    assert [e["id"] for e in entries] == [e1["id"]]


def test_astra_p1_c4_atomic_supersede_restores_old_entry_if_mutated_before_error(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bb_dir = tmp_path / "bb"
    e1 = gg.blackboard_post(
        scope="atomic2",
        kind="graveyard",
        message="Original",
        payload={"falsifying_receipt": "exit=1"},
        blackboard_dir=str(bb_dir),
    )
    scope_dir = bb_dir / "atomic2"
    orig_files = sorted(scope_dir.iterdir())
    orig_bytes = orig_files[0].read_bytes()

    def corrupting_supersede(**kwargs: object) -> dict[str, object]:
        orig_files[0].write_text('{"corrupted": true}', encoding="utf-8")
        raise PermissionError("failed after partial mutation")

    monkeypatch.setattr(gg, "blackboard_supersede", corrupting_supersede)

    with pytest.raises(PermissionError, match="failed after partial mutation"):
        gg.blackboard_post(
            scope="atomic2",
            kind="graveyard",
            message="Replacement",
            payload={"falsifying_receipt": "exit=2"},
            supersedes=e1["id"],
            blackboard_dir=str(bb_dir),
        )

    assert sorted(scope_dir.iterdir()) == orig_files
    assert orig_files[0].read_bytes() == orig_bytes


def test_astra_p1_c4_first_replace_error_and_missing_supersedes(
    tmp_path: pathlib.Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    bb_dir = tmp_path / "bb"
    e1 = gg.blackboard_post(
        scope="atomic3",
        kind="graveyard",
        message="Original",
        payload={"falsifying_receipt": "exit=1"},
        blackboard_dir=str(bb_dir),
    )
    scope_dir = bb_dir / "atomic3"
    orig_files = sorted(scope_dir.iterdir())
    orig_bytes = orig_files[0].read_bytes()

    with pytest.raises(ValueError, match="missing blackboard entry"):
        gg.blackboard_post(
            scope="atomic3",
            kind="graveyard",
            message="Bad supersede",
            payload={"falsifying_receipt": "exit=2"},
            supersedes="bb-missing",
            blackboard_dir=str(bb_dir),
        )
    assert sorted(scope_dir.iterdir()) == orig_files

    def fail_immediately(src: str, dst: str) -> None:
        raise PermissionError("blocked target write")

    monkeypatch.setattr(gg.os, "replace", fail_immediately)
    with pytest.raises(PermissionError, match="blocked target write"):
        gg.blackboard_post(
            scope="atomic3",
            kind="graveyard",
            message="Blocked target",
            payload={"falsifying_receipt": "exit=3"},
            supersedes=e1["id"],
            blackboard_dir=str(bb_dir),
        )

    assert sorted(scope_dir.iterdir()) == orig_files
    assert orig_files[0].read_bytes() == orig_bytes


# ---------------------------------------------------------------------------
# 7. E2E integration tests through `org_bus.cmd_launch_one` & `org_bus.blackboard_post`
# ---------------------------------------------------------------------------

def _import_org_bus():
    import org_bus  # noqa: PLC0415
    return org_bus


def test_org_bus_launch_one_injects_bounded_verified_graveyard_scars(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    org_bus = _import_org_bus()

    tmp_repo = tmp_path / "repo"
    tmp_repo.mkdir()
    brief_path = tmp_path / "brief.md"
    brief_body = "# E2E Brief\nDo the scoped task cleanly with real receipts.\n"
    brief_path.write_text(brief_body, encoding="utf-8")
    out_dir = tmp_path / "out"

    # Seed 4 matching receipt_verified scars with long summaries (>800 chars total if untruncated).
    for i in range(4):
        gg.record_graveyard_scar(
            tmp_repo,
            scar_id=f"scar-match-{i}",
            summary=(f"Verified failure {i}: " + ("excessive retry detail " * 30)),
            trust_tier="receipt_verified",
            falsifying_receipt=f"pytest exit=1 on run {i}",
            owned_globs=["scripts/org_bus.py"],
            tags=["supervisor"],
            do_instead="Apply bounded restart budget",
            valid_from=f"2026-12-1{i}T00:00:00Z",
        )

    # 1 unverified_note scar (MUST NOT be injected).
    gg.record_graveyard_scar(
        tmp_repo,
        scar_id="scar-unverified-rumor",
        summary="Unverified hunch about retries",
        trust_tier="unverified_note",
        owned_globs=["scripts/org_bus.py"],
        tags=["supervisor"],
    )

    # 1 superseded scar (MUST NOT be injected).
    gg.record_graveyard_scar(
        tmp_repo,
        scar_id="scar-superseded-old",
        summary="Old superseded scar detail",
        trust_tier="receipt_verified",
        falsifying_receipt="pytest exit=1 old",
        owned_globs=["scripts/org_bus.py"],
        tags=["supervisor"],
        superseded_by="scar-match-3",
    )

    # 1 non-matching scar (different glob & tag, MUST NOT be injected).
    gg.record_graveyard_scar(
        tmp_repo,
        scar_id="scar-non-matching",
        summary="Unrelated UI CSS spacing scar",
        trust_tier="receipt_verified",
        falsifying_receipt="visual check failed",
        owned_globs=["web/styles/theme.css"],
        tags=["css"],
    )

    captured: dict[str, object] = {}

    def _fake_create_full_conversation(**kwargs: object) -> tuple[dict[str, str], str]:
        captured.update(kwargs)
        return {"id": "cid-e2e-scars"}, "gemini-test"

    monkeypatch.setattr(org_bus, "create_full_conversation", _fake_create_full_conversation)
    monkeypatch.setattr(org_bus.pcp_engine, "mint_shift_card", lambda **_kw: ({"id": "card-1"}, []))
    monkeypatch.setattr(org_bus, "_enforce_gh_issue_binding", lambda **_kw: None)
    monkeypatch.setattr(org_bus, "_enforce_peer_swarm_fairness", lambda **_kw: None)

    monkeypatch.setattr(sys, "argv", [
        "org_bus.py",
        "launch-one",
        "--slot", "l3_e2e_scars",
        "--title", "E2E Graveyard Scar Injection",
        "--level", "L3",
        "--role", "builder",
        "--owned-glob", "scripts/org_bus.py",
        "--tags", "supervisor",
        "--brief-file", str(brief_path),
        "--output-dir", str(out_dir),
        "--repo-root", str(tmp_repo),
        "--project-id", "test-proj",
        "--no-gh-issue",
    ])
    rc = org_bus.main()
    capsys.readouterr()
    assert rc == 0

    prompt_text = str(captured.get("prompt_text") or "")
    header = "## Relevant Graveyard Scars (receipt_verified)"

    # 1. Contains original brief text.
    assert brief_body.strip() in prompt_text
    # 2. Contains scar section header.
    assert header in prompt_text

    # Isolate the injected scar block starting from the header.
    header_idx = prompt_text.index(header)
    scar_block = prompt_text[header_idx:]
    # Trim trailing brief body if scars were prepended ahead of the brief.
    if brief_body.strip() in scar_block:
        scar_block = scar_block[: scar_block.index(brief_body.strip())]
    scar_block = scar_block.rstrip()

    # 3. At most 3 scar bullet lines.
    bullet_lines = [line for line in scar_block.splitlines() if line.startswith("- [")]
    assert 1 <= len(bullet_lines) <= 3, f"Expected 1..3 scar bullets, got {len(bullet_lines)}:\n{scar_block}"

    # 4. Injected scar block is strictly < 800 chars.
    assert len(scar_block) < 800, f"Scar block exceeded 800 chars ({len(scar_block)}):\n{scar_block}"

    # 5. Excludes unverified_note, superseded, and non-matching scars.
    assert "scar-unverified-rumor" not in prompt_text
    assert "scar-superseded-old" not in prompt_text
    assert "scar-non-matching" not in prompt_text


def test_org_bus_blackboard_post_monkeypatch_compat_and_atomic_rollback(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org_bus = _import_org_bus()
    bb_dir = tmp_path / "bb"

    # Resetting org_bus._BLACKBOARD_LAST_NS / _BLACKBOARD_SEQ preserves same-second monotonic ordering.
    fixed_ns = 1_700_000_000_123_456_789
    with mock.patch.object(org_bus, "_BLACKBOARD_LAST_NS", 0), mock.patch.object(
        org_bus, "_BLACKBOARD_SEQ", 0
    ), mock.patch.object(org_bus.time, "time_ns", return_value=fixed_ns):
        ids = [
            org_bus.blackboard_post(
                scope="compat", kind="note", message=f"m{i}", blackboard_dir=str(bb_dir)
            )["id"]
            for i in range(4)
        ]
    read_ids = [e["id"] for e in org_bus.blackboard_read(scope="compat", blackboard_dir=str(bb_dir))]
    assert read_ids == ids

    # Monkeypatching org_bus.blackboard_supersede to raise PermissionError rolls back cleanly.
    e1 = org_bus.blackboard_post(
        scope="rollback",
        kind="graveyard",
        message="Original",
        payload={"falsifying_receipt": "exit=1"},
        blackboard_dir=str(bb_dir),
    )
    scope_dir = bb_dir / "rollback"
    orig_files = sorted(scope_dir.iterdir())
    assert len(orig_files) == 1
    orig_bytes = orig_files[0].read_bytes()

    def _fail_supersede(**_kwargs: object) -> dict[str, object]:
        orig_files[0].write_text('{"corrupted": true}', encoding="utf-8")
        raise PermissionError("simulated NTFS lock on org_bus.blackboard_supersede")

    monkeypatch.setattr(org_bus, "blackboard_supersede", _fail_supersede)

    with pytest.raises(PermissionError, match="simulated NTFS lock"):
        org_bus.blackboard_post(
            scope="rollback",
            kind="graveyard",
            message="Replacement",
            payload={"falsifying_receipt": "exit=2"},
            supersedes=e1["id"],
            blackboard_dir=str(bb_dir),
        )

    after_files = sorted(scope_dir.iterdir())
    assert after_files == orig_files
    assert orig_files[0].read_bytes() == orig_bytes
    assert not any(p.name.endswith(".tmp") for p in after_files)


# ---------------------------------------------------------------------------
# 8. CLI `read --summary` compact output tests
# ---------------------------------------------------------------------------

def test_cmd_board_read_summary_compact_and_default_unchanged(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    bb_dir = tmp_path / "bb"
    e1 = gg.blackboard_post(
        scope="alpha",
        kind="graveyard",
        message="First graveyard entry",
        payload={"hypothesis_tested": "retry=0", "falsifying_receipt": "exit=1"},
        blackboard_dir=str(bb_dir),
    )
    e2 = gg.blackboard_post(
        scope="alpha",
        kind="graveyard",
        message="Replacement graveyard entry",
        payload={"hypothesis_tested": "retry=1", "falsifying_receipt": "exit=2"},
        supersedes=e1["id"],
        blackboard_dir=str(bb_dir),
    )
    e3 = gg.blackboard_post(
        scope="beta",
        kind="blocker",
        message="Blocked on lock",
        blackboard_dir=str(bb_dir),
    )
    e4 = gg.blackboard_post(
        scope="beta",
        kind="note",
        message="FYI note",
        status="active",
        blackboard_dir=str(bb_dir),
    )

    expected_entries = gg.blackboard_read(
        include_superseded=True,
        blackboard_dir=str(bb_dir),
    )
    assert len(expected_entries) == 4
    expected_latest = max(str(e.get("created_utc") or "") for e in (e1, e2, e3, e4))

    rc_default = gg.main(["read", "--blackboard-dir", str(bb_dir), "--include-superseded"])
    assert rc_default == 0
    default_out = capsys.readouterr().out
    assert default_out == json.dumps(expected_entries, indent=2) + "\n"

    rc_summary = gg.main(
        ["read", "--blackboard-dir", str(bb_dir), "--include-superseded", "--summary"]
    )
    assert rc_summary == 0
    summary_out = capsys.readouterr().out
    assert len(summary_out.strip().splitlines()) == 1
    assert len(summary_out) < len(default_out)

    summary = json.loads(summary_out)
    assert summary == {
        "total": 4,
        "by_kind": {"blocker": 1, "graveyard": 2, "note": 1},
        "by_status": {"active": 1, "open": 1, "superseded": 1},
        "by_scope": {"alpha": 2, "beta": 2},
        "receipt_verified_count": 2,
        "superseded_count": 1,
        "latest_created_utc": expected_latest,
    }


def test_cmd_board_read_summary_empty_board_and_help(
    tmp_path: pathlib.Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    empty_bb = tmp_path / "empty_bb"
    rc = gg.main(["read", "--blackboard-dir", str(empty_bb), "--summary"])
    assert rc == 0
    summary_out = capsys.readouterr().out
    assert len(summary_out.strip().splitlines()) == 1
    assert json.loads(summary_out) == {
        "total": 0,
        "by_kind": {},
        "by_status": {},
        "by_scope": {},
        "receipt_verified_count": 0,
        "superseded_count": 0,
        "latest_created_utc": "",
    }

    parser = gg.build_parser()
    assert parser.parse_args(["read", "--summary"]).summary is True
    read_help = ""
    for action in parser._subparsers._actions:
        if isinstance(action, argparse._SubParsersAction):
            read_help = action.choices["read"].format_help()
            break
    assert "--summary" in read_help
