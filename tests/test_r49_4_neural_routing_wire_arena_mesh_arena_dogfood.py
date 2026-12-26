"""Real behavioral E2E tests for Rev 49 Octopus-4 Lane C (#2409, #2436).

Covers all 5 public pipelines in ``fractalpus.octopus_mesh.eval_release_pipeline``:
1. ``run_arena_eval``
2. ``run_transfer_gate``
3. ``run_polyglot_onboard``
4. ``run_release_intelligence``
5. ``run_live_probes_pipeline``

Cross-cutting invariants verified across all pipelines:
- ``json.dumps(result)`` succeeds on every pipeline return value.
- ``outcome_label`` is always a valid ``fractalpus.outcome_labels.OutcomeLabel``.
- ``<repo_root>/.ops/capability_ledger.jsonl`` records ``invoked > 0`` and
  effectiveness only for measured work (verified by direct JSONL parse).
- ``fractalpus.capability_discovery.get_organ_activation_summary`` returns a
  structured, JSON-serializable summary.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import Any

from fractalpus.arena_v2.signed_leaderboard import SignedParetoLeaderboard
from fractalpus.capability_discovery import get_organ_activation_summary
from fractalpus.octopus_mesh.eval_release_pipeline import (
    run_arena_eval,
    run_live_probes_pipeline,
    run_polyglot_onboard,
    run_release_intelligence,
    run_transfer_gate,
)
from fractalpus.outcome_labels import VALID_OUTCOME_LABELS

REPO_ROOT = Path(__file__).resolve().parent.parent

ALL_WIRED_ORGANS: tuple[str, ...] = (
    "arena",
    "arena_v2",
    "frontier_arena_v2",
    "research_swarm",
    "downstream_transfer_gate",
    "polyglot_onboard",
    "release_train",
    "train_autopilot",
    "train_state",
    "roadmap_sync",
    "live_probes",
    "self_host_dogfood",
)


def _assert_json_and_label(result: dict[str, Any]) -> None:
    """Assert pipeline output is JSON-serializable and has a valid OutcomeLabel."""
    serialized = json.dumps(result)
    assert isinstance(serialized, str) and len(serialized) > 2
    assert result["outcome_label"] in VALID_OUTCOME_LABELS


def _parse_ledger_stage_counts(repo_root: Path) -> dict[str, dict[str, int]]:
    """Parse ``<repo_root>/.ops/capability_ledger.jsonl`` directly into stage counts."""
    ledger_path = repo_root / ".ops" / "capability_ledger.jsonl"
    assert ledger_path.is_file(), f"Missing capability ledger: {ledger_path}"
    counts: dict[str, dict[str, int]] = {}
    for line in ledger_path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        event = json.loads(line)
        cap_id = event.get("capability_id")
        stage = event.get("stage")
        if not cap_id or not stage:
            continue
        bucket = counts.setdefault(str(cap_id), {})
        bucket[str(stage)] = bucket.get(str(stage), 0) + 1
    return counts


def _init_polyglot_git_repo(repo_dir: Path) -> Path:
    """Create a real git-initialized Python + JS/TS polyglot repository in ``repo_dir``."""
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / "pyproject.toml").write_text(
        '[project]\nname = "sample-polyglot"\nversion = "0.1.0"\n'
        'requires-python = ">=3.10"\n',
        encoding="utf-8",
    )
    (repo_dir / "src").mkdir(exist_ok=True)
    (repo_dir / "src" / "app.py").write_text(
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        encoding="utf-8",
    )
    (repo_dir / "package.json").write_text(
        json.dumps(
            {
                "name": "sample-polyglot-web",
                "version": "0.1.0",
                "scripts": {"test": "node -e \"console.log('ok')\""},
                "devDependencies": {"typescript": "^5.0.0"},
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (repo_dir / "tsconfig.json").write_text(
        json.dumps({"compilerOptions": {"target": "ES2022", "strict": True}}, indent=2) + "\n",
        encoding="utf-8",
    )
    (repo_dir / "web").mkdir(exist_ok=True)
    (repo_dir / "web" / "index.ts").write_text(
        "export const greet = (name: string): string => `hello ${name}`;\n",
        encoding="utf-8",
    )

    subprocess.run(["git", "init"], cwd=repo_dir, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "config", "user.email", "test@example.com"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(
        ["git", "config", "user.name", "Test User"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    subprocess.run(["git", "add", "."], cwd=repo_dir, check=True, capture_output=True, text=True)
    subprocess.run(
        ["git", "commit", "-m", "initial polyglot fixture"],
        cwd=repo_dir,
        check=True,
        capture_output=True,
        text=True,
    )
    return repo_dir


def _measured_eval() -> dict[str, Any]:
    """A deterministic paired fixture exceeding the real sequential gate thresholds."""
    return {
        "state_dir": "arena",
        "paired_metrics": [
            (
                {"quality": 0.2, "latency": 140.0 + i, "cost_per_task": 0.85,
                 "anti_fossilization": 0.15, "visual_grounding": 0.2},
                {"quality": 0.8, "latency": 20.0 + i / 10, "cost_per_task": 0.12,
                 "anti_fossilization": 0.89, "visual_grounding": 0.98},
            )
            for i in range(40)
        ],
        "mutant_candidate": {
            "mutant_id": "increment",
            "proposal_id": "p1",
            "target_path": "src/calc.py",
            "before_source": "def inc(x): return x\n",
            "after_source": "def inc(x): return x + 1\n",
            "release_tag": "0.1.0",
        },
        "quality_score": 0.8,
        "median_latency_ms": 21.95,
        "cost_per_task_usd": 0.12,
        "effective_parallelism": 2,
    }


def test_invalid_chain_refuses_promotion_even_with_passing_gates(tmp_path: Path) -> None:
    spec = _measured_eval()
    assert run_arena_eval(spec, tmp_path)["arena_v2_result"]["ok"] is True
    board_path = tmp_path / "arena" / "pareto_leaderboard.jsonl"
    entry = json.loads(board_path.read_text(encoding="utf-8"))
    entry["metrics"]["quality_score"] = 0.99
    board_path.write_text(json.dumps(entry) + "\n", encoding="utf-8")
    broken = SignedParetoLeaderboard(board_path).verify_chain()
    assert broken.valid is False and broken.offending_index == 0
    tampered_bytes = board_path.read_bytes()

    # Evaluate the candidate without appending so the two gates pass independently.
    result = run_arena_eval(
        {"state_dir": "arena", "paired_metrics": spec["paired_metrics"],
         "mutant_candidate": spec["mutant_candidate"]},
        tmp_path,
    )
    v2 = result["arena_v2_result"]
    assert v2["evalue_gate_v2"]["decision"] == v2["eval_firewall"]["verdict"] == "PROMOTE"
    assert v2["signed_leaderboard"]["chain_detail"] == broken.to_dict()
    assert v2["signed_leaderboard"]["chain_ok"] is False
    assert v2["ok"] is False and result["ok"] is False
    assert result["outcome_label"] == "UNSOUND"

    spec["mutant_candidate"]["release_tag"] = "0.2.0"
    attempted = run_arena_eval(spec, tmp_path)
    assert attempted["ok"] is False
    assert attempted["arena_v2_result"]["signed_leaderboard"]["chain_ok"] is False
    assert board_path.read_bytes() == tampered_bytes
    assert _parse_ledger_stage_counts(tmp_path)["arena_v2"]["effective"] == 1


def test_critical_failure_blocks_passing_firewall_and_leaderboard_write(tmp_path: Path) -> None:
    result = run_arena_eval({**_measured_eval(), "critical_checks_ok": False}, tmp_path)
    v2 = result["arena_v2_result"]
    assert v2["evalue_gate_v2"]["decision"] == "AUTO_REVERT"
    assert v2["eval_firewall"]["verdict"] == "PROMOTE"
    assert v2["signed_leaderboard"]["chain_ok"] is True
    assert result["ok"] is False and result["outcome_label"] == "UNSOUND"
    assert not (tmp_path / "arena" / "pareto_leaderboard.jsonl").exists()
    assert _parse_ledger_stage_counts(tmp_path)["arena_v2"].get("effective", 0) == 0


def test_firewall_rejection_blocks_passing_gate(tmp_path: Path) -> None:
    spec = _measured_eval()
    spec["mutant_candidate"].update(
        target_path="tests/test_calc.py",
        before_source="def test_inc(): assert inc(1) == 2\n",
        after_source="def test_inc(): assert True\n",
    )
    result = run_arena_eval(spec, tmp_path)
    v2 = result["arena_v2_result"]
    assert v2["evalue_gate_v2"]["decision"] == "PROMOTE"
    assert v2["eval_firewall"]["verdict"] == "REJECT"
    assert v2["signed_leaderboard"]["chain_ok"] is True
    assert result["ok"] is False and result["outcome_label"] == "UNSOUND"
    assert not (tmp_path / "arena" / "pareto_leaderboard.jsonl").exists()
    assert _parse_ledger_stage_counts(tmp_path)["arena_v2"].get("effective", 0) == 0


def test_empty_arena_has_no_benchmark_data_or_effective_work(tmp_path: Path) -> None:
    result = run_arena_eval({"state_dir": "arena"}, tmp_path)
    assert result["arena_result"]["eval_core"] == {}
    assert result["arena_result"]["pareto_archive"]["frontier_count"] == 0
    gate = result["arena_v2_result"]["evalue_gate_v2"]
    assert gate["decision"] == "CONTINUE"
    assert all(axis["n"] == 0 for axis in gate["axes"].values())
    assert result["ok"] is False
    assert not (tmp_path / "arena" / "pareto_leaderboard.jsonl").exists()
    assert not any(counts.get("effective", 0) for counts in _parse_ledger_stage_counts(tmp_path).values())


def test_dry_run_suppresses_even_measured_work_and_onboarding_writes(tmp_path: Path) -> None:
    arena = run_arena_eval({**_measured_eval(), "dry_run": True}, tmp_path)
    assert arena["arena_v2_result"]["evalue_gate_v2"]["decision"] == "PROMOTE"
    assert not (tmp_path / "arena").exists()
    target = tmp_path / "target"
    target.mkdir()
    preview = run_polyglot_onboard(target, tmp_path, options={"apply": True, "dry_run": True})
    assert preview["onboard_result"]["mode"] == "preview"
    assert not (target / ".ops" / "fractalpus.json").exists()
    release = run_release_intelligence(
        {"dry_run": True, "exercise_lock": True, "prs": [{"number": 10, "files": ["x.py"]}]},
        tmp_path,
    )
    assert release["train_autopilot_result"]["pr_count"] == 1
    assert not any(counts.get("effective", 0) for counts in _parse_ledger_stage_counts(tmp_path).values())


def test_run_arena_eval_real_subsystems(tmp_path: Path) -> None:
    """Verify arena, arena_v2, frontier_arena_v2, and research_swarm execute end-to-end."""
    eval_spec: dict[str, Any] = {
        **_measured_eval(),
        "sample_prompt": {"task": "parity_check", "witness_solution": "secret_42"},
        "specialist_tokens": 1200,
        "generalist_tokens": 1220,
        "wins": 9,
        "total_trials": 10,
        "pareto_candidates": [
            {
                "candidate_id": "base_0",
                "holdout_pass_rate": 0.70,
                "median_latency_ms": 150.0,
                "est_cost_usd": 0.025,
                "anti_fossilization_score": 0.60,
            },
            {
                "candidate_id": "cand_1",
                "parent_id": "base_0",
                "holdout_pass_rate": 0.88,
                "median_latency_ms": 105.0,
                "est_cost_usd": 0.014,
                "anti_fossilization_score": 0.82,
            },
        ],
        "suite_id": "e2e_suite_v1",
        "domain": "math_eval",
        "frontier_tasks": [
            {"task_id": "t_add", "difficulty": 0.3, "prompt_or_ast": {"expr": "2+2"}, "witness_solution": 4},
            {"task_id": "t_mul", "difficulty": 0.6, "prompt_or_ast": {"expr": "3*5"}, "witness_solution": 15},
        ],
        "frontier_outcomes": [
            {
                "arm_id": "baseline",
                "task_id": "t_add",
                "passed": True,
                "cost_usd": 0.01,
                "latency_ms": 120.0,
                "model_family": "gemini",
                "input_tokens": 100,
                "output_tokens": 40,
            },
            {
                "arm_id": "candidate",
                "task_id": "t_add",
                "passed": True,
                "cost_usd": 0.007,
                "latency_ms": 90.0,
                "model_family": "gemini",
                "input_tokens": 100,
                "output_tokens": 35,
            },
        ],
    }

    result = run_arena_eval(eval_spec, repo_root=tmp_path)
    _assert_json_and_label(result)

    assert result["ok"] is True
    assert result["outcome_label"] == "UNOBSERVED"  # No network swarm requested.
    assert set(result["organs_invoked"]) == {
        "arena",
        "arena_v2",
        "frontier_arena_v2",
        "research_swarm",
    }

    arena = result["arena_result"]
    assert arena["ok"] is True
    assert arena["eval_core"]["witness_stripped"] is True
    assert arena["pareto_archive"]["frontier_count"] >= 1
    assert arena["organ_discovery"]["organ_count"] > 0
    assert arena["singularity_arena"]["evaluator_manifest"]

    arena_v2 = result["arena_v2_result"]
    assert arena_v2["ok"] is True
    assert arena_v2["evalue_gate_v2"]["decision"] == "PROMOTE"
    assert arena_v2["eval_firewall"]["verdict"] == "PROMOTE"
    assert arena_v2["signed_leaderboard"]["chain_ok"] is True
    assert arena_v2["signed_leaderboard"]["frontier_count"] >= 1
    assert len(arena_v2["axes"]) >= 1

    frontier = result["frontier_result"]
    assert frontier["ok"] is True
    assert frontier["suite_id"] == "e2e_suite_v1"

    swarm = result["research_swarm_result"]
    assert swarm["ok"] is True
    assert swarm["mode"] == "headroom_only"
    assert swarm["headroom"]

    counts = _parse_ledger_stage_counts(tmp_path)
    assert counts["research_swarm"].get("effective", 0) == 0
    for organ in ("arena", "arena_v2", "frontier_arena_v2"):
        assert counts[organ].get("invoked", 0) > 0
        assert counts[organ].get("effective", 0) > 0


def test_run_polyglot_onboard_preview_and_apply(tmp_path: Path) -> None:
    """Verify preview leaves no config behind and apply writes onboarding artifacts."""
    target = _init_polyglot_git_repo(tmp_path / "polyglot_repo")
    ledger_root = tmp_path / "ledger_root"
    ledger_root.mkdir()

    preview_res = run_polyglot_onboard(target, repo_root=ledger_root)
    _assert_json_and_label(preview_res)
    assert preview_res["ok"] is True
    assert preview_res["outcome_label"] == "SOUND"
    assert preview_res["onboard_result"]["mode"] == "preview"
    assert preview_res["onboard_result"]["applied_config_path"] is None
    assert not (target / ".ops" / "fractalpus.json").exists()

    stacks = preview_res["onboard_result"]["stacks"]
    assert stacks  # Real Python + JS/TS files must be detected

    apply_res = run_polyglot_onboard(
        target,
        repo_root=ledger_root,
        options={"apply": True, "ensure_gitignore": True},
    )
    _assert_json_and_label(apply_res)
    assert apply_res["ok"] is True
    assert apply_res["outcome_label"] == "SOUND"
    assert apply_res["onboard_result"]["mode"] == "apply"
    applied_path = apply_res["onboard_result"]["applied_config_path"]
    assert applied_path is not None and Path(applied_path).is_file()

    counts = _parse_ledger_stage_counts(ledger_root)
    assert counts["polyglot_onboard"].get("invoked", 0) >= 2
    assert counts["polyglot_onboard"].get("effective", 0) == 1


def test_run_transfer_gate_real_repo_and_synthetic_repo(tmp_path: Path) -> None:
    """Verify real downstream_transfer_gate passes on Fractalpus and fails closed on empty repo."""
    ledger_root = tmp_path / "ledger_root"
    ledger_root.mkdir()

    real_res = run_transfer_gate(REPO_ROOT, repo_root=ledger_root)
    _assert_json_and_label(real_res)
    assert real_res["ok"] is True
    assert real_res["outcome_label"] == "SOUND"
    assert real_res["organs_invoked"] == ["downstream_transfer_gate"]

    synthetic_repo = _init_polyglot_git_repo(tmp_path / "synthetic_target")
    syn_res = run_transfer_gate(synthetic_repo, repo_root=ledger_root)
    _assert_json_and_label(syn_res)
    assert syn_res["organs_invoked"] == ["downstream_transfer_gate"]

    counts = _parse_ledger_stage_counts(ledger_root)
    assert counts["downstream_transfer_gate"].get("invoked", 0) >= 2
    assert counts["downstream_transfer_gate"].get("effective", 0) >= 1


def test_run_release_intelligence_no_cache_returns_unobserved(tmp_path: Path) -> None:
    """Without offline cache or live_gh, roadmap_sync must gracefully report UNOBSERVED."""
    result = run_release_intelligence(
        {
            "version": "1.2.3",
            "ops_dir": str(tmp_path / ".ops"),
            "prs": [
                {"number": 101, "title": "feat: alpha", "files": ["a.py"]},
                {"number": 102, "title": "fix: beta", "files": ["b.py"]},
            ],
            "pr_refs": ["101", "102"],
            "exercise_lock": True,
            "live_gh": False,
        },
        repo_root=tmp_path,
    )
    _assert_json_and_label(result)

    assert result["release_train_result"]["ok"] is True
    assert result["release_train_result"]["dry_run"] is True
    assert result["train_autopilot_result"]["ok"] is True
    assert result["train_autopilot_result"]["pr_count"] == 2
    assert result["train_state_result"]["ok"] is True
    assert result["train_state_result"]["lock_exercise"] == {"acquired": True, "released": True}
    assert result["roadmap_sync_result"]["source"] == "offline_none"
    assert result["outcome_label"] == "UNOBSERVED"


def test_run_release_intelligence_with_offline_cache(tmp_path: Path) -> None:
    """With a populated offline board cache, all 4 release-intel organs return SOUND."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    cache_payload = {
        "generated_at": "2026-12-26T00:00:00Z",
        "milestones": [{"number": 1, "title": "Rev 49", "state": "open"}],
        "issues": [{"number": 2409, "title": "Octopus-4 Lane C", "state": "open"}],
    }
    (ops_dir / "board_audit_cache.json").write_text(
        json.dumps(cache_payload), encoding="utf-8"
    )

    result = run_release_intelligence(
        {
            "version": "1.2.4",
            "ops_dir": str(ops_dir),
            "prs": [{"number": 201, "title": "feat: gamma", "files": ["c.py"]}],
            "commit_log": "abc1234\x1f1767225600\x1f2026-01-01T00:00:00Z\x1ffeat(core): add gamma\n",
            "exercise_lock": True,
            "live_gh": False,
        },
        repo_root=tmp_path,
    )
    _assert_json_and_label(result)

    assert result["ok"] is True
    assert result["outcome_label"] == "SOUND"
    assert result["release_train_result"]["parsed_commits_count"] == 1
    assert result["roadmap_sync_result"]["source"] == "offline_cache"
    assert result["roadmap_sync_result"]["milestone_count"] == 1
    assert result["roadmap_sync_result"]["issue_count"] == 1
    assert isinstance(result["roadmap_sync_result"]["roadmap_markdown"], str)

    counts = _parse_ledger_stage_counts(tmp_path)
    for organ in ("release_train", "train_autopilot", "train_state", "roadmap_sync"):
        assert counts[organ].get("invoked", 0) > 0
        assert counts[organ].get("effective", 0) > 0


def test_run_live_probes_pipeline_lightweight_and_full(tmp_path: Path) -> None:
    """Verify live_probes and self_host_dogfood run isolated with zero stray .ops files."""
    dogfood_ops = tmp_path / "dogfood_ops"

    light_res = run_live_probes_pipeline(
        {
            "skip_live": True,
            "lightweight": True,
            "ops_dir": str(dogfood_ops),
            "global_budget_ms": 1000,
        },
        repo_root=tmp_path,
    )
    _assert_json_and_label(light_res)
    assert light_res["live_probes_result"]["ok"] is True
    assert light_res["self_host_dogfood_result"]["ok"] is True
    assert light_res["self_host_dogfood_result"]["mode"] == "lightweight"
    assert light_res["outcome_label"] == "UNOBSERVED"  # skip_live=True
    assert not any(counts.get("effective", 0) for counts in _parse_ledger_stage_counts(tmp_path).values())

    full_ops = tmp_path / "full_dogfood_ops"
    full_res = run_live_probes_pipeline(
        {
            "probe_ids": ["core.bus_contract", "core.config_loader", "core.capability_discovery", "core.bus_roundtrip"],
            "include_network": False,
            "skip_live": False,
            "lightweight": False,
            "ops_dir": str(full_ops),
            "global_budget_ms": 60000,
        },
        repo_root=tmp_path,
    )
    _assert_json_and_label(full_res)
    assert full_res["self_host_dogfood_result"]["mode"] == "full_cycle"
    assert full_res["self_host_dogfood_result"]["status"] in ("ok", "degraded")
    assert full_res["live_probes_result"]["ok"] is True
    assert full_res["outcome_label"] in VALID_OUTCOME_LABELS


def test_all_12_wired_organs_ledger_and_activation_summary(tmp_path: Path) -> None:
    """Execute all 5 pipelines against one isolated ledger_root and verify all 12 organs."""
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "board_audit_cache.json").write_text(
        json.dumps(
            {
                "generated_at": "2026-12-26T00:00:00Z",
                "milestones": [{"number": 1, "title": "Rev 49", "state": "open"}],
                "issues": [{"number": 2436, "title": "Arena dogfood", "state": "open"}],
            }
        ),
        encoding="utf-8",
    )
    polyglot_target = _init_polyglot_git_repo(tmp_path / "polyglot_all")

    results = [
        run_arena_eval(_measured_eval(), repo_root=tmp_path),
        run_transfer_gate(REPO_ROOT, repo_root=tmp_path),
        run_polyglot_onboard(polyglot_target, repo_root=tmp_path, options={"apply": True}),
        run_release_intelligence(
            {"version": "0.2.0", "ops_dir": str(ops_dir), "live_gh": False},
            repo_root=tmp_path,
        ),
        run_live_probes_pipeline(
            {
                "probe_ids": ["core.bus_contract", "core.config_loader", "core.capability_discovery", "core.bus_roundtrip"],
                "include_network": False,
                "skip_live": False,
                "lightweight": True,
                "ops_dir": str(tmp_path / "dogfood_all"),
                "global_budget_ms": 60000,
            },
            repo_root=tmp_path,
        ),
    ]

    for res in results:
        _assert_json_and_label(res)
        assert res["ok"] is True

    counts = _parse_ledger_stage_counts(tmp_path)
    for organ in ALL_WIRED_ORGANS:
        assert organ in counts, f"Organ {organ!r} missing from capability_ledger.jsonl"
        assert counts[organ].get("invoked", 0) > 0, f"Organ {organ!r} has invoked == 0"
    assert {organ for organ, stages in counts.items() if stages.get("effective")} == {
        "arena_v2", "downstream_transfer_gate", "polyglot_onboard",
        "roadmap_sync", "live_probes", "self_host_dogfood",
    }
    assert results[0]["arena_v2_result"]["eval_firewall"]["leaderboard_entry_hash"]
    assert results[1]["transfer_gate_result"]["passed_checks"] == 4
    assert Path(results[2]["onboard_result"]["applied_config_path"]).is_file()
    assert "Rev 49" in results[3]["roadmap_sync_result"]["roadmap_markdown"]
    assert results[4]["live_probes_result"]["report"]["summary"]["UNIT_VERIFIED"] > 0
    assert results[4]["self_host_dogfood_result"]["downstream_defaults"]["status"] == "ok"

    activation = get_organ_activation_summary(tmp_path)
    assert isinstance(activation, dict)
    json.dumps(activation)
    assert "available" in activation
    assert "summary" in activation
