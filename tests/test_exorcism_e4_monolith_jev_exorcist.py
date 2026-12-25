"""Integration, architectural, monkeypatch, CLI, and packaging tests for Exorcism E4 (#2226).

Verifies the Strangler-Fig cellular splits of:
- ``scripts/jev_adapter.py`` -> thin facade + ``fractalpus/jev_cells/**`` (#2232)
- ``fractalpus/exorcist.py`` -> thin facade + ``fractalpus/exorcist_cells/**`` (#2233)
"""

from __future__ import annotations

import ast
import importlib.util
import json
import os
from pathlib import Path
import subprocess
import sys
from typing import Any

import pytest
import setuptools

REPO_ROOT = Path(__file__).resolve().parent.parent


def _line_count(path: Path) -> int:
    return len(path.read_text(encoding="utf-8").splitlines())


def _subprocess_env() -> dict[str, str]:
    env = os.environ.copy()
    existing = env.get("PYTHONPATH", "")
    repo_str = str(REPO_ROOT)
    env["PYTHONPATH"] = f"{repo_str}{os.pathsep}{existing}" if existing else repo_str
    return env


# ---------------------------------------------------------------------------
# 1. Facade & Cell LOC Contracts
# ---------------------------------------------------------------------------


def test_jev_adapter_facade_and_cells_loc_contract() -> None:
    facade = REPO_ROOT / "scripts" / "jev_adapter.py"
    cells_dir = REPO_ROOT / "fractalpus" / "jev_cells"
    assert facade.is_file(), f"Missing facade: {facade}"
    assert cells_dir.is_dir(), f"Missing cells package: {cells_dir}"

    facade_loc = _line_count(facade)
    assert facade_loc < 450, f"scripts/jev_adapter.py must be < 450 LOC, got {facade_loc}"

    required_cells = {
        "transport_retry",
        "batch_bisect",
        "vision_assets",
        "cache_keys",
        "receipts",
        "ask_pack_core",
        "done_auditor",
        "__init__",
    }
    present_cells = {p.stem for p in cells_dir.glob("*.py")}
    missing = required_cells - present_cells
    assert not missing, f"Missing expected jev_cells modules: {sorted(missing)}"

    for cell_path in sorted(cells_dir.glob("*.py")):
        loc = _line_count(cell_path)
        assert loc < 900, f"{cell_path.relative_to(REPO_ROOT)} exceeds 900 LOC ({loc})"


def test_exorcist_facade_and_cells_loc_contract() -> None:
    facade = REPO_ROOT / "fractalpus" / "exorcist.py"
    cells_dir = REPO_ROOT / "fractalpus" / "exorcist_cells"
    assert facade.is_file(), f"Missing facade: {facade}"
    assert cells_dir.is_dir(), f"Missing cells package: {cells_dir}"

    facade_loc = _line_count(facade)
    assert facade_loc < 400, f"fractalpus/exorcist.py must be < 400 LOC, got {facade_loc}"

    required_cells = {
        "models",
        "harvester_docs",
        "harvester_git",
        "harvester_structural",
        "evaluator_jev",
        "classifier",
        "compost",
        "renderer",
        "__init__",
    }
    present_cells = {p.stem for p in cells_dir.glob("*.py")}
    missing = required_cells - present_cells
    assert not missing, f"Missing expected exorcist_cells modules: {sorted(missing)}"

    for cell_path in sorted(cells_dir.glob("*.py")):
        loc = _line_count(cell_path)
        assert loc < 900, f"{cell_path.relative_to(REPO_ROOT)} exceeds 900 LOC ({loc})"


# ---------------------------------------------------------------------------
# 2. Public API & Monkeypatch Propagation
# ---------------------------------------------------------------------------


def test_jev_adapter_public_and_private_symbols_dual_import() -> None:
    import fractalpus.jev_adapter as pkg_mod

    spec = importlib.util.spec_from_file_location(
        "_e4_jev_adapter_direct", REPO_ROOT / "scripts" / "jev_adapter.py"
    )
    assert spec is not None and spec.loader is not None
    direct_mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(direct_mod)

    expected_symbols = (
        "DEFAULT_MODEL",
        "DEFAULT_BASE_URL",
        "TYPESAFE_STD_2027_INPUT_USD_PER_1M",
        "HOSTED_JEV_PRICING_BASIS",
        "resolve_api_key",
        "_send_json_request_raw",
        "_execute_post_with_retry",
        "ask_pack",
        "evaluate",
        "audit_done_receipt_payload",
        "compute_judgment_cache_key",
        "prepare_vision_image_bytes",
        "append_receipt",
        "main",
    )
    for sym in expected_symbols:
        assert hasattr(pkg_mod, sym), f"fractalpus.jev_adapter missing {sym}"
        assert hasattr(direct_mod, sym), f"direct jev_adapter missing {sym}"


def test_jev_adapter_monkeypatch_propagates_to_cells(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import io
    import fractalpus.jev_adapter as jev_adapter

    # 1) Monkeypatch public resolve_api_key on the facade and verify is_configured() sees it
    calls: list[str] = []
    synthetic_key = "sk-" + "e4-monkeypatch-test-key"
    synthetic_short = "sk-" + "test"

    def fake_resolve_api_key(*_args: Any, **_kwargs: Any) -> tuple[str | None, str]:
        calls.append("resolve_api_key")
        return (synthetic_key, "env:TEST")

    monkeypatch.setattr(jev_adapter, "resolve_api_key", fake_resolve_api_key)
    assert jev_adapter.is_configured() is True
    assert "resolve_api_key" in calls

    # 2) Inject a real boundary HTTP opener into _execute_post_with_retry via the facade
    #    and verify the transport_retry + batch_bisect cells validate and return the response
    opener_calls: list[str] = []

    class _FakeHTTPResponse(io.BytesIO):
        status = 200
        headers: dict[str, str] = {}

        def __enter__(self) -> "_FakeHTTPResponse":
            return self

        def __exit__(self, *_exc: Any) -> None:
            self.close()

    def boundary_opener(req: Any, timeout: float = 5.0) -> _FakeHTTPResponse:
        del timeout
        opener_calls.append(str(req.full_url))
        payload = {"model": jev_adapter.DEFAULT_MODEL, "answers": {"q1": {"yes": 0.9, "no": 0.1}}}
        return _FakeHTTPResponse(json.dumps(payload).encode("utf-8"))

    body, attempts, status, fallback_reason, err_summary, resp_sha = (
        jev_adapter._execute_post_with_retry(
            url="https://api.typesafe.ai/v1/systemone",
            body_bytes=json.dumps({"model": jev_adapter.DEFAULT_MODEL, "questions": {}}).encode(
                "utf-8"
            ),
            headers={"Authorization": "Bearer " + synthetic_short},
            timeout_s=5.0,
            max_retries=0,
            secret=synthetic_short,
            opener=boundary_opener,
        )
    )
    assert status == "ok"
    assert fallback_reason is None
    assert err_summary is None
    assert attempts == 1
    assert isinstance(body, dict) and body.get("answers", {}).get("q1", {}).get("yes") == 0.9
    assert isinstance(resp_sha, str) and bool(resp_sha)
    assert opener_calls == ["https://api.typesafe.ai/v1/systemone"]


def test_exorcist_public_symbols_and_monkeypatch_propagation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import fractalpus.exorcist as exorcist

    expected_symbols = (
        "SCHEMA_VERSION",
        "BUCKET_KEEP_REAL_INVARIANT",
        "BUCKET_CHALLENGE_SUSPECT_DEMON",
        "BUCKET_DISJOINT_RESCUE_PLAN",
        "harvest_repo_evidence",
        "evaluate_evidence_with_intelligence",
        "classify_three_buckets",
        "apply_lossless_compost",
        "render_exorcism_report_markdown",
        "emit_council_manifest",
        "_run_git",
        "_persist_exorcism_receipt",
        "main",
    )
    for sym in expected_symbols:
        assert hasattr(exorcist, sym), f"fractalpus.exorcist missing {sym}"

    # Create a tiny temp repo
    (tmp_path / "README.md").write_text("# Demo\n\nSimple test repo.\n", encoding="utf-8")
    (tmp_path / "app.py").write_text("def add(a: int, b: int) -> int:\n    return a + b\n", encoding="utf-8")

    # 1) Monkeypatch public exorcist.harvest_repo_evidence and render_exorcism_report_markdown
    #    and verify exorcist.main() delegates to the monkeypatched facade symbols
    harvest_calls: list[Path] = []
    render_calls: list[str] = []
    real_harvest = exorcist.harvest_repo_evidence
    real_render = exorcist.render_exorcism_report_markdown

    def spy_harvest(repo_root: Path, **kwargs: Any) -> Any:
        harvest_calls.append(Path(repo_root))
        return real_harvest(repo_root, **kwargs)

    def spy_render(assessment: Any, **kwargs: Any) -> str:
        render_calls.append(assessment.schema_version)
        return real_render(assessment, **kwargs)

    monkeypatch.setattr(exorcist, "harvest_repo_evidence", spy_harvest)
    monkeypatch.setattr(exorcist, "render_exorcism_report_markdown", spy_render)
    rc = exorcist.main(["--repo", str(tmp_path), "--harvest", "--json"])
    assert rc == 0
    assert harvest_calls and harvest_calls[0].resolve() == tmp_path.resolve()
    assert render_calls == [exorcist.SCHEMA_VERSION]


# ---------------------------------------------------------------------------
# 3. Real CLI Entrypoints
# ---------------------------------------------------------------------------


def test_exorcist_cli_harvest_json_real_subprocess(tmp_path: Path) -> None:
    (tmp_path / "README.md").write_text("# Tiny App\n", encoding="utf-8")
    (tmp_path / "AGENTS.md").write_text("# Rules\n- Keep tests real.\n", encoding="utf-8")
    (tmp_path / "mod.py").write_text("VALUE = 1\n", encoding="utf-8")

    proc = subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus.exorcist", "--repo", str(tmp_path), "--harvest", "--json"],
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"exorcist CLI failed: {proc.stderr}"
    payload = json.loads(proc.stdout)
    assert "schema_version" in payload
    evidence = payload.get("evidence", payload)
    assert "structural_inventory" in evidence
    assert "instruction_docs" in evidence
    assert "git_archaeology" in evidence


def test_jev_adapter_cli_help_real_subprocess() -> None:
    proc = subprocess.run(
        [sys.executable, "-B", str(REPO_ROOT / "scripts" / "jev_adapter.py"), "--help"],
        cwd=str(REPO_ROOT),
        env=_subprocess_env(),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"jev_adapter --help failed: {proc.stderr}"
    assert "usage" in proc.stdout.lower()


# ---------------------------------------------------------------------------
# 4. Contention Radar Drop (fractalpus architect scan)
# ---------------------------------------------------------------------------


def test_contention_radar_reports_reduced_loc_for_facades() -> None:
    from fractalpus.architect import scan_contention

    report = scan_contention(REPO_ROOT, top_n=15)
    hotspots = report.get("hotspots", [])
    top_paths = {str(item.get("path", "")).replace("\\", "/") for item in hotspots}

    # Neither facade should remain a top-15 monolith contention hub
    assert "scripts/jev_adapter.py" not in top_paths, (
        "scripts/jev_adapter.py should no longer appear in top-15 contention hubs"
    )
    assert "fractalpus/exorcist.py" not in top_paths, (
        "fractalpus/exorcist.py should no longer appear in top-15 contention hubs"
    )

    # All files in report (if listed) must reflect small facade LOC (< 450)
    for item in hotspots:
        rel = str(item.get("path", "")).replace("\\", "/")
        if rel in {"scripts/jev_adapter.py", "fractalpus/exorcist.py"}:
            assert int(item.get("loc", 9999)) < 450


# ---------------------------------------------------------------------------
# 5. Wheel Packaging Discovery
# ---------------------------------------------------------------------------


def test_setuptools_find_packages_discovers_new_cell_packages() -> None:
    discovered = set(
        setuptools.find_packages(
            where=str(REPO_ROOT),
            include=["fractalpus*"],
            exclude=["benchmarks*", "tests*"],
        )
    )
    assert "fractalpus.jev_cells" in discovered, (
        f"fractalpus.jev_cells not auto-discovered: {sorted(discovered)}"
    )
    assert "fractalpus.exorcist_cells" in discovered, (
        f"fractalpus.exorcist_cells not auto-discovered: {sorted(discovered)}"
    )


# ---------------------------------------------------------------------------
# 6. Active Scar Hygiene (SSOT Pricing & Model Slug)
# ---------------------------------------------------------------------------


def test_cells_respect_budget_ledger_ssot_without_hardcoded_pricing_rates() -> None:
    import fractalpus.budget.ledger as ledger
    import fractalpus.jev_adapter as jev_adapter

    # Runtime SSOT identity: jev_adapter pricing constants must match ledger SSOT
    assert jev_adapter.TYPESAFE_STD_2027_INPUT_USD_PER_1M == ledger.TYPESAFE_STD_2027_INPUT_USD_PER_1M
    assert jev_adapter.TYPESAFE_STD_2027_OUTPUT_USD_PER_1M == ledger.TYPESAFE_STD_2027_OUTPUT_USD_PER_1M
    assert jev_adapter.HOSTED_JEV_PRICING_BASIS == ledger.HOSTED_JEV_PRICING_BASIS

    # Static AST hygiene: no cell in jev_cells/ or exorcist_cells/ may hardcode 0.042 pricing rate
    for pkg_dir in (
        REPO_ROOT / "fractalpus" / "jev_cells",
        REPO_ROOT / "fractalpus" / "exorcist_cells",
    ):
        for py_file in sorted(pkg_dir.glob("*.py")):
            tree = ast.parse(py_file.read_text(encoding="utf-8"), filename=str(py_file))
            for node in ast.walk(tree):
                if isinstance(node, ast.Constant) and isinstance(node.value, float):
                    assert node.value != 0.042, (
                        f"Hardcoded pricing rate 0.042 in {py_file.relative_to(REPO_ROOT)}:{node.lineno}; "
                        "import from fractalpus.budget.ledger instead"
                    )
