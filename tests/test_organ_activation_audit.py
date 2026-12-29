"""Tests for fractalpus.organ_activation_audit (Rev 32 Runtime Organ-Wiring Audit).

Anti-TDD-Theater (Rev 30): exercises the real repository, deterministic config
fault-injection overrides, fake-repo missing-path/dormant cases, and a real
clean-tempdir `fractalpus init` invocation with zero mocking of init internals.
"""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

from fractalpus.organ_activation_audit import (
    ORGANS_REGISTRY,
    VERDICTS,
    format_human,
    main,
    run_organ_activation_audit,
)

REPO_ROOT = Path(__file__).resolve().parent.parent

_EXPECTED_SUMMARY_KEYS = {
    "total",
    "active_live",
    "active_default",
    "shadow_only",
    "flag_gated",
    "bypassed",
    "half_wired",
    "dormant",
    "optional_unmerged",
    "failing",
}


def _healthy_config(
    *,
    adaptive_mode: str = "active",
    role_overrides: dict[str, str] | None = None,
    auto_transmission: bool = True,
    fanout_cap: int | None = None,
) -> dict[str, Any]:
    """Return a minimal healthy config satisfying Rev 28/29/32 audit rules."""
    return {
        "adaptive_routing": {"mode": adaptive_mode},
        "models": {"role_overrides": {} if role_overrides is None else role_overrides},
        "gear_state": {
            "default": "eco",
            "min_gear": "eco",
            "max_gear": "high",
            "auto_transmission": auto_transmission,
            "scopes": {},
        },
        "gears": {
            gear: {"fanout_cap": fanout_cap}
            for gear in ("eco", "cruise", "high", "overdrive")
        },
        "cul": {"enabled": True},
        "safety_rails": {
            "block_force_push": True,
            "block_no_verify": True,
            "block_direct_main_push": True,
            "block_rm_rf_worktree": True,
            "block_kill_by_name": True,
        },
        "shift_budgets": {
            "yellow_steps": 150,
            "red_steps": 200,
            "yellow_turns": 15,
            "red_turns": 20,
            "pcp_rotation_compactions": 1,
            "red_compactions": 2,
            "by_level": {
                "L0": {"yellow_turns": 50, "red_turns": 60},
                "L1": {"yellow_turns": 15, "red_turns": 20},
                "L2": {"yellow_turns": 15, "red_turns": 20},
                "L3": {"yellow_turns": 15, "red_turns": 20},
            },
        },
    }


def _organ_by_id(report: dict[str, Any], organ_id: str) -> dict[str, Any]:
    return next(o for o in report["organs"] if o["id"] == organ_id)


def test_real_repo_audit_schema_and_detects_real_findings() -> None:
    report = run_organ_activation_audit(repo_root=REPO_ROOT, include_downstream_init=False)

    assert report["schema_version"] == "1.0"
    assert report["command"] == "fractalpus.organ_activation_audit"
    assert report["summary"]["total"] == len(ORGANS_REGISTRY)
    assert _EXPECTED_SUMMARY_KEYS.issubset(report["summary"].keys())
    assert [o["id"] for o in report["organs"]] == [o["id"] for o in ORGANS_REGISTRY]
    uninvoked = {
        o["id"] for o in report["organs"]
        if o.get("required", True) and o["verdict"] != "OPTIONAL_UNMERGED" and not o["invoked"]
    }
    assert uninvoked <= set(report["failing_organs"])
    assert report["ok"] == (not report["failing_organs"])
    assert report["exit_code"] == int(not report["ok"])

    for organ in report["organs"]:
        assert organ["verdict"] in VERDICTS
        assert set(organ["levels"].keys()) >= {
            "l1_config_default_on",
            "l2_zero_flag_runtime",
            "l3_downstream_init",
            "l4_ops_receipts",
        }

    auto = _organ_by_id(report, "auto_transmission")
    assert auto["verdict"] in {"ACTIVE_LIVE", "ACTIVE_DEFAULT", "DORMANT"}

    exorcist = _organ_by_id(report, "exorcist")
    assert exorcist["verdict"] in {"ACTIVE_LIVE", "ACTIVE_DEFAULT", "DORMANT"}

    rendered = format_human(report)
    assert isinstance(rendered, str) and rendered.strip()


def test_fault_injection_shadow_mode_fails_shadow_only() -> None:
    shadow_cfg = _healthy_config(adaptive_mode="shadow")
    report = run_organ_activation_audit(
        repo_root=REPO_ROOT,
        include_downstream_init=False,
        organ_ids=["auto_transmission"],
        shipped_config_override=copy.deepcopy(shadow_cfg),
        config_override=shadow_cfg,
    )

    auto = _organ_by_id(report, "auto_transmission")
    assert auto["verdict"] == "SHADOW_ONLY"
    assert report["ok"] is False
    assert report["exit_code"] == 1


def test_fault_injection_role_override_l1_to_worker_fails_bypassed() -> None:
    bypass_cfg = _healthy_config(
        adaptive_mode="active",
        role_overrides={"chief_of_staff": "worker"},
    )
    report = run_organ_activation_audit(
        repo_root=REPO_ROOT,
        include_downstream_init=False,
        organ_ids=["auto_transmission"],
        shipped_config_override=copy.deepcopy(bypass_cfg),
        config_override=bypass_cfg,
    )

    auto = _organ_by_id(report, "auto_transmission")
    assert auto["verdict"] == "BYPASSED"
    assert report["ok"] is False
    assert report["exit_code"] == 1


def test_fault_injection_missing_default_path_fails_half_wired(tmp_path: Path) -> None:
    # Minimal fake repo missing fractalpus/specialization_selector.py and scripts/org_bus.py
    (tmp_path / "fractalpus").mkdir(parents=True)
    (tmp_path / "scripts").mkdir(parents=True)
    (tmp_path / "scripts" / "org_bus.py").write_text("# stub without selector\n", encoding="utf-8")

    healthy = _healthy_config()
    report = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        organ_ids=["specialization_overlays"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=healthy,
    )

    spec = _organ_by_id(report, "specialization_overlays")
    assert spec["verdict"] == "HALF_WIRED"
    assert report["ok"] is False
    assert report["exit_code"] == 1


def test_dormant_without_invocations_fails_default_and_strict_live(tmp_path: Path) -> None:
    # Repo with smartscripts runtime present, non-empty routing_ledger (not fresh),
    # and empty .ops/smartscripts/ (no receipts for smartscripts_cerebellum).
    (tmp_path / "fractalpus" / "smartscripts").mkdir(parents=True)
    (tmp_path / "fractalpus" / "smartscripts" / "__init__.py").write_text("", encoding="utf-8")
    (tmp_path / "fractalpus" / "doctor.py").write_text(
        'CHECK_IDS = ("smartscripts",)\n', encoding="utf-8"
    )
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "routing_ledger.jsonl").write_text('{"event": "route"}\n', encoding="utf-8")
    (ops_dir / "smartscripts").mkdir()

    healthy = _healthy_config()

    default_report = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        strict_live=False,
        organ_ids=["smartscripts_cerebellum"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=healthy,
    )
    assert _organ_by_id(default_report, "smartscripts_cerebellum")["verdict"] == "DORMANT"
    assert default_report["organs"][0]["invoked"] == 0
    assert default_report["ok"] is False
    assert default_report["exit_code"] == 1

    strict_report = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        strict_live=True,
        organ_ids=["smartscripts_cerebellum"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=healthy,
    )
    assert _organ_by_id(strict_report, "smartscripts_cerebellum")["verdict"] == "DORMANT"
    assert strict_report["ok"] is False
    assert strict_report["exit_code"] == 1


def test_auto_transmission_needs_a_live_invocation_in_addition_to_routing(tmp_path: Path) -> None:
    healthy = _healthy_config()

    default_report = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        organ_ids=["auto_transmission"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=copy.deepcopy(healthy),
    )
    assert _organ_by_id(default_report, "auto_transmission")["verdict"] == "ACTIVE_DEFAULT"
    assert default_report["organs"][0]["invoked"] == 0
    assert default_report["ok"] is False
    assert default_report["exit_code"] == 1

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "routing_ledger.jsonl").write_text('{"event": "route"}\n', encoding="utf-8")

    routed = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        organ_ids=["auto_transmission"],
        shipped_config_override=healthy,
        config_override=healthy,
    )
    assert routed["organs"][0]["verdict"] == "DORMANT"
    assert routed["failing_organs"] == ["auto_transmission"]

    event = {"capability_id": "auto_transmission", "state": "invoked", "provenance": "live_execution"}
    (ops_dir / "capability_ledger.jsonl").write_text(json.dumps(event) + "\n", encoding="utf-8")
    live_report = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        organ_ids=["auto_transmission"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=copy.deepcopy(healthy),
    )
    assert _organ_by_id(live_report, "auto_transmission")["verdict"] == "ACTIVE_LIVE"
    assert live_report["ok"] is True
    assert live_report["exit_code"] == 0


def test_clean_tempdir_downstream_init_activation(tmp_path: Path) -> None:
    healthy = _healthy_config()
    report = run_organ_activation_audit(
        repo_root=tmp_path,
        organ_ids=["auto_transmission"],
        include_downstream_init=True,
        shipped_config_override=copy.deepcopy(healthy),
        config_override=healthy,
    )

    assert report["summary"]["total"] == 1
    auto = _organ_by_id(report, "auto_transmission")
    l3 = auto["levels"]["l3_downstream_init"]
    assert l3["status"] in {"pass", "fail"}
    assert l3["detail"]
    if l3["status"] == "fail":
        assert l3["evidence"].get("shadow_issues") or l3["evidence"].get("bypass_issues")


def test_cli_json_flag_and_organ_filter(capsys: Any) -> None:
    rc = main(["--repo", str(REPO_ROOT), "--no-init", "--organ", "exorcist", "--json"])
    captured = capsys.readouterr()

    assert rc == 0
    payload = json.loads(captured.out)
    assert payload["summary"]["total"] == 1
    assert payload["organs"][0]["id"] == "exorcist"
    assert payload["organs"][0]["verdict"] in {"ACTIVE_LIVE", "ACTIVE_DEFAULT", "DORMANT"}


def test_audit_is_read_only_on_fresh_initialized_repo(tmp_path: Path) -> None:
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(json.dumps(_healthy_config()), encoding="utf-8")

    run_organ_activation_audit(repo_root=tmp_path, include_downstream_init=False)

    for forbidden in (
        "routing_ledger.jsonl",
        "jev_receipts.jsonl",
        "jev_receipts.jsonl.lock",
        "budget_ledger.db",
    ):
        assert not (ops_dir / forbidden).exists(), f"audit unexpectedly created {forbidden}"


def test_doctor_organ_runtime_activation_skips_malformed_local_config(tmp_path: Path) -> None:
    from fractalpus.doctor import _check_organ_runtime_activation

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(json.dumps(_healthy_config()), encoding="utf-8")
    (ops_dir / "fractalpus.local.json").write_text("{not-valid-json", encoding="utf-8")

    result = _check_organ_runtime_activation(tmp_path, {})

    assert result["status"] == "ok"
    assert result["severity"] == "INFO"
    assert result["evidence"].get("skipped") is True
    assert result["evidence"].get("reason") == "invalid_config_json"


def test_default_repo_root_prefers_repo_like_cwd(tmp_path: Path, monkeypatch: Any) -> None:
    (tmp_path / ".ops").mkdir(parents=True)
    (tmp_path / ".gitignore").write_text(".env\n*.local.json\n.ops/captures/\n", encoding="utf-8")
    (tmp_path / ".ops" / "fractalpus.json").write_text(json.dumps(_healthy_config()), encoding="utf-8")
    monkeypatch.chdir(tmp_path)

    report = run_organ_activation_audit(
        repo_root=None,
        include_downstream_init=False,
        organ_ids=["budget_ledger_privacy"],
    )

    assert Path(report["repo_root"]).resolve() == tmp_path.resolve()
    organ = _organ_by_id(report, "budget_ledger_privacy")
    assert organ["verdict"] in {"ACTIVE_DEFAULT", "ACTIVE_LIVE"}
    assert report["failing_organs"] == ["budget_ledger_privacy"]
    assert report["ok"] is False


def test_auto_transmission_allows_valid_eco_gear_helium_routing(tmp_path: Path, monkeypatch: Any) -> None:
    import sys
    import types

    fake_bus = types.ModuleType("scripts.org_bus")
    fake_bus.route_model_for_role = lambda lvl, role, **kw: "gemini-helium-low"  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "scripts.org_bus", fake_bus)

    eco_cfg = _healthy_config(adaptive_mode="active")
    eco_cfg["gear_state"]["default"] = "eco"
    report = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        organ_ids=["auto_transmission"],
        shipped_config_override=copy.deepcopy(eco_cfg),
        config_override=None,
    )
    assert _organ_by_id(report, "auto_transmission")["verdict"] in {"ACTIVE_DEFAULT", "ACTIVE_LIVE"}

    cruise_cfg = _healthy_config(adaptive_mode="active")
    cruise_cfg["gear_state"]["default"] = "cruise"
    report_cruise = run_organ_activation_audit(
        repo_root=tmp_path,
        include_downstream_init=False,
        organ_ids=["auto_transmission"],
        shipped_config_override=copy.deepcopy(cruise_cfg),
        config_override=None,
    )
    assert _organ_by_id(report_cruise, "auto_transmission")["verdict"] == "BYPASSED"


def test_downstream_transfer_gate_release_workflow_installed_wheel_vs_checkout(tmp_path: Path) -> None:
    from fractalpus.downstream_transfer_gate import _check_release_workflow_windows_binaries_parity

    wheel_dir = tmp_path / "venv" / "Lib" / "site-packages" / "fractalpus"
    wheel_dir.mkdir(parents=True)
    wheel_res = _check_release_workflow_windows_binaries_parity(wheel_dir)
    assert wheel_res["ok"] is True
    assert wheel_res["evidence"].get("skipped") is True
    assert wheel_res["evidence"].get("mode") == "installed_wheel"

    checkout_dir = tmp_path / "src_checkout"
    (checkout_dir / "fractalpus").mkdir(parents=True)
    (checkout_dir / "pyproject.toml").write_text("[project]\nname='fractalpus'\n", encoding="utf-8")
    (checkout_dir / "fractalpus" / "_build_backend.py").write_text("", encoding="utf-8")
    checkout_res = _check_release_workflow_windows_binaries_parity(checkout_dir)
    assert checkout_res["ok"] is False
    assert checkout_res["evidence"].get("mode") == "repo_checkout"


def test_doctor_fix_dry_run_exits_zero_without_mutation(tmp_path: Path, capsys: Any) -> None:
    import argparse

    from fractalpus.commands.doctor_cmd import cmd_doctor, register_parser

    (tmp_path / ".ops").mkdir(parents=True)
    lock_path = tmp_path / ".ops" / "fractalpus.lock.json"
    original_lock = '{"installed_version": "0.0.1"}\n'
    lock_path.write_text(original_lock, encoding="utf-8")

    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    register_parser(sub)
    args = parser.parse_args(["doctor", "--repo", str(tmp_path), "--fix", "--dry-run", "--json"])
    rc = cmd_doctor(args)
    captured = capsys.readouterr()

    assert rc in {0, 1}
    payload = json.loads(captured.out)
    assert payload["dry_run"] is True
    assert lock_path.read_text(encoding="utf-8") == original_lock


def test_budget_ledger_privacy_fresh_uninitialized_clone_vs_initialized_repo(tmp_path: Path) -> None:
    healthy = _healthy_config()

    # 1. Fresh uninitialized external git clone (no .ops/, no AGENTS.md, no .gitignore privacy lines)
    fresh = tmp_path / "fresh_clone"
    (fresh / ".git").mkdir(parents=True)
    (fresh / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
    fresh_report = run_organ_activation_audit(
        repo_root=fresh,
        include_downstream_init=False,
        organ_ids=["budget_ledger_privacy"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=copy.deepcopy(healthy),
    )
    fresh_organ = _organ_by_id(fresh_report, "budget_ledger_privacy")
    assert fresh_organ["levels"]["l1_config_default_on"]["status"] == "pass"
    assert fresh_organ["levels"]["l1_config_default_on"]["evidence"].get("uninitialized_repo") is True
    assert fresh_organ["verdict"] in {"ACTIVE_DEFAULT", "ACTIVE_LIVE"}
    assert fresh_organ["invoked"] == 0
    assert fresh_report["failing_organs"] == ["budget_ledger_privacy"]
    assert fresh_report["ok"] is False

    # 2. Fresh uninitialized clone with disabled safety_rails still fails closed BYPASSED
    bad_rails = copy.deepcopy(healthy)
    bad_rails["safety_rails"]["block_force_push"] = False
    bad_report = run_organ_activation_audit(
        repo_root=fresh,
        include_downstream_init=False,
        organ_ids=["budget_ledger_privacy"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=bad_rails,
    )
    assert _organ_by_id(bad_report, "budget_ledger_privacy")["verdict"] == "BYPASSED"
    assert bad_report["ok"] is False

    # 3. Initialized repo (.ops/ present) missing .gitignore privacy patterns STILL fails closed HALF_WIRED
    initialized = tmp_path / "initialized_repo"
    (initialized / ".git").mkdir(parents=True)
    (initialized / ".ops").mkdir(parents=True)
    (initialized / ".gitignore").write_text("*.pyc\n", encoding="utf-8")
    init_report = run_organ_activation_audit(
        repo_root=initialized,
        include_downstream_init=False,
        organ_ids=["budget_ledger_privacy"],
        shipped_config_override=copy.deepcopy(healthy),
        config_override=copy.deepcopy(healthy),
    )
    assert _organ_by_id(init_report, "budget_ledger_privacy")["verdict"] == "HALF_WIRED"
    assert init_report["ok"] is False


def test_specialization_overlays_installed_wheel_bus_cells_resolution(tmp_path: Path) -> None:
    from fractalpus.organ_probes._common import OrganProbeContext
    from fractalpus.organ_probes.specialization_overlays import (
        _find_bus_cells_dir,
        audit_specialization_overlays,
    )

    # 1. Installed wheel layout: <site_pkg>/fractalpus/_plugin_root/scripts/org_bus.py
    #    with sibling <site_pkg>/fractalpus/bus_cells/launch_cell.py referencing specialization_selector.
    site_pkg = tmp_path / "site_pkg"
    pkg_dir = site_pkg / "fractalpus"
    plugin_root = pkg_dir / "_plugin_root"
    (plugin_root / "scripts").mkdir(parents=True)
    wheel_bus = plugin_root / "scripts" / "org_bus.py"
    wheel_bus.write_text("# thin launcher delegating to fractalpus.bus_cells\n", encoding="utf-8")

    (pkg_dir / "bus_cells").mkdir(parents=True)
    (pkg_dir / "bus_cells" / "launch_cell.py").write_text(
        "from fractalpus import specialization_selector\n", encoding="utf-8"
    )
    (pkg_dir / "specialization_selector.py").write_text("SELECTOR_READY = True\n", encoding="utf-8")

    downstream_repo = tmp_path / "downstream_repo"
    downstream_repo.mkdir()

    resolved = _find_bus_cells_dir(downstream_repo, plugin_root, wheel_bus)
    assert resolved == pkg_dir / "bus_cells"

    # End-to-end probe passes L2 when bus_cells is resolved from installed-wheel layout.
    spec = next(o for o in ORGANS_REGISTRY if o["id"] == "specialization_overlays")
    healthy = _healthy_config()
    ctx = OrganProbeContext(
        spec=spec,
        repo_root=downstream_repo,
        package_root=plugin_root,
        shipped_cfg=copy.deepcopy(healthy),
        active_cfg=copy.deepcopy(healthy),
        init_res=None,
        has_prior_waves=False,
    )
    result = audit_specialization_overlays(ctx)
    assert result["levels"]["l2_zero_flag_runtime"]["status"] == "pass"
    assert result["verdict"] in {"ACTIVE_DEFAULT", "ACTIVE_LIVE"}

    # 2. Repo-local stub scripts/org_bus.py without fractalpus/bus_cells still returns None.
    stub_repo = tmp_path / "stub_repo"
    (stub_repo / "scripts").mkdir(parents=True)
    stub_bus = stub_repo / "scripts" / "org_bus.py"
    stub_bus.write_text("# repo-local stub without bus_cells\n", encoding="utf-8")
    assert _find_bus_cells_dir(stub_repo, plugin_root, stub_bus) is None


def test_census_rejects_missing_or_invalid_operational_credit_from_verified_effective(
    tmp_path: Path,
) -> None:
    from fractalpus.octopus_ledger.census import run_organ_census

    pkg = tmp_path / "fractalpus"
    pkg.mkdir(parents=True)
    for name in ("verified_ok", "missing_credit", "bool_credit", "zero_credit"):
        (pkg / f"{name}.py").write_text("VALUE = 1\n", encoding="utf-8")

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    rows = [
        {"organ_id": "fractalpus.verified_ok", "state": "invoked", "provenance": "live_execution", "execution_mode": "live"},
        {"organ_id": "fractalpus.verified_ok", "state": "effective", "provenance": "live_execution", "execution_mode": "live", "detail": {"operational_credit": 1.0}},
        {"organ_id": "fractalpus.missing_credit", "state": "invoked", "provenance": "live_execution", "execution_mode": "live"},
        {"organ_id": "fractalpus.missing_credit", "state": "effective", "provenance": "live_execution", "execution_mode": "live", "detail": {}},
        {"organ_id": "fractalpus.bool_credit", "state": "invoked", "provenance": "live_execution", "execution_mode": "live"},
        {"organ_id": "fractalpus.bool_credit", "state": "effective", "provenance": "live_execution", "execution_mode": "live", "detail": {"operational_credit": True}},
        {"organ_id": "fractalpus.zero_credit", "state": "invoked", "provenance": "live_execution", "execution_mode": "live"},
        {"organ_id": "fractalpus.zero_credit", "state": "effective", "provenance": "live_execution", "execution_mode": "live", "detail": {"operational_credit": 0.0}},
        # Duplicate legacy rows without event_id: row 1 synthetic_test must NOT bypass filter.
        {"organ_id": "fractalpus.zero_credit", "state": "effective", "provenance": "synthetic_test"},
        {"organ_id": "fractalpus.zero_credit", "state": "effective"},
    ]
    (ops_dir / "capability_ledger.jsonl").write_text(
        "\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8"
    )

    report = run_organ_census(tmp_path)
    by_id = {row["organ_id"]: row for row in report["organs"]}
    assert by_id["fractalpus.verified_ok"]["operational_credit"] == 1.0
    assert by_id["fractalpus.missing_credit"]["operational_credit"] == 0.0
    assert by_id["fractalpus.bool_credit"]["operational_credit"] == 0.0
    assert by_id["fractalpus.zero_credit"]["operational_credit"] == 0.0
    assert by_id["fractalpus.zero_credit"]["effective"] == 2


def test_plumbing_receipts_and_zero_seeded_day0_do_not_inflate_effectiveness(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    import io
    import sys

    scripts_dir = str(REPO_ROOT / "scripts")
    if scripts_dir not in sys.path:
        sys.path.insert(0, scripts_dir)
    import org_bus

    # Warm up lazy circuit registration before pointing FRACTALPUS_OPS_DIR at ops_dir
    # so only permit acquire, plumbing GetConversation RPC, and 0-seed day0 receipts are captured.
    org_bus.get_cs_circuit_registry()

    from fractalpus.bus_cells import cs_transport_cell
    from fractalpus.infra.resilience import CircuitRegistry
    from fractalpus.octopus_bootstrap import day0
    from fractalpus.octopus_ledger.census import run_organ_census
    from fractalpus.octopus_ledger.emitter import read_ledger_events

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    # 1. CircuitRegistry permit acquisition is plumbing, never effective.
    reg = CircuitRegistry()
    permit = reg.acquire("conversation_service", key="GetConversation")
    assert permit is not None

    # 2. Pure plumbing RPC read (GetConversation) is non-effective and NOT a crash.
    monkeypatch.setenv("ANTIGRAVITY_LS_ADDRESS", "127.0.0.1:9")
    monkeypatch.setenv("ANTIGRAVITY_CSRF_TOKEN", "test-csrf-placeholder")

    class _FakeResp(io.BytesIO):
        def __enter__(self) -> _FakeResp:
            return self

        def __exit__(self, *_args: Any) -> bool:
            return False

    monkeypatch.setattr(
        cs_transport_cell.urllib.request,
        "urlopen",
        lambda *_a, **_kw: _FakeResp(b'{"conversation": {}}'),
    )
    resp = cs_transport_cell.call_cs("GetConversation", {"conversationId": "00000000-0000-0000-0000-000000000001"})
    assert resp == {"conversation": {}}

    # 3. 0-seeded smartscripts_seed in day0 emits honest non-effective receipts only.
    written = day0._emit_ledger_receipts(
        tmp_path,
        "day0-zero-seed",
        [("smartscripts_seed", "smartscript", 1.5, {"seeded": [], "preserved": ["pulse"]})],
    )
    assert written == 2

    events = read_ledger_events(ops_dir=ops_dir)
    assert events
    assert [e for e in events if e["event_type"] == "effective"] == []

    permit_events = [
        e for e in events
        if e["organ_id"] == "fractalpus.infra.resilience"
        and e["detail"].get("action") == "acquire_permit"
    ]
    assert permit_events
    assert permit_events[0]["event_type"] != "effective"
    assert permit_events[0]["detail"]["operational_credit"] == 0.0
    assert permit_events[0]["detail"]["plumbing"] is True
    assert permit_events[0]["execution_mode"] == "live"

    rpc_events = [
        e for e in events
        if e["organ_id"] == "fractalpus.bus_cells.cs_transport_cell"
        and e["detail"].get("action") == "call_cs"
    ]
    assert rpc_events
    assert rpc_events[0]["event_type"] != "effective"
    assert rpc_events[0]["detail"]["operational_credit"] == 0.0
    assert rpc_events[0]["detail"]["plumbing"] is True
    assert rpc_events[0]["detail"]["decision_effect"]["crash_count"] == 0

    seed_events = [e for e in events if e["capability_id"] == "smartscripts_seed"]
    assert {e["state"] for e in seed_events} == {"available", "enabled"}
    assert all(e["effectiveness_state"] == "attempted" for e in seed_events)
    assert all(e["operational_credit"] == 0.0 for e in seed_events)

    # 4. Census ignores plumbing receipts for effectiveness uplift.
    report = run_organ_census(tmp_path)
    assert report["ledger_summary"]["effective_events"] == 0
    assert report["counts"]["effective_live"] == 0


def test_private_helpers_excluded_from_backlog_and_active_organs_reconcile_closed(
    tmp_path: Path,
) -> None:
    from fractalpus.effective_work import load_integration_backlog, upsert_integration_backlog
    from fractalpus.octopus_ledger.census import run_organ_census

    for rel in (
        "fractalpus/_private_helper.py",
        "fractalpus/sub_private/_internal.py",
        "fractalpus/active_organ.py",
        "fractalpus/invoked_organ.py",
        "fractalpus/open_organ.py",
    ):
        p = tmp_path / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_text("VALUE = 1\n", encoding="utf-8")

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    upsert_integration_backlog(
        ops_dir,
        [
            {"organ_id": "fractalpus._private_helper", "kind": "python_module", "rel_path": "fractalpus/_private_helper.py"},
            {"organ_id": "fractalpus.active_organ", "kind": "python_module", "rel_path": "fractalpus/active_organ.py"},
            {"organ_id": "fractalpus.invoked_organ", "kind": "python_module", "rel_path": "fractalpus/invoked_organ.py"},
            {"item_id": "subsystem:fractalpus.sub_private", "organ_id": "fractalpus.sub_private", "kind": "subsystem"},
        ],
        source="census",
    )
    ledger_rows = [
        {"organ_id": "fractalpus.active_organ", "state": "invoked", "provenance": "live_execution", "execution_mode": "live"},
        {"organ_id": "fractalpus.active_organ", "state": "effective", "provenance": "live_execution", "execution_mode": "live", "detail": {"operational_credit": 1.0}},
        {"organ_id": "fractalpus.invoked_organ", "state": "invoked", "provenance": "live_execution", "execution_mode": "live"},
    ]
    (ops_dir / "capability_ledger.jsonl").write_text(
        "\n".join(json.dumps(r) for r in ledger_rows) + "\n", encoding="utf-8"
    )

    report = run_organ_census(tmp_path)
    gap_ids = {g["organ_id"] for g in report["integration_gaps"]}
    assert "fractalpus._private_helper" not in gap_ids
    assert "fractalpus.sub_private._internal" not in gap_ids
    sub_gap_ids = {g["item_id"] for g in report["unwired_subsystem_gaps"]}
    assert "subsystem:fractalpus.sub_private" not in sub_gap_ids

    backlog = load_integration_backlog(ops_dir)["entries"]
    assert "fractalpus._private_helper" not in backlog
    assert "fractalpus.sub_private._internal" not in backlog
    assert backlog["subsystem:fractalpus.sub_private"]["status"] == "resolved"
    assert backlog["fractalpus.active_organ"]["status"] == "resolved"
    assert backlog["fractalpus.invoked_organ"]["status"] == "resolved"
    assert backlog["fractalpus.open_organ"]["status"] == "open"
    assert backlog["fractalpus.open_organ"]["operational_credit"] == 0.0
    assert backlog["fractalpus.open_organ"]["compost_eligible"] is False
