"""Behavioral tests for SmartScripts pack provenance, Hybrid DAG execution, CLI hygiene, and store GC."""

from __future__ import annotations

import hashlib
import json
import os
import subprocess
import sys
import sysconfig
import time
from pathlib import Path
from typing import Any

import pytest

from fractalpus.smartscripts import pack_loader
from fractalpus.smartscripts.compiler import (
    SmartScriptManifest,
    SmartScriptStep,
    _write_version_artifacts,
)
from fractalpus.smartscripts.library.registry import (
    doctor_library_packs,
    run_library_pack,
)

REPO_ROOT = Path(__file__).resolve().parents[1]
REPO_PACKS_DIR = REPO_ROOT / "smartscripts" / "packs"


def _run_cli(*args: str, cwd: Path | None = None) -> subprocess.CompletedProcess[str]:
    env = os.environ.copy()
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return subprocess.run(
        [sys.executable, "-m", "fractalpus", *args],
        check=False,
        cwd=str(cwd or REPO_ROOT),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=90,
        env=env,
    )


def _create_skill_dir(
    store_dir: Path,
    skill_id: str,
    *,
    action: str = "pytest -q",
    script_text: str | None = None,
    age_days: float | None = None,
    empty_manifest_sha: bool = False,
    tamper_script: bool = False,
    verified_run_count: int = 1,
    provenance: str = "live_execution",
) -> tuple[Path, Path, Path]:
    step = SmartScriptStep(
        step_index=0,
        step_kind="shell",
        modality="shell",
        action=action,
        expected_exit_code=0,
    )
    manifest = SmartScriptManifest(
        skill_id=skill_id,
        workflow_name=skill_id,
        version=1,
        provenance=provenance,
        verified_run_count=verified_run_count,
        steps=[step],
        compiled_at_utc="2026-12-01T00:00:00Z",
        script_filename="v1_script.py",
    )
    source = (
        script_text
        if script_text is not None
        else f"def run(inputs=None):\n    return {{'ok': True, 'skill': {skill_id!r}}}\n"
    )
    script_path, manifest_path = _write_version_artifacts(
        store_dir,
        manifest,
        source,
        active_reason="test_fixture",
    )
    skill_dir = store_dir / skill_id

    if empty_manifest_sha:
        data = json.loads(manifest_path.read_text(encoding="utf-8"))
        data["manifest_sha256"] = ""
        manifest_path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")

    if tamper_script:
        script_path.write_text(source + "# tampered bytes\n", encoding="utf-8")

    if age_days is not None:
        old_ts = time.time() - (age_days * 86400.0)
        for p in (script_path, manifest_path, skill_dir):
            os.utime(p, (old_ts, old_ts))

    return skill_dir, manifest_path, script_path


# ---------------------------------------------------------------------------
# 1. pack_loader precedence & provenance
# ---------------------------------------------------------------------------


def test_pack_loader_prefers_repo_checkout_over_wheel_data(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_data = tmp_path / "fake_site"
    fake_packs = fake_data / "share" / "fractalpus" / "smartscripts" / "packs"
    fake_packs.mkdir(parents=True)

    orig_get_path = sysconfig.get_path

    def _patched_get_path(name: str, *args: Any, **kwargs: Any) -> str | None:
        if name == "data":
            return str(fake_data)
        return orig_get_path(name, *args, **kwargs)

    monkeypatch.setattr(sysconfig, "get_path", _patched_get_path)

    resolved_dir = pack_loader.get_packs_dir()
    provenance = pack_loader.get_packs_provenance()

    assert resolved_dir.resolve() == REPO_PACKS_DIR.resolve()
    assert provenance["source"] == "repo_checkout"
    assert Path(provenance["packs_dir"]).resolve() == REPO_PACKS_DIR.resolve()


def test_pack_loader_falls_back_to_wheel_data_when_repo_absent(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_wheel_packs = tmp_path / "share" / "fractalpus" / "smartscripts" / "packs"
    fake_wheel_packs.mkdir(parents=True)
    missing_repo = tmp_path / "nonexistent_repo" / "smartscripts" / "packs"
    missing_plugin = tmp_path / "nonexistent_plugin" / "smartscripts" / "packs"

    monkeypatch.setattr(
        pack_loader,
        "_candidate_packs_entries",
        lambda: [
            (missing_repo, "repo_checkout"),
            (missing_plugin, "plugin_root"),
            (fake_wheel_packs, "wheel_data"),
        ],
    )

    resolved_dir = pack_loader.get_packs_dir()
    provenance = pack_loader.get_packs_provenance()

    assert resolved_dir.resolve() == fake_wheel_packs.resolve()
    assert provenance["source"] == "wheel_data"
    assert Path(provenance["packs_dir"]).resolve() == fake_wheel_packs.resolve()


# ---------------------------------------------------------------------------
# 2. Hybrid DAG execution & doctor
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pack_id", "wire_type"),
    [
        ("dev-diff-review", "score"),
        ("quality-slop-audit", "choice"),
        ("swarm-wave-readiness", "noul"),
    ],
)
def test_hybrid_dag_packs_execute_s0_s1_s2_with_injected_handlers(
    pack_id: str, wire_type: str, tmp_path: Path
) -> None:
    s1_calls: list[dict[str, Any]] = []
    s2_calls: list[dict[str, Any]] = []

    target_root = REPO_ROOT
    if pack_id == "quality-slop-audit":
        (tmp_path / "README.md").write_text("# Clean Doc\n\nConcise technical note.\n", encoding="utf-8")
        target_root = tmp_path

    def _fake_ask_pack(*args: Any, **kwargs: Any) -> dict[str, Any]:
        s1_calls.append({"args": args, "kwargs": kwargs})
        answer: Any
        if wire_type == "score":
            answer = 0.25
        elif wire_type == "choice":
            answer = "pass"
        else:
            answer = True
        return {
            "status": "ok",
            "answer": answer,
            "answers": [{"answer": answer}],
            "model": "jev-1.16.0",
            "input_tokens": 32,
            "output_tokens": 8,
            "call_id": f"test-jev-{pack_id}",
            "tri_state": "act",
        }

    def _fake_embedded_s2(**kwargs: Any) -> dict[str, Any]:
        s2_calls.append(dict(kwargs))
        return {
            "status": "ok",
            "content": f"Synthesized guidance for {pack_id}.",
            "model": "test/embedded-s2",
            "input_tokens": 48,
            "output_tokens": 16,
        }

    receipt = run_library_pack(
        pack_id,
        repo_root=target_root,
        dry_run=False,
        ask_pack_fn=_fake_ask_pack,
        embedded_s2_fn=_fake_embedded_s2,
    )

    assert receipt["ok"] is True
    assert receipt["pack_id"] == pack_id
    assert receipt["execution_mode"] == "hybrid_dag"
    assert len(s1_calls) == 1
    assert len(s2_calls) == 1

    dag_receipt = receipt["dag_receipt"]
    assert isinstance(dag_receipt, dict)
    assert dag_receipt.get("plan_id")
    assert dag_receipt.get("plan_hash")
    assert dag_receipt.get("wave_count", 0) >= 2

    node_receipts = dag_receipt.get("node_receipts") or []
    assert len(node_receipts) >= 3
    kinds_or_tiers = {
        str(nr.get("kind") or nr.get("node_kind") or nr.get("tier") or "")
        for nr in node_receipts
        if isinstance(nr, dict)
    }
    blob = " ".join(kinds_or_tiers).lower()
    assert "det" in blob
    assert "jev_s1" in blob
    assert "embedded_s2" in blob


def test_hybrid_dag_pack_offline_fallback_is_honest_without_api_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(Path, "home", lambda: tmp_path)
    for var in ("TYPESAFE_API_KEY", "JEV_API_KEY", "OPENROUTER_API_KEY"):
        monkeypatch.delenv(var, raising=False)

    receipt = run_library_pack(
        "dev-diff-review",
        repo_root=REPO_ROOT,
        dry_run=False,
    )

    assert receipt["execution_mode"] == "hybrid_dag"
    dag_receipt = receipt["dag_receipt"]
    assert isinstance(dag_receipt, dict)
    assert dag_receipt.get("hosted_jev_calls", 0) == 0

    fallbacks = receipt.get("fallbacks") or dag_receipt.get("offline_fallbacks") or []
    assert len(fallbacks) >= 1
    for fb in fallbacks:
        assert isinstance(fb, dict)
        assert fb.get("live_called") is False
        assert fb.get("status") == "offline_fallback"

    s1_receipts = [
        nr
        for nr in (dag_receipt.get("node_receipts") or [])
        if isinstance(nr, dict) and nr.get("node_kind") == "jev_s1"
    ]
    assert len(s1_receipts) >= 1
    for s1_nr in s1_receipts:
        assert s1_nr.get("status") == "offline_fallback"
        assert s1_nr.get("jev_model_id") is None
        assert s1_nr.get("live_called") is False


def test_hybrid_dag_pack_dry_run_previews_stages_without_side_effects() -> None:
    called = {"s1": 0, "s2": 0}

    def _never_s1(*args: Any, **kwargs: Any) -> dict[str, Any]:
        called["s1"] += 1
        raise AssertionError("ask_pack_fn must not be called in dry_run")

    def _never_s2(**kwargs: Any) -> dict[str, Any]:
        called["s2"] += 1
        raise AssertionError("embedded_s2_fn must not be called in dry_run")

    receipt = run_library_pack(
        "dev-diff-review",
        repo_root=REPO_ROOT,
        dry_run=True,
        ask_pack_fn=_never_s1,
        embedded_s2_fn=_never_s2,
    )

    assert receipt["ok"] is True
    assert receipt["dry_run"] is True
    assert receipt["execution_mode"] == "hybrid_dag"
    assert called == {"s1": 0, "s2": 0}

    preview = receipt.get("dag_plan_preview") or receipt.get("result", {})
    preview_text = json.dumps(preview).lower()
    assert "s0" in preview_text
    assert "s1" in preview_text
    assert "s2" in preview_text


def test_doctor_library_packs_reports_healthy_repo_checkout() -> None:
    report = doctor_library_packs()
    assert report["ok"] is True
    assert report["checked_count"] >= 50
    assert report["packs_source"] == "repo_checkout"


# ---------------------------------------------------------------------------
# 3. smartscripts_cmd CLI & rollback shadow fix
# ---------------------------------------------------------------------------


def test_smartscripts_cli_help_excludes_dead_gen3_commands() -> None:
    proc = _run_cli("smartscripts", "--help")
    assert proc.returncode == 0, proc.stderr
    out = proc.stdout
    for dead_cmd in ("hunt", "consent", "compose", "promote"):
        assert f"\n  {dead_cmd} " not in out, f"Dead Gen-3 command {dead_cmd!r} still advertised in help"
        assert f"\n  {dead_cmd}\n" not in out


def test_smartscripts_rollback_help_routes_to_real_runtime() -> None:
    proc = _run_cli("smartscripts", "rollback", "--help")
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    combined = proc.stdout + proc.stderr
    assert "RuntimeError" not in combined
    assert "smartscripts_hunter" not in combined


def test_smartscripts_promote_exits_2_with_clean_archived_json() -> None:
    proc = _run_cli("smartscripts", "promote", "foo", "--tier", "1", "--json")
    assert proc.returncode == 2, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    assert "Traceback" not in proc.stderr
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["archived"] is True


def test_smartscripts_gc_dry_run_json_returns_expected_schema(tmp_path: Path) -> None:
    store_dir = tmp_path / ".ops" / "smartscripts"
    store_dir.mkdir(parents=True)
    proc = _run_cli(
        "smartscripts",
        "gc",
        "--store-dir",
        str(store_dir),
        "--dry-run",
        "--json",
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    payload = json.loads(proc.stdout)
    for key in (
        "ok",
        "dry_run",
        "scanned_count",
        "noise_removed",
        "ttl_removed",
        "hashes_repaired",
    ):
        assert key in payload
    assert payload["ok"] is True
    assert payload["dry_run"] is True


# ---------------------------------------------------------------------------
# 4. store_gc real temp-dir behavior
# ---------------------------------------------------------------------------


def test_store_gc_dry_run_and_apply_on_realistic_store(tmp_path: Path) -> None:
    from fractalpus.smartscripts.store_gc import run_store_gc

    store_dir = tmp_path / ".ops" / "smartscripts"
    store_dir.mkdir(parents=True)

    # Noise dirs
    _create_skill_dir(store_dir, "jit-set-location-abc", action="Set-Location D:\\repo")
    _create_skill_dir(store_dir, "jit-write-host-def", action="Write-Host hello")
    _create_skill_dir(
        store_dir,
        "jit-a-lastexitcode-write-hos-123",
        action="Write-Host $LASTEXITCODE",
    )

    # Stale TTL jit-* dir (> 30 days old)
    _create_skill_dir(
        store_dir,
        "jit-temp-old",
        action="pytest tests/unit",
        age_days=35.0,
        verified_run_count=0,
        provenance="ephemeral_jit",
    )

    # Real active non-jit skill (even with old mtime — MUST be preserved)
    blood_dir, blood_manifest, blood_script = _create_skill_dir(
        store_dir,
        "blood-check",
        action="fractalpus blood check",
        age_days=90.0,
        verified_run_count=5,
    )

    # Real skill with empty manifest_sha256 and valid script_sha256 (MUST be repaired)
    ts_dir, ts_manifest_path, ts_script_path = _create_skill_dir(
        store_dir,
        "ts-test",
        action="npm test",
        empty_manifest_sha=True,
    )
    ok_before, reason_before = SmartScriptManifest.load(ts_manifest_path).verify_integrity(
        ts_script_path
    )
    assert ok_before is False
    assert "empty" in reason_before.lower()

    # Tampered skill with mismatched script_sha256 (MUST NOT be masked/repaired)
    tampered_dir, tampered_manifest_path, tampered_script_path = _create_skill_dir(
        store_dir,
        "tampered-skill",
        action="pytest -q",
        tamper_script=True,
    )
    orig_tampered_sha = hashlib.sha256(tampered_script_path.read_bytes()).hexdigest()
    ok_tamp_before, _ = SmartScriptManifest.load(tampered_manifest_path).verify_integrity(
        tampered_script_path
    )
    assert ok_tamp_before is False

    # --- Dry run: must mutate nothing ---
    dry = run_store_gc(store_dir, ttl_days=14, dry_run=True)
    assert dry["ok"] is True
    assert dry["dry_run"] is True
    dry_noise_ids = {item["skill_id"] for item in dry["noise_removed"]}
    dry_ttl_ids = {item["skill_id"] for item in dry["ttl_removed"]}
    dry_repaired_ids = {item["skill_id"] for item in dry["hashes_repaired"]}
    assert {
        "jit-set-location-abc",
        "jit-write-host-def",
        "jit-a-lastexitcode-write-hos-123",
    }.issubset(dry_noise_ids)
    assert "jit-temp-old" in dry_ttl_ids
    assert "ts-test" in dry_repaired_ids
    assert "blood-check" not in dry_noise_ids
    assert "blood-check" not in dry_ttl_ids

    # Everything still exists after dry run
    assert (store_dir / "jit-set-location-abc").is_dir()
    assert (store_dir / "jit-temp-old").is_dir()
    assert blood_dir.is_dir()
    assert ts_dir.is_dir()
    assert tampered_dir.is_dir()
    assert SmartScriptManifest.load(ts_manifest_path).manifest_sha256 == ""

    # --- Real run: removes noise & stale TTL, preserves active, repairs ts-test, flags tampered ---
    real = run_store_gc(store_dir, ttl_days=14, dry_run=False)
    assert real["ok"] is True
    assert real["dry_run"] is False

    assert not (store_dir / "jit-set-location-abc").exists()
    assert not (store_dir / "jit-write-host-def").exists()
    assert not (store_dir / "jit-a-lastexitcode-write-hos-123").exists()
    assert not (store_dir / "jit-temp-old").exists()

    # Active old non-jit skill preserved and still intact
    assert blood_dir.is_dir()
    ok_blood, msg_blood = SmartScriptManifest.load(blood_manifest).verify_integrity(blood_script)
    assert ok_blood is True, msg_blood

    # ts-test repaired and passes verify_integrity
    assert ts_dir.is_dir()
    ok_after, msg_after = SmartScriptManifest.load(ts_manifest_path).verify_integrity(ts_script_path)
    assert ok_after is True, msg_after

    # tampered-skill NOT masked
    assert tampered_dir.is_dir()
    tampered_ids = {
        str(item.get("skill_id") if isinstance(item, dict) else item)
        for item in real["tampered"]
    }
    assert "tampered-skill" in tampered_ids
    ok_tamp_after, _ = SmartScriptManifest.load(tampered_manifest_path).verify_integrity(
        tampered_script_path
    )
    assert ok_tamp_after is False
    assert hashlib.sha256(tampered_script_path.read_bytes()).hexdigest() == orig_tampered_sha

    # capability_index.json rebuilt
    index_path = store_dir / "capability_index.json"
    assert index_path.is_file()
    index_data = json.loads(index_path.read_text(encoding="utf-8"))
    assert isinstance(index_data, dict)


def test_store_gc_repairs_legacy_day0_awakening_v1_manifest(tmp_path: Path) -> None:
    from fractalpus.smartscripts.store_gc import run_store_gc

    store_dir = tmp_path / ".ops" / "smartscripts"
    skill_dir = store_dir / "ts-test"
    skill_dir.mkdir(parents=True, exist_ok=True)
    manifest_path = skill_dir / "v1.manifest.json"
    script_path = skill_dir / "v1_script.py"
    raw_legacy = {
        "cost_tier": "$0",
        "degraded": False,
        "description": "Run TypeScript/Node test suite ($0 local verification).",
        "enabled": True,
        "schema_version": "1.0",
        "seeded_at_utc": "2026-12-27T04:15:27.758863Z",
        "seeded_by": "day0_awakening",
        "skill_id": "ts-test",
        "stack": "typescript",
        "status": "enabled",
        "steps": [{"command": "npm test --if-present", "kind": "shell"}],
        "tags": ["typescript", "test", "day0"],
        "version": 1,
        "workflow_name": "ts-test",
    }
    original_text = json.dumps(raw_legacy, indent=2) + "\n"
    manifest_path.write_text(original_text, encoding="utf-8")

    # Dry-run reports repair candidate without mutating disk
    dry = run_store_gc(store_dir, ttl_days=14, dry_run=True)
    assert dry["ok"] is True
    assert dry["errors"] == []
    assert any(item["skill_id"] == "ts-test" for item in dry["hashes_repaired"])
    assert not script_path.exists()
    assert manifest_path.read_text(encoding="utf-8") == original_text

    # Real run generates v1_script.py, normalizes step fields, seals hashes, stays honest on provenance
    real = run_store_gc(store_dir, ttl_days=14, dry_run=False)
    assert real["ok"] is True
    assert real["errors"] == []
    assert script_path.is_file()

    repaired = SmartScriptManifest.load(manifest_path)
    ok, msg = repaired.verify_integrity(script_path)
    assert ok is True, msg
    assert repaired.provenance == "seeded_unverified"
    assert repaired.verified_run_count == 0
    assert repaired.steps[0].step_index == 0
    assert repaired.steps[0].params.get("argv") == ["npm", "test", "--if-present"]
