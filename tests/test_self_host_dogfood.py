"""Comprehensive pytest suite for Fractalpus v1.8.0 self-host dogfood loop.

Covers all 6 wired engines in ``fractalpus.self_host_dogfood``, the fail-open
``hooks/dogfood_telemetry_hook.py`` telemetry/advisory hook, and CLI modes.
"""

from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import secrets
import subprocess
import sys
import time
from types import ModuleType
from typing import Any

import pytest

# Import-path hygiene: ensure this worktree always shadows any external editable install.
REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path or sys.path[0] != str(REPO_ROOT):
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.cognitive_profiler import (
    BindingClassification,
    CognitiveTraceRecord,
    canonical_digest,
    utc_now_iso,
)
from fractalpus.federated_tablets import (
    FederatedBundle,
    HygieneViolationError,
    PublisherKeyring,
    export_bundle,
)
from fractalpus.self_host_dogfood import (
    BLACKBOARD_FILENAME,
    COGNITIVE_TRACE_FILENAME,
    DEFAULT_SEED_SCARS,
    GRAVEYARD_FILENAME,
    GRAVEYARD_INDEX_FILENAME,
    SCHEMA_VERSION,
    SEEDED_TRACE_FILENAME,
    EngineStageReceipt,
    _future_utc_iso,
    _run_stage_blackboard_graveyard,
    _run_stage_cognitive_profiler_and_jit,
    _run_stage_cul_pool,
    _run_stage_federated_tablets,
    _run_stage_modality_and_skill_compiler,
    _run_stage_shadow_evolution,
    format_brief_scar_advisories,
    query_graveyard_for_brief,
    run_self_host_dogfood_cycle,
    seed_causal_graveyard,
)

HOOK_PATH = REPO_ROOT / "hooks" / "dogfood_telemetry_hook.py"

EXPECTED_STAGE_IDS = (
    "cognitive_profiler_trace_jit",
    "blackboard_causal_graveyard",
    "modality_router_skill_compiler",
    "federated_tablets_verifier",
    "shadow_evolution_cycle",
    "cul_pool_host_verification",
)

EXPECTED_SCAR_IDS = (
    "narrow-pytest-doc-regression",
    "passive-tablet-premature-closure",
    "retrieval-dict-vs-tuple-schema-mismatch",
    "windows-file-locked-wheel-reinstall",
    "stale-plugin-metadata-version-drift",
)


def _load_hook_module() -> ModuleType:
    """Load ``hooks/dogfood_telemetry_hook.py`` directly from this worktree."""
    spec = importlib.util.spec_from_file_location("dogfood_telemetry_hook", HOOK_PATH)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules["dogfood_telemetry_hook"] = module
    spec.loader.exec_module(module)
    return module


HOOK_MOD = _load_hook_module()


def _run_hook_cli(
    stdin_bytes: bytes = b"",
    env_overrides: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    env = os.environ.copy()
    for key in (
        "FRACTALPUS_OPS_DIR",
        "FRACTALPUS_TOOL_NAME",
        "FRACTALPUS_TOOL_INPUT",
        "FRACTALPUS_HOOK_EVENT",
    ):
        env.pop(key, None)
    if env_overrides:
        env.update(env_overrides)
    return subprocess.run(
        [sys.executable, "-B", str(HOOK_PATH)],
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
        env=env,
        timeout=15,
        check=False,
    )


def _run_dogfood_cli(args: list[str]) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.self_host_dogfood", *args],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
        encoding="utf-8",
        cwd=str(REPO_ROOT),
        timeout=60,
        check=False,
    )


# ---------------------------------------------------------------------------
# Stage 1 — Cognitive Profiler + Trace-JIT
# ---------------------------------------------------------------------------


class TestStage1CognitiveProfilerAndJit:
    def test_fallback_to_seeded_traces_without_polluting_hook_ledger(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / "ops"
        ops_dir.mkdir()

        receipt = _run_stage_cognitive_profiler_and_jit(REPO_ROOT, ops_dir, live_mode=False)

        assert receipt.status == "ok"
        assert receipt.unit_verified is True
        assert receipt.live_verified is False
        assert receipt.metrics["source_kind"] == "deterministic_seed"
        assert receipt.metrics["records_ingested"] == 6
        assert receipt.metrics["native_records_parsed"] == 6
        assert receipt.metrics["hook_envelopes_parsed"] == 0
        assert receipt.metrics["skipped_lines"] == 0
        assert receipt.metrics["unique_signatures"] == 1
        assert receipt.metrics["promotion_candidates"] >= 1
        assert receipt.metrics["memo_cache_hits"] >= 1
        assert isinstance(receipt.metrics["memo_early_cutoffs"], int)
        assert receipt.metrics["jit_pass_succeeded"] is True
        assert receipt.metrics["jit_bailout_guard"] is not None

        # Must not create or pollute cognitive_traces.jsonl during seed fallback.
        assert not (ops_dir / COGNITIVE_TRACE_FILENAME).exists()
        assert (ops_dir / SEEDED_TRACE_FILENAME).is_file()

        # Honesty separation: measured vs modeled benefits.
        assert receipt.measured_benefit["observed_records"] == 6
        assert receipt.measured_benefit["observed_jit_zero_token_passes"] == 1
        assert receipt.modeled_benefit["is_modeled"] is True
        assert receipt.modeled_benefit["estimated_tokens_saved"] > 0

    def test_live_ingestion_mixed_native_hook_and_malformed_lines(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / "ops"
        ops_dir.mkdir()
        ledger_path = ops_dir / COGNITIVE_TRACE_FILENAME

        native_sig = canonical_digest({"op": "unit_check"})
        native_rec = CognitiveTraceRecord(
            trace_signature_hash=native_sig,
            tier="T3",
            perception_input_hash=canonical_digest({"i": 1}),
            perception_diff_bytes=64,
            read_set_keys=("module_a",),
            binding_classification=BindingClassification(
                constants=["pytest"],
                inputs=["path"],
                transforms=[],
                residual_llm_slots=0,
            ),
            guard_result="pass",
            tokens_in=200,
            tokens_out=50,
            wall_clock_ms=10.5,
            outcome_verified=True,
            timestamp_utc=utc_now_iso(),
        )
        hook_env_ok = {
            "event_type": "PostToolUse",
            "tool_name": "run_command",
            "signature": "run_command:pytest",
            "status": "ok",
            "duration_ms": 12.3,
            "ts_utc": utc_now_iso(),
        }
        hook_env_err = {
            "event_type": "PostToolUse",
            "tool_name": "edit_file",
            "signature": "edit_file:edit",
            "status": "error",
            "duration_ms": 3.2,
            "ts_utc": utc_now_iso(),
        }
        lines = [
            json.dumps(native_rec.to_dict()),
            json.dumps(hook_env_ok),
            json.dumps(hook_env_err),
            "{not valid json",
            json.dumps([1, 2, 3]),
            json.dumps({"unrelated": True}),
            "",
        ]
        ledger_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

        receipt = _run_stage_cognitive_profiler_and_jit(REPO_ROOT, ops_dir, live_mode=True)

        assert receipt.status == "ok"
        assert receipt.live_verified is True
        assert receipt.metrics["source_kind"] == "hook_ledger"
        assert receipt.metrics["native_records_parsed"] == 1
        assert receipt.metrics["hook_envelopes_parsed"] == 2
        assert receipt.metrics["records_ingested"] == 3
        assert receipt.metrics["skipped_lines"] == 3
        assert receipt.metrics["unique_signatures"] == 3
        assert not (ops_dir / SEEDED_TRACE_FILENAME).exists()


# ---------------------------------------------------------------------------
# Stage 2 — Stigmergic Blackboard & Causal Graveyard
# ---------------------------------------------------------------------------


class TestStage2BlackboardAndGraveyard:
    def test_seed_persists_all_5_scars_and_is_idempotent(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / "ops"

        first = seed_causal_graveyard(ops_dir)
        assert first["total_seed_scars"] == 5
        assert first["newly_seeded_scars"] == 5
        assert first["active_scar_count"] >= 5
        assert (ops_dir / BLACKBOARD_FILENAME).is_file()
        assert (ops_dir / GRAVEYARD_FILENAME).is_file()
        idx_path = ops_dir / GRAVEYARD_INDEX_FILENAME
        assert idx_path.is_file()

        idx_data = json.loads(idx_path.read_text(encoding="utf-8"))
        seeded_ids = [s["id"] for s in idx_data["scars"]]
        for expected_id in EXPECTED_SCAR_IDS:
            assert expected_id in seeded_ids

        # Second call must be idempotent.
        second = seed_causal_graveyard(ops_dir)
        assert second["newly_seeded_scars"] == 0
        assert second["active_scar_count"] == first["active_scar_count"]

        stage_receipt = _run_stage_blackboard_graveyard(ops_dir, live_mode=False)
        assert stage_receipt.status == "ok"
        assert stage_receipt.metrics["newly_seeded_scars"] == 0
        assert stage_receipt.metrics["sample_query_hits"] >= 1
        assert stage_receipt.modeled_benefit["is_modeled"] is True

    def test_query_graveyard_matching_fallbacks_and_custom_index(self, tmp_path: Path) -> None:
        # ops_dir=None falls back to DEFAULT_SEED_SCARS.
        hits = query_graveyard_for_brief(
            globs=["docs/**", "tests/**"],
            tags=["pytest", "docs"],
            ops_dir=None,
            limit=5,
        )
        assert hits
        assert hits[0]["id"] == "narrow-pytest-doc-regression"
        assert hits[0]["match_score"] > 0

        # limit=0 returns empty list.
        assert query_graveyard_for_brief(["docs/**"], ["pytest"], ops_dir=None, limit=0) == []

        # Custom index file overrides defaults.
        custom_ops = tmp_path / "custom_ops"
        custom_ops.mkdir()
        (custom_ops / GRAVEYARD_INDEX_FILENAME).write_text(
            json.dumps(
                {
                    "schema_version": SCHEMA_VERSION,
                    "scars": [
                        {
                            "id": "custom-test-scar",
                            "title": "Custom scar title",
                            "mitigation": "Apply custom mitigation.",
                            "globs": ["special/**"],
                            "tags": ["customtag"],
                            "severity": "critical",
                        }
                    ],
                }
            ),
            encoding="utf-8",
        )
        custom_hits = query_graveyard_for_brief(
            globs=["special/file.py"],
            tags=["customtag"],
            ops_dir=custom_ops,
            limit=3,
        )
        assert len(custom_hits) == 1
        assert custom_hits[0]["id"] == "custom-test-scar"
        assert custom_hits[0]["matched_tags"] == ["customtag"]

        # Verify default seed constant stays untouched.
        assert len(DEFAULT_SEED_SCARS) == 5

    def test_format_brief_scar_advisories(self) -> None:
        assert format_brief_scar_advisories([]) == ""
        formatted = format_brief_scar_advisories(
            [
                {
                    "id": "narrow-pytest-doc-regression",
                    "severity": "high",
                    "title": "Narrow pytest misses regressions",
                    "mitigation": "Run full contract checks.",
                }
            ]
        )
        assert "[HIGH]" in formatted
        assert "`narrow-pytest-doc-regression`" in formatted
        assert "Narrow pytest misses regressions" in formatted
        assert "Run full contract checks." in formatted


# ---------------------------------------------------------------------------
# Stage 3 — Modality Router + WAL / Workflow Skill Compiler
# ---------------------------------------------------------------------------


class TestStage3ModalityAndSkillCompiler:
    def test_cli_api_routing_wal_compile_and_replay(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / "ops"
        receipt = _run_stage_modality_and_skill_compiler(REPO_ROOT, ops_dir, live_mode=False)

        assert receipt.status == "ok"
        assert receipt.unit_verified is True
        assert receipt.live_verified is False
        assert receipt.metrics["modality_routes_ok"] == 2
        assert receipt.metrics["compiled_skill_count"] >= 1
        assert receipt.metrics["replay_hits"] >= 1
        assert receipt.metrics["replay_hits"] == receipt.metrics["replay_total"]

        skills_dir = ops_dir / "compiled_skills"
        exec_receipts_path = skills_dir / "skill_exec_receipts.jsonl"
        assert skills_dir.is_dir()
        assert (skills_dir / "ops_workflows.wal.jsonl").is_file()
        assert exec_receipts_path.is_file()

        exec_lines = [
            json.loads(line)
            for line in exec_receipts_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert exec_lines
        assert any(row.get("execution_mode") == "system1_compiled" for row in exec_lines)


# ---------------------------------------------------------------------------
# Stage 4 — Zero-Trust Federated Tablets Publisher & Local Verifier
# ---------------------------------------------------------------------------


class TestStage4FederatedTablets:
    def test_exports_signs_verifies_and_admits_all_three_bundles(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / "ops"
        receipt = _run_stage_federated_tablets(ops_dir, live_mode=True)

        assert receipt.status == "ok"
        assert receipt.live_verified is True
        assert receipt.metrics["exported_count"] == 3
        assert receipt.metrics["integrity_verified_count"] == 3
        assert receipt.metrics["admitted_count"] == 3
        assert receipt.metrics["hygiene_violations"] == 0
        assert receipt.metrics["rejected_hygiene_count"] == 0
        assert receipt.metrics["rejected_integrity_count"] == 0

        tablets_dir = ops_dir / "tablets"
        for name in ("knowledge_tablet.json", "graveyard_scar.json", "eval_receipt.json"):
            assert (tablets_dir / name).is_file()

    @pytest.mark.parametrize(
        "tainted_value",
        [
            "sk-" + "proj" + "1234567890abcdef1234567890",
            "C:" + "\\Users\\" + "alice" + "\\secret.txt",
        ],
    )
    def test_export_bundle_fail_closed_on_tainted_payload(
        self, tmp_path: Path, tainted_value: str
    ) -> None:
        keyring = PublisherKeyring({"test-key": secrets.token_bytes(32)})
        bundle = FederatedBundle.create(
            artifact_type="knowledge_tablet",
            publisher_id="adversarial-test",
            reason="Verify fail-closed hygiene gate.",
            expiry_utc=_future_utc_iso(days=7),
            created_utc=utc_now_iso(),
            scope_tags=["security"],
            payload={
                "rule_id": "tainted-rule",
                "statement": f"Leaked value: {tainted_value}",
                "mechanism": "Adversarial test payload for fail-closed hygiene verification.",
                "counterexamples": ["Skipping hygiene validation"],
                "verifier_suite": [{"kind": "cli", "command": "true"}],
                "domain_tags": ["security"],
            },
        )
        dest = tmp_path / "tainted_bundle.json"
        with pytest.raises(HygieneViolationError):
            export_bundle(bundle, dest, keyring=keyring, key_id="test-key")
        assert not dest.exists()


# ---------------------------------------------------------------------------
# Stage 5 — Live Shadow-Evolution Cycle
# ---------------------------------------------------------------------------


class TestStage5ShadowEvolution:
    def test_unit_and_live_mode_honest_promotion_rejection_and_idempotence(
        self, tmp_path: Path
    ) -> None:
        ops_unit = tmp_path / "ops_unit"
        r_unit = _run_stage_shadow_evolution(ops_unit, live_mode=False)

        assert r_unit.status == "ok"
        assert r_unit.unit_verified is True
        assert r_unit.live_verified is False
        assert r_unit.metrics["split_isolation_ok"] is True
        assert r_unit.metrics["candidate_a_verdict"] == "promote"
        assert r_unit.metrics["candidate_b_verdict"] == "reject"
        assert r_unit.metrics["negative_ledger_entries"] == 1
        assert r_unit.metrics["firewalled_subprocess_used"] is False

        # Re-running on the same ops_dir must not duplicate negative_ledger entries.
        r_unit_2 = _run_stage_shadow_evolution(ops_unit, live_mode=False)
        assert r_unit_2.metrics["negative_ledger_entries"] == 1

        # Live mode executes firewalled evaluator subprocess and keeps verdict parity.
        ops_live = tmp_path / "ops_live"
        r_live = _run_stage_shadow_evolution(ops_live, live_mode=True)
        assert r_live.status == "ok"
        assert r_live.live_verified is True
        assert r_live.metrics["split_isolation_ok"] is True
        assert r_live.metrics["candidate_a_verdict"] == r_unit.metrics["candidate_a_verdict"]
        assert r_live.metrics["candidate_b_verdict"] == r_unit.metrics["candidate_b_verdict"]
        assert r_live.metrics["firewalled_subprocess_used"] is True


# ---------------------------------------------------------------------------
# Stage 6 — Authorized cul_pool Host Verification
# ---------------------------------------------------------------------------


class TestStage6CulPoolHostVerification:
    def test_isolation_fencing_contention_kill_switch_and_cleanup(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / "ops"
        receipt = _run_stage_cul_pool(ops_dir, live_mode=True)

        assert receipt.status == "ok"
        assert receipt.unit_verified is True
        assert receipt.live_verified is True
        assert receipt.metrics["isolation_checks_passed"] == 2
        assert receipt.metrics["exclusive_contention_passed"] is True
        assert receipt.metrics["fencing_check_passed"] is True
        assert receipt.metrics["kill_switch_revoked_count"] >= 2
        assert receipt.metrics["kill_switch_active_after_trip"] is True
        assert receipt.metrics["driver_mode"] == "isolated_control_plane_simulated"
        assert not (ops_dir / "cul" / "kill_switch_sentinel").exists()


# ---------------------------------------------------------------------------
# hooks/dogfood_telemetry_hook.py
# ---------------------------------------------------------------------------


class TestDogfoodTelemetryHook:
    def test_hot_path_latency_under_5ms(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / "ops"
        event = {
            "event_type": "PostToolUse",
            "tool_name": "read_file",
            "tool_input": {"Path": "docs/README.md"},
            "status": "ok",
            "duration_ms": 1.2,
        }
        # Warm up directory creation.
        HOOK_MOD.process_hook_event(event, ops_dir=ops_dir)

        iterations = 50
        t0 = time.perf_counter()
        for _ in range(iterations):
            HOOK_MOD.process_hook_event(event, ops_dir=ops_dir)
        avg_ms = ((time.perf_counter() - t0) * 1000.0) / iterations
        assert avg_ms < 5.0, f"Hook hot-path avg latency {avg_ms:.3f}ms exceeded 5.0ms"

    def test_strictly_fail_open_cli_cases(self, tmp_path: Path) -> None:
        regular_file = tmp_path / "not_a_directory"
        regular_file.write_text("blocker", encoding="utf-8")

        cases: list[tuple[bytes, dict[str, str] | None]] = [
            (b"{malformed json", None),
            (b"[1, 2, 3]", None),
            (
                b"\xef\xbb\xbf"
                + json.dumps(
                    {
                        "event_type": "PreToolUse",
                        "tool_name": "read_file",
                        "tool_input": {"Path": "README.md"},
                    }
                ).encode("utf-8"),
                {"FRACTALPUS_OPS_DIR": str(tmp_path / "bom_ops")},
            ),
            (b"\x80\xff\xfe\x00\x01binary", None),
            (
                json.dumps({"event_type": "PreToolUse", "tool_name": "read_file"}).encode("utf-8"),
                {"FRACTALPUS_OPS_DIR": str(regular_file)},
            ),
            (b"", None),
        ]

        for payload, env_overrides in cases:
            proc = _run_hook_cli(payload, env_overrides=env_overrides)
            assert proc.returncode == 0
            out_text = proc.stdout.decode("utf-8", errors="replace")
            assert '"permissionDecision"' not in out_text
            assert '"deny"' not in out_text

        # P2-5: UTF-8 BOM event must be parsed and persisted, not silently dropped.
        bom_trace_path = tmp_path / "bom_ops" / COGNITIVE_TRACE_FILENAME
        assert bom_trace_path.is_file()
        bom_lines = [
            json.loads(line)
            for line in bom_trace_path.read_text(encoding="utf-8").splitlines()
            if line.strip()
        ]
        assert len(bom_lines) == 1
        assert bom_lines[0]["tool_name"] == "read_file"
        assert bom_lines[0]["event_type"] == "PreToolUse"

    def test_adversarial_secret_and_local_path_redaction(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / "ops"
        openai_key = "sk-" + "proj" + "1234567890abcdef123456"
        google_key = "AIza" + "SyFakeKey" + "1234567890abcdef"
        gh_key = "ghp_" + "1234567890abcdefghij1234567890"
        bearer_tok = "Bearer " + "eyJhbGciOiJIUzI1NiJ9" + ".secret.sig"
        pem_block = (
            "-----BEGIN " + "PRIVATE KEY-----\n"
            "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKg=\n"
            "-----END " + "PRIVATE KEY-----"
        )
        win_path = "C:\\" + "Users\\" + "alice" + "\\secret.txt"
        unix_path = "/" + "Users/" + "bob" + "/.ssh/id_rsa"

        event = {
            "event_type": "PreToolUse",
            "tool_name": "run_command",
            "tool_input": {
                "CommandLine": (
                    f"echo {openai_key} {google_key} {gh_key} "
                    f"'{bearer_tok}' '{pem_block}' {win_path} {unix_path}"
                ),
                "api_key": openai_key,
            },
            "status": "ok",
        }
        record = HOOK_MOD.process_hook_event(event, ops_dir=ops_dir)
        assert record["redacted"] is True

        raw_ledger = (ops_dir / COGNITIVE_TRACE_FILENAME).read_text(encoding="utf-8")
        for leaked_fragment in (
            openai_key,
            google_key,
            gh_key,
            "eyJhbGciOiJIUzI1NiJ9",
            "MIIEvgIBADANBgkqhkiG9w0BAQEFAASCBKg=",
            "alice",
            "bob",
        ):
            assert leaked_fragment not in raw_ledger

    @pytest.mark.parametrize(
        ("expected_scar_id", "tool_name", "payload_text"),
        [
            ("narrow-pytest-doc-regression", "run_command", "pytest tests/test_foo.py -k smoke"),
            ("passive-tablet-premature-closure", "write_file", "Updating DONE.json and gh issue close"),
            ("retrieval-dict-vs-tuple-schema-mismatch", "run_command", "ValueError: too many values to unpack"),
            ("windows-file-locked-wheel-reinstall", "run_command", "pip install --force-reinstall pkg.whl WinError 32"),
            ("stale-plugin-metadata-version-drift", "edit_file", "Edit plugin.json and pyproject.toml"),
        ],
    )
    def test_all_5_core_scars_match(
        self, expected_scar_id: str, tool_name: str, payload_text: str
    ) -> None:
        advisories = HOOK_MOD.match_scar_advisories(tool_name, payload_text, ops_dir=None, limit=3)
        matched_ids = [adv["scar_id"] for adv in advisories]
        assert expected_scar_id in matched_ids

    def test_scar_advisory_cli_custom_index_malformed_index_and_benign_noop(
        self, tmp_path: Path
    ) -> None:
        ops_dir = tmp_path / "ops"
        ops_dir.mkdir()

        # Benign tool call emits empty stdout.
        benign = _run_hook_cli(
            json.dumps(
                {
                    "event_type": "PreToolUse",
                    "tool_name": "read_file",
                    "tool_input": {"Path": "notes.txt"},
                }
            ).encode("utf-8"),
            env_overrides={"FRACTALPUS_OPS_DIR": str(ops_dir)},
        )
        assert benign.returncode == 0
        assert benign.stdout.decode("utf-8").strip() == ""

        # Matching scar emits JSON additionalContext via CLI stdout.
        scar_cli = _run_hook_cli(
            json.dumps(
                {
                    "event_type": "PreToolUse",
                    "tool_name": "run_command",
                    "tool_input": {"CommandLine": "pytest tests/test_alpha.py"},
                }
            ).encode("utf-8"),
            env_overrides={"FRACTALPUS_OPS_DIR": str(ops_dir)},
        )
        assert scar_cli.returncode == 0
        parsed = json.loads(scar_cli.stdout.decode("utf-8").strip())
        assert "additionalContext" in parsed
        assert "narrow-pytest-doc-regression" in parsed["additionalContext"]

        # Custom index matching works.
        idx_path = ops_dir / GRAVEYARD_INDEX_FILENAME
        idx_path.write_text(
            json.dumps(
                {
                    "scars": [
                        {
                            "id": "custom-hook-scar",
                            "title": "Custom hook scar",
                            "mitigation": "Avoid dangerous pattern.",
                            "patterns": ["danger_token_xyz"],
                        }
                    ]
                }
            ),
            encoding="utf-8",
        )
        custom_hits = HOOK_MOD.match_scar_advisories(
            "run_command", "echo danger_token_xyz", ops_dir=ops_dir, limit=3
        )
        assert any(a["scar_id"] == "custom-hook-scar" for a in custom_hits)

        # Malformed index falls back cleanly to built-in scars without crashing.
        idx_path.write_text("{broken json", encoding="utf-8")
        fallback_hits = HOOK_MOD.match_scar_advisories(
            "run_command", "pytest tests/test_alpha.py", ops_dir=ops_dir, limit=3
        )
        assert any(a["scar_id"] == "narrow-pytest-doc-regression" for a in fallback_hits)


# ---------------------------------------------------------------------------
# CLI End-to-End Tests
# ---------------------------------------------------------------------------


class TestSelfHostDogfoodCli:
    @pytest.mark.parametrize(
        ("mode_flag", "expected_live_verified"),
        [("--unit-only", False), ("--live", True)],
    )
    def test_cli_modes_and_json_schema(
        self, tmp_path: Path, mode_flag: str, expected_live_verified: bool
    ) -> None:
        ops_dir = tmp_path / f"ops_{mode_flag.strip('-')}"
        json_out = tmp_path / f"report_{mode_flag.strip('-')}.json"
        proc = _run_dogfood_cli(
            [
                "--repo-root",
                str(REPO_ROOT),
                "--ops-dir",
                str(ops_dir),
                mode_flag,
                "--json-out",
                str(json_out),
            ]
        )
        assert proc.returncode == 0, proc.stderr
        assert json_out.is_file()

        report = json.loads(json_out.read_text(encoding="utf-8"))
        assert report["schema_version"] == SCHEMA_VERSION
        assert report["overall_status"] == "ok"
        assert report["unit_verified"] is True
        assert report["live_verified"] is expected_live_verified
        assert isinstance(report["measured_benefit"], dict)
        assert report["measured_benefit"]["stages_ok"] == 6
        assert report["measured_benefit"]["stages_total"] == 6
        assert isinstance(report["modeled_benefit"], dict)
        assert report["modeled_benefit"]["is_modeled"] is True
        assert isinstance(report["honesty_ladder"], dict)
        assert report["honesty_ladder"]["unit_verified"] is True
        assert report["honesty_ladder"]["live_verified"] is expected_live_verified

        stage_ids = [s["engine_id"] for s in report["stages"]]
        assert stage_ids == list(EXPECTED_STAGE_IDS)
        for stage in report["stages"]:
            assert stage["status"] == "ok"
            assert stage["unit_verified"] is True
            assert stage["live_verified"] is expected_live_verified

    def test_cli_query_recall_mode(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / "ops_recall"
        seed_causal_graveyard(ops_dir)
        json_out = tmp_path / "recall.json"

        proc = _run_dogfood_cli(
            [
                "--query-globs",
                "docs/**,tests/**",
                "--query-tags",
                "pytest,docs",
                "--ops-dir",
                str(ops_dir),
                "--json-out",
                str(json_out),
            ]
        )
        assert proc.returncode == 0, proc.stderr
        assert "Pre-Launch Causal Graveyard Advisories" in proc.stdout
        assert "narrow-pytest-doc-regression" in proc.stdout

        data = json.loads(json_out.read_text(encoding="utf-8"))
        assert isinstance(data.get("advisories"), list)
        assert len(data["advisories"]) >= 1
        assert data["advisories"][0]["id"] == "narrow-pytest-doc-regression"

    def test_python_api_cycle_matches_contract(self, tmp_path: Path) -> None:
        ops_dir = tmp_path / "ops_api"
        report = run_self_host_dogfood_cycle(REPO_ROOT, ops_dir, live_mode=False)
        assert report.overall_status == "ok"
        assert report.unit_verified is True
        assert report.live_verified is False
        assert len(report.stages) == 6

    def test_degraded_stage_propagates_unit_and_live_false(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        # P1-1: degraded stage must propagate to top-level status and verification flags.
        import fractalpus.self_host_dogfood as dogfood_mod

        def _fake_degraded(_ops_dir: Path, _live_mode: bool) -> EngineStageReceipt:
            return EngineStageReceipt(
                engine_id="cul_pool_host_verification",
                stage_name="Authorized CUL Session Pool Host Verification",
                status="degraded",
                unit_verified=False,
                live_verified=False,
                latency_ms=0.1,
            )

        monkeypatch.setattr(dogfood_mod, "_run_stage_cul_pool", _fake_degraded)
        report = run_self_host_dogfood_cycle(REPO_ROOT, tmp_path / "ops_degraded", live_mode=True)
        assert report.overall_status == "degraded"
        assert report.unit_verified is False
        assert report.live_verified is False

    def test_preexisting_cul_kill_switch_sentinel_preserved(self, tmp_path: Path) -> None:
        # P1-2: CUL smoke must never delete/clear a pre-existing operator kill-switch sentinel.
        ops_dir = tmp_path / "ops_sentinel"
        sentinel = ops_dir / "cul" / "kill_switch_sentinel"
        sentinel.parent.mkdir(parents=True, exist_ok=True)
        sentinel.write_text("operator-stop", encoding="utf-8")

        receipt = _run_stage_cul_pool(ops_dir, live_mode=True)
        assert receipt.status == "ok"
        assert receipt.metrics["preexisting_kill_switch_present"] is True
        assert sentinel.is_file()
        assert sentinel.read_text(encoding="utf-8") == "operator-stop"

        # Also remains untouched across two full cycles sharing the same ops_dir.
        r1 = run_self_host_dogfood_cycle(REPO_ROOT, ops_dir, live_mode=False)
        r2 = run_self_host_dogfood_cycle(REPO_ROOT, ops_dir, live_mode=False)
        assert r1.overall_status == "ok"
        assert r2.overall_status == "ok"
        assert sentinel.is_file()
        assert sentinel.read_text(encoding="utf-8") == "operator-stop"

    def test_utf8_bom_index_and_trace_ledger_ingestion(self, tmp_path: Path) -> None:
        # P2-3: UTF-8 BOM-prefixed index and single-record trace JSONL must ingest cleanly.
        ops_dir = tmp_path / "ops_bom"
        ops_dir.mkdir(parents=True, exist_ok=True)

        idx_payload = {
            "schema_version": SCHEMA_VERSION,
            "scars": [
                {
                    "id": "bom-custom-scar",
                    "title": "BOM index scar",
                    "mitigation": "Decode with utf-8-sig.",
                    "globs": ["bom/**"],
                    "tags": ["bom"],
                    "severity": "high",
                }
            ],
        }
        (ops_dir / GRAVEYARD_INDEX_FILENAME).write_bytes(
            b"\xef\xbb\xbf" + json.dumps(idx_payload).encode("utf-8")
        )
        hits = query_graveyard_for_brief(globs=["bom/a.py"], tags=["bom"], ops_dir=ops_dir, limit=3)
        assert len(hits) == 1
        assert hits[0]["id"] == "bom-custom-scar"

        hook_record = {
            "event_type": "PostToolUse",
            "tool_name": "run_command",
            "signature": "run_command:pytest",
            "status": "ok",
            "duration_ms": 5.0,
            "ts_utc": utc_now_iso(),
        }
        (ops_dir / COGNITIVE_TRACE_FILENAME).write_bytes(
            b"\xef\xbb\xbf" + (json.dumps(hook_record) + "\n").encode("utf-8")
        )
        receipt = _run_stage_cognitive_profiler_and_jit(REPO_ROOT, ops_dir, live_mode=False)
        assert receipt.status == "ok"
        assert receipt.metrics["source_kind"] == "hook_ledger"
        assert receipt.metrics["records_ingested"] == 1
        assert receipt.metrics["skipped_lines"] == 0

    def test_consecutive_full_cycles_share_ops_dir_idempotently(self, tmp_path: Path) -> None:
        # P2-6: two consecutive full cycles sharing one ops_dir stay ok with no ledger duplication.
        ops_dir = tmp_path / "ops_shared"
        first = run_self_host_dogfood_cycle(REPO_ROOT, ops_dir, live_mode=False)
        second = run_self_host_dogfood_cycle(REPO_ROOT, ops_dir, live_mode=False)

        assert first.overall_status == "ok"
        assert second.overall_status == "ok"
        first_evo = next(s for s in first.stages if s.engine_id == "shadow_evolution_cycle")
        second_evo = next(s for s in second.stages if s.engine_id == "shadow_evolution_cycle")
        assert first_evo.metrics["negative_ledger_entries"] == 1
        assert second_evo.metrics["negative_ledger_entries"] == 1
