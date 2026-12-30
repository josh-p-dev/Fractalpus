"""Tests for cross-project SmartScript v2 compounding."""

from __future__ import annotations

import copy
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus import cli, commands
from fractalpus.smartscripts.cross_project_compounding import (
    REDACTED_PATH_PLACEHOLDER,
    REDACTED_SECRET_PLACEHOLDER,
    REPO_ROOT_PLACEHOLDER,
    SMARTSCRIPT_V2_SCHEMA,
    TRANSFER_SCHEMA_VERSION,
    BundleIntegrityError,
    SanitizationLeakError,
    compute_sha256_digest,
    export_compounding_bundle,
    import_compounding_bundle,
    run_cross_project_compounding,
    verify_bundle_integrity,
)


def _make_graduated_pack(
    pack_id: str,
    *,
    steps: list[dict[str, Any]] | None = None,
    metadata: dict[str, Any] | None = None,
    status: str = "graduated",
    graduated: bool = True,
) -> dict[str, Any]:
    return {
        "schema_version": SMARTSCRIPT_V2_SCHEMA,
        "pack_id": pack_id,
        "skill_id": f"skill.{pack_id}",
        "name": f"Pack {pack_id}",
        "version": "2.0.0",
        "status": status,
        "graduated": graduated,
        "steps": steps
        if steps is not None
        else [{"type": "noop", "label": f"run-{pack_id}"}],
        "metadata": metadata if metadata is not None else {"origin": "unit-test"},
    }


def _write_pack(repo: Path, pack: dict[str, Any]) -> Path:
    store = repo / ".ops" / "smartscripts"
    store.mkdir(parents=True, exist_ok=True)
    path = store / f"{pack['pack_id']}.json"
    path.write_text(json.dumps(pack, indent=2), encoding="utf-8")
    return path


def _dynamic_secret_token() -> str:
    # Build dynamically so no literal key prefix+secret exists in source.
    prefix = "s" + "k" + "-"
    body = "proj-" + "A1b2C3d4E5f6G7h8I9j0K1l2"
    return prefix + body


def _dynamic_win_home_path() -> str:
    # Build dynamically so no literal Windows user profile path exists in source.
    drive = "C:" + chr(92)
    return drive + "Users" + chr(92) + "example" + chr(92) + "secrets" + chr(92) + "cfg.json"


def _dynamic_posix_home_path() -> str:
    sep = "/"
    return sep + "home" + sep + "example" + sep + "workspace" + sep + "notes.txt"


def test_organ_wiring_gate_cli_subcommands(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """ORGAN_WIRING_GATE: verify command registration and all CLI subcommands."""
    if hasattr(commands, "COMMAND_REGISTRY"):
        assert "smartscript-compound" in commands.COMMAND_REGISTRY
    elif hasattr(commands, "get_command_specs"):
        names = {spec.name for spec in commands.get_command_specs()}
        assert "smartscript-compound" in names
    elif hasattr(commands, "load_command_specs"):
        names = {spec.name for spec in commands.load_command_specs()}
        assert "smartscript-compound" in names
    else:
        parser = cli.build_parser()
        # Membership check on subparsers without exact equality.
        subparser_choices: set[str] = set()
        for action in parser._actions:
            if getattr(action, "choices", None):
                subparser_choices.update(action.choices.keys())
        assert "smartscript-compound" in subparser_choices

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    _write_pack(repo_a, _make_graduated_pack("alpha"))
    _write_pack(repo_a, _make_graduated_pack("beta"))

    bundle_path = tmp_path / "bundle.json"
    report_path = tmp_path / "report.json"

    # export
    rc = cli.main(
        [
            "smartscript-compound",
            "export",
            "--source-repo",
            str(repo_a),
            "--output",
            str(bundle_path),
            "--source-label",
            "repo-a",
            "--json",
        ]
    )
    assert rc == 0
    export_data = json.loads(capsys.readouterr().out)
    assert export_data["schema_version"] == TRANSFER_SCHEMA_VERSION
    assert export_data["pack_count"] == 2
    assert bundle_path.exists()

    # verify
    rc = cli.main(
        [
            "smartscript-compound",
            "verify",
            "--bundle",
            str(bundle_path),
            "--json",
        ]
    )
    assert rc == 0
    verify_data = json.loads(capsys.readouterr().out)
    assert verify_data["ok"] is True
    assert verify_data["pack_count"] == 2

    # import
    rc = cli.main(
        [
            "smartscript-compound",
            "import",
            "--bundle",
            str(bundle_path),
            "--target-repo",
            str(repo_b),
            "--json",
        ]
    )
    assert rc == 0
    import_data = json.loads(capsys.readouterr().out)
    assert import_data["ok"] is True
    assert import_data["imported_count"] == 2
    assert (repo_b / ".ops" / "smartscripts" / "alpha.json").exists()
    assert (repo_b / ".ops" / "smartscripts" / "beta.json").exists()

    # run
    rc = cli.main(
        [
            "smartscript-compound",
            "run",
            "--source-repo",
            str(repo_a),
            "--target-repo",
            str(repo_b),
            "--bundle",
            str(tmp_path / "run_bundle.json"),
            "--report",
            str(report_path),
            "--json",
        ]
    )
    assert rc == 0
    run_data = json.loads(capsys.readouterr().out)
    assert run_data["ok"] is True
    assert report_path.exists()
    delta = run_data["delta"]
    assert delta["zero_dollar_hit_ratio_after"] > delta["zero_dollar_hit_ratio_before"]
    assert delta["zero_dollar_hit_delta"] > 0
    assert delta["wall_ms_saved"] >= 0
    assert delta["speedup_factor"] > 1.0
    assert delta["tokens_saved"] > 0
    assert delta["cost_usd_saved"] > 0


def test_end_to_end_cross_project_compounding(tmp_path: Path) -> None:
    """Export from Repo A, verify, import into Repo B, execute, measure delta."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    _write_pack(
        repo_a,
        _make_graduated_pack(
            "lint_check",
            steps=[{"type": "echo", "message": "lint ok"}],
        ),
    )
    _write_pack(
        repo_a,
        _make_graduated_pack(
            "unit_smoke",
            steps=[{"type": "noop", "label": "smoke"}],
        ),
    )
    # Ungraduated pack should be excluded by default.
    _write_pack(
        repo_a,
        _make_graduated_pack(
            "draft_wip",
            status="draft",
            graduated=False,
        ),
    )

    bundle_path = tmp_path / "transfer.json"
    result = run_cross_project_compounding(
        repo_a,
        repo_b,
        bundle_path=bundle_path,
    )

    assert result["ok"] is True
    assert bundle_path.exists()
    assert result["bundle"]["pack_count"] == 2
    assert result["verification"]["ok"] is True
    assert result["import"]["imported_count"] == 2
    assert result["execution"]["executed_count"] == 2

    delta = result["delta"]
    assert delta["zero_dollar_hit_ratio_after"] > delta["zero_dollar_hit_ratio_before"]
    assert delta["zero_dollar_hit_delta"] > 0
    assert delta["wall_ms_saved"] >= 0
    assert delta["speedup_factor"] > 1.0
    assert delta["tokens_saved"] > 0
    assert delta["cost_usd_saved"] > 0


def test_tamper_detection_pack_and_manifest(tmp_path: Path) -> None:
    """Tampering with either a pack payload or manifest_sha256 is rejected."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()
    _write_pack(repo_a, _make_graduated_pack("signed_pack"))

    bundle = export_compounding_bundle(repo_a)
    assert verify_bundle_integrity(bundle)["ok"] is True

    # Tamper with pack payload.
    bad_pack_bundle = copy.deepcopy(bundle)
    bad_pack_bundle["packs"][0]["pack"]["name"] = "TAMPERED"
    verdict = verify_bundle_integrity(bad_pack_bundle)
    assert verdict["ok"] is False
    assert verdict["errors"]
    with pytest.raises(BundleIntegrityError):
        import_compounding_bundle(bad_pack_bundle, repo_b)

    # Tamper with manifest_sha256.
    bad_manifest_bundle = copy.deepcopy(bundle)
    bad_manifest_bundle["manifest_sha256"] = "0" * 64
    verdict2 = verify_bundle_integrity(bad_manifest_bundle)
    assert verdict2["ok"] is False
    assert verdict2["errors"]
    with pytest.raises(BundleIntegrityError):
        import_compounding_bundle(bad_manifest_bundle, repo_b)


def test_secret_and_path_scrubbing_and_import_defense_in_depth(tmp_path: Path) -> None:
    """Export scrubs secrets and local paths; import rejects unsanitized signed bundles."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    secret_val = _dynamic_secret_token()
    win_path = _dynamic_win_home_path()
    posix_path = _dynamic_posix_home_path()
    repo_file = str(repo_a / "config" / "app.json")

    dirty_pack = _make_graduated_pack(
        "dirty_pack",
        steps=[
            {"type": "echo", "message": f"using {repo_file} and {win_path} and {posix_path}"},
        ],
        metadata={
            "api_key": secret_val,
            "local_file": win_path,
            "posix_file": posix_path,
            "repo_file": repo_file,
        },
    )
    _write_pack(repo_a, dirty_pack)

    bundle = export_compounding_bundle(repo_a)
    summary = bundle["sanitization_summary"]
    assert summary["secrets_redacted"] >= 1
    assert summary["paths_normalized"] >= 3

    serialized = json.dumps(bundle)
    assert secret_val not in serialized
    assert win_path not in serialized
    assert posix_path not in serialized
    assert str(repo_a) not in serialized
    assert REDACTED_SECRET_PLACEHOLDER in serialized
    assert REDACTED_PATH_PLACEHOLDER in serialized
    assert REPO_ROOT_PLACEHOLDER in serialized

    assert verify_bundle_integrity(bundle)["ok"] is True

    # Defense-in-depth: craft a validly signed bundle that still contains a secret.
    unsanitized_entry = {
        "pack_id": dirty_pack["pack_id"],
        "pack": dirty_pack,
        "sha256": compute_sha256_digest(dirty_pack),
    }
    crafted: dict[str, Any] = {
        "schema_version": TRANSFER_SCHEMA_VERSION,
        "source_label": "crafted",
        "pack_count": 1,
        "packs": [unsanitized_entry],
        "sanitization_summary": {"secrets_redacted": 0, "paths_normalized": 0},
    }
    crafted["manifest_sha256"] = compute_sha256_digest(crafted)

    verdict = verify_bundle_integrity(crafted, check_sanitization=True, strict=False)
    assert verdict["ok"] is False
    with pytest.raises(SanitizationLeakError):
        import_compounding_bundle(crafted, repo_b)


def test_arbitrary_pack_scaling_zero_artificial_caps(tmp_path: Path) -> None:
    """Export and import 35 packs in one bundle to prove no artificial caps exist."""
    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    repo_a.mkdir()
    repo_b.mkdir()

    pack_count = 35
    for idx in range(pack_count):
        _write_pack(repo_a, _make_graduated_pack(f"pack_{idx:02d}"))

    bundle = export_compounding_bundle(repo_a)
    assert bundle["pack_count"] == pack_count
    assert len(bundle["packs"]) == pack_count
    assert verify_bundle_integrity(bundle)["ok"] is True

    imported = import_compounding_bundle(bundle, repo_b)
    assert imported["ok"] is True
    assert imported["imported_count"] == pack_count
    assert len(imported["imported_pack_ids"]) == pack_count
