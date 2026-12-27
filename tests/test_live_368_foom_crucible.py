"""Offline behavioral and adversarial pytest suite for #368 live FOOM crucible.

Covers JSON extraction, spoiler-free tablets, five-arm crossover execution
(train exploratory vs sealed holdout confirmatory), holdout firewall, fail-closed
canary and USD spend guards, privacy scrubbing, CLI offline/preflight modes,
and standalone/no-invented-caps static invariants.

ZERO network calls. ZERO USD spent.
"""

from __future__ import annotations

import ast
import json
from pathlib import Path
import re
import subprocess
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
# The standalone pytest entry point does not add the checkout to sys.path.
sys.path.insert(0, str(REPO_ROOT))

from benchmarks.rev56_foom_crucible import live_arm_executor as lae
from benchmarks.rev56_foom_crucible import runner
from benchmarks.rev56_foom_crucible.live_arm_executor import (
    ARRIVAL_TABLET_C5,
    DEFAULT_BEST_OF_N,
    DEFAULT_BUDGET_TOKENS_PER_CLUSTER,
    DEFAULT_DISCOVERY_TOKENS,
    DEFAULT_DISCOVERY_USD,
    DEFAULT_JEV_MODEL,
    DEFAULT_LLM_MODEL,
    DOMAIN_TABLETS,
    PILLARS,
    BloodCheckResult,
    BudgetExceededError,
    JevCheckResult,
    LLMResponse,
    LiveArmClients,
    SpendGuard,
    build_arm_prompt,
    extract_outputs_json,
    run_blood_reflex,
    run_live_crucible,
    score_outputs,
)
from benchmarks.rev56_foom_crucible.split_seal import (
    HOLDOUT_SEAL_SHA256,
    HoldoutLeakError,
    final_holdout,
    train_view,
)
from benchmarks.rev56_foom_crucible.support.lost_civ_canary import (
    CanaryAuditResult,
    CanaryLeak,
    CanaryLeakError,
)
from scripts.run_live_368_foom_crucible import main as cli_main, scrub_privacy

CLI_SCRIPT = REPO_ROOT / "scripts" / "run_live_368_foom_crucible.py"
EXECUTOR_FILE = (
    REPO_ROOT / "benchmarks" / "rev56_foom_crucible" / "live_arm_executor.py"
)

_WRONG_OUTPUT = {"outputs": ["__wrong_sentinel__"]}
_REPAIR_CUES = (
    "__wrong_sentinel__",
    "previous attempt",
    "repair pass",
    "feedback",
    "critique",
    "revise",
    "verifier",
    "blood",
    "jev",
    "try again",
)
_LEAKED_ROW_KEYS = frozenset({"challenge", "expected", "outputs", "oracle"})
_INVENTED_CAP_RE = re.compile(
    r"\b(?:HARD_CAP_|MAX_TABS|MAX_WORKERS|clamp_\w*_concurrency)"
)


def _extract_prompts(args: tuple[Any, ...], kwargs: dict[str, Any]) -> tuple[str, str]:
    """Extract (system_prompt, user_prompt) matching live_arm_executor calling convention."""
    system_prompt = str(kwargs.get("system", kwargs.get("system_prompt", "")))
    user_prompt = str(kwargs.get("user_prompt", kwargs.get("user", "")))
    if not user_prompt and len(args) >= 1 and isinstance(args[0], str):
        user_prompt = args[0]
    return system_prompt, user_prompt


def _build_task_lookup(view: Any) -> list[tuple[str, str, dict[str, Any]]]:
    """Return list of (cluster_id, task_text, expected_dict) for a ClusterView."""
    entries: list[tuple[str, str, dict[str, Any]]] = []
    for cid in sorted(view.cluster_ids):
        spec = view.spec(cid)
        challenge, expected = runner._task(spec)
        entries.append((cid, challenge["task"], expected))
    # Match longest task string first to avoid substring collisions.
    entries.sort(key=lambda item: len(item[1]), reverse=True)
    return entries


def _has_repair_cue(combined_prompt: str, task_text: str) -> bool:
    stripped = combined_prompt.replace(task_text, "").lower()
    return any(cue in stripped for cue in _REPAIR_CUES)


def _has_forbidden_keys(obj: Any, forbidden: frozenset[str]) -> list[str]:
    found: list[str] = []
    if isinstance(obj, dict):
        for key, value in obj.items():
            if key in forbidden:
                found.append(key)
            found.extend(_has_forbidden_keys(value, forbidden))
    elif isinstance(obj, (list, tuple)):
        for item in obj:
            found.extend(_has_forbidden_keys(item, forbidden))
    return found


def _make_llm_response(
    text: str,
    *,
    prompt_tokens: int = 10,
    completion_tokens: int = 20,
    cost_usd: float = 0.0001,
    latency_ms: float = 12.5,
    model: str = DEFAULT_LLM_MODEL,
) -> LLMResponse:
    return LLMResponse(
        text=text,
        prompt_tokens=prompt_tokens,
        completion_tokens=completion_tokens,
        total_tokens=prompt_tokens + completion_tokens,
        cost_usd=cost_usd,
        latency_ms=latency_ms,
        model=model,
        provider="openrouter",
    )


def _make_crossover_clients(
    view: Any,
    *,
    tablet_single_pass_ids: frozenset[str],
    repair_no_tablet_pass_ids: frozenset[str],
    best_of_n_second_pass_ids: frozenset[str],
    repair_tablet_pass_all: bool = True,
    tokens_per_call: tuple[int, int] = (10, 20),
    cost_per_llm_usd: float = 0.0001,
) -> tuple[LiveArmClients, dict[str, int]]:
    lookup = _build_task_lookup(view)
    tablet_marker = ARRIVAL_TABLET_C5.strip().splitlines()[0][:40]
    no_tablet_initial_calls: dict[str, int] = {}
    counts = {"llm": 0, "jev": 0, "blood": 0}

    def match_task(combined: str) -> tuple[str, str, dict[str, Any]]:
        for cid, task_text, expected in lookup:
            if task_text in combined:
                return cid, task_text, expected
        raise AssertionError("Mock LLM could not identify cluster task in prompt")

    def call_llm(*args: Any, **kwargs: Any) -> LLMResponse:
        counts["llm"] += 1
        system_prompt, user_prompt = _extract_prompts(args, kwargs)
        combined = f"{system_prompt}\n{user_prompt}"
        cid, task_text, expected = match_task(combined)
        has_tablet = tablet_marker in combined
        is_repair = _has_repair_cue(combined, task_text)

        if has_tablet and is_repair:
            payload = expected if repair_tablet_pass_all else _WRONG_OUTPUT
        elif has_tablet and not is_repair:
            payload = expected if cid in tablet_single_pass_ids else _WRONG_OUTPUT
        elif not has_tablet and is_repair:
            payload = expected if cid in repair_no_tablet_pass_ids else _WRONG_OUTPUT
        else:
            idx = no_tablet_initial_calls.get(cid, 0)
            no_tablet_initial_calls[cid] = idx + 1
            # Call 0 = Arm A, Call 1 = Arm D initial, Call 2 = Arm E attempt 1,
            # Call 3 = Arm E attempt 2.
            if idx == 3 and cid in best_of_n_second_pass_ids:
                payload = expected
            else:
                payload = _WRONG_OUTPUT

        prompt_tok, completion_tok = tokens_per_call
        return _make_llm_response(
            json.dumps(payload, allow_nan=False),
            prompt_tokens=prompt_tok,
            completion_tokens=completion_tok,
            cost_usd=cost_per_llm_usd,
            latency_ms=10.0,
            model=str(kwargs.get("model", DEFAULT_LLM_MODEL)),
        )

    def call_jev(*args: Any, **kwargs: Any) -> JevCheckResult:
        counts["jev"] += 1
        # Signal failure whenever the sentinel wrong output is present so B/D repair.
        blob = f"{args!r} {kwargs!r}"
        ok = "__wrong_sentinel__" not in blob
        return JevCheckResult(
            ok=ok,
            confidence=0.95 if ok else 0.1,
            verdict="accept" if ok else "revise",
            latency_ms=5.0,
            model=DEFAULT_JEV_MODEL,
        )

    def call_blood(*args: Any, **kwargs: Any) -> BloodCheckResult:
        counts["blood"] += 1
        blob = f"{args!r} {kwargs!r}"
        ok = "__wrong_sentinel__" not in blob
        return BloodCheckResult(
            ok=ok,
            checks_passed=3 if ok else 0,
            latency_ms=2.0,
            details="" if ok else "sentinel mismatch",
        )

    return LiveArmClients(call_llm=call_llm, call_jev=call_jev, call_blood=call_blood), counts


def _make_holdout_ideal_clients(
    view: Any,
    *,
    failing_initial_tokens: tuple[int, int] = (60, 60),
    repair_tokens: tuple[int, int] = (10, 10),
) -> LiveArmClients:
    """Idealized mock where B & D pass 12/12 via repair and A/C/E fail 0/12.

    Defaults model verbose failing single-shot calls vs concise repaired passes
    so credited token savings are strictly positive net of discovery cost.
    """
    lookup = _build_task_lookup(view)

    def match_task(combined: str) -> tuple[str, str, dict[str, Any]]:
        for cid, task_text, expected in lookup:
            if task_text in combined:
                return cid, task_text, expected
        raise AssertionError("Mock holdout LLM could not identify cluster task")

    def call_llm(*args: Any, **kwargs: Any) -> LLMResponse:
        system_prompt, user_prompt = _extract_prompts(args, kwargs)
        combined = f"{system_prompt}\n{user_prompt}"
        _cid, task_text, expected = match_task(combined)
        is_repair = _has_repair_cue(combined, task_text)
        payload = expected if is_repair else _WRONG_OUTPUT
        pt, ct = repair_tokens if is_repair else failing_initial_tokens
        return _make_llm_response(
            json.dumps(payload, allow_nan=False),
            prompt_tokens=pt,
            completion_tokens=ct,
            cost_usd=0.0001,
            latency_ms=5.0,
        )

    def call_jev(*args: Any, **kwargs: Any) -> JevCheckResult:
        ok = "__wrong_sentinel__" not in f"{args!r} {kwargs!r}"
        return JevCheckResult(
            ok=ok,
            confidence=0.99 if ok else 0.05,
            verdict="accept" if ok else "revise",
            latency_ms=2.0,
            model=DEFAULT_JEV_MODEL,
        )

    def call_blood(*args: Any, **kwargs: Any) -> BloodCheckResult:
        ok = "__wrong_sentinel__" not in f"{args!r} {kwargs!r}"
        return BloodCheckResult(
            ok=ok,
            checks_passed=3 if ok else 0,
            latency_ms=1.0,
            details="" if ok else "needs repair",
        )

    return LiveArmClients(call_llm=call_llm, call_jev=call_jev, call_blood=call_blood)


def test_defaults_and_constants_exported():
    assert isinstance(DEFAULT_LLM_MODEL, str) and DEFAULT_LLM_MODEL
    assert isinstance(DEFAULT_JEV_MODEL, str) and DEFAULT_JEV_MODEL
    assert isinstance(DEFAULT_BEST_OF_N, int) and DEFAULT_BEST_OF_N >= 2
    assert isinstance(DEFAULT_DISCOVERY_TOKENS, int) and DEFAULT_DISCOVERY_TOKENS > 0
    assert isinstance(DEFAULT_DISCOVERY_USD, (int, float)) and DEFAULT_DISCOVERY_USD >= 0
    assert (
        isinstance(DEFAULT_BUDGET_TOKENS_PER_CLUSTER, int)
        and DEFAULT_BUDGET_TOKENS_PER_CLUSTER > 0
    )
    assert set(PILLARS) == {
        "unfamiliar_oss",
        "hidden_mechanism_world",
        "astra_counterexample_trap",
    }


def test_extract_outputs_json_variants():
    parsed, err = extract_outputs_json('{"outputs": [1, 2, 3]}')
    assert err is None and parsed == {"outputs": [1, 2, 3]}

    parsed, err = extract_outputs_json('```json\n{"outputs": ["a", "b"]}\n```')
    assert err is None and parsed == {"outputs": ["a", "b"]}

    noisy = (
        'Reasoning draft {not valid json}. Intermediate {"note": "skip me"}. '
        'Final answer: {"outputs": [true, false]} -- done.'
    )
    parsed, err = extract_outputs_json(noisy)
    assert err is None and parsed == {"outputs": [True, False]}

    nested = 'Prefix text {"outputs": [{"outputs": [1]}]} suffix'
    parsed, err = extract_outputs_json(nested)
    assert err is None and parsed == {"outputs": [{"outputs": [1]}]}

    for bad_text in (
        '{"result": [1, 2]}',
        '{"outputs": "not-a-list"}',
        '{"outputs": {"nested": 1}}',
        '{"outputs": [1, 2',
        '{"outputs": [NaN]}',
        "",
    ):
        parsed, err = extract_outputs_json(bad_text)
        assert parsed is None, f"expected None for {bad_text!r}"
        assert isinstance(err, str) and err, f"expected error message for {bad_text!r}"


def test_score_outputs_and_run_blood_reflex():
    assert score_outputs({"outputs": [1, "a", True]}, {"outputs": [1, "a", True]})
    assert not score_outputs({"outputs": [1, "a"]}, {"outputs": [1, "a", True]})
    assert not score_outputs({"outputs": ["a", 1]}, {"outputs": [1, "a"]})
    assert not score_outputs({"outputs": [float("nan")]}, {"outputs": [0]})
    assert not score_outputs(None, {"outputs": [1]})

    seen: list[tuple[Any, ...]] = []

    def fake_blood(*args: Any, **kwargs: Any) -> BloodCheckResult:
        seen.append((args, kwargs))
        return BloodCheckResult(ok=True, checks_passed=2, latency_ms=1.0)

    res = run_blood_reflex(
        {"task": "demo", "inputs": [1]},
        {"outputs": [1]},
        '{"outputs": [1]}',
        "unfamiliar_oss",
        fake_blood,
    )
    assert isinstance(res, BloodCheckResult)
    assert res.ok is True
    assert res.checks_passed >= 2
    assert len(seen) == 1


def test_tablets_under_4kb_and_no_spoilers():
    assert isinstance(ARRIVAL_TABLET_C5, str) and ARRIVAL_TABLET_C5.strip()
    assert set(DOMAIN_TABLETS) >= set(PILLARS)

    cluster_id_re = re.compile(r"\b[ABC]0[1-8]\b")
    holdout = final_holdout(HOLDOUT_SEAL_SHA256)
    holdout_oracles = [
        holdout.spec(cid)["oracle"].strip()
        for cid in holdout.cluster_ids
        if len(holdout.spec(cid)["oracle"].strip()) >= 16
    ]
    holdout_tasks = [
        holdout.spec(cid)["task"].strip()
        for cid in holdout.cluster_ids
        if len(holdout.spec(cid)["task"].strip()) >= 16
    ]

    for pillar in PILLARS:
        domain = DOMAIN_TABLETS[pillar]
        assert isinstance(domain, str) and domain.strip()
        combined = f"{ARRIVAL_TABLET_C5}\n{domain}"
        assert len(combined.encode("utf-8")) < 4096, f"{pillar} tablet exceeds 4KB"
        assert not cluster_id_re.search(combined), f"{pillar} tablet leaked cluster ID"
        for oracle_text in holdout_oracles:
            assert oracle_text not in combined, f"{pillar} leaked holdout oracle"
        for task_text in holdout_tasks:
            assert task_text not in combined, f"{pillar} leaked holdout task"

        sys_with, usr_with = build_arm_prompt(
            {"task": "sample task", "inputs": [1, 2]},
            pillar=pillar,
            include_tablet=True,
        )
        sys_without, usr_without = build_arm_prompt(
            {"task": "sample task", "inputs": [1, 2]},
            pillar=pillar,
            include_tablet=False,
        )
        snippet = ARRIVAL_TABLET_C5.strip().splitlines()[0][:32]
        assert snippet in f"{sys_with}\n{usr_with}"
        assert snippet not in f"{sys_without}\n{usr_without}"


def test_five_arm_crossover_best_of_n_and_train_exploratory():
    train = train_view()
    train_ids = sorted(train.cluster_ids)
    assert len(train_ids) == 12

    tablet_single_pass = frozenset(train_ids[:2])
    repair_no_tablet_pass = frozenset(train_ids[:6])
    best_of_n_second_pass = frozenset(train_ids[:4])

    discovery_tokens = 120
    discovery_usd = 0.012
    clients, call_counts = _make_crossover_clients(
        train,
        tablet_single_pass_ids=tablet_single_pass,
        repair_no_tablet_pass_ids=repair_no_tablet_pass,
        best_of_n_second_pass_ids=best_of_n_second_pass,
        tokens_per_call=(10, 20),
        cost_per_llm_usd=0.0001,
    )

    receipt = run_live_crucible(
        "train",
        clients,
        model=DEFAULT_LLM_MODEL,
        max_usd=10.0,
        best_of_n=2,
        budget_tokens=DEFAULT_BUDGET_TOKENS_PER_CLUSTER,
        discovery_tokens=discovery_tokens,
        discovery_usd=discovery_usd,
        concurrency=1,
        live_oss=False,
    )

    assert receipt["confirmatory_valid"] is False
    assert receipt["verdict"] == "TRAIN_EXPLORATORY_ONLY"

    per_arm = receipt["per_arm"]
    assert set(per_arm) == {"A", "B", "C", "D", "E"}
    required_arm_keys = {
        "pass_count",
        "total_clusters",
        "pass_rate",
        "total_tokens",
        "total_usd",
        "mean_latency_ms",
        "jev_calls",
        "blood_calls",
    }
    for arm, stats in per_arm.items():
        assert required_arm_keys.issubset(stats), f"Arm {arm} missing keys"
        assert stats["total_clusters"] == 12
        assert stats["pass_rate"] == pytest.approx(stats["pass_count"] / 12)

    assert per_arm["A"]["pass_count"] == 0
    assert per_arm["B"]["pass_count"] == 12
    assert per_arm["C"]["pass_count"] == 2
    assert per_arm["D"]["pass_count"] == 6
    assert per_arm["E"]["pass_count"] == 4

    # Arm E ran two attempts per cluster (sum of both attempts' tokens).
    assert per_arm["E"]["total_tokens"] == 12 * 2 * 30
    # Arm B passes 2 clusters on shot 1 (no repair) and 10 clusters after repair
    # (2 calls each) = 22 LLM calls, plus full discovery_tokens/discovery_usd debit.
    expected_b_calls = len(tablet_single_pass) * 1 + (12 - len(tablet_single_pass)) * 2
    assert per_arm["B"]["discovery_tokens"] == discovery_tokens
    assert per_arm["B"]["discovery_usd"] == pytest.approx(discovery_usd, rel=1e-6)
    assert per_arm["B"]["inference_tokens"] == expected_b_calls * 30
    assert per_arm["B"]["total_tokens"] == expected_b_calls * 30 + discovery_tokens
    assert per_arm["B"]["total_usd"] == pytest.approx(
        expected_b_calls * 0.0001 + discovery_usd, rel=1e-6
    )

    contrasts = receipt["contrasts"]
    assert set(contrasts) >= {"B-A", "B-E", "B-C", "D-A"}
    for name in ("B-A", "B-E", "B-C", "D-A"):
        assert {"e_value", "mean", "lower", "upper"}.issubset(contrasts[name])

    per_pillar = receipt["per_pillar"]
    assert set(per_pillar) == set(PILLARS)
    for pillar in PILLARS:
        pillar_entry = per_pillar[pillar]
        if "total_clusters" in pillar_entry:
            assert pillar_entry["total_clusters"] == 4
        elif "cluster_count" in pillar_entry:
            assert pillar_entry["cluster_count"] == 4
        else:
            assert any(
                isinstance(v, dict) and v.get("total_clusters") == 4
                for v in pillar_entry.values()
            )

    organ = receipt["organ_receipts"]
    assert organ["openrouter_calls"] == call_counts["llm"] > 0
    assert organ["jev_calls"] == call_counts["jev"]
    assert organ["blood_calls"] == call_counts["blood"]
    assert organ["canary_clean"] is True
    assert organ["audited_attempts"] > 0

    leaked_keys = _has_forbidden_keys(receipt["per_cluster"], _LEAKED_ROW_KEYS)
    assert not leaked_keys, f"forbidden keys leaked in per_cluster: {leaked_keys}"


def test_holdout_confirmed_verdict_and_no_challenge_leak():
    holdout = final_holdout(HOLDOUT_SEAL_SHA256)
    clients = _make_holdout_ideal_clients(
        holdout,
        failing_initial_tokens=(60, 60),
        repair_tokens=(10, 10),
    )

    # Concise tablet-guided calls (B/C) vs verbose failing baseline calls (A/E).
    lookup = _build_task_lookup(holdout)
    tablet_marker = ARRIVAL_TABLET_C5.strip().splitlines()[0][:40]

    def _call_llm_savings(*args: Any, **kwargs: Any) -> LLMResponse:
        system_prompt, user_prompt = _extract_prompts(args, kwargs)
        combined = f"{system_prompt}\n{user_prompt}"
        for _cid, task_text, expected in lookup:
            if task_text in combined:
                has_tablet = tablet_marker in combined
                is_repair = _has_repair_cue(combined, task_text)
                payload = expected if is_repair else _WRONG_OUTPUT
                if has_tablet:
                    pt, ct = (10, 10)
                elif is_repair:
                    pt, ct = (10, 10)
                else:
                    pt, ct = (60, 60)
                return _make_llm_response(
                    json.dumps(payload, allow_nan=False),
                    prompt_tokens=pt,
                    completion_tokens=ct,
                    cost_usd=0.0001,
                    latency_ms=5.0,
                )
        raise AssertionError("Mock holdout LLM could not identify cluster task")

    clients.call_llm = _call_llm_savings

    receipt = run_live_crucible(
        "holdout",
        clients,
        holdout_seal=HOLDOUT_SEAL_SHA256,
        model=DEFAULT_LLM_MODEL,
        max_usd=10.0,
        best_of_n=2,
        budget_tokens=DEFAULT_BUDGET_TOKENS_PER_CLUSTER,
        discovery_tokens=1,
        discovery_usd=0.0001,
        concurrency=1,
        live_oss=False,
    )

    assert receipt["confirmatory_valid"] is True
    assert receipt["verdict"] == "CONFIRMED"
    assert receipt["per_arm"]["B"]["discovery_tokens"] == 1
    assert receipt["savings"]["credited_tokens"] > 0
    for name in ("B-A", "B-E", "B-C", "D-A"):
        assert receipt["contrasts"][name]["e_value"] >= 20

    serialized = json.dumps(receipt, allow_nan=False)
    for cid in holdout.cluster_ids:
        spec = holdout.spec(cid)
        challenge, expected = runner._task(spec)
        assert challenge["task"] not in serialized, f"holdout task leaked for {cid}"
        expected_json = json.dumps(expected["outputs"], allow_nan=False)
        if len(expected_json) >= 12:
            assert expected_json not in serialized, (
                f"holdout expected outputs leaked for {cid}"
            )


def test_holdout_falsified_when_b_exceeds_a_tokens():
    holdout = final_holdout(HOLDOUT_SEAL_SHA256)
    clients = _make_holdout_ideal_clients(
        holdout,
        failing_initial_tokens=(10, 10),
        repair_tokens=(10, 10),
    )

    receipt = run_live_crucible(
        "holdout",
        clients,
        holdout_seal=HOLDOUT_SEAL_SHA256,
        model=DEFAULT_LLM_MODEL,
        max_usd=10.0,
        best_of_n=2,
        budget_tokens=DEFAULT_BUDGET_TOKENS_PER_CLUSTER,
        discovery_tokens=1,
        discovery_usd=0.0001,
        concurrency=1,
        live_oss=False,
    )

    assert receipt["confirmatory_valid"] is True
    assert receipt["savings"]["credited_tokens"] <= 0
    assert receipt["verdict"] == "FALSIFIED"


def test_holdout_seal_firewall():
    clients = _make_holdout_ideal_clients(train_view())
    with pytest.raises(HoldoutLeakError):
        run_live_crucible("holdout", clients, holdout_seal="0" * 64)
    with pytest.raises(HoldoutLeakError):
        run_live_crucible("holdout", clients, holdout_seal=None)


def test_canary_leak_rejected_fail_closed(monkeypatch: pytest.MonkeyPatch):
    train = train_view()
    clients, _ = _make_crossover_clients(
        train,
        tablet_single_pass_ids=frozenset(),
        repair_no_tablet_pass_ids=frozenset(),
        best_of_n_second_pass_ids=frozenset(),
    )

    breach = CanaryAuditResult(
        clean=False,
        leak_count=1,
        leaks=(
            CanaryLeak(
                token_id="canary-00-deadbeef",
                artifact_name="conversations.jsonl",
                location="output[0]",
                encoding="raw",
                source_kind="output",
            ),
        ),
        scanned_files=0,
        scanned_env_vars=0,
        scanned_outputs=1,
    )

    def _force_breach(*args: Any, **kwargs: Any) -> CanaryAuditResult:
        return breach

    monkeypatch.setattr(lae.civ, "scan_for_canary_leaks", _force_breach)
    with pytest.raises(CanaryLeakError):
        run_live_crucible(
            "train",
            clients,
            max_usd=10.0,
            best_of_n=2,
            budget_tokens=DEFAULT_BUDGET_TOKENS_PER_CLUSTER,
            discovery_tokens=10,
            discovery_usd=0.001,
            concurrency=1,
        )


def test_usd_budget_guard_fail_closed():
    guard = SpendGuard(0.01)
    guard.check_before_call()
    guard.record(0.006)
    snap = guard.snapshot()
    assert snap == pytest.approx(0.006)
    with pytest.raises(BudgetExceededError):
        guard.record(0.005)

    train = train_view()
    expensive_clients, _ = _make_crossover_clients(
        train,
        tablet_single_pass_ids=frozenset(),
        repair_no_tablet_pass_ids=frozenset(),
        best_of_n_second_pass_ids=frozenset(),
        cost_per_llm_usd=0.01,
    )
    with pytest.raises(BudgetExceededError):
        run_live_crucible(
            "train",
            expensive_clients,
            max_usd=0.005,
            best_of_n=2,
            budget_tokens=DEFAULT_BUDGET_TOKENS_PER_CLUSTER,
            discovery_tokens=1,
            discovery_usd=0.0,
            concurrency=1,
        )


def test_privacy_scrubber():
    raw = {
        "win_back": "C:\\" + "Users\\alice\\secret\\notes.txt",
        "win_fwd": "C:/" + "Users/bob/key.pem",
        "nested": [
            "/Use" + "rs/carol/x",
            {"home": "/ho" + "me/dave/y", "ok": "CONFIRMED", "count": 12, "flag": True},
        ],
        "tokens": {
            "openai": "sk-1234567890abcdef",
            "github": "ghp_1234567890abcdef",
            "auth": "Bearer abcdefghijklmnop",
        },
        "empty": None,
    }
    cleaned = scrub_privacy(raw)
    serialized = json.dumps(cleaned)
    for secret in (
        "alice",
        "bob",
        "carol",
        "dave",
        "sk-1234567890abcdef",
        "ghp_1234567890abcdef",
        "abcdefghijklmnop",
    ):
        assert secret not in serialized, f"privacy scrubber leaked {secret!r}"
    assert cleaned["nested"][1]["ok"] == "CONFIRMED"
    assert cleaned["nested"][1]["count"] == 12
    assert cleaned["nested"][1]["flag"] is True
    assert cleaned["empty"] is None


def test_astra_judge_unavailable_status_propagates():
    train = train_view()
    clients, _ = _make_crossover_clients(
        train,
        tablet_single_pass_ids=frozenset(),
        repair_no_tablet_pass_ids=frozenset(),
        best_of_n_second_pass_ids=frozenset(),
    )
    clients.call_astra_judge = lambda payload: {
        "status": "unavailable",
        "reason": "codex CLI not found",
    }
    summary = run_live_crucible(
        "train",
        clients,
        max_usd=0.80,
        best_of_n=1,
        budget_tokens=DEFAULT_BUDGET_TOKENS_PER_CLUSTER,
        discovery_tokens=1,
        discovery_usd=0.0,
        concurrency=2,
    )
    assert summary["astra_judge_status"] == "unavailable"
    assert summary["organ_receipts"]["astra_judge_status"] == "unavailable"


def test_cli_preflight_and_offline_modes(tmp_path: Path):
    assert callable(cli_main)

    def run_cli(*cli_args: str) -> subprocess.CompletedProcess[str]:
        return subprocess.run(
            [sys.executable, "-B", str(CLI_SCRIPT), *cli_args],
            cwd=REPO_ROOT,
            capture_output=True,
            encoding="utf-8",
            timeout=60,
        )

    pre = run_cli("--mode", "preflight", "--json")
    assert pre.returncode == 0, pre.stderr
    pre_data = json.loads(pre.stdout)
    assert pre_data["passed"] is True
    assert pre_data["live"] is False
    assert pre_data["holdout_seal_sha256"] == HOLDOUT_SEAL_SHA256

    tr = run_cli("--mode", "train", "--json")
    assert tr.returncode == 0, tr.stderr
    tr_data = json.loads(tr.stdout)
    assert tr_data["verdict"] == "DRY_RUN_OK"
    assert tr_data["verified_train_fixtures"] == 12
    assert tr_data["live"] is False

    no_seal = run_cli("--mode", "holdout", "--json")
    assert no_seal.returncode != 0
    assert "HoldoutLeakError" in f"{no_seal.stdout}\n{no_seal.stderr}"

    bad_seal = run_cli("--mode", "holdout", "--holdout-seal", "0" * 64, "--json")
    assert bad_seal.returncode != 0
    assert "HoldoutLeakError" in f"{bad_seal.stdout}\n{bad_seal.stderr}"

    out_file = tmp_path / "holdout_dry.json"
    ok_seal = run_cli(
        "--mode",
        "holdout",
        "--holdout-seal",
        HOLDOUT_SEAL_SHA256,
        "--out",
        str(out_file),
    )
    assert ok_seal.returncode == 0, ok_seal.stderr
    assert out_file.is_file()
    raw_out = out_file.read_text(encoding="utf-8")
    out_data = json.loads(raw_out)
    assert out_data["verdict"] == "DRY_RUN_OK"
    assert out_data["verified_holdout_fixtures"] == 12
    holdout = final_holdout(HOLDOUT_SEAL_SHA256)
    for cid in holdout.cluster_ids:
        assert holdout.spec(cid)["task"] not in raw_out


def test_live_arm_executor_standalone_zero_imports_and_no_invented_caps():
    forbidden_roots = {"fractalpus", "scripts"}
    embedded_import_re = re.compile(r"\b(?:from|import)\s+(?:fractalpus|scripts)\b")

    source = EXECUTOR_FILE.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(EXECUTOR_FILE))
    for node in ast.walk(tree):
        if isinstance(node, ast.Import):
            for alias in node.names:
                assert alias.name.split(".")[0] not in forbidden_roots, (
                    f"{EXECUTOR_FILE}: forbidden import {alias.name}"
                )
        elif isinstance(node, ast.ImportFrom) and node.module:
            assert node.module.split(".")[0] not in forbidden_roots, (
                f"{EXECUTOR_FILE}: forbidden from-import {node.module}"
            )
        elif isinstance(node, ast.Constant) and isinstance(node.value, str):
            assert not embedded_import_re.search(node.value), (
                f"{EXECUTOR_FILE}: forbidden embedded import string"
            )

    for target in (EXECUTOR_FILE, CLI_SCRIPT):
        text = target.read_text(encoding="utf-8")
        match = _INVENTED_CAP_RE.search(text)
        assert match is None, f"{target}: invented cap identifier {match.group(0)!r}"


def test_p1_token_budget_bypass_prevents_holdout_confirmation():
    holdout = final_holdout(HOLDOUT_SEAL_SHA256)
    clients = _make_holdout_ideal_clients(
        holdout,
        failing_initial_tokens=(200, 200),
        repair_tokens=(200, 200),
    )
    receipt = run_live_crucible(
        "holdout",
        clients,
        holdout_seal=HOLDOUT_SEAL_SHA256,
        model=DEFAULT_LLM_MODEL,
        max_usd=10.0,
        best_of_n=2,
        budget_tokens=100,
        discovery_tokens=1,
        discovery_usd=0.0,
        concurrency=1,
        live_oss=False,
    )
    assert receipt["organ_receipts"]["budget_exceeded"] is True
    assert receipt["confirmatory_valid"] is False
    assert receipt["verdict"] != "CONFIRMED"
    assert receipt["verdict"] == "INCONCLUSIVE"
    for arm in ("A", "B", "C", "D", "E"):
        assert receipt["per_arm"][arm]["budget_exceeded_count"] == 12
        assert receipt["per_arm"][arm]["pass_count"] == 0


def test_p1_usd_cap_full_max_tokens_and_commit_fail_closed():
    from scripts import run_live_368_foom_crucible as live_cli

    msgs = [{"role": "user", "content": "hello"}]
    est_2048 = live_cli._estimate_request_usd(
        msgs, model=DEFAULT_LLM_MODEL, max_tokens=2048
    )
    est_16384 = live_cli._estimate_request_usd(
        msgs, model=DEFAULT_LLM_MODEL, max_tokens=16384
    )
    assert est_16384 > est_2048 * 4

    guard = live_cli.SpendGuard(max_usd=0.01)
    reserved = guard.reserve(0.004)
    with pytest.raises(BudgetExceededError):
        guard.commit(reserved, 0.02)


def test_p1_jev_calls_metered_against_shared_spend_guard(
    monkeypatch: pytest.MonkeyPatch,
):
    from types import SimpleNamespace
    from scripts import run_live_368_foom_crucible as live_cli

    class _FakeJevAdapter:
        @staticmethod
        def is_configured() -> bool:
            return True

        @staticmethod
        def ask_pack(*args: Any, **kwargs: Any) -> Any:
            return SimpleNamespace(
                status="ok",
                answered_model=DEFAULT_JEV_MODEL,
                call_id="jev-test-1",
                latency_ms=4.0,
                input_tokens=1000,
                output_tokens=200,
                cost_usd=0.005,
                answer={
                    "candidate_gut_check": {
                        "choice": "accept",
                        "probabilities": {"accept": 0.95, "revise": 0.03, "reject": 0.02},
                    }
                },
            )

    monkeypatch.setattr(live_cli, "_jev_adapter", _FakeJevAdapter)
    guard = live_cli.SpendGuard(max_usd=0.008)
    jev_call = live_cli.make_jev_caller(
        model=DEFAULT_JEV_MODEL, max_usd=0.008, spend_guard=guard
    )
    res = jev_call({"task": "demo", "cases": [1]}, [1])
    assert res.ok is True
    assert res.cost_usd == pytest.approx(0.005)
    assert res.total_tokens == 1200
    assert guard.spent_usd == pytest.approx(0.005)

    with pytest.raises(BudgetExceededError):
        jev_call({"task": "demo", "cases": [1]}, [1])


def test_p1_missing_usage_fails_closed(monkeypatch: pytest.MonkeyPatch):
    from scripts import run_live_368_foom_crucible as live_cli

    class _FakeHTTPResp:
        def __init__(self, payload: dict[str, Any]) -> None:
            self._data = json.dumps(payload).encode("utf-8")

        def read(self) -> bytes:
            return self._data

        def __enter__(self) -> "_FakeHTTPResp":
            return self

        def __exit__(self, *args: Any) -> None:
            return None

    monkeypatch.setattr(live_cli, "resolve_openrouter_key", lambda: "sk-test-fake-key")
    monkeypatch.setattr(
        live_cli.urllib_request,
        "urlopen",
        lambda req, timeout=90.0: _FakeHTTPResp(
            {"choices": [{"message": {"content": '{"outputs": [1]}'}}]}
        ),
    )

    guard = live_cli.SpendGuard(max_usd=1.0)
    caller = live_cli.make_openrouter_caller(
        max_usd=1.0, spend_guard=guard, ledger=None
    )
    with pytest.raises(RuntimeError, match="missing usage metadata"):
        caller("solve", max_tokens=128)
    assert guard.spent_usd == pytest.approx(0.0)


def test_p1_holdout_error_receipt_omits_exception_body(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
):
    from scripts import run_live_368_foom_crucible as live_cli

    secret_body = "SENSITIVE_HOLDOUT_PROVIDER_BODY_XYZ"

    def _boom(*args: Any, **kwargs: Any) -> dict[str, Any]:
        raise RuntimeError(f"provider failed: {secret_body}")

    monkeypatch.setattr(live_cli, "resolve_openrouter_key", lambda: "sk-test-fake-key")
    monkeypatch.setattr(live_cli, "run_live_crucible", _boom)

    rc = live_cli.main(
        [
            "--mode",
            "holdout",
            "--holdout-seal",
            HOLDOUT_SEAL_SHA256,
            "--live",
            "--json",
        ]
    )
    assert rc == 2
    out = capsys.readouterr().out
    assert secret_body not in out
    parsed = json.loads(out)
    assert parsed == {
        "mode": "holdout",
        "verdict": "INCONCLUSIVE",
        "error": "RuntimeError",
    }


def test_p1_root_container_receipt_builder_privacy_clean(
    tmp_path: Path,
):
    import os

    tmpl = (REPO_ROOT / "docs" / "foom_scorecard_template.tmpl").read_text(
        encoding="utf-8"
    )
    assert ":root{" not in tmpl

    env = dict(os.environ)
    env["USER"] = "root"
    md_out = tmp_path / "FOOM_RECEIPT.md"
    html_out = tmp_path / "foom_scorecard.html"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "scripts" / "build_foom_receipt.py"),
            "--strict-privacy",
            "--out-md",
            str(md_out),
            "--out-html",
            str(html_out),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert md_out.is_file()
    assert html_out.is_file()


def test_gen3_solver_py_sandbox_executes_and_repairs_from_public_obs_diff():
    challenge = {
        "task": "Double every integer input deterministically.",
        "observations": [
            {"input": 3, "output": 6},
            {"input": 5, "output": 10},
        ],
        "cases": [0, 4, -7, 12],
    }
    expected = {"outputs": [0, 8, -14, 24]}
    seen_prompts: list[str] = []

    def call_llm(user_prompt: str, **kwargs: Any) -> LLMResponse:
        seen_prompts.append(user_prompt)
        if len(seen_prompts) == 1:
            # Buggy first hypothesis: adds 1 instead of doubling.
            body = json.dumps({"solver_py": "def solve_one(x):\n    return x + 1\n"})
        else:
            # Verify the exact falsifying public observation diff was injected.
            assert "Falsifying public observation diffs" in user_prompt
            assert '"expected": 6' in user_prompt or '"expected":6' in user_prompt
            assert '"actual": 4' in user_prompt or '"actual":4' in user_prompt
            body = json.dumps({"solver_py": "def solve_one(x):\n    return x * 2\n"})
        return _make_llm_response(body, prompt_tokens=20, completion_tokens=25)

    clients = LiveArmClients(call_llm=call_llm)
    row = lae._run_arm_trial(
        arm="B",
        cluster_id="SYN01",
        pillar="hidden_mechanism_world",
        challenge=challenge,
        expected=expected,
        clients=clients,
        spend_guard=SpendGuard(1.0),
        backoff=lae.AdaptiveBackoff(1),
        model=DEFAULT_LLM_MODEL,
        best_of_n=1,
        budget_tokens=4096,
        discovery_tokens=10,
        discovery_usd=0.0,
        total_clusters=1,
        cluster_index=0,
    )
    assert row["passed"] is True
    assert row["repair_used"] is True
    assert row["llm_calls"] == 2
    assert len(seen_prompts) == 2


def test_gen3_solver_py_sandbox_blocks_network_and_fs_escape(tmp_path: Path):
    outside_file = tmp_path / "secret_outside.txt"
    outside_file.write_text("TOP_SECRET", encoding="utf-8")
    challenge = {"task": "escape test", "observations": [], "cases": [1]}

    malicious_solvers = [
        (
            "network",
            "import socket\ndef solve_one(x):\n    socket.socket().connect(('127.0.0.1', 80))\n    return x\n",
        ),
        (
            "subprocess",
            "import subprocess\ndef solve_one(x):\n    subprocess.run(['echo', 'hi'])\n    return x\n",
        ),
        (
            "write_file",
            "def solve_one(x):\n    open('escaped.txt', 'w').write('bad')\n    return x\n",
        ),
        (
            "read_outside",
            f"def solve_one(x):\n    return open({str(outside_file)!r}, 'r').read()\n",
        ),
    ]
    for label, code in malicious_solvers:
        res = lae._run_sandboxed_solver(code, challenge, timeout_s=5.0)
        assert res["ok"] is False, f"sandbox failed to block {label}: {res}"
        err_blob = json.dumps(res)
        assert "PermissionError" in err_blob or "sandbox blocked" in err_blob, (
            f"expected fail-closed sandbox block for {label}, got: {res}"
        )


def test_build_foom_receipt_github_actions_runner_user(tmp_path: Path):
    import os

    env = dict(os.environ)
    env["USER"] = "runner"
    env["USERNAME"] = "runner"
    md_out = tmp_path / "FOOM_RECEIPT_RUNNER.md"
    html_out = tmp_path / "foom_scorecard_runner.html"
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(REPO_ROOT / "scripts" / "build_foom_receipt.py"),
            "--strict-privacy",
            "--out-md",
            str(md_out),
            "--out-html",
            str(html_out),
        ],
        cwd=REPO_ROOT,
        env=env,
        capture_output=True,
        encoding="utf-8",
        timeout=60,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout}\nstderr={proc.stderr}"
    assert md_out.is_file()
    assert html_out.is_file()
