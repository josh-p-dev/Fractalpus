from __future__ import annotations

import json
import sys
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = str(Path(__file__).resolve().parent.parent / "scripts")
if _SCRIPTS_DIR not in sys.path:
    sys.path.insert(0, _SCRIPTS_DIR)

import check_public_hygiene  # noqa: E402

_DEFAULT_CORE_ROLES = ("builder", "mutation_verifier")


def _write(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")


def _valid_overlay_entry(
    overlay_id: str = "evo_conc_fix",
    *,
    base_role_affinity: str = "builder",
    state: str = "ACTIVE",
    instructions_sha256: str = "b" * 64,
    firewall_sha: str = "a" * 64,
) -> dict[str, Any]:
    return {
        "overlay_id": overlay_id,
        "base_role_affinity": base_role_affinity,
        "state": state,
        "instructions_sha256": instructions_sha256,
        "boundary_firewall_receipt_sha256": firewall_sha,
    }


def _make_minimal_repo(
    tmp_path: Path,
    *,
    include_registry: bool = True,
    emergent_overlays: list[dict[str, Any]] | None = None,
    extra_role_md: dict[str, str] | None = None,
    valid_roles: tuple[str, ...] | None = None,
    composable_roles: tuple[str, ...] | None = None,
    overlay_jsonl_lines: list[dict[str, Any] | str] | None = None,
) -> Path:
    roles_valid = valid_roles if valid_roles is not None else _DEFAULT_CORE_ROLES
    roles_composable = composable_roles if composable_roles is not None else _DEFAULT_CORE_ROLES

    _write(
        tmp_path / "pyproject.toml",
        '[project]\nname = "demo-repo"\nversion = "1.0.0"\n',
    )
    _write(
        tmp_path / "plugin.json",
        json.dumps({"name": "demo-repo", "version": "1.0.0"}, indent=2) + "\n",
    )
    _write(
        tmp_path / "scripts" / "fractalpus_cli.py",
        (
            "import argparse\n\n"
            "def build_parser() -> argparse.ArgumentParser:\n"
            "    parser = argparse.ArgumentParser(prog='fractalpus')\n"
            "    subparsers = parser.add_subparsers(dest='command')\n"
            "    subparsers.add_parser('status')\n"
            "    return parser\n"
        ),
    )
    _write(
        tmp_path / "scripts" / "pcp_engine.py",
        (
            f"VALID_ROLES = {roles_valid!r}\n"
            'VALID_LEVELS = ("L0",)\n'
        ),
    )
    _write(
        tmp_path / "scripts" / "org_bus.py",
        f"COMPOSABLE_ROLES = {roles_composable!r}\n",
    )

    for role in _DEFAULT_CORE_ROLES:
        _write(tmp_path / "pcp" / "roles" / f"{role}.md", f"# Role: {role}\n")
    _write(tmp_path / "pcp" / "levels" / "L0.md", "# Level: L0\n")
    _write(tmp_path / "skills" / "demo" / "SKILL.md", "# Skill: demo\n")

    if extra_role_md:
        for role_name, content in extra_role_md.items():
            _write(tmp_path / "pcp" / "roles" / f"{role_name}.md", content)

    doc_text = (
        "# Demo Repo v1.0.0\n\n"
        "Run `fractalpus status`.\n"
        "Roles: builder, mutation_verifier.\n"
        "Skills: demo.\n"
    )
    for rel_doc in ("README.md", "llms.txt", "docs/AGENT-SETUP.md"):
        _write(tmp_path / rel_doc, doc_text)
    _write(tmp_path / "CHANGELOG.md", "# Changelog\n\n## [1.0.0]\n- Initial release.\n")

    if include_registry:
        registry_payload = {
            "core_roles": list(_DEFAULT_CORE_ROLES),
            "emergent_overlay_schema": {
                "required": [
                    "overlay_id",
                    "base_role_affinity",
                    "boundary_firewall_receipt_sha256",
                ]
            },
            "emergent_overlays": emergent_overlays if emergent_overlays is not None else [],
        }
        _write(
            tmp_path / "pcp" / "roles" / "registry.json",
            json.dumps(registry_payload, indent=2) + "\n",
        )

    if overlay_jsonl_lines is not None:
        encoded = [
            line if isinstance(line, str) else json.dumps(line)
            for line in overlay_jsonl_lines
        ]
        _write(
            tmp_path / ".ops" / "specialization" / "overlays.jsonl",
            "\n".join(encoded) + ("\n" if encoded else ""),
        )

    return tmp_path


def test_valid_emergent_overlay_passes_parity_and_doc_sync(tmp_path: Path) -> None:
    repo = _make_minimal_repo(
        tmp_path,
        include_registry=True,
        emergent_overlays=[_valid_overlay_entry("evo_conc_fix")],
        extra_role_md={"evo_conc_fix": "# Emergent Overlay: evo_conc_fix\n"},
    )

    summary, findings = check_public_hygiene._evaluate_doc_sync(repo, "1.0.0")
    rules = {f["rule"] for f in findings}

    assert "role_registry_mismatch" not in rules
    assert "doc_missing_pcp_role" not in rules
    assert summary["emergent_roles"] == ["evo_conc_fix"]


def test_unregistered_role_md_still_fails_role_registry_mismatch(tmp_path: Path) -> None:
    repo = _make_minimal_repo(
        tmp_path,
        include_registry=True,
        emergent_overlays=[],
        extra_role_md={"rogue_role": "# Rogue Role\n"},
    )

    _summary, findings = check_public_hygiene._evaluate_doc_sync(repo, "1.0.0")
    rules = [f["rule"] for f in findings]

    assert "role_registry_mismatch" in rules


def test_malformed_emergent_overlay_registry_fails(tmp_path: Path) -> None:
    missing_sha = {
        "overlay_id": "evo_no_sha",
        "base_role_affinity": "builder",
    }
    bad_affinity = _valid_overlay_entry("evo_bad_aff", base_role_affinity="unknown_role")
    bad_id = _valid_overlay_entry("Bad ID!")

    for idx, entry in enumerate((missing_sha, bad_affinity, bad_id)):
        sub = tmp_path / f"case_{idx}"
        repo = _make_minimal_repo(
            sub,
            include_registry=True,
            emergent_overlays=[entry],
        )
        _summary, findings = check_public_hygiene._evaluate_doc_sync(repo, "1.0.0")
        rules = [f["rule"] for f in findings]
        assert "invalid_emergent_overlay_registry" in rules, f"case_{idx} failed: {findings}"


def test_core_role_mismatch_still_fails(tmp_path: Path) -> None:
    repo = _make_minimal_repo(
        tmp_path,
        include_registry=True,
        emergent_overlays=[],
        valid_roles=("builder",),
    )

    _summary, findings = check_public_hygiene._evaluate_doc_sync(repo, "1.0.0")
    rules = [f["rule"] for f in findings]

    assert "role_registry_mismatch" in rules


def test_secret_in_emergent_overlay_still_fails_hygiene(tmp_path: Path) -> None:
    synthetic_token = "sk-" + "a" * 32
    synthetic_path = "C:\\Users\\" + "alice_dev\\secret.txt"
    repo = _make_minimal_repo(
        tmp_path,
        include_registry=True,
        emergent_overlays=[_valid_overlay_entry("evo_conc_fix")],
        extra_role_md={
            "evo_conc_fix": (
                "# Emergent Overlay: evo_conc_fix\n"
                f"token = {synthetic_token}\n"
                f"path = {synthetic_path}\n"
            ),
        },
    )

    report = check_public_hygiene.scan_repo(repo)
    hygiene_findings = [f for f in report["findings"] if f["kind"] == "hygiene"]
    overlay_findings = [f for f in hygiene_findings if "evo_conc_fix.md" in f["path"]]

    assert report["ok"] is False
    assert overlay_findings


def test_legacy_repo_without_registry_json_unchanged(tmp_path: Path) -> None:
    clean_repo = _make_minimal_repo(
        tmp_path / "clean",
        include_registry=False,
    )
    summary, findings = check_public_hygiene._evaluate_doc_sync(clean_repo, "1.0.0")
    assert summary["emergent_roles"] == []
    assert not any(f["rule"] == "role_registry_mismatch" for f in findings)

    rogue_repo = _make_minimal_repo(
        tmp_path / "rogue",
        include_registry=False,
        extra_role_md={"rogue_role": "# Rogue Role\n"},
    )
    _rogue_summary, rogue_findings = check_public_hygiene._evaluate_doc_sync(rogue_repo, "1.0.0")
    assert any(f["rule"] == "role_registry_mismatch" for f in rogue_findings)
