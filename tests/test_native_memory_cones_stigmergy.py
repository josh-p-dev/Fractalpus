"""Behavioral tests for native memory PPR cones, capsule revocation, and stigmergic hooks."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import shutil
import statistics
import sys
from typing import Any

import pytest

from fractalpus.hook_isolation_canary import audit_hooks_pure_stdlib, run_hook_isolation_canary
from fractalpus.memory_cone_injector import TARGET_LATENCY_MS, inject_cone_memory
from fractalpus.native_cutover.circuit_breaker import CircuitState, NativeCircuitBreaker
from fractalpus.native_cutover.dispatcher import NativeHotPathDispatcher
from fractalpus.native_cutover.manifest import (
    SHA256SUMS_FILENAME,
    UNIFIED_BINARY_TARGET,
    BinaryVerificationResult,
)
from fractalpus.pheromones import PheromoneBlackboard, resolve_default_repo_id
from fractalpus.proof_carrying_capsules import (
    CapsuleLedger,
    CapsuleTrustPolicy,
)
from fractalpus.stigmergic_bus_bridge import LeakageError, StigmergicBusBridge
from hooks.post_tool_use_dispatcher import dispatch_post_tool_use
from hooks.pre_invocation_dispatcher import dispatch_pre_invocation

REPO_ROOT = Path(__file__).resolve().parents[1]


def _write_jsonl(path: Path, rows: list[dict[str, Any]]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r, sort_keys=True) + "\n" for r in rows), encoding="utf-8")


def _make_fake_native_memory_script(bin_dir: Path, payload: dict[str, Any], rc: int = 0) -> tuple[Path, str]:
    """Create a real executable Python wrapper mimicking ``fractalpus-native memory query``."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    payload_file = bin_dir / "payload.json"
    payload_file.write_text(json.dumps(payload), encoding="utf-8")
    script = bin_dir / "fake_native.py"
    script.write_text(
        f"import pathlib, sys\n"
        f"if len(sys.argv) >= 3 and sys.argv[1] == 'memory' and sys.argv[2] == 'query':\n"
        f"    sys.stdout.write(pathlib.Path({str(payload_file)!r}).read_text(encoding='utf-8'))\n"
        f"    raise SystemExit({rc})\n"
        f"raise SystemExit(2)\n",
        encoding="utf-8",
    )
    if sys.platform == "win32":
        exe = bin_dir / "fractalpus-native.cmd"
        exe.write_text(f'@echo off\r\n"{sys.executable}" -B "{script}" %*\r\n', encoding="utf-8")
    else:
        exe = bin_dir / "fractalpus-native"
        exe.write_text(f'#!/bin/sh\nexec "{sys.executable}" -B "{script}" "$@"\n', encoding="utf-8")
        exe.chmod(0o755)
    sha = hashlib.sha256(exe.read_bytes()).hexdigest().lower()
    (bin_dir / SHA256SUMS_FILENAME).write_text(f"{sha}  {exe.name}\n", encoding="utf-8")
    return exe, sha


class _StubDispatcher:
    """Minimal NativeHotPathDispatcher wrapper for exercising binary/verdict/breaker gates."""

    def __init__(
        self,
        repo_root: Path,
        exe: Path | None,
        sha: str,
        *,
        verified: bool = True,
        tampered: bool = False,
        verdict_ok: bool = True,
        verdict_reason: str = "ok",
    ) -> None:
        self.repo_root = repo_root
        self.breaker = NativeCircuitBreaker(repo_root / ".ops" / "native_circuit_breaker.json")
        self._exe = exe
        self._sha = sha
        self._verified = verified
        self._tampered = tampered
        self._verdict_ok = verdict_ok
        self._verdict_reason = verdict_reason

    def resolve_verified_unified_binary(self) -> tuple[Path | None, BinaryVerificationResult, str]:
        return (
            self._exe,
            BinaryVerificationResult(
                verified=self._verified,
                tampered=self._tampered,
                target=UNIFIED_BINARY_TARGET,
                platform=None,
                asset_name=self._exe.name if self._exe else "fractalpus-native",
                binary_path=str(self._exe) if self._exe else None,
                expected_sha256=self._sha or None,
                actual_sha256=self._sha or None,
                reason="ok" if self._verified else ("sha256_mismatch" if self._tampered else "missing"),
            ),
            "test",
        )

    def _validate_verdict_report(self, **_kw: Any) -> tuple[bool, str, bool, bool]:
        return self._verdict_ok, self._verdict_reason, False, self._verdict_ok

    def _build_argv_for_domain(self, exe: Path, domain: str, sub_argv: list[str]) -> list[str]:
        return [str(exe), domain, *sub_argv]


def _seed_pyramid(ops_dir: Path) -> None:
    _write_jsonl(
        ops_dir / "research" / "prior_art_pyramid.jsonl",
        [
            {
                "record_id": "rec-keep",
                "kind": "claim",
                "summary": "ACTIVE_CONE_CLAIM alpha router invariant",
                "t_valid": "2026-01-01T00:00:00Z",
                "globs": ["alpha/**"],
                "entities": ["alpha/router.py"],
                "capsule_id": "cap-keep",
                "signature": {"key_id": "key-good"},
            },
            {
                "record_id": "rec-revoked-cap",
                "kind": "claim",
                "summary": "REVOKED_CAP_CLAIM alpha router stale",
                "t_valid": "2026-01-01T00:00:00Z",
                "globs": ["alpha/**"],
                "entities": ["alpha/router.py"],
                "capsule_id": "cap-bad",
                "signature": {"key_id": "key-good"},
            },
            {
                "record_id": "rec-revoked-key",
                "kind": "claim",
                "summary": "REVOKED_KEY_CLAIM alpha router stale",
                "t_valid": "2026-01-01T00:00:00Z",
                "globs": ["alpha/**"],
                "entities": ["alpha/router.py"],
                "capsule_id": "cap-key-bad",
                "signature": {"key_id": "key-compromised"},
            },
        ],
    )


def test_native_memory_routing_and_revocation_filtering(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    _seed_pyramid(ops_dir)
    native_payload = {
        "ok": True,
        "results": [
            {"record_id": "rec-revoked-cap", "score": 0.9, "hop_distance": 1},
            {"record_id": "rec-revoked-key", "score": 0.85, "hop_distance": 1},
            {"record_id": "rec-unknown-ghost", "score": 0.8, "hop_distance": 1},
            {"record_id": "rec-keep", "score": 0.7, "hop_distance": 1},
        ],
    }
    exe, sha = _make_fake_native_memory_script(tmp_path / "bin", native_payload)
    stub = _StubDispatcher(repo, exe, sha)
    policy = CapsuleTrustPolicy(
        revoked_capsule_ids=("cap-bad",),
        revoked_key_ids=("key-compromised",),
    )

    res = inject_cone_memory(
        repo,
        owned_globs=["alpha/**"],
        ops_dir=ops_dir,
        record_ledger=True,
        trust_policy=policy,
        native_dispatcher=stub,
    )
    assert res.native_used is True
    assert res.engine == "native"
    assert res.binary_sha256 == sha
    assert res.revoked_dropped == 2
    assert [h["record_id"] for h in res.ppr_hits] == ["rec-keep"]
    assert "ACTIVE_CONE_CLAIM" in res.block
    assert "REVOKED_CAP_CLAIM" not in res.block
    assert "REVOKED_KEY_CLAIM" not in res.block
    assert "rec-unknown-ghost" not in res.block
    ledger_lines = (ops_dir / "capability_ledger.jsonl").read_text(encoding="utf-8").splitlines()
    assert any('"native_blood.memory"' in line and '"used_native": true' in line for line in ledger_lines)


def test_circuit_breaker_fallback_on_absent_unpromoted_tampered_and_error(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    _seed_pyramid(ops_dir)

    absent = inject_cone_memory(
        repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False,
        native_dispatcher=_StubDispatcher(repo, None, "", verified=False),
    )
    assert absent.native_used is False
    assert absent.engine == "python_fallback"
    assert absent.fallback_reason and "binary_unavailable" in absent.fallback_reason
    assert absent.effective is True

    exe, sha = _make_fake_native_memory_script(tmp_path / "bin", {"ok": True, "results": []})
    unpromoted = inject_cone_memory(
        repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False,
        native_dispatcher=_StubDispatcher(repo, exe, sha, verdict_ok=False, verdict_reason="oracle_verdict_not_promoted"),
    )
    assert unpromoted.native_used is False
    assert unpromoted.fallback_reason == "oracle_verdict_not_promoted"

    bad_exe, bad_sha = _make_fake_native_memory_script(tmp_path / "bad_bin", {"ok": False}, rc=1)
    err_stub = _StubDispatcher(repo, bad_exe, bad_sha)
    err_res = inject_cone_memory(
        repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False,
        native_dispatcher=err_stub,
    )
    assert err_res.native_used is False
    assert err_res.fallback_reason == "native_nonzero_exit:1"

    tampered_stub = _StubDispatcher(repo, exe, "deadbeef", verified=False, tampered=True)
    tampered = inject_cone_memory(
        repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False,
        native_dispatcher=tampered_stub,
    )
    assert tampered.native_used is False
    assert tampered.fallback_reason and tampered.fallback_reason.startswith("tampered:")
    assert tampered_stub.breaker.get_state("memory").state == CircuitState.OPEN

    # Non-dict / overflow hop_distance fails closed to Python + records breaker failure.
    bad_payload = {"ok": True, "results": [{"record_id": "rec-keep", "score": 1.0, "hop_distance": 1e400}]}
    bad_json_exe, bad_json_sha = _make_fake_native_memory_script(tmp_path / "overflow_bin", bad_payload)
    overflow_stub = _StubDispatcher(repo, bad_json_exe, bad_json_sha)
    overflow_stub.breaker = NativeCircuitBreaker(tmp_path / "overflow_breaker.json")
    overflow_res = inject_cone_memory(
        repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False,
        native_dispatcher=overflow_stub,
    )
    assert overflow_res.native_used is False
    assert overflow_res.fallback_reason == "native_malformed_result"
    assert overflow_stub.breaker.get_state("memory").failure_count >= 1

    # Missing promotion receipt fails closed when require_verdict=True on real dispatcher.
    real_disp = NativeHotPathDispatcher(
        repo, install_root=tmp_path / "bin", breaker_path=tmp_path / "real_breaker.json", search_path=False
    )
    unpromoted_real = inject_cone_memory(
        repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False,
        native_dispatcher=real_disp,
    )
    assert unpromoted_real.native_used is False

    # Half-open breaker probe records failure when resolver raises.
    ho_breaker = NativeCircuitBreaker(tmp_path / "ho_breaker.json", cooldown_seconds=0.0)
    ho_breaker.trip_open("memory", "seed_open")
    ho_stub = _StubDispatcher(repo, exe, sha)
    ho_stub.breaker = ho_breaker
    ho_stub.resolve_verified_unified_binary = lambda: (_ for _ in ()).throw(RuntimeError("boom"))  # type: ignore[method-assign]
    ho_res = inject_cone_memory(
        repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False,
        native_dispatcher=ho_stub,
    )
    assert ho_res.native_used is False
    assert ho_res.fallback_reason == "resolver_error:RuntimeError"
    assert ho_breaker.get_state("memory").probe_in_flight is False

    # Relative repo path resolves pyramid cleanly (no double subrepo/subrepo).
    import os
    rel_exe, rel_sha = _make_fake_native_memory_script(
        tmp_path / "rel_bin",
        {"ok": True, "results": [{"record_id": "rec-keep", "score": 0.9, "hop_distance": 1}]},
    )
    old_cwd = Path.cwd()
    try:
        os.chdir(tmp_path)
        captured_argv: list[str] = []
        rel_stub = _StubDispatcher(repo, rel_exe, rel_sha)
        rel_stub.breaker = NativeCircuitBreaker(tmp_path / "rel_breaker.json")
        orig_build = rel_stub._build_argv_for_domain
        rel_stub._build_argv_for_domain = lambda e, d, sa: (captured_argv.extend(sa) or orig_build(e, d, sa))  # type: ignore[method-assign]
        rel_res = inject_cone_memory(
            "repo", owned_globs=["alpha/**"], ops_dir=None, record_ledger=False,
            native_dispatcher=rel_stub,
        )
        assert rel_res.effective is True
        pyr_idx = captured_argv.index("--pyramid") + 1
        assert Path(captured_argv[pyr_idx]) == (repo / ".ops" / "research" / "prior_art_pyramid.jsonl").resolve()
    finally:
        os.chdir(old_cwd)


def test_capsule_ledger_disk_and_corrupt_revocation_enforcement(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    _seed_pyramid(ops_dir)
    _write_jsonl(
        ops_dir / "research" / "prior_art_pyramid.jsonl",
        [
            {
                "record_id": "plain-1",
                "kind": "claim",
                "summary": "PLAIN_CLAIM alpha router survives corrupt ledger",
                "t_valid": "2026-01-01T00:00:00Z",
                "globs": ["alpha/**"],
            },
            {
                "record_id": "cap-rec",
                "kind": "claim",
                "summary": "CAPSULE_CLAIM alpha router",
                "t_valid": "2026-01-01T00:00:00Z",
                "globs": ["alpha/**"],
                "capsule_id": "cap-live-1",
            },
        ],
    )
    ledger = CapsuleLedger()
    ledger.revoke("cap-live-1")
    res_obj = inject_cone_memory(
        repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False,
        use_native=False, capsule_ledger=ledger,
    )
    assert res_obj.revoked_dropped >= 1
    assert [h["record_id"] for h in res_obj.ppr_hits] == ["plain-1"]

    ledger_path = ops_dir / "capsule_ledger.json"
    ledger_path.write_text(json.dumps({"capsules": {}, "receipts": {}, "revoked": ["cap-live-1"]}), encoding="utf-8")
    res_disk = inject_cone_memory(
        repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False, use_native=False,
    )
    assert [h["record_id"] for h in res_disk.ppr_hits] == ["plain-1"]

    # Corrupt revocation store (truncated JSON, empty JSON, invalid field type) fails closed for capsules.
    for bad_text in ("{not valid json", "   ", json.dumps({"revoked": "cap-live-1"})):
        ledger_path.write_text(bad_text, encoding="utf-8")
        res_corrupt = inject_cone_memory(
            repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False, use_native=False,
        )
        assert [h["record_id"] for h in res_corrupt.ppr_hits] == ["plain-1"]
        assert res_corrupt.revoked_dropped >= 1

    # Signer key revocation resolves capsule_id -> key_id from capsule ledger.
    ledger_path.write_text(
        json.dumps(
            {
                "capsules": {"cap-live-1": {"capsule_id": "cap-live-1", "signature": {"key_id": "key-bad"}}},
                "receipts": {},
                "revoked": [],
                "revoked_key_ids": ["key-bad"],
            }
        ),
        encoding="utf-8",
    )
    res_signer = inject_cone_memory(
        repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False, use_native=False,
    )
    assert [h["record_id"] for h in res_signer.ppr_hits] == ["plain-1"]
    assert res_signer.revoked_dropped >= 1

    # Revocation tombstone following an active record with same record_id wins.
    _write_jsonl(
        ops_dir / "research" / "prior_art_pyramid.jsonl",
        [
            {"record_id": "tomb-1", "kind": "claim", "summary": "STALE_TOMB alpha router", "t_valid": "2026-01-01T00:00:00Z", "globs": ["alpha/**"]},
            {"record_id": "tomb-1", "kind": "claim", "status": "revoked", "summary": "REVOKED", "t_valid": "2026-01-02T00:00:00Z", "globs": ["alpha/**"]},
            {"record_id": "live-1", "kind": "claim", "summary": "LIVE_KEEP alpha router", "t_valid": "2026-01-01T00:00:00Z", "globs": ["alpha/**"]},
        ],
    )
    ledger_path.unlink()
    res_tomb = inject_cone_memory(
        repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False, use_native=False,
    )
    assert [h["record_id"] for h in res_tomb.ppr_hits] == ["live-1"]


def test_warm_cone_latency_budget_and_live_binary_smoke(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    _seed_pyramid(ops_dir)
    _ = inject_cone_memory(repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False, use_native=False)
    samples = [
        inject_cone_memory(repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False, use_native=False).elapsed_ms
        for _ in range(15)
    ]
    assert statistics.median(samples) < TARGET_LATENCY_MS

    if shutil.which("fractalpus-native"):
        disp = NativeHotPathDispatcher(repo, timeout_s=2.0)
        exe, vr, _ = disp.resolve_verified_unified_binary()
        if exe is not None and vr.verified:
            live = inject_cone_memory(repo, owned_globs=["alpha/**"], ops_dir=ops_dir, record_ledger=False, native_timeout_s=2.0)
            assert live.effective is True


def test_pheromone_reinforce_decay_summarize_and_bridge_privacy(tmp_path: Path) -> None:
    assert resolve_default_repo_id(tmp_path / "my repo!") == "my_repo"
    bb = PheromoneBlackboard(tmp_path / "ph", "demo", decay_rate=0.2)
    bb.deposit("stale", 1.0, "attract", ttl_s=5.0, now=100.0)
    bb.reinforce("file:a.py", 0.6, kind="attract", now=100.0)
    bb.reinforce("file:b.py", 0.8, kind="repel", now=100.0)
    pruned = bb.decay_and_prune(now=110.0)
    assert pruned >= 1
    top = bb.summarize_signals(now=110.0, limit=5)
    assert "stale" not in top
    assert top["file:b.py"].repel > top["file:a.py"].attract

    bridge = StigmergicBusBridge(tmp_path / ".ops", repo_id="demo", use_jev=False)
    fb = bridge.record_post_tool_feedback("file:b.py", succeeded=False, strength=1.0, now=110.0)
    assert fb["ok"] is True and fb["kind"] == "repel"
    ctx = bridge.sense_pre_invocation_context(max_chars=200, now=110.0)
    assert "[STIGMERGY]" in ctx["block"]
    assert "repel:file:b.py" in ctx["block"]
    assert len(ctx["block"]) <= 200
    with pytest.raises(LeakageError):
        bridge.record_post_tool_feedback("sk" + "-secret-1234567890abcdef", succeeded=False)


def test_hook_dispatchers_stigmergic_feedback_and_canary(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_STIGMERGY_HOOKS", raising=False)
    clean_repo = tmp_path / "clean"
    clean_repo.mkdir()
    clean_res = dispatch_pre_invocation({"cwd": str(clean_repo), "prompt": "hi"})
    assert "[STIGMERGY]" not in json.dumps(clean_res)
    assert not (clean_repo / ".ops").exists()

    repo = tmp_path / "active"
    (repo / ".ops").mkdir(parents=True)
    # Fail 3 times on shell command so exponentially decayed repel crosses >= 1.0.
    fail_payload = {
        "cwd": str(repo),
        "conversation_id": "cid-stig-1",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "pytest tests/unit"},
        "tool_response": {"exit_code": 1},
    }
    res1 = dispatch_post_tool_use(fail_payload)
    assert res1["stigmergyFeedback"]["kind"] == "repel"
    res2 = dispatch_post_tool_use(fail_payload)
    assert res2["stigmergyFeedback"]["repel"] >= 0.9
    res3 = dispatch_post_tool_use(fail_payload)
    assert res3["stigmergyFeedback"]["repel"] >= 1.0
    assert "[STIGMERGY]" in res3.get("additionalContext", "")

    # Env-var assignment prefix never leaks into pheromone keys or advisories.
    secret_cmd_res = dispatch_post_tool_use({
        "cwd": str(repo),
        "conversation_id": "cid-stig-1",
        "tool_name": "run_command",
        "tool_input": {"CommandLine": "PASSWORD=testmarker42 pytest tests/unit"},
        "toolResult": {"exitCode": 1},
    })
    assert "testmarker42" not in json.dumps(secret_cmd_res)
    assert secret_cmd_res["stigmergyFeedback"]["key"] == "cmd:pytest"
    assert secret_cmd_res["stigmergyFeedback"]["kind"] == "repel"

    # Relative file edit resolves against workspace and matches glob filter in pre_invocation.
    dispatch_post_tool_use({
        "cwd": str(repo),
        "conversation_id": "cid-stig-1",
        "tool_name": "edit_file",
        "tool_input": {"Path": "src/a.py"},
        "toolResult": {"exitCode": 1},
    })
    pre_res = dispatch_pre_invocation({"cwd": str(repo), "conversation_id": "cid-stig-1", "owned_globs": ["src/**"]})
    assert "injectSteps" in pre_res and pre_res.get("terminationBehavior") == ""
    pre_text = json.dumps(pre_res)
    assert "[STIGMERGY]" in pre_text
    assert "file:src/a.py" in pre_text
    assert "testmarker42" not in pre_text

    monkeypatch.setenv("FRACTALPUS_DISABLE_STIGMERGY_HOOKS", "1")
    optout_res = dispatch_pre_invocation({"cwd": str(repo), "conversation_id": "cid-stig-1"})
    assert "[STIGMERGY]" not in json.dumps(optout_res)

    assert audit_hooks_pure_stdlib(REPO_ROOT / "hooks") == []
    canary = run_hook_isolation_canary(REPO_ROOT, isolated=True)
    assert canary["ok"] is True, canary
    assert {p["name"] for p in canary["probes"]} == {
        "benign_command", "benign_edit", "secret_command", "forbidden_write", "session_start",
    }
    assert all(p["ok"] is True for p in canary["probes"])
