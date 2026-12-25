"""Behavioral test suite for Exorcism E5 monolith decompositions (#2227).

Covers:
1. Cellular decomposition & facade contracts for ``scripts/graveyard_graph.py``
   (``fractalpus/graveyard_cells/``) and ``scripts/rsi_propose.py``
   (``fractalpus/rsi_propose_cells/``), including module alias unification and
   zero-``PYTHONPATH`` CLI execution.
2. ``graveyard_graph`` real behavioral coverage: scar lifecycle, index
   compilation & launch injection, lock safety & path sandboxing, blackboard
   compat + canonical ``StigmergicBoard`` adapter (ts_11), and prior-art
   consult with an injectable ``gh_runner``.
3. ``rsi_propose`` real behavioral coverage: ``mine_ops_dir``,
   ``classify_findings``, ``globs_overlap`` / ``find_glob_overlaps`` /
   ``enforce_disjoint_plan``, ``build_scars`` / ``triage_scars``, Bucket A
   immutable rails (exit 3), and wave guards / wave brief / self-test.
"""
from __future__ import annotations

import importlib
import json
import os
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent

for _p in (str(REPO_ROOT / "scripts"), str(REPO_ROOT)):
    if _p not in sys.path:
        sys.path.insert(0, _p)


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


# ===========================================================================
# 1. Cellular Decomposition & Facade Contracts (Both Monoliths)
# ===========================================================================


class TestCellularDecompositionAndFacadeContracts:
    def test_graveyard_graph_facade_and_cells_loc_budget(self) -> None:
        facade = REPO_ROOT / "scripts" / "graveyard_graph.py"
        cells_dir = REPO_ROOT / "fractalpus" / "graveyard_cells"
        assert facade.is_file()
        assert cells_dir.is_dir()

        assert _line_count(facade) < 450, f"graveyard_graph.py exceeded 450 LOC: {_line_count(facade)}"
        cell_files = sorted(cells_dir.glob("*.py"))
        assert len(cell_files) >= 5, "Expected cellular package decomposition under fractalpus/graveyard_cells/"
        for cell in cell_files:
            loc = _line_count(cell)
            assert loc <= 900, f"{cell.name} exceeded 900 LOC budget ({loc} LOC)"

    def test_rsi_propose_facade_and_cells_loc_budget(self) -> None:
        facade = REPO_ROOT / "scripts" / "rsi_propose.py"
        cells_dir = REPO_ROOT / "fractalpus" / "rsi_propose_cells"
        assert facade.is_file()
        assert cells_dir.is_dir()

        assert _line_count(facade) < 450, f"rsi_propose.py exceeded 450 LOC: {_line_count(facade)}"
        cell_files = sorted(cells_dir.glob("*.py"))
        assert len(cell_files) >= 5, "Expected cellular package decomposition under fractalpus/rsi_propose_cells/"
        for cell in cell_files:
            loc = _line_count(cell)
            assert loc <= 900, f"{cell.name} exceeded 900 LOC budget ({loc} LOC)"

    def test_module_alias_unification(self) -> None:
        scripts_dir = str(REPO_ROOT / "scripts")
        if scripts_dir not in sys.path:
            sys.path.insert(0, scripts_dir)

        gg_pkg = importlib.import_module("scripts.graveyard_graph")
        gg_bare = importlib.import_module("graveyard_graph")
        assert gg_pkg is gg_bare

        rp_pkg = importlib.import_module("scripts.rsi_propose")
        rp_bare = importlib.import_module("rsi_propose")
        assert rp_pkg is rp_bare

    def test_zero_pythonpath_cli_smokes(self) -> None:
        env = dict(os.environ)
        env["PYTHONPATH"] = ""

        res_gg = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "scripts" / "graveyard_graph.py"), "--help"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert res_gg.returncode == 0, f"graveyard_graph --help failed: {res_gg.stderr}"
        assert "usage:" in res_gg.stdout.lower()

        res_rp = subprocess.run(
            [sys.executable, "-B", str(REPO_ROOT / "scripts" / "rsi_propose.py"), "--self-test", "--summary"],
            cwd=str(REPO_ROOT),
            env=env,
            capture_output=True,
            text=True,
            timeout=60,
        )
        assert res_rp.returncode == 0, f"rsi_propose --self-test --summary failed: {res_rp.stderr}"
        payload = json.loads(res_rp.stdout.strip())
        assert payload.get("self_test") == "PASS"


# ===========================================================================
# 2. graveyard_graph Real Behavioral Coverage
# ===========================================================================


class TestGraveyardGraphBehavior:
    def test_scar_lifecycle_verified_and_unverified_and_mutations(self, tmp_path: Path) -> None:
        import scripts.graveyard_graph as gg

        # Deterministic fingerprint & scar_id derivation
        fp1 = gg.compute_scar_fingerprint(
            "manual",
            "timeout on subprocess lock",
            globs=["scripts/org_bus.py"],
            tools=["pytest"],
            symbols=["launch_one"],
        )
        fp2 = gg.compute_scar_fingerprint(
            "manual",
            "timeout on subprocess lock",
            globs=["scripts/org_bus.py"],
            tools=["pytest"],
            symbols=["launch_one"],
        )
        assert fp1 == fp2 and len(fp1) >= 12
        sid = gg.derive_scar_id(fp1)
        assert sid == gg.derive_scar_id(fp2) and sid.startswith("scar-")

        # Record verified scar with receipt
        verified = gg.record_graveyard_scar(
            tmp_path,
            summary="Subprocess lock deadlocked on Windows rename",
            trust_tier="receipt_verified",
            receipt_verified=True,
            falsifying_receipt="pytest tests/test_lock.py -> exit 1 (PermissionError)",
            owned_globs=["scripts/org_bus.py"],
            tags=["lock", "windows"],
            symptom_pattern="PermissionError during rename",
            do_instead="Use _atomic_write_text with retry under lock",
            trigger_matcher={
                "tools": ["pytest"],
                "globs": ["scripts/org_bus.py"],
                "tokens": ["permissionerror", "rename"],
            },
            severity="P0",
            source="manual",
        )
        scar_id = verified["id"]
        assert verified["trust_tier"] == "receipt_verified"
        assert verified["receipt_verified"] is True
        assert verified["antibody_state"] == "active"

        # Record unverified note -> does not become receipt_verified
        unverified = gg.record_graveyard_scar(
            tmp_path,
            summary="Speculative note without receipt",
            trust_tier="unverified_note",
            receipt_verified=False,
            owned_globs=["docs/notes.md"],
            tags=["note"],
        )
        assert unverified["trust_tier"] == "unverified_note"
        assert unverified["receipt_verified"] is False

        # Hit & prevented counters (append event records + verify materialized counts)
        hit_rec = gg.record_scar_hit(tmp_path, scar_id, reason="Seen in wave 2")
        assert hit_rec.get("event") == "hit"

        prev_rec = gg.record_scar_prevented(tmp_path, scar_id, reason="Blocked before push")
        assert prev_rec.get("event") == "prevented"

        mat = {s["id"]: s for s in gg._materialize_graveyard_scars(gg.resolve_graveyard_path(tmp_path))}
        assert int(mat[scar_id].get("hit_count", 0)) >= 2
        assert int(mat[scar_id].get("prevented_count", 0)) >= 1

        # Harden scar with a repro test path
        repro_test = tmp_path / "tests" / "test_repro_lock.py"
        repro_test.parent.mkdir(parents=True, exist_ok=True)
        repro_test.write_text("def test_ok():\n    assert True\n", encoding="utf-8")
        hardened = gg.harden_scar(tmp_path, scar_id, "tests/test_repro_lock.py")
        assert hardened.get("repro_test_path") == "tests/test_repro_lock.py"

        # Quarantine, supersede, expire on distinct scars
        s_quar = gg.record_graveyard_scar(
            tmp_path,
            summary="Flaky warning to quarantine",
            receipt_verified=True,
            falsifying_receipt="cmd exit 1",
            owned_globs=["scripts/a.py"],
        )
        q_res = gg.quarantine_graveyard_scar(tmp_path, s_quar["id"], reason="False positive flood", e_value=25.0)
        assert q_res.get("event") == "quarantine" or q_res.get("quarantined") is True
        mat_q = {s["id"]: s for s in gg._materialize_graveyard_scars(gg.resolve_graveyard_path(tmp_path))}
        assert mat_q[s_quar["id"]].get("quarantined") is True or mat_q[s_quar["id"]].get("antibody_state") == "quarantined"

        s_old = gg.record_graveyard_scar(
            tmp_path,
            summary="Legacy rule to supersede",
            receipt_verified=True,
            falsifying_receipt="cmd exit 1",
            owned_globs=["scripts/b.py"],
        )
        s_new = gg.record_graveyard_scar(
            tmp_path,
            summary="Replacement rule",
            receipt_verified=True,
            falsifying_receipt="cmd exit 1",
            owned_globs=["scripts/b.py"],
        )
        sup_res = gg.supersede_graveyard_scar(
            tmp_path,
            old_id=s_old["id"],
            superseded_by=s_new["id"],
            reason="Replaced by stronger rule",
        )
        assert sup_res.get("superseded_by") == s_new["id"]

        s_exp = gg.record_graveyard_scar(
            tmp_path,
            summary="Temporary workaround to expire",
            receipt_verified=True,
            falsifying_receipt="cmd exit 1",
            owned_globs=["scripts/c.py"],
        )
        exp_res = gg.expire_graveyard_scar(tmp_path, s_exp["id"], expiry_condition="fixed_in_v350", reason="Done")
        assert exp_res.get("valid_to") is not None or exp_res.get("antibody_state") == "expired"

        # Compact & migrate
        compact_res = gg.compact_graveyard(tmp_path)
        assert isinstance(compact_res, dict)
        assert compact_res.get("active_count", 0) >= 1 or compact_res.get("entries_after", 0) >= 1

        mig_res = gg.migrate_graveyard(tmp_path, to_version="2.0")
        assert isinstance(mig_res, dict)
        assert mig_res.get("to_version") == "2.0" or mig_res.get("migrated", 0) >= 0

    def test_index_compilation_launch_injection_and_recall(self, tmp_path: Path) -> None:
        import scripts.graveyard_graph as gg

        s_active = gg.record_graveyard_scar(
            tmp_path,
            summary="Always run ruff on fractalpus/graveyard_cells before commit",
            receipt_verified=True,
            falsifying_receipt="ruff check -> exit 1 (F401)",
            owned_globs=["fractalpus/graveyard_cells/**"],
            tags=["ruff", "graveyard"],
            symptom_pattern="F401 unused import",
            do_instead="Run ruff check before staging",
            trigger_matcher={
                "tools": ["ruff"],
                "globs": ["fractalpus/graveyard_cells/**"],
                "tokens": ["f401", "unused", "import"],
            },
            severity="P0",
        )
        s_quar = gg.record_graveyard_scar(
            tmp_path,
            summary="Quarantined scar must never appear in active query",
            receipt_verified=True,
            falsifying_receipt="exit 1",
            owned_globs=["fractalpus/graveyard_cells/**"],
            tags=["ruff"],
        )
        gg.quarantine_graveyard_scar(tmp_path, s_quar["id"], reason="noisy", e_value=30.0)

        s_exp = gg.record_graveyard_scar(
            tmp_path,
            summary="Expired scar must never appear in active query",
            receipt_verified=True,
            falsifying_receipt="exit 1",
            owned_globs=["fractalpus/graveyard_cells/**"],
            tags=["ruff"],
        )
        gg.expire_graveyard_scar(
            tmp_path,
            s_exp["id"],
            valid_to="2020-01-01T00:00:00Z",
            reason="old",
        )

        # Compile index and verify inverted lookup maps
        idx = gg.compile_graveyard_index(tmp_path)
        idx_path = gg.resolve_graveyard_index_path(tmp_path)
        assert idx_path.is_file()
        on_disk = json.loads(idx_path.read_text(encoding="utf-8"))
        for key in ("by_tool", "by_glob_prefix", "by_token"):
            assert key in idx and isinstance(idx[key], dict)
            assert key in on_disk and isinstance(on_disk[key], dict)
        assert "ruff" in idx["by_tool"]
        assert s_active["id"] in idx["by_tool"]["ruff"]

        # query_active_scars excludes quarantined & expired scars
        active = gg.query_active_scars(
            tmp_path,
            owned_globs=["fractalpus/graveyard_cells/scar_store.py"],
            tags=["ruff"],
            limit=5,
        )
        active_ids = [a["id"] for a in active]
        assert s_active["id"] in active_ids
        assert s_quar["id"] not in active_ids
        assert s_exp["id"] not in active_ids

        # format_scars_for_launch enforces max_scars & max_chars bounds
        formatted = gg.format_scars_for_launch(
            tmp_path,
            owned_globs=["fractalpus/graveyard_cells/scar_store.py"],
            tags=["ruff"],
            max_scars=1,
            max_chars=180,
        )
        assert formatted
        assert len(formatted) <= 180

        # query_graveyard_recall & render_graveyard_recall
        recall = gg.query_graveyard_recall(
            tmp_path,
            paths=["fractalpus/graveyard_cells/scar_store.py"],
            keywords=["ruff", "unused"],
        )
        assert isinstance(recall, dict)
        rendered = gg.render_graveyard_recall(recall, max_items=3, max_chars=500)
        assert isinstance(rendered, str)
        assert len(rendered) <= 500

    def test_file_lock_atomic_write_and_path_sandboxing(self, tmp_path: Path) -> None:
        import scripts.graveyard_graph as gg

        # Concurrent threads acquiring _graveyard_file_lock serialize cleanly
        lock_path = tmp_path / "graveyard.lock"
        shared_counter = {"inside": 0, "max_concurrent": 0, "done": 0}
        errors: list[BaseException] = []

        def _worker() -> None:
            try:
                for _ in range(4):
                    with gg._graveyard_file_lock(lock_path, timeout_s=5.0):
                        shared_counter["inside"] += 1
                        if shared_counter["inside"] > shared_counter["max_concurrent"]:
                            shared_counter["max_concurrent"] = shared_counter["inside"]
                        time.sleep(0.005)
                        shared_counter["inside"] -= 1
                        shared_counter["done"] += 1
            except BaseException as exc:
                errors.append(exc)

        threads = [threading.Thread(target=_worker) for _ in range(4)]
        for t in threads:
            t.start()
        for t in threads:
            t.join(timeout=15.0)

        assert not errors, f"Concurrent lock errors: {errors}"
        assert shared_counter["done"] == 16
        assert shared_counter["max_concurrent"] == 1

        # _atomic_write_text writes atomically with no temp debris
        target = tmp_path / "sub" / "state.txt"
        gg._atomic_write_text(target, "hello atomic world\n")
        assert target.read_text(encoding="utf-8") == "hello atomic world\n"
        leftovers = [p.name for p in target.parent.iterdir() if p.name != "state.txt"]
        assert leftovers == [], f"Unexpected temp debris left behind: {leftovers}"

        # _assert_within_dir allows inside paths and rejects traversal escapes
        safe = gg._assert_within_dir(tmp_path / "sub" / "state.txt", tmp_path)
        assert safe.resolve() == target.resolve()

        with pytest.raises(ValueError):
            gg._assert_within_dir(tmp_path / ".." / "outside.txt", tmp_path)

    def test_blackboard_compat_and_stigmergic_adapter(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        import scripts.graveyard_graph as gg

        bb_dir = tmp_path / ".ops" / "blackboard"

        # 1. Typed schema validation rejects invalid payload when strict_schema=True
        with pytest.raises(ValueError):
            gg.blackboard_post(
                scope="e5-lane",
                kind="contract",
                message="Invalid empty payload",
                payload={},
                strict_schema=True,
                blackboard_dir=str(bb_dir),
                cwd=tmp_path,
            )

        # 2. Normal post with StigmergicBoard mirroring active
        e1 = gg.blackboard_post(
            scope="e5-lane",
            kind="discovery",
            message="Split monolith cleanly",
            author="sniper-e5c",
            key="split-status",
            tags=["e5"],
            blackboard_dir=str(bb_dir),
            cwd=tmp_path,
            use_stigmergic=True,
        )
        assert e1["id"].startswith("bb-")
        assert (bb_dir / "e5-lane").is_dir()
        assert list((bb_dir / "e5-lane").glob("*.json")), "Legacy JSON file must be written"
        assert (bb_dir / ".stigmergy").exists(), "StigmergicBoard mirror directory should be created"

        # Verify canonical StigmergicBoard actually received the mirrored pheromone
        from fractalpus.stigmergic_board import StigmergicBoard

        sboard = StigmergicBoard(board_dir=bb_dir / ".stigmergy", repo_path=tmp_path)
        recalled = sboard.recall(prefix="e5-lane")
        assert any(p.pheromone_id == e1["id"] for p in recalled)

        # 3. Supersede e1 -> e2 via blackboard_post(supersedes=...)
        e2 = gg.blackboard_post(
            scope="e5-lane",
            kind="discovery",
            message="Updated monolith status",
            author="sniper-e5c",
            key="split-status",
            supersedes=e1["id"],
            blackboard_dir=str(bb_dir),
            cwd=tmp_path,
            use_stigmergic=True,
        )
        active_entries = gg.blackboard_read(
            scope="e5-lane",
            blackboard_dir=str(bb_dir),
            cwd=tmp_path,
        )
        assert [x["id"] for x in active_entries] == [e2["id"]]
        all_entries = gg.blackboard_read(
            scope="e5-lane",
            include_superseded=True,
            blackboard_dir=str(bb_dir),
            cwd=tmp_path,
        )
        assert {x["id"] for x in all_entries} == {e1["id"], e2["id"]}

        # 4. Atomic supersede rollback: if blackboard_supersede fails, new entry is rolled back
        def _boom(**_kwargs: Any) -> dict[str, Any]:
            raise RuntimeError("simulated supersede failure")

        monkeypatch.setattr(gg, "blackboard_supersede", _boom)
        with pytest.raises(RuntimeError, match="simulated supersede failure"):
            gg.blackboard_post(
                scope="e5-lane",
                kind="discovery",
                message="Should roll back",
                supersedes=e2["id"],
                blackboard_dir=str(bb_dir),
                cwd=tmp_path,
            )
        monkeypatch.undo()
        after_rollback = gg.blackboard_read(scope="e5-lane", blackboard_dir=str(bb_dir), cwd=tmp_path)
        assert [x["id"] for x in after_rollback] == [e2["id"]]

        # 5. Clean fallback when StigmergicBoard is unavailable or disabled
        e3 = gg.blackboard_post(
            scope="e5-fallback",
            kind="note",
            message="Disabled stigmergy still works",
            blackboard_dir=str(bb_dir),
            cwd=tmp_path,
            use_stigmergic=False,
        )
        monkeypatch.setitem(sys.modules, "fractalpus.stigmergic_board", None)
        e4 = gg.blackboard_post(
            scope="e5-fallback",
            kind="note",
            message="Unavailable stigmergy fails open cleanly",
            blackboard_dir=str(bb_dir),
            cwd=tmp_path,
            use_stigmergic=True,
        )
        fb_entries = gg.blackboard_read(scope="e5-fallback", blackboard_dir=str(bb_dir), cwd=tmp_path)
        assert {x["id"] for x in fb_entries} == {e3["id"], e4["id"]}

        # 6. Clear scope
        cleared = gg.blackboard_clear(scope="e5-fallback", blackboard_dir=str(bb_dir), cwd=tmp_path)
        assert cleared.get("cleared", 0) == 2
        assert gg.blackboard_read(scope="e5-fallback", blackboard_dir=str(bb_dir), cwd=tmp_path) == []

    def test_search_graveyard_and_consult_prior_art_with_injectable_gh_runner(self, tmp_path: Path) -> None:
        import scripts.graveyard_graph as gg

        gg.record_graveyard_scar(
            tmp_path,
            summary="Avoid blocking subprocess.run on detached daemon processes",
            receipt_verified=True,
            falsifying_receipt="pytest tests/test_daemon.py -> exit 1 (TimeoutExpired)",
            owned_globs=["scripts/org_bus.py"],
            tags=["subprocess", "daemon"],
        )
        gy_path = gg.resolve_graveyard_path(tmp_path)
        matches, warnings = gg.search_graveyard(gy_path, ["subprocess", "daemon"])
        assert not warnings
        assert len(matches) >= 1

        gh_calls: list[list[str]] = []

        def _fake_gh_runner(
            argv: list[str],
            *,
            timeout: int = 10,
            cwd: Path | None = None,
        ) -> tuple[int, str, str]:
            _ = (timeout, cwd)
            gh_calls.append(list(argv))
            if "pr" in argv:
                payload = [
                    {
                        "number": 901,
                        "title": "Fix subprocess daemon hang",
                        "state": "MERGED",
                        "url": "https://github.com/acme/repo/pull/901",
                    }
                ]
            else:
                payload = [
                    {
                        "number": 900,
                        "title": "Daemon subprocess timeout",
                        "state": "CLOSED",
                        "url": "https://github.com/acme/repo/issues/900",
                    }
                ]
            return 0, json.dumps(payload), ""

        result = gg.consult_prior_art(
            ["subprocess", "daemon"],
            repo_root=tmp_path,
            include_gh=True,
            gh_runner=_fake_gh_runner,
        )
        assert gh_calls, "Injectable gh_runner should have been invoked"
        assert not result.get("warnings"), f"Unexpected warnings: {result.get('warnings')}"
        matches_obj = result.get("matches") or {}
        assert matches_obj.get("graveyard"), "Expected local graveyard matches"
        assert matches_obj.get("issues") or matches_obj.get("prs"), "Expected GitHub matches from gh_runner"


# ===========================================================================
# 3. rsi_propose Real Behavioral Coverage
# ===========================================================================


class TestRsiProposeBehavior:
    def _build_synthetic_ops_dir(self, base: Path) -> Path:
        ops = base / ".ops"
        wave = ops / "wave_e5"
        (wave / "slot_serial").mkdir(parents=True)
        (wave / "slot_ok").mkdir(parents=True)

        # Registry / manifest with an anti-serial coordinator record (child_count=0, high steps)
        (wave / "l1_registry.json").write_text(
            json.dumps({
                "conversations": [
                    {
                        "conversation_id": "cid-l1-serial",
                        "slot": "l1_coordinator_serial",
                        "pcp_level": "L1",
                        "pcp_role": "coordinator",
                        "steps": 62,
                        "child_count": 0,
                        "wall_sec_wasted": 180.0,
                    },
                    {
                        "conversation_id": "cid-l2-ok",
                        "slot": "slot_ok",
                        "pcp_level": "L2",
                        "pcp_role": "builder",
                        "steps": 12,
                        "child_count": 2,
                    },
                ]
            }),
            encoding="utf-8",
        )

        # DONE.json with missing fields & unupdated issue
        (wave / "slot_serial" / "DONE.json").write_text(
            json.dumps({
                "slot": "slot_serial",
                "status": "stalled",
                "gh_issue_updated": False,
                "mast_code": "FM-2.3",
            }),
            encoding="utf-8",
        )
        (wave / "slot_ok" / "DONE.json").write_text(
            json.dumps({
                "slot": "slot_ok",
                "status": "completed",
                "conversation_id": "cid-l2-ok",
                "deliverable_path": "wave_e5/slot_ok/deliverable.md",
                "completed_utc": "2026-12-25T10:00:00Z",
                "gh_issue_updated": True,
                "pcp_level": "L2",
                "pcp_role": "builder",
                "model": "test-model",
            }),
            encoding="utf-8",
        )

        # Hook telemetry JSONL
        (wave / "hook_telemetry.jsonl").write_text(
            "\n".join([
                json.dumps({"hook": "fractal_topology_guard", "decision": "block", "false_positive": True}),
                json.dumps({"hook": "guard_universal_safety", "decision": "allow"}),
            ]) + "\n",
            encoding="utf-8",
        )

        # Transcript with repeated error & explicit MAST code FM-3.2
        (wave / "transcript.jsonl").write_text(
            "\n".join([
                json.dumps({"content": "FM-3.2 Error: timeout waiting for child manifest"}),
                json.dumps({"content": "FM-3.2 Error: timeout waiting for child manifest"}),
                json.dumps({"content": "Task stalled while polling worker"}),
            ]) + "\n",
            encoding="utf-8",
        )
        return ops

    def test_mine_ops_dir_and_classify_findings(self, tmp_path: Path) -> None:
        import scripts.rsi_propose as rp

        ops_dir = self._build_synthetic_ops_dir(tmp_path)
        mined = rp.mine_ops_dir(ops_dir)

        assert mined["events"], "mine_ops_dir must extract structured events"
        stats = mined["artifact_stats"]
        assert stats["done_files"] == 2
        assert stats["registry_or_manifest_files"] >= 1
        assert stats["hook_telemetry_files"] >= 1
        assert stats["transcript_files"] >= 1

        categories = {e["category"] for e in mined["events"]}
        mast_codes = {e["mast_code"] for e in mined["events"]}
        assert "ANTI_SERIAL_BOTTLENECK" in categories
        assert "STEP_BUDGET_BLOWUP" in categories
        assert mast_codes and mast_codes <= set(rp.MAST_CODES)
        assert len(mast_codes) >= 3

        classified = rp.classify_findings(mined, min_frequency=1)
        findings = classified["findings"]
        assert findings, "classify_findings must produce ranked findings"
        for f in findings:
            assert f["mast_code"] in rp.MAST_CODES
            assert f["category"]
            assert int(f["frequency"]) >= 1
        # Verify prioritized ordering (higher severity / frequency first)
        rank_keys = [rp._finding_rank_key(f) for f in findings]
        assert rank_keys == sorted(rank_keys)

    def test_glob_overlap_enforce_disjoint_plan_and_scar_triage(self, tmp_path: Path) -> None:
        import scripts.rsi_propose as rp

        # Overlapping globs
        assert rp.globs_overlap("scripts/*.py", "scripts/rsi_propose.py") is True
        assert rp.globs_overlap("fractalpus/**", "fractalpus/rsi_propose_cells/ops_miner.py") is True
        assert rp.globs_overlap("scripts/", "scripts/a/b.py") is True

        # Disjoint globs
        assert rp.globs_overlap("scripts/*.py", "tests/*.py") is False
        assert rp.globs_overlap("docs/*.md", "docs/*.json") is False
        assert rp.globs_overlap("fractalpus/graveyard_cells/**", "fractalpus/rsi_propose_cells/**") is False

        overlaps = rp.find_glob_overlaps([
            ("lane-a", ["scripts/**"]),
            ("lane-b", ["scripts/rsi_propose.py"]),
            ("lane-c", ["tests/test_other.py"]),
        ])
        assert len(overlaps) == 1
        assert overlaps[0]["item_a"] == "lane-a" and overlaps[0]["item_b"] == "lane-b"

        # enforce_disjoint_plan resolves conflicting multi-lane globs to zero overlaps
        dirty_plan = {
            "epics": [
                {
                    "key": "epic-1",
                    "owned_globs": ["scripts/**"],
                    "sub_issues": [
                        {"key": "sub-1", "owned_globs": ["scripts/*.py"]},
                        {"key": "sub-2", "owned_globs": ["scripts/rsi_propose.py"]},
                    ],
                },
                {
                    "key": "epic-2",
                    "owned_globs": ["scripts/graveyard_graph.py"],
                    "sub_issues": [
                        {"key": "sub-3", "owned_globs": ["scripts/rsi_*.py"]},
                    ],
                },
            ]
        }
        repaired = rp.enforce_disjoint_plan(dirty_plan)
        assert repaired["disjointness_verified"] is True

        epic_pairs = [(ep["key"], ep["owned_globs"]) for ep in repaired["epics"]]
        sub_pairs = [
            (sub["key"], sub["owned_globs"])
            for ep in repaired["epics"]
            for sub in ep["sub_issues"]
        ]
        assert rp.find_glob_overlaps(epic_pairs) == []
        assert rp.find_glob_overlaps(sub_pairs) == []

        # build_scars & triage_scars
        sample_findings = [
            {
                "category": "HOOK_FALSE_POSITIVE",
                "mast_code": "FM-2.1",
                "signature": "hook-fp-alpha",
                "title": "False positive on hook",
                "severity": "P0",
                "frequency": 3,
                "receipts": ["hook_telemetry.jsonl:1"],
            },
            {
                "category": "STALL_OR_REPEATED_ERROR",
                "mast_code": "FM-3.2",
                "signature": "stall-beta",
                "title": "Worker stalled",
                "severity": "P2",
                "frequency": 1,
                "receipts": ["transcript.jsonl:3"],
            },
        ]
        scars = rp.build_scars(sample_findings)
        assert len(scars) == 2
        for s in scars:
            assert s["valid_to"] is None
            assert s["mast_code"] in rp.MAST_CODES

        triaged = rp.triage_scars(
            scars + [dict(scars[0])],  # duplicate entry to test dedup & frequency merge
            ledger_path=tmp_path / "routing_ledger.jsonl",
            live=False,
        )
        assert len(triaged) == 2
        # Highest ROI (P0 with merged frequency 6) must rank first
        assert triaged[0]["roi_score"] > triaged[1]["roi_score"]
        assert triaged[0]["frequency"] == 6

    def test_bucket_a_immutable_rails_fail_closed(self, tmp_path: Path) -> None:
        import scripts.rsi_propose as rp

        assert rp.IMMUTABLE_RAIL_EXIT_CODE == 3

        # Immutable safety surfaces must fail closed with ImmutableRailViolation
        for protected in ("hooks/guard_universal_safety.py", "fractalpus/rsi/immutable_rails.py"):
            bad_report = {
                "plan": {
                    "epics": [
                        {
                            "key": "epic-bad",
                            "owned_globs": [protected],
                            "sub_issues": [],
                        }
                    ]
                }
            }
            with pytest.raises(rp.ImmutableRailViolation):
                rp._validate_proposal_immutable_rails(bad_report, repo_root=REPO_ROOT, ops_dir=tmp_path)

        # Ordinary non-immutable paths must pass cleanly
        good_report = {
            "plan": {
                "epics": [
                    {
                        "key": "epic-safe",
                        "owned_globs": ["docs/example.md"],
                        "sub_issues": [
                            {
                                "key": "sub-safe",
                                "owned_globs": ["fractalpus/rsi_propose_cells/ops_miner.py"],
                            }
                        ],
                    }
                ]
            }
        }
        rp._validate_proposal_immutable_rails(good_report, repo_root=REPO_ROOT, ops_dir=tmp_path)

    def test_wave_guards_vitals_brief_report_and_self_test(self, tmp_path: Path) -> None:
        import scripts.rsi_propose as rp

        # compile_wave_guards & run_wave_guards
        guards = rp.compile_wave_guards(repo_root=REPO_ROOT)
        assert len(guards) >= 3
        guard_ids = {g["guard_id"] for g in guards}
        assert "guard_no_coordinator_serial_churn" in guard_ids

        # Clean wave passes
        clean_wave = {
            "records": [
                {
                    "conversation_id": "cid-l1",
                    "pcp_level": "L1",
                    "pcp_role": "coordinator",
                    "steps": 14,
                    "child_count": 3,
                },
                {
                    "conversation_id": "cid-l3",
                    "pcp_level": "L3",
                    "pcp_role": "builder",
                    "steps": 18,
                    "l3_subagents_count": 2,
                },
            ]
        }
        clean_res = rp.run_wave_guards(clean_wave, guards=guards, repo_root=REPO_ROOT)
        assert clean_res["passed"] is True
        assert clean_res["guards_evaluated"] >= 1

        # Anti-serial coordinator wave fails guard_no_coordinator_serial_churn
        bad_wave = {
            "records": [
                {
                    "conversation_id": "cid-bad-l1",
                    "pcp_level": "L1",
                    "pcp_role": "coordinator",
                    "steps": 55,
                    "child_count": 0,
                }
            ]
        }
        bad_res = rp.run_wave_guards(bad_wave, guards=guards, repo_root=REPO_ROOT)
        assert bad_res["passed"] is False
        assert bad_res["violations"]

        # get_compiled_guards_vitals
        vitals = rp.get_compiled_guards_vitals(repo_root=tmp_path)
        assert vitals["status"] == "healthy"
        assert vitals["active_count"] >= 1
        assert vitals["wave_guards_count"] >= 3

        # Full pipeline: generate_report -> build_wave_plan -> render_markdown_brief
        ops_dir = self._build_synthetic_ops_dir(tmp_path)
        report = rp.generate_report(ops_dir, min_frequency=1, repo="acme/fractalpus")
        assert report["disjointness"]["verified"] is True
        assert report["summary"]["total_raw_events"] >= 1

        plan = rp.build_wave_plan(report["findings"], repo="acme/fractalpus", source_ops_dir=".ops")
        assert plan["disjointness_verified"] is True

        md = rp.render_markdown_brief(report)
        assert "# Post-Wave RSI Proposal Brief" in md
        assert "MAST Failure Breakdown" in md
        assert "Proposed Disjoint Next-Wave Plan" in md

        # Built-in self-test
        st = rp.run_self_test()
        assert st["self_test"] == "PASS"
        assert st["epic_count"] >= 1
