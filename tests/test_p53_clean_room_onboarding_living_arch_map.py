"""Behavioral tests for P53-2 (#5355): clean-room multi-stack onboarding,
explicit autonomy consent, and living architecture map synthesis.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path

import pytest

from fractalpus.onboarding.clean_room_onboarding_crucible import (
    run_multistack_clean_room_crucible,
)
from fractalpus.onboarding.consent_discovery import (
    AUTONOMY_PROFILES,
    capture_autonomy_consent,
    discover_repo_stacks,
    load_autonomy_consent,
    validate_autonomy_consent,
)
from fractalpus.onboarding.living_arch_map import (
    check_living_architecture_map,
    detect_stale_template_cruft,
    render_living_architecture_md,
    scan_repo_architecture,
    strip_stale_template_cruft,
    write_living_architecture_map,
)
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_text(path: Path, content: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8", newline="\n")


def _seed_python_repo(root: Path) -> None:
    _write_text(
        root / "pyproject.toml",
        (
            "[build-system]\n"
            'requires = ["setuptools"]\n'
            'build-backend = "setuptools.build_meta"\n\n'
            "[project]\n"
            'name = "demo-py"\n'
            'version = "0.1.0"\n\n'
            "[tool.pytest.ini_options]\n"
            'testpaths = ["tests"]\n'
        ),
    )
    _write_text(root / "demo_py" / "__init__.py", "from .core import greet\n")
    _write_text(
        root / "demo_py" / "core.py",
        "def greet(name: str) -> str:\n    return f'hello {name}'\n",
    )
    _write_text(
        root / "demo_py" / "__main__.py",
        "from .core import greet\n\nif __name__ == '__main__':\n    print(greet('world'))\n",
    )
    _write_text(
        root / "tests" / "test_core.py",
        "from demo_py.core import greet\n\ndef test_greet():\n    assert greet('x') == 'hello x'\n",
    )


def _seed_rust_repo(root: Path) -> None:
    _write_text(
        root / "Cargo.toml",
        (
            "[workspace]\n"
            'members = ["crates/engine"]\n'
            'resolver = "2"\n'
        ),
    )
    _write_text(
        root / "crates" / "engine" / "Cargo.toml",
        (
            "[package]\n"
            'name = "engine"\n'
            'version = "0.1.0"\n'
            'edition = "2021"\n'
        ),
    )
    _write_text(
        root / "crates" / "engine" / "src" / "main.rs",
        'fn main() {\n    println!("engine ready");\n}\n',
    )


def _seed_typescript_repo(root: Path, *, with_stale_cruft: bool = False) -> None:
    scripts = {
        "build": "tsc",
        "typecheck": "tsc --noEmit",
        "test": 'echo "Error: no test specified" && exit 1' if with_stale_cruft else "vitest run",
        "lint": "TODO: add eslint" if with_stale_cruft else "eslint src",
    }
    _write_text(
        root / "package.json",
        json.dumps(
            {
                "name": "demo-ts",
                "version": "0.1.0",
                "scripts": scripts,
            },
            indent=2,
        )
        + "\n",
    )
    _write_text(
        root / "tsconfig.json",
        json.dumps({"compilerOptions": {"target": "ES2022", "strict": True}}, indent=2) + "\n",
    )
    _write_text(
        root / "src" / "index.ts",
        "import { helper } from './helper';\nexport const run = () => helper();\n",
    )
    _write_text(
        root / "src" / "helper.ts",
        "export function helper(): string { return 'ok'; }\n",
    )


def _seed_blood_repo(root: Path) -> None:
    _write_text(
        root / "package.blood",
        'name = "demo_blood"\nversion = "0.1.0"\n',
    )
    _write_text(
        root / "src" / "util.blood",
        "pub fn value() -> i32 {\n    42\n}\n",
    )
    _write_text(
        root / "src" / "main.blood",
        "import util;\n\npub fn main() -> i32 {\n    util.value()\n}\n",
    )


def _seed_polyglot_repo(root: Path) -> None:
    _seed_python_repo(root / "py_service")
    _seed_rust_repo(root / "rs_service")
    _seed_typescript_repo(root / "ts_service", with_stale_cruft=False)
    _seed_blood_repo(root / "blood_service")


# ---------------------------------------------------------------------------
# 1. Multi-stack auto-discovery
# ---------------------------------------------------------------------------


def test_discover_repo_stacks_python(tmp_path: Path) -> None:
    repo = tmp_path / "py-repo"
    _seed_python_repo(repo)

    res = discover_repo_stacks(repo)

    assert "python" in res.stacks
    assert "python -m build" in res.build_commands
    assert "pytest -q" in res.test_commands
    assert res.stale_cruft_filtered == ()
    py_sig = next(sig for sig in res.signals if sig.stack == "python")
    assert "." in py_sig.workspace_roots
    assert "pyproject.toml" in py_sig.manifests


def test_discover_repo_stacks_rust_workspace(tmp_path: Path) -> None:
    repo = tmp_path / "rs-repo"
    _seed_rust_repo(repo)

    res = discover_repo_stacks(repo)

    assert "rust" in res.stacks
    assert "cargo check" in res.build_commands
    assert "cargo build" in res.build_commands
    assert "cargo test" in res.test_commands
    rs_sig = next(sig for sig in res.signals if sig.stack == "rust")
    assert "crates/engine" in rs_sig.workspace_roots
    assert "Cargo.toml" in rs_sig.manifests


def test_discover_repo_stacks_typescript_filters_stale_npm_cruft(tmp_path: Path) -> None:
    repo = tmp_path / "ts-cruft-repo"
    _seed_typescript_repo(repo, with_stale_cruft=True)

    res = discover_repo_stacks(repo)

    assert "typescript" in res.stacks
    assert "npm run build" in res.build_commands
    assert "npm run typecheck" in res.build_commands
    assert "npx tsc --noEmit" in res.build_commands
    assert "npm test" not in res.test_commands
    assert "npm run lint" not in res.test_commands
    assert any("Error: no test specified" in item for item in res.stale_cruft_filtered)
    assert any("TODO" in item for item in res.stale_cruft_filtered)


def test_discover_repo_stacks_blood(tmp_path: Path) -> None:
    repo = tmp_path / "blood-repo"
    _seed_blood_repo(repo)

    res = discover_repo_stacks(repo)

    assert "blood" in res.stacks
    assert "blood check" in res.build_commands
    assert "blood build" in res.build_commands
    assert "blood test" in res.test_commands
    blood_sig = next(sig for sig in res.signals if sig.stack == "blood")
    assert "package.blood" in blood_sig.manifests


def test_discover_repo_stacks_polyglot_all_four(tmp_path: Path) -> None:
    repo = tmp_path / "polyglot-repo"
    _seed_polyglot_repo(repo)

    res = discover_repo_stacks(repo)

    for expected_stack in ("python", "rust", "typescript", "blood"):
        assert expected_stack in res.stacks
    assert "pytest -q" in res.test_commands
    assert "cargo test" in res.test_commands
    assert "npm test" in res.test_commands
    assert "blood test" in res.test_commands
    assert res.stale_cruft_filtered == ()


# ---------------------------------------------------------------------------
# 2. Explicit autonomy consent capture & validation
# ---------------------------------------------------------------------------


def test_capture_autonomy_consent_fail_closed_rejections(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    _seed_python_repo(repo)
    outside_cfg = tmp_path / "external-config" / "config.json"

    with pytest.raises(ValueError, match="Explicit user consent"):
        capture_autonomy_consent(
            repo,
            profile="balanced",
            explicit_consent=False,
            user_config_path=outside_cfg,
        )
    assert not outside_cfg.exists()

    with pytest.raises(ValueError, match="Invalid autonomy profile"):
        capture_autonomy_consent(
            repo,
            profile="nonexistent-profile",
            explicit_consent=True,
            user_config_path=outside_cfg,
        )
    assert not outside_cfg.exists()

    inside_cfg = repo / ".ops" / "config.json"
    with pytest.raises(ValueError):
        capture_autonomy_consent(
            repo,
            profile="balanced",
            explicit_consent=True,
            user_config_path=inside_cfg,
        )
    assert not inside_cfg.exists()


def test_capture_load_and_validate_autonomy_consent_round_trip(tmp_path: Path) -> None:
    repo = tmp_path / "polyglot-consent"
    _seed_polyglot_repo(repo)
    user_cfg = tmp_path / "user-config" / "config.json"

    profile = "high"
    assert profile in AUTONOMY_PROFILES
    toggles = {"living_arch_map": True, "auto_triage": False}

    receipt = capture_autonomy_consent(
        repo,
        profile=profile,
        feature_toggles=toggles,
        explicit_consent=True,
        actor="tester",
        harness="antigravity",
        user_config_path=user_cfg,
    )

    assert user_cfg.is_file()
    assert receipt.explicit_consent is True
    assert receipt.profile == profile
    assert receipt.feature_toggles == toggles
    for stack in ("python", "rust", "typescript", "blood"):
        assert stack in receipt.repo_stacks
    assert "pytest -q" in receipt.discovered_test_commands
    assert "cargo test" in receipt.discovered_test_commands

    loaded = load_autonomy_consent(user_cfg)
    assert loaded is not None
    assert loaded == receipt

    ok, errors = validate_autonomy_consent(loaded)
    assert ok is True
    assert errors == ()

    bad_payload = dict(loaded.to_dict())
    bad_payload["explicit_consent"] = False
    bad_ok, bad_errors = validate_autonomy_consent(bad_payload)
    assert bad_ok is False
    assert "explicit_consent_required" in bad_errors


# ---------------------------------------------------------------------------
# 3. Living architecture map synthesis & stale cruft detection/stripping
# ---------------------------------------------------------------------------


def test_living_architecture_map_multistack_synthesis_and_check(tmp_path: Path) -> None:
    repo = tmp_path / "polyglot-arch"
    _seed_polyglot_repo(repo)

    arch_map = scan_repo_architecture(repo)

    for lang in ("python", "rust", "typescript", "blood"):
        assert lang in arch_map.languages
    assert any(m.path.endswith("demo_py/__main__.py") for m in arch_map.modules)
    assert any(ep.endswith("demo_py/__main__.py") for ep in arch_map.entrypoints)
    assert any(ep.endswith("crates/engine/src/main.rs") for ep in arch_map.entrypoints)
    assert any(
        edge.source.endswith("blood_service/src/main.blood")
        and edge.target.endswith("blood_service/src/util.blood")
        for edge in arch_map.edges
    )
    assert "demo_blood" in arch_map.packages
    assert any("pytest" in cmd for cmd in arch_map.test_commands)
    assert "cargo test" in arch_map.test_commands
    assert "blood test" in arch_map.test_commands
    for boundary in ("py_service", "rs_service", "ts_service", "blood_service"):
        assert boundary in arch_map.boundaries

    md_first = render_living_architecture_md(arch_map)
    md_second = render_living_architecture_md(scan_repo_architecture(repo))
    assert md_first == md_second
    assert "## Build & Test Commands" in md_first
    assert "## Boundaries" in md_first
    assert detect_stale_template_cruft(md_first, repo_root=repo) == ()

    write_res = write_living_architecture_map(repo)
    assert write_res.changed is True
    assert Path(write_res.output_path).is_file()

    check_res = check_living_architecture_map(repo)
    assert check_res.up_to_date is True
    assert check_res.missing is False
    assert check_res.actual_fingerprint == arch_map.fingerprint


def test_detect_and_strip_stale_template_cruft(tmp_path: Path) -> None:
    repo = tmp_path / "cruft-check-repo"
    _seed_python_repo(repo)

    sample_md = (
        "# Living Architecture Map\n"
        "- Valid module: `demo_py/core.py`\n"
        "- TODO: fill in service overview\n"
        "- Ownership: PLACEHOLDER\n"
        "- Repo: <repo-name>\n"
        "- Ghost file: `nonexistent/ghost_module.py`\n"
    )

    detected = detect_stale_template_cruft(sample_md, repo_root=repo)
    assert any("TODO:" in item for item in detected)
    assert any("PLACEHOLDER" in item for item in detected)
    assert any("<repo-name>" in item for item in detected)
    assert "missing_path:nonexistent/ghost_module.py" in detected
    assert not any("demo_py/core.py" in item for item in detected)

    cleaned, stripped = strip_stale_template_cruft(sample_md, repo_root=repo)
    assert "`demo_py/core.py`" in cleaned
    assert "TODO:" not in cleaned
    assert "PLACEHOLDER" not in cleaned
    assert "<repo-name>" not in cleaned
    assert "nonexistent/ghost_module.py" not in cleaned
    assert len(stripped) >= 4
    assert detect_stale_template_cruft(cleaned, repo_root=repo) == ()


# ---------------------------------------------------------------------------
# 4. Clean-room onboarding crucible (all 4 stacks)
# ---------------------------------------------------------------------------


def test_run_multistack_clean_room_crucible_all_four_stacks() -> None:
    result = run_multistack_clean_room_crucible(
        stacks=("python", "rust", "typescript", "blood"),
        keep_temp=False,
    )

    assert result["ok"] is True
    assert result["cleaned_up"] is True
    for tmp_root in result["temp_roots"]:
        assert not Path(tmp_root).exists()

    for stack in ("python", "rust", "typescript", "blood"):
        entry = result["results"][stack]
        assert entry["ok"] is True, f"Stack {stack} failed: {entry}"
        assert entry["discovery_ok"] is True
        assert entry["consent_ok"] is True
        assert entry["fail_closed_rejected"] is True
        assert entry["living_arch_ok"] is True
        assert entry["living_arch_up_to_date"] is True
        assert entry["living_arch_stale_cruft"] == []
        assert entry["cli_ok"] is True
        assert entry["cli_rc"] == 0
        assert entry["cli_json_valid"] is True


# ---------------------------------------------------------------------------
# 5. Real live CLI entrypoint dispatch
# ---------------------------------------------------------------------------


def test_live_cli_consent_onboarding_status_and_crucible_help(tmp_path: Path) -> None:
    repo = tmp_path / "cli-repo"
    _seed_python_repo(repo)
    user_cfg = tmp_path / "cli-user-cfg" / "config.json"

    env = dict(os.environ)
    existing_py = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = (
        f"{REPO_ROOT}{os.pathsep}{existing_py}" if existing_py else str(REPO_ROOT)
    )

    status_proc = subprocess.run(
        [
            sys.executable,
            "-m",
            "fractalpus",
            "consent-onboarding",
            "status",
            "--repo-root",
            str(repo),
            "--user-config",
            str(user_cfg),
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert status_proc.returncode == 0, status_proc.stderr
    parsed = json.loads(status_proc.stdout)
    assert isinstance(parsed, (dict, list)) and len(parsed) > 0

    help_proc = subprocess.run(
        [sys.executable, "-m", "fractalpus", "onboarding-crucible", "--help"],
        cwd=str(REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    assert help_proc.returncode == 0, help_proc.stderr
    assert "onboarding-crucible" in help_proc.stdout.lower() or "usage:" in help_proc.stdout.lower()
