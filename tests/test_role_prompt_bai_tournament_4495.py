"""Behavioral tests for anytime-valid e-value BAI role prompt tournament (#4495)."""

from __future__ import annotations

import hashlib
import json
import random
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands.cli_cells.role_tournament_cell import passthrough_dispatch
from fractalpus.rsi.role_tournament.evalue_bai import (
    DEFAULT_ALPHA,
    compute_composite_reward,
    evaluate_challenger_evalue,
    evaluate_regression_evalue,
    load_ledger_outcomes,
)
from fractalpus.rsi.role_tournament.promoter import (
    evaluate_tournament,
    promote_challenger,
)
from fractalpus.rsi.role_tournament.variants import (
    load_incumbent_role,
    load_receipts,
    load_state,
    register_variant,
    role_tournament_dir,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REAL_BUILDER_ROLE = REPO_ROOT / "pcp" / "roles" / "builder.md"


def _sha256_file(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _make_repo_fixture(tmp_path: Path, role: str = "builder") -> tuple[Path, Path, Path, str]:
    repo_root = tmp_path / "repo"
    ops_dir = tmp_path / ".ops"
    roles_dir = repo_root / "pcp" / "roles"
    roles_dir.mkdir(parents=True, exist_ok=True)
    ops_dir.mkdir(parents=True, exist_ok=True)

    target_role = roles_dir / f"{role}.md"
    if REAL_BUILDER_ROLE.exists() and role == "builder":
        target_role.write_bytes(REAL_BUILDER_ROLE.read_bytes())
    else:
        target_role.write_text(f"# {role} role\nBaseline instructions.\n", encoding="utf-8")

    return repo_root, ops_dir, target_role, _sha256_file(target_role)


def _write_ledger(path: Path, records: list[dict[str, Any]]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    with path.open("w", encoding="utf-8") as fh:
        for rec in records:
            fh.write(json.dumps(rec) + "\n")
    return path


def _outcome_record(
    *,
    role: str,
    variant_id: str,
    first_pass_ci: float,
    latency_ms: float,
    rework: float,
    tokens: float,
    phase: str = "execute",
    event_id: str = "evt-1",
) -> dict[str, Any]:
    return {
        "event_id": event_id,
        "phase": phase,
        "role": role,
        "variant_id": variant_id,
        "detail": {
            "decision_effect": {
                "first_pass_ci": first_pass_ci,
                "latency_ms": latency_ms,
                "rework": rework,
                "tokens": tokens,
            }
        },
    }


def test_evalue_math_and_composite_reward_bounds(tmp_path: Path) -> None:
    """Proof 1: bounded [0,1] composite reward, GRAPA supermartingale, Ville threshold 1/alpha == 20."""
    best = compute_composite_reward(
        {"first_pass_ci": 1.0, "latency_ms": 0.0, "rework": 0.0, "tokens": 0.0}
    )
    worst = compute_composite_reward(
        {"first_pass_ci": 0.0, "latency_ms": 999999.0, "rework": 1.0, "tokens": 999999.0}
    )
    mid = compute_composite_reward(
        {"first_pass_ci": 0.5, "latency_ms": 30000.0, "rework": 0.5, "tokens": 100000.0}
    )
    assert 0.0 <= worst <= mid <= best <= 1.0
    assert best == pytest.approx(1.0, abs=1e-6)
    assert worst == pytest.approx(0.0, abs=1e-6)

    records = [
        _outcome_record(
            role="builder",
            variant_id="inc-a",
            first_pass_ci=0.0,
            latency_ms=45000.0,
            rework=1.0,
            tokens=150000.0,
            event_id=f"i-{i}",
        )
        for i in range(40)
    ] + [
        _outcome_record(
            role="builder",
            variant_id="chg-b",
            first_pass_ci=1.0,
            latency_ms=2000.0,
            rework=0.0,
            tokens=10000.0,
            event_id=f"c-{i}",
        )
        for i in range(40)
    ]
    ledger = _write_ledger(tmp_path / "capability_ledger.jsonl", records)
    samples = load_ledger_outcomes(ledger, role="builder")
    assert len(samples) == 80
    assert all(0.0 <= s.reward <= 1.0 for s in samples)

    result = evaluate_challenger_evalue(
        samples,
        role="builder",
        incumbent_variant_id="inc-a",
        challenger_variant_id="chg-b",
        alpha=DEFAULT_ALPHA,
    )
    assert result.threshold == pytest.approx(20.0, abs=1e-9)
    assert result.e_value >= result.threshold
    assert result.should_promote is True


def test_zero_premature_promotion_under_null(tmp_path: Path) -> None:
    """Proof 2: under H0 (mu_challenger == mu_incumbent), e-value stays below 1/alpha and promote fails."""
    repo_root, ops_dir, role_file, baseline_sha = _make_repo_fixture(tmp_path)
    inc = load_incumbent_role("builder", repo_root=repo_root)
    chg = register_variant(
        "builder",
        content="# builder challenger\nEquivalent prompt.\n",
        variant_id="chg-null",
        ops_dir=ops_dir,
        repo_root=repo_root,
        notes="null test",
    )

    rng = random.Random(4495)
    records: list[dict[str, Any]] = []
    for t in range(60):
        for arm_id in (inc.variant_id, chg.variant_id):
            ci = 1.0 if rng.random() < 0.6 else 0.0
            records.append(
                _outcome_record(
                    role="builder",
                    variant_id=arm_id,
                    first_pass_ci=ci,
                    latency_ms=15000.0 + rng.uniform(-2000.0, 2000.0),
                    rework=0.0 if ci == 1.0 else 1.0,
                    tokens=40000.0 + rng.uniform(-5000.0, 5000.0),
                    event_id=f"{arm_id}-{t}",
                )
            )
        # Sequential peek every 15 steps
        if (t + 1) % 15 == 0:
            ledger = _write_ledger(ops_dir / "capability_ledger.jsonl", records)
            samples = load_ledger_outcomes(ledger, role="builder")
            ev = evaluate_challenger_evalue(
                samples,
                role="builder",
                incumbent_variant_id=inc.variant_id,
                challenger_variant_id=chg.variant_id,
                alpha=0.05,
            )
            assert ev.e_value < 20.0
            assert ev.should_promote is False

    with pytest.raises(ValueError):
        promote_challenger(
            "builder",
            chg.variant_id,
            ops_dir=ops_dir,
            repo_root=repo_root,
            ledger_path=ops_dir / "capability_ledger.jsonl",
            alpha=0.05,
            force=False,
        )
    assert _sha256_file(role_file) == baseline_sha


def test_promotion_of_superior_challenger_and_provenance(tmp_path: Path) -> None:
    """Proof 3: superior challenger promotes cleanly, preserves tracked role sha256, emits receipts."""
    repo_root, ops_dir, role_file, baseline_sha = _make_repo_fixture(tmp_path)
    inc = load_incumbent_role("builder", repo_root=repo_root)
    chg = register_variant(
        "builder",
        content="# builder v2\nSuperior structured prompt.\n",
        variant_id="chg-win",
        ops_dir=ops_dir,
        repo_root=repo_root,
        notes="superior candidate",
    )

    records = [
        _outcome_record(
            role="builder",
            variant_id=inc.variant_id,
            first_pass_ci=0.0,
            latency_ms=50000.0,
            rework=1.0,
            tokens=160000.0,
            event_id=f"inc-{i}",
        )
        for i in range(40)
    ] + [
        _outcome_record(
            role="builder",
            variant_id=chg.variant_id,
            first_pass_ci=1.0,
            latency_ms=3000.0,
            rework=0.0,
            tokens=12000.0,
            event_id=f"chg-{i}",
        )
        for i in range(40)
    ]
    ledger = _write_ledger(ops_dir / "capability_ledger.jsonl", records)

    receipt = promote_challenger(
        "builder",
        chg.variant_id,
        ops_dir=ops_dir,
        repo_root=repo_root,
        ledger_path=ledger,
        alpha=0.05,
        reason="statistically superior",
        provenance="live_execution",
    )
    assert receipt.schema_version == "RoleTournamentReceiptV1"
    assert receipt.active_variant_id == chg.variant_id
    assert receipt.e_value >= receipt.threshold

    tdir = role_tournament_dir("builder", ops_dir)
    assert (tdir / "state.json").exists()
    assert (tdir / "variants" / f"{chg.variant_id}.md").exists()
    assert (tdir / "receipts.jsonl").exists()
    assert len(load_receipts("builder", ops_dir=ops_dir)) >= 1

    # Tracked role file must remain byte-for-byte untouched
    assert _sha256_file(role_file) == baseline_sha
    assert load_state("builder", ops_dir=ops_dir, repo_root=repo_root).active_variant_id == chg.variant_id

    # Check ledger provenance emitted
    ledger_lines = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines() if line.strip()]
    tournament_events = [
        e for e in ledger_lines if e.get("organ_id") == "fractalpus.rsi.role_tournament"
    ]
    assert tournament_events
    assert any(e.get("provenance") == "live_execution" for e in tournament_events)


def test_auto_rollback_on_post_promotion_regression(tmp_path: Path) -> None:
    """Proof 4: injected post-promotion regression triggers atomic auto-rollback and receipt."""
    repo_root, ops_dir, role_file, baseline_sha = _make_repo_fixture(tmp_path)
    inc = load_incumbent_role("builder", repo_root=repo_root)
    chg = register_variant(
        "builder",
        content="# builder v2\nInitially promoted, later regressed.\n",
        variant_id="chg-regress",
        ops_dir=ops_dir,
        repo_root=repo_root,
    )

    # First promote with force=True to set active = chg-regress
    promote_challenger(
        "builder",
        chg.variant_id,
        ops_dir=ops_dir,
        repo_root=repo_root,
        alpha=0.05,
        reason="setup for regression test",
        force=True,
    )
    assert load_state("builder", ops_dir=ops_dir, repo_root=repo_root).active_variant_id == chg.variant_id

    # Now inject strong baseline vs severely degraded post-promotion samples
    records = [
        _outcome_record(
            role="builder",
            variant_id=inc.variant_id,
            first_pass_ci=1.0,
            latency_ms=2000.0,
            rework=0.0,
            tokens=10000.0,
            event_id=f"base-{i}",
        )
        for i in range(40)
    ] + [
        _outcome_record(
            role="builder",
            variant_id=chg.variant_id,
            first_pass_ci=0.0,
            latency_ms=55000.0,
            rework=1.0,
            tokens=180000.0,
            event_id=f"post-{i}",
        )
        for i in range(40)
    ]
    ledger = _write_ledger(ops_dir / "capability_ledger.jsonl", records)

    # Sanity check direct regression helper
    reg = evaluate_regression_evalue(
        [0.95] * 40,
        [0.05] * 40,
        role="builder",
        active_variant_id=chg.variant_id,
        baseline_variant_id=inc.variant_id,
        alpha=0.05,
        margin=0.05,
    )
    assert reg.should_rollback is True

    evaluate_tournament(
        "builder",
        ops_dir=ops_dir,
        repo_root=repo_root,
        ledger_path=ledger,
        alpha=0.05,
        margin=0.05,
        auto_rollback=True,
    )
    state_after = load_state("builder", ops_dir=ops_dir, repo_root=repo_root)
    assert state_after.active_variant_id == inc.variant_id
    receipts = load_receipts("builder", ops_dir=ops_dir)
    assert any("rollback" in str(r.get("action", "")).lower() for r in receipts)
    assert _sha256_file(role_file) == baseline_sha


def test_cli_passthrough_end_to_end(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Proof 5: real CLI entrypoint register/status/evaluate/promote/rollback with --json."""
    repo_root, ops_dir, role_file, baseline_sha = _make_repo_fixture(tmp_path)
    variant_file = tmp_path / "cand.md"
    variant_file.write_text("# builder cli candidate\nImproved.\n", encoding="utf-8")

    # 1. register
    rc = passthrough_dispatch(
        [
            "role-tournament",
            "register",
            "--role",
            "builder",
            "--ops-dir",
            str(ops_dir),
            "--repo",
            str(repo_root),
            "--variant",
            "chg-cli",
            "--content-file",
            str(variant_file),
            "--notes",
            "cli test",
            "--json",
        ]
    )
    assert rc == 0
    reg_payload = json.loads(capsys.readouterr().out)
    assert reg_payload["ok"] is True
    assert reg_payload["variant_id"] == "chg-cli"

    # 2. status (via full fractalpus.cli.main discovery + self-registration path)
    rc = cli_main(
        [
            "role-tournament",
            "status",
            "--role",
            "builder",
            "--ops-dir",
            str(ops_dir),
            "--repo",
            str(repo_root),
            "--json",
        ]
    )
    assert rc == 0
    status_payload = json.loads(capsys.readouterr().out)
    assert status_payload["ok"] is True
    assert "chg-cli" in json.dumps(status_payload)

    # 3. evaluate
    inc = load_incumbent_role("builder", repo_root=repo_root)
    ledger = _write_ledger(
        ops_dir / "capability_ledger.jsonl",
        [
            _outcome_record(
                role="builder",
                variant_id=inc.variant_id,
                first_pass_ci=0.0,
                latency_ms=50000.0,
                rework=1.0,
                tokens=160000.0,
                event_id=f"i-{i}",
            )
            for i in range(40)
        ]
        + [
            _outcome_record(
                role="builder",
                variant_id="chg-cli",
                first_pass_ci=1.0,
                latency_ms=2000.0,
                rework=0.0,
                tokens=10000.0,
                event_id=f"c-{i}",
            )
            for i in range(40)
        ],
    )
    rc = passthrough_dispatch(
        [
            "role-tournament",
            "evaluate",
            "--role",
            "builder",
            "--ops-dir",
            str(ops_dir),
            "--repo",
            str(repo_root),
            "--ledger",
            str(ledger),
            "--variant",
            "chg-cli",
            "--json",
        ]
    )
    assert rc == 0
    eval_payload = json.loads(capsys.readouterr().out)
    assert eval_payload["ok"] is True

    # 4. promote
    rc = passthrough_dispatch(
        [
            "role-tournament",
            "promote",
            "--role",
            "builder",
            "--ops-dir",
            str(ops_dir),
            "--repo",
            str(repo_root),
            "--ledger",
            str(ledger),
            "--variant",
            "chg-cli",
            "--reason",
            "cli promote",
            "--json",
        ]
    )
    assert rc == 0
    promo_payload = json.loads(capsys.readouterr().out)
    assert promo_payload["ok"] is True
    assert promo_payload["active_variant_id"] == "chg-cli"

    # 5. rollback
    rc = passthrough_dispatch(
        [
            "role-tournament",
            "rollback",
            "--role",
            "builder",
            "--ops-dir",
            str(ops_dir),
            "--repo",
            str(repo_root),
            "--reason",
            "cli rollback",
            "--json",
        ]
    )
    assert rc == 0
    rb_payload = json.loads(capsys.readouterr().out)
    assert rb_payload["ok"] is True
    assert rb_payload["active_variant_id"] == inc.variant_id
    assert _sha256_file(role_file) == baseline_sha
