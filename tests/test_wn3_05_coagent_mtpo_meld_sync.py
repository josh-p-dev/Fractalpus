"""Behavioral, concurrency, privacy, consent-gate, AST repair, and CLI tests for WN3-05.

Covers:
- fractalpus.federation_meld.mtpo_conflict_repair
- fractalpus.federation_meld.meld_five_outcome_sync
- fractalpus.commands.meld_sync_cmd
"""

from __future__ import annotations

import argparse
from concurrent.futures import ThreadPoolExecutor
import io
import json
from pathlib import Path
import subprocess
import sys
import textwrap
from contextlib import redirect_stdout
from typing import Any

import pytest

from fractalpus.commands import CommandSpec, get_command_spec
from fractalpus.federation_meld.meld_five_outcome_sync import (
    MELD_LEDGER_FILENAME,
    MeldCandidate,
    MeldOutcome,
    apply_meld_candidate_atomic,
    check_meld_consent_gate,
    classify_meld_candidate,
    read_meld_ledger,
    scan_and_scrub_patch,
    sync_worktree_ledgers,
)
from fractalpus.federation_meld.mtpo_conflict_repair import (
    ADVISORY_NOTICE_SCHEMA,
    DECISION_CONTRACT_SCHEMA,
    DECISION_EFFECT_SCHEMA,
    DriftKind,
    DriftSeverity,
    REPAIR_PLAN_SCHEMA,
    WorktreeCone,
    analyze_interface_conflict,
    broadcast_advisory_notices,
    build_advisory_notice,
    diff_interface_signatures,
    extract_module_signatures,
    localize_conflict_cone,
    run_repair_verification_gates,
    synthesize_repair_plan,
    verify_advisory_notice,
)


def _assert_valid_decision_pair(contract: dict[str, Any], effect: dict[str, Any]) -> None:
    assert contract["schema_version"] == DECISION_CONTRACT_SCHEMA
    assert isinstance(contract.get("producer_id"), str) and contract["producer_id"]
    assert isinstance(contract.get("identified_consumer"), str) and contract["identified_consumer"]
    assert isinstance(contract.get("activation_mechanism"), str) and contract["activation_mechanism"]
    assert isinstance(contract.get("default_on"), bool)

    assert effect["schema_version"] == DECISION_EFFECT_SCHEMA
    assert effect["producer_id"] == contract["producer_id"]
    assert isinstance(effect.get("claimed_state"), str) and effect["claimed_state"]
    assert effect.get("provenance") == "live_execution"
    assert effect.get("crash_count") in {0, 1}
    delta = effect.get("behavioral_delta")
    assert isinstance(delta, dict)
    assert isinstance(delta.get("changed"), bool)
    assert isinstance(delta.get("before"), str)
    assert isinstance(delta.get("after"), str)
    assert isinstance(delta.get("receipt_id"), str) and delta["receipt_id"]


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True), encoding="utf-8")
    return path


def _write_consent_config(
    repo_root: Path,
    *,
    federation_block: dict[str, Any] | None = None,
    global_consent_path: Path | None = None,
) -> None:
    if federation_block is not None:
        _write_json(repo_root / ".ops" / "fractalpus.json", {"federation": federation_block})
    if global_consent_path is not None and not global_consent_path.exists():
        _write_json(global_consent_path, {"federation": {"consent_state": "unasked"}})


def _synthetic_api_key() -> str:
    return "sk" + "-" + "proj-" + ("a" * 24)


def _synthetic_gh_token() -> str:
    return "gh" + "p_" + ("x" * 24)


def _synthetic_pem_header() -> str:
    return "-----" + "BE" + "GIN " + "RSA " + "PRIV" + "ATE " + "KEY" + "-----"


def _synthetic_win_path() -> str:
    return "C:" + "\\Users\\" + "synthetic_acct\\proj\\config.json"


def _synthetic_linux_path() -> str:
    return "/ho" + "me/synthetic_acct/proj/config.json"


def _synthetic_signing_key() -> str:
    return "k_" + "mtpo_" + ("7f" * 12)


def _run_meld_cli(argv: list[str]) -> tuple[int, dict[str, Any], str]:
    spec = get_command_spec("meld-sync")
    assert spec is not None
    assert spec.register_parser is not None
    assert spec.handler is not None

    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command", required=True)
    spec.register_parser(subparsers)
    args = parser.parse_args(["meld-sync", *argv])

    buf = io.StringIO()
    with redirect_stdout(buf):
        rc = int(spec.handler(args))
    raw = buf.getvalue()
    payload = json.loads(raw) if raw.strip() else {}
    return rc, payload, raw


# ---------------------------------------------------------------------------
# A. CoAgent MTPO Conflict-Repair
# ---------------------------------------------------------------------------


def test_extract_module_signatures_covers_public_symbols_and_skips_private() -> None:
    source = textwrap.dedent(
        """
        from dataclasses import dataclass

        def _private_helper(x: int) -> int:
            return x

        def compute(
            a: int,
            /,
            b: str = "ok",
            *args: float,
            flag: bool = True,
            **kwargs: object,
        ) -> dict[str, int]:
            return {b: a}

        async def fetch_batch(limit: int = 10) -> list[str]:
            return []

        @dataclass
        class RecordItem:
            item_id: str
            weight: float = 1.0

        class WorkerBase:
            pass

        class Worker(WorkerBase):
            def run(self, task_id: str, retries: int = 2) -> bool:
                return True

            def _internal(self) -> None:
                pass

        class _HiddenClass:
            def show(self) -> None:
                pass
        """
    )
    sigs = extract_module_signatures(source, module_path="pkg/mod.py", include_private=False)

    assert "compute" in sigs
    assert "fetch_batch" in sigs
    assert "RecordItem" in sigs
    assert "Worker" in sigs
    assert "Worker.run" in sigs
    assert "_private_helper" not in sigs
    assert "Worker._internal" not in sigs
    assert "_HiddenClass" not in sigs

    compute = sigs["compute"]
    assert compute.symbol_kind == "function"
    assert compute.return_annotation == "dict[str, int]"
    param_kinds = [(p.name, p.kind, p.has_default) for p in compute.params]
    assert param_kinds == [
        ("a", "posonly", False),
        ("b", "positional", True),
        ("args", "vararg", False),
        ("flag", "kwonly", True),
        ("kwargs", "varkw", False),
    ]
    assert compute.params[1].default_repr == "'ok'"

    assert sigs["fetch_batch"].symbol_kind == "async_function"
    assert sigs["fetch_batch"].return_annotation == "list[str]"

    rec = sigs["RecordItem"]
    assert rec.symbol_kind == "dataclass"
    assert any("item_id" in str(f) for f in rec.fields)
    assert any("weight" in str(f) for f in rec.fields)

    worker = sigs["Worker"]
    assert worker.symbol_kind == "class"
    assert "WorkerBase" in worker.bases

    run_method = sigs["Worker.run"]
    assert run_method.symbol_kind == "method"
    assert run_method.return_annotation == "bool"

    sigs_with_private = extract_module_signatures(source, module_path="pkg/mod.py", include_private=True)
    assert "_private_helper" in sigs_with_private
    assert "Worker._internal" in sigs_with_private
    assert "_HiddenClass" in sigs_with_private


def test_diff_added_required_vs_optional_param() -> None:
    upstream = "def process(x: int) -> int:\n    return x\n"
    downstream = "def process(x: int, y: str, z: bool = False) -> int:\n    return x\n"

    drifts = diff_interface_signatures(upstream, downstream, module_path="pkg/proc.py")
    by_kind = {(d.kind, d.severity) for d in drifts}

    assert (DriftKind.ADDED_REQUIRED_PARAM, DriftSeverity.BREAKING) in by_kind
    assert (DriftKind.ADDED_OPTIONAL_PARAM, DriftSeverity.ADDITIVE) in by_kind


def test_diff_removed_renamed_reordered_params_are_breaking() -> None:
    removed = diff_interface_signatures(
        "def fn(a: int, b: str, c: float) -> None:\n    pass\n",
        "def fn(a: int, c: float) -> None:\n    pass\n",
        module_path="pkg/fn.py",
    )
    assert any(d.kind == DriftKind.REMOVED_PARAM and d.severity == DriftSeverity.BREAKING for d in removed)

    renamed = diff_interface_signatures(
        "def fn(user_id: int, limit: int = 10) -> None:\n    pass\n",
        "def fn(account_id: int, limit: int = 10) -> None:\n    pass\n",
        module_path="pkg/fn.py",
    )
    assert any(d.kind == DriftKind.RENAMED_PARAM and d.severity == DriftSeverity.BREAKING for d in renamed)

    reordered = diff_interface_signatures(
        "def fn(alpha: int, beta: str) -> None:\n    pass\n",
        "def fn(beta: str, alpha: int) -> None:\n    pass\n",
        module_path="pkg/fn.py",
    )
    assert any(d.kind == DriftKind.REORDERED_PARAM and d.severity == DriftSeverity.BREAKING for d in reordered)


def test_diff_default_changed_return_type_and_base_class_drift() -> None:
    default_removed = diff_interface_signatures(
        "def fn(x: int = 5) -> int:\n    return x\n",
        "def fn(x: int) -> int:\n    return x\n",
        module_path="pkg/defs.py",
    )
    assert any(
        d.kind == DriftKind.DEFAULT_CHANGED and d.severity == DriftSeverity.BREAKING
        for d in default_removed
    )

    default_changed = diff_interface_signatures(
        "def fn(x: int = 5) -> int:\n    return x\n",
        "def fn(x: int = 10) -> int:\n    return x\n",
        module_path="pkg/defs.py",
    )
    assert any(
        d.kind == DriftKind.DEFAULT_CHANGED and d.severity == DriftSeverity.ADDITIVE
        for d in default_changed
    )

    ret_annotated = diff_interface_signatures(
        "def fn(x: int):\n    return str(x)\n",
        "def fn(x: int) -> str:\n    return str(x)\n",
        module_path="pkg/defs.py",
    )
    assert any(
        d.kind == DriftKind.RETURN_TYPE_DRIFT and d.severity == DriftSeverity.ADDITIVE
        for d in ret_annotated
    )

    ret_changed = diff_interface_signatures(
        "def fn(x: int) -> int:\n    return x\n",
        "def fn(x: int) -> str:\n    return str(x)\n",
        module_path="pkg/defs.py",
    )
    assert any(
        d.kind == DriftKind.RETURN_TYPE_DRIFT and d.severity == DriftSeverity.BREAKING
        for d in ret_changed
    )

    base_changed = diff_interface_signatures(
        "class BaseA:\n    pass\nclass Child(BaseA):\n    pass\n",
        "class BaseB:\n    pass\nclass Child(BaseB):\n    pass\n",
        module_path="pkg/cls.py",
    )
    assert any(
        d.kind == DriftKind.BASE_CLASS_DRIFT and d.severity == DriftSeverity.BREAKING
        for d in base_changed
    )


def test_diff_symbol_removed_renamed_and_added() -> None:
    drifts_removed = diff_interface_signatures(
        "def legacy_op(x: int) -> int:\n    return x\n",
        "def unrelated() -> None:\n    pass\n",
        module_path="pkg/ops.py",
    )
    assert any(d.kind == DriftKind.SYMBOL_REMOVED and d.severity == DriftSeverity.BREAKING for d in drifts_removed)
    assert any(d.kind == DriftKind.SYMBOL_ADDED and d.severity == DriftSeverity.ADDITIVE for d in drifts_removed)

    drifts_renamed = diff_interface_signatures(
        "def parse_packet(payload: bytes, strict: bool = True) -> dict:\n    return {}\n",
        "def decode_packet(payload: bytes, strict: bool = True) -> dict:\n    return {}\n",
        module_path="pkg/ops.py",
    )
    assert any(
        d.kind == DriftKind.SYMBOL_RENAMED
        and d.severity == DriftSeverity.BREAKING
        and "parse_packet" in d.symbol_name
        for d in drifts_renamed
    )


def test_localize_conflict_cone_selects_only_intersecting_worktrees(tmp_path: Path) -> None:
    upstream = textwrap.dedent(
        """
        def compute_score(value: float) -> float:
            return value

        class Engine:
            def execute(self, job_id: str) -> bool:
                return True
        """
    )
    downstream = textwrap.dedent(
        """
        def compute_score(value: float, mode: str) -> float:
            return value

        class Engine:
            def execute(self, job_id: str, force: bool) -> bool:
                return True
        """
    )
    drifts = diff_interface_signatures(upstream, downstream, module_path="pkg/engine.py")
    cones = [
        WorktreeCone(
            worktree_id="wt-importer",
            worktree_path=str(tmp_path / "wt-importer"),
            touched_files=("pkg/consumer.py",),
            imported_symbols=("compute_score",),
        ),
        WorktreeCone(
            worktree_id="wt-method-caller",
            worktree_path=str(tmp_path / "wt-method-caller"),
            touched_files=("pkg/runner.py",),
            call_sites={"Engine.execute": ("pkg/runner.py:42",)},
        ),
        WorktreeCone(
            worktree_id="wt-file-toucher",
            worktree_path=str(tmp_path / "wt-file-toucher"),
            touched_files=("pkg/engine.py",),
        ),
        WorktreeCone(
            worktree_id="wt-disjoint",
            worktree_path=str(tmp_path / "wt-disjoint"),
            touched_files=("docs/readme.md",),
            imported_symbols=("unrelated_symbol",),
            call_sites={"OtherClass.noop": ("docs/helper.py:1",)},
        ),
    ]

    matches = localize_conflict_cone(drifts, cones)
    matched_ids = {m.worktree_id for m in matches}

    assert matched_ids == {"wt-importer", "wt-method-caller", "wt-file-toucher"}
    assert "wt-disjoint" not in matched_ids
    assert all(m.cone_level == "Cone_1" for m in matches)


def test_advisory_notice_sign_verify_tamper_reject_and_atomic_broadcast(tmp_path: Path) -> None:
    drifts = diff_interface_signatures(
        "def run_job(job_id: str) -> bool:\n    return True\n",
        "def run_job(job_id: str, timeout: float) -> bool:\n    return True\n",
        module_path="pkg/jobs.py",
    )
    wt_dir = tmp_path / "wt-peer-a"
    wt_dir.mkdir()
    matches = localize_conflict_cone(
        drifts,
        [
            WorktreeCone(
                worktree_id="wt-peer-a",
                worktree_path=str(wt_dir),
                imported_symbols=("run_job",),
                call_sites={"run_job": ("app/main.py:12",)},
            )
        ],
    )
    assert len(matches) == 1
    key = _synthetic_signing_key()
    notice = build_advisory_notice(matches[0], drifts, module_path="pkg/jobs.py", signing_key=key)

    assert notice.schema_version == ADVISORY_NOTICE_SCHEMA
    assert notice.abort_session is False
    assert verify_advisory_notice(notice, signing_key=key) is True
    assert verify_advisory_notice(notice, signing_key=key + "_wrong") is False
    assert verify_advisory_notice(notice, signing_key=None) is False

    tampered = notice.to_dict()
    tampered["module_path"] = "pkg/evil.py"
    assert verify_advisory_notice(tampered, signing_key=key) is False

    tampered_abort = notice.to_dict()
    tampered_abort["abort_session"] = True
    assert verify_advisory_notice(tampered_abort, signing_key=key) is False

    paths = broadcast_advisory_notices([notice], signing_key=key)
    assert len(paths) == 1
    notice_path = paths[0]
    assert notice_path.is_file()
    assert notice_path.parent == wt_dir / ".ops" / "advisory_inbox"
    assert not list(notice_path.parent.glob("*.tmp"))
    assert not list(notice_path.parent.glob(".*.tmp"))
    assert not list(notice_path.parent.glob(".tmp_adv_*"))

    loaded = json.loads(notice_path.read_text(encoding="utf-8"))
    assert verify_advisory_notice(loaded, signing_key=key) is True

    bad_notice = type(notice)(**{**notice.__dict__, "notice_id": "../escape"})
    with pytest.raises(ValueError):
        broadcast_advisory_notices([bad_notice], signing_key=key)


def test_synthesize_repair_plan_step_kinds_gates_and_decision_schemas(tmp_path: Path) -> None:
    upstream = textwrap.dedent(
        """
        class BaseOld:
            pass

        class Service(BaseOld):
            def handle(self, req_id: str) -> int:
                return 1

        def legacy(x: int) -> int:
            return x
        """
    )
    downstream = textwrap.dedent(
        """
        class BaseNew:
            pass

        class Service(BaseNew):
            def handle(self, request_id: str, extra: str) -> str:
                return extra
        """
    )
    drifts = diff_interface_signatures(upstream, downstream, module_path="pkg/service.py")
    matches = localize_conflict_cone(
        drifts,
        [
            WorktreeCone(
                worktree_id="wt-caller",
                worktree_path=str(tmp_path / "wt-caller"),
                imported_symbols=("legacy",),
                call_sites={"Service.handle": ("caller.py:10",)},
            )
        ],
    )
    plan = synthesize_repair_plan(
        drifts,
        matches,
        module_path="pkg/service.py",
        test_paths=("tests/test_service.py",),
    )

    assert plan.schema_version == REPAIR_PLAN_SCHEMA
    action_kinds = {step.action_kind for step in plan.steps}
    assert "symbol_alias" in action_kinds
    assert "call_site_update" in action_kinds
    assert action_kinds & {"keyword_shim", "param_adapter"}
    assert "return_adapter" in action_kinds
    assert "base_class_adapter" in action_kinds

    gate_kinds = {g.kind for g in plan.verification_gates}
    assert {"ast_syntax", "signature_compat", "pytest_targeted"}.issubset(gate_kinds)
    _assert_valid_decision_pair(plan.decision_contract, plan.decision_effect)


def test_run_repair_verification_gates_pass_and_fail_modes() -> None:
    upstream = "def api_call(item_id: str) -> int:\n    return 1\n"
    downstream = "def api_call(item_id: str, retries: int) -> int:\n    return 1\n"
    drifts = diff_interface_signatures(upstream, downstream, module_path="pkg/api.py")
    plan = synthesize_repair_plan(drifts, module_path="pkg/api.py")

    fixed_source = "def api_call(item_id: str, retries: int = 3) -> int:\n    return 1\n"
    ok_res = run_repair_verification_gates(
        plan,
        fixed_source,
        reference_source=upstream,
        required_symbols=("api_call",),
    )
    assert ok_res["passed"] is True
    assert ok_res["breaking_drifts"] == []
    assert ok_res["missing_symbols"] == []

    bad_syntax = run_repair_verification_gates(plan, "def api_call(:\n    pass\n")
    assert bad_syntax["passed"] is False

    bad_drift = run_repair_verification_gates(
        plan,
        downstream,
        reference_source=upstream,
        required_symbols=("api_call",),
    )
    assert bad_drift["passed"] is False
    assert len(bad_drift["breaking_drifts"]) >= 1

    missing_sym = run_repair_verification_gates(
        plan,
        "def other() -> None:\n    pass\n",
        reference_source=upstream,
        required_symbols=("api_call",),
    )
    assert missing_sym["passed"] is False
    assert "api_call" in missing_sym["missing_symbols"]


def test_analyze_interface_conflict_end_to_end(tmp_path: Path) -> None:
    upstream = "def render(doc_id: str) -> str:\n    return doc_id\n"
    downstream = "def render(doc_id: str, theme: str) -> str:\n    return doc_id\n"
    key = _synthetic_signing_key()
    cones = [
        WorktreeCone(
            worktree_id="wt-ui",
            worktree_path=str(tmp_path / "wt-ui"),
            imported_symbols=("render",),
            call_sites={"render": ("ui/view.py:7",)},
        )
    ]

    result = analyze_interface_conflict(
        upstream,
        downstream,
        module_path="pkg/render.py",
        worktrees=cones,
        signing_key=key,
        test_paths=("tests/test_render.py",),
    )

    assert {"drifts", "cone_matches", "notices", "repair_plan", "decision_contract", "decision_effect"}.issubset(
        result.keys()
    )
    assert len(result["drifts"]) >= 1
    assert len(result["cone_matches"]) == 1
    assert len(result["notices"]) == 1
    assert verify_advisory_notice(result["notices"][0], signing_key=key) is True
    assert result["repair_plan"].verification_gates
    _assert_valid_decision_pair(result["decision_contract"], result["decision_effect"])


# ---------------------------------------------------------------------------
# B. MELD 5-Outcome Sync
# ---------------------------------------------------------------------------


def test_meld_fast_accept_for_novel_candidate_with_provenance() -> None:
    candidate = MeldCandidate(
        key="arch.cache_policy",
        value={"ttl_s": 300},
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("a" * 32),
        receipts=("pytest:ok:1",),
        source_id="wt-alpha",
    )
    cls = classify_meld_candidate(candidate, existing_entry=None)
    assert cls.outcome == MeldOutcome.FAST_ACCEPT
    assert cls.merged_record is not None
    assert cls.conflict_record is None
    _assert_valid_decision_pair(cls.decision_contract, cls.decision_effect)


def test_meld_semantic_merge_enriches_dict_and_unions_provenance() -> None:
    existing_entries = {
        "arch.runtime": {
            "key": "arch.runtime",
            "value": {"retries": 3, "mode": "safe"},
            "kind": "knowledge_capsule",
            "version": 1,
            "confidence": 0.8,
            "provenance_digest": "sha256:" + ("1" * 32),
            "receipts": ["receipt-a"],
            "source_id": "wt-a",
            "sources": ["wt-a"],
        }
    }
    incoming = MeldCandidate(
        key="arch.runtime",
        value={"timeout_s": 15},
        version=2,
        confidence=0.85,
        provenance_digest="sha256:" + ("2" * 32),
        receipts=("receipt-b",),
        source_id="wt-b",
    )
    cls = classify_meld_candidate(incoming, existing_entry=existing_entries["arch.runtime"])
    assert cls.outcome == MeldOutcome.SEMANTIC_MERGE
    assert cls.merged_record is not None
    merged_val = cls.merged_record["value"]
    assert merged_val == {"retries": 3, "mode": "safe", "timeout_s": 15}
    receipts = set(cls.merged_record.get("receipts", ()))
    assert {"receipt-a", "receipt-b"}.issubset(receipts)
    _assert_valid_decision_pair(cls.decision_contract, cls.decision_effect)


def test_meld_quarantine_conflict_on_scalar_and_polarity_contradiction(tmp_path: Path) -> None:
    ledger_path = tmp_path / MELD_LEDGER_FILENAME
    base_scalar = MeldCandidate(
        key="policy.isolation",
        value="strict",
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("b" * 32),
        receipts=("r1",),
        source_id="wt-1",
    )
    r1 = apply_meld_candidate_atomic(ledger_path, base_scalar)
    assert r1.outcome == MeldOutcome.FAST_ACCEPT

    clash_scalar = MeldCandidate(
        key="policy.isolation",
        value="permissive",
        version=2,
        confidence=0.95,
        provenance_digest="sha256:" + ("c" * 32),
        receipts=("r2",),
        source_id="wt-2",
    )
    r2 = apply_meld_candidate_atomic(ledger_path, clash_scalar)
    assert r2.outcome == MeldOutcome.QUARANTINE_CONFLICT
    assert r2.merged_record is None
    assert r2.conflict_record is not None
    assert r2.conflict_record["existing"]["value"] == "strict"
    assert r2.conflict_record["incoming"]["value"] == "permissive"

    base_pol = MeldCandidate(
        key="claim.allow_auto_merge",
        value={"scope": "docs"},
        version=1,
        confidence=0.85,
        provenance_digest="sha256:" + ("d" * 32),
        receipts=("rp1",),
        claim_polarity="allow",
        source_id="wt-1",
    )
    assert apply_meld_candidate_atomic(ledger_path, base_pol).outcome == MeldOutcome.FAST_ACCEPT

    clash_pol = MeldCandidate(
        key="claim.allow_auto_merge",
        value={"scope": "docs"},
        version=2,
        confidence=0.9,
        provenance_digest="sha256:" + ("e" * 32),
        receipts=("rp2",),
        claim_polarity="deny",
        source_id="wt-2",
    )
    r_pol = apply_meld_candidate_atomic(ledger_path, clash_pol)
    assert r_pol.outcome == MeldOutcome.QUARANTINE_CONFLICT
    assert r_pol.conflict_record is not None
    assert r_pol.conflict_record["existing"]["claim_polarity"] == "allow"
    assert r_pol.conflict_record["incoming"]["claim_polarity"] == "deny"

    ledger = read_meld_ledger(ledger_path)
    assert ledger["entries"]["policy.isolation"]["value"] == "strict"
    assert ledger["entries"]["claim.allow_auto_merge"]["claim_polarity"] == "allow"
    assert len(ledger["quarantine"]) == 2


def test_meld_reject_regression_for_stale_version_malformed_and_flag() -> None:
    existing_entries = {
        "cfg.retries": {
            "key": "cfg.retries",
            "value": 3,
            "kind": "knowledge_capsule",
            "version": 3,
            "confidence": 0.9,
            "provenance_digest": "sha256:" + ("3" * 32),
            "receipts": ["r3"],
            "source_id": "wt-3",
        }
    }
    stale = MeldCandidate(
        key="cfg.retries",
        value=3,
        version=2,
        confidence=0.95,
        provenance_digest="sha256:" + ("4" * 32),
        receipts=("r2",),
    )
    assert classify_meld_candidate(stale, existing_entry=existing_entries["cfg.retries"]).outcome == MeldOutcome.REJECT_REGRESSION

    empty_key = {"key": "", "value": "x", "version": 1}
    assert classify_meld_candidate(empty_key, existing_entry=None).outcome == MeldOutcome.REJECT_REGRESSION

    bad_version = {"key": "cfg.bad", "value": "x", "version": -5, "receipts": ["r1"]}
    assert classify_meld_candidate(bad_version, existing_entry=None).outcome == MeldOutcome.REJECT_REGRESSION

    flagged = MeldCandidate(
        key="cfg.flagged",
        value="x",
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("5" * 32),
        receipts=("r5",),
        metadata={"regression": True},
    )
    assert classify_meld_candidate(flagged, existing_entry=None).outcome == MeldOutcome.REJECT_REGRESSION


def test_meld_hold_needs_evidence_for_missing_provenance_or_low_confidence() -> None:
    missing_prov = MeldCandidate(key="note.unverified", value="claim", version=1, confidence=0.9)
    assert classify_meld_candidate(missing_prov, existing_entry=None).outcome == MeldOutcome.HOLD_NEEDS_EVIDENCE

    low_conf = MeldCandidate(
        key="note.weak",
        value="claim",
        version=1,
        confidence=0.2,
        provenance_digest="sha256:" + ("6" * 32),
        receipts=("r6",),
    )
    cls_low = classify_meld_candidate(low_conf, existing_entry=None, min_confidence=0.6)
    assert cls_low.outcome == MeldOutcome.HOLD_NEEDS_EVIDENCE
    _assert_valid_decision_pair(cls_low.decision_contract, cls_low.decision_effect)


def test_meld_concurrent_threads_no_lost_writes_or_corruption(tmp_path: Path) -> None:
    ledger_path = tmp_path / MELD_LEDGER_FILENAME
    seed = MeldCandidate(
        key="shared.decision",
        value="initial_choice",
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("0" * 32),
        receipts=("seed",),
        source_id="seed",
    )
    assert apply_meld_candidate_atomic(ledger_path, seed).outcome == MeldOutcome.FAST_ACCEPT

    def _worker(idx: int) -> tuple[str, str]:
        novel = MeldCandidate(
            key=f"thread.novel.{idx}",
            value={"worker": idx},
            version=1,
            confidence=0.9,
            provenance_digest="sha256:" + (f"{idx:02x}" * 16),
            receipts=(f"t-{idx}",),
            source_id=f"thread-{idx}",
        )
        r_novel = apply_meld_candidate_atomic(ledger_path, novel)
        clash = MeldCandidate(
            key="shared.decision",
            value=f"alt_choice_{idx}",
            version=2,
            confidence=0.95,
            provenance_digest="sha256:" + (f"{idx + 10:02x}" * 16),
            receipts=(f"tc-{idx}",),
            source_id=f"thread-{idx}",
        )
        r_clash = apply_meld_candidate_atomic(ledger_path, clash)
        return r_novel.outcome.value, r_clash.outcome.value

    with ThreadPoolExecutor(max_workers=6) as pool:
        outcomes = list(pool.map(_worker, range(6)))

    assert all(o[0] == MeldOutcome.FAST_ACCEPT.value for o in outcomes)
    assert all(o[1] == MeldOutcome.QUARANTINE_CONFLICT.value for o in outcomes)

    ledger = read_meld_ledger(ledger_path)
    for idx in range(6):
        assert ledger["entries"][f"thread.novel.{idx}"]["value"] == {"worker": idx}
    assert ledger["entries"]["shared.decision"]["value"] == "initial_choice"
    quarantined_incoming = {rec["incoming"]["value"] for rec in ledger["quarantine"]}
    assert quarantined_incoming == {f"alt_choice_{idx}" for idx in range(len(outcomes))}


def test_meld_concurrent_subprocesses_no_lost_writes_or_corruption(tmp_path: Path) -> None:
    ledger_path = tmp_path / MELD_LEDGER_FILENAME
    seed = MeldCandidate(
        key="shared.proc_key",
        value="anchor",
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("f" * 32),
        receipts=("proc-seed",),
        source_id="seed",
    )
    apply_meld_candidate_atomic(ledger_path, seed)

    repo_root = str(Path(__file__).resolve().parents[1])
    script = textwrap.dedent(
        """
        import sys
        from fractalpus.federation_meld.meld_five_outcome_sync import (
            MeldCandidate,
            apply_meld_candidate_atomic,
        )
        ledger_path = sys.argv[1]
        idx = int(sys.argv[2])
        c1 = MeldCandidate(
            key=f"proc.novel.{idx}",
            value=idx,
            version=1,
            confidence=0.9,
            provenance_digest="sha256:" + (f"{idx + 20:02x}" * 16),
            receipts=(f"p-{idx}",),
            source_id=f"proc-{idx}",
        )
        r1 = apply_meld_candidate_atomic(ledger_path, c1)
        c2 = MeldCandidate(
            key="shared.proc_key",
            value=f"rival_{idx}",
            version=2,
            confidence=0.95,
            provenance_digest="sha256:" + (f"{idx + 40:02x}" * 16),
            receipts=(f"pc-{idx}",),
            source_id=f"proc-{idx}",
        )
        r2 = apply_meld_candidate_atomic(ledger_path, c2)
        assert r1.outcome.value == "FAST_ACCEPT", r1.outcome
        assert r2.outcome.value == "QUARANTINE_CONFLICT", r2.outcome
        """
    )

    procs = [
        subprocess.Popen(
            [sys.executable, "-c", script, str(ledger_path), str(i)],
            cwd=repo_root,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
        )
        for i in range(4)
    ]
    for proc in procs:
        out, err = proc.communicate(timeout=30)
        assert proc.returncode == 0, f"subprocess failed: stdout={out!r} stderr={err!r}"

    ledger = read_meld_ledger(ledger_path)
    for idx in range(4):
        assert ledger["entries"][f"proc.novel.{idx}"]["value"] == idx
    assert ledger["entries"]["shared.proc_key"]["value"] == "anchor"
    proc_quarantined = {rec["incoming"]["value"] for rec in ledger["quarantine"]}
    assert proc_quarantined == {f"rival_{idx}" for idx in range(len(procs))}


def test_meld_consent_gate_fail_closed_and_allowed_scopes(tmp_path: Path) -> None:
    global_consent = tmp_path / "global_consent.json"
    _write_json(global_consent, {"federation": {"consent_state": "unasked"}})

    candidate = MeldCandidate(
        key="fed.lesson",
        value="keep tests fast",
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("7" * 32),
        receipts=("rf1",),
    )

    # 1. Unasked -> blocked, 0 bytes written
    repo_unasked = tmp_path / "repo_unasked"
    target_unasked = tmp_path / "target_unasked_ops"
    repo_unasked.mkdir()
    res_unasked = sync_worktree_ledgers(
        repo_unasked / ".ops",
        target_unasked,
        candidates=[candidate],
        repo_root=repo_unasked,
        cross_project=True,
        global_consent_path=global_consent,
    )
    assert res_unasked.consent.allowed is False
    assert res_unasked.status == "blocked"
    assert res_unasked.exported_bytes == 0
    assert not target_unasked.exists()

    # 2. Declined -> blocked, 0 bytes written
    repo_declined = tmp_path / "repo_declined"
    target_declined = tmp_path / "target_declined_ops"
    _write_consent_config(
        repo_declined,
        federation_block={"consent_state": "declined", "enabled": False, "scope": "none"},
    )
    res_declined = sync_worktree_ledgers(
        repo_declined / ".ops",
        target_declined,
        candidates=[candidate],
        repo_root=repo_declined,
        cross_project=True,
        global_consent_path=global_consent,
    )
    assert res_declined.consent.allowed is False
    assert res_declined.status == "blocked"
    assert res_declined.exported_bytes == 0
    assert not target_declined.exists()

    # 3. Corrupt config -> fail closed, 0 bytes written
    repo_corrupt = tmp_path / "repo_corrupt"
    target_corrupt = tmp_path / "target_corrupt_ops"
    (repo_corrupt / ".ops").mkdir(parents=True)
    (repo_corrupt / ".ops" / "fractalpus.json").write_text("{not-valid-json", encoding="utf-8")
    res_corrupt = sync_worktree_ledgers(
        repo_corrupt / ".ops",
        target_corrupt,
        candidates=[candidate],
        repo_root=repo_corrupt,
        cross_project=True,
        global_consent_path=global_consent,
    )
    assert res_corrupt.consent.allowed is False
    assert res_corrupt.status == "blocked"
    assert res_corrupt.exported_bytes == 0
    assert not target_corrupt.exists()

    # 4. selected_peer_repos mismatch -> blocked; match -> allowed
    peer_ok = tmp_path / "peer_ok"
    peer_other = tmp_path / "peer_other"
    peer_ok.mkdir()
    peer_other.mkdir()
    repo_sel = tmp_path / "repo_sel"
    _write_consent_config(
        repo_sel,
        federation_block={
            "consent_state": "granted",
            "enabled": True,
            "scope": "selected_peer_repos",
            "allowed_peer_repos": [str(peer_ok)],
        },
    )
    gate_mismatch = check_meld_consent_gate(
        repo_sel,
        target_peer=peer_other,
        global_consent_path=global_consent,
        require_cross_project=True,
    )
    assert gate_mismatch.allowed is False

    target_sel_mismatch = tmp_path / "target_sel_mismatch_ops"
    res_mismatch = sync_worktree_ledgers(
        repo_sel / ".ops",
        target_sel_mismatch,
        candidates=[candidate],
        repo_root=repo_sel,
        target_peer=peer_other,
        cross_project=True,
        global_consent_path=global_consent,
    )
    assert res_mismatch.status == "blocked"
    assert res_mismatch.exported_bytes == 0
    assert not target_sel_mismatch.exists()

    res_match = sync_worktree_ledgers(
        repo_sel / ".ops",
        peer_ok / ".ops",
        candidates=[candidate],
        repo_root=repo_sel,
        target_peer=peer_ok,
        cross_project=True,
        global_consent_path=global_consent,
    )
    assert res_match.consent.allowed is True
    assert res_match.status == "ok"
    assert res_match.exported_bytes > 0
    assert (peer_ok / ".ops" / MELD_LEDGER_FILENAME).is_file()

    # 5. all_local_repos granted -> allowed
    repo_all = tmp_path / "repo_all"
    target_all = tmp_path / "target_all_ops"
    _write_consent_config(
        repo_all,
        federation_block={
            "consent_state": "granted",
            "enabled": True,
            "scope": "all_local_repos",
        },
    )
    res_all = sync_worktree_ledgers(
        repo_all / ".ops",
        target_all,
        candidates=[candidate],
        repo_root=repo_all,
        cross_project=True,
        global_consent_path=global_consent,
    )
    assert res_all.consent.allowed is True
    assert res_all.status == "ok"
    assert (target_all / MELD_LEDGER_FILENAME).is_file()


def test_meld_privacy_reject_and_scrub_for_secrets_and_local_paths(tmp_path: Path) -> None:
    secrets_map = {
        "api": _synthetic_api_key(),
        "gh": _synthetic_gh_token(),
        "pem": _synthetic_pem_header(),
        "win": _synthetic_win_path(),
        "lin": _synthetic_linux_path(),
    }

    for label, secret_val in secrets_map.items():
        payload = {"note": f"sample {label}: {secret_val}"}
        rejected, violations = scan_and_scrub_patch(payload, mode="reject")
        assert rejected is None, f"expected reject for {label}"
        assert len(violations) >= 1
        assert all(secret_val not in v for v in violations)

        scrubbed, scrub_violations = scan_and_scrub_patch(payload, mode="scrub")
        assert len(scrub_violations) >= 1
        assert scrubbed is not None, f"expected scrubbed payload for {label}"
        assert secret_val not in json.dumps(scrubbed)
        assert scrubbed != payload

    # Also verify ledger never persists raw secret under reject mode
    ledger_path = tmp_path / MELD_LEDGER_FILENAME
    raw_secret = _synthetic_api_key()
    cand = MeldCandidate(
        key="leak.attempt",
        value={"msg": f"leaked {raw_secret}"},
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("8" * 32),
        receipts=("rs1",),
    )
    cls_rej = apply_meld_candidate_atomic(ledger_path, cand, privacy_mode="reject")
    assert cls_rej.outcome in {MeldOutcome.REJECT_REGRESSION, MeldOutcome.HOLD_NEEDS_EVIDENCE}
    assert len(cls_rej.privacy_violations) >= 1
    if ledger_path.exists():
        assert raw_secret not in ledger_path.read_text(encoding="utf-8")

    # Under scrub mode, if admitted, raw secret must not be present anywhere in ledger JSON
    apply_meld_candidate_atomic(ledger_path, cand, privacy_mode="scrub")
    if ledger_path.exists():
        assert raw_secret not in ledger_path.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# C. CLI Drop-In Cell
# ---------------------------------------------------------------------------


def test_cli_discovery_returns_meld_sync_command_spec() -> None:
    spec = get_command_spec("meld-sync")
    assert isinstance(spec, CommandSpec)
    assert spec.name == "meld-sync"
    assert callable(spec.register_parser)
    assert callable(spec.handler)


def test_cli_classify_json_exit_codes_and_decision_schemas(tmp_path: Path) -> None:
    ledger_path = tmp_path / MELD_LEDGER_FILENAME
    seed = MeldCandidate(
        key="cli.key",
        value="stable",
        version=2,
        confidence=0.9,
        provenance_digest="sha256:" + ("a" * 32),
        receipts=("cli-seed",),
    )
    apply_meld_candidate_atomic(ledger_path, seed)

    novel_file = _write_json(
        tmp_path / "novel.json",
        {
            "key": "cli.novel",
            "value": "hello",
            "version": 1,
            "confidence": 0.9,
            "provenance_digest": "sha256:" + ("b" * 32),
            "receipts": ["cli-1"],
        },
    )
    rc, payload, _ = _run_meld_cli(["classify", "--candidate-file", str(novel_file), "--ledger", str(ledger_path), "--json"])
    assert rc == 0
    assert payload["counts"]["FAST_ACCEPT"] == 1
    _assert_valid_decision_pair(payload["decision_contract"], payload["decision_effect"])

    conflict_file = _write_json(
        tmp_path / "conflict.json",
        {
            "key": "cli.key",
            "value": "divergent",
            "version": 3,
            "confidence": 0.95,
            "provenance_digest": "sha256:" + ("c" * 32),
            "receipts": ["cli-2"],
        },
    )
    rc_c, payload_c, _ = _run_meld_cli(
        ["classify", "--candidate-file", str(conflict_file), "--ledger", str(ledger_path), "--json"]
    )
    assert rc_c == 1
    assert payload_c["counts"]["QUARANTINE_CONFLICT"] == 1

    stale_file = _write_json(
        tmp_path / "stale.json",
        {
            "key": "cli.key",
            "value": "stable",
            "version": 1,
            "confidence": 0.9,
            "provenance_digest": "sha256:" + ("d" * 32),
            "receipts": ["cli-3"],
        },
    )
    rc_s, payload_s, _ = _run_meld_cli(
        ["classify", "--candidate-file", str(stale_file), "--ledger", str(ledger_path), "--json"]
    )
    assert rc_s == 1
    assert payload_s["counts"]["REJECT_REGRESSION"] == 1

    hold_file = _write_json(
        tmp_path / "hold.json",
        {"key": "cli.unproven", "value": "x", "version": 1, "confidence": 0.9},
    )
    rc_h, payload_h, _ = _run_meld_cli(
        ["classify", "--candidate-file", str(hold_file), "--ledger", str(ledger_path), "--json"]
    )
    assert rc_h == 1
    assert payload_h["counts"]["HOLD_NEEDS_EVIDENCE"] == 1


def test_cli_repair_plan_json_with_cones_and_atomic_broadcast(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    base_py = tmp_path / "base.py"
    head_py = tmp_path / "head.py"
    base_py.write_text("def compute(x: int) -> int:\n    return x\n", encoding="utf-8")
    head_py.write_text("def compute(x: int, factor: float) -> int:\n    return int(x * factor)\n", encoding="utf-8")

    wt_dir = tmp_path / "wt-cone-1"
    wt_dir.mkdir()
    cones_file = _write_json(
        tmp_path / "cones.json",
        [
            {
                "worktree_id": "wt-cone-1",
                "worktree_path": str(wt_dir),
                "touched_files": ["caller.py"],
                "imported_symbols": ["compute"],
                "call_sites": {"compute": ["caller.py:5"]},
            }
        ],
    )
    key = _synthetic_signing_key()
    env_var = "FRACTALPUS_TEST_MTPO_KEY"
    monkeypatch.setenv(env_var, key)

    rc, payload, _ = _run_meld_cli(
        [
            "repair-plan",
            "--base-file",
            str(base_py),
            "--head-file",
            str(head_py),
            "--module-path",
            "pkg/compute.py",
            "--cones-file",
            str(cones_file),
            "--broadcast",
            "--signing-key-env",
            env_var,
            "--json",
        ]
    )
    assert rc == 0
    assert len(payload["drifts"]) >= 1
    assert len(payload["cone_matches"]) == 1
    assert len(payload["notices"]) == 1
    assert len(payload["broadcasted_paths"]) == 1
    _assert_valid_decision_pair(payload["decision_contract"], payload["decision_effect"])

    broadcast_path = Path(payload["broadcasted_paths"][0])
    assert broadcast_path.is_file()
    stored_notice = json.loads(broadcast_path.read_text(encoding="utf-8"))
    assert verify_advisory_notice(stored_notice, signing_key=key) is True


def test_cli_sync_worktrees_cross_project_consent_gate(tmp_path: Path) -> None:
    global_consent = tmp_path / "global_consent.json"
    _write_json(global_consent, {"federation": {"consent_state": "unasked"}})
    cand_file = _write_json(
        tmp_path / "cands.json",
        [
            {
                "key": "cli.fed",
                "value": "synced",
                "version": 1,
                "confidence": 0.9,
                "provenance_digest": "sha256:" + ("e" * 32),
                "receipts": ["rc1"],
            }
        ],
    )

    repo_unasked = tmp_path / "repo_u"
    target_u = tmp_path / "target_u_ops"
    repo_unasked.mkdir()
    rc_u, payload_u, _ = _run_meld_cli(
        [
            "sync-worktrees",
            "--source-ops",
            str(repo_unasked / ".ops"),
            "--target-ops",
            str(target_u),
            "--candidates-file",
            str(cand_file),
            "--cross-project",
            "--repo-root",
            str(repo_unasked),
            "--global-consent-path",
            str(global_consent),
            "--json",
        ]
    )
    assert rc_u == 1
    assert payload_u["status"] == "blocked"
    assert payload_u["exported_bytes"] == 0
    assert not target_u.exists()

    repo_granted = tmp_path / "repo_g"
    target_g = tmp_path / "target_g_ops"
    _write_consent_config(
        repo_granted,
        federation_block={
            "consent_state": "granted",
            "enabled": True,
            "scope": "all_local_repos",
        },
    )
    rc_g, payload_g, _ = _run_meld_cli(
        [
            "sync-worktrees",
            "--source-ops",
            str(repo_granted / ".ops"),
            "--target-ops",
            str(target_g),
            "--candidates-file",
            str(cand_file),
            "--cross-project",
            "--repo-root",
            str(repo_granted),
            "--global-consent-path",
            str(global_consent),
            "--json",
        ]
    )
    assert rc_g == 0
    assert payload_g["status"] == "ok"
    assert payload_g["exported_bytes"] > 0
    assert (target_g / MELD_LEDGER_FILENAME).is_file()


def test_cli_sync_worktrees_quarantine_preserves_both_entries(tmp_path: Path) -> None:
    source_ops = tmp_path / "src_ops"
    target_ops = tmp_path / "dst_ops"
    target_ops.mkdir()
    apply_meld_candidate_atomic(
        target_ops / MELD_LEDGER_FILENAME,
        MeldCandidate(
            key="policy.mode",
            value="strict",
            version=1,
            confidence=0.9,
            provenance_digest="sha256:" + ("1" * 32),
            receipts=("dst-1",),
            source_id="dst",
        ),
    )
    cand_file = _write_json(
        tmp_path / "clash_cands.json",
        [
            {
                "key": "policy.mode",
                "value": "permissive",
                "version": 2,
                "confidence": 0.95,
                "provenance_digest": "sha256:" + ("2" * 32),
                "receipts": ["src-1"],
                "source_id": "src",
            }
        ],
    )

    rc, payload, _ = _run_meld_cli(
        [
            "sync-worktrees",
            "--source-ops",
            str(source_ops),
            "--target-ops",
            str(target_ops),
            "--candidates-file",
            str(cand_file),
            "--json",
        ]
    )
    assert rc == 1
    assert payload["status"] == "quarantined"
    assert payload["quarantine_count"] == 1
    _assert_valid_decision_pair(payload["decision_contract"], payload["decision_effect"])

    ledger = read_meld_ledger(target_ops / MELD_LEDGER_FILENAME)
    assert ledger["entries"]["policy.mode"]["value"] == "strict"
    assert len(ledger["quarantine"]) == 1
    assert ledger["quarantine"][0]["existing"]["value"] == "strict"
    assert ledger["quarantine"][0]["incoming"]["value"] == "permissive"


# ---------------------------------------------------------------------------
# D. Hardening Regression Tests (Astra P0/P1/P2)
# ---------------------------------------------------------------------------


def test_meld_corrupt_and_malformed_ledger_fail_closed_byte_identical(tmp_path: Path) -> None:
    cand = MeldCandidate(
        key="safe.key",
        value="ok",
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("9" * 32),
        receipts=("rc-safe",),
    )
    bad_payloads = [
        b"{not-valid-json",
        json.dumps(
            {
                "schema_version": "MeldKnowledgeLedgerV1",
                "revision": 0,
                "entries": [],
                "quarantine": [],
                "history": [],
            }
        ).encode("utf-8"),
        json.dumps(
            {
                "schema_version": "MeldKnowledgeLedgerV1",
                "revision": True,
                "entries": {},
                "quarantine": [],
                "history": [],
            }
        ).encode("utf-8"),
        json.dumps(
            {
                "schema_version": "MeldKnowledgeLedgerV1",
                "revision": 0,
                "entries": {},
                "quarantine": {},
                "history": [],
            }
        ).encode("utf-8"),
        json.dumps(
            {
                "schema_version": "WrongSchemaV99",
                "revision": 0,
                "entries": {},
                "quarantine": [],
                "history": [],
            }
        ).encode("utf-8"),
    ]
    for idx, raw in enumerate(bad_payloads):
        ledger_path = tmp_path / f"bad_ledger_{idx}.json"
        ledger_path.write_bytes(raw)
        with pytest.raises(ValueError):
            apply_meld_candidate_atomic(ledger_path, cand)
        assert ledger_path.read_bytes() == raw

    # Corrupt source ledger must also fail closed in sync_worktree_ledgers
    corrupt_src_ops = tmp_path / "corrupt_src_ops"
    corrupt_src_ops.mkdir()
    src_ledger = corrupt_src_ops / MELD_LEDGER_FILENAME
    src_raw = b"{corrupt-source-ledger"
    src_ledger.write_bytes(src_raw)
    dst_ops = tmp_path / "dst_after_corrupt_src"
    with pytest.raises(ValueError):
        sync_worktree_ledgers(corrupt_src_ops, dst_ops)
    assert src_ledger.read_bytes() == src_raw
    assert not dst_ops.exists()


def test_meld_secret_in_candidate_key_never_persisted(tmp_path: Path) -> None:
    ledger_path = tmp_path / MELD_LEDGER_FILENAME
    secret_key = f"cfg.{_synthetic_api_key()}"
    cand = MeldCandidate(
        key=secret_key,
        value={"status": "clean"},
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("a" * 32),
        receipts=("r-key-leak",),
    )
    cls_rej = apply_meld_candidate_atomic(ledger_path, cand, privacy_mode="reject")
    assert cls_rej.outcome in {MeldOutcome.REJECT_REGRESSION, MeldOutcome.HOLD_NEEDS_EVIDENCE}
    assert cls_rej.privacy_violations
    assert secret_key not in cls_rej.candidate_key
    assert ledger_path.exists()
    persisted = ledger_path.read_text(encoding="utf-8")
    assert _synthetic_api_key() not in persisted
    assert "redacted:" in persisted

    cls_scrub = apply_meld_candidate_atomic(ledger_path, cand, privacy_mode="scrub")
    assert _synthetic_api_key() not in cls_scrub.candidate_key
    assert _synthetic_api_key() not in ledger_path.read_text(encoding="utf-8")


def test_meld_strict_semantic_merge_kind_and_metadata_conflicts(tmp_path: Path) -> None:
    ledger_path = tmp_path / MELD_LEDGER_FILENAME
    base = MeldCandidate(
        key="arch.item",
        value={"a": 1},
        kind="knowledge_capsule",
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("1" * 32),
        receipts=("r1",),
        metadata={"nested": {"tier": "gold"}},
        source_id="src-1",
    )
    assert apply_meld_candidate_atomic(ledger_path, base).outcome == MeldOutcome.FAST_ACCEPT

    kind_clash = MeldCandidate(
        key="arch.item",
        value={"b": 2},
        kind="policy_rule",
        version=2,
        confidence=0.95,
        provenance_digest="sha256:" + ("2" * 32),
        receipts=("r2",),
        source_id="src-2",
    )
    res_kind = apply_meld_candidate_atomic(ledger_path, kind_clash)
    assert res_kind.outcome == MeldOutcome.QUARANTINE_CONFLICT
    assert res_kind.conflict_record is not None
    assert res_kind.conflict_record["existing"]["kind"] == "knowledge_capsule"
    assert res_kind.conflict_record["incoming"]["kind"] == "policy_rule"

    meta_clash = MeldCandidate(
        key="arch.item",
        value={"c": 3},
        kind="knowledge_capsule",
        version=2,
        confidence=0.95,
        provenance_digest="sha256:" + ("3" * 32),
        receipts=("r3",),
        metadata={"nested": {"tier": "bronze"}},
        source_id="src-3",
    )
    res_meta = apply_meld_candidate_atomic(ledger_path, meta_clash)
    assert res_meta.outcome == MeldOutcome.QUARANTINE_CONFLICT
    ledger = read_meld_ledger(ledger_path)
    assert ledger["entries"]["arch.item"]["kind"] == "knowledge_capsule"
    assert ledger["entries"]["arch.item"]["metadata"]["nested"]["tier"] == "gold"


def test_meld_ledger_forwarding_preserves_provenance_digests_and_sources(tmp_path: Path) -> None:
    src_ops = tmp_path / "fwd_src_ops"
    dst_ops = tmp_path / "fwd_dst_ops"
    d1 = "sha256:" + ("1" * 32)
    d2 = "sha256:" + ("2" * 32)

    assert (
        apply_meld_candidate_atomic(
            src_ops / MELD_LEDGER_FILENAME,
            MeldCandidate(
                key="fwd.fact",
                value={"k1": "v1"},
                version=1,
                confidence=0.8,
                provenance_digest=d1,
                receipts=("rec-1",),
                source_id="wt-one",
            ),
        ).outcome
        == MeldOutcome.FAST_ACCEPT
    )
    assert (
        apply_meld_candidate_atomic(
            src_ops / MELD_LEDGER_FILENAME,
            MeldCandidate(
                key="fwd.fact",
                value={"k2": "v2"},
                version=2,
                confidence=0.9,
                provenance_digest=d2,
                receipts=("rec-2",),
                source_id="wt-two",
            ),
        ).outcome
        == MeldOutcome.SEMANTIC_MERGE
    )

    sync_res = sync_worktree_ledgers(src_ops, dst_ops)
    assert sync_res.status == "ok"
    dst_entry = read_meld_ledger(dst_ops / MELD_LEDGER_FILENAME)["entries"]["fwd.fact"]
    assert {d1, d2}.issubset(set(dst_entry.get("provenance_digests", ())))
    assert {"wt-one", "wt-two"}.issubset(set(dst_entry.get("sources", ())))


def test_meld_cross_repo_git_consent_auto_enforced(tmp_path: Path) -> None:
    global_consent = tmp_path / "global_consent.json"
    _write_json(global_consent, {"federation": {"consent_state": "unasked"}})

    repo_a = tmp_path / "repo_a"
    repo_b = tmp_path / "repo_b"
    (repo_a / ".git").mkdir(parents=True)
    (repo_b / ".git").mkdir(parents=True)

    cand = MeldCandidate(
        key="cross.git",
        value="should_block",
        version=1,
        confidence=0.9,
        provenance_digest="sha256:" + ("b" * 32),
        receipts=("rg-1",),
    )
    res = sync_worktree_ledgers(
        repo_a / ".ops",
        repo_b / ".ops",
        candidates=[cand],
        cross_project=False,
        global_consent_path=global_consent,
    )
    assert res.consent.allowed is False
    assert res.status == "blocked"
    assert res.exported_bytes == 0
    assert not (repo_b / ".ops").exists()


def test_mtpo_detects_kind_async_and_explicit_init_breaking_changes() -> None:
    kind_drifts = diff_interface_signatures(
        "def f(a: int, b: str) -> None:\n    pass\n",
        "def f(a: int, *, b: str) -> None:\n    pass\n",
        module_path="pkg/kind.py",
    )
    assert any(
        d.severity == DriftSeverity.BREAKING and d.details.get("change") == "kind_changed"
        for d in kind_drifts
    )

    async_drifts = diff_interface_signatures(
        "def fetch(x: int) -> str:\n    return ''\n",
        "async def fetch(x: int) -> str:\n    return ''\n",
        module_path="pkg/async_mod.py",
    )
    assert any(
        d.severity == DriftSeverity.BREAKING and d.details.get("change") == "async_changed"
        for d in async_drifts
    )

    init_drifts = diff_interface_signatures(
        "class Service:\n    pass\n",
        "class Service:\n    def __init__(self, endpoint: str) -> None:\n        pass\n",
        module_path="pkg/svc.py",
    )
    assert any(
        d.severity == DriftSeverity.BREAKING and "Service.__init__" in d.symbol_name
        for d in init_drifts
    )


def test_mtpo_broadcast_rejects_tampered_unauthenticated_and_inbox_escape(tmp_path: Path) -> None:
    drifts = diff_interface_signatures(
        "def ping(host: str) -> bool:\n    return True\n",
        "def ping(host: str, port: int) -> bool:\n    return True\n",
        module_path="pkg/net.py",
    )
    wt_dir = tmp_path / "wt-sec"
    wt_dir.mkdir()
    matches = localize_conflict_cone(
        drifts,
        [WorktreeCone(worktree_id="wt-sec", worktree_path=str(wt_dir), imported_symbols=("ping",))],
    )
    key = _synthetic_signing_key()
    notice = build_advisory_notice(matches[0], drifts, module_path="pkg/net.py", signing_key=key)

    with pytest.raises(ValueError):
        broadcast_advisory_notices([notice], signing_key=None, require_authenticated=True)

    tampered = type(notice)(**{**notice.__dict__, "module_path": "pkg/tampered.py"})
    with pytest.raises(ValueError):
        broadcast_advisory_notices([tampered], signing_key=key)

    with pytest.raises(ValueError):
        broadcast_advisory_notices([notice], inbox_rel="../escape_dir", signing_key=key)


def test_mtpo_verification_gates_incomplete_and_skipped_status() -> None:
    upstream = "def run(x: int) -> int:\n    return x\n"
    downstream = "def run(x: int, y: str) -> int:\n    return x\n"
    drifts = diff_interface_signatures(upstream, downstream, module_path="pkg/run.py")
    plan = synthesize_repair_plan(drifts, module_path="pkg/run.py", test_paths=("tests/test_run.py",))

    res = run_repair_verification_gates(plan, downstream, reference_source=None, execute_pytest=False)
    assert res["passed"] is False
    assert res["complete"] is False
    assert res["all_gates_executed"] is False
    by_kind = {g["kind"]: g for g in res["gates"]}
    assert by_kind["signature_compat"]["status"] == "incomplete"
    assert by_kind["pytest_targeted"]["status"] == "skipped"
    assert by_kind["pytest_targeted"]["executed"] is False
    assert by_kind["pytest_targeted"]["passed"] is None


def test_mtpo_cone_attribution_binds_symbol_specific_files_and_drifts(tmp_path: Path) -> None:
    upstream = (
        "def alpha(x: int) -> int:\n    return x\n\n"
        "def beta(y: str) -> str:\n    return y\n"
    )
    downstream = (
        "def alpha(x: int, z: bool) -> int:\n    return x\n\n"
        "def beta(y: str, w: float) -> str:\n    return y\n"
    )
    drifts = diff_interface_signatures(upstream, downstream, module_path="pkg/pair.py")
    matches = localize_conflict_cone(
        drifts,
        [
            WorktreeCone(
                worktree_id="wt-both",
                worktree_path=str(tmp_path / "wt-both"),
                call_sites={
                    "alpha": ("app/alpha_caller.py:10",),
                    "beta": ("app/beta_caller.py:20",),
                },
            )
        ],
    )
    plan = synthesize_repair_plan(drifts, matches, module_path="pkg/pair.py")
    call_steps = [s for s in plan.steps if s.action_kind == "call_site_update"]
    alpha_steps = [s for s in call_steps if s.target_symbol == "alpha"]
    beta_steps = [s for s in call_steps if s.target_symbol == "beta"]

    assert alpha_steps and all(s.target_file == "app/alpha_caller.py:10" for s in alpha_steps)
    assert beta_steps and all(s.target_file == "app/beta_caller.py:20" for s in beta_steps)
    alpha_drift_ids = {d.drift_id for d in drifts if d.symbol_name == "alpha"}
    beta_drift_ids = {d.drift_id for d in drifts if d.symbol_name == "beta"}
    assert {s.drift_id for s in alpha_steps}.issubset(alpha_drift_ids)
    assert {s.drift_id for s in beta_steps}.issubset(beta_drift_ids)


def test_cli_classify_sequential_contradiction_quarantines_in_memory(tmp_path: Path) -> None:
    batch_file = _write_json(
        tmp_path / "seq_clash.json",
        [
            {
                "key": "seq.new_key",
                "value": "first",
                "version": 1,
                "confidence": 0.9,
                "provenance_digest": "sha256:" + ("a" * 32),
                "receipts": ["seq-1"],
            },
            {
                "key": "seq.new_key",
                "value": "second",
                "version": 2,
                "confidence": 0.95,
                "provenance_digest": "sha256:" + ("b" * 32),
                "receipts": ["seq-2"],
            },
        ],
    )
    rc, payload, _ = _run_meld_cli(["classify", "--candidate-file", str(batch_file), "--json"])
    assert rc == 1
    assert payload["counts"]["FAST_ACCEPT"] == 1
    assert payload["counts"]["QUARANTINE_CONFLICT"] == 1


def test_cli_invalid_min_confidence_and_unauthenticated_broadcast_exit_2(tmp_path: Path) -> None:
    cand_file = _write_json(
        tmp_path / "one.json",
        {
            "key": "cli.ok",
            "value": "v",
            "version": 1,
            "confidence": 0.9,
            "provenance_digest": "sha256:" + ("c" * 32),
            "receipts": ["r-ok"],
        },
    )
    for bad_conf in ("nan", "1.5"):
        rc, _, _ = _run_meld_cli(
            ["classify", "--candidate-file", str(cand_file), "--min-confidence", bad_conf, "--json"]
        )
        assert rc == 2

    base_py = tmp_path / "b.py"
    head_py = tmp_path / "h.py"
    base_py.write_text("def f(x: int) -> int:\n    return x\n", encoding="utf-8")
    head_py.write_text("def f(x: int, y: int) -> int:\n    return x\n", encoding="utf-8")
    rc_b, _, _ = _run_meld_cli(
        [
            "repair-plan",
            "--base-file",
            str(base_py),
            "--head-file",
            str(head_py),
            "--broadcast",
            "--json",
        ]
    )
    assert rc_b == 2
