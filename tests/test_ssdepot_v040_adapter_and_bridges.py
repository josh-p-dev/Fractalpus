"""Behavioral tests for ``ssdepot_v040_adapter``, refreshed bridges, and ``depot-parity`` CLI."""

from __future__ import annotations

import importlib
import json
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.bridges import (
    ssdepot_v021_bridge,
    ssdepot_v030_optimizer,
    ssdepot_v030_studio,
    ssdepot_v040_adapter,
)
from fractalpus.bridges.ssdepot_v040_adapter import is_depot_available
from fractalpus.cli import main as cli_main

EXPECTED_18_CORE_SYMBOLS: tuple[str, ...] = (
    "Depot",
    "PackRegistry",
    "SmartScript",
    "DagExecutor",
    "DagManifest",
    "ExecContext",
    "Comb",
    "Compose",
    "Pipe",
    "Branch",
    "FanOut",
    "Judge",
    "Fence",
    "Fallback",
    "compile_expr",
    "StaticProofCertificateV1",
    "VerificationPolicy",
    "verify_manifest_static",
)


def _sample_manifest() -> dict[str, Any]:
    return {
        "schema_version": "smartscript.v2",
        "id": "fractalpus.test.v040.manifest",
        "name": "Adapter Verification Manifest",
        "version": "1.0.0",
        "steps": [
            {
                "id": "step_a",
                "kind": "det",
                "ref": "depot://test/step_a",
                "depends_on": [],
            },
            {
                "id": "step_b",
                "kind": "det",
                "ref": "depot://test/step_b",
                "depends_on": ["step_a"],
            },
        ],
    }


def _block_smartscript_depot(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = importlib.import_module

    def _guarded_import(name: str, package: str | None = None) -> Any:
        if name == "smartscript_depot" or name.startswith("smartscript_depot."):
            raise ImportError(f"Simulated missing package: {name}")
        return real_import(name, package)

    monkeypatch.setattr(importlib, "import_module", _guarded_import)


@pytest.mark.skipif(
    not is_depot_available(),
    reason="optional smartscript-depot not installed",
)
class TestLiveV040Adapter:
    """Live ``smartscript-depot`` v0.4.0 adapter behavior."""

    def test_availability_version_and_safe_import_subpackages(self) -> None:
        assert ssdepot_v040_adapter.is_depot_available() is True

        version = ssdepot_v040_adapter.get_depot_version()
        assert isinstance(version, str) and len(version) > 0

        studio_mod = ssdepot_v040_adapter.safe_import_subpackage("studio")
        assert studio_mod is not None
        assert studio_mod.__name__ == "smartscript_depot.studio"

        optimizer_mod = ssdepot_v040_adapter.safe_import_subpackage("smartscript_depot.optimizer")
        assert optimizer_mod is not None
        assert optimizer_mod.__name__ == "smartscript_depot.optimizer"

    def test_get_depot_symbols_exposes_all_18_core_and_subpackages(self) -> None:
        symbols = ssdepot_v040_adapter.get_depot_symbols()

        for sym_name in EXPECTED_18_CORE_SYMBOLS:
            assert sym_name in symbols, f"Missing symbol key: {sym_name}"
            assert symbols[sym_name] is not None, f"Core symbol resolved to None: {sym_name}"

        for sub_name in ("studio", "optimizer", "federation"):
            assert sub_name in symbols, f"Missing subpackage key: {sub_name}"
            assert symbols[sub_name] is not None, f"Subpackage resolved to None: {sub_name}"

    def test_probe_v040_capabilities(self) -> None:
        report = ssdepot_v040_adapter.probe_v040_capabilities()

        assert report["installed"] is True
        assert report["calls_ssdepot"] is True
        assert isinstance(report["version"], str) and report["version"]
        assert report["missing_hint"] == ""

        assert isinstance(report["symbols"], dict)
        for sym_name in EXPECTED_18_CORE_SYMBOLS:
            assert report["symbols"].get(sym_name) is True

        assert isinstance(report["subpackages"], dict)
        for sub_name in ("studio", "optimizer", "federation"):
            assert report["subpackages"].get(sub_name) is True

    def test_factory_helpers_with_tmp_root(self, tmp_path: Path) -> None:
        registry = ssdepot_v040_adapter.create_pack_registry(roots=[tmp_path])
        assert registry is not None

        depot = ssdepot_v040_adapter.create_depot(roots=[tmp_path])
        assert depot is not None

        executor = ssdepot_v040_adapter.create_dag_executor()
        assert executor is not None

    def test_verify_manifest_certificate_live(self) -> None:
        result = ssdepot_v040_adapter.verify_manifest_certificate(_sample_manifest())

        assert result["calls_ssdepot"] is True
        assert result["installed"] is True
        assert result["verified"] is True
        assert result["verdict"] == "ALIGNED"
        assert isinstance(result["certificate"], dict)
        assert result["certificate"].get("schema_version") == "static_proof_certificate.v1"

    def test_live_algebra_combinators_and_compile_and_execute_expr(self) -> None:
        symbols = ssdepot_v040_adapter.get_depot_symbols()
        for comb_name in ("Compose", "Pipe", "FanOut", "Judge", "Fence", "Fallback"):
            assert symbols[comb_name] is not None

        # Instantiate a live Fence combinator directly and execute it via ExecContext
        fence = symbols["Fence"](variant="airlock", label="untrusted")
        ctx = symbols["ExecContext"](inputs={"k": "v"})
        direct_res = fence({"k": "v"}, ctx)
        assert getattr(direct_res, "ok", False) is True

        # Execute through compile_and_execute_expr
        compiled_res = ssdepot_v040_adapter.compile_and_execute_expr(
            {"op": "fence", "variant": "airlock", "label": "untrusted"},
            inputs={"k": "v"},
        )
        assert compiled_res["calls_ssdepot"] is True
        assert compiled_res["installed"] is True
        assert compiled_res["ok"] is True


class TestSterileFallbackWhenAbsent:
    """Clean graceful sterile fallback when ``smartscript-depot`` is absent."""

    def test_adapter_sterile_fallback(self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
        _block_smartscript_depot(monkeypatch)

        assert ssdepot_v040_adapter.is_depot_available() is False
        assert ssdepot_v040_adapter.get_depot_version() is None
        assert ssdepot_v040_adapter.safe_import_subpackage("studio") is None
        assert ssdepot_v040_adapter.safe_import_subpackage("smartscript_depot.optimizer") is None

        symbols = ssdepot_v040_adapter.get_depot_symbols()
        assert all(v is None for v in symbols.values())

        caps = ssdepot_v040_adapter.probe_v040_capabilities()
        assert caps["installed"] is False
        assert caps["calls_ssdepot"] is False
        assert all(v is False for v in caps["symbols"].values())
        assert all(v is False for v in caps["subpackages"].values())

        assert ssdepot_v040_adapter.create_depot(roots=[tmp_path]) is None
        assert ssdepot_v040_adapter.create_pack_registry(roots=[tmp_path]) is None
        assert ssdepot_v040_adapter.create_dag_executor() is None

        cert_res = ssdepot_v040_adapter.verify_manifest_certificate(_sample_manifest())
        assert cert_res["calls_ssdepot"] is False
        assert cert_res["installed"] is False
        assert cert_res["fallback_mode"] == "sterile_fallback"
        assert cert_res["verified"] is False

        expr_res = ssdepot_v040_adapter.compile_and_execute_expr(
            {"op": "fence", "variant": "airlock", "label": "untrusted"},
            inputs={"k": "v"},
        )
        assert expr_res["calls_ssdepot"] is False
        assert expr_res["installed"] is False
        assert expr_res["fallback_mode"] == "sterile_fallback"
        assert expr_res["ok"] is False


class TestRefreshedBridges:
    """Refreshed v0.2.1 / v0.3.0 bridges routing through ``ssdepot_v040_adapter``."""

    @pytest.mark.skipif(
        not is_depot_available(),
        reason="optional smartscript-depot not installed",
    )
    def test_bridges_live_probe(self) -> None:
        v021 = ssdepot_v021_bridge.probe_depot_capabilities()
        assert v021["installed"] is True
        assert v021["ok"] is True
        assert v021["v040_capabilities"]["calls_ssdepot"] is True

        v030_opt = ssdepot_v030_optimizer.probe_optimizer_replay_capabilities()
        assert v030_opt["installed"] is True
        assert v030_opt["capabilities"]["verification"]["available"] is True
        assert v030_opt["v040_capabilities"]["calls_ssdepot"] is True

        v030_studio = ssdepot_v030_studio.probe_studio_capability()
        assert v030_studio["installed"] is True
        assert v030_studio["module"] == "smartscript_depot.studio"
        assert v030_studio["v040_capabilities"]["calls_ssdepot"] is True

    def test_bridges_absent_fallback(self, monkeypatch: pytest.MonkeyPatch) -> None:
        _block_smartscript_depot(monkeypatch)

        v021 = ssdepot_v021_bridge.probe_depot_capabilities()
        assert v021["installed"] is False
        assert v021["v020_unlocked"] is False
        assert v021["v021_unlocked"] is False

        v030_opt = ssdepot_v030_optimizer.probe_optimizer_replay_capabilities()
        assert v030_opt["installed"] is False
        assert v030_opt["available"] is False

        v030_studio = ssdepot_v030_studio.probe_studio_capability()
        assert v030_studio["installed"] is False
        assert v030_studio["available"] is False


class TestDepotParityCLI:
    """Live CLI ``fractalpus depot-parity --json`` checks."""

    def test_cli_main_depot_parity_json(self, capsys: pytest.CaptureFixture[str]) -> None:
        rc = cli_main(["depot-parity", "--json"])
        assert rc == 0

        captured = capsys.readouterr()
        payload = json.loads(captured.out)
        expected = is_depot_available()
        assert payload["installed"] == expected
        assert payload["calls_ssdepot"] == expected
        assert payload["CALLS_SSDEPOT"] == expected
        if expected:
            assert payload["symbol_parity"]["all_present"] is True

    def test_subprocess_depot_parity_json(self) -> None:
        proc = subprocess.run(
            [sys.executable, "-m", "fractalpus", "depot-parity", "--json"],
            capture_output=True,
            text=True,
            check=False,
        )
        assert proc.returncode == 0, f"stderr={proc.stderr}"
        payload = json.loads(proc.stdout)
        expected = is_depot_available()
        assert payload["installed"] == expected
        assert payload["calls_ssdepot"] == expected
        assert payload["CALLS_SSDEPOT"] == expected
