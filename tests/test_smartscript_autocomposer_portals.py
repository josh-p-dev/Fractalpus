"""Behavioral tests for the Auto-Composer ("Thinking With Portals")."""

from __future__ import annotations

import argparse
import hashlib
import io
import json
from pathlib import Path
import sys

import pytest

from fractalpus.smartscripts.auto_composer import (
    PORTAL_SCHEMA_VERSION,
    PortalCompositionNode,
    PortalCompositionV1,
    PortalValidationError,
    compose_portal_plan,
    discover_portal_catalog,
    graduate_portal,
    render_smartscript_v2_dag,
    validate_portal_plan,
)
from fractalpus.smartscripts.dag import PLAN_SCHEMA_VERSION, DagPlan, canonical_json_dumps


def _seed_repo(tmp_path: Path) -> Path:
    ops_dir = tmp_path / ".ops" / "smartscripts"
    ops_dir.mkdir(parents=True, exist_ok=True)
    index = {
        "schema_version": "1.0",
        "scripts": [
            {
                "id": "py-lint",
                "name": "py-lint",
                "command": "fractalpus smartscripts run py-lint",
                "description": "Run Python lint check with ruff.",
                "health_state": "healthy",
                "tags": ["py", "lint", "smartscript"],
            },
            {
                "id": "py-test",
                "name": "py-test",
                "command": "fractalpus smartscripts run py-test",
                "description": "Run Python pytest suite.",
                "health_state": "healthy",
                "tags": ["py", "test", "smartscript"],
            },
            {
                "id": "broken-script",
                "name": "broken-script",
                "command": "fractalpus smartscripts run broken-script",
                "description": "Degraded script.",
                "health_state": "degraded",
                "tags": ["broken"],
            },
        ],
    }
    (ops_dir / "capability_index.json").write_text(json.dumps(index), encoding="utf-8")
    return tmp_path


def test_discover_portal_catalog_includes_smartscripts_blood_and_cli(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    catalog = discover_portal_catalog(repo)
    by_id = {n.id: n for n in catalog}

    assert "py-lint" in by_id and by_id["py-lint"].kind == "smartscript" and by_id["py-lint"].healthy
    assert "broken-script" in by_id and not by_id["broken-script"].healthy
    assert "blood:status" in by_id and by_id["blood:status"].kind == "blood"
    assert "portal:embedded_s2" in by_id and by_id["portal:embedded_s2"].kind == "embedded_s2"
    assert "portal:jev_s1" in by_id and by_id["portal:jev_s1"].kind == "jev_s1"
    assert any(n.kind == "cli" for n in catalog)


def test_compose_recursive_portal_a_s2_jev_b_and_compile_v2(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    catalog = discover_portal_catalog(repo)

    def fake_llm(goal: str, _top_k: list[dict]) -> dict:
        return {
            "composition_id": "lint-then-test-portal",
            "goal": goal,
            "nodes": [
                {
                    "id": "step_a",
                    "kind": "call",
                    "target_id": "py-lint",
                    "input_bindings": {"goal": goal},
                    "depends_on": [],
                    "output_key": "lint_out",
                },
                {
                    "id": "step_s2",
                    "kind": "embedded_s2",
                    "target_id": "portal:embedded_s2",
                    "input_bindings": {"lint": "$step_a.lint_out"},
                    "depends_on": ["step_a"],
                    "output_key": "triage_json",
                },
                {
                    "id": "step_jev",
                    "kind": "jev_s1",
                    "target_id": "portal:jev_s1",
                    "input_bindings": {"triage": "$step_s2.triage_json"},
                    "depends_on": ["step_s2"],
                    "output_key": "gate_verdict",
                    "spec": {"wire_type": "choice"},
                },
                {
                    "id": "step_b",
                    "kind": "call",
                    "target_id": "py-test",
                    "input_bindings": {"verdict": "$step_jev.gate_verdict"},
                    "depends_on": ["step_jev"],
                    "output_key": "test_out",
                },
            ],
        }

    def fake_jev(_plan: dict, _goal: str) -> dict:
        return {
            "covers_goal": True,
            "unnecessary_complexity": False,
            "missing_safety_gate": False,
            "portal_reuse_score": 0.5,
        }

    plan = compose_portal_plan(
        "Run py-lint, triage with S2, gate with Jev, then run py-test",
        catalog,
        llm_fn=fake_llm,
        jev_fn=fake_jev,
    )

    assert plan.schema_version == PORTAL_SCHEMA_VERSION
    assert plan.topo_order == ("step_a", "step_s2", "step_jev", "step_b")
    assert plan.lineage["parent_smartscripts"] == ["py-lint", "py-test"]
    assert plan.jev_appraisal is not None and plan.jev_appraisal["covers_goal"] is True
    # Taste-the-Sauce decision_points + Expensive-Success compression_estimate
    assert {dp["node_id"] for dp in plan.decision_points} == {"step_s2", "step_jev"}
    assert plan.compression_estimate["blood_s0_steps"] == 2
    assert plan.compression_estimate["decision_point_steps"] == 2
    assert plan.compression_estimate["estimated_speedup_ratio"] > 1.0

    # Must compile cleanly into smartscript.v2 DagPlan
    dag_dict = render_smartscript_v2_dag(plan, catalog=catalog)
    assert dag_dict["schema_version"] == PLAN_SCHEMA_VERSION
    roundtrip = DagPlan.from_dict(dag_dict)
    assert roundtrip.topo_order == ("step_a", "step_s2", "step_jev", "step_b")


def test_compose_offline_deterministic_fallback(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    catalog = discover_portal_catalog(repo)

    plan = compose_portal_plan("Run python py-lint and py-test", catalog)
    assert len(plan.nodes) >= 3
    assert any(n.kind == "embedded_s2" for n in plan.nodes)
    assert any(n.kind == "jev_s1" for n in plan.nodes)
    dag_dict = render_smartscript_v2_dag(plan, catalog=catalog)
    assert dag_dict["schema_version"] == PLAN_SCHEMA_VERSION


def test_s0_rejects_cycles_and_recursive_stack_cycles(tmp_path: Path) -> None:
    catalog = discover_portal_catalog(_seed_repo(tmp_path))

    cyclic = PortalCompositionV1(
        composition_id="cyclic-plan",
        goal="cycle",
        nodes=(
            PortalCompositionNode(id="a", kind="call", target_id="py-lint", depends_on=("b",)),
            PortalCompositionNode(id="b", kind="call", target_id="py-test", depends_on=("a",)),
        ),
    )
    with pytest.raises(PortalValidationError, match="DAG cycle detected"):
        validate_portal_plan(cyclic, catalog=catalog, raise_on_error=True)

    recursive = PortalCompositionV1(
        composition_id="outer-portal",
        goal="recurse",
        nodes=(
            PortalCompositionNode(id="a", kind="call", target_id="py-lint", depends_on=()),
        ),
    )
    with pytest.raises(PortalValidationError, match="Recursive composition cycle"):
        validate_portal_plan(
            recursive,
            catalog=catalog,
            visited_stack=("outer-portal",),
            raise_on_error=True,
        )


def test_s0_rejects_g9_timers_unknown_targets_secrets_and_bad_wiring(tmp_path: Path) -> None:
    catalog = discover_portal_catalog(_seed_repo(tmp_path))

    # G9 timer rejection
    timer_plan = PortalCompositionV1(
        composition_id="timer-plan",
        goal="poll",
        nodes=(
            PortalCompositionNode(
                id="g",
                kind="jev_s1",
                target_id="portal:jev_s1",
                spec={"wire_type": "choice", "cron": "*/5 * * * *"},
            ),
        ),
    )
    with pytest.raises(PortalValidationError, match="G9 violation"):
        validate_portal_plan(timer_plan, catalog=catalog, raise_on_error=True)

    # Unknown / unhealthy target rejection
    unknown_plan = PortalCompositionV1(
        composition_id="unknown-plan",
        goal="run unknown",
        nodes=(PortalCompositionNode(id="u", kind="call", target_id="does-not-exist"),),
    )
    with pytest.raises(PortalValidationError, match="unknown target_id"):
        validate_portal_plan(unknown_plan, catalog=catalog, raise_on_error=True)

    unhealthy_plan = PortalCompositionV1(
        composition_id="unhealthy-plan",
        goal="run broken",
        nodes=(PortalCompositionNode(id="u", kind="call", target_id="broken-script"),),
    )
    with pytest.raises(PortalValidationError, match="unhealthy target_id"):
        validate_portal_plan(unhealthy_plan, catalog=catalog, raise_on_error=True)

    # needs_synthesis escape hatch succeeds with warning
    synth_plan = PortalCompositionV1(
        composition_id="synth-plan",
        goal="synthesize",
        nodes=(
            PortalCompositionNode(
                id="u", kind="call", target_id="future-script", needs_synthesis=True
            ),
        ),
    )
    report = validate_portal_plan(synth_plan, catalog=catalog, raise_on_error=True)
    assert report.valid and report.warnings

    # Secret-leak rejection (synthetic fixture constructed via string concat)
    synthetic_pat = "ghp_" + "1234567890abcdef" * 2 + "1234"
    secret_plan = PortalCompositionV1(
        composition_id="secret-plan",
        goal="leak",
        nodes=(
            PortalCompositionNode(
                id="a",
                kind="call",
                target_id="py-lint",
                input_bindings={"token": synthetic_pat},
            ),
        ),
    )
    with pytest.raises(PortalValidationError, match="Secret-leak violation"):
        validate_portal_plan(secret_plan, catalog=catalog, raise_on_error=True)

    # Wiring continuity rejection
    bad_wiring = PortalCompositionV1(
        composition_id="bad-wiring",
        goal="wire",
        nodes=(
            PortalCompositionNode(id="a", kind="call", target_id="py-lint", output_key="lint_out"),
            PortalCompositionNode(
                id="b",
                kind="call",
                target_id="py-test",
                depends_on=("a",),
                input_bindings={"in": "$a.wrong_key"},
            ),
        ),
    )
    with pytest.raises(PortalValidationError, match="Wiring error"):
        validate_portal_plan(bad_wiring, catalog=catalog, raise_on_error=True)


def test_graduate_portal_atomic_and_discoverable(tmp_path: Path) -> None:
    repo = _seed_repo(tmp_path)
    catalog = discover_portal_catalog(repo)
    plan = compose_portal_plan("Run py-lint and py-test", catalog, composition_id="py-verify-portal")

    store_dir = repo / ".ops" / "smartscripts"
    receipt = graduate_portal(plan, store_dir, catalog=catalog, allow_unverified_offline=True)

    assert receipt["graduated"] is True and receipt["outcome"] == "act"
    out_file = Path(receipt["path"])
    assert out_file.is_file()
    assert out_file.name == "py-verify-portal.portal.json"
    saved = json.loads(out_file.read_text(encoding="utf-8"))
    saved_hash = saved.pop("content_sha256")
    expected_hash = hashlib.sha256(canonical_json_dumps(saved).encode("utf-8")).hexdigest()
    assert receipt["content_sha256"] == saved_hash == expected_hash

    # Re-discovering catalog now includes the graduated portal for recursive composition!
    catalog2 = discover_portal_catalog(repo)
    assert any(n.id == "py-verify-portal" and n.kind == "smartscript" for n in catalog2)


def test_consequential_intelligence_perturbation_matrix(tmp_path: Path) -> None:
    """SS-09..SS-11 Law-4 three-outcome perturbation matrix for graduate_portal."""
    repo = _seed_repo(tmp_path)
    catalog = discover_portal_catalog(repo)
    # Strip native podcast blood verb to simulate a strict lint/test-only catalog
    lint_test_catalog = [n for n in catalog if n.id != "blood:podcast"]

    # 1. satisfies -> act, graduated=True, .portal.json written
    plan_ok = compose_portal_plan(
        "Run py-lint and py-test",
        lint_test_catalog,
        composition_id="ci-satisfies",
        jev_fn=lambda _p, _g: {
            "covers_goal": True,
            "missing_safety_gate": False,
            "verdict": "proceed",
        },
    )
    store_ok = tmp_path / "store_ok"
    r_ok = graduate_portal(plan_ok, store_ok, catalog=lint_test_catalog)
    assert r_ok["graduated"] is True and r_ok["outcome"] == "act"
    assert (store_ok / "ci-satisfies.portal.json").is_file()

    # 2. fails -> hold, graduated=False, ZERO file written
    plan_fail = compose_portal_plan(
        "Run py-lint and py-test",
        lint_test_catalog,
        composition_id="ci-fails",
        jev_fn=lambda _p, _g: {
            "covers_goal": False,
            "missing_safety_gate": False,
            "verdict": "fail",
        },
    )
    store_fail = tmp_path / "store_fail"
    r_fail = graduate_portal(plan_fail, store_fail, catalog=lint_test_catalog)
    assert r_fail["graduated"] is False and r_fail["outcome"] == "hold"
    assert not list(store_fail.glob("*.portal.json")) if store_fail.exists() else True

    # 3. cannot-tell -> escalate, graduated=False, ZERO file written
    plan_ct = compose_portal_plan(
        "Run py-lint and py-test",
        lint_test_catalog,
        composition_id="ci-cannot-tell",
        jev_fn=lambda _p, _g: {"covers_goal": None, "verdict": "cannot-tell"},
    )
    store_ct = tmp_path / "store_ct"
    r_ct = graduate_portal(plan_ct, store_ct, catalog=lint_test_catalog)
    assert r_ct["graduated"] is False and r_ct["outcome"] == "escalate"
    assert not list(store_ct.glob("*.portal.json")) if store_ct.exists() else True

    # 4. unavailable (jev_fn raises RuntimeError) -> escalate, graduated=False, ZERO file written
    def _boom(_p: dict, _g: str) -> dict:
        raise RuntimeError("hosted jev unreachable")

    plan_unavail = compose_portal_plan(
        "Run py-lint and py-test",
        lint_test_catalog,
        composition_id="ci-unavailable",
        jev_fn=_boom,
    )
    assert plan_unavail.jev_appraisal is not None
    assert plan_unavail.jev_appraisal["source"] == "jev_unavailable"
    store_unavail = tmp_path / "store_unavail"
    r_unavail = graduate_portal(plan_unavail, store_unavail, catalog=lint_test_catalog)
    assert r_unavail["graduated"] is False and r_unavail["outcome"] == "escalate"
    assert not list(store_unavail.glob("*.portal.json")) if store_unavail.exists() else True

    # 5. no_jev on multi-clause goal with unmet podcast clause -> needs_synthesis=True, covers_goal=False, hold
    plan_gap = compose_portal_plan(
        "lint Python, run tests, and deliver a playable 45-minute Kokoro podcast",
        lint_test_catalog,
        composition_id="ci-unmet-clause",
    )
    assert any(n.needs_synthesis for n in plan_gap.nodes)
    assert plan_gap.jev_appraisal is not None
    assert plan_gap.jev_appraisal["covers_goal"] is False
    assert plan_gap.jev_appraisal["verdict"] == "hold"
    store_gap = tmp_path / "store_gap"
    r_gap = graduate_portal(
        plan_gap, store_gap, catalog=lint_test_catalog, allow_unverified_offline=True
    )
    assert r_gap["graduated"] is False and r_gap["outcome"] == "hold"
    assert not list(store_gap.glob("*.portal.json")) if store_gap.exists() else True


def test_cli_compose_subcommands_pipeable(tmp_path: Path, capsys: pytest.CaptureFixture[str], monkeypatch: pytest.MonkeyPatch) -> None:
    import fractalpus.commands as commands_mod

    commands_mod.discover_commands()
    reg = commands_mod.get_command_registry()
    assert "compose" in reg

    repo = _seed_repo(tmp_path)
    parser = argparse.ArgumentParser(prog="fractalpus")
    sub = parser.add_subparsers(dest="cmd")
    commands_mod.register_all_commands(sub)

    # catalog --json
    args = parser.parse_args(["compose", "catalog", "--repo-root", str(repo), "--json"])
    assert args.func(args) == 0
    cat_out = json.loads(capsys.readouterr().out)
    assert cat_out["count"] >= 4

    # plan --json -> pipe to verify --input - --json
    args_plan = parser.parse_args(
        ["compose", "plan", "--goal", "run py-lint and py-test", "--repo-root", str(repo), "--json"]
    )
    assert args_plan.func(args_plan) == 0
    plan_json = capsys.readouterr().out

    monkeypatch.setattr(sys, "stdin", io.StringIO(plan_json))
    args_verify = parser.parse_args(
        ["compose", "verify", "--input", "-", "--repo-root", str(repo), "--json"]
    )
    assert args_verify.func(args_verify) == 0
    verify_out = json.loads(capsys.readouterr().out)
    assert verify_out["valid"] is True

    # portal --graduate --allow-unverified-offline --json
    args_portal = parser.parse_args(
        [
            "compose",
            "portal",
            "--goal",
            "py-lint and py-test",
            "--repo-root",
            str(repo),
            "--graduate",
            "--allow-unverified-offline",
            "--json",
        ]
    )
    assert args_portal.func(args_portal) == 0
    portal_out = json.loads(capsys.readouterr().out)
    assert portal_out["smartscript_v2_dag"]["schema_version"] == PLAN_SCHEMA_VERSION
    assert Path(portal_out["graduation"]["path"]).is_file()
