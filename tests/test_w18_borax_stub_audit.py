"""Unit, CLI, and live-repo tests for scripts/borax_stub_audit.py."""

from __future__ import annotations

import json
import re
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPTS_DIR = REPO_ROOT / "scripts"
AUDIT_SCRIPT = SCRIPTS_DIR / "borax_stub_audit.py"

if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

from borax_stub_audit import (  # noqa: E402
    BoraxAlarm,
    BoraxAuditReport,
    EngineWiringEntry,
    run_borax_stub_audit,
)


def _write(root: Path, rel: str, content: str) -> Path:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _alarms_by_class(report: BoraxAuditReport, alarm_class: str) -> list[BoraxAlarm]:
    return [a for a in report.alarms if a.alarm_class == alarm_class]


def _run_cli(repo_root: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(AUDIT_SCRIPT), "--repo-root", str(repo_root), *args],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. DEAD_SHELFWARE_ENGINE
# ---------------------------------------------------------------------------


class TestDeadShelfwareEngine:
    def test_unreachable_module_flagged(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(tmp_path, "fractalpus/orphan_engine.py", "def run() -> int:\n    return 1\n")

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "DEAD_SHELFWARE_ENGINE")
        assert any("orphan_engine.py" in a.path for a in alarms)

        entries = {e.path: e for e in report.wiring_scorecard}
        assert entries["fractalpus/orphan_engine.py"].status == "DEAD_SHELFWARE"

    def test_transitive_import_from_entrypoint_is_wired_live(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(tmp_path, "fractalpus/leaf_engine.py", "VALUE = 42\n")
        _write(
            tmp_path,
            "fractalpus/bridge.py",
            "from fractalpus.leaf_engine import VALUE\n",
        )
        _write(
            tmp_path,
            "scripts/fractalpus_cli.py",
            "from fractalpus.bridge import VALUE\nprint(VALUE)\n",
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "DEAD_SHELFWARE_ENGINE")
        assert not any("leaf_engine.py" in a.path for a in alarms)
        assert not any("bridge.py" in a.path for a in alarms)

        entries = {e.path: e for e in report.wiring_scorecard}
        assert entries["fractalpus/leaf_engine.py"].status == "WIRED_LIVE"
        assert entries["fractalpus/bridge.py"].status == "WIRED_LIVE"

    def test_dogfood_only_caller_still_caught(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(tmp_path, "fractalpus/dogfood_only.py", "def sim() -> bool:\n    return True\n")
        _write(
            tmp_path,
            "fractalpus/self_host_dogfood.py",
            "from fractalpus.dogfood_only import sim\nsim()\n",
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "DEAD_SHELFWARE_ENGINE")
        assert any("dogfood_only.py" in a.path for a in alarms)

    def test_type_checking_only_import_still_caught(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(tmp_path, "fractalpus/tc_only.py", "class Helper:\n    pass\n")
        _write(
            tmp_path,
            "scripts/fractalpus_cli.py",
            (
                "from typing import TYPE_CHECKING\n"
                "if TYPE_CHECKING:\n"
                "    from fractalpus.tc_only import Helper\n"
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "DEAD_SHELFWARE_ENGINE")
        assert any("tc_only.py" in a.path for a in alarms)

    def test_dispatch_script_main_and_import_module_traced(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(tmp_path, "fractalpus/bar.py", "def run() -> int:\n    return 1\n")
        _write(
            tmp_path,
            "scripts/foo.py",
            "import importlib\nmod = importlib.import_module('fractalpus.bar')\n",
        )
        _write(
            tmp_path,
            "scripts/fractalpus_cli.py",
            (
                "def main() -> int:\n"
                "    return _dispatch_script_main('foo', ['--flag'])\n"
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "DEAD_SHELFWARE_ENGINE")
        assert not any("bar.py" in a.path for a in alarms)
        entries = {e.path: e for e in report.wiring_scorecard}
        assert entries["fractalpus/bar.py"].status == "WIRED_LIVE"

    def test_dynamic_dispatch_and_import_module_args_safe(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(tmp_path, "fractalpus/orphan.py", "X = 1\n")
        _write(
            tmp_path,
            "scripts/fractalpus_cli.py",
            (
                "import importlib\n"
                "def run(name: str) -> None:\n"
                "    _dispatch_script_main(name, [])\n"
                "    importlib.import_module(name)\n"
                "    importlib.import_module('.relative')\n"
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        entries = {e.path: e for e in report.wiring_scorecard}
        assert entries["fractalpus/orphan.py"].status == "DEAD_SHELFWARE"

    def test_import_fractalpus_module_traced(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(tmp_path, "fractalpus/dyn_mod.py", "def main() -> int:\n    return 0\n")
        _write(tmp_path, "fractalpus/unused_mod.py", "X = 1\n")
        _write(
            tmp_path,
            "scripts/fractalpus_cli.py",
            (
                "def run(name: str) -> None:\n"
                "    _import_fractalpus_module('dyn_mod').main()\n"
                "    _import_fractalpus_module(name)\n"
                "    _import_fractalpus_module('.relative')\n"
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "DEAD_SHELFWARE_ENGINE")
        assert not any("dyn_mod.py" in a.path for a in alarms)
        assert any("unused_mod.py" in a.path for a in alarms)
        entries = {e.path: e for e in report.wiring_scorecard}
        assert entries["fractalpus/dyn_mod.py"].status == "WIRED_LIVE"
        assert entries["fractalpus/unused_mod.py"].status == "DEAD_SHELFWARE"

    def test_pep517_build_backend_entrypoint_wired_live(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(
            tmp_path,
            "fractalpus/_build_backend.py",
            "def build_wheel(wheel_directory: str) -> str:\n    return ''\n",
        )
        _write(
            tmp_path,
            "pyproject.toml",
            (
                "[build-system]\n"
                'requires = ["setuptools"]\n'
                'build-backend = "fractalpus._build_backend"\n'
                'backend-path = ["."]\n'
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "DEAD_SHELFWARE_ENGINE")
        assert not any("_build_backend.py" in a.path for a in alarms)
        entries = {e.path: e for e in report.wiring_scorecard}
        assert entries["fractalpus/_build_backend.py"].status == "WIRED_LIVE"

    def test_pep517_build_backend_object_suffix_wired_live(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(tmp_path, "fractalpus/backend.py", "class Backend:\n    pass\n")
        _write(
            tmp_path,
            "pyproject.toml",
            (
                "[build-system]\n"
                'build-backend = "fractalpus.backend:Backend"\n'
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "DEAD_SHELFWARE_ENGINE")
        assert not any("backend.py" in a.path for a in alarms)
        entries = {e.path: e for e in report.wiring_scorecard}
        assert entries["fractalpus/backend.py"].status == "WIRED_LIVE"

    def test_pep517_backend_path_escape_ignored_safely(self, tmp_path: Path) -> None:
        repo = tmp_path / "repo"
        repo.mkdir()
        _write(tmp_path, "outside_backend.py", "def build() -> None:\n    pass\n")
        _write(repo, "fractalpus/__init__.py", "")
        _write(repo, "fractalpus/orphan.py", "def unused() -> int:\n    return 1\n")
        _write(
            repo,
            "pyproject.toml",
            (
                "[build-system]\n"
                'build-backend = "outside_backend"\n'
                'backend-path = [".."]\n'
            ),
        )

        report = run_borax_stub_audit(repo)
        entries = {e.path: e for e in report.wiring_scorecard}
        assert entries["fractalpus/orphan.py"].status == "DEAD_SHELFWARE"
        assert not any("outside_backend.py" in e.path for e in report.wiring_scorecard)

    def test_unreferenced_module_stays_dead_shelfware_with_pyproject(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(tmp_path, "fractalpus/_build_backend.py", "def build() -> int:\n    return 0\n")
        _write(tmp_path, "fractalpus/unreferenced.py", "def idle() -> int:\n    return 1\n")
        _write(
            tmp_path,
            "pyproject.toml",
            (
                "[build-system]\n"
                'build-backend = "fractalpus._build_backend"\n'
                'backend-path = ["."]\n'
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "DEAD_SHELFWARE_ENGINE")
        assert not any("_build_backend.py" in a.path for a in alarms)
        assert any("unreferenced.py" in a.path for a in alarms)
        entries = {e.path: e for e in report.wiring_scorecard}
        assert entries["fractalpus/_build_backend.py"].status == "WIRED_LIVE"
        assert entries["fractalpus/unreferenced.py"].status == "DEAD_SHELFWARE"


# ---------------------------------------------------------------------------
# 2. STUB_HANDLER_IN_PROD
# ---------------------------------------------------------------------------


class TestStubHandlerInProd:
    def test_python_lambda_stub_positive(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(
            tmp_path,
            "fractalpus/dispatcher.py",
            'register(handler=lambda req: {"escalated": True, "stub": True})\n',
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "STUB_HANDLER_IN_PROD")
        assert any("dispatcher.py" in a.path and a.severity == "P0" for a in alarms)

    def test_not_implemented_in_active_handler_positive(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(
            tmp_path,
            "fractalpus/api.py",
            'def handle_request(req):\n    raise NotImplementedError("todo")\n',
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "STUB_HANDLER_IN_PROD")
        assert any("api.py" in a.path and a.severity == "P0" for a in alarms)

    def test_abstractmethod_and_protocol_negative(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(
            tmp_path,
            "fractalpus/interfaces.py",
            (
                "from abc import ABC, abstractmethod\n"
                "from typing import Protocol\n\n"
                "class BaseRunner(ABC):\n"
                "    @abstractmethod\n"
                "    def run(self):\n"
                "        raise NotImplementedError\n\n"
                "class RunnerProto(Protocol):\n"
                "    def execute(self):\n"
                "        raise NotImplementedError\n"
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "STUB_HANDLER_IN_PROD")
        assert not any("interfaces.py" in a.path for a in alarms)

    def test_concrete_abc_method_not_implemented_positive(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(
            tmp_path,
            "fractalpus/concrete_abc.py",
            (
                "from abc import ABC, abstractmethod\n\n"
                "class C(ABC):\n"
                "    def run(self):\n"
                "        raise NotImplementedError('stub')\n\n"
                "    @abstractmethod\n"
                "    def required(self):\n"
                "        raise NotImplementedError\n"
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "STUB_HANDLER_IN_PROD")
        run_alarms = [a for a in alarms if "concrete_abc.py" in a.path and a.symbol == "run"]
        req_alarms = [a for a in alarms if "concrete_abc.py" in a.path and a.symbol == "required"]
        assert len(run_alarms) == 1
        assert run_alarms[0].severity == "P0"
        assert req_alarms == []

    def test_rust_vision_client_mock_only_positive(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            "crates/fractalpus-cul/src/vision.rs",
            (
                "pub trait VisionClient {\n"
                "    fn inspect(&self) -> bool;\n"
                "}\n"
                "pub struct MockVisionClient;\n"
                "impl VisionClient for MockVisionClient {\n"
                "    fn inspect(&self) -> bool { true }\n"
                "}\n"
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "STUB_HANDLER_IN_PROD")
        assert any("vision.rs" in a.path and a.severity == "P0" for a in alarms)

    def test_rust_vision_client_real_impl_negative(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            "crates/fractalpus-cul/src/vision.rs",
            (
                "pub trait VisionClient {\n"
                "    fn inspect(&self) -> bool;\n"
                "}\n"
                "pub struct RealVisionClient;\n"
                "impl VisionClient for RealVisionClient {\n"
                "    fn inspect(&self) -> bool { true }\n"
                "}\n"
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "STUB_HANDLER_IN_PROD")
        assert not any("vision.rs" in a.path for a in alarms)

    def test_rust_cfg_test_real_impl_does_not_rescue_mock_only(self, tmp_path: Path) -> None:
        _write(
            tmp_path,
            "crates/fractalpus-cul/src/vision.rs",
            (
                "pub trait VisionClient {\n"
                "    fn inspect(&self) -> bool;\n"
                "}\n"
                "pub struct MockVisionClient;\n"
                "impl VisionClient for MockVisionClient {\n"
                "    fn inspect(&self) -> bool { true }\n"
                "}\n"
                "#[cfg(test)]\n"
                "mod tests {\n"
                "    use super::*;\n"
                "    struct RealVisionClient;\n"
                "    impl VisionClient for RealVisionClient {\n"
                "        fn inspect(&self) -> bool { true }\n"
                "    }\n"
                "}\n"
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "STUB_HANDLER_IN_PROD")
        assert any("vision.rs" in a.path and a.severity == "P0" for a in alarms)


# ---------------------------------------------------------------------------
# 3. SYNTHETIC_THEATER_LIVE_CLAIM
# ---------------------------------------------------------------------------


class TestSyntheticTheaterLiveClaim:
    def test_hardcoded_live_verified_with_synthetic_marker_positive(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(
            tmp_path,
            "fractalpus/self_host_dogfood.py",
            (
                "DEFAULT_SEED_SCARS = ['wal-hygiene-001']\n"
                "def run_stage():\n"
                "    seeds = list(DEFAULT_SEED_SCARS)\n"
                "    return EngineStageReceipt(stage='scar', live_verified=True, detail=seeds)\n"
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "SYNTHETIC_THEATER_LIVE_CLAIM")
        assert any("self_host_dogfood.py" in a.path and a.severity == "P0" for a in alarms)

    def test_guarded_or_false_live_verified_negative(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(
            tmp_path,
            "fractalpus/self_host_dogfood.py",
            (
                "DEFAULT_SEED_SCARS = ['wal-hygiene-001']\n"
                "def run_stage(evidence_class: str):\n"
                "    seeds = list(DEFAULT_SEED_SCARS)\n"
                "    return EngineStageReceipt(\n"
                "        stage='scar',\n"
                "        live_verified=(evidence_class == 'external_live'),\n"
                "        detail=seeds,\n"
                "    )\n"
                "def run_sim():\n"
                "    marker = 'wal-hygiene-001'\n"
                "    return EngineStageReceipt(stage='sim', live_verified=False, detail=marker)\n"
                "def run_unknown():\n"
                "    marker = 'deterministic_seed'\n"
                "    return EngineStageReceipt(stage='sim', live_verified=None, detail=marker)\n"
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "SYNTHETIC_THEATER_LIVE_CLAIM")
        assert not any("self_host_dogfood.py" in a.path for a in alarms)

    def test_non_constant_live_verified_with_synthetic_evidence_positive(
        self, tmp_path: Path
    ) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(
            tmp_path,
            "fractalpus/self_host_dogfood.py",
            (
                "def run_stage(live_mode: bool):\n"
                "    marker = 'wal-hygiene-001'\n"
                "    return EngineStageReceipt(\n"
                "        stage='scar',\n"
                "        live_verified=live_mode,\n"
                "        evidence_class='synthetic_smoke',\n"
                "        detail=marker,\n"
                "    )\n"
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "SYNTHETIC_THEATER_LIVE_CLAIM")
        assert any(
            "self_host_dogfood.py" in a.path and a.severity == "P0" and a.symbol == "run_stage"
            for a in alarms
        )


# ---------------------------------------------------------------------------
# 4. HOOK_UNREGISTERED_IN_MANIFEST
# ---------------------------------------------------------------------------


class TestHookUnregisteredInManifest:
    def test_unregistered_hook_positive(self, tmp_path: Path) -> None:
        _write(tmp_path, "hooks/orphan_hook.py", "def main():\n    pass\n")
        _write(tmp_path, "hooks.json", json.dumps({"hooks": {}}))

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "HOOK_UNREGISTERED_IN_MANIFEST")
        assert any("orphan_hook.py" in a.path and a.severity == "P1" for a in alarms)

    def test_registered_hook_and_helper_negative(self, tmp_path: Path) -> None:
        _write(tmp_path, "hooks/hook_helper.py", "def helper() -> str:\n    return 'ok'\n")
        _write(
            tmp_path,
            "hooks/live_hook.py",
            "from hook_helper import helper\nprint(helper())\n",
        )
        _write(
            tmp_path,
            "hooks.json",
            json.dumps(
                {
                    "hooks": {
                        "PreToolUse": [
                            {"hooks": [{"type": "command", "command": "python hooks/live_hook.py"}]}
                        ]
                    }
                }
            ),
        )

        report = run_borax_stub_audit(tmp_path)
        alarms = _alarms_by_class(report, "HOOK_UNREGISTERED_IN_MANIFEST")
        assert not any("live_hook.py" in a.path for a in alarms)
        assert not any("hook_helper.py" in a.path for a in alarms)

    def test_unregistered_hook_does_not_confer_reachability(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(tmp_path, "fractalpus/skill_compiler.py", "def compile_all() -> int:\n    return 1\n")
        _write(
            tmp_path,
            "hooks/orphan_hook.py",
            "from fractalpus.skill_compiler import compile_all\ncompile_all()\n",
        )
        _write(tmp_path, "hooks.json", json.dumps({"hooks": {}}))

        report = run_borax_stub_audit(tmp_path)
        shelfware = _alarms_by_class(report, "DEAD_SHELFWARE_ENGINE")
        assert any(
            "skill_compiler.py" in a.path and a.severity == "P0" for a in shelfware
        )
        unreg = _alarms_by_class(report, "HOOK_UNREGISTERED_IN_MANIFEST")
        assert any("orphan_hook.py" in a.path and a.severity == "P1" for a in unreg)
        entries = {e.path: e for e in report.wiring_scorecard}
        assert entries["fractalpus/skill_compiler.py"].status == "DEAD_SHELFWARE"


# ---------------------------------------------------------------------------
# 5. CLI Flags & Exit Codes
# ---------------------------------------------------------------------------


class TestCliFlags:
    def test_clean_repo_exits_zero(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(tmp_path, "fractalpus/core.py", "def ok() -> int:\n    return 0\n")
        _write(tmp_path, "scripts/fractalpus_cli.py", "from fractalpus.core import ok\nok()\n")

        proc = _run_cli(tmp_path, "--json", "--strict")
        assert proc.returncode == 0
        payload: dict[str, Any] = json.loads(proc.stdout)
        assert payload["schema_version"] == "1.0"
        assert payload["alarms"] == []

    def test_p1_only_fail_on_p0_zero_strict_one(self, tmp_path: Path) -> None:
        _write(tmp_path, "hooks/orphan_hook.py", "print('hi')\n")
        _write(tmp_path, "hooks.json", json.dumps({"hooks": {}}))

        proc_default = _run_cli(tmp_path, "--json")
        assert proc_default.returncode == 0

        proc_p0 = _run_cli(tmp_path, "--json", "--fail-on-p0")
        assert proc_p0.returncode == 0

        proc_strict = _run_cli(tmp_path, "--json", "--strict")
        assert proc_strict.returncode == 1

    def test_p0_fail_on_p0_exits_one(self, tmp_path: Path) -> None:
        _write(tmp_path, "fractalpus/__init__.py", "")
        _write(
            tmp_path,
            "fractalpus/api.py",
            'def handle_request():\n    raise NotImplementedError("todo")\n',
        )

        proc_default = _run_cli(tmp_path, "--json")
        assert proc_default.returncode == 0

        proc_p0 = _run_cli(tmp_path, "--json", "--fail-on-p0")
        assert proc_p0.returncode == 1
        payload = json.loads(proc_p0.stdout)
        assert any(a["severity"] == "P0" for a in payload["alarms"])

    def test_missing_repo_root_fails_closed(self, tmp_path: Path) -> None:
        missing = tmp_path / "nonexistent_w18_n"
        proc = _run_cli(missing, "--strict")
        assert proc.returncode == 2
        assert "does not exist" in proc.stderr

    def test_file_repo_root_fails_closed(self, tmp_path: Path) -> None:
        target = _write(tmp_path, "not_a_dir.txt", "hello\n")
        proc = _run_cli(target, "--strict")
        assert proc.returncode == 2
        assert "not a directory" in proc.stderr

    def test_empty_repo_root_fails_closed(self, tmp_path: Path) -> None:
        empty = tmp_path / "empty_repo"
        empty.mkdir()
        proc = _run_cli(empty, "--strict")
        assert proc.returncode == 2
        assert "zero scannable files" in proc.stderr


# ---------------------------------------------------------------------------
# 6. Live Repository Scan
# ---------------------------------------------------------------------------


def test_live_repo_scan_schema_and_no_abs_paths() -> None:
    report = run_borax_stub_audit(REPO_ROOT)
    assert isinstance(report, BoraxAuditReport)
    assert report.schema_version == "1.0"
    assert isinstance(report.summary, dict)
    assert isinstance(report.wiring_scorecard, tuple)
    assert isinstance(report.alarms, tuple)

    # repo_name must never leak machine-local absolute paths
    assert "/" not in report.repo_name
    assert "\\" not in report.repo_name
    assert not re.match(r"^[A-Za-z]:", report.repo_name)

    parsed = json.loads(report.to_json())
    assert parsed["schema_version"] == "1.0"
    assert parsed["repo_name"] == report.repo_name
    assert len(report.alarms) >= 0
    for entry in report.wiring_scorecard:
        assert isinstance(entry, EngineWiringEntry)
        assert entry.status in {"WIRED_LIVE", "PARTIALLY_WIRED_STUB", "DEAD_SHELFWARE"}


def test_live_repo_train_autopilot_wired_live() -> None:
    report = run_borax_stub_audit(REPO_ROOT)
    entries = {e.path: e for e in report.wiring_scorecard}
    assert entries["fractalpus/train_autopilot.py"].status == "WIRED_LIVE"


def test_nc_6_1_neg_ctrl_orphan_strict_exit_1(tmp_path: Path) -> None:
    _write(tmp_path, "fractalpus/__init__.py", "")
    _write(tmp_path, "fractalpus/core.py", "def ok() -> int:\n    return 0\n")
    _write(tmp_path, "fractalpus/_neg_ctrl_orphan.py", "def unused() -> int:\n    return 1\n")
    _write(tmp_path, "scripts/fractalpus_cli.py", "from fractalpus.core import ok\nok()\n")

    proc = _run_cli(tmp_path, "--json", "--strict")
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert any(
        a["alarm_class"] == "DEAD_SHELFWARE_ENGINE"
        and a["path"] == "fractalpus/_neg_ctrl_orphan.py"
        for a in payload["alarms"]
    )


def test_strict_fails_on_syntax_error(tmp_path: Path) -> None:
    _write(tmp_path, "fractalpus/__init__.py", "")
    _write(tmp_path, "fractalpus/broken.py", "def broken(:\n")

    proc = _run_cli(tmp_path, "--json", "--strict")
    assert proc.returncode == 1
    payload = json.loads(proc.stdout)
    assert payload["summary"]["parse_error_count"] == 1
    assert payload["summary"]["parse_errors"][0]["path"] == "fractalpus/broken.py"


def test_removed_blanket_stem_exclusions(tmp_path: Path) -> None:
    _write(tmp_path, "fractalpus/__init__.py", "")
    _write(tmp_path, "fractalpus/errors.py", "class MyError(Exception): pass\n")
    _write(tmp_path, "fractalpus/self_host_dogfood.py", "def run() -> int: return 0\n")
    _write(tmp_path, "fractalpus/_build_backend.py", "def build() -> int: return 0\n")

    report = run_borax_stub_audit(tmp_path)
    paths = {e.path for e in report.wiring_scorecard}
    assert "fractalpus/errors.py" in paths
    assert "fractalpus/self_host_dogfood.py" in paths
    assert "fractalpus/_build_backend.py" in paths
