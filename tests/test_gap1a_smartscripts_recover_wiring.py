"""Behavioral wiring tests for Gap #1A: SmartScripts (19) + Depot (1).

Exercises live CLI dispatch (``fractalpus.commands.smartscripts_cmd``) and real
downstream state/return-value consumption across all 20 wired organs without
mock tautologies or cement assertions.
"""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import smartscripts_cmd


def _run_cli(
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> tuple[int, dict[str, Any]]:
    rc = smartscripts_cmd._dispatch_smartscripts_cli(argv)
    out = capsys.readouterr().out.strip()
    assert out, f"Expected JSON output from smartscripts {argv!r}, got empty stdout"
    return rc, json.loads(out)


def test_create_nl_smartscript_emits_validated_dag(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc, payload = _run_cli(
        capsys,
        [
            "create",
            "list changed python files and run pytest",
            "--name",
            "gap1a-check",
            "--offline",
            "--repo-root",
            str(tmp_path),
            "--json",
        ],
    )
    assert rc == 0
    assert payload["status"] == "ok"
    assert payload["saved"] is False
    manifest = payload["manifest"]
    assert manifest["schema_version"] == "smartscript.v2"
    assert manifest["id"] == "gap1a-check"
    assert len(manifest["nodes"]) >= 2
    assert len(payload["dry_run"]["topo_order"]) == len(manifest["nodes"])
    assert all(c["status"] == "pass" for c in payload["safety_checks"])


def test_form_generates_validated_ask_question_payload(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    manifest_path = tmp_path / "sample.smartscript.json"
    manifest_path.write_text(
        json.dumps(
            {
                "id": "sample-form-pack",
                "name": "Sample Form Pack",
                "input_schema": [
                    {
                        "name": "dry_run",
                        "type": "bool",
                        "default": True,
                        "description": "Preview only without writing files",
                    },
                    {
                        "name": "target_env",
                        "type": "str",
                        "choices": ["dev", "staging"],
                        "default": "dev",
                        "description": "Select target environment",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )
    rc, payload = _run_cli(capsys, ["form", str(manifest_path), "--json"])
    assert rc == 0
    assert payload["script_id"] == "sample-form-pack"
    assert len(payload["questions"]) == 2
    for q in payload["questions"]:
        assert q["options"][0].startswith("(Recommended) ")


def test_suggest_composition_runs_s0_hook(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    rc, payload = _run_cli(
        capsys,
        [
            "suggest",
            "review git diff and generate markdown brief and html report",
            "--repo-root",
            str(tmp_path),
            "--json",
        ],
    )
    assert rc == 0
    assert payload["ok"] is True
    assert isinstance(payload["matched"], bool)
    if payload["matched"]:
        suggestion = payload["suggestion"]
        assert suggestion["tier_used"] == "s0"
        assert len(suggestion["pack_ids"]) >= 2

    rc_chatter, chatter = _run_cli(capsys, ["suggest", "hello", "--repo-root", str(tmp_path), "--json"])
    assert rc_chatter == 0
    assert chatter["matched"] is False
    assert chatter["suggestion"] is None


def test_exec_composition_and_auto_composer_resolve_runtime(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.smartscripts import auto_composer, composer_runtime
    from fractalpus.smartscripts.library import discover_library_packs

    fn = auto_composer._resolve_execute_composition_fn()
    assert fn is composer_runtime.execute_composition

    packs = discover_library_packs()
    assert packs, "Expected at least one discovered library pack"
    pack_id = "quality-godfile-radar"

    spec = {
        "uses": pack_id,
        "inputs": {"repo_root": str(tmp_path)},
        "plan_id": "gap1a-dry-exec",
    }
    rc, payload = _run_cli(
        capsys,
        [
            "exec-composition",
            "--spec",
            json.dumps(spec),
            "--input",
            f"repo_root={tmp_path}",
            "--repo-root",
            str(tmp_path),
            "--dry-run",
            "--json",
        ],
    )
    assert rc == 0
    assert payload["ok"] is True
    assert payload["plan_id"] == "gap1a-dry-exec"
    assert payload["dry_run"] is True
    assert len(payload["node_receipts"]) == 1
    assert payload["node_receipts"][0]["status"] == "dry_run"


def test_creative_packs_all_six_domains_wired(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.smartscripts import creative_packs

    rc_list, list_payload = _run_cli(capsys, ["creative", "list", "--json"])
    assert rc_list == 0
    assert list_payload["ok"] is True
    assert list_payload["count"] > 0

    rc_graph, graph_payload = _run_cli(capsys, ["creative", "graph", "--json"])
    assert rc_graph == 0
    assert graph_payload["pack_count"] == list_payload["count"]
    assert isinstance(graph_payload["port_edges"], list)

    seen_domains: set[str] = set()
    for manifest in list_payload["packs"].values():
        ep = manifest["entrypoint"]
        runner = creative_packs.resolve_entrypoint(ep)
        assert callable(runner)
        module_part = ep.split(":", 1)[0]
        seen_domains.add(module_part.rsplit(".", 1)[-1])

    assert seen_domains == set(creative_packs.CREATIVE_PACK_DOMAINS)

    # Execute a real deterministic creative pack through the CLI.
    (tmp_path / "README.md").write_text("# Demo\n", encoding="utf-8")
    rc_run, run_payload = _run_cli(
        capsys,
        [
            "creative",
            "run",
            "detective/dead-code-and-bloat-reaper",
            "--repo-root",
            str(tmp_path),
            "--json",
        ],
    )
    assert rc_run == 0
    assert run_payload["ok"] is True
    assert run_payload["pack_id"] == "detective/dead-code-and-bloat-reaper"


def test_library_builtin_pack_modules_loaded_and_runnable(tmp_path: Path) -> None:
    from fractalpus.smartscripts.library import registry, run_library_pack

    handlers, _ = registry._discover_handler_modules(library_dir=None)
    registered_modules = {ep.split(":", 1)[0] for _, ep in handlers.values()}
    for mod_suffix in ("dev_packs", "polyglot_packs", "quality_packs", "swarm_packs"):
        expected = f"fractalpus.smartscripts.library.{mod_suffix}"
        assert expected in registered_modules, f"Missing built-in handler module {expected}"

    (tmp_path / "app.py").write_text("def hello() -> str:\n    return 'ok'\n", encoding="utf-8")
    receipt = run_library_pack(
        "quality-godfile-radar",
        repo_root=tmp_path,
        dry_run=False,
    )
    assert receipt["ok"] is True
    assert receipt["pack_id"] == "quality-godfile-radar"
    assert receipt["dry_run"] is False


def test_depot_store_install_list_verify_tamper_pin_remove(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    depot_root = tmp_path / "depot_cache"
    reg_file = tmp_path / "registry.json"
    payload_bytes = b'{"hello":"world","pack":"gap1a"}\n'
    sha = hashlib.sha256(payload_bytes).hexdigest()
    pack_id = "depot/gap1a/sample"
    ref = f"{pack_id}@sha256:{sha}"

    reg_file.write_text(
        json.dumps(
            {
                "schema_version": "depot.v1",
                "name": "test-registry",
                "packs": [
                    {
                        "pack_id": pack_id,
                        "namespace": "gap1a",
                        "name": "sample",
                        "version": "1.0.0",
                        "sha256": sha,
                        "payload_content": payload_bytes.decode("utf-8"),
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    rc_inst, inst = _run_cli(
        capsys,
        ["depot", "install", ref, "--registry", str(reg_file), "--depot-root", str(depot_root), "--json"],
    )
    assert rc_inst == 0
    assert inst["record"]["pack_id"] == pack_id
    assert inst["record"]["sha256"] == sha

    rc_list, listed = _run_cli(capsys, ["depot", "list", "--depot-root", str(depot_root), "--json"])
    assert rc_list == 0
    assert listed["count"] == 1
    assert listed["packs"][0]["pack_id"] == pack_id

    rc_ok, ver_ok = _run_cli(
        capsys,
        ["depot", "verify", pack_id, "--depot-root", str(depot_root), "--json"],
    )
    assert rc_ok == 0
    assert ver_ok["ok"] is True

    # Tamper with cached bytes on disk and confirm fail-closed BLOCK verdict.
    cached_payload = Path(inst["record"]["payload_path"])
    cached_payload.write_bytes(b"TAMPERED")
    rc_bad, ver_bad = _run_cli(
        capsys,
        ["depot", "verify", pack_id, "--depot-root", str(depot_root), "--json"],
    )
    assert rc_bad == 1
    assert ver_bad["ok"] is False
    assert ver_bad["verdict"] == "BLOCK"
    assert ver_bad["reason"] == "tampered"

    new_sha = hashlib.sha256(b"re-pinned").hexdigest()
    rc_pin, pinned = _run_cli(
        capsys,
        ["depot", "pin", pack_id, new_sha, "--depot-root", str(depot_root), "--json"],
    )
    assert rc_pin == 0
    assert pinned["sha256"] == new_sha

    rc_rm, removed = _run_cli(
        capsys,
        ["depot", "remove", pack_id, "--depot-root", str(depot_root), "--json"],
    )
    assert rc_rm == 0
    assert removed["removed"] is True


def test_agentic_cli_executes_engine_honestly_without_key(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.smartscripts.agentic import engine as agentic_engine_mod

    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.setattr(agentic_engine_mod, "resolve_openrouter_key", lambda *a, **k: "")
    rc, payload = _run_cli(
        capsys,
        ["agentic", "summarize repo layout", "--repo-root", str(tmp_path), "--json"],
    )
    assert rc == 1
    assert payload["status"] == "intelligence_unavailable"
    assert payload["error"] == "openrouter_key_missing"


def test_constitution_review_and_evolve_emit_signed_receipts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    from fractalpus.smartscripts import constitution_kernel

    rev_argv = [
        "constitution",
        "review",
        "--repo-root",
        str(tmp_path),
        "--text",
        "def add(a: int, b: int) -> int:\n    return a + b\n",
        "--secret-key",
        "gap1a-test-key",
        "--label",
        "add.py",
    ]
    evo_argv = [
        "constitution",
        "evolve",
        "--repo-root",
        str(tmp_path),
        "--secret-key",
        "gap1a-test-key",
    ]

    rc_rev, rev = _run_cli(capsys, rev_argv)
    rc_evo, evo = _run_cli(capsys, evo_argv)
    if constitution_kernel.DEPOT_AVAILABLE:
        assert rc_rev == 0
        assert rev["portal"] == "depot://constitution/review"
        assert "verdict" in rev
        assert rc_evo == 0
        assert evo["portal"] == "depot://constitution/evolve"
        assert evo["status"] == "ok"
    else:
        assert rc_rev == 1
        assert rev["ok"] is False
        assert rev["depot_available"] is False
        assert rc_evo == 1
        assert evo["ok"] is False
        assert evo["depot_available"] is False

    # Always verify the DEPOT_AVAILABLE=False fail-closed path locally.
    monkeypatch.setattr(constitution_kernel, "DEPOT_AVAILABLE", False)
    rc_rev_off, rev_off = _run_cli(capsys, rev_argv)
    assert rc_rev_off == 1
    assert rev_off["ok"] is False
    assert rev_off["depot_available"] is False

    rc_evo_off, evo_off = _run_cli(capsys, evo_argv)
    assert rc_evo_off == 1
    assert evo_off["ok"] is False
    assert evo_off["depot_available"] is False


def test_ablation_cli_returns_passing_report(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ledger = tmp_path / "ablation.jsonl"
    rc, payload = _run_cli(
        capsys,
        [
            "ablation",
            "--seed",
            "7",
            "--id-count",
            "10",
            "--ood-count",
            "6",
            "--ledger-path",
            str(ledger),
            "--json",
        ],
    )
    assert rc == 0
    assert payload["passed"] is True
    assert payload["c2_id_token_reduction_pct"] >= 50.0
    assert ledger.is_file()


def test_fsm_compile_cli_emits_sealed_workflow(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    traces = tmp_path / "traces.jsonl"
    sample_trace = {
        "trajectory_id": "t1",
        "workflow_name": "demo_wf",
        "inputs": {"target": "src"},
        "outputs": {"status": "ok"},
        "success": True,
        "steps": [
            {
                "step_index": 0,
                "modality": "cli",
                "action": "lint",
                "params": {"target": "src"},
                "expected_exit_code": 0,
                "success": True,
            }
        ],
    }
    traces.write_text(json.dumps(sample_trace) + "\n", encoding="utf-8")

    rc, payload = _run_cli(
        capsys,
        [
            "fsm",
            "compile",
            "--traces",
            str(traces),
            "--workflow-name",
            "demo_wf",
            "--min-support",
            "1",
            "--json",
        ],
    )
    assert rc == 0
    assert payload["ok"] is True
    wf = payload["workflow"]
    assert wf["skill_id"] == "demo-wf"
    assert wf["fsm_sha256"]
    assert "s0" in wf["states"]


def test_skill_compile_cli_compiles_wal(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    wal = tmp_path / "wal.jsonl"
    rows = []
    for idx, target in enumerate(("repo_a", "repo_b"), start=1):
        rows.append(
            {
                "trajectory_id": f"traj-{idx}",
                "workflow_name": "lint_check",
                "provenance": "synthetic_test",
                "inputs": {"target": target},
                "steps": [
                    {
                        "step_index": 0,
                        "modality": "cli",
                        "action": "ruff_check",
                        "params": {"target": target},
                        "expected_exit_code": 0,
                        "latency_ms": 12.0,
                        "tokens_used": 0,
                    }
                ],
                "outputs": {"exit_code": 0},
                "verification": {
                    "verified": True,
                    "exit_code": 0,
                    "assertions_passed": 1,
                    "assertions_total": 1,
                    "abstained": False,
                    "receipt_hash": f"hash-{idx}",
                },
            }
        )
    wal.write_text("\n".join(json.dumps(r) for r in rows) + "\n", encoding="utf-8")

    rc, payload = _run_cli(
        capsys,
        [
            "skill-compile",
            "--wal",
            str(wal),
            "--version",
            "1.0.0",
            "--allow-synthetic",
            "--json",
        ],
    )
    assert rc == 0
    assert payload["ok"] is True
    assert payload["count"] == 1
    manifest = payload["manifests"][0]
    assert manifest["workflow_name"] == "lint_check"
    assert manifest["manifest_sha256"]


def test_gap1a_recover_intent_organs_wired(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    import re

    from fractalpus.commands import recover_intent_cmd
    from fractalpus.recover_intent.session_trigger import AUTO_TRIGGER_LOCK_REL_PATH

    def _run_ri(argv: list[str]) -> tuple[int, dict[str, Any]]:
        rc = recover_intent_cmd._dispatch_recover_intent(argv)
        out = capsys.readouterr().out.strip()
        assert out, f"Expected JSON output from recover-intent {argv!r}, got empty stdout"
        return rc, json.loads(out)

    repo = tmp_path / "ri_repo"
    repo.mkdir()
    empty_ag = tmp_path / "empty_ag"
    empty_cl = tmp_path / "empty_cl"
    empty_cx = tmp_path / "empty_cx"
    for d in (empty_ag, empty_cl, empty_cx):
        d.mkdir()

    # 1. status wires verify_wave4_mcp_parity and inspects AUTO_TRIGGER_LOCK_REL_PATH
    rc_st1, st1 = _run_ri(["status", "--repo-root", str(repo), "--json"])
    assert rc_st1 == 0
    assert st1["ok"] is True
    assert st1["subcommand"] == "status"
    assert st1["mcp_parity_ok"] is True
    assert st1["mcp_parity"]["missing_organs"] == []
    assert st1["mcp_parity"]["discovery_errors"] == []
    assert "truth_check" in st1["mcp_parity"]["discovered_organs"]
    assert "handoff_capsule" in st1["mcp_parity"]["discovered_organs"]
    assert st1["auto_trigger_lock_exists"] is False
    assert st1["auto_trigger_lock"] is None

    # 2. trigger wires evaluate_and_trigger_recover_intent (clean repo -> noop)
    rc_tr1, tr1 = _run_ri(
        [
            "trigger",
            "--repo-root",
            str(repo),
            "--antigravity-root",
            str(empty_ag),
            "--claude-root",
            str(empty_cl),
            "--codex-root",
            str(empty_cx),
            "--no-cache",
            "--json",
        ]
    )
    assert rc_tr1 == 0
    assert tr1["ok"] is True
    assert tr1["subcommand"] == "trigger"
    assert tr1["triggered"] is False
    assert tr1["mode"] == "noop"
    assert tr1["debounced"] is False
    assert tr1["airlocked_read_only"] is True
    assert not (repo / AUTO_TRIGGER_LOCK_REL_PATH).exists()

    # 3. trigger --fail-open wires maybe_trigger_recover_intent_on_session_start -> lock visible in status
    slug = re.sub(r"[^A-Za-z0-9]+", "-", str(repo.resolve()).replace("\\", "/")).strip("-").lower()
    proj = empty_cl / slug
    proj.mkdir(parents=True)
    record = {
        "type": "user",
        "cwd": str(repo.resolve()),
        "timestamp": "2026-12-29T10:00:00Z",
        "message": {"role": "user", "content": "Wire recover-intent organs cleanly."},
    }
    (proj / "session-gap1a.jsonl").write_text(json.dumps(record) + "\n", encoding="utf-8")

    rc_tr2, tr2 = _run_ri(
        [
            "trigger",
            "--repo-root",
            str(repo),
            "--antigravity-root",
            str(empty_ag),
            "--claude-root",
            str(empty_cl),
            "--codex-root",
            str(empty_cx),
            "--no-cache",
            "--fail-open",
            "--json",
        ]
    )
    assert rc_tr2 == 0
    assert tr2["ok"] is True
    assert tr2["triggered"] is True
    assert tr2["mode"] == "sync_harvest"
    assert tr2["unmined_sessions_detected"] >= 1
    assert tr2["airlocked_read_only"] is True
    assert (repo / AUTO_TRIGGER_LOCK_REL_PATH).is_file()

    rc_st2, st2 = _run_ri(["status", "--repo-root", str(repo), "--json"])
    assert rc_st2 == 0
    assert st2["ok"] is True
    assert st2["auto_trigger_lock_exists"] is True
    assert st2["auto_trigger_lock"]["mode"] == "sync_harvest"


def test_gap1a_podcast_organs_wired(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from fractalpus.podcast.cuda_turbo_engine import HardwareCapabilities
    from fractalpus.podcast.smartscript_runner import run_podcast_studio
    from fractalpus.podcast.tts_providers import kokoro_local as kokoro_local_mod

    # 1. voice_preview.py: catalog + pack status + emitted WAV previews
    dry = run_podcast_studio(
        topic="Gap1A Podcast Dry Run",
        out_dir=tmp_path / "dry",
        tts_provider="local_first",
        dry_run=True,
    )
    assert dry["ok"] is True
    assert len(dry["voice_catalog"]) >= 6
    assert isinstance(dry["kokoro_voice_pack_status"], dict)

    # 2. glossary.py + voice_preview.py in stage 4 / studio run
    out_dir = tmp_path / "ep"
    receipt = run_podcast_studio(
        topic="Gap1A Podcast Wiring",
        out_dir=out_dir,
        source_text="Fractalpus runs SmartScripts on UIA via CUDA and FooBar.",
        min_minutes=1,
        chapters=1,
        tts_provider="script_only",
        render=False,
        deterministic=True,
        glossary_overrides={"FooBar": "foo-bar"},
        emit_voice_previews=True,
    )
    assert receipt["ok"] is True
    cuesheet = json.loads((out_dir / "cuesheet.json").read_text(encoding="utf-8"))
    assert cuesheet.get("glossary_applied") is True
    assert cuesheet.get("glossary_replacements_count", 0) > 0
    assert len(receipt["voice_previews"]) >= 1
    assert all(p["ok"] and Path(p["wav_path"]).is_file() for p in receipt["voice_previews"])

    # 3. cuda_turbo_engine.py via KokoroLocalProvider probe + turbo synth
    fake_rt = {
        "available": True,
        "gpu_available": True,
        "accelerator": "cuda",
        "selected_backend": "kokoro",
        "python": "python",
    }
    fake_caps = HardwareCapabilities(
        python="python",
        cuda_available=True,
        gpu_name="FakeRTX",
        device_capability=(8, 9),
        sm_arch="sm_89",
        is_ampere_or_newer=True,
        is_ada_or_newer=True,
        tf32_supported=True,
        bf16_supported=True,
    )
    monkeypatch.setattr(kokoro_local_mod, "discover_kokoro_runtime", lambda **_: fake_rt)
    monkeypatch.setattr(kokoro_local_mod, "detect_cuda_turbo_capabilities", lambda **_: fake_caps)
    monkeypatch.setattr(
        kokoro_local_mod,
        "run_kokoro_turbo_batch",
        lambda *args, **kwargs: {"ok": True, "schema": "SynthManifestV1", "chapters": [], "turbo_used": True},
    )
    provider = kokoro_local_mod.KokoroLocalProvider()
    probe = provider.probe(deep_import=True)
    assert probe["turbo_capabilities"]["sm_arch"] == "sm_89"
    assert probe["selected_acceleration_backend"]["backend"] == "pytorch_cuda_turbo"
    synth = provider.synthesize_cues({"chapters": []}, tmp_path / "turbo", {}, use_turbo=True)
    assert synth["turbo_used"] is True
    assert synth["provider_id"] == "kokoro_local"

