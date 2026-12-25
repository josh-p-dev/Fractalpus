"""Regression tests for org_bus cmd_retire manifest scoping and live gear/CoDel/AIMD/USL policy."""
from __future__ import annotations

import argparse
import json
import pathlib
import sys
from typing import Any

import pytest

_REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_REPO_ROOT))
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import scripts.org_bus as org_bus


def _make_retire_args(
    *,
    manifest: pathlib.Path | None = None,
    shifts_dir: pathlib.Path,
    repo_root: pathlib.Path,
    all_completed: bool = True,
    dry_run: bool = False,
) -> argparse.Namespace:
    return argparse.Namespace(
        conversation_id="",
        manifest=str(manifest) if manifest is not None else "",
        slot="",
        all_completed=all_completed,
        shifts_dir=str(shifts_dir),
        repo_root=str(repo_root),
        ops_dir=str(repo_root / ".ops"),
        wave_id="",
        archive=True,
        recursive=True,
        prefix="[SHIFT-ENDED]",
        dry_run=dry_run,
        rollback_budget=False,
        actual_usd=None,
    )


def _write_shift_card(shifts_dir: pathlib.Path, cid: str, *, slot: str, status: str = "completed") -> None:
    shifts_dir.mkdir(parents=True, exist_ok=True)
    card = {
        "conversation_id": cid,
        "slot": slot,
        "status": status,
        "title": f"[SHIFT-ENDED] {slot}" if status == "completed" else slot,
        "completed": status == "completed",
        "retired": False,
        "active": True,
    }
    (shifts_dir / f"{slot}.json").write_text(json.dumps(card), encoding="utf-8")


class TestBusRetireScopeLeak:
    """BUS_RETIRE_SCOPE_LEAK regressions for cmd_retire --all-completed --manifest."""

    def test_all_completed_manifest_retires_only_in_manifest_including_case_whitespace(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        shifts_dir = tmp_path / "shifts"
        cid_in = "11111111-1111-4111-8111-111111111111"
        cid_in_mixed = "aaaaaaaa-bbbb-4ccc-8ddd-eeeeeeeeeeee"
        cid_sibling = "22222222-2222-4222-8222-222222222222"

        _write_shift_card(shifts_dir, cid_in, slot="in-one")
        _write_shift_card(shifts_dir, cid_in_mixed, slot="in-two")
        _write_shift_card(shifts_dir, cid_sibling, slot="sibling-untouched")

        manifest = tmp_path / "manifest.json"
        manifest.write_text(
            json.dumps(
                {
                    "conversations": [
                        {"slot": "in-one", "conversation_id": f"  {cid_in}  "},
                        {"slot": "in-two", "conversation_id": f" {cid_in_mixed.upper()} "},
                    ]
                }
            ),
            encoding="utf-8",
        )

        retired: list[str] = []

        def _fake_retire(target_cid: str, **kwargs: Any) -> dict[str, Any]:
            retired.append(target_cid)
            return {"ok": True, "conversation_id": target_cid, "descendant_errors": []}

        monkeypatch.setattr(org_bus, "retire_conversation_tree", _fake_retire)
        monkeypatch.setattr(org_bus, "call_cs", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("live RPC forbidden")))
        monkeypatch.setattr(org_bus, "_run_post_retire_hooks", lambda **kw: {"ok": True})

        rc = org_bus.cmd_retire(_make_retire_args(manifest=manifest, shifts_dir=shifts_dir, repo_root=tmp_path))
        out = json.loads(capsys.readouterr().out)

        assert rc == 0
        assert out["selected_count"] == 2
        assert out["retired_count"] == 2
        assert set(retired) == {cid_in, cid_in_mixed}
        assert cid_sibling not in retired

    @pytest.mark.parametrize(
        "manifest_payload",
        [
            {"conversations": []},
            {"conversations": [{"slot": "blank-1", "conversation_id": ""}, {"slot": "blank-2", "cid": "   "}]},
        ],
    )
    def test_all_completed_empty_or_blank_manifest_never_sweeps_siblings(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
        manifest_payload: dict[str, Any],
    ) -> None:
        shifts_dir = tmp_path / "shifts"
        cid_sibling_a = "33333333-3333-4333-8333-333333333333"
        cid_sibling_b = "44444444-4444-4444-8444-444444444444"
        _write_shift_card(shifts_dir, cid_sibling_a, slot="sib-a")
        _write_shift_card(shifts_dir, cid_sibling_b, slot="sib-b")

        manifest = tmp_path / "empty_manifest.json"
        manifest.write_text(json.dumps(manifest_payload), encoding="utf-8")

        retired: list[str] = []

        def _fake_retire(target_cid: str, **kwargs: Any) -> dict[str, Any]:
            retired.append(target_cid)
            return {"ok": True, "conversation_id": target_cid}

        monkeypatch.setattr(org_bus, "retire_conversation_tree", _fake_retire)
        monkeypatch.setattr(org_bus, "call_cs", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("live RPC forbidden")))
        monkeypatch.setattr(org_bus, "_run_post_retire_hooks", lambda **kw: {"ok": True})

        rc = org_bus.cmd_retire(_make_retire_args(manifest=manifest, shifts_dir=shifts_dir, repo_root=tmp_path))
        out = json.loads(capsys.readouterr().out)

        assert rc == 0
        assert out["selected_count"] == 0
        assert out["retired_count"] == 0
        assert retired == []

    def test_all_completed_dry_run_with_manifest_selects_only_in_manifest(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
        capsys: pytest.CaptureFixture[str],
    ) -> None:
        shifts_dir = tmp_path / "shifts"
        cid_in = "55555555-5555-4555-8555-555555555555"
        cid_out = "66666666-6666-4666-8666-666666666666"
        _write_shift_card(shifts_dir, cid_in, slot="in-slot")
        _write_shift_card(shifts_dir, cid_out, slot="out-slot")

        manifest = tmp_path / "manifest.json"
        manifest.write_text(
            json.dumps({"conversations": [{"slot": "in-slot", "conversation_id": cid_in}]}),
            encoding="utf-8",
        )

        monkeypatch.setattr(
            org_bus,
            "retire_conversation_tree",
            lambda *a, **kw: (_ for _ in ()).throw(AssertionError("dry-run must not retire")),
        )
        monkeypatch.setattr(org_bus, "call_cs", lambda *a, **kw: (_ for _ in ()).throw(AssertionError("live RPC forbidden")))

        rc = org_bus.cmd_retire(
            _make_retire_args(manifest=manifest, shifts_dir=shifts_dir, repo_root=tmp_path, dry_run=True)
        )
        out = json.loads(capsys.readouterr().out)

        assert rc == 0
        assert out["dry_run"] is True
        assert out["selected_count"] == 1
        assert out["retired_count"] == 0
        assert [lane["conversation_id"] for lane in out["lanes"]] == [cid_in]


class TestRouteModelLiveDispatchPolicy:
    """P3A-03 regressions for live CoDel + AIMD + USL state in route_model_for_role."""

    def setup_method(self) -> None:
        org_bus.reset_dispatch_policy_state()

    def teardown_method(self) -> None:
        org_bus.reset_dispatch_policy_state()

    def test_reset_dispatch_policy_state_clears_detectors_and_last_policy(self) -> None:
        org_bus._CODEL_DETECTORS["dummy"] = object()  # type: ignore[assignment]
        org_bus._LAST_DISPATCH_POLICY["gear"] = "eco"

        org_bus.reset_dispatch_policy_state()

        assert org_bus._CODEL_DETECTORS == {}
        assert org_bus._LAST_DISPATCH_POLICY == {}
        assert org_bus.get_last_dispatch_policy() == {}

    def test_codel_standing_queue_persists_and_triggers_aimd_decrease(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(org_bus, "validate_child_model", lambda model, allow_l0=False, cwd=None: model)

        # First call above target (180s) starts the standing queue timer; not yet dropping.
        m1 = org_bus.route_model_for_role(
            "l2",
            "builder",
            cwd=tmp_path,
            slot="slot-codel",
            sojourn_time_s=240.0,
            now_s=100.0,
            current_concurrency=6,
        )
        p1 = org_bus.get_last_dispatch_policy()
        assert isinstance(m1, str) and m1
        assert p1["codel_drop"] is False
        for key in ("gear", "codel_drop", "usl_alpha", "usl_beta", "n_peak", "recommended_concurrency"):
            assert key in p1

        # Second call above target well after interval_s (600s) triggers CoDel drop and AIMD decrease.
        m2 = org_bus.route_model_for_role(
            "l2",
            "builder",
            cwd=tmp_path,
            slot="slot-codel",
            sojourn_time_s=240.0,
            now_s=800.0,
            current_concurrency=6,
        )
        p2 = org_bus.get_last_dispatch_policy()
        assert isinstance(m2, str) and m2
        assert p2["codel_drop"] is True
        assert p2["recommended_concurrency"] < 6

    def test_usl_alpha_beta_respond_to_runtime_parameters(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setattr(org_bus, "validate_child_model", lambda model, allow_l0=False, cwd=None: model)

        org_bus.route_model_for_role(
            "l2",
            "builder",
            cwd=tmp_path,
            slot="slot-usl-low",
            sojourn_time_s=0.1,
            now_s=10.0,
            current_concurrency=2,
            active_children=1,
            queue_depth=0,
            error_ratio=0.0,
        )
        low = org_bus.get_last_dispatch_policy()

        org_bus.route_model_for_role(
            "l2",
            "builder",
            cwd=tmp_path,
            slot="slot-usl-high",
            sojourn_time_s=0.1,
            now_s=10.0,
            current_concurrency=4,
            active_children=8,
            queue_depth=12,
            error_ratio=0.4,
        )
        high = org_bus.get_last_dispatch_policy()

        assert (high["usl_alpha"], high["usl_beta"]) != (low["usl_alpha"], low["usl_beta"])
        assert (high["usl_alpha"], high["usl_beta"]) != (0.05, 0.01)

    def test_explicit_and_role_overrides_precedence_preserved(
        self,
        tmp_path: pathlib.Path,
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        cfg_dir = tmp_path / ".ops"
        cfg_dir.mkdir(parents=True, exist_ok=True)
        (cfg_dir / "fractalpus.json").write_text(
            json.dumps({"models": {"role_overrides": {"skeptic": "gemini-helium-medium"}}}),
            encoding="utf-8",
        )
        monkeypatch.setattr(org_bus, "validate_child_model", lambda model, allow_l0=False, cwd=None: model)

        ov_model = org_bus.route_model_for_role("l2", "skeptic", cwd=tmp_path)
        assert isinstance(ov_model, str)
        assert "helium-medium" in ov_model

        exp_model = org_bus.route_model_for_role(
            "l2",
            "skeptic",
            explicit="gemini-helium-low",
            cwd=tmp_path,
        )
        assert isinstance(exp_model, str)
        assert "helium-low" in exp_model


def test_selection_receipt_v1_import_smoke() -> None:
    assert hasattr(org_bus, "SelectionReceiptV1")
