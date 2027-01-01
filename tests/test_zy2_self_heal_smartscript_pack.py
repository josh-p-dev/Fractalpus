"""Tests for the composable $0 `self-heal-and-verify` ops SmartScript pack (#7914)."""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.ops_pack import (
    OPS_SMARTSCRIPT_IDS,
    SELF_HEAL_AND_VERIFY_CHECKLIST,
    list_ops_pack_specs,
    run_ops_pack_skill,
    run_self_heal_and_verify,
)
from fractalpus.smartscripts.pack_loader import (
    discover_declarative_packs,
    load_declarative_pack,
    seal_pack_manifest,
    validate_pack_manifest,
    verify_pack_manifest,
)


def test_pack_manifest_schema_and_seal_parity() -> None:
    manifest = load_declarative_pack("self-heal-and-verify", category="ops")
    validation = validate_pack_manifest(manifest)
    assert validation["ok"] is True, validation
    assert manifest["schema_version"] == "smartscript.v2"
    assert manifest["id"] == "self-heal-and-verify"
    assert manifest["category"] == "ops"
    assert manifest["mutating"] is False
    assert manifest["default_dry_run"] is True
    assert tuple(manifest["checklist"]) == SELF_HEAL_AND_VERIFY_CHECKLIST

    seal = seal_pack_manifest(manifest)
    assert seal["ok"] is True
    assert len(seal["sha256"]) == 64

    sealed = dict(manifest, seal_sha256=seal["sha256"])
    verified = verify_pack_manifest(sealed, expected_sha256=seal["sha256"])
    assert verified["ok"] is True
    assert verified["verified"] is True

    tampered = dict(sealed, description="tampered description")
    tampered_check = verify_pack_manifest(tampered, expected_sha256=seal["sha256"])
    assert tampered_check["ok"] is False
    assert tampered_check["verified"] is False


def test_ops_pack_registration_and_discoverability() -> None:
    assert "self-heal-and-verify" in OPS_SMARTSCRIPT_IDS
    specs = list_ops_pack_specs()
    spec_ids = {str(spec.get("id") or "") for spec in specs}
    assert "self-heal-and-verify" in spec_ids

    dispatched = run_ops_pack_skill("self-heal-and-verify", dry_run=True, use_jev=False)
    assert dispatched["skill_id"] == "self-heal-and-verify"
    assert dispatched["exit_code"] == 0
    assert dispatched["healthy"] is True


def test_dry_run_returns_all_checks_at_zero_cost() -> None:
    jev_called = False

    def _fail_if_jev_called(**_kwargs: Any) -> dict[str, Any]:
        nonlocal jev_called
        jev_called = True
        return {"outcome": "healthy"}

    result = run_self_heal_and_verify(dry_run=True, use_jev=False, jev_fn=_fail_if_jev_called)
    assert result["healthy"] is True
    assert result["dry_run"] is True
    assert jev_called is False
    assert result["gears"]["S1"]["jev_used"] is False
    assert result["gears"]["S1"]["status"] == "early_exit_s0_clean"

    checks = result["gears"]["S0"]["checks"]
    for item in SELF_HEAL_AND_VERIFY_CHECKLIST:
        assert item in checks
        assert checks[item]["status"] == "dry_run"


def test_failure_propagation_via_checks_override() -> None:
    result = run_self_heal_and_verify(
        dry_run=True,
        use_jev=False,
        checks_override={"shadow-check": {"checked": True, "status": "fail"}},
    )
    assert result["healthy"] is False
    assert result["gears"]["S0"]["failing_checks"] == ["shadow-check"]
    assert result["gears"]["S0"]["checks"]["shadow-check"]["status"] == "fail"


def test_failure_propagation_via_runner() -> None:
    calls: list[list[str]] = []

    def _fake_runner(argv: Sequence[str], *, cwd: Path | str | None = None) -> tuple[int, str, str]:
        del cwd
        calls.append(list(argv))
        if argv == ["git", "status", "--porcelain"]:
            return 1, "", "simulated dirty failure"
        return 0, "ok", ""

    result = run_self_heal_and_verify(dry_run=False, use_jev=False, runner=_fake_runner)
    assert len(calls) == 4
    assert result["healthy"] is False
    assert result["gears"]["S0"]["failing_checks"] == ["worktree_hygiene"]
    assert result["gears"]["S0"]["checks"]["worktree_hygiene"]["exit_code"] == 1
    assert result["gears"]["S0"]["checks"]["doctor"]["status"] == "ok"


def test_all_ops_packs_still_load_cleanly() -> None:
    declarative_ids = set(discover_declarative_packs(category="ops").keys())
    checked = [pack_id for pack_id in OPS_SMARTSCRIPT_IDS if pack_id in declarative_ids]
    assert "self-heal-and-verify" in checked
    for pack_id in checked:
        manifest = load_declarative_pack(pack_id, category="ops")
        assert validate_pack_manifest(manifest)["ok"] is True, pack_id
