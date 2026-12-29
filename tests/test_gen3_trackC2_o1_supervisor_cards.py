"""Gen-3 Track C-2 behavioral and O(1) scale tests for `fractalpus.supervisor.cards`."""
from __future__ import annotations

import json
import os
import pathlib
import time
from typing import Any

import pytest

from fractalpus.supervisor.cards import (
    _collect_deduped_card_paths,
    _discover_card_paths_for_cid,
    _is_successor_of_cid,
    _lookup_successor_cid,
    _read_shift_index_card,
    _stamp_retired_shift_cards,
)


def _write_card(path: pathlib.Path, payload: dict[str, Any]) -> pathlib.Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(payload), encoding="utf-8")
    return path


def _install_dir_scan_spies(monkeypatch: pytest.MonkeyPatch) -> dict[str, int]:
    counts = {"glob": 0, "rglob": 0, "scandir": 0}
    orig_glob = pathlib.Path.glob
    orig_rglob = pathlib.Path.rglob
    orig_scandir = os.scandir

    def spy_glob(self: pathlib.Path, pattern: str, *args: Any, **kwargs: Any) -> Any:
        counts["glob"] += 1
        return orig_glob(self, pattern, *args, **kwargs)

    def spy_rglob(self: pathlib.Path, pattern: str, *args: Any, **kwargs: Any) -> Any:
        counts["rglob"] += 1
        return orig_rglob(self, pattern, *args, **kwargs)

    def spy_scandir(path: Any = ".") -> Any:
        counts["scandir"] += 1
        return orig_scandir(path)

    monkeypatch.setattr(pathlib.Path, "glob", spy_glob)
    monkeypatch.setattr(pathlib.Path, "rglob", spy_rglob)
    monkeypatch.setattr(os, "scandir", spy_scandir)
    return counts


def test_o1_discover_card_paths_2000_cards_zero_scans_under_10ms(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    active_dir = shifts_dir / "active"
    archive_dir = shifts_dir / "archive"
    active_dir.mkdir(parents=True)
    archive_dir.mkdir(parents=True)

    # Populate 2,100 dummy historical cards across root, archive, and active.
    dummy_payload = '{"conversation_id": "dummy", "status": "retired"}'
    for i in range(900):
        (shifts_dir / f"hist-root-{i:04d}.json").write_text(dummy_payload, encoding="utf-8")
    for i in range(900):
        (archive_dir / f"hist-arch-{i:04d}.json").write_text(dummy_payload, encoding="utf-8")
    for i in range(300):
        (active_dir / f"hist-act-{i:04d}.json").write_text(dummy_payload, encoding="utf-8")

    active_cid = "target-active-cid-001"
    root_cid = "target-root-cid-002"
    archive_cid = "target-archive-cid-003"
    active_card = _write_card(
        active_dir / f"{active_cid}.json",
        {"conversation_id": active_cid, "status": "active", "source": "active"},
    )
    root_card = _write_card(
        shifts_dir / f"{root_cid}.json",
        {"conversation_id": root_cid, "status": "active", "source": "root"},
    )
    archive_card = _write_card(
        archive_dir / f"{archive_cid}.json",
        {"conversation_id": archive_cid, "status": "retired", "source": "archive"},
    )

    counts = _install_dir_scan_spies(monkeypatch)
    rshifts = lambda *_a, **_kw: shifts_dir  # noqa: E731

    # Warm filesystem/module path (including JSON read path) before timing the 2,100-card O(1) lookups.
    _discover_card_paths_for_cid(
        active_cid,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        resolve_shifts_dir_fn=rshifts,
    )

    def _best_lookup_ms(cid: str, runs: int = 5) -> tuple[float, list[tuple[pathlib.Path, dict[str, Any]]]]:
        samples: list[float] = []
        result: list[tuple[pathlib.Path, dict[str, Any]]] = []
        for _ in range(runs):
            t_start = time.perf_counter()
            result = _discover_card_paths_for_cid(
                cid,
                shifts_dir=str(shifts_dir),
                repo_root=str(tmp_path),
                resolve_shifts_dir_fn=rshifts,
            )
            samples.append((time.perf_counter() - t_start) * 1000.0)
        return min(samples), result

    # Direct O(1) timing for active card
    active_ms, active_found = _best_lookup_ms(active_cid)
    assert [p.resolve() for p, _ in active_found] == [active_card.resolve()]
    assert active_found[0][1]["source"] == "active"
    assert active_ms < 10.0, f"active O(1) lookup took {active_ms:.2f}ms (expected < 10ms)"

    # Direct O(1) timing for root legacy card
    root_ms, root_found = _best_lookup_ms(root_cid)
    assert [p.resolve() for p, _ in root_found] == [root_card.resolve()]
    assert root_found[0][1]["source"] == "root"
    assert root_ms < 10.0, f"root O(1) lookup took {root_ms:.2f}ms (expected < 10ms)"

    # Direct O(1) timing for archived card
    archive_ms, archive_found = _best_lookup_ms(archive_cid)
    assert [p.resolve() for p, _ in archive_found] == [archive_card.resolve()]
    assert archive_found[0][1]["source"] == "archive"
    assert archive_ms < 10.0, f"archive O(1) lookup took {archive_ms:.2f}ms (expected < 10ms)"

    # Missing CID must return [] and perform zero directory enumeration
    missing_ms, missing_found = _best_lookup_ms("does-not-exist-uuid-9999")
    assert missing_found == []
    assert missing_ms < 10.0, f"missing O(1) lookup took {missing_ms:.2f}ms (expected < 10ms)"
    assert counts == {"glob": 0, "rglob": 0, "scandir": 0}
    print(
        f"\n[O(1) 2100-card bench] active={active_ms:.2f}ms root={root_ms:.2f}ms "
        f"archive={archive_ms:.2f}ms missing={missing_ms:.2f}ms spies={counts}"
    )


def test_active_precedence_over_root_and_archive(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / "shifts"
    cid = "shared-cid-precedence"
    active_card = _write_card(
        shifts_dir / "active" / f"{cid}.json",
        {"conversation_id": cid, "status": "active", "tier": "active", "successor_cid": "succ-active"},
    )
    root_card = _write_card(
        shifts_dir / f"{cid}.json",
        {"conversation_id": cid, "status": "active", "tier": "root", "successor_cid": "succ-root"},
    )
    archive_card = _write_card(
        shifts_dir / "archive" / f"{cid}.json",
        {"conversation_id": cid, "status": "retired", "tier": "archive", "successor_cid": "succ-archive"},
    )

    found = _discover_card_paths_for_cid(cid, shifts_dir=str(shifts_dir))
    assert [p.resolve() for p, _ in found] == [
        active_card.resolve(),
        root_card.resolve(),
        archive_card.resolve(),
    ]

    deduped = _collect_deduped_card_paths({}, cid, shifts_dir)
    deduped_paths = [p.resolve() for p, _ in deduped]
    assert deduped_paths[:3] == [
        active_card.resolve(),
        root_card.resolve(),
        archive_card.resolve(),
    ]

    idx_card = _read_shift_index_card(cid, [shifts_dir])
    assert idx_card is not None and idx_card["tier"] == "active"

    assert _lookup_successor_cid(cid, [shifts_dir]) == "succ-active"


def test_deduplication_across_multiple_shift_dirs(tmp_path: pathlib.Path) -> None:
    shifts_dir = tmp_path / ".ops" / "shifts"
    cid = "dedup-cid-001"
    active_card = _write_card(
        shifts_dir / "active" / f"{cid}.json",
        {"conversation_id": cid, "status": "active"},
    )

    # Pass both explicit shifts_dir and repo_root pointing to the exact same directory.
    found = _discover_card_paths_for_cid(
        cid,
        shifts_dir=str(shifts_dir),
        repo_root=str(tmp_path),
        resolve_shifts_dir_fn=lambda *_a, **_kw: shifts_dir,
    )
    assert [p.resolve() for p, _ in found] == [active_card.resolve()]


def test_manifest_declared_card_paths_and_links_traversed(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir()
    out_dir = tmp_path / "agent_out"
    cid = "manifest-cid-001"

    pcp_card = _write_card(
        tmp_path / "custom" / "card_main.json",
        {"conversation_id": cid, "status": "active", "output_dir": str(out_dir)},
    )
    idx_card = _write_card(
        tmp_path / "custom" / "card_index.json",
        {"conversation_id": cid, "status": "active"},
    )
    out_card = _write_card(
        out_dir / "pcp_card.json",
        {"conversation_id": cid, "status": "active"},
    )
    manifest_path = _write_card(
        tmp_path / "manifest.json",
        {
            "shifts_dir": str(shifts_dir),
            "conversations": [
                {
                    "conversation_id": cid,
                    "pcp_card_path": str(pcp_card),
                    "pcp_card_indices": [str(idx_card)],
                    "output_dir": str(out_dir),
                }
            ],
        },
    )

    counts = _install_dir_scan_spies(monkeypatch)
    found = _discover_card_paths_for_cid(
        cid,
        shifts_dir=str(shifts_dir),
        manifest_path=str(manifest_path),
    )
    found_paths = {p.resolve() for p, _ in found}
    assert found_paths == {pcp_card.resolve(), idx_card.resolve(), out_card.resolve()}
    assert counts == {"glob": 0, "rglob": 0, "scandir": 0}


def test_read_index_lookup_successor_and_backward_chain_in_active(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    shifts_dir = tmp_path / "shifts"
    _write_card(
        shifts_dir / "active" / "cid-origin.json",
        {"conversation_id": "cid-origin", "status": "retired", "successor_cid": "cid-mid"},
    )
    _write_card(
        shifts_dir / "active" / "cid-mid.json",
        {"conversation_id": "cid-mid", "predecessor_cid": "cid-origin"},
    )
    leaf_card = {"conversation_id": "cid-leaf", "predecessor_cid": "cid-mid"}

    counts = _install_dir_scan_spies(monkeypatch)
    assert _read_shift_index_card("cid-mid", [shifts_dir]) == {
        "conversation_id": "cid-mid",
        "predecessor_cid": "cid-origin",
    }
    assert _lookup_successor_cid("cid-origin", [shifts_dir]) == "cid-mid"
    assert _is_successor_of_cid("cid-leaf", "cid-origin", leaf_card, [shifts_dir]) is True
    assert counts == {"glob": 0, "rglob": 0, "scandir": 0}


def test_stamp_retired_shift_cards_finds_active_subdir(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    custom_shifts = tmp_path / "external_shifts"
    repo_root = tmp_path / "repo"
    cid = "cid-active-stamp-001"

    ext_active = _write_card(
        custom_shifts / "active" / f"{cid}.json",
        {"conversation_id": cid, "status": "active", "active": True, "retired": False},
    )
    ops_active = _write_card(
        repo_root / ".ops" / "shifts" / "active" / f"{cid}.json",
        {"conversation_id": cid, "status": "active", "active": True, "retired": False},
    )
    empty_dir = tmp_path / "empty_shifts"
    empty_dir.mkdir()

    counts = _install_dir_scan_spies(monkeypatch)
    updated = _stamp_retired_shift_cards(
        cid,
        archived=True,
        shifts_dir=str(custom_shifts),
        repo_root=str(repo_root),
        now_utc="2026-12-29T01:45:00Z",
        resolve_shifts_dir_fn=lambda *_a, **_kw: empty_dir,
    )

    assert {pathlib.Path(p).resolve() for p in updated} == {
        ext_active.resolve(),
        ops_active.resolve(),
    }
    for card_path in (ext_active, ops_active):
        stamped = json.loads(card_path.read_text(encoding="utf-8"))
        assert stamped["status"] == "retired"
        assert stamped["retired"] is True
        assert stamped["active"] is False
        assert stamped["archived"] is True
    assert counts == {"glob": 0, "rglob": 0, "scandir": 0}
