"""Behavioral E2E tests for the Universal <3s Cellular Stack Auto-Profiler (#2124)."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands import stack_profile_cmd
from fractalpus.stack_profiler import (
    RepoSnapshot,
    StackDetection,
    profile_repo,
    register_stack_adapter,
    unregister_stack_adapter,
)


def _write(root: Path, rel: str, content: str = "") -> Path:
    target = root / rel
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(content, encoding="utf-8")
    return target


class TestIndividualStacksE2E:
    """Verify accurate detection, tailored commands, and risk globs for all 9 target stacks."""

    def test_python_stack(self, tmp_path: Path) -> None:
        _write(tmp_path, "pyproject.toml", "[project]\nname = 'demo'\n[tool.ruff]\nline-length = 100\n")
        _write(tmp_path, "src/app.py", "print('ok')\n")
        report = profile_repo(tmp_path)
        ids = {s.stack_id for s in report.stacks}
        assert "python" in ids
        det = next(s for s in report.stacks if s.stack_id == "python")
        assert any("pytest" in c for c in det.test_commands)
        assert any("ruff" in c for c in det.lint_commands)
        assert "pyproject.toml" in det.risk_globs

    def test_typescript_stack(self, tmp_path: Path) -> None:
        _write(tmp_path, "tsconfig.json", '{"compilerOptions": {"strict": true}}')
        _write(tmp_path, "package.json", json.dumps({"name": "ts-app", "scripts": {"build": "tsc", "test": "vitest"}}))
        _write(tmp_path, "pnpm-lock.yaml", "lockfileVersion: 9\n")
        _write(tmp_path, "src/index.ts", "export const x = 1;\n")
        report = profile_repo(tmp_path)
        det = next(s for s in report.stacks if s.stack_id == "typescript")
        assert any("pnpm" in c for c in det.build_commands)
        assert any("tsc" in c for c in det.verify_commands)
        assert "tsconfig.json" in det.risk_globs

    def test_nextjs_stack(self, tmp_path: Path) -> None:
        _write(tmp_path, "next.config.mjs", "export default {};\n")
        _write(tmp_path, "package.json", json.dumps({"dependencies": {"next": "15.0.0", "react": "19.0.0"}}))
        _write(tmp_path, "app/page.tsx", "export default function Page() { return null; }\n")
        report = profile_repo(tmp_path)
        ids = {s.stack_id for s in report.stacks}
        assert "nextjs" in ids
        det = next(s for s in report.stacks if s.stack_id == "nextjs")
        assert any("build" in c for c in det.build_commands)
        assert "next.config.*" in det.risk_globs

    def test_rust_stack(self, tmp_path: Path) -> None:
        _write(tmp_path, "Cargo.toml", "[package]\nname = 'demo'\nversion = '0.1.0'\n")
        _write(tmp_path, "src/main.rs", "fn main() {}\n")
        report = profile_repo(tmp_path)
        det = next(s for s in report.stacks if s.stack_id == "rust")
        assert "cargo test" in det.test_commands
        assert "Cargo.toml" in det.risk_globs

    def test_go_stack(self, tmp_path: Path) -> None:
        _write(tmp_path, "go.mod", "module example.com/demo\n\ngo 1.22\n")
        _write(tmp_path, "main.go", "package main\nfunc main() {}\n")
        report = profile_repo(tmp_path)
        det = next(s for s in report.stacks if s.stack_id == "go")
        assert "go test ./..." in det.test_commands
        assert "go.mod" in det.risk_globs

    def test_cpp_cmake_stack(self, tmp_path: Path) -> None:
        _write(tmp_path, "CMakeLists.txt", "cmake_minimum_required(VERSION 3.20)\nproject(demo)\n")
        _write(tmp_path, "src/main.cpp", "int main() { return 0; }\n")
        report = profile_repo(tmp_path)
        det = next(s for s in report.stacks if s.stack_id == "cpp_cmake")
        assert any("cmake" in c for c in det.build_commands)
        assert any("ctest" in c for c in det.test_commands)
        assert "CMakeLists.txt" in det.risk_globs

    def test_unity_stack(self, tmp_path: Path) -> None:
        _write(tmp_path, "ProjectSettings/ProjectVersion.txt", "m_EditorVersion: 6000.0.1f1\n")
        _write(tmp_path, "Packages/manifest.json", '{"dependencies": {}}')
        _write(tmp_path, "Assets/Scripts/Player.cs", "public class Player {}\n")
        report = profile_repo(tmp_path)
        det = next(s for s in report.stacks if s.stack_id == "unity")
        assert any("runTests" in c for c in det.test_commands)
        assert "Packages/manifest.json" in det.risk_globs

    def test_blender_stack(self, tmp_path: Path) -> None:
        _write(tmp_path, "blender_manifest.toml", 'schema_version = "1.0.0"\nid = "my_addon"\n')
        _write(tmp_path, "__init__.py", "import bpy\nbl_info = {'name': 'Demo'}\n")
        report = profile_repo(tmp_path)
        det = next(s for s in report.stacks if s.stack_id == "blender")
        assert any("blender" in c for c in det.build_commands)
        assert "blender_manifest.toml" in det.risk_globs

    def test_cloudflare_workers_stack(self, tmp_path: Path) -> None:
        _write(tmp_path, "wrangler.toml", 'name = "edge-worker"\nmain = "src/index.ts"\n')
        _write(tmp_path, "src/index.ts", "export default { fetch() { return new Response('ok'); } };\n")
        report = profile_repo(tmp_path)
        det = next(s for s in report.stacks if s.stack_id == "cloudflare_workers")
        assert any("wrangler" in c for c in det.build_commands)
        assert "wrangler.toml" in det.risk_globs


class TestPolyglotAndBrownfieldE2E:
    """Verify multi-stack polyglot detection, brownfield trauma signals, and init overlay."""

    def test_polyglot_monorepo_with_brownfield_bloat(self, tmp_path: Path) -> None:
        _write(tmp_path, "pyproject.toml", "[project]\nname = 'mono'\n")
        _write(tmp_path, "backend/app.py", "def run():\n    return 1\n")
        _write(tmp_path, "web/next.config.ts", "export default {};\n")
        _write(tmp_path, "web/package.json", json.dumps({"dependencies": {"next": "15.0.0"}}))
        _write(tmp_path, "native/Cargo.toml", "[package]\nname = 'native'\nversion = '0.1.0'\n")
        _write(tmp_path, "edge/wrangler.jsonc", '{"name": "edge"}')
        _write(tmp_path, "CLAUDE.md", "\n".join(f"- rule line {i}" for i in range(260)))

        report = profile_repo(tmp_path)
        ids = {s.stack_id for s in report.stacks}
        assert {"python", "nextjs", "rust", "cloudflare_workers"}.issubset(ids)
        assert len(report.disjoint_risk_globs) == len(set(report.disjoint_risk_globs))
        assert any(sig["path"] == "CLAUDE.md" and "/exorcise" in sig["recommendation"] for sig in report.brownfield_signals)

        overlay = report.to_init_overlay()
        sp = overlay["stack_profile"]
        assert sp["suggest_exorcise"] is True
        assert "python" in sp["detected_stacks"]
        assert "rust" in sp["detected_stacks"]


class TestCellularExtensibility:
    """Verify a brand-new custom adapter cell registers dynamically without touching detector.py."""

    def test_runtime_custom_adapter_registration(self, tmp_path: Path) -> None:
        _write(tmp_path, "build.zig", 'const std = @import("std");\n')
        _write(tmp_path, "src/main.zig", "pub fn main() void {}\n")

        @register_stack_adapter("zig", display_name="Zig", priority=60)
        def _detect_zig(snapshot: RepoSnapshot) -> StackDetection | None:
            if not snapshot.has_file("build.zig"):
                return None
            return StackDetection(
                stack_id="zig",
                display_name="Zig",
                confidence=0.99,
                evidence_files=["build.zig"],
                build_commands=["zig build"],
                test_commands=["zig build test"],
                verify_commands=["zig build test"],
                risk_globs=["build.zig", "build.zig.zon"],
            )

        try:
            report = profile_repo(tmp_path)
            ids = {s.stack_id for s in report.stacks}
            assert "zig" in ids
            det = next(s for s in report.stacks if s.stack_id == "zig")
            assert det.build_commands == ["zig build"]
        finally:
            unregister_stack_adapter("zig")


class TestPerformanceOnRealRepo:
    """Verify <3s profiling on the real Fractalpus repository itself."""

    def test_profile_fractalpus_repo_under_3s(self) -> None:
        repo_root = Path(__file__).resolve().parent.parent
        report = profile_repo(repo_root)
        assert report.elapsed_ms < 3000.0, f"Expected <3000ms, got {report.elapsed_ms:.1f}ms"
        ids = {s.stack_id for s in report.stacks}
        assert "python" in ids
        assert "rust" in ids
        assert report.total_files_scanned > 0


class TestCliAndUnkeyedParity:
    """Verify CLI command discovery, flags, and unkeyed JEV_API_KEY='' parity."""

    def test_cli_discovery_and_flags(
        self,
        tmp_path: Path,
        capsys: pytest.CaptureFixture[str],
        monkeypatch: pytest.MonkeyPatch,
    ) -> None:
        monkeypatch.setenv("JEV_API_KEY", "")
        _write(tmp_path, "pyproject.toml", "[project]\nname = 'cli-demo'\n")
        _write(tmp_path, "main.py", "print(1)\n")

        commands = discover_commands(reload=True)
        assert "stack-profile" in commands

        rc = stack_profile_cmd.main(["--list-adapters", "--json"])
        assert rc == 0
        out = json.loads(capsys.readouterr().out)
        adapter_ids = {a["stack_id"] for a in out["adapters"]}
        assert {"python", "typescript", "nextjs", "rust", "go", "cpp_cmake", "unity", "blender", "cloudflare_workers"}.issubset(adapter_ids)

        rc = stack_profile_cmd.main(["--repo-root", str(tmp_path), "--init-overlay"])
        assert rc == 0
        overlay = json.loads(capsys.readouterr().out)
        assert "python" in overlay["stack_profile"]["detected_stacks"]

        rc = stack_profile_cmd.main(["--repo-root", str(tmp_path), "--markdown"])
        assert rc == 0
        md = capsys.readouterr().out
        assert "# Stack Profile:" in md
        assert "Python" in md
