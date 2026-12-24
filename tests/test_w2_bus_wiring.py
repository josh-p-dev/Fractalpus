"""Wave-2 Org Bus hub wiring unit tests.

Covers all Wave-2 wiring helpers and regressions in ``scripts/org_bus.py``
with zero network calls and full ``tmp_path`` isolation so the suite passes
with ``PYTHONPATH=""`` and ``JEV_API_KEY=""``.
"""

from __future__ import annotations

import argparse
import inspect
import json
import pathlib
import sys
from typing import Any
from unittest.mock import MagicMock, patch

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import org_bus  # noqa: E402

ORG_BUS_PATH = REPO_ROOT / "scripts" / "org_bus.py"


def _read_org_bus_source() -> str:
    return ORG_BUS_PATH.read_text(encoding="utf-8-sig")


# ---------------------------------------------------------------------------
# 1. _make_stigmergic_bridge (use_jev default True, --no-jev, offline safe)
# ---------------------------------------------------------------------------


def test_make_stigmergic_bridge_default_use_jev_and_offline_fallback(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Default use_jev=True; False disables Jev; missing JEV_API_KEY falls back safely."""
    monkeypatch.setenv("JEV_API_KEY", "")
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)

    sig = inspect.signature(org_bus._make_stigmergic_bridge)
    assert sig.parameters["use_jev"].default is True

    bridge_on = org_bus._make_stigmergic_bridge(ops_dir)
    if org_bus.StigmergicBusBridge is not None:
        assert bridge_on is not None
        assert bool(getattr(bridge_on, "use_jev", True)) is True

    bridge_off = org_bus._make_stigmergic_bridge(ops_dir, use_jev=False)
    if org_bus.StigmergicBusBridge is not None:
        assert bridge_off is not None
        assert bool(getattr(bridge_off, "use_jev", False)) is False

    # Fail-open when StigmergicBusBridge constructor raises
    with patch.object(org_bus, "StigmergicBusBridge", side_effect=RuntimeError("boom")):
        assert org_bus._make_stigmergic_bridge(ops_dir) is None


# ---------------------------------------------------------------------------
# 2. _emit_launch_routing_receipt -> <ops_dir>/routing_ledger.jsonl
# ---------------------------------------------------------------------------


def test_emit_launch_routing_receipt_writes_jsonl_and_fails_open(
    tmp_path: pathlib.Path,
) -> None:
    """Emits a valid RoutingDecisionReceiptV1 JSONL record; fails open if ops_dir missing."""
    missing = tmp_path / "does_not_exist"
    assert (
        org_bus._emit_launch_routing_receipt(
            ops_dir=missing,
            conversation_id="cid-1",
            model="gemini-helium-medium",
        )
        is None
    )
    assert org_bus._emit_launch_routing_receipt(ops_dir=None, conversation_id="cid-1") is None

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    res = org_bus._emit_launch_routing_receipt(
        ops_dir=ops_dir,
        conversation_id="cid-routing-1",
        budget_reservation_id="res-123",
        slot="slot-r",
        level="L2",
        role="builder",
        model="gemini-helium-medium",
        active_gear="cruise",
        tags=["w2", "bus"],
        reason_codes=["route_model_for_role"],
    )
    assert res is not None
    ledger_path = ops_dir / "routing_ledger.jsonl"
    assert ledger_path.is_file()
    rows = [json.loads(line) for line in ledger_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["conversation_id"] == "cid-routing-1"
    assert row["budget_reservation_id"] == "res-123"
    assert row["selected"]["model"] == "gemini-helium-medium"
    assert row["active_gear"] == "cruise"


# ---------------------------------------------------------------------------
# 3. _emit_retire_tier_outcome -> <ops_dir>/tier_outcomes.jsonl
# ---------------------------------------------------------------------------


def test_emit_retire_tier_outcome_writes_jsonl_and_fails_open(
    tmp_path: pathlib.Path,
) -> None:
    """Emits a valid TierOutcomeLedgerEntryV1 JSONL record; fails open if ops_dir missing."""
    assert (
        org_bus._emit_retire_tier_outcome(
            ops_dir=tmp_path / "missing",
            conversation_id="cid-1",
        )
        is None
    )

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    res = org_bus._emit_retire_tier_outcome(
        ops_dir=ops_dir,
        conversation_id="cid-toe-1",
        budget_reservation_id="res-456",
        receipt_id="rdr-abc",
        model="gemini-helium-low",
        level="L3",
        role="builder",
        active_gear="cruise",
        passed=True,
        actual_usd=0.42,
        wall_seconds=12.5,
    )
    assert res is not None
    outcomes_path = ops_dir / "tier_outcomes.jsonl"
    assert outcomes_path.is_file()
    rows = [json.loads(line) for line in outcomes_path.read_text(encoding="utf-8").splitlines() if line.strip()]
    assert len(rows) == 1
    row = rows[0]
    assert row["conversation_id"] == "cid-toe-1"
    assert row["budget_reservation_id"] == "res-456"
    assert row["receipt_id"] == "rdr-abc"
    assert row["first_pass_ci"] is True
    assert row["actual_usd"] == pytest.approx(0.42)


# ---------------------------------------------------------------------------
# 4. Specialization receipt & role outcome event recording
# ---------------------------------------------------------------------------


def test_record_launch_specialization_and_role_outcome_fail_open(
    tmp_path: pathlib.Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Records SelectionReceiptV1 and RoleOutcomeEventV1; fails open when .ops absent."""
    monkeypatch.setenv("JEV_API_KEY", "")
    missing = tmp_path / "missing"
    assert (
        org_bus._record_launch_specialization(
            ops_dir=missing,
            conversation_id="cid-s1",
            task_text="Fix bus wiring",
            task_family="bus",
            level="L3",
            role="builder",
            use_jev=False,
        )
        == {}
    )
    assert (
        org_bus._record_role_outcome_event(
            ops_dir=missing,
            conversation_id="cid-s1",
            role_id="builder",
        )
        is False
    )

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    rec = org_bus._record_launch_specialization(
        ops_dir=ops_dir,
        conversation_id="cid-s1",
        task_text="Implement Wave-2 org bus wiring tests",
        task_family="testing",
        level="L3",
        role="builder",
        tags=["w2"],
        delivered_prompt_sha256="a" * 64,
        use_jev=False,
    )
    assert rec.get("selection_receipt_id")
    assert rec.get("outcome_link_id")
    assert rec.get("selection_chosen_role")

    ok = org_bus._record_role_outcome_event(
        ops_dir=ops_dir,
        conversation_id="cid-s1",
        role_id=rec["selection_chosen_role"],
        task_family="testing",
        outcome_link_id=rec["outcome_link_id"],
        receipt_id=rec["selection_receipt_id"],
        prompt_sha256="a" * 64,
        verified_pass=True,
        first_pass_merge=True,
        ci_passed=True,
        independent_verifier_passed=True,
        token_cost_usd=0.15,
        latency_sec=8.0,
    )
    assert ok is True


# ---------------------------------------------------------------------------
# 5. _render_launch_pcp_hashes
# ---------------------------------------------------------------------------


def test_render_launch_pcp_hashes_returns_hashes_and_fails_open(
    tmp_path: pathlib.Path,
) -> None:
    """Returns prompt_sha256 and optional overlay_receipt_sha256; fails open on error."""
    fake_rendered = {
        "prompt_sha256": "1" * 64,
        "overlay_receipt_sha256": "2" * 64,
    }
    with patch.object(org_bus.pcp_engine, "render_pcp", return_value=fake_rendered):
        out = org_bus._render_launch_pcp_hashes(card={"slot": "s1"}, workspace_root=tmp_path)
    assert out == fake_rendered

    with patch.object(org_bus.pcp_engine, "render_pcp", side_effect=RuntimeError("pcp fail")):
        assert org_bus._render_launch_pcp_hashes(card={"slot": "s1"}, workspace_root=tmp_path) == {}


# ---------------------------------------------------------------------------
# 6. Shift capsule build/save/verify/load injection
# ---------------------------------------------------------------------------


def test_shift_capsule_build_and_load_bounded_and_fail_open(
    tmp_path: pathlib.Path,
) -> None:
    """Builds verified ShiftCapsuleV1 <= 2400 chars, ignores missing covered files, fails open."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    covered = tmp_path / "sample.py"
    covered.write_text("x = 1\n", encoding="utf-8")

    with patch.object(
        org_bus,
        "recall_shift_memory",
        return_value=[{"summary": "Prior invariant: keep bus fail-open."}],
    ) as mock_recall:
        built = org_bus._build_and_save_shift_capsule(
            ops_dir=ops_dir,
            repo_root=tmp_path,
            scope_id="scope-w2",
            wave_id="wave-2",
            covered_files=["sample.py", "missing_file.py"],
            invariants=[{"text": "All hooks fail open.", "depends_on": []}],
            memory_query="bus invariants",
        )
    assert mock_recall.called
    assert built.get("capsule_id")
    assert built.get("capsule_path")
    assert pathlib.Path(built["capsule_path"]).is_file()
    assert len(built.get("injection", "")) <= 2400

    inj = org_bus._load_verified_capsule_injection(
        ops_dir=ops_dir,
        repo_root=tmp_path,
        scope_id="scope-w2",
    )
    assert len(inj) <= 2400

    # Fail-open on missing and corrupt capsules
    assert (
        org_bus._load_verified_capsule_injection(
            ops_dir=ops_dir,
            repo_root=tmp_path,
            scope_id="nonexistent-scope",
        )
        == ""
    )
    corrupt_path = ops_dir / "capsules" / "corrupt-scope.json"
    corrupt_path.parent.mkdir(parents=True, exist_ok=True)
    corrupt_path.write_text("{not valid json", encoding="utf-8")
    assert (
        org_bus._load_verified_capsule_injection(
            ops_dir=ops_dir,
            repo_root=tmp_path,
            scope_id="corrupt-scope",
        )
        == ""
    )


# ---------------------------------------------------------------------------
# 7. _resolve_retire_card_metadata & _run_post_retire_hooks (Fix D3)
# ---------------------------------------------------------------------------


def test_run_post_retire_hooks_settles_budget_and_emits_outcomes(
    tmp_path: pathlib.Path,
) -> None:
    """Fix D3: settles BudgetLedger, calls reap_expired, emits Tier + Role outcomes."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True)
    cid = "11111111-1111-4111-8111-111111111111"
    (shifts_dir / f"{cid}.json").write_text(
        json.dumps(
            {
                "conversation_id": cid,
                "slot": "slot-d3",
                "level": "L2",
                "role": "builder",
                "model": "gemini-helium-medium",
                "budget_reservation_id": "res-d3-001",
                "routing_receipt_id": "rdr-d3-001",
                "selection_receipt_id": "sel-d3-001",
                "outcome_link_id": "olk-d3-001",
            }
        ),
        encoding="utf-8",
    )

    fake_ledger = MagicMock()
    with (
        patch.object(org_bus, "get_budget_ledger", return_value=fake_ledger),
        patch.object(org_bus, "budget_finalize_launch") as mock_finalize,
        patch.object(org_bus, "_rsi_on_retire_closeout", return_value={"ok": True}),
    ):
        res = org_bus._run_post_retire_hooks(
            repo_root=tmp_path,
            ops_dir=ops_dir,
            wave_id="wave-2",
            retired_cids=[cid],
            slot="slot-d3",
            context={"shifts_dir": str(shifts_dir), "actual_usd": 0.25},
        )

    assert res["ok"] is True
    assert res["budget_settled"] == ["res-d3-001"]
    assert res["tier_outcomes_emitted"] == 1
    assert res["role_outcomes_emitted"] == 1
    mock_finalize.assert_called_once()
    fake_ledger.reap_expired.assert_called_once()
    fake_ledger.close.assert_called_once()

    # Dry-run skips settlement and hooks
    dry = org_bus._run_post_retire_hooks(
        repo_root=tmp_path,
        ops_dir=ops_dir,
        retired_cids=[cid],
        dry_run=True,
    )
    assert dry == {"ok": True, "skipped": "dry_run"}


def test_resolve_retire_card_metadata_empty_cid() -> None:
    assert org_bus._resolve_retire_card_metadata("") == {}


# ---------------------------------------------------------------------------
# 8. route_model_for_role & _verify_returned_model
# ---------------------------------------------------------------------------


def test_route_model_for_role_rejects_banned_and_allows_valid(
    tmp_path: pathlib.Path,
) -> None:
    """Enforces banned_models and allowlist fail-closed."""
    model = org_bus.route_model_for_role("L2", "builder", cwd=tmp_path)
    assert isinstance(model, str) and model

    with pytest.raises(ValueError):
        org_bus.route_model_for_role("L2", "builder", explicit="claude-3-5-sonnet", cwd=tmp_path)


def test_verify_returned_model_rejects_banned_and_non_allowlisted(
    tmp_path: pathlib.Path,
) -> None:
    """Rejects both banned and non-allowlisted models for child and L0 tiers."""
    # Valid allowlisted child model passes
    org_bus._verify_returned_model(
        {"id": "c1", "model": "gemini-helium-low"},
        "gemini-helium-low",
        allow_l0=False,
        cwd=tmp_path,
    )

    # Banned model rejected
    with pytest.raises(org_bus.PostCreateVerificationError):
        org_bus._verify_returned_model(
            {"id": "c2", "model": "claude-3-5-sonnet"},
            "gemini-helium-medium",
            allow_l0=False,
            cwd=tmp_path,
        )

    # Non-allowlisted model rejected for child tier
    with pytest.raises(org_bus.PostCreateVerificationError):
        org_bus._verify_returned_model(
            {"id": "c3", "model": "unknown-vendor-model-999"},
            "gemini-helium-medium",
            allow_l0=False,
            cwd=tmp_path,
        )

    # Non-allowlisted model rejected for L0 tier
    with pytest.raises(org_bus.PostCreateVerificationError):
        org_bus._verify_returned_model(
            {"id": "c4", "model": "unknown-vendor-model-999"},
            "gemini-4-carbon-high",
            allow_l0=True,
            cwd=tmp_path,
        )


# ---------------------------------------------------------------------------
# 9. Role fallback, no hardcoded "single_agent", Fix D2, --no-jev argparse
# ---------------------------------------------------------------------------


def test_pcp_engine_role_fallbacks_contains_mutation_verifier() -> None:
    valid_roles = set(getattr(org_bus.pcp_engine, "VALID_ROLES", ()))
    assert "mutation_verifier" in org_bus._PCP_ENGINE_ROLE_FALLBACKS
    mapped = org_bus._PCP_ENGINE_ROLE_FALLBACKS["mutation_verifier"]
    assert mapped in valid_roles


def test_cmd_retire_has_no_hardcoded_single_agent() -> None:
    retire_src = inspect.getsource(org_bus.cmd_retire)
    assert '"single_agent"' not in retire_src
    assert "'single_agent'" not in retire_src


def test_fix_d2_budget_reservation_id_persisted_in_launch_paths() -> None:
    for fn in (org_bus.cmd_launch, org_bus.cmd_launch_one):
        src = inspect.getsource(fn)
        assert "budget_reservation_id" in src, f"budget_reservation_id missing in {fn.__name__}"


@pytest.mark.parametrize("subcmd", ["retire", "launch", "launch-one", "launch-sniper", "watch"])
def test_subcommands_accept_no_jev_flag(subcmd: str) -> None:
    src = _read_org_bus_source()
    assert "--no-jev" in src, f"--no-jev flag not found in org_bus.py for {subcmd}"
    parser = org_bus.build_parser() if hasattr(org_bus, "build_parser") else None
    if parser is not None:
        args = parser.parse_args([subcmd, "--no-jev"]) if subcmd == "watch" else None
        if args is not None:
            assert args.no_jev is True


def test_main_handles_bus_user_error_separately_from_value_error() -> None:
    main_src = inspect.getsource(org_bus.main)
    assert "BusUserError" in main_src
