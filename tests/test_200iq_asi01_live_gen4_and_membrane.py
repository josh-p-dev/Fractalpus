"""Behavioral tests for #200IQ-ASI01 live Gen-4 runner, bus membrane, and CLI.

Covers:
1. ``fractalpus.crucible_gen4.live_llm_368_v2_runner``
2. ``fractalpus.bus_cells.slim_membrane_pipeline_cell``
3. ``fractalpus.commands.crucible_gen4_live_cmd``

Zero network calls; all OpenRouter/Jev calls use injected fakes or dry-run mode.
"""

from __future__ import annotations

from concurrent.futures import ThreadPoolExecutor
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any
from urllib import error as urllib_error

import pytest

from fractalpus.budget.ledger import (
    DEFAULT_DAILY_EMBEDDED_LLM_SCOPE,
    DEFAULT_DAILY_JEV_SCOPE,
    BudgetLedger,
)
from fractalpus.bus_cells.slim_membrane_pipeline_cell import (
    DEFAULT_CONSUMER_ID,
    MAX_MEMBRANE_BYTES,
    ORGAN_ID,
    SlimBriefPipelineResult,
    SlimMembraneBusPipeline,
    prepare_slim_worker_brief,
)
from fractalpus.commands import discover_commands
from fractalpus.comms.sale_dala_auction import BoardMessage
from fractalpus.crucible_gen4.live_llm_368_v2_runner import (
    DEFAULT_JEV_MODEL,
    DEFAULT_LIVE_RECEIPT_PATH,
    DEFAULT_OPENROUTER_MODEL,
    LIVE_RECEIPT_SCHEMA_VERSION,
    HoldoutGateError,
    _call_openrouter_with_retries,
    _extract_jev_branch_score,
    extract_python_code,
    load_receipt,
    main as runner_main,
    run_368_v2_live,
    sanitize_receipt_for_public,
    score_candidate_code,
)
from fractalpus.crucible_gen4.slim_tablet_bon_solver import (
    CausalScar,
    CrucibleV2Harness,
    HOLDOUT_V2_SEAL_SHA256,
    final_holdout_v2,
)
from fractalpus.intel.openrouter_client import IntelResult
from fractalpus.octopus_ledger.emitter import (
    LEDGER_FILENAME,
    PROVENANCE_DRY_RUN,
    PROVENANCE_LIVE,
    PROVENANCE_SYNTHETIC,
)

REQUIRED_RECEIPT_KEYS = {
    "schema_version",
    "mode",
    "live",
    "partial_smoke",
    "provenance",
    "seal_sha256",
    "model",
    "jev_model",
    "native_binary_available",
    "train_v2_passed",
    "e_value_gen4_vs_g0",
    "threshold",
    "clusters_evaluated",
    "arms",
    "contrasts",
    "canary_wipe",
    "budget_summary",
    "jev_summary",
    "native_cascade_summary",
    "decision_contract",
    "decision_effect",
    "per_cluster_summary",
}


class _ClusterAwareFakeOpenRouter:
    """Deterministic fake OpenRouter client routing solutions by cluster prompt.

    Records every call so tests can verify ``max_tokens=None`` and strict
    G0-vs-Gen4 prompt separation without mocking internal runner helpers.
    """

    def __init__(
        self,
        clusters: list[Any],
        *,
        gen4_solves: bool = True,
        g0_solves: bool = False,
        fallback_code: str = "def broken(*args, **kwargs):\n    return None\n",
    ) -> None:
        self._clusters = list(clusters)
        self._gen4_solves = gen4_solves
        self._g0_solves = g0_solves
        self._fallback_code = fallback_code
        self.calls: list[dict[str, Any]] = []
        self.total_requests = 0
        self.total_input_tokens = 0
        self.total_output_tokens = 0
        self.total_spent_usd = 0.0

    def _match_cluster(self, prompt: str, system: str) -> Any | None:
        haystack = f"{system}\n{prompt}"
        for cluster in self._clusters:
            if cluster.task_prompt and cluster.task_prompt in haystack:
                return cluster
        for cluster in self._clusters:
            if cluster.entry_point in haystack or cluster.cluster_id in haystack:
                return cluster
        return None

    def _is_gen4_call(self, prompt: str, system: str) -> bool:
        haystack = f"{system}\n{prompt}"
        return (
            "[TABLET" in haystack
            or "[SCARS]" in haystack
            or "branch" in haystack.lower()
            or "strategy" in haystack.lower()
            or "causal scar" in haystack.lower()
        )

    def ask_text(
        self,
        prompt: str,
        *,
        system: str | None = None,
        model: str | None = None,
        max_tokens: int | None = None,
        temperature: float = 0.2,
        **kwargs: Any,
    ) -> IntelResult:
        sys_text = system or ""
        is_gen4 = self._is_gen4_call(prompt, sys_text)
        cluster = self._match_cluster(prompt, sys_text)
        self.calls.append(
            {
                "prompt": prompt,
                "system": sys_text,
                "model": model,
                "max_tokens": max_tokens,
                "temperature": temperature,
                "is_gen4": is_gen4,
                "cluster_id": cluster.cluster_id if cluster is not None else None,
                "kwargs": dict(kwargs),
            }
        )
        self.total_requests += 1
        self.total_input_tokens += 120
        self.total_output_tokens += 80
        self.total_spent_usd += 0.0001

        if cluster is None:
            code = self._fallback_code
        elif is_gen4:
            code = cluster.canonical_solution if self._gen4_solves else cluster.naive_solution
        else:
            code = cluster.canonical_solution if self._g0_solves else cluster.naive_solution

        return IntelResult(
            ok=True,
            text=f"```python\n{code}\n```",
            model=model or DEFAULT_OPENROUTER_MODEL,
            input_tokens=120,
            output_tokens=80,
            estimated_cost_usd=0.0001,
            latency_ms=1.5,
        )


def _noop_jev_pack(state: Any, questions: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
    """Fake hosted-Jev responder ensuring zero real network calls in pytest."""
    return {
        "status": "ok",
        "answered_model": DEFAULT_JEV_MODEL,
        "answer": {q.get("id", f"q{idx}"): 0.9 for idx, q in enumerate(questions)},
        "input_tokens": 20,
        "output_tokens": 0,
    }


def _valid_live_train_receipt_payload(cluster_count: int) -> dict[str, Any]:
    return {
        "schema_version": LIVE_RECEIPT_SCHEMA_VERSION,
        "mode": "train_v2",
        "live": True,
        "provenance": PROVENANCE_LIVE,
        "seal_sha256": HOLDOUT_V2_SEAL_SHA256,
        "partial_smoke": False,
        "budget_exhausted": False,
        "train_v2_passed": True,
        "e_value_gen4_vs_g0": 32.0,
        "clusters_evaluated": cluster_count,
        "completed_pairs": cluster_count,
    }


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [
        json.loads(line)
        for line in path.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]


# ---------------------------------------------------------------------------
# 1. live_llm_368_v2_runner tests
# ---------------------------------------------------------------------------


def test_extract_python_code_variants() -> None:
    py_fenced = "Here is code:\n```python\ndef add(a, b):\n    return a + b\n```\nDone."
    assert extract_python_code(py_fenced) == "def add(a, b):\n    return a + b"

    generic_fenced = "Solution:\n```\ndef mul(a, b):\n    return a * b\n```"
    assert extract_python_code(generic_fenced) == "def mul(a, b):\n    return a * b"

    # Prefers explicit python fence when a generic fence appears earlier.
    mixed = "```\nnot code\n```\n```python\ndef ok():\n    return 1\n```"
    assert extract_python_code(mixed) == "def ok():\n    return 1"

    raw = "  def inc(x):\n    return x + 1  \n"
    assert extract_python_code(raw) == "def inc(x):\n    return x + 1"


def test_score_candidate_code_valid_failing_and_unsafe_ast() -> None:
    cases = [((2, 3), 5), ((-1, 4), 3), ((0, 0), 0)]
    valid = "def add(a, b):\n    return a + b\n"
    partial = "def add(a, b):\n    return 5 if a == 2 else 0\n"
    wrong = "def add(a, b):\n    return a - b - 1\n"
    unsafe_import = "import os\ndef add(a, b):\n    return a + b\n"
    unsafe_eval = "def add(a, b):\n    return eval('a + b')\n"

    assert score_candidate_code(valid, "add", cases) == pytest.approx(1.0)
    assert 0.0 < score_candidate_code(partial, "add", cases) < 1.0
    assert score_candidate_code(wrong, "add", cases) == pytest.approx(0.0)
    assert score_candidate_code(unsafe_import, "add", cases) == pytest.approx(0.0)
    assert score_candidate_code(unsafe_eval, "add", cases) == pytest.approx(0.0)


def test_sanitize_receipt_for_public_strips_secrets_and_home_paths() -> None:
    fake_sk = "sk" + "-testsecretkey1234567890"
    fake_bearer = "tok" + "_supersecret_abcdef12345"
    fake_win_prefix = "C:" + "\\Us" + "ers\\alice"
    fake_linux_prefix = "/ho" + "me/alice"
    fake_mac_prefix = "/Us" + "ers/alice"
    dirty = {
        "api_key_note": f"leaked {fake_sk}",
        "auth": f"Authorization: Bearer {fake_bearer}",
        "nested": [
            {"win": f"{fake_win_prefix}\\project\\file.py"},
            {"posix": f"{fake_linux_prefix}/work/receipt.json"},
            {"mac": f"{fake_mac_prefix}/dev/repo"},
        ],
        "count": 12,
        "flag": True,
    }
    clean = sanitize_receipt_for_public(dirty)
    blob = json.dumps(clean)

    assert fake_sk not in blob
    assert fake_bearer not in blob
    assert fake_linux_prefix not in blob
    assert fake_mac_prefix not in blob
    assert ("Us" + "ers\\alice") not in blob
    assert ("Us" + "ers\\\\alice") not in blob
    assert clean["count"] == 12
    assert clean["flag"] is True


def test_runner_dry_run_produces_dry_run_provenance_and_valid_receipt(tmp_path: Path) -> None:
    receipt_path = tmp_path / "train_dry_receipt.json"
    ops_dir = tmp_path / "ops"

    receipt = run_368_v2_live(
        mode="train_v2",
        live=False,
        receipt_path=receipt_path,
        ops_dir=ops_dir,
        max_clusters=2,
        write_receipt=True,
    )

    assert receipt["schema_version"] == LIVE_RECEIPT_SCHEMA_VERSION
    assert REQUIRED_RECEIPT_KEYS.issubset(receipt.keys())
    assert receipt["mode"] == "train_v2"
    assert receipt["live"] is False
    assert receipt["provenance"] == PROVENANCE_DRY_RUN
    assert receipt["provenance"] != PROVENANCE_LIVE
    assert receipt["partial_smoke"] is True
    assert receipt["train_v2_passed"] is False
    assert receipt["clusters_evaluated"] == 2
    assert receipt["jev_model"] == DEFAULT_JEV_MODEL
    assert receipt["canary_wipe"]["passed"] is True
    assert isinstance(DEFAULT_LIVE_RECEIPT_PATH, Path)

    loaded = load_receipt(receipt_path)
    assert loaded is not None
    assert loaded["provenance"] == PROVENANCE_DRY_RUN
    assert loaded["schema_version"] == LIVE_RECEIPT_SCHEMA_VERSION


def test_runner_injected_client_is_synthetic_passes_max_tokens_none_and_separates_arms(
    tmp_path: Path,
) -> None:
    clusters = list(CrucibleV2Harness().train_view())
    fake_client = _ClusterAwareFakeOpenRouter(clusters, gen4_solves=True, g0_solves=False)
    receipt_path = tmp_path / "train_synth.json"
    ops_dir = tmp_path / "ops"
    ledger = BudgetLedger(ops_dir / "budget.sqlite")

    receipt = run_368_v2_live(
        mode="train_v2",
        live=True,
        receipt_path=receipt_path,
        ops_dir=ops_dir,
        k_branches=4,
        max_steps=2,
        budget_usd=1.25,
        openrouter_client=fake_client,
        jev_ask_pack_fn=_noop_jev_pack,
        budget_ledger=ledger,
        write_receipt=True,
    )

    assert receipt["provenance"] == PROVENANCE_SYNTHETIC
    assert receipt["provenance"] != PROVENANCE_LIVE
    assert receipt["clusters_evaluated"] == 12
    assert receipt["partial_smoke"] is False
    assert receipt["e_value_gen4_vs_g0"] >= 20.0
    assert receipt["train_v2_passed"] is True
    assert receipt["canary_wipe"]["passed"] is True

    # Every OpenRouter request must pass max_tokens=None (never silently truncated).
    assert len(fake_client.calls) > 0
    assert all(call["max_tokens"] is None for call in fake_client.calls)

    # G0 calls must NOT contain tablet/scar membrane blocks; Gen4 calls MUST.
    g0_calls = [c for c in fake_client.calls if not c["is_gen4"]]
    gen4_calls = [c for c in fake_client.calls if c["is_gen4"]]
    assert len(g0_calls) == len(clusters)
    assert len(gen4_calls) >= len(clusters)
    for call in g0_calls:
        combined = f"{call['system']}\n{call['prompt']}"
        assert "[TABLET" not in combined
        assert "[SCARS]" not in combined

    # BudgetLedger caps must have been applied for both embedded LLM and Jev scopes.
    cap_map = ledger.list_scope_caps()
    assert isinstance(cap_map, dict)
    assert cap_map[DEFAULT_DAILY_EMBEDDED_LLM_SCOPE][0] == pytest.approx(1.25)
    assert cap_map[DEFAULT_DAILY_JEV_SCOPE][0] == pytest.approx(1.25)
    assert receipt["budget_summary"]["budget_usd_cap"] == pytest.approx(1.25)
    assert receipt["budget_summary"]["scope_caps"][DEFAULT_DAILY_EMBEDDED_LLM_SCOPE]["cap_usd"] == pytest.approx(1.25)
    assert receipt["budget_summary"]["scope_caps"][DEFAULT_DAILY_JEV_SCOPE]["cap_usd"] == pytest.approx(1.25)

    # Per-cluster summary must preserve disjoint oracle split evidence.
    per_cluster = receipt["per_cluster_summary"]
    assert len(per_cluster) == len(clusters)
    for entry in per_cluster:
        assert entry["selection_cases"] >= 1
        assert entry["final_eval_cases"] >= 1


def test_runner_live_without_key_or_injected_client_fails_closed(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("OPENROUTER_API_KEY_FILE", raising=False)
    monkeypatch.setattr(
        "fractalpus.intel.openrouter_client.resolve_openrouter_key",
        lambda *args, **kwargs: None,
    )
    monkeypatch.setattr(
        "fractalpus.crucible_gen4.live_llm_368_v2_runner.resolve_openrouter_key",
        lambda *args, **kwargs: None,
        raising=False,
    )

    with pytest.raises(RuntimeError):
        run_368_v2_live(
            mode="train_v2",
            live=True,
            receipt_path=tmp_path / "should_not_exist.json",
            ops_dir=tmp_path / "ops",
            openrouter_client=None,
            write_receipt=False,
        )


def test_runner_partial_smoke_never_passes_train_gate(tmp_path: Path) -> None:
    clusters = list(CrucibleV2Harness().train_view())
    fake_client = _ClusterAwareFakeOpenRouter(clusters, gen4_solves=True, g0_solves=False)

    receipt = run_368_v2_live(
        mode="train_v2",
        live=True,
        max_clusters=2,
        openrouter_client=fake_client,
        jev_ask_pack_fn=_noop_jev_pack,
        receipt_path=tmp_path / "smoke.json",
        ops_dir=tmp_path / "ops",
        write_receipt=True,
    )

    assert receipt["clusters_evaluated"] == 2
    assert receipt["partial_smoke"] is True
    assert receipt["train_v2_passed"] is False


def test_runner_jev_s1_wire_types_and_fail_open_degradation(tmp_path: Path) -> None:
    clusters = list(CrucibleV2Harness().train_view())
    fake_client = _ClusterAwareFakeOpenRouter(clusters, gen4_solves=True, g0_solves=False)
    seen_wire_types: set[str] = set()
    jev_invocations = 0

    def _ok_jev_pack(state: Any, questions: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        nonlocal jev_invocations
        jev_invocations += 1
        for q in questions:
            seen_wire_types.add(str(q.get("type", "")))
        return {
            "status": "ok",
            "answered_model": DEFAULT_JEV_MODEL,
            "answer": {q.get("id", f"q{idx}"): 0.9 for idx, q in enumerate(questions)},
            "input_tokens": 40,
            "output_tokens": 0,
        }

    ok_receipt = run_368_v2_live(
        mode="train_v2",
        live=True,
        max_clusters=2,
        k_branches=2,
        openrouter_client=fake_client,
        jev_ask_pack_fn=_ok_jev_pack,
        ops_dir=tmp_path / "ops_ok",
        write_receipt=False,
    )

    assert jev_invocations > 0
    assert "json" not in seen_wire_types
    assert seen_wire_types.issubset({"noul", "choice", "score"})
    assert ok_receipt["jev_summary"]["jev_calls"] > 0
    assert ok_receipt["jev_summary"]["jev_ok_calls"] > 0
    assert ok_receipt["jev_summary"]["jev_degraded_calls"] == 0

    def _failing_jev_pack(state: Any, questions: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        raise TimeoutError("hosted jev unreachable in unit test")

    degraded_receipt = run_368_v2_live(
        mode="train_v2",
        live=True,
        max_clusters=1,
        k_branches=2,
        openrouter_client=fake_client,
        jev_ask_pack_fn=_failing_jev_pack,
        ops_dir=tmp_path / "ops_deg",
        write_receipt=False,
    )

    assert degraded_receipt["jev_summary"]["jev_calls"] > 0
    assert degraded_receipt["jev_summary"]["jev_degraded_calls"] > 0


@pytest.mark.parametrize(
    "bad_train_patch",
    [
        {"partial_smoke": True},
        {"live": False},
        {"provenance": PROVENANCE_SYNTHETIC},
        {"budget_exhausted": True},
        {"completed_pairs": 11},
        {"seal_sha256": "0" * 64},
        {"schema_version": "gen4.live_receipt.v0"},
        {"train_v2_passed": False},
        {"e_value_gen4_vs_g0": 19.9},
        {"mode": "holdout_v2"},
    ],
)
def test_holdout_gate_fails_closed_on_invalid_train_receipt(
    tmp_path: Path, bad_train_patch: dict[str, Any]
) -> None:
    train_path = tmp_path / "train.json"
    base_train = _valid_live_train_receipt_payload(len(list(CrucibleV2Harness().train_view())))
    base_train["e_value_gen4_vs_g0"] = 25.0
    base_train.update(bad_train_patch)
    train_path.write_text(json.dumps(base_train), encoding="utf-8")

    with pytest.raises(HoldoutGateError):
        run_368_v2_live(
            mode="holdout_v2",
            live=True,
            expected_seal=HOLDOUT_V2_SEAL_SHA256,
            train_receipt_path=train_path,
            receipt_path=tmp_path / "holdout.json",
            ops_dir=tmp_path / "ops",
            jev_ask_pack_fn=_noop_jev_pack,
            write_receipt=False,
        )


def test_holdout_gate_fails_closed_on_bad_seal_missing_train_and_burn_guard(
    tmp_path: Path,
) -> None:
    valid_train = tmp_path / "train.json"
    valid_train.write_text(
        json.dumps(_valid_live_train_receipt_payload(len(list(CrucibleV2Harness().train_view())))),
        encoding="utf-8",
    )

    # (a) Missing / mismatched seal
    for bad_seal in (None, "", "0" * 64):
        with pytest.raises(HoldoutGateError):
            run_368_v2_live(
                mode="holdout_v2",
                live=True,
                expected_seal=bad_seal,
                train_receipt_path=valid_train,
                receipt_path=tmp_path / "holdout.json",
                jev_ask_pack_fn=_noop_jev_pack,
                write_receipt=False,
            )

    # (b) Missing train receipt
    with pytest.raises(HoldoutGateError):
        run_368_v2_live(
            mode="holdout_v2",
            live=True,
            expected_seal=HOLDOUT_V2_SEAL_SHA256,
            train_receipt_path=tmp_path / "missing_train.json",
            receipt_path=tmp_path / "holdout.json",
            jev_ask_pack_fn=_noop_jev_pack,
            write_receipt=False,
        )

    # (c) max_clusters is forbidden on holdout_v2
    with pytest.raises((HoldoutGateError, ValueError)):
        run_368_v2_live(
            mode="holdout_v2",
            live=True,
            max_clusters=2,
            expected_seal=HOLDOUT_V2_SEAL_SHA256,
            train_receipt_path=valid_train,
            receipt_path=tmp_path / "partial_holdout.json",
            jev_ask_pack_fn=_noop_jev_pack,
            write_receipt=False,
        )

    # (d) Single-use holdout burn guard
    burned_holdout = tmp_path / "burned_holdout.json"
    burned_holdout.write_text(
        json.dumps(
            {
                "schema_version": LIVE_RECEIPT_SCHEMA_VERSION,
                "mode": "holdout_v2",
                "live": True,
                "clusters_evaluated": len(list(CrucibleV2Harness().train_view())),
            }
        ),
        encoding="utf-8",
    )
    with pytest.raises(HoldoutGateError):
        run_368_v2_live(
            mode="holdout_v2",
            live=True,
            expected_seal=HOLDOUT_V2_SEAL_SHA256,
            train_receipt_path=valid_train,
            receipt_path=burned_holdout,
            jev_ask_pack_fn=_noop_jev_pack,
            write_receipt=False,
        )


def test_valid_gated_holdout_run_succeeds_and_synthetic_train_rejected(tmp_path: Path) -> None:
    train_clusters = list(CrucibleV2Harness().train_view())
    train_client = _ClusterAwareFakeOpenRouter(train_clusters, gen4_solves=True, g0_solves=False)
    synth_train_path = tmp_path / "synth_train_receipt.json"
    ops_dir = tmp_path / "ops"

    # Synthetic train_v2 receipt MUST NOT unlock holdout_v2.
    synth_train = run_368_v2_live(
        mode="train_v2",
        live=True,
        receipt_path=synth_train_path,
        ops_dir=ops_dir,
        openrouter_client=train_client,
        jev_ask_pack_fn=_noop_jev_pack,
        write_receipt=True,
    )
    assert synth_train["train_v2_passed"] is True
    assert synth_train["provenance"] == PROVENANCE_SYNTHETIC

    with pytest.raises(HoldoutGateError):
        run_368_v2_live(
            mode="holdout_v2",
            live=True,
            expected_seal=HOLDOUT_V2_SEAL_SHA256,
            train_receipt_path=synth_train_path,
            receipt_path=tmp_path / "blocked_holdout.json",
            burn_dir=tmp_path / "burn_blocked",
            ops_dir=ops_dir,
            openrouter_client=train_client,
            jev_ask_pack_fn=_noop_jev_pack,
            write_receipt=False,
        )

    # Verified live-provenance train receipt unlocks holdout_v2 (synthetic injected execution).
    live_train_path = tmp_path / "live_train_receipt.json"
    live_train_path.write_text(
        json.dumps(_valid_live_train_receipt_payload(len(train_clusters))),
        encoding="utf-8",
    )
    holdout_clusters = list(final_holdout_v2(HOLDOUT_V2_SEAL_SHA256))
    holdout_client = _ClusterAwareFakeOpenRouter(holdout_clusters, gen4_solves=True, g0_solves=False)
    holdout_path = tmp_path / "holdout_receipt.json"

    holdout_res = run_368_v2_live(
        mode="holdout_v2",
        live=True,
        expected_seal=HOLDOUT_V2_SEAL_SHA256,
        train_receipt_path=live_train_path,
        receipt_path=holdout_path,
        burn_dir=tmp_path / "burn_ok",
        ops_dir=ops_dir,
        openrouter_client=holdout_client,
        jev_ask_pack_fn=_noop_jev_pack,
        write_receipt=True,
    )

    assert holdout_res["mode"] == "holdout_v2"
    assert holdout_res["provenance"] == PROVENANCE_SYNTHETIC
    assert holdout_res["clusters_evaluated"] == len(holdout_clusters)
    assert holdout_res["seal_sha256"] == HOLDOUT_V2_SEAL_SHA256
    assert holdout_res["e_value_gen4_vs_g0"] >= 20.0
    assert holdout_res["canary_wipe"]["passed"] is True
    assert holdout_path.is_file()


def test_holdout_atomic_burn_lock_allows_only_one_concurrent_run(tmp_path: Path) -> None:
    train_clusters = list(CrucibleV2Harness().train_view())
    train_path = tmp_path / "live_train.json"
    train_path.write_text(
        json.dumps(_valid_live_train_receipt_payload(len(train_clusters))),
        encoding="utf-8",
    )
    holdout_clusters = list(final_holdout_v2(HOLDOUT_V2_SEAL_SHA256))
    burn_dir = tmp_path / "shared_burn"

    def _attempt(idx: int) -> str:
        client = _ClusterAwareFakeOpenRouter(holdout_clusters, gen4_solves=True, g0_solves=False)
        try:
            run_368_v2_live(
                mode="holdout_v2",
                live=True,
                expected_seal=HOLDOUT_V2_SEAL_SHA256,
                train_receipt_path=train_path,
                receipt_path=tmp_path / f"holdout_{idx}.json",
                burn_dir=burn_dir,
                ops_dir=tmp_path / f"ops_{idx}",
                openrouter_client=client,
                jev_ask_pack_fn=_noop_jev_pack,
                write_receipt=False,
            )
            return "ok"
        except HoldoutGateError:
            return "blocked"

    with ThreadPoolExecutor(max_workers=2) as pool:
        outcomes = sorted(pool.map(_attempt, [0, 1]))
    assert outcomes == ["blocked", "ok"]


def test_runner_budget_exhaustion_excludes_incomplete_pairs_and_fails_gate(tmp_path: Path) -> None:
    from fractalpus.budget.ledger import InsufficientBudgetError

    clusters = list(CrucibleV2Harness().train_view())
    ops_dir = tmp_path / "ops_exhausted"
    ledger = BudgetLedger(ops_dir / "budget.sqlite")
    call_counter = 0

    class _ExhaustsAfterFirstCluster:
        def ask_text(self, prompt: str, **kwargs: Any) -> IntelResult:
            nonlocal call_counter
            call_counter += 1
            if call_counter > 1:
                raise InsufficientBudgetError("daily_budget_exceeded mid-run")
            return IntelResult(
                ok=True,
                text="```python\ndef broken(*args, **kwargs):\n    return None\n```",
                model=DEFAULT_OPENROUTER_MODEL,
                input_tokens=10,
                output_tokens=10,
                estimated_cost_usd=0.0001,
            )

    receipt = run_368_v2_live(
        mode="train_v2",
        live=True,
        k_branches=1,
        max_steps=1,
        budget_ledger=ledger,
        openrouter_client=_ExhaustsAfterFirstCluster(),
        jev_ask_pack_fn=_noop_jev_pack,
        receipt_path=tmp_path / "exhausted.json",
        ops_dir=ops_dir,
        write_receipt=False,
    )
    assert receipt["budget_exhausted"] is True
    assert receipt["partial_smoke"] is True
    assert receipt["train_v2_passed"] is False
    assert receipt["completed_pairs"] < len(clusters)


def test_runner_dry_run_skips_providers_and_preserves_existing_caps(tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops_dry"
    ledger = BudgetLedger(ops_dir / "budget.sqlite")
    ledger.set_cap_usd(DEFAULT_DAILY_EMBEDDED_LLM_SCOPE, 9.5)
    or_called = False
    jev_called = False

    class _SpyClient:
        def ask_text(self, *args: Any, **kwargs: Any) -> IntelResult:
            nonlocal or_called
            or_called = True
            return IntelResult(ok=True, text="")

    def _spy_jev(state: Any, questions: list[dict[str, Any]], **kwargs: Any) -> dict[str, Any]:
        nonlocal jev_called
        jev_called = True
        return _noop_jev_pack(state, questions, **kwargs)

    receipt = run_368_v2_live(
        mode="train_v2",
        live=False,
        max_clusters=2,
        budget_usd=0.25,
        budget_ledger=ledger,
        openrouter_client=_SpyClient(),
        jev_ask_pack_fn=_spy_jev,
        receipt_path=tmp_path / "dry.json",
        ops_dir=ops_dir,
        write_receipt=False,
    )
    assert receipt["provenance"] == PROVENANCE_DRY_RUN
    assert or_called is False
    assert jev_called is False
    assert ledger.list_scope_caps()[DEFAULT_DAILY_EMBEDDED_LLM_SCOPE][0] == pytest.approx(9.5)


def test_runner_retry_after_over_max_defers_and_jev_score_is_monotonic() -> None:
    class _RateLimitedClient:
        def ask_text(self, *args: Any, **kwargs: Any) -> IntelResult:
            raise urllib_error.HTTPError(
                url="https://openrouter.example/v1/chat/completions",
                code=429,
                msg="Too Many Requests",
                hdrs={"Retry-After": "120"},
                fp=None,
            )

    res = _call_openrouter_with_retries(
        _RateLimitedClient(),
        prompt="hello",
        system="sys",
        model=DEFAULT_OPENROUTER_MODEL,
        temperature=0.0,
        max_attempts=2,
    )
    assert res["ok"] is False
    assert "rate_limit_deferred" in str(res["error"])
    assert "120.0s" in str(res["error"])

    scores = [
        _extract_jev_branch_score({"candidate_quality": v})
        for v in (0.0, 0.99, 1.0, 1.01, 2.0)
    ]
    assert all(s is not None for s in scores)
    assert scores[0] < scores[1] < scores[2] < scores[3] < scores[4]
    assert scores[-1] == pytest.approx(1.0)


def test_runner_main_dry_run_no_write_json(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    rc = runner_main(
        [
            "--mode",
            "train_v2",
            "--max-clusters",
            "2",
            "--ops-dir",
            str(tmp_path / "ops"),
            "--no-write",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["mode"] == "train_v2"
    assert payload["provenance"] == PROVENANCE_DRY_RUN
    assert payload["partial_smoke"] is True


# ---------------------------------------------------------------------------
# 2. slim_membrane_pipeline_cell tests
# ---------------------------------------------------------------------------


def test_membrane_pipeline_enforces_4096_utf8_bytes_on_huge_multibyte_input() -> None:
    huge_emoji_brief = ("🚀🔥日本語テスト-alpha " * 3000) + "\nEND_MARKER"
    assert len(huge_emoji_brief.encode("utf-8")) > 50_000

    res = prepare_slim_worker_brief(
        huge_emoji_brief,
        task_header="Verify UTF-8 safe arrival membrane",
        runtime_transcript=("trace_id=abc123\n" + "diagnostic line 🎯 " * 400),
        emit_telemetry=False,
    )

    assert isinstance(res, SlimBriefPipelineResult)
    encoded = res.prepared_brief.encode("utf-8")
    assert len(encoded) <= MAX_MEMBRANE_BYTES == 16384
    assert res.after_bytes == len(encoded)
    assert res.before_bytes > res.after_bytes
    assert res.bytes_saved == res.before_bytes - res.after_bytes
    assert encoded.decode("utf-8") == res.prepared_brief


@pytest.mark.parametrize("bad_max", [0, 63, 16385, 32768, True, False])
def test_membrane_pipeline_validates_max_bytes_bounds(bad_max: Any) -> None:
    with pytest.raises((ValueError, TypeError)):
        SlimMembraneBusPipeline(max_bytes=bad_max)


def test_membrane_pipeline_retains_top_three_causal_scars_by_priority() -> None:
    scars = [
        CausalScar("low-1", "minor typo note", severity=0.1, recency=0.1, relevance=0.1),
        CausalScar("top-a", "division by zero in parser", severity=1.0, recency=0.9, relevance=1.0),
        CausalScar("low-2", "stale formatting warning", severity=0.2, recency=0.2, relevance=0.1),
        CausalScar("top-b", "missing holdout seal verification", severity=0.95, recency=0.85, relevance=0.9),
        CausalScar("top-c", "utf8 truncation split emoji", severity=0.9, recency=0.8, relevance=0.85),
        CausalScar("mid-1", "unused variable warning", severity=0.4, recency=0.3, relevance=0.3),
    ]

    res = prepare_slim_worker_brief(
        "Implement fix carefully.",
        causal_scars=scars,
        emit_telemetry=False,
    )

    assert "top-a" in res.prepared_brief
    assert "top-b" in res.prepared_brief
    assert "top-c" in res.prepared_brief
    assert "low-1" not in res.prepared_brief
    assert "low-2" not in res.prepared_brief
    assert "mid-1" not in res.prepared_brief
    assert res.membrane_summary["scars_considered"] == 6
    assert len(res.membrane_summary["scars_retained"]) == 3


def test_membrane_pipeline_dala_filters_chatter_and_preserves_exempt_kinds() -> None:
    messages = [
        BoardMessage("m1", "w1", "CHATTER", "lgtm sounds good +1"),
        BoardMessage("m2", "w2", "CHATTER", "ack agreed got it"),
        BoardMessage("m3", "w3", "BLOCKED", "Blocked on missing migration table schema."),
        BoardMessage("m4", "w4", "CONTRACT_CHANGE", "API field renamed from id to task_id."),
        BoardMessage("m5", "w5", "SECURITY_P0", "Detected leaked token pattern in fixture."),
        BoardMessage("m6", "w6", "DONE", "Leaf task completed with green pytest."),
    ]

    res = prepare_slim_worker_brief(
        "Coordinate wave tasks.",
        board_messages=messages,
        awake_readers=6,
        emit_telemetry=False,
    )

    assert res.dala_summary["suppressed_count"] >= 2
    assert set(res.dala_summary["exempt_kinds_preserved"]) >= {
        "BLOCKED",
        "CONTRACT_CHANGE",
        "SECURITY_P0",
        "DONE",
    }
    assert "Blocked on missing migration table schema." in res.prepared_brief
    assert "API field renamed from id to task_id." in res.prepared_brief
    assert "Detected leaked token pattern in fixture." in res.prepared_brief
    assert "Leaf task completed with green pytest." in res.prepared_brief
    assert "lgtm sounds good" not in res.prepared_brief.lower()


def test_membrane_pipeline_lossless_handoff_preserves_all_anchors_within_budget() -> None:
    filler = "\n".join(
        f"[INFO] heartbeat ok tick={i} archival filler text" for i in range(400)
    )
    transcript = (
        f"{filler}\n"
        "Founder ruling: keep unlimited parallelism and fail closed on holdout.\n"
        "Session UUID: 550e8400-e29b-41d4-a716-446655440000\n"
        "Commit SHA: a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2\n"
        "Tracked PR #368 and issue #42.\n"
        "Modified fractalpus/bus_cells/slim_membrane_pipeline_cell.py\n"
        "pytest finished with exit_code=0\n"
        "Caveat: still uncertain whether remote latency spikes under 429 load.\n"
    )

    t0 = time.perf_counter()
    res = prepare_slim_worker_brief(
        "Resume work using handoff anchors.",
        handoff_payload=transcript,
        emit_telemetry=False,
    )
    wall_ms = (time.perf_counter() - t0) * 1000.0

    assert res.after_bytes <= MAX_MEMBRANE_BYTES
    assert res.elapsed_ms < 500.0
    assert wall_ms < 2000.0
    assert res.within_500ms_budget is True
    assert res.handoff_summary["lossless_anchors_verified"] is True
    assert "550e8400-e29b-41d4-a716-446655440000" in res.prepared_brief
    assert "a1b2c3d4e5f6a1b2c3d4e5f6a1b2c3d4e5f6a1b2" in res.prepared_brief
    assert "#368" in res.prepared_brief
    assert "exit_code=0" in res.prepared_brief


def test_membrane_pipeline_handles_budget_overflow_without_crashing() -> None:
    anchors_heavy = "\n".join(
        f"Founder ruling #{i}: UUID 550e8400-e29b-41d4-a716-{i:012d} "
        f"file fractalpus/module_{i:02d}/cell_{i:02d}.py exit_code={i}"
        for i in range(40)
    )

    res = prepare_slim_worker_brief(
        "Tiny membrane stress test.",
        handoff_payload=anchors_heavy,
        max_bytes=256,
        emit_telemetry=False,
    )

    assert res.after_bytes <= 256
    assert len(res.prepared_brief.encode("utf-8")) <= 256
    assert res.handoff_summary["budget_overflow"] is True


def test_membrane_pipeline_validates_max_scars_and_malformed_board_entries() -> None:
    with pytest.raises(ValueError):
        SlimMembraneBusPipeline(max_scars=13)

    with pytest.raises(ValueError):
        prepare_slim_worker_brief(
            "bad board",
            board_messages=["not-a-message"],  # type: ignore[list-item]
            emit_telemetry=False,
        )

    with pytest.raises(ValueError):
        prepare_slim_worker_brief(
            "missing sender",
            board_messages=[{"message_id": "m1", "envelope_kind": "BLOCKED", "content": "x"}],
            emit_telemetry=False,
        )


def test_membrane_pipeline_exempt_fairness_and_honest_lossy_anchors() -> None:
    huge_done = "done details " * 400  # > 5000 chars
    res = prepare_slim_worker_brief(
        "Handle critical alerts first.",
        board_messages=[
            BoardMessage("d1", "w1", "DONE", huge_done),
            BoardMessage("s1", "w2", "SECURITY_P0", "Rotate exposed credential."),
            BoardMessage("b1", "w3", "BLOCKED", "Schema migration locked."),
        ],
        max_bytes=512,
        emit_telemetry=False,
    )
    assert res.after_bytes <= 512
    assert "SECURITY_P0" in res.dala_summary["exempt_kinds_delivered"]
    assert "Rotate exposed credential." in res.prepared_brief
    assert isinstance(res.dala_summary["exempt_kinds_dropped"], list)

    # Mandatory anchors beat optional non-exempt board chatter.
    optional_msgs = [
        BoardMessage(f"f{i}", f"w{i}", "FINDING", f"optional telemetry note {i} " + ("detail " * 20))
        for i in range(15)
    ]
    anchor_transcript = (
        "Founder ruling: keep unlimited parallelism.\n"
        "Session UUID: 550e8400-e29b-41d4-a716-446655440000\n"
        "pytest exit_code=0\n"
    )
    res_anchors = prepare_slim_worker_brief(
        "Prioritize anchors over optional board traffic.",
        board_messages=optional_msgs,
        handoff_payload=anchor_transcript,
        max_bytes=1024,
        emit_telemetry=False,
    )
    assert res_anchors.handoff_summary["lossless_anchors_verified"] is True
    assert "550e8400-e29b-41d4-a716-446655440000" in res_anchors.prepared_brief

    # Lossy anchor delivery must report INVOKED / changed=False honestly.
    many_uuids = "\n".join(
        f"UUID 550e8400-e29b-41d4-a716-{i:012d}" for i in range(50)
    )
    res_lossy = prepare_slim_worker_brief(
        "Tiny budget forces lossy anchors.",
        handoff_payload=many_uuids,
        max_bytes=256,
        emit_telemetry=False,
    )
    assert res_lossy.after_bytes <= 256
    assert res_lossy.handoff_summary["lossless_anchors_verified"] is False
    assert res_lossy.decision_effect["claimed_state"] == "INVOKED"
    assert res_lossy.decision_effect["behavioral_delta"]["changed"] is False


def test_membrane_pipeline_emits_decision_effect_effective_and_invoked(tmp_path: Path) -> None:
    ops_eff = tmp_path / "ops_eff"
    res_eff = prepare_slim_worker_brief(
        "trim me\n" + ("[INFO] verbose noise line\n" * 60),
        board_messages=[BoardMessage("c1", "w1", "CHATTER", "lgtm +1")],
        ops_dir=ops_eff,
        emit_telemetry=True,
        provenance=PROVENANCE_SYNTHETIC,
    )
    assert res_eff.decision_contract["schema_version"] == "DecisionContractV1"
    assert res_eff.decision_contract["producer_id"] == ORGAN_ID
    assert res_eff.decision_contract["identified_consumer"] == DEFAULT_CONSUMER_ID
    assert res_eff.decision_effect["schema_version"] == "DecisionEffectV1"
    assert res_eff.decision_effect["claimed_state"] == "EFFECTIVE"
    assert res_eff.decision_effect["behavioral_delta"]["changed"] is True

    eff_events = _read_jsonl(ops_eff / LEDGER_FILENAME)
    assert len(eff_events) == 1
    assert eff_events[0]["organ_id"] == ORGAN_ID

    ops_inv = tmp_path / "ops_inv"
    res_inv = prepare_slim_worker_brief(
        "[TASK]\nShort clean brief.",
        ops_dir=ops_inv,
        emit_telemetry=True,
        provenance=PROVENANCE_SYNTHETIC,
    )
    assert res_inv.decision_effect["claimed_state"] == "INVOKED"
    assert res_inv.decision_effect["behavioral_delta"]["changed"] is False

    ops_silent = tmp_path / "ops_silent"
    prepare_slim_worker_brief(
        "No telemetry emission.",
        ops_dir=ops_silent,
        emit_telemetry=False,
    )
    assert not (ops_silent / LEDGER_FILENAME).exists()


# ---------------------------------------------------------------------------
# 3. crucible_gen4_live_cmd CLI tests
# ---------------------------------------------------------------------------


def _run_cli(*args: str) -> subprocess.CompletedProcess[str]:
    repo_root = Path(__file__).resolve().parents[1]
    env = os.environ.copy()
    existing_pp = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = str(repo_root) if not existing_pp else f"{repo_root}{os.pathsep}{existing_pp}"
    return subprocess.run(
        [sys.executable, "-m", "fractalpus.cli", *args],
        cwd=str(repo_root),
        env=env,
        capture_output=True,
        text=True,
        check=False,
    )


def test_cli_auto_discovers_crucible_gen4_live_command() -> None:
    registry = discover_commands(reload=True)
    assert "crucible-gen4-live" in registry
    assert registry["crucible-gen4-live"].name == "crucible-gen4-live"


def test_cli_status_missing_and_existing_receipt(tmp_path: Path) -> None:
    receipt_path = tmp_path / "live_receipt.json"

    missing = _run_cli("crucible-gen4-live", "status", "--receipt-path", str(receipt_path), "--json")
    assert missing.returncode == 0
    missing_payload = json.loads(missing.stdout)
    assert missing_payload["receipt_exists"] is False
    assert missing_payload["receipt"] is None

    run_368_v2_live(
        mode="train_v2",
        live=False,
        max_clusters=1,
        receipt_path=receipt_path,
        ops_dir=tmp_path / "ops",
        write_receipt=True,
    )
    present = _run_cli("crucible-gen4-live", "status", "--receipt-path", str(receipt_path), "--json")
    assert present.returncode == 0
    present_payload = json.loads(present.stdout)
    assert present_payload["receipt_exists"] is True
    assert present_payload["receipt"]["mode"] == "train_v2"


def test_cli_run_train_dry_run_and_holdout_bad_seal(tmp_path: Path) -> None:
    receipt_path = tmp_path / "cli_train.json"
    train = _run_cli(
        "crucible-gen4-live",
        "run-train",
        "--max-clusters",
        "2",
        "--receipt-path",
        str(receipt_path),
        "--json",
    )
    assert train.returncode == 0
    train_payload = json.loads(train.stdout)
    assert train_payload["mode"] == "train_v2"
    assert train_payload["provenance"] == PROVENANCE_DRY_RUN
    assert train_payload["partial_smoke"] is True
    assert receipt_path.is_file()

    bad_holdout = _run_cli(
        "crucible-gen4-live",
        "run-holdout",
        "--expected-seal",
        "bad",
        "--train-receipt",
        str(receipt_path),
        "--receipt-path",
        str(tmp_path / "cli_holdout.json"),
        "--json",
    )
    assert bad_holdout.returncode == 2
    err_payload = json.loads(bad_holdout.stdout or bad_holdout.stderr)
    assert "error" in err_payload


def test_cli_compress_brief_enforces_membrane_and_keeps_exempt_messages(tmp_path: Path) -> None:
    scars_file = tmp_path / "scars.json"
    board_file = tmp_path / "board.json"
    scars_file.write_text(
        json.dumps(
            [
                {"scar_id": "s-low", "summary": "low priority note", "severity": 0.1, "relevance": 0.1, "recency": 0.1},
                {"scar_id": "s-hi1", "summary": "critical invariant break", "severity": 1.0, "relevance": 1.0, "recency": 0.9},
                {"scar_id": "s-hi2", "summary": "missing seal check", "severity": 0.95, "relevance": 0.9, "recency": 0.8},
                {"scar_id": "s-hi3", "summary": "utf8 boundary bug", "severity": 0.9, "relevance": 0.85, "recency": 0.8},
            ]
        ),
        encoding="utf-8",
    )
    board_file.write_text(
        json.dumps(
            [
                {"message_id": "b1", "sender_id": "w1", "envelope_kind": "CHATTER", "content": "lgtm sounds good"},
                {"message_id": "b2", "sender_id": "w2", "envelope_kind": "SECURITY_P0", "content": "Rotate key immediately."},
            ]
        ),
        encoding="utf-8",
    )

    proc = _run_cli(
        "crucible-gen4-live",
        "compress-brief",
        "--brief-text",
        "Brief body " + ("filler " * 800),
        "--scars-json",
        str(scars_file),
        "--board-json",
        str(board_file),
        "--max-bytes",
        "4096",
        "--awake-readers",
        "4",
        "--json",
    )
    assert proc.returncode == 0
    payload = json.loads(proc.stdout)
    assert payload["after_bytes"] <= 4096
    assert "Rotate key immediately." in payload["prepared_brief"]
    assert "s-hi1" in payload["prepared_brief"]
    assert "s-low" not in payload["prepared_brief"]
    assert payload["decision_contract"]["identified_consumer"] == "fractalpus.commands.crucible_gen4_live_cmd"

    # Malformed board JSON exits 2 cleanly with JSON error.
    bad_board = tmp_path / "bad_board.json"
    bad_board.write_text(json.dumps([{"message_id": "only-id"}]), encoding="utf-8")
    bad_proc = _run_cli(
        "crucible-gen4-live",
        "compress-brief",
        "--brief-text",
        "hello",
        "--board-json",
        str(bad_board),
        "--json",
    )
    assert bad_proc.returncode == 2
    bad_payload = json.loads(bad_proc.stdout or bad_proc.stderr)
    assert "error" in bad_payload
