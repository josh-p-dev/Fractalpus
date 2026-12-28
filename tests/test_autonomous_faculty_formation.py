"""Behavioral contract tests for Autonomous S2+S1+S0 Faculty Formation."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.eval.consequential_perturbation import (
    FLATTENING_REALM_NOULS,
    run_perturbation_suite,
)
from fractalpus.eval.faculty_formation import (
    DEFAULT_OPENROUTER_FLOOR_MODEL,
    DefectEpisode,
    FormationStrategy,
    NoulSpec,
    _invoke_live_openrouter_s2,
    cluster_defect_families,
    evaluate_faculty_subject,
    form_autonomous_faculty,
    form_seven_noul_faculty,
    load_active_faculty,
    prune_zero_uplift_nouls,
)
from fractalpus.eval.faculty_registry import FacultyRegistry
from fractalpus.eval_firewall import form_and_calibrate_faculty


def _make_novel_s2_transport(question_bank: dict[str, list[dict[str, Any]]]):
    def _transport(
        prompt: str,
        system: str,
        strategy: FormationStrategy,
        family: str,
        episodes: tuple[DefectEpisode, ...],
    ) -> dict[str, Any]:
        assert family in prompt
        assert strategy.strategy_id
        return {"nouls": question_bank[family]}

    return _transport


def test_two_novel_failure_families_yield_distinct_synthesized_nouls() -> None:
    retry_episodes = [
        DefectEpisode("r-1", "idempotency_retry_storm", "Duplicate billing POST on 502 retry", ("http_502", "duplicate_charge")),
        DefectEpisode("r-2", "idempotency_retry_storm", "Missing Idempotency-Key header on payout retry", ("retry", "payout")),
    ]
    dns_episodes = [
        DefectEpisode("d-1", "stale_dns_pinning", "Worker kept stale IP after failover cutover", ("dns_ttl", "failover")),
        DefectEpisode("d-2", "stale_dns_pinning", "Connection pool bypassed DNS re-resolution on reset", ("pool", "stale_ip")),
    ]

    bank = {
        "idempotency_retry_storm": [
            {
                "noul_id": "missing_idempotency_key",
                "question": "Does the retried mutating HTTP request omit a stable Idempotency-Key header?",
                "question_type": "noul",
                "rationale": "Prevents duplicate charges on transient 502 retries.",
                "evidence_ids": ["r-1", "r-2"],
            },
            {
                "noul_id": "retry_backoff_class",
                "question": "Which retry policy governs this failure path?",
                "question_type": "choice",
                "choices": ["jittered_exponential", "immediate_loop", "none"],
                "evidence_ids": ["r-1"],
            },
        ],
        "stale_dns_pinning": [
            {
                "noul_id": "infinite_dns_cache",
                "question": "Does the HTTP client cache resolved peer IPs past the authoritative DNS TTL?",
                "question_type": "noul",
                "rationale": "Stops traffic pinning to dead failover nodes.",
                "evidence_ids": ["d-1", "d-2"],
            },
            {
                "noul_id": "pool_drain_on_reset",
                "question": "Does the connection pool fail to evict stale sockets after repeated connection resets?",
                "question_type": "noul",
                "evidence_ids": ["d-2"],
            },
        ],
    }
    transport = _make_novel_s2_transport(bank)

    retry_faculty = form_seven_noul_faculty("idempotency_retry_storm", retry_episodes, s2_transport=transport)
    dns_faculty = form_seven_noul_faculty("stale_dns_pinning", dns_episodes, s2_transport=transport)

    anchor_texts = {q for _, q in FLATTENING_REALM_NOULS}
    retry_questions = {n.question for n in retry_faculty.nouls}
    dns_questions = {n.question for n in dns_faculty.nouls}

    assert retry_faculty.formation_source == "s2_synthesized"
    assert dns_faculty.formation_source == "s2_synthesized"
    assert retry_questions.isdisjoint(dns_questions)
    assert retry_questions.isdisjoint(anchor_texts)
    assert dns_questions.isdisjoint(anchor_texts)
    assert any(n.question_type == "choice" for n in retry_faculty.nouls)
    assert all("[" not in n.question or "signals:" not in n.question for n in retry_faculty.nouls)


def test_synthesized_faculty_passes_ss09_ss11_perturbation_gate() -> None:
    episodes = [
        DefectEpisode("e-1", "webhook_hmac_drift", "Signature verified over re-serialized JSON instead of raw bytes", ("hmac",)),
    ]
    transport = _make_novel_s2_transport(
        {
            "webhook_hmac_drift": [
                {"noul_id": "raw_body_check", "question": "Is HMAC computed over parsed JSON rather than raw request bytes?"},
                {"noul_id": "const_time_eq", "question": "Is webhook signature compared without constant-time equality?"},
            ]
        }
    )
    faculty = form_seven_noul_faculty("webhook_hmac_drift", episodes, s2_transport=transport)
    payload = {
        "faculty_id": faculty.faculty_id,
        "family": faculty.family,
        "nouls": [n.to_dict() for n in faculty.nouls],
    }

    report = run_perturbation_suite(evaluate_faculty_subject, payload)
    assert report.consequential is True
    assert report.cosmetic_intelligence_detected is False
    assert report.violations == ()
    assert set(report.distinct_outcomes) == {"act", "hold", "escalate"}

    # Custom per-noul verdicts (len != 7) reduce cleanly under Law 4
    clear = {n.noul_id: "no" for n in faculty.nouls}
    assert evaluate_faculty_subject(payload, lambda _p: {"noul_verdicts": clear})["decision"] == "act"

    flagged = dict(clear)
    flagged[faculty.nouls[0].noul_id] = "yes"
    assert evaluate_faculty_subject(payload, lambda _p: {"noul_verdicts": flagged})["decision"] == "hold"

    uncertain = dict(clear)
    uncertain[faculty.nouls[1].noul_id] = "cannot-tell"
    assert evaluate_faculty_subject(payload, lambda _p: {"noul_verdicts": uncertain})["decision"] == "escalate"


def test_survival_pruning_removes_zero_uplift_and_redundant_nouls() -> None:
    candidates = [
        NoulSpec("fam__sharp", "domain", "Does the lock acquisition omit a monotonic lease TTL?", True),
        NoulSpec("fam__dup", "domain", "Does lock acquisition omit monotonic lease TTL?", True),
        NoulSpec("fam__flat", "domain", "Does the module contain Python functions?", True),
        NoulSpec("fam__inverted", "domain", "Does the handler validate schema before writing?", True),
    ]
    failure_scores = {
        "fam__sharp": [1.0, 0.9, 1.0],
        "fam__dup": [0.9, 0.85, 0.9],
        "fam__flat": [1.0, 1.0, 1.0],
        "fam__inverted": [0.1, 0.0, 0.1],
    }
    clean_scores = {
        "fam__sharp": [0.0, 0.1, 0.0],
        "fam__dup": [0.0, 0.1, 0.0],
        "fam__flat": [1.0, 1.0, 1.0],
        "fam__inverted": [0.9, 1.0, 0.9],
    }

    report = prune_zero_uplift_nouls(candidates, failure_scores, clean_scores, min_uplift=0.05)
    retained_ids = [n.noul_id for n in report.retained_nouls]
    assert retained_ids == ["fam__sharp"]
    assert set(report.pruned_noul_ids) == {"fam__dup", "fam__flat", "fam__inverted"}
    assert report.discrimination_score > 0.8


def test_recursive_meta_upgrade_emits_receipt_and_persists_to_registry(tmp_path: Path) -> None:
    registry = FacultyRegistry(tmp_path / ".ops" / "eval" / "faculties.jsonl")
    failure_eps = [
        DefectEpisode("f-1", "cache_stampede", "Hot key expiry sent 400 concurrent DB misses", ("stampede", "ttl")),
        DefectEpisode("f-2", "cache_stampede", "Missing singleflight coalescing on cold cache refresh", ("singleflight",)),
    ]
    clean_eps = [
        DefectEpisode("c-1", "cache_stampede", "Coalesced cache refresh served 400 callers with 1 DB read", ("singleflight",), is_clean=True),
        DefectEpisode("c-2", "cache_stampede", "Staggered jitter TTL prevented synchronized expiry", ("ttl_jitter",), is_clean=True),
    ]

    seen_revisions: list[int] = []

    def _meta_sensitive_s2(
        prompt: str,
        system: str,
        strategy: FormationStrategy,
        family: str,
        episodes: tuple[DefectEpisode, ...],
    ) -> dict[str, Any]:
        seen_revisions.append(strategy.revision)
        if strategy.revision == 1:
            # Deliberately vague strategy produces zero-discrimination question
            return {
                "nouls": [
                    {"noul_id": "vague_cache_q", "question": "Does this service touch a cache at all?"},
                ]
            }
        return {
            "nouls": [
                {
                    "noul_id": "missing_singleflight",
                    "question": "Does a cold cache miss allow concurrent callers to hit the origin DB without singleflight coalescing?",
                    "evidence_ids": ["f-1", "f-2"],
                },
                {
                    "noul_id": "no_ttl_jitter",
                    "question": "Do hot cache keys expire synchronously with zero TTL jitter?",
                    "evidence_ids": ["f-1"],
                },
            ]
        }

    def _deterministic_jev(state: dict[str, Any], questions: list[dict[str, Any]], model: str) -> dict[str, Any]:
        is_failure = str(state.get("episode_id", "")).startswith("f-")
        answer: dict[str, float] = {}
        for q in questions:
            qid = q["id"]
            if "vague_cache_q" in qid:
                answer[qid] = 0.95  # Fires on both clean and failure -> zero uplift!
            elif "missing_singleflight" in qid:
                answer[qid] = 0.95 if is_failure else 0.05
            elif "no_ttl_jitter" in qid:
                answer[qid] = 0.85 if is_failure else 0.10
            else:
                answer[qid] = 0.5
        return {"answer": answer}

    underspecified = FormationStrategy(
        strategy_id="naive_v1",
        revision=1,
        system_prompt="Ask a general question about the system.",
        instructions="Return JSON nouls.",
        require_contrastive_specificity=False,
        min_questions=1,
        max_questions=5,
    )

    result = form_autonomous_faculty(
        "cache_stampede",
        failure_eps,
        clean_episodes=clean_eps,
        s2_transport=_meta_sensitive_s2,
        jev_runner=_deterministic_jev,
        registry=registry,
        initial_strategy=underspecified,
        allow_live_network=False,
        max_meta_depth=2,
    )

    assert seen_revisions == [1, 2]
    assert result.faculty.status == "active"
    assert len(result.meta_upgrade_receipts) == 1
    receipt = result.meta_upgrade_receipts[0]
    assert receipt.schema_version == "FormationMetaUpgradeReceiptV1"
    assert receipt.family == "cache_stampede"
    assert receipt.depth == 1
    assert receipt.strategy_before["revision"] == 1
    assert receipt.strategy_after["revision"] == 2
    assert result.evidence_graph.graph_digest

    # Verify registry persistence + hash chain + rollback
    chain = registry.verify_chain()
    assert chain["ok"] is True
    assert chain["entries"] >= 2
    assert registry.get_active("cache_stampede") is not None
    persisted_receipts = registry.meta_upgrade_receipts("cache_stampede")
    assert any(
        r.get("receipt_id") == receipt.receipt_id
        and r.get("receipt_digest") == receipt.receipt_digest
        for r in persisted_receipts
    )

    # Register a v2 faculty and roll back to v1
    v2 = form_seven_noul_faculty(
        "cache_stampede",
        failure_eps,
        s2_transport=_make_novel_s2_transport(
            {"cache_stampede": [{"noul_id": "v2_only", "question": "Version 2 experimental question?"}]}
        ),
    )
    registry.register(v2, event_type="activate", status="active", reason="promote_v2")
    assert registry.get_active("cache_stampede")["faculty_id"] == v2.faculty_id

    rb = registry.rollback("cache_stampede", reason="revert_v2_regression")
    assert rb.event_type == "rollback"
    assert rb.status == "active"
    assert load_active_faculty("cache_stampede", registry_path=str(registry.path))["faculty_id"] == result.faculty.faculty_id
    assert registry.verify_chain()["ok"] is True

    # Tamper detection fails closed
    lines = registry.path.read_text(encoding="utf-8").splitlines()
    tampered = json.loads(lines[0])
    tampered["reason"] = "tampered"
    lines[0] = json.dumps(tampered)
    registry.path.write_text("\n".join(lines) + "\n", encoding="utf-8")
    assert registry.verify_chain()["ok"] is False


def test_recursive_meta_upgrade_honors_max_meta_depth_2() -> None:
    def _always_vague(_p: str, _s: str, strat: FormationStrategy, _f: str, _e: tuple[DefectEpisode, ...]) -> dict[str, Any]:
        return {"nouls": [{"noul_id": "flat", "question": f"Is code present rev {strat.revision}?"}]}

    def _flat_jev(_state: dict[str, Any], questions: list[dict[str, Any]], _model: str) -> dict[str, Any]:
        return {"answer": {q["id"]: 0.8 for q in questions}}

    res = form_autonomous_faculty(
        "persistent_failure_family",
        [DefectEpisode("f-1", "persistent_failure_family", "boom")],
        clean_episodes=[DefectEpisode("c-1", "persistent_failure_family", "ok", is_clean=True)],
        s2_transport=_always_vague,
        jev_runner=_flat_jev,
        allow_live_network=False,
        max_meta_depth=2,
    )
    assert len(res.meta_upgrade_receipts) == 2
    assert res.meta_upgrade_receipts[1].prev_digest == res.meta_upgrade_receipts[0].receipt_digest
    assert res.faculty.status == "retired"


def test_live_openrouter_s2_uses_floor_price_sort_and_zero_caps(monkeypatch: pytest.MonkeyPatch) -> None:
    captured: dict[str, Any] = {}

    class _FakeResult:
        ok = True
        text = json.dumps({"nouls": [{"noul_id": "q1", "question": "Did timeout drop lease?"}]})
        error = None

    class _FakeClient:
        def __init__(self, **kwargs: Any) -> None:
            captured["init"] = kwargs

        def has_api_key(self) -> bool:
            return True

        def _execute_completion(self, messages: Any, **kwargs: Any) -> tuple[_FakeResult, None]:
            captured["messages"] = messages
            captured["call"] = kwargs
            return _FakeResult(), None

    import fractalpus.intel.openrouter_client as orc_mod

    monkeypatch.setattr(orc_mod, "OpenRouterClient", _FakeClient)
    out = _invoke_live_openrouter_s2("user prompt", "sys prompt")

    assert out["nouls"][0]["noul_id"] == "q1"
    assert captured["init"]["daily_budget_usd"] is None
    assert captured["init"]["auto_provider_routing"] is True
    assert captured["call"]["model"] == DEFAULT_OPENROUTER_FLOOR_MODEL
    assert captured["call"]["model"].endswith(":floor")
    assert captured["call"]["provider"]["sort"] == "price"
    assert captured["call"]["max_tokens"] is None
    assert captured["call"]["reasoning"] is None


def test_backward_compat_eval_firewall_form_and_calibrate() -> None:
    episodes = [
        DefectEpisode("ep-1", "proxy_theater", "Mocked HTTP call", ("mock",)),
        DefectEpisode("ep-2", "proxy_theater", "Regex replaced semantic check", ("regex",)),
    ]
    clusters = cluster_defect_families(episodes)
    assert len(clusters["proxy_theater"]) == 2
    faculty, receipt = form_and_calibrate_faculty("proxy_theater", episodes)
    assert receipt.status == "active"
    assert receipt.consequential is True
    assert faculty.faculty_id.startswith("faculty_proxy_theater_")
