"""Behavioral subprocess tests for Rev61-W3 / Rev62 SessionStart & Stop organ wiring (#2605)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

REPO_ROOT = Path(__file__).resolve().parents[1]
STOP_HOOK = REPO_ROOT / "hooks" / "session_end_octopus_hook.py"
START_HOOK = REPO_ROOT / "hooks" / "session_start.py"
CM_HOOK = REPO_ROOT / "hooks" / "session_start_consent_and_memory.py"


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [json.loads(ln) for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]


def _subproc_env(home: Path, *, empty_pypath: bool = False) -> dict[str, str]:
    env = dict(os.environ)
    env.update(
        HOME=str(home),
        USERPROFILE=str(home),
        FRACTALPUS_NO_AUTO_PLUGIN_SYNC="1",
        FRACTALPUS_USER_CONFIG=str(home / "no_user_config.json"),
        PYTHONPATH="" if empty_pypath else str(REPO_ROOT),
    )
    env.pop("FRACTALPUS_OPS_DIR", None)
    env.pop("FRACTALPUS_DISABLE_EPISTEMIC_HINT", None)
    return env


def _seed_w3_repo(root: Path) -> Path:
    ops = root / ".ops"
    (ops / "research").mkdir(parents=True, exist_ok=True)
    (ops / "shifts").mkdir(parents=True, exist_ok=True)
    (root / ".git").mkdir(exist_ok=True)
    (ops / "MISSION.json").write_text(json.dumps({
        "status": "active", "scope_repo": str(root.resolve()), "superseded_by": None,
        "revision": 62, "authorized_by": "test", "updated_utc": "2026-12-27T00:00:00Z",
    }), encoding="utf-8")
    (ops / "CURRENT.md").write_text(
        "# Active Mission\nWire alpha pipeline cone memory, graveyard scars, and pareto radar.\n",
        encoding="utf-8",
    )
    (ops / "shifts" / "cid-w3.json").write_text(
        json.dumps({"conversation_id": "cid-w3", "owned_globs": ["alpha/**"]}), encoding="utf-8",
    )
    (ops / "research" / "prior_art_pyramid.jsonl").write_text(json.dumps({
        "record_id": "ppr-alpha-1", "kind": "claim",
        "summary": "ALPHA_CONE_CLAIM deterministic batched ledger append for alpha pipeline",
        "t_valid": "2026-01-01T00:00:00Z", "t_invalid": None, "superseded_by": None,
        "globs": ["alpha/**"], "entities": ["alpha/pipeline.py"],
    }) + "\n", encoding="utf-8")
    (ops / "graveyard.jsonl").write_text(
        json.dumps({
            "id": "scar-w3-active", "status": "active", "trust_tier": "receipt_verified",
            "falsifying_receipt": "pytest exit 1 on dead sys.modules.get",
            "summary": "ALPHA_SCAR_LIVE never gate organs on sys.modules.get in hooks",
            "owned_globs": ["alpha/**"],
        }) + "\n" + json.dumps({
            "id": "scar-w3-beta", "status": "active", "trust_tier": "receipt_verified",
            "falsifying_receipt": "beta-only failure",
            "summary": "BETA_SCAR_FOREIGN must not leak into alpha cone",
            "owned_globs": ["beta/**"],
        }) + "\n" + json.dumps({
            "id": "scar-w3-retired", "status": "retired",
            "summary": "RETIRED_SCAR_MUST_NOT_APPEAR", "owned_globs": ["alpha/**"],
        }) + "\n",
        encoding="utf-8",
    )
    (ops / "arrival_tablets_cache.json").write_text(json.dumps({
        "checked": 2,
        "diffs": [
            {"tablet_id": "T-OK", "verdict": "CONFIRMED", "falsifies_assumption": "ok"},
            {"tablet_id": "T-W3-LIVE", "verdict": "FALSIFIED", "falsifies_assumption": "Stop hook must import octopus_brain in fresh subprocess"},
        ],
    }), encoding="utf-8")
    (ops / "routing_ledger.jsonl").write_text(
        json.dumps({"gear": "G1", "success": True, "latency_ms": 12.0, "cost_usd": 0.0, "timestamp_utc": "2026-12-27T00:00:00Z"}) + "\n",
        encoding="utf-8",
    )
    return ops


def test_stop_hook_codex_no_site_and_null_work_and_isolated(tmp_path: Path) -> None:
    repo = tmp_path / "stop_repo"
    ops = repo / ".ops"
    ops.mkdir(parents=True)
    home = tmp_path / "home"
    home.mkdir()

    # 1. Codex-style `python -B -S` with EMPTY PYTHONPATH from external cwd -> loads octopus_brain & verifies Tier-A.
    payload = {"cwd": str(repo), "conversationId": "conv-stop-w3", "hook_event_name": "Stop", "commands": ["pytest -q", "pytest -q"]}
    proc = subprocess.run(
        [sys.executable, "-B", "-S", str(STOP_HOOK)],
        input=json.dumps(payload).encode("utf-8"),
        cwd=str(repo),
        env=_subproc_env(home, empty_pypath=True),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr.decode("utf-8", "replace")
    resp = json.loads(proc.stdout.decode("utf-8"))
    assert resp["decision"] == "allow"
    assert resp["octopus_brain_invoked"] is True and resp["octopus_brain_classified"] >= 1
    assert resp["octopus_brain_effective"] >= 1 and float(resp["elapsed_ms"]) < 120.0

    rows = _read_jsonl(ops / "capability_ledger.jsonl")
    brain_rows = [r for r in rows if r.get("capability_id") == "octopus_brain"]
    hook_rows = [r for r in rows if r.get("capability_id") == "session_end_octopus_hook"]
    assert {r["state"] for r in brain_rows} == {"invoked", "effective"}
    assert {r["state"] for r in hook_rows} == {"invoked", "effective"}
    # Safe Tier-A `pytest -q` must be reported as tier_a_verified=1, tier_b_blocked=0 (not blocked!).
    assert brain_rows[0]["detail"]["tier_a_verified"] == 1
    assert brain_rows[0]["detail"]["tier_b_blocked"] == 0
    for row in brain_rows + hook_rows:
        assert row.get("provenance") == "live_execution" and isinstance(row.get("provenance"), str)

    # 2. Null-Work Stop -> invoked ONLY, ZERO effective rows.
    noop_repo = tmp_path / "noop_repo"
    (noop_repo / ".ops").mkdir(parents=True)
    proc_noop = subprocess.run(
        [sys.executable, "-B", "-S", str(STOP_HOOK)],
        input=json.dumps({"cwd": str(noop_repo), "hook_event_name": "Stop"}).encode("utf-8"),
        cwd=str(noop_repo),
        env=_subproc_env(home, empty_pypath=True),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert proc_noop.returncode == 0
    noop_resp = json.loads(proc_noop.stdout.decode("utf-8"))
    assert noop_resp["octopus_brain_invoked"] is True and noop_resp["octopus_brain_effective"] == 0
    noop_rows = _read_jsonl(noop_repo / ".ops" / "capability_ledger.jsonl")
    assert any(r.get("capability_id") == "octopus_brain" and r.get("state") == "invoked" for r in noop_rows)
    assert not any(r.get("state") == "effective" for r in noop_rows)

    # 3. Isolated mode (`python -I -S -B`) stays pure stdlib fail-open.
    proc_iso = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(STOP_HOOK)],
        input=json.dumps(payload).encode("utf-8"),
        cwd=str(repo),
        env=_subproc_env(home, empty_pypath=True),
        capture_output=True,
        timeout=10,
        check=False,
    )
    assert proc_iso.returncode == 0
    iso_resp = json.loads(proc_iso.stdout.decode("utf-8"))
    assert iso_resp["decision"] == "allow" and iso_resp["octopus_brain_invoked"] is False


def test_session_start_wiring_honest_receipts_codex_dedup_and_scope_isolation(tmp_path: Path) -> None:
    repo = tmp_path / "start_repo"
    ops = _seed_w3_repo(repo)
    home = tmp_path / "home"
    home.mkdir()

    # Boot 1 (Antigravity / generic) -> injects all W3 organs & respects cone scope (NO beta leak!).
    proc_1 = subprocess.run(
        [sys.executable, str(START_HOOK)],
        input=json.dumps({"cwd": str(repo), "workspacePaths": [str(repo)], "conversationId": "cid-w3"}).encode("utf-8"),
        cwd=str(repo),
        env=_subproc_env(home),
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert proc_1.returncode == 0, proc_1.stderr.decode("utf-8", "replace")
    msg_1 = json.loads(proc_1.stdout.decode("utf-8"))["injectSteps"][0]["systemMessage"]["systemMessage"]
    for expected in ("[Cone Memory & Pheromones]", "ALPHA_CONE_CLAIM", "ALPHA_SCAR_LIVE", "[EPISTEMIC-TABLET] T-W3-LIVE (FALSIFIED)", "[PARETO-RADAR]", "[FEDERATION_CONSENT_ONBOARDING]"):
        assert expected in msg_1
    assert "RETIRED_SCAR_MUST_NOT_APPEAR" not in msg_1
    cone_section = msg_1.split("[Cone Memory & Pheromones]", 1)[1]
    assert "BETA_SCAR_FOREIGN" not in cone_section

    rows_1 = _read_jsonl(ops / "capability_ledger.jsonl")
    w3_ids = {
        "session_start", "session_start_consent_and_memory", "memory_cone_injector",
        "graveyard_cells", "federation_consent", "epistemic", "portal_composer", "pareto_radar", "hipporag_scars",
    }
    w3_rows_1 = [r for r in rows_1 if r.get("capability_id") in w3_ids]
    found_inv = {r["capability_id"] for r in w3_rows_1 if r.get("state") == "invoked"}
    found_eff = {r["capability_id"] for r in w3_rows_1 if r.get("state") == "effective"}
    assert w3_ids <= found_inv, f"Missing invoked organs: {w3_ids - found_inv}"
    for must_eff in ("session_start", "session_start_consent_and_memory", "memory_cone_injector", "federation_consent", "epistemic", "pareto_radar"):
        assert must_eff in found_eff
    # Honest attribution: cone_memory already emitted ALPHA_SCAR_LIVE, so suppressed graveyard_cells is invoked ONLY (NOT effective!).
    assert "graveyard_cells" not in found_eff
    for row in w3_rows_1:
        assert row.get("provenance") == "live_execution" and isinstance(row.get("provenance"), str)

    # Boot 2 (still unasked) -> respects consent_state="unasked" WITHOUT nagging; Codex does NOT double-dispatch!
    prior_len = len(rows_1)
    proc_codex = subprocess.run(
        [sys.executable, str(START_HOOK)],
        input=json.dumps({"cwd": str(repo), "codex": True, "conversation_id": "cid-w3", "hook_event_name": "SessionStart"}).encode("utf-8"),
        cwd=str(repo),
        env=_subproc_env(home),
        capture_output=True,
        timeout=15,
        check=False,
    )
    assert proc_codex.returncode == 0
    codex_rows = _read_jsonl(ops / "capability_ledger.jsonl")[prior_len:]
    assert not any(r.get("capability_id") == "session_start_consent_and_memory" for r in codex_rows)

    # Standalone hook with max_memory_chars=0 emits 0 chars and never leaks beta/** into alpha/** miss.
    from hooks import session_start_consent_and_memory as sscm

    zero_res = sscm.run_session_start_hook(repo, owned_globs=["gamma/**"], max_memory_chars=0, mark_prompted=False, record_ledger=False)
    assert zero_res["graveyard_cells"]["effective"] is False and zero_res["graveyard_cells"]["chars"] == 0
    miss_res = sscm.run_session_start_hook(repo, owned_globs=["gamma/**"], max_memory_chars=400, mark_prompted=False, record_ledger=False)
    assert "BETA_SCAR_FOREIGN" not in miss_res["additionalContext"]
    assert "ALPHA_SCAR_LIVE" not in miss_res["additionalContext"]
    assert miss_res["federation_onboarding"]["should_prompt"] is False
    assert miss_res["federation_onboarding"]["consent_state"] == "unasked"


def test_hook_isolation_canary_passes_strict_5_of_5_and_lock_fail_closed(tmp_path: Path) -> None:
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(REPO_ROOT / "fractalpus" / "hook_isolation_canary.py"), "--strict", "--json"],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    report = json.loads(proc.stdout)
    assert report["ok"] is True and report["violations"] == [] and len(report["probes"]) == 5
    assert all(p["ok"] for p in report["probes"])

    # Contended capability_ledger lock fails closed (returns False, zero unlocked writes).
    from hooks import session_end_octopus_hook as stop_mod, session_start as ss

    ops = tmp_path / ".ops"
    ops.mkdir()
    with stop_mod._fallback_file_lock(ops / ".capability_ledger.jsonl.lock"):
        t0 = time.perf_counter()
        ok = ss._append_session_ledger_batch(ops, [{"capability_id": "session_start", "state": "invoked"}])
        assert ok is False and (time.perf_counter() - t0) < 0.2
    assert not (ops / "capability_ledger.jsonl").exists()
