"""Behavioral tests for the ``fractalpus roles`` CLI cell and ``role-evolver`` pack."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import cli_cells
from fractalpus.commands.cli_cells import roles_cmd_cell
from fractalpus.smartscripts import pack_loader


def _run_roles_json(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    rc = roles_cmd_cell.passthrough_dispatch(["roles", *argv])
    out = capsys.readouterr().out.strip()
    payload = json.loads(out) if out else {}
    return rc, payload


def test_roles_cli_cell_auto_discovered_and_dispatchable(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    cells = cli_cells.discover_cli_cells()
    discovered_names = {
        spec.name
        for mod in cells
        if (spec := getattr(mod, "COMMAND_SPEC", None)) is not None
    }
    assert "roles" in discovered_names

    rc = cli_cells.dispatch_cli_cells_passthrough(["roles", "list", "--repo", str(tmp_path), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out.strip())
    assert payload["ok"] is True
    assert payload["command"] == "roles list"
    assert isinstance(payload["roles"], list)


def test_mint_dry_run_detects_python_stack_without_writing(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")

    rc, payload = _run_roles_json(
        capsys,
        ["mint", "--repo", str(tmp_path), "--role-id", "py-reviewer", "--dry-run", "--json"],
    )
    assert rc == 0
    assert payload["ok"] is True
    assert payload["dry_run"] is True
    assert payload["wrote"] is False
    assert payload["firewall_ok"] is True
    assert payload["char_count"] <= roles_cmd_cell.ROLE_SPEC_MAX_CHARS
    assert "python:pyproject.toml" in payload["stack_signals"]
    assert not (tmp_path / ".ops" / "roles").exists()


def test_mint_list_and_inspect_roundtrip(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    (tmp_path / "pyproject.toml").write_text('[project]\nname = "demo"\n', encoding="utf-8")

    rc_mint, minted = _run_roles_json(
        capsys,
        [
            "mint",
            "--repo",
            str(tmp_path),
            "--role-id",
            "py-architect",
            "--slug",
            "py-architect",
            "--ttl-days",
            "14",
            "--json",
        ],
    )
    assert rc_mint == 0
    assert minted["wrote"] is True
    role_file = tmp_path / ".ops" / "roles" / "py-architect.md"
    assert role_file.is_file()
    raw_text = role_file.read_text(encoding="utf-8")
    assert len(raw_text) <= roles_cmd_cell.ROLE_SPEC_MAX_CHARS
    assert raw_text.startswith("---\n")
    assert 'role_id: "py-architect"' in raw_text

    rc_list, listed = _run_roles_json(capsys, ["list", "--repo", str(tmp_path), "--json"])
    assert rc_list == 0
    by_id = {r["role_id"]: r for r in listed["roles"]}
    assert "py-architect" in by_id
    entry = by_id["py-architect"]
    assert entry["discovery_tier"] == "repo_ops"
    assert entry["firewall_ok"] is True
    assert "metrics" in entry
    assert "posterior_mean" in entry["metrics"]

    rc_insp, inspected = _run_roles_json(
        capsys,
        ["inspect", "py-architect", "--repo", str(tmp_path), "--json"],
    )
    assert rc_insp == 0
    assert inspected["role_id"] == "py-architect"
    assert inspected["discovery_tier"] == "repo_ops"
    assert Path(inspected["path"]).resolve() == role_file.resolve()
    assert inspected["firewall_ok"] is True
    assert inspected["firewall_status"] == "ok"


def test_inspect_nonexistent_role_returns_nonzero(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc = roles_cmd_cell.passthrough_dispatch(
        ["roles", "inspect", "does-not-exist", "--repo", str(tmp_path)]
    )
    _ = capsys.readouterr()
    assert rc != 0


def test_score_reads_seeded_bandit_state_and_outcomes(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    roles_dir = tmp_path / ".ops" / "roles"
    roles_dir.mkdir(parents=True, exist_ok=True)
    (roles_dir / "bandit_state.json").write_text(
        json.dumps(
            {
                "roles": {
                    "alpha-role": {
                        "alpha": 9.0,
                        "beta": 3.0,
                        "trials": 10,
                        "e_value": 4.25,
                        "scar_recurrence": 2,
                    }
                }
            }
        ),
        encoding="utf-8",
    )
    outcomes = [
        {"role_id": "beta-role", "ok": True, "outcome": "pass"},
        {"role_id": "beta-role", "ok": False, "outcome": "scar", "scar": True},
    ]
    (roles_dir / "outcomes.jsonl").write_text(
        "\n".join(json.dumps(row) for row in outcomes) + "\n",
        encoding="utf-8",
    )

    rc, payload = _run_roles_json(capsys, ["score", "--repo", str(tmp_path), "--json"])
    assert rc == 0
    by_id = {row["role_id"]: row for row in payload["scores"]}
    assert "alpha-role" in by_id
    assert "beta-role" in by_id

    alpha = by_id["alpha-role"]
    assert alpha["alpha"] == 9.0
    assert alpha["beta"] == 3.0
    assert alpha["posterior_mean"] == 0.75
    assert alpha["trials"] == 10
    assert alpha["e_value"] == 4.25
    assert alpha["scar_recurrence"] == 2
    assert alpha["source"] == "bandit_state"

    beta = by_id["beta-role"]
    assert beta["alpha"] == 2.0
    assert beta["beta"] == 2.0
    assert beta["posterior_mean"] == 0.5
    assert beta["trials"] == 2
    assert beta["scar_recurrence"] == 1
    assert beta["source"] == "outcomes_jsonl"


def test_evolve_dry_run_previews_shadow_version_without_mutation(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    roles_dir = tmp_path / ".ops" / "roles"
    roles_dir.mkdir(parents=True, exist_ok=True)
    role_file = roles_dir / "evolver-target.md"
    role_file.write_text(
        "---\n"
        'role_id: "evolver-target"\n'
        "version: 1\n"
        'state: "active"\n'
        "max_chars: 1200\n"
        'expiry_utc: "2099-01-01T00:00:00Z"\n'
        "---\n\n# Evolver Target\n",
        encoding="utf-8",
    )
    before_files = sorted(p.name for p in roles_dir.iterdir())

    rc, payload = _run_roles_json(
        capsys,
        ["evolve", "--repo", str(tmp_path), "--role-id", "evolver-target", "--dry-run", "--json"],
    )
    assert rc == 0
    assert payload["dry_run"] is True
    assert payload["provenance"] == "s0_deterministic"
    assert payload["unkeyed_status"] == "UNVERIFIED_OFFLINE"
    assert payload["count"] == 1
    draft = payload["drafts"][0]
    assert draft["role_id"] == "evolver-target"
    assert draft["from_version"] == 1
    assert draft["to_version"] == 2
    assert draft["state"] == "shadow"
    assert draft["wrote"] is False
    assert sorted(p.name for p in roles_dir.iterdir()) == before_files


def test_prune_dry_run_and_real_move_to_retired(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    roles_dir = tmp_path / ".ops" / "roles"
    roles_dir.mkdir(parents=True, exist_ok=True)
    expired = roles_dir / "stale-role.md"
    expired.write_text(
        "---\n"
        'role_id: "stale-role"\n'
        "version: 1\n"
        'state: "active"\n'
        "max_chars: 1200\n"
        'expiry_utc: "2020-01-01T00:00:00Z"\n'
        "---\n\n# Stale\n",
        encoding="utf-8",
    )
    active = roles_dir / "fresh-role.md"
    active.write_text(
        "---\n"
        'role_id: "fresh-role"\n'
        "version: 1\n"
        'state: "active"\n'
        "max_chars: 1200\n"
        'expiry_utc: "2099-01-01T00:00:00Z"\n'
        "---\n\n# Fresh\n",
        encoding="utf-8",
    )

    rc_dry, dry = _run_roles_json(
        capsys,
        ["prune", "--repo", str(tmp_path), "--dry-run", "--json"],
    )
    assert rc_dry == 0
    assert dry["dry_run"] is True
    assert dry["count"] == 1
    assert dry["pruned"][0]["role_id"] == "stale-role"
    assert dry["pruned"][0]["moved"] is False
    assert expired.is_file()
    assert active.is_file()

    rc_real, real = _run_roles_json(capsys, ["prune", "--repo", str(tmp_path), "--json"])
    assert rc_real == 0
    assert real["dry_run"] is False
    assert real["count"] == 1
    assert real["pruned"][0]["role_id"] == "stale-role"
    assert real["pruned"][0]["moved"] is True
    assert not expired.exists()
    assert (roles_dir / "_retired" / "stale-role.md").is_file()
    assert active.is_file()


def test_inspect_detects_firewall_violation_over_1200_chars(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    roles_dir = tmp_path / ".ops" / "roles"
    roles_dir.mkdir(parents=True, exist_ok=True)
    oversized = roles_dir / "too-big.md"
    oversized.write_text(
        "---\n"
        'role_id: "too-big"\n'
        "version: 1\n"
        'state: "active"\n'
        "max_chars: 1200\n"
        'expiry_utc: "2099-01-01T00:00:00Z"\n'
        "---\n\n"
        + ("x" * 1300)
        + "\n",
        encoding="utf-8",
    )

    rc, inspected = _run_roles_json(
        capsys,
        ["inspect", "too-big", "--repo", str(tmp_path), "--json"],
    )
    assert rc == 0
    assert inspected["role_id"] == "too-big"
    assert inspected["char_count"] > roles_cmd_cell.ROLE_SPEC_MAX_CHARS
    assert inspected["firewall_ok"] is False
    assert inspected["firewall_status"] == "violation"


def test_role_evolver_declarative_pack_discovered_and_valid() -> None:
    pack_loader.clear_pack_cache()
    discovered = pack_loader.discover_declarative_packs()
    assert "role-evolver" in discovered

    manifest = pack_loader.load_declarative_pack("role-evolver")
    assert manifest is not None
    validation = pack_loader.validate_pack_manifest(manifest)
    assert validation["ok"] is True
    assert manifest["schema_version"] == "smartscript.v2.1"
    assert manifest["effect_row"] == ["read_only"]
    assert manifest["uri"] == "depot://library/role-evolver"
