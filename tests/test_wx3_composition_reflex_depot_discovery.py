"""Tests for WX-3: composition_reflex_hook.py depot:// discovery & smartscript.v2.1 skeletons."""
from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "hooks" / "composition_reflex_hook.py"

sys.path.insert(0, str(REPO_ROOT))

from hooks.composition_reflex_hook import (
    CompositionReflexController,
    PortalIndex,
    clear_portal_index_cache,
)


def _write_pack_manifest(
    packs_dir: Path,
    pack_id: str,
    *,
    keywords: list[str] | None = None,
    description: str = "",
    parameters: list[dict[str, object]] | None = None,
    depot_uri: str | None = None,
) -> Path:
    pack_dir = packs_dir / pack_id
    pack_dir.mkdir(parents=True, exist_ok=True)
    payload: dict[str, object] = {
        "id": pack_id,
        "name": f"Pack {pack_id}",
        "description": description or f"Synthetic depot pack {pack_id}",
        "keywords": keywords or [pack_id, "synthetic"],
        "parameters": parameters or [],
    }
    if depot_uri:
        payload["depot_uri"] = depot_uri
    manifest_path = pack_dir / "manifest.json"
    manifest_path.write_text(json.dumps(payload, indent=2), encoding="utf-8")
    return manifest_path


def test_depot_pack_discovery_and_mtime_invalidation(tmp_path: Path) -> None:
    clear_portal_index_cache()
    repo = tmp_path / "repo"
    repo.mkdir()
    packs_dir = tmp_path / "depot_packs"
    manifest = _write_pack_manifest(
        packs_dir,
        "alpha-verify",
        keywords=["alpha", "verify", "pytest"],
        description="Verify alpha suite",
        parameters=[{"name": "target", "param_type": "str"}],
    )

    idx = PortalIndex(repo, depot_pack_dirs=(packs_dir,))
    rec = idx.get("alpha-verify")
    assert rec is not None
    assert rec.source == "smartscript_depot"
    assert rec.depot_uri == "depot://alpha-verify"
    assert rec.parameters == ("target",)
    assert not idx.is_stale()

    # Mutate manifest with a strictly newer mtime and verify cache invalidation.
    updated = json.loads(manifest.read_text(encoding="utf-8"))
    updated["description"] = "Updated alpha verification suite"
    updated["keywords"] = ["alpha", "verify", "zanzibar"]
    manifest.write_text(json.dumps(updated, indent=2), encoding="utf-8")
    future_ns = manifest.stat().st_mtime_ns + 1_000_000_000
    os.utime(manifest, ns=(future_ns, future_ns))

    assert idx.is_stale()
    idx.refresh(force=False)
    refreshed = idx.get("alpha-verify")
    assert refreshed is not None
    assert "zanzibar" in refreshed.keywords


def test_latency_under_5ms_p95_with_50_plus_depot_packs(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    repo.mkdir()
    packs_dir = tmp_path / "depot_packs"
    for i in range(55):
        _write_pack_manifest(
            packs_dir,
            f"pack-{i:02d}",
            keywords=[f"tool{i}", "verify", "check"],
            description=f"Synthetic pack {i} for latency check",
        )

    idx = PortalIndex(repo, depot_pack_dirs=(packs_dir,))
    assert idx.portal_count >= 55

    # Warmup
    idx.match("tool27 verify", check_mtime=False)

    samples_ms: list[float] = []
    for _ in range(100):
        t0 = time.perf_counter_ns()
        match = idx.match("tool27 verify", check_mtime=False)
        samples_ms.append((time.perf_counter_ns() - t0) / 1_000_000.0)
        assert match is not None
        assert match.portal_id == "pack-27"

    samples_ms.sort()
    p95_ms = samples_ms[int(0.95 * (len(samples_ms) - 1))]
    assert p95_ms < 5.0, f"Expected p95 < 5ms, got {p95_ms:.4f}ms"


def test_smartscript_v21_multitier_skeleton_and_verification(tmp_path: Path) -> None:
    ctrl = CompositionReflexController(tmp_path, recurrence_threshold=2, persist=False)
    r1 = ctrl.observe("python -m pytest tests/unit")
    assert r1.state == "IDLE"

    r2 = ctrl.observe("python -m pytest tests/unit")
    assert r2.state == "RESUME"
    assert r2.draft is not None
    assert r2.draft.schema_version == "smartscript.v2.1"
    assert r2.draft.s0.get("on_failure") == "escalate_s1"
    assert r2.draft.s1_gate.get("enabled") is True
    assert r2.draft.s1_gate.get("fallback") == "s2_fast"
    assert r2.draft.s2_fast.get("enabled") is True
    assert r2.verification is not None
    assert r2.verification.passed is True
    assert r2.verification.checks.get("multi_tier_ok") is True


def test_multistep_shell_chain_redirects(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops" / "smartscripts"
    ops_dir.mkdir(parents=True)
    portal_payload = {
        "skill_id": "pre-pr-verify",
        "workflow_name": "Pre-PR Verify",
        "description": "Run pytest and ruff before pushing PR",
        "keywords": ["pytest", "ruff", "git", "push", "verify"],
        "parameters": [{"name": "repo_root"}],
        "steps": [{"action": "pytest -q"}],
    }
    (ops_dir / "pre-pr-verify.json").write_text(json.dumps(portal_payload), encoding="utf-8")

    packs_dir = tmp_path / "depot_packs"
    _write_pack_manifest(
        packs_dir,
        "depot-lint",
        keywords=["depotlint", "flake", "chain"],
        description="Run depot lint chain",
        parameters=[{"name": "target_dir"}],
    )

    idx = PortalIndex(repo, depot_pack_dirs=(packs_dir,))

    ops_match = idx.match("pytest -q && ruff check src && git push origin HEAD")
    assert ops_match is not None
    assert "fractalpus smartscripts run pre-pr-verify" in ops_match.nudge
    assert "--input repo_root=..." in ops_match.nudge
    assert "chief_of_staff" in ops_match.nudge

    depot_match = idx.match("depotlint flake && depotlint chain")
    assert depot_match is not None
    assert "smartscript_depot run depot://depot-lint" in depot_match.nudge
    assert "--input target_dir=..." in depot_match.nudge


def test_isolation_smoke_import() -> None:
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            (
                "import importlib.util, sys; "
                f"spec = importlib.util.spec_from_file_location('composition_reflex_hook', r'{HOOK_PATH}'); "
                "mod = importlib.util.module_from_spec(spec); "
                "sys.modules['composition_reflex_hook'] = mod; "
                "spec.loader.exec_module(mod); "
                "assert hasattr(mod, 'PortalIndex'); "
                "assert hasattr(mod, 'ExtractedPortalDraftV1')"
            ),
        ],
        check=False,
        capture_output=True,
        text=True,
    )
    assert proc.returncode == 0, f"Isolation import failed: {proc.stderr}"
