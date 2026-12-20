"""Comprehensive pytest suite for scripts/rsi_lesson_registry.py enforcement contracts."""

from __future__ import annotations

import copy
import importlib.util
import json
from pathlib import Path
import re
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from scripts import rsi_lesson_registry as reg
from scripts import rsi_live_transfer_benchmark as bench

REAL_LIVE_RECEIPT_PATH = Path(
    r"D:\Fractalpus-ops\runs\20261220T024846Z_l0_shift9_acd9ceb8"
    r"\lanes\l1_w11_rsi_v2\l2_w11_rsi_v2_2\live_transfer_receipt.json"
)
EXPECTED_LIVE_RECEIPT_SHA256 = (
    "389da0b538edcc312da2ca07b88b46c6d14f94fba7aeab9fef0e6245ed0539ac"
)
REGISTRY_SCRIPT_PATH = REPO_ROOT / "scripts" / "rsi_lesson_registry.py"


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", str(REGISTRY_SCRIPT_PATH), *args],
        cwd=str(REPO_ROOT),
        capture_output=True,
        text=True,
        check=False,
    )


def _bootstrap_default() -> dict:
    return reg.build_default_registry(
        REAL_LIVE_RECEIPT_PATH,
        expected_receipt_sha256=EXPECTED_LIVE_RECEIPT_SHA256,
    )


def _resolve_default(registry: dict, *, eval_only_arm: bool = False, out_path: Path | None = None) -> dict:
    return reg.resolve_context_manifest(
        registry,
        domain=reg.DEFAULT_DOMAIN,
        tags=list(reg.DEFAULT_DOMAIN_TAGS),
        worker_generation="gen_test_1",
        eval_only_arm=eval_only_arm,
        out_path=out_path,
    )


def _recompute_manifest_digest(manifest: dict) -> dict:
    updated = copy.deepcopy(manifest)
    updated["enforcement_checks"]["manifest_sha256"] = reg.compute_manifest_digest(updated)
    return updated


def _load_module_from_path(module_name: str, path: Path):
    spec = importlib.util.spec_from_file_location(module_name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def test_retained_principle_text_matches_benchmark_verbatim() -> None:
    assert reg.RETAINED_PRINCIPLE_TEXT == bench.RETAINED_PRINCIPLE_TEXT


def test_default_bootstrap_binds_real_live_receipt() -> None:
    assert REAL_LIVE_RECEIPT_PATH.is_file(), f"Missing real #256 receipt: {REAL_LIVE_RECEIPT_PATH}"
    assert reg.sha256_file(REAL_LIVE_RECEIPT_PATH) == EXPECTED_LIVE_RECEIPT_SHA256

    registry = _bootstrap_default()

    assert registry["schema_version"] == "1.0"
    assert registry["policy_revision"] == 1
    assert registry["source_live_receipt_sha256"] == EXPECTED_LIVE_RECEIPT_SHA256
    assert EXPECTED_LIVE_RECEIPT_SHA256 in registry["seen_verdict_receipts"]
    assert len(registry["verdict_history"]) == 1

    reverted = registry["lessons"][reg.RETAINED_PRINCIPLE_ID]
    incumbent = registry["lessons"][reg.INCUMBENT_LESSON_ID]

    assert reverted["status"] == "reverted"
    assert reverted["eval_only_archived"] is True
    assert reverted["exclusion_reason"] == "enforced_live_revert"
    assert reverted["evidence_class"] == "live_blind_transfer"
    assert reverted["source_receipt_sha256"] == EXPECTED_LIVE_RECEIPT_SHA256
    assert reverted["text"] == bench.RETAINED_PRINCIPLE_TEXT
    assert reverted["text_sha256"] == reg.sha256_text(bench.RETAINED_PRINCIPLE_TEXT)
    assert reverted["verdict_epoch"] == 1

    assert incumbent["status"] == "active_incumbent"
    assert incumbent["eval_only_archived"] is False
    assert incumbent["exclusion_reason"] is None
    assert incumbent["text"] == reg.INCUMBENT_LESSON_TEXT
    assert incumbent["text_sha256"] == reg.sha256_text(reg.INCUMBENT_LESSON_TEXT)
    assert reverted["domain_tags"] == incumbent["domain_tags"]
    assert sorted(reg.DEFAULT_DOMAIN_TAGS) == reverted["domain_tags"]


def test_bootstrap_rejects_wrong_expected_sha256() -> None:
    with pytest.raises(ValueError):
        reg.build_default_registry(
            REAL_LIVE_RECEIPT_PATH,
            expected_receipt_sha256="0" * 64,
        )


def test_resolve_and_render_exclude_reverted_and_inject_incumbent() -> None:
    registry = _bootstrap_default()
    manifest = _resolve_default(registry)

    injected_ids = [item["lesson_id"] for item in manifest["injected_lessons"]]
    excluded_map = {item["lesson_id"]: item for item in manifest["excluded_lessons"]}

    assert injected_ids == [reg.INCUMBENT_LESSON_ID]
    assert reg.RETAINED_PRINCIPLE_ID in excluded_map
    assert excluded_map[reg.RETAINED_PRINCIPLE_ID]["exclusion_reason"] == "enforced_live_revert"
    assert manifest["eval_only_arm"] is False
    assert manifest["enforcement_checks"]["reverted_candidate_excluded"] is True
    assert manifest["enforcement_checks"]["incumbent_control_present"] is True
    assert manifest["enforcement_checks"]["manifest_sha256"] == reg.compute_manifest_digest(manifest)
    assert manifest["registry_sha256"] == reg.compute_registry_digest(registry)

    rendered = reg.render_worker_prompt_lessons(manifest)
    assert reg.INCUMBENT_LESSON_TEXT in rendered
    assert "Identical content alone" not in rendered

    verification = reg.verify_enforcement_manifest(registry, manifest, REAL_LIVE_RECEIPT_PATH)
    assert verification["valid"] is True
    assert verification["violations"] == []
    assert verification["source_receipt_sha256"] == EXPECTED_LIVE_RECEIPT_SHA256


def test_offline_synthetic_receipt_cannot_promote_live_revert() -> None:
    registry = _bootstrap_default()
    incumbent_before = copy.deepcopy(registry["lessons"][reg.INCUMBENT_LESSON_ID])

    offline_receipt = {
        "lesson_id": reg.RETAINED_PRINCIPLE_ID,
        "evidence_class": "synthetic_offline",
        "delta_verified_rate": 0.833333,
        "verdict": "replicate",
        "verdict_epoch": 99,
        "decision_timestamp_utc": "2099-01-01T00:00:00Z",
    }
    result = reg.ingest_verdict_receipt(registry, offline_receipt)

    assert result["accepted"] is False
    assert result["duplicate_ignored"] is False
    assert result["rejected_reason"] == "synthetic_offline_cannot_promote_live_revert"
    assert result["resurrected"] is False
    assert result["status"] == "reverted"
    assert registry["lessons"][reg.RETAINED_PRINCIPLE_ID]["status"] == "reverted"
    assert registry["lessons"][reg.INCUMBENT_LESSON_ID] == incumbent_before


@pytest.mark.parametrize(
    ("verdict_epoch", "decision_timestamp_utc"),
    [
        (1, "2099-01-01T00:00:00Z"),  # equal epoch
        (0, "2099-01-01T00:00:00Z"),  # older epoch
        (2, "2020-01-01T00:00:00Z"),  # older timestamp
    ],
)
def test_stale_positive_receipt_replay_is_rejected(
    verdict_epoch: int,
    decision_timestamp_utc: str,
) -> None:
    registry = _bootstrap_default()
    stale_receipt = {
        "lesson_id": reg.RETAINED_PRINCIPLE_ID,
        "evidence_class": "live_blind_transfer",
        "verdict": "keep",
        "verdict_epoch": verdict_epoch,
        "decision_timestamp_utc": decision_timestamp_utc,
    }
    result = reg.ingest_verdict_receipt(registry, stale_receipt)

    assert result["accepted"] is False
    assert result["duplicate_ignored"] is False
    assert result["rejected_reason"] == "stale_positive_receipt_replay"
    assert result["resurrected"] is False
    assert result["status"] == "reverted"
    assert registry["lessons"][reg.RETAINED_PRINCIPLE_ID]["status"] == "reverted"


def test_duplicate_verdict_replay_is_idempotent() -> None:
    registry = _bootstrap_default()
    epoch_before = registry["lessons"][reg.RETAINED_PRINCIPLE_ID]["verdict_epoch"]
    revision_before = registry["policy_revision"]
    history_len_before = len(registry["verdict_history"])

    result = reg.ingest_verdict_receipt(registry, REAL_LIVE_RECEIPT_PATH)

    assert result["accepted"] is False
    assert result["duplicate_ignored"] is True
    assert result["rejected_reason"] == "duplicate_verdict_receipt"
    assert result["resurrected"] is False
    assert result["status"] == "reverted"
    assert registry["lessons"][reg.RETAINED_PRINCIPLE_ID]["verdict_epoch"] == epoch_before
    assert registry["policy_revision"] == revision_before
    assert len(registry["verdict_history"]) == history_len_before


def test_fresh_live_positive_promotion_and_scoped_revert() -> None:
    registry = _bootstrap_default()
    incumbent_before = copy.deepcopy(registry["lessons"][reg.INCUMBENT_LESSON_ID])

    fresh_positive = {
        "lesson_id": reg.RETAINED_PRINCIPLE_ID,
        "evidence_class": "live_blind_transfer",
        "verdict": "keep",
        "verdict_epoch": 2,
        "decision_timestamp_utc": "2099-01-02T00:00:00Z",
    }
    promo_result = reg.ingest_verdict_receipt(registry, fresh_positive)

    assert promo_result["accepted"] is True
    assert promo_result["duplicate_ignored"] is False
    assert promo_result["resurrected"] is True
    assert registry["lessons"][reg.RETAINED_PRINCIPLE_ID]["status"] == "active_incumbent"
    assert registry["lessons"][reg.RETAINED_PRINCIPLE_ID]["verdict_epoch"] == 2
    assert registry["lessons"][reg.INCUMBENT_LESSON_ID] == incumbent_before

    scoped_revert = {
        "lesson_id": reg.RETAINED_PRINCIPLE_ID,
        "evidence_class": "live_blind_transfer",
        "verdict": "revert",
        "verdict_epoch": 3,
        "decision_timestamp_utc": "2099-01-03T00:00:00Z",
    }
    revert_result = reg.ingest_verdict_receipt(registry, scoped_revert)

    assert revert_result["accepted"] is True
    assert registry["lessons"][reg.RETAINED_PRINCIPLE_ID]["status"] == "reverted"
    assert registry["lessons"][reg.INCUMBENT_LESSON_ID] == incumbent_before


@pytest.mark.parametrize(
    "tamper_kind",
    [
        "mutate_injected_text",
        "drop_incumbent",
        "change_manifest_sha256",
        "change_registry_sha256",
        "leak_reverted_text_renamed_id",
        "eval_only_arm_true",
        "tamper_live_receipt_copy",
    ],
)
def test_verify_and_cli_detect_tampering(tmp_path: Path, tamper_kind: str) -> None:
    registry = _bootstrap_default()
    manifest = _resolve_default(registry)
    receipt_path = REAL_LIVE_RECEIPT_PATH

    if tamper_kind == "mutate_injected_text":
        manifest["injected_lessons"][0]["text"] += " TAMPERED"
        manifest = _recompute_manifest_digest(manifest)
    elif tamper_kind == "drop_incumbent":
        manifest["injected_lessons"] = []
        manifest = _recompute_manifest_digest(manifest)
    elif tamper_kind == "change_manifest_sha256":
        manifest["enforcement_checks"]["manifest_sha256"] = "a" * 64
    elif tamper_kind == "change_registry_sha256":
        manifest["registry_sha256"] = "b" * 64
        manifest = _recompute_manifest_digest(manifest)
    elif tamper_kind == "leak_reverted_text_renamed_id":
        manifest["injected_lessons"].append(
            {
                "lesson_id": "smuggled_alias_v99",
                "status": "active_incumbent",
                "text": reg.RETAINED_PRINCIPLE_TEXT,
                "text_sha256": reg.sha256_text(reg.RETAINED_PRINCIPLE_TEXT),
            }
        )
        manifest = _recompute_manifest_digest(manifest)
    elif tamper_kind == "eval_only_arm_true":
        manifest = _resolve_default(registry, eval_only_arm=True)
    elif tamper_kind == "tamper_live_receipt_copy":
        receipt_copy = tmp_path / "tampered_live_receipt.json"
        payload = reg.load_json(REAL_LIVE_RECEIPT_PATH)
        payload["tampered"] = True
        reg.atomic_write_json(receipt_copy, payload)
        receipt_path = receipt_copy
    else:
        raise AssertionError(f"Unhandled tamper_kind: {tamper_kind}")

    verification = reg.verify_enforcement_manifest(registry, manifest, receipt_path)
    assert verification["valid"] is False
    assert len(verification["violations"]) >= 1

    registry_path = tmp_path / "registry.json"
    manifest_path = tmp_path / "manifest.json"
    reg.atomic_write_json(registry_path, registry)
    reg.atomic_write_json(manifest_path, manifest)

    proc = _run_cli(
        "verify",
        "--registry",
        str(registry_path),
        "--manifest",
        str(manifest_path),
        "--live-receipt",
        str(receipt_path),
        "--json",
    )
    assert proc.returncode == 1
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["valid"] is False
    assert len(cli_payload["violations"]) >= 1


def test_isolated_enforcement_bypass_mutant_is_killed(tmp_path: Path) -> None:
    mutant_path = tmp_path / "rsi_lesson_registry_mutant.py"
    source = REGISTRY_SCRIPT_PATH.read_text(encoding="utf-8")

    pattern = re.compile(r'status\s*==\s*["\']active_incumbent["\']')
    mutated_source, replacements = pattern.subn(
        'status in ("active_incumbent", "reverted")',
        source,
        count=1,
    )
    assert replacements == 1, "Failed to locate status filter in resolve_context_manifest to mutate"
    mutant_path.write_text(mutated_source, encoding="utf-8")

    mutant_mod = _load_module_from_path("rsi_lesson_registry_mutant_test", mutant_path)
    registry = _bootstrap_default()
    mutated_manifest = mutant_mod.resolve_context_manifest(
        registry,
        domain=reg.DEFAULT_DOMAIN,
        tags=list(reg.DEFAULT_DOMAIN_TAGS),
        worker_generation="gen_mutant_probe",
        eval_only_arm=False,
    )

    injected_ids = [item["lesson_id"] for item in mutated_manifest["injected_lessons"]]
    assert reg.RETAINED_PRINCIPLE_ID in injected_ids

    verification = reg.verify_enforcement_manifest(registry, mutated_manifest, REAL_LIVE_RECEIPT_PATH)
    assert verification["valid"] is False
    assert any(
        reg.RETAINED_PRINCIPLE_ID in v or "reverted" in v.lower()
        for v in verification["violations"]
    )

    registry_path = tmp_path / "registry.json"
    manifest_path = tmp_path / "mutated_manifest.json"
    reg.atomic_write_json(registry_path, registry)
    reg.atomic_write_json(manifest_path, mutated_manifest)

    proc = _run_cli(
        "verify",
        "--registry",
        str(registry_path),
        "--manifest",
        str(manifest_path),
        "--live-receipt",
        str(REAL_LIVE_RECEIPT_PATH),
        "--json",
    )
    assert proc.returncode == 1
    cli_payload = json.loads(proc.stdout)
    assert cli_payload["valid"] is False
    assert any(
        reg.RETAINED_PRINCIPLE_ID in v or "reverted" in v.lower()
        for v in cli_payload["violations"]
    )


def test_cli_json_contracts_and_exit_codes(tmp_path: Path) -> None:
    registry_path = tmp_path / "registry.json"
    manifest_path = tmp_path / "manifest.json"
    offline_receipt_path = tmp_path / "offline_receipt.json"

    boot_proc = _run_cli(
        "bootstrap",
        "--live-receipt",
        str(REAL_LIVE_RECEIPT_PATH),
        "--out",
        str(registry_path),
        "--expected-sha256",
        EXPECTED_LIVE_RECEIPT_SHA256,
        "--json",
    )
    assert boot_proc.returncode == 0
    boot_data = json.loads(boot_proc.stdout)
    assert boot_data["source_live_receipt_sha256"] == EXPECTED_LIVE_RECEIPT_SHA256

    dup_proc = _run_cli(
        "ingest",
        "--registry",
        str(registry_path),
        "--receipt",
        str(REAL_LIVE_RECEIPT_PATH),
        "--json",
    )
    assert dup_proc.returncode == 0
    dup_data = json.loads(dup_proc.stdout)
    assert dup_data["duplicate_ignored"] is True
    assert dup_data["resurrected"] is False

    reg.atomic_write_json(
        offline_receipt_path,
        {
            "lesson_id": reg.RETAINED_PRINCIPLE_ID,
            "evidence_class": "synthetic_offline",
            "delta_verified_rate": 0.833333,
            "verdict": "replicate",
            "verdict_epoch": 50,
            "decision_timestamp_utc": "2099-01-01T00:00:00Z",
        },
    )
    offline_proc = _run_cli(
        "ingest",
        "--registry",
        str(registry_path),
        "--receipt",
        str(offline_receipt_path),
        "--json",
    )
    assert offline_proc.returncode == 1
    offline_data = json.loads(offline_proc.stdout)
    assert offline_data["accepted"] is False
    assert offline_data["rejected_reason"] == "synthetic_offline_cannot_promote_live_revert"

    resolve_proc = _run_cli(
        "resolve",
        "--registry",
        str(registry_path),
        "--domain",
        reg.DEFAULT_DOMAIN,
        "--tags",
        ",".join(reg.DEFAULT_DOMAIN_TAGS),
        "--worker-generation",
        "gen_cli_test",
        "--out",
        str(manifest_path),
        "--json",
    )
    assert resolve_proc.returncode == 0
    resolve_data = json.loads(resolve_proc.stdout)
    assert resolve_data["enforcement_checks"]["reverted_candidate_excluded"] is True
    assert resolve_data["enforcement_checks"]["incumbent_control_present"] is True

    verify_proc = _run_cli(
        "verify",
        "--registry",
        str(registry_path),
        "--manifest",
        str(manifest_path),
        "--live-receipt",
        str(REAL_LIVE_RECEIPT_PATH),
        "--json",
    )
    assert verify_proc.returncode == 0
    verify_data = json.loads(verify_proc.stdout)
    assert verify_data["valid"] is True
    assert verify_data["violations"] == []


def test_bootstrap_seeds_sequential_evidence_from_live_receipt() -> None:
    registry = _bootstrap_default()
    reverted_seq = registry["lessons"][reg.RETAINED_PRINCIPLE_ID]["sequential_evidence"]
    incumbent_seq = registry["lessons"][reg.INCUMBENT_LESSON_ID]["sequential_evidence"]

    assert reverted_seq["live_receipt_count"] == 1
    assert reverted_seq["losses"] == 1
    assert reverted_seq["e_value"] == pytest.approx(1.5)
    assert reverted_seq["demotion_alpha"] == pytest.approx(reg.DEFAULT_DEMOTION_ALPHA)
    assert reverted_seq["demotion_threshold"] == pytest.approx(20.0)
    assert registry["lessons"][reg.RETAINED_PRINCIPLE_ID]["status"] == "reverted"
    assert registry["lessons"][reg.RETAINED_PRINCIPLE_ID]["exclusion_reason"] == "enforced_live_revert"

    assert incumbent_seq["live_receipt_count"] == 0
    assert incumbent_seq["e_value"] == pytest.approx(1.0)
    assert incumbent_seq["auto_demoted"] is False


def test_sequential_live_losses_auto_demote_to_quarantined() -> None:
    registry = _bootstrap_default()
    incumbent_before = copy.deepcopy(registry["lessons"][reg.INCUMBENT_LESSON_ID])

    candidate_id = "candidate_seq_probe_v1"
    registry["lessons"][candidate_id] = {
        "lesson_id": candidate_id,
        "status": "candidate_eval_only",
        "eval_only_archived": False,
        "evidence_class": "live_blind_transfer",
        "exclusion_reason": None,
        "verdict_epoch": 1,
        "policy_revision": 1,
        "decision_timestamp_utc": "2026-01-01T00:00:00Z",
        "source_receipt_sha256": None,
        "source_receipt_path": None,
        "text": "Probe lesson for anytime-valid sequential e-process demotion.",
        "text_sha256": reg.sha256_text("Probe lesson for anytime-valid sequential e-process demotion."),
        "domain_tags": sorted(reg.DEFAULT_DOMAIN_TAGS),
        "sequential_evidence": reg.default_sequential_evidence(),
    }

    last_result = None
    for idx in range(1, 9):
        receipt = {
            "lesson_id": candidate_id,
            "evidence_class": "live_blind_transfer",
            "verdict": "keep",
            "verdict_epoch": 1 + idx,
            "decision_timestamp_utc": f"2099-01-{idx + 1:02d}T00:00:00Z",
            "paired": {
                "paired_wins_retained": 0,
                "paired_wins_control": 1,
                "paired_ties": 0,
            },
        }
        last_result = reg.ingest_verdict_receipt(registry, receipt)

    entry = registry["lessons"][candidate_id]
    seq = entry["sequential_evidence"]
    assert seq["losses"] == 8
    assert seq["live_receipt_count"] == 8
    assert seq["e_value"] == pytest.approx(1.5**8)
    assert seq["e_value"] >= seq["demotion_threshold"]
    assert seq["auto_demoted"] is True
    assert entry["status"] == "quarantined"
    assert entry["eval_only_archived"] is True
    assert entry["exclusion_reason"] == "anytime_valid_e_process_demotion"
    assert last_result is not None and last_result["auto_demoted"] is True
    assert registry["lessons"][reg.INCUMBENT_LESSON_ID] == incumbent_before


def test_offline_synthetic_receipt_does_not_mutate_sequential_evidence() -> None:
    registry = _bootstrap_default()
    seq_before = copy.deepcopy(registry["lessons"][reg.RETAINED_PRINCIPLE_ID]["sequential_evidence"])

    offline_receipt = {
        "lesson_id": reg.RETAINED_PRINCIPLE_ID,
        "evidence_class": "synthetic_offline",
        "delta_verified_rate": 0.833333,
        "verdict": "replicate",
        "verdict_epoch": 99,
        "decision_timestamp_utc": "2099-01-01T00:00:00Z",
        "paired": {
            "paired_wins_retained": 5,
            "paired_wins_control": 0,
            "paired_ties": 0,
        },
    }
    result = reg.ingest_verdict_receipt(registry, offline_receipt)

    assert result["accepted"] is False
    assert result["rejected_reason"] == "synthetic_offline_cannot_promote_live_revert"
    assert result["resurrected"] is False
    assert registry["lessons"][reg.RETAINED_PRINCIPLE_ID]["sequential_evidence"] == seq_before

