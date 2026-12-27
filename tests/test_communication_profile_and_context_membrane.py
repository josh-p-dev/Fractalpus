"""Behavioral tests for S4-3: Persistent communication_profile & Context Membrane (#2686, #2703)."""

from __future__ import annotations

import json
import os
from pathlib import Path
import subprocess
import sys
import time
from typing import Any

import pytest

from fractalpus.context_membrane import (
    CONSUMER_ROLES,
    EvidenceShard,
    evaluate_joint_sufficiency,
    extract_shards_from_raw_output,
    project_for_consumer,
)
from fractalpus.humanizer.bridge import (
    CommunicationProfile,
    extract_locked_receipts,
    humanize_done_or_handoff,
    humanize_with_profile,
    load_communication_profile,
    project_context_for_consumer,
    verify_locked_receipts,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def test_communication_profile_precedence_and_fail_open(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    user_cfg = tmp_path / "user_config.json"
    user_cfg.write_text(
        json.dumps(
            {
                "communication_profile": {
                    "humanize_reports": True,
                    "metaphor": "pit_crew",
                    "audience": "executive",
                    "style": "executive_plain",
                }
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(user_cfg))

    repo = tmp_path / "repo"
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "communication_profile": {
                    "metaphor": "organism",
                    "max_hook_budget_ms": 35.0,
                }
            }
        ),
        encoding="utf-8",
    )
    (ops_dir / "fractalpus.local.json").write_text(
        json.dumps(
            {
                "communication_profile": {
                    "style": "warm_banter",
                    "enable_llm_escalation": True,
                }
            }
        ),
        encoding="utf-8",
    )

    loaded = load_communication_profile(repo_root=repo)
    assert loaded.humanize_reports is True
    assert loaded.metaphor == "organism"
    assert loaded.audience == "executive"
    assert loaded.style == "warm_banter"
    assert loaded.max_hook_budget_ms == 35.0
    assert loaded.enable_llm_escalation is True
    assert loaded.source == "repo_local"

    explicit_cfg = tmp_path / "explicit.json"
    explicit_cfg.write_text(
        json.dumps({"communication_profile": {"metaphor": "kitchen", "humanize_reports": False}}),
        encoding="utf-8",
    )
    with_explicit = load_communication_profile(repo_root=repo, config_path=explicit_cfg)
    assert with_explicit.metaphor == "kitchen"
    assert with_explicit.humanize_reports is False
    assert with_explicit.source == "config_path"

    with_override = load_communication_profile(
        repo_root=repo,
        config_path=explicit_cfg,
        overrides={"humanize_reports": True, "metaphor": "pit_crew"},
    )
    assert with_override.humanize_reports is True
    assert with_override.metaphor == "pit_crew"
    assert with_override.source == "overrides"

    # Corrupt JSON must fail-open cleanly to defaults.
    corrupt_cfg = tmp_path / "corrupt.json"
    corrupt_cfg.write_text("{not valid json", encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(corrupt_cfg))
    empty_repo = tmp_path / "empty_repo"
    empty_repo.mkdir()
    fallback = load_communication_profile(repo_root=empty_repo, config_path=corrupt_cfg)
    assert fallback.humanize_reports is False
    assert fallback.metaphor == "kitchen"


def test_blood_s0_claim_locking_and_hostile_llm_fallback() -> None:
    sha40 = "a1b2c3d4e5f60718293a4b5c6d7e8f9012345678"
    sha8 = "deadbeef"
    original = (
        f"The orchestrator merged #2686 and #2703 at commit {sha40} (short {sha8}) "
        "in fractalpus/humanizer/worktree_bridge.py and hooks/stop_push_hook.py "
        "with exit_code=0, 5/5 checks (48.8% faster, $0.00 cost), ignoring 12345678."
    )

    extracted = extract_locked_receipts(original)
    assert sha40 in extracted["shas"]
    assert sha8 in extracted["shas"]
    assert "12345678" not in extracted["shas"]  # pure decimal excluded
    assert "#2686" in extracted["refs"] and "#2703" in extracted["refs"]
    assert "exit_code=0" in extracted["exit_codes"]
    assert {"5/5", "48.8%", "$0.00"}.issubset(set(extracted["counts"]))
    assert "fractalpus/humanizer/worktree_bridge.py" in extracted["file_paths"]
    assert "hooks/stop_push_hook.py" in extracted["file_paths"]

    # Passthrough when humanize_reports=False.
    disabled = humanize_with_profile(original, profile=CommunicationProfile(humanize_reports=False))
    assert disabled["humanized"] is False
    assert disabled["text"] == original
    assert disabled["claims_preserved"] is True
    assert disabled["claims_preserved_ratio"] == 1.0

    # Deterministic rewrite translates jargon while preserving file path containing 'worktree'.
    profile_det = CommunicationProfile(humanize_reports=True, metaphor="kitchen", style="warm_banter")
    det_res = humanize_with_profile(original, profile=profile_det, deterministic=True)
    assert det_res["humanized"] is True
    assert "head chef" in det_res["text"].lower()
    assert "fractalpus/humanizer/worktree_bridge.py" in det_res["text"]
    assert det_res["claims_preserved"] is True
    assert det_res["claims_preserved_ratio"] == 1.0
    assert verify_locked_receipts(original, det_res["text"])["preserved"] is True

    # Hostile LLM mock that mutates SHA and drops exit_code / percentage must trigger S0 fallback.
    def hostile_llm(_prompt: str, _system: str) -> str:
        return "Everything shipped great in the kitchen! Commit 00000000 worked with zero errors."

    profile_llm = CommunicationProfile(
        humanize_reports=True,
        metaphor="pit_crew",
        enable_llm_escalation=True,
        preserve_exact_receipts=True,
    )
    guarded = humanize_with_profile(
        original,
        profile=profile_llm,
        deterministic=False,
        llm_fn=hostile_llm,
    )
    assert guarded["humanized"] is True
    assert guarded["fallback_used"] is True
    assert guarded["claims_preserved"] is True
    assert guarded["claims_preserved_ratio"] == 1.0
    assert verify_locked_receipts(original, guarded["text"])["preserved"] is True
    assert sha40 in guarded["text"]
    assert "exit_code=0" in guarded["text"]

    # Jev fidelity rejection also falls back deterministically.
    jev_rejected = humanize_with_profile(
        original,
        profile=profile_llm,
        deterministic=False,
        llm_fn=lambda _p, _s: det_res["text"],
        jev_fidelity_fn=lambda _orig, _cand: {"preserved": False, "score": 0.1},
    )
    assert jev_rejected["fallback_used"] is True
    assert jev_rejected["claims_preserved"] is True

    # DONE/handoff helper preserves exact receipts without mutating input dict.
    done_payload = {
        "summary": "Orchestrator finished #2686 in hooks/stop_push_hook.py with 5/5 green.",
        "commit_sha": sha40,
        "exit_code": 0,
    }
    snapshot = dict(done_payload)
    digest = humanize_done_or_handoff(done_payload, profile=profile_det, deterministic=True)
    assert done_payload == snapshot
    assert digest["humanized"] is True
    assert digest["claims_preserved"] is True
    assert sha40 in digest["digest"]
    assert "#2686" in digest["digest"]


def test_stop_push_hook_isolated_stdlib_fastpath_and_fail_open(tmp_path: Path) -> None:
    cfg = tmp_path / "comm.json"
    cfg.write_text(
        json.dumps(
            {
                "communication_profile": {
                    "humanize_reports": True,
                    "metaphor": "pit_crew",
                    "style": "warm_banter",
                }
            }
        ),
        encoding="utf-8",
    )
    sha = "abcdef1234567890abcdef1234567890abcdef12"
    script = (
        "import importlib.util, json, sys, time\n"
        "hook_path, cfg_path, sha = sys.argv[1], sys.argv[2], sys.argv[3]\n"
        "spec = importlib.util.spec_from_file_location('stop_push_hook', hook_path)\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "payload = {\n"
        "  'summary': f'The orchestrator cleared #2686 in hooks/stop_push_hook.py with exit_code=0',\n"
        "  'commit_sha': sha,\n"
        "  'exit_code': 0,\n"
        "}\n"
        "t0 = time.perf_counter()\n"
        "digest = mod.enrich_handoff_digest(payload, config_path=cfg_path)\n"
        "elapsed_ms = (time.perf_counter() - t0) * 1000.0\n"
        "bad = mod.enrich_handoff_digest('not-a-mapping', config_path=cfg_path)\n"
        "print(json.dumps({'digest': digest, 'elapsed_ms': elapsed_ms, 'bad': bad}))\n"
    )
    env = dict(
        os.environ,
        PYTHONPATH="",
        PYTHONNOUSERSITE="1",
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            script,
            str(REPO_ROOT / "hooks" / "stop_push_hook.py"),
            str(cfg),
            sha,
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    digest = out["digest"]
    assert digest is not None
    assert digest["humanized"] is True
    assert digest["claims_preserved"] is True
    assert digest["claims_preserved_ratio"] == 1.0
    assert sha in digest["digest"]
    assert "#2686" in digest["digest"]
    assert "exit_code=0" in digest["digest"]
    assert "race engineer" in digest["digest"].lower()
    assert out["elapsed_ms"] < 50.0
    assert out["bad"] is None

    # Also test main() CLI entrypoint under -I -S -B.
    proc_main = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(REPO_ROOT / "hooks" / "stop_push_hook.py")],
        cwd=str(tmp_path),
        env=env,
        input=json.dumps({"event": "Stop", "cwd": str(tmp_path), "summary": "Done #2686"}),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc_main.returncode == 0, proc_main.stderr
    resp = json.loads(proc_main.stdout)
    assert resp.get("decision") == "allow"


def test_humanizer_investigate_never_hangs_on_open_non_tty_stdin_and_explicit_dash_reads_stdin(
    tmp_path: Path,
) -> None:
    env = dict(os.environ, PYTHONPATH=str(REPO_ROOT))
    # Open a non-TTY pipe for stdin and DO NOT close it while investigate runs.
    proc = subprocess.Popen(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "humanizer",
            "investigate",
            "--topic",
            "Non-TTY Pipe Safety",
            "--repo-root",
            str(tmp_path),
            "--deterministic",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        t0 = time.perf_counter()
        # Wait for process exit WITHOUT closing proc.stdin!
        rc = proc.wait(timeout=15.0)
        elapsed = time.perf_counter() - t0
        stdout = proc.stdout.read() if proc.stdout else ""
        stderr = proc.stderr.read() if proc.stderr else ""
    finally:
        if proc.poll() is None:
            proc.kill()
        if proc.stdin:
            proc.stdin.close()

    assert rc == 0, f"CLI failed (rc={rc}): {stderr}"
    assert elapsed < 15.0
    payload = json.loads(stdout)
    assert payload["standalone_outside_harness"] is True
    assert payload["claims_preserved_ratio"] == 1.0
    assert isinstance(payload.get("prose"), str) and payload["prose"].strip()

    # Explicit `--input -` MUST still read from stdin.
    proc_dash = subprocess.run(
        [
            sys.executable,
            "-B",
            "-m",
            "fractalpus.cli",
            "humanizer",
            "investigate",
            "--topic",
            "Explicit Stdin Check",
            "--input",
            "-",
            "--repo-root",
            str(tmp_path),
            "--deterministic",
            "--json",
        ],
        cwd=str(REPO_ROOT),
        env=env,
        input="PR #2686 is MERGED with 5/5 checks passing.",
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc_dash.returncode == 0, proc_dash.stderr
    dash_out = json.loads(proc_dash.stdout)
    assert "#2686" in dash_out["prose"]
    assert "5/5" in dash_out["prose"]


def test_context_membrane_consumer_role_projections_and_bridge() -> None:
    shards = [
        EvidenceShard(
            shard_id="receipt_1",
            kind="receipt",
            text="PR #2703 commit a1b2c3d4e5f60718293a4b5c6d7e8f9012345678 exit_code=1",
            source_path="fractalpus/context_membrane/joint_sufficiency.py",
        ),
        EvidenceShard(
            shard_id="diff_1",
            kind="pr_diff",
            text="diff --git a/fractalpus/app.py b/fractalpus/app.py\n+def handle(x): return x",
            source_path="fractalpus/app.py",
            coupled_with=("ci_1",),
        ),
        EvidenceShard(
            shard_id="ci_1",
            kind="ci_failure",
            text="CI workflow failed: pytest exit code 1 on test_app.py",
            source_path="tests/test_app.py",
            coupled_with=("diff_1",),
        ),
        EvidenceShard(
            shard_id="fail_1",
            kind="failing_assertion",
            text="AssertionError: expected status 200 got 500 in tests/test_app.py",
            source_path="tests/test_app.py",
            line_range="L42-L48",
            coupled_with=("fixture_1",),
        ),
        EvidenceShard(
            shard_id="fixture_1",
            kind="fixture_setup",
            text="@pytest.fixture def client(): return TestClient(auth=False)",
            source_path="tests/conftest.py",
            line_range="L10-L18",
            coupled_with=("fail_1",),
        ),
        EvidenceShard(
            shard_id="disprove_1",
            kind="disproving_experiment",
            text="Disproving experiment: auth=True passes 5/5 requests; root cause is fixture_1.",
            source_path="tests/test_app.py",
        ),
        EvidenceShard(
            shard_id="noise_1",
            kind="raw_log",
            text="INFO heartbeat tick\n" * 60,
        ),
    ]

    projections = {
        role: project_for_consumer(shards, consumer_role=role, max_bytes=2048)
        for role in CONSUMER_ROLES
    }

    for role, proj in projections.items():
        assert proj.consumer_role == role
        assert proj.decision == "act"
        assert f"[MEMBRANE:{role}]" in proj.projected_text
        assert proj.bytes_saved > 0
        assert "noise_1" not in proj.included_shard_ids

    # Each consumer receives tailored evidence.
    assert "receipt_1" in projections["l0_strategy"].included_shard_ids
    assert "diff_1" in projections["cos_merge"].included_shard_ids
    assert "ci_1" in projections["cos_merge"].included_shard_ids
    assert "disprove_1" in projections["skeptic_audit"].included_shard_ids
    assert "fail_1" in projections["builder_debug"].included_shard_ids
    assert "fixture_1" in projections["builder_debug"].included_shard_ids
    assert len({p.projected_text for p in projections.values()}) == 4

    # Bridge helper works fail-open on raw tool output too.
    raw_log = (
        "diff --git a/fractalpus/x.py b/fractalpus/x.py\n"
        "AssertionError: mismatch at fractalpus/x.py\n"
        "@pytest.fixture\n"
        "def sample_fixture(): pass\n"
        "PR #2703 commit deadbeef1234 exit_code=1\n"
        + ("DEBUG verbose filler line\n" * 80)
    )
    extracted = extract_shards_from_raw_output(raw_log)
    assert any(s.kind == "failing_assertion" for s in extracted)
    assert any(s.kind == "fixture_setup" for s in extracted)
    bridged = project_context_for_consumer(raw_log, consumer_role="builder_debug", max_bytes=1024)
    assert bridged is not None
    assert bridged["decision"] == "act"
    assert bridged["bytes_saved"] > 0


def test_counterfactual_perturbation_breaks_joint_sufficiency_hold_and_escalate() -> None:
    fail_shard = EvidenceShard(
        shard_id="fail_1",
        kind="failing_assertion",
        text="AssertionError: expected 200 got 401",
        coupled_with=("fixture_1",),
        cone_id="cone_auth",
    )
    fixture_shard = EvidenceShard(
        shard_id="fixture_1",
        kind="fixture_setup",
        text="@pytest.fixture def token(): return 'expired'",
        coupled_with=("fail_1",),
        cone_id="cone_auth",
    )

    # Baseline: both coupled intra-cone shards present -> "act".
    ok_proj = project_for_consumer(
        [fail_shard, fixture_shard],
        consumer_role="builder_debug",
        available_shard_ids=("fail_1", "fixture_1"),
    )
    assert ok_proj.decision == "act"
    assert ok_proj.missing_coupled_shards == ()
    assert ok_proj.cross_cone_conflicts == ()

    # Counterfactual 1: drop coupled intra-cone fixture -> flips "act" -> "hold".
    hold_proj = project_for_consumer(
        [fail_shard, fixture_shard],
        consumer_role="builder_debug",
        available_shard_ids=("fail_1",),
    )
    assert hold_proj.decision == "hold"
    assert "fixture_1" in hold_proj.missing_coupled_shards
    assert any("fixture_1" in hint for hint in hold_proj.pull_hints)

    # Counterfactual 2: irreducible cross-cone coupling -> flips "act" -> "escalate".
    cross_cone_fixture = EvidenceShard(
        shard_id="fixture_remote",
        kind="fixture_setup",
        text="@pytest.fixture def billing_db(): ...",
        coupled_with=("fail_1",),
        cone_id="cone_billing",
    )
    fail_cross = EvidenceShard(
        shard_id="fail_1",
        kind="failing_assertion",
        text="AssertionError: billing webhook rejected auth token",
        coupled_with=("fixture_remote",),
        cone_id="cone_auth",
    )
    esc_proj = project_for_consumer(
        [fail_cross, cross_cone_fixture],
        consumer_role="builder_debug",
    )
    assert esc_proj.decision == "escalate"
    assert len(esc_proj.cross_cone_conflicts) >= 1
    assert any("cone_billing" in c for c in esc_proj.cross_cone_conflicts)

    # Counterfactual 3: disproving_experiment contradicting requirement across cones -> "escalate".
    req_shard = EvidenceShard(
        shard_id="req_1",
        kind="requirement",
        text="MUST keep latency under 50ms",
        cone_id="cone_api",
    )
    disp_shard = EvidenceShard(
        shard_id="disp_1",
        kind="disproving_experiment",
        text="Disproving experiment: downstream DB lock adds 180ms",
        cone_id="cone_storage",
    )
    eval_res = evaluate_joint_sufficiency([req_shard, disp_shard], consumer_role="skeptic_audit")
    assert eval_res["decision"] == "escalate"
    assert any("disproving_cross_cone" in c for c in eval_res["cross_cone_conflicts"])


def test_tool_output_spooled_filter_consumer_role_enrichment(tmp_path: Path) -> None:
    import hooks.tool_output_spooled_filter as spool_mod

    spool_dir = tmp_path / ".ops" / "tool_spools"
    ledger_path = tmp_path / ".ops" / "routing_ledger.jsonl"
    oversized = (
        "diff --git a/fractalpus/mod.py b/fractalpus/mod.py\n"
        "AssertionError: expected 1 got 2 in tests/test_mod.py\n"
        "@pytest.fixture\n"
        "def mod_fixture(): return 2\n"
        "PR #2703 commit deadbeef1234 exit_code=1\n"
        + ("INFO routine log line\n" * 400)
    )

    res = spool_mod.filter_tool_output(
        oversized,
        threshold_bytes=256,
        spool_dir=spool_dir,
        ledger_path=ledger_path,
        live=False,
        consumer_role="builder_debug",
    )
    assert res["spooled"] is True
    assert "membrane_projection" in res
    assert res["membrane_projection"]["consumer_role"] == "builder_debug"
    assert res["membrane_projection"]["decision"] == "act"
    assert res["membrane_projection"]["bytes_saved"] > 0

    # Existing callers omitting consumer_role remain unchanged (no membrane_projection key).
    res_plain = spool_mod.filter_tool_output(
        oversized + "\nextra_unique_line\n",
        threshold_bytes=256,
        spool_dir=spool_dir,
        ledger_path=ledger_path,
        live=False,
    )
    assert res_plain["spooled"] is True
    assert "membrane_projection" not in res_plain

    # handle_post_tool_use reads consumer_role from payload.
    hook_res = spool_mod.handle_post_tool_use(
        {
            "cwd": str(tmp_path),
            "tool_output": oversized + "\nsecond_unique_line\n",
            "consumer_role": "cos_merge",
        },
        threshold_bytes=256,
        spool_dir=spool_dir,
        ledger_path=ledger_path,
        offline=True,
    )
    assert hook_res is not None
    assert "membrane_projection" in hook_res
    assert hook_res["membrane_projection"]["consumer_role"] == "cos_merge"

    # Dedup cache hit for a roleless caller MUST NOT leak a previous consumer's projection.
    dedup_plain = spool_mod.filter_tool_output(
        oversized,
        threshold_bytes=256,
        spool_dir=spool_dir,
        ledger_path=ledger_path,
        live=False,
    )
    assert dedup_plain.get("dedup_skipped") is True
    assert "membrane_projection" not in dedup_plain


def test_astra_p1_regressions_boundary_matching_egress_and_truncation() -> None:
    # 1. Substring mutations (#2686->#26860, exit_code=1->exit_code=10, 5/5->15/50) MUST fail verification.
    orig = "Ref #2686 failed with exit_code=1 on 5/5 checks."
    mutated = "Ref #26860 failed with exit_code=10 on 15/50 checks."
    chk = verify_locked_receipts(orig, mutated)
    assert chk["preserved"] is False
    assert {"#2686", "exit_code=1", "5/5"}.issubset(set(chk["missing"]))

    # 2. Leading-slash Unix path, 7-char hex SHA, and negative exit code survive uncorrupted.
    unix_src = "The orchestrator touched /srv/worktree/app.py at abcdefa with exit_code=-1."
    prof = CommunicationProfile(humanize_reports=True, metaphor="kitchen")
    res = humanize_with_profile(unix_src, profile=prof, deterministic=True)
    assert "/srv/worktree/app.py" in res["text"]
    assert "abcdefa" in res["text"]
    assert "exit_code=-1" in res["text"]
    assert res["claims_preserved"] is True

    # 3. Egress scrubber strips machine-local paths & synthetic secrets before LLM escalation.
    seen_prompts: list[str] = []
    fake_secret = "sk-" + "live1234567890abcdef"
    fake_path = "C:\\" + "Users\\" + "devuser\\secret.txt"
    llm_prof = CommunicationProfile(humanize_reports=True, enable_llm_escalation=True)
    humanize_with_profile(
        f"Orchestrator checked {fake_path} with token {fake_secret} for #2686.",
        profile=llm_prof,
        deterministic=False,
        llm_fn=lambda p, _s: (seen_prompts.append(p), None)[1],
    )
    assert len(seen_prompts) == 1
    assert fake_secret not in seen_prompts[0]
    assert "devuser" not in seen_prompts[0]

    # 4. Zero shards -> hold (never act), and budget truncation dropping coupled fixture -> hold.
    empty_proj = project_for_consumer([], consumer_role="builder_debug")
    assert empty_proj.decision == "hold"

    big_fail = EvidenceShard(
        shard_id="fail_big",
        kind="failing_assertion",
        text="AssertionError: " + ("x" * 300),
        coupled_with=("fixture_big",),
    )
    big_fix = EvidenceShard(
        shard_id="fixture_big",
        kind="fixture_setup",
        text="@pytest.fixture def big(): return " + ("y" * 300),
        coupled_with=("fail_big",),
    )
    tight_proj = project_for_consumer(
        [big_fail, big_fix],
        consumer_role="builder_debug",
        max_bytes=260,
    )
    assert tight_proj.decision == "hold"
    assert "fixture_big" in tight_proj.missing_coupled_shards
    assert "fixture_big" not in tight_proj.included_shard_ids


def test_p1_1_cross_cone_contradiction_escalates_for_all_four_roles() -> None:
    req_shard = EvidenceShard(
        shard_id="req_50ms",
        kind="requirement",
        text="MUST keep p99 latency under 50ms",
        cone_id="cone_api",
    )
    disp_shard = EvidenceShard(
        shard_id="disp_180ms",
        kind="disproving_experiment",
        text="Disproving experiment: downstream lock adds 180ms",
        cone_id="cone_storage",
    )
    for role in CONSUMER_ROLES:
        proj = project_for_consumer([req_shard, disp_shard], consumer_role=role)
        assert proj.decision == "escalate", f"role={role} failed to escalate: {proj}"
        assert len(proj.cross_cone_conflicts) >= 1
        assert "req_50ms" in proj.included_shard_ids
        assert "disp_180ms" in proj.included_shard_ids


def test_p1_2_late_ci_failure_not_silently_dropped_and_verified_against_full_input() -> None:
    raw_log = ("exit_code=0\n" * 1500) + "exit_code=1\n"
    shards = extract_shards_from_raw_output(raw_log)
    kinds = {s.kind for s in shards}
    assert "ci_failure" in kinds
    assert "receipt" in kinds
    ci_shard = next(s for s in shards if s.kind == "ci_failure")
    assert "exit_code=1" in ci_shard.text
    assert "exit_code=0" not in ci_shard.text

    for role in CONSUMER_ROLES:
        proj = project_for_consumer(raw_log, consumer_role=role, max_bytes=2048)
        assert "exit_code=1" in proj.projected_text
        assert proj.receipts_preserved is True

    # Under an extreme byte budget that drops exit_code=1, it MUST NOT return act + receipts_preserved=True.
    tiny = project_for_consumer(raw_log, consumer_role="l0_strategy", max_bytes=128)
    if "exit_code=1" not in tiny.projected_text:
        assert tiny.receipts_preserved is False
        assert tiny.decision != "act"


def test_p1_3_humanized_done_digest_reaches_transport_and_main_stdout(tmp_path: Path) -> None:
    import hooks.stop_push_hook as stop_hook

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    cfg = ops_dir / "fractalpus.json"
    cfg.write_text(
        json.dumps(
            {
                "communication_profile": {
                    "humanize_reports": True,
                    "metaphor": "kitchen",
                    "style": "warm_banter",
                }
            }
        ),
        encoding="utf-8",
    )

    delivered: list[dict[str, Any]] = []

    def spy_transport(*args: Any, **kwargs: Any) -> dict[str, Any]:
        delivered.append({"args": args, "kwargs": kwargs})
        return {"ok": True}

    done_path = tmp_path / "DONE.json"
    write_event = {
        "event": "PostToolUse",
        "tool_name": "Write",
        "cwd": str(tmp_path),
        "tool_input": {
            "file_path": str(done_path),
            "content": json.dumps({"summary": "orchestrator finished #19", "status": "done"}),
        },
    }
    res = stop_hook.handle_event(
        write_event,
        ops_dir=ops_dir,
        transport=spy_transport,
        config_path=cfg,
    )
    assert res.get("humanized_digest") is not None
    assert res.get("triggered") is True
    # Verify the actual outbound comms envelope written to the recipient inbox carries the humanized digest.
    inbox_file = ops_dir / "bus_inbox" / "l0.jsonl"
    assert inbox_file.is_file()
    inbox_text = inbox_file.read_text(encoding="utf-8")
    assert "head chef" in inbox_text.lower()
    assert "#19" in inbox_text

    # Also verify transport wrapper directly enriches live DONE envelopes.
    wrapped = stop_hook._wrap_transport_with_digest(spy_transport, res["humanized_digest"])
    wrapped({"kind": "DONE", "message": "orchestrator finished #19", "payload": {"done": {}}})
    assert len(delivered) == 1
    rendered = json.dumps(delivered[0], default=str)
    assert "head chef" in rendered.lower()
    assert "#19" in rendered

    # Verify main() stdout emits the humanized digest in additionalContext and humanizedDigest.
    env = dict(
        os.environ,
        PYTHONPATH="",
        PYTHONNOUSERSITE="1",
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
    )
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(REPO_ROOT / "hooks" / "stop_push_hook.py")],
        cwd=str(tmp_path),
        env=env,
        input=json.dumps(write_event),
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    stdout_payload = json.loads(proc.stdout)
    assert stdout_payload.get("decision") == "allow"
    assert "head chef" in str(stdout_payload.get("additionalContext", "")).lower()
    assert "#19" in str(stdout_payload.get("additionalContext", ""))
    assert isinstance(stdout_payload.get("humanizedDigest"), dict)
    assert "head chef" in stdout_payload["humanizedDigest"]["digest"].lower()


def test_p1_4_and_p1_5_exact_receipt_mutations_and_reversed_counts_trigger_fallback() -> None:
    prof = CommunicationProfile(
        humanize_reports=True,
        metaphor="kitchen",
        enable_llm_escalation=True,
        preserve_exact_receipts=True,
    )

    # P1-4: Mutated price ($5 -> $5.99) and mutated path (src/app.py -> archive/src/app.py.bak).
    orig_price_path = "Cost is $5 for changes in src/app.py."
    res_mut = humanize_with_profile(
        orig_price_path,
        profile=prof,
        deterministic=False,
        llm_fn=lambda _p, _s: "Cost is $5.99 for changes in archive/src/app.py.bak.",
    )
    assert res_mut["fallback_used"] is True
    assert "$5" in res_mut["text"] and "$5.99" not in res_mut["text"]
    assert "src/app.py" in res_mut["text"] and "archive/src/app.py.bak" not in res_mut["text"]

    # P1-5: Reversed test counts ("12 failed, 7 passed" -> "0 failed, 19 passed").
    orig_counts = "Suite finished: 12 failed, 7 passed."
    res_counts = humanize_with_profile(
        orig_counts,
        profile=prof,
        deterministic=False,
        llm_fn=lambda _p, _s: "Suite finished: 0 failed, 19 passed.",
    )
    assert res_counts["fallback_used"] is True
    assert "12 failed" in res_counts["text"]
    assert "7 passed" in res_counts["text"]


def test_p1_6_structured_identifiers_preserved_while_prose_humanized(tmp_path: Path) -> None:
    src = (
        "The orchestrator updated worktree branch fix/worktree for "
        "https://github.com/acme/orchestrator/pull/19."
    )
    prof = CommunicationProfile(humanize_reports=True, metaphor="kitchen", style="warm_banter")
    res = humanize_with_profile(src, profile=prof, deterministic=True)
    assert "https://github.com/acme/orchestrator/pull/19" in res["text"]
    assert "fix/worktree" in res["text"]
    assert "head chef" in res["text"].lower()
    assert "separate prep station" in res["text"].lower()

    # Also verify isolated -I -S -B stdlib fast-path in hooks/stop_push_hook.py.
    cfg = tmp_path / "comm.json"
    cfg.write_text(
        json.dumps(
            {
                "communication_profile": {
                    "humanize_reports": True,
                    "metaphor": "kitchen",
                    "style": "warm_banter",
                }
            }
        ),
        encoding="utf-8",
    )
    script = (
        "import importlib.util, json, sys\n"
        "hook_path, cfg_path = sys.argv[1], sys.argv[2]\n"
        "spec = importlib.util.spec_from_file_location('stop_push_hook', hook_path)\n"
        "mod = importlib.util.module_from_spec(spec)\n"
        "spec.loader.exec_module(mod)\n"
        "payload = {\n"
        "  'summary': 'The orchestrator updated worktree branch fix/worktree',\n"
        "  'pr_url': 'https://github.com/acme/orchestrator/pull/19',\n"
        "}\n"
        "print(json.dumps(mod.enrich_handoff_digest(payload, config_path=cfg_path)))\n"
    )
    env = dict(
        os.environ,
        PYTHONPATH="",
        PYTHONNOUSERSITE="1",
        HOME=str(tmp_path),
        USERPROFILE=str(tmp_path),
    )
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-S",
            "-B",
            "-c",
            script,
            str(REPO_ROOT / "hooks" / "stop_push_hook.py"),
            str(cfg),
        ],
        cwd=str(tmp_path),
        env=env,
        capture_output=True,
        text=True,
        timeout=15,
        check=False,
    )
    assert proc.returncode == 0, proc.stderr
    out = json.loads(proc.stdout)
    assert "https://github.com/acme/orchestrator/pull/19" in out["digest"]
    assert "fix/worktree" in out["digest"]
    assert "head chef" in out["digest"].lower()
    assert "separate prep station" in out["digest"].lower()
