"""Behavioral E2E tests for Awakening FM-5 (#2124): Universal <3s Stack-Aware Init Auto-Profiler."""

from __future__ import annotations

import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path

import pytest

from fractalpus.cli import main as cli_main
from fractalpus.commands import discover_commands
from fractalpus.commands.stack_profile_cmd import main as stack_profile_main
from fractalpus.polyglot_onboard import (
    detect_polyglot_stacks,
    preview_onboarding,
    synthesize_ops_config,
)
from fractalpus.stack_profiler import (
    MCP_SERVER_HINT,
    RepoSnapshot,
    StackDetection,
    profile_repo,
    register_stack_adapter,
    unregister_stack_adapter,
)

REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_quick_onboard():
    mod_path = REPO_ROOT / "scripts" / "quick_onboard.py"
    spec = importlib.util.spec_from_file_location("quick_onboard_fm5_test", mod_path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


def _write_file(path: Path, text: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8", newline="\n")


def _make_stack_fixture(base: Path, stack_id: str) -> Path:
    root = base / f"fixture_{stack_id}"
    root.mkdir(parents=True, exist_ok=True)
    if stack_id == "python":
        _write_file(root / "pyproject.toml", '[project]\nname = "demo"\n[tool.ruff]\nline-length = 100\n')
        _write_file(root / "src" / "app.py", "def run() -> int:\n    return 1\n")
    elif stack_id == "nextjs":
        _write_file(root / "next.config.mjs", "export default {};\n")
        _write_file(
            root / "package.json",
            json.dumps({"name": "web", "dependencies": {"next": "15.0.0", "react": "19.0.0"}}),
        )
        _write_file(root / "app" / "page.tsx", "export default function Page() { return null; }\n")
    elif stack_id == "typescript":
        _write_file(root / "tsconfig.json", '{"compilerOptions": {"strict": true}}\n')
        _write_file(
            root / "package.json",
            json.dumps({"name": "ts-lib", "scripts": {"build": "tsc", "test": "vitest run", "lint": "eslint ."}}),
        )
        _write_file(root / "src" / "index.ts", "export const ok = true;\n")
    elif stack_id == "rust":
        _write_file(root / "Cargo.toml", '[package]\nname = "demo"\nversion = "0.1.0"\n')
        _write_file(root / "src" / "main.rs", "fn main() {}\n")
    elif stack_id == "go":
        _write_file(root / "go.mod", "module example.com/demo\n\ngo 1.22\n")
        _write_file(root / "main.go", "package main\nfunc main() {}\n")
    elif stack_id == "cpp_cmake":
        _write_file(root / "CMakeLists.txt", "cmake_minimum_required(VERSION 3.20)\nproject(demo)\n")
        _write_file(root / "src" / "main.cpp", "int main() { return 0; }\n")
    elif stack_id == "unity":
        _write_file(root / "ProjectSettings" / "ProjectVersion.txt", "m_EditorVersion: 6000.0.1f1\n")
        _write_file(root / "Packages" / "manifest.json", '{"dependencies": {}}\n')
        _write_file(root / "Assets" / "Scripts" / "Player.cs", "public class Player {}\n")
    elif stack_id == "blender":
        _write_file(root / "blender_manifest.toml", 'schema_version = "1.0.0"\nid = "demo_addon"\n')
        _write_file(root / "__init__.py", "bl_info = {'name': 'Demo'}\nimport bpy\n")
    elif stack_id == "cloudflare_workers":
        _write_file(root / "wrangler.jsonc", '{"name": "edge-worker", "main": "src/index.ts"}\n')
        _write_file(root / "src" / "index.ts", "export default { fetch() { return new Response('ok'); } };\n")
    else:
        raise ValueError(f"Unknown stack fixture: {stack_id}")
    return root


# ---------------------------------------------------------------------------
# 1. All 9 Target Stacks Individually
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "stack_id,expected_specialist",
    [
        ("python", "python-systems-builder"),
        ("nextjs", "nextjs-fullstack-builder"),
        ("typescript", "typescript-builder"),
        ("rust", "rust-systems-builder"),
        ("go", "go-services-builder"),
        ("cpp_cmake", "cpp-native-builder"),
        ("unity", "unity-gameplay-builder"),
        ("blender", "blender-pipeline-builder"),
        ("cloudflare_workers", "edge-workers-builder"),
    ],
)
def test_individual_target_stack_detection_and_overlays(
    tmp_path: Path,
    stack_id: str,
    expected_specialist: str,
) -> None:
    repo = _make_stack_fixture(tmp_path, stack_id)
    report = profile_repo(repo)
    detected_ids = {s.stack_id for s in report.stacks}

    assert stack_id in detected_ids
    assert expected_specialist in report.recommended_specialists
    assert report.recommended_commands["build"]
    assert report.recommended_commands["test"]
    assert report.disjoint_risk_globs
    assert report.domain_cartridges
    assert report.smartscripts

    overlay = report.to_init_overlay()["stack_profile"]
    assert stack_id in overlay["detected_stacks"]
    assert expected_specialist in overlay["recommended_specialists"]
    assert overlay["mcp_hint"] == MCP_SERVER_HINT
    assert overlay["onboarding_readiness"]["ghost_hands"]["enabled"] is True

    md = report.to_markdown()
    assert expected_specialist in md
    assert MCP_SERVER_HINT in md


# ---------------------------------------------------------------------------
# 2. Polyglot Monorepo + Hotspots + Brownfield Rule Bloat
# ---------------------------------------------------------------------------


def test_polyglot_monorepo_hotspots_and_brownfield_signals(tmp_path: Path) -> None:
    repo = tmp_path / "polyglot_mono"
    _write_file(repo / "services" / "api" / "pyproject.toml", '[project]\nname = "api"\n[tool.ruff]\n[tool.mypy]\n')
    _write_file(repo / "services" / "api" / "app.py", "\n".join(f"x_{i} = {i}" for i in range(420)) + "\n")
    _write_file(repo / "web" / "next.config.ts", "export default {};\n")
    _write_file(repo / "web" / "package.json", json.dumps({"dependencies": {"next": "15.0.0"}}))
    _write_file(repo / "crates" / "engine" / "Cargo.toml", '[package]\nname = "engine"\nversion = "0.1.0"\n')
    _write_file(repo / "edge" / "wrangler.toml", 'name = "edge"\n')
    _write_file(repo / "CLAUDE.md", "\n".join(f"- rule line {i}" for i in range(250)) + "\n")

    report = profile_repo(repo)
    detected = {s.stack_id for s in report.stacks}
    assert {"python", "nextjs", "rust", "cloudflare_workers"}.issubset(detected)
    assert any(h["path"] == "services/api/app.py" and h["loc"] >= 400 for h in report.hotspots)
    assert any(b["path"] == "CLAUDE.md" and b["signal"] == "rule_bloat" for b in report.brownfield_signals)
    assert "CLAUDE.md" in report.discovered_rule_files
    assert report.to_init_overlay()["stack_profile"]["suggest_exorcise"] is True
    assert "mypy ." in report.recommended_commands["verify"]
    assert "ruff check ." in report.recommended_commands["lint"]


# ---------------------------------------------------------------------------
# 3. Dynamic Cellular Extensibility (@register_stack_adapter)
# ---------------------------------------------------------------------------


def test_cellular_adapter_self_registration_without_editing_detector(tmp_path: Path) -> None:
    repo = tmp_path / "zig_repo"
    _write_file(repo / "build.zig", "pub fn build() void {}\n")

    @register_stack_adapter("zig_custom_fm5", display_name="Zig", priority=99)
    def _detect_zig(snapshot: RepoSnapshot) -> StackDetection | None:
        if not snapshot.has_file("build.zig"):
            return None
        return StackDetection(
            stack_id="zig_custom_fm5",
            display_name="Zig",
            confidence=0.99,
            evidence_files=["build.zig"],
            build_commands=["zig build"],
            test_commands=["zig build test"],
            recommended_specialists=["zig-systems-builder"],
        )

    try:
        report = profile_repo(repo)
        assert any(s.stack_id == "zig_custom_fm5" for s in report.stacks)
        assert "zig build test" in report.recommended_commands["test"]
        assert "zig-systems-builder" in report.recommended_specialists
    finally:
        assert unregister_stack_adapter("zig_custom_fm5") is True


# ---------------------------------------------------------------------------
# 4. Real <3.0s Latency Benchmark (Real Fractalpus Repo + Polyglot Init)
# ---------------------------------------------------------------------------


def test_real_repo_cold_profile_under_three_seconds() -> None:
    t0 = time.perf_counter()
    report = profile_repo(REPO_ROOT)
    elapsed_s = time.perf_counter() - t0

    assert elapsed_s < 3.0, f"profile_repo on Fractalpus took {elapsed_s:.2f}s (expected <3.0s)"
    assert report.elapsed_ms < 3000.0
    assert any(s.stack_id == "python" for s in report.stacks)
    assert report.total_files_scanned > 50


# ---------------------------------------------------------------------------
# 5. Default `fractalpus init` (ZERO Flags!) E2E + Secret-Safety + --no-profile
# ---------------------------------------------------------------------------


def test_default_fractalpus_init_wires_stack_profile_zero_flags_and_no_secret_leak(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "polyglot_init_repo"
    _write_file(repo / "Cargo.toml", '[package]\nname = "svc"\nversion = "0.1.0"\n')
    _write_file(repo / "src" / "main.rs", "fn main() {}\n")
    _write_file(repo / "wrangler.toml", 'name = "edge-svc"\n')
    _write_file(repo / "GEMINI.md", "# Existing guidance\n")

    fake_secret = "jev_super_secret_fm5_do_not_leak_987654321"
    monkeypatch.setenv("JEV_API_KEY", fake_secret)

    t0 = time.perf_counter()
    rc = cli_main(["init", str(repo)])
    elapsed_s = time.perf_counter() - t0
    captured = capsys.readouterr()

    assert rc == 0
    assert elapsed_s < 3.0, f"fractalpus init took {elapsed_s:.2f}s (expected <3.0s)"
    assert "[Stack Auto-Profiler]" in captured.out
    assert "JEV_API_KEY configured=True" in captured.out
    assert MCP_SERVER_HINT in captured.out
    assert fake_secret not in captured.out
    assert fake_secret not in captured.err

    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    sp = cfg.get("stack_profile")
    assert isinstance(sp, dict)
    assert "rust" in sp["detected_stacks"]
    assert "cloudflare_workers" in sp["detected_stacks"]
    assert "rust-systems-builder" in sp["recommended_specialists"]
    assert "edge-workers-builder" in sp["recommended_specialists"]
    assert sp["mcp_hint"] == MCP_SERVER_HINT
    assert sp["suggest_exorcise"] is True
    assert "GEMINI.md" in sp["discovered_rule_files"]
    assert sp["onboarding_readiness"]["ghost_hands"]["enabled"] is True
    assert sp["onboarding_readiness"]["automatic_transmission"]["jev_api_key_configured"] is True
    assert fake_secret not in json.dumps(cfg)

    pcp_md = (repo / ".ops" / "pcp" / "project.md").read_text(encoding="utf-8")
    assert "Rust" in pcp_md
    assert "Cloudflare Workers" in pcp_md
    assert "rust-systems-builder" in pcp_md
    assert MCP_SERVER_HINT in pcp_md
    assert fake_secret not in pcp_md


def test_fractalpus_init_no_profile_escape_hatch(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    repo = tmp_path / "no_profile_repo"
    _write_file(repo / "go.mod", "module example.com/noprof\n\ngo 1.22\n")

    rc = cli_main(["init", str(repo), "--no-profile"])
    captured = capsys.readouterr()

    assert rc == 0
    assert "[Stack Auto-Profiler]" not in captured.out
    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert "stack_profile" not in cfg


# ---------------------------------------------------------------------------
# 6. polyglot_onboard E2E (C++, Unity, Blender, Workers, Next.js)
# ---------------------------------------------------------------------------


def test_polyglot_onboard_preview_and_synthesize_universal_stacks(tmp_path: Path) -> None:
    repo = tmp_path / "universal_polyglot"
    _write_file(repo / "CMakeLists.txt", "cmake_minimum_required(VERSION 3.20)\nproject(core)\n")
    _write_file(repo / "ProjectSettings" / "ProjectVersion.txt", "m_EditorVersion: 6000.0.1f1\n")
    _write_file(repo / "blender_manifest.toml", 'schema_version = "1.0.0"\nid = "tools"\n')
    _write_file(repo / "wrangler.toml", 'name = "edge"\n')

    stacks = detect_polyglot_stacks(repo)
    langs = {s["language"] for s in stacks}
    assert {"cpp_cmake", "unity", "blender", "cloudflare_workers"}.issubset(langs)

    ops_cfg = synthesize_ops_config(repo)
    assert "stack_profile" in ops_cfg
    assert not (repo / ".ops").exists(), "synthesize_ops_config must perform zero disk writes"

    preview = preview_onboarding(repo)
    assert preview["cold_health"]["ok"] is True
    assert preview["cold_health"]["warn_count"] == 0
    assert preview["mcp_hint"] == MCP_SERVER_HINT
    assert "cpp-native-builder" in preview["recommended_specialists"]
    assert "unity-gameplay-builder" in preview["recommended_specialists"]
    assert "blender-pipeline-builder" in preview["recommended_specialists"]
    assert "edge-workers-builder" in preview["recommended_specialists"]
    assert not (repo / ".ops").exists(), "preview_onboarding must perform zero disk writes"


# ---------------------------------------------------------------------------
# 7. scripts/quick_onboard.py E2E
# ---------------------------------------------------------------------------


def test_quick_onboard_wires_stack_profile_and_stays_fast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = tmp_path / "quick_onboard_repo"
    _write_file(repo / "go.mod", "module example.com/quick\n\ngo 1.22\n")
    _write_file(repo / "main.go", "package main\nfunc main() {}\n")

    fake_secret = "jev_quick_secret_do_not_leak_12345"
    monkeypatch.setenv("JEV_API_KEY", fake_secret)

    qo = _load_quick_onboard()
    result = qo.quick_onboard_repo(repo)

    assert result["ok"] is True
    assert result["elapsed_ms"] < 3000.0
    assert result["mcp_hint"] == MCP_SERVER_HINT
    assert "go-services-builder" in result["recommended_specialists"]
    assert isinstance(result["stack_profile"], dict)
    assert fake_secret not in json.dumps(result)

    cfg = json.loads((repo / ".ops" / "fractalpus.json").read_text(encoding="utf-8"))
    assert "go" in cfg["stack_profile"]["detected_stacks"]
    assert fake_secret not in json.dumps(cfg)

    proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "scripts" / "quick_onboard.py"), "--repo", str(repo), "--summary", "--json"],
        capture_output=True,
        text=True,
        check=False,
        timeout=15,
    )
    assert proc.returncode == 0
    summary = json.loads(proc.stdout)
    assert summary["ok"] is True
    assert fake_secret not in proc.stdout


# ---------------------------------------------------------------------------
# 8. `fractalpus stack-profile` CLI Discovery & Unkeyed Parity
# ---------------------------------------------------------------------------


def test_stack_profile_cli_discovery_and_flags_unkeyed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    monkeypatch.setenv("JEV_API_KEY", "")
    cmds = discover_commands()
    assert "stack-profile" in cmds

    assert stack_profile_main(["--list-adapters", "--json"]) == 0
    adapters_out = json.loads(capsys.readouterr().out)
    adapter_ids = {a["stack_id"] for a in adapters_out["adapters"]}
    assert {
        "python",
        "nextjs",
        "typescript",
        "rust",
        "go",
        "cpp_cmake",
        "unity",
        "blender",
        "cloudflare_workers",
    }.issubset(adapter_ids)

    repo = _make_stack_fixture(tmp_path, "rust")
    assert stack_profile_main(["--repo-root", str(repo), "--json"]) == 0
    report_json = json.loads(capsys.readouterr().out)
    assert report_json["onboarding_readiness"]["automatic_transmission"]["jev_api_key_configured"] is False
    assert report_json["mcp_hint"] == MCP_SERVER_HINT

    assert stack_profile_main(["--repo-root", str(repo), "--init-overlay"]) == 0
    overlay_json = json.loads(capsys.readouterr().out)
    assert "rust" in overlay_json["stack_profile"]["detected_stacks"]

    assert stack_profile_main(["--repo-root", str(repo), "--markdown"]) == 0
    md_out = capsys.readouterr().out
    assert "# Stack Profile:" in md_out
    assert "Rust" in md_out


# ---------------------------------------------------------------------------
# 9. Robustness: Null package.json Dependencies, Nested pyproject, Empty Repo
# ---------------------------------------------------------------------------


def test_robustness_null_package_deps_nested_pyproject_and_empty_repo(tmp_path: Path) -> None:
    quirky = tmp_path / "quirky_repo"
    _write_file(
        quirky / "package.json",
        json.dumps({"name": "null-deps", "dependencies": None, "devDependencies": None, "scripts": None}),
    )
    _write_file(
        quirky / "services" / "api" / "pyproject.toml",
        '[project]\nname = "nested-api"\n[tool.ruff]\n[tool.mypy]\n',
    )

    report = profile_repo(quirky)
    detected = {s.stack_id for s in report.stacks}
    assert "typescript" in detected
    assert "python" in detected
    assert "ruff check ." in report.recommended_commands["lint"]
    assert "mypy ." in report.recommended_commands["verify"]

    empty_repo = tmp_path / "empty_cold_repo"
    empty_repo.mkdir(parents=True, exist_ok=True)
    preview = preview_onboarding(empty_repo)
    assert preview["cold_health"]["ok"] is True
    assert preview["cold_health"]["warn_count"] == 0
    assert preview["stacks"] == []
