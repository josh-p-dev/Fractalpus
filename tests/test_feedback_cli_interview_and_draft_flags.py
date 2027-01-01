"""End-to-end real-behavior tests for `fractalpus feedback` CLI flags, interview, and collector signals."""

from __future__ import annotations

import importlib
import json
from pathlib import Path

from fractalpus.commands.feedback_cmd import _dispatch_feedback
from fractalpus.feedback.collector import (
    build_feedback_draft,
    collect_ops_signals,
    collect_runtime_metadata,
)
from fractalpus.feedback.redactor import redact_text, verify_redacted
from fractalpus.skill_prefs.emergent_interview import ProjectContext


def _seed_temp_repo(tmp_path: Path) -> Path:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)

    # Native binary under .ops/native/
    native_dir = ops / "native"
    native_dir.mkdir(parents=True, exist_ok=True)
    (native_dir / "fractalpus-native-windows.exe").write_bytes(b"MZ")

    # Scars: 2 in .ops/scars.json + 1 in .ops/scars.jsonl = 3 total
    (ops / "scars.json").write_text(
        json.dumps(
            {
                "scars": [
                    {"title": "Scar Alpha from JSON"},
                    {"summary": "Scar Beta from JSON"},
                ]
            }
        ),
        encoding="utf-8",
    )
    (ops / "scars.jsonl").write_text(
        json.dumps({"message": "Scar Gamma from JSONL"}) + "\n",
        encoding="utf-8",
    )

    # SmartScripts: 1 in .ops/smartscripts/*.json + 1 in smartscripts/packs/*.json = 2 total
    ops_ss = ops / "smartscripts"
    ops_ss.mkdir(parents=True, exist_ok=True)
    (ops_ss / "local.smartscript.json").write_text("{}", encoding="utf-8")

    packs_dir = tmp_path / "smartscripts" / "packs"
    packs_dir.mkdir(parents=True, exist_ok=True)
    (packs_dir / "downstream-feedback.smartscript.json").write_text("{}", encoding="utf-8")

    return tmp_path


def test_feedback_interview_cli_json(tmp_path: Path, capsys) -> None:
    repo = _seed_temp_repo(tmp_path)
    rc = _dispatch_feedback(["interview", "--repo-root", str(repo), "--json"])
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert isinstance(payload["context"], dict)
    assert isinstance(payload["interview"], dict)
    assert isinstance(payload["ask_question_payload"], list)


def test_feedback_draft_list_and_verify_cli_e2e(tmp_path: Path, capsys) -> None:
    repo = _seed_temp_repo(tmp_path)
    out_file = repo / "custom_out" / "dogfood_report.md"

    rc = _dispatch_feedback(
        [
            "draft",
            "--repo-root",
            str(repo),
            "--depth",
            "deep",
            "--redaction",
            "standard",
            "--specs",
            "os_only",
            "--output",
            str(out_file),
            "--focus",
            "CLI ergonomics",
            "--title",
            "Dogfood Feedback Report",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["depth"] == "deep"
    assert payload["redaction_tier"] == "standard"
    assert payload["system_specs_level"] == "os_only"
    assert Path(payload["saved_path"]).is_file()
    assert out_file.is_file()
    assert payload["output_path"] == str(out_file)
    assert "# Dogfood Feedback Report" in out_file.read_text(encoding="utf-8")

    runtime_meta = payload["raw_metadata"]["runtime_metadata"]
    ops_signals = payload["raw_metadata"]["ops_signals"]
    system_specs = payload["raw_metadata"]["system_specs"]
    assert runtime_meta["native_binary_status"] == "available"
    assert runtime_meta["smartscripts_count"] == 2
    assert ops_signals["scar_count"] == 3
    assert ops_signals["smartscripts_count"] == 2
    assert ops_signals["depth"] == "deep"
    assert system_specs["included"] is True
    assert "os_name" in system_specs

    # List saved drafts
    rc_list = _dispatch_feedback(["list", "--repo-root", str(repo), "--json"])
    assert rc_list == 0
    list_payload = json.loads(capsys.readouterr().out)
    assert len(list_payload["drafts"]) >= 1
    assert any(Path(p).name.endswith("_feedback.md") for p in list_payload["drafts"])

    # Verify clean draft
    rc_clean = _dispatch_feedback(["verify", "--file", str(out_file), "--json"])
    assert rc_clean == 0
    clean_payload = json.loads(capsys.readouterr().out)
    assert clean_payload["passed"] is True

    # Verify leaky draft (synthetic token) -> exit 1, valid JSON, secret not echoed
    synthetic_secret = "ghp_" + "a" * 36
    leaky_file = repo / "leaky.md"
    leaky_file.write_text(f"# Leaky\nToken: {synthetic_secret}\n", encoding="utf-8")
    rc_leaky = _dispatch_feedback(["verify", "--file", str(leaky_file), "--json"])
    assert rc_leaky == 1
    raw_out = capsys.readouterr().out
    assert synthetic_secret not in raw_out
    leaky_payload = json.loads(raw_out)
    assert leaky_payload["passed"] is False
    assert isinstance(leaky_payload["findings"], list)
    assert len(leaky_payload["findings"]) >= 1


def test_feedback_draft_legacy_aliases_and_invalid_specs(tmp_path: Path, capsys) -> None:
    repo = _seed_temp_repo(tmp_path)

    rc = _dispatch_feedback(
        [
            "draft",
            "--repo-root",
            str(repo),
            "--tier",
            "strict",
            "--specs-level",
            "none",
            "--json",
        ]
    )
    assert rc == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["status"] == "ok"
    assert payload["redaction_tier"] == "strict"
    assert payload["system_specs_level"] == "none"
    assert payload["raw_metadata"]["system_specs"]["included"] is False

    rc_bad = _dispatch_feedback(
        [
            "draft",
            "--repo-root",
            str(repo),
            "--specs",
            "invalid_mode",
            "--json",
        ]
    )
    assert rc_bad == 2
    bad_payload = json.loads(capsys.readouterr().out)
    assert bad_payload["status"] == "error"
    assert "Unknown system_specs level" in bad_payload["error"]


def test_collector_signals_and_runtime_metadata_directly(tmp_path: Path) -> None:
    repo = _seed_temp_repo(tmp_path)

    meta = collect_runtime_metadata(repo)
    assert meta["native_binary_status"] == "available"
    assert meta["smartscripts_count"] == 2

    signals = collect_ops_signals(repo, depth="deep")
    assert signals["depth"] == "deep"
    assert signals["scar_count"] == 3
    assert signals["smartscripts_count"] == 2
    assert len(signals["scar_summaries"]) == 3
    assert "Scar Alpha from JSON" in signals["scar_summaries"]
    assert "Scar Beta from JSON" in signals["scar_summaries"]
    assert "Scar Gamma from JSONL" in signals["scar_summaries"]

    # Also verify smartscripts/packs/*.json is counted even when .ops/ does not exist
    no_ops_repo = tmp_path / "no_ops_repo"
    (no_ops_repo / "smartscripts" / "packs").mkdir(parents=True, exist_ok=True)
    (no_ops_repo / "smartscripts" / "packs" / "pack.json").write_text("{}", encoding="utf-8")
    no_ops_signals = collect_ops_signals(no_ops_repo)
    assert no_ops_signals["smartscripts_count"] == 1


def test_downstream_feedback_smartscript_entrypoints_resolve_and_execute_end_to_end(
    tmp_path: Path,
) -> None:
    repo = _seed_temp_repo(tmp_path)
    pack_path = (
        Path(__file__).resolve().parents[1]
        / "smartscripts"
        / "packs"
        / "downstream-feedback.smartscript.json"
    )
    pack = json.loads(pack_path.read_text(encoding="utf-8"))
    stages = {stage["id"]: stage for stage in pack["stages"]}
    assert len(stages) == 4

    resolved: dict[str, object] = {}
    for stage_id, stage in stages.items():
        entrypoint = stage["entrypoint"]
        mod_name, fn_name = entrypoint.split(":", 1)
        mod = importlib.import_module(mod_name)
        fn = getattr(mod, fn_name)
        assert callable(fn), f"Stage {stage_id} entrypoint {entrypoint} is not callable"
        resolved[stage_id] = fn

    # Stage 1: inspect_project_context
    stage1 = resolved["stage_1_context_and_interview"]
    ctx = stage1(repo)  # type: ignore[operator]
    assert isinstance(ctx, ProjectContext)

    # Stage 2: gather_feedback_evidence
    stage2 = resolved["stage_2_parallel_feedback_gather"]
    evidence = stage2(repo, depth="deep", system_specs_level="none")  # type: ignore[operator]
    assert evidence["ops_signals"]["scar_count"] >= 3
    assert evidence["ops_signals"]["smartscripts_count"] >= 2

    # Stage 3: redact_and_verify_feedback
    stage3 = resolved["stage_3_redact_and_verify"]
    synthetic_secret = "ghp_" + "b" * 36
    raw_report = f"# Feedback\nFound scar count={evidence['ops_signals']['scar_count']}\nToken: {synthetic_secret}\n"
    redacted_result = stage3(raw_report, tier="standard")  # type: ignore[operator]
    assert synthetic_secret not in redacted_result["redacted_text"]
    assert redacted_result["verification"]["passed"] is True

    # Stage 4: save_feedback_draft
    stage4 = resolved["stage_4_save_local_draft"]
    md_path, json_path = stage4(  # type: ignore[operator]
        repo,
        {
            "markdown": redacted_result["redacted_text"],
            "raw_metadata": evidence,
            "audit": redacted_result["audit"],
            "verification": redacted_result["verification"],
        },
    )
    assert md_path.is_file()
    assert json_path.is_file()
    assert md_path.parent == repo / ".ops" / "feedback"
    assert synthetic_secret not in md_path.read_text(encoding="utf-8")


def test_collector_ops_signals_v521_triaged_scars_degraded_organs_autopilot_subdirs_and_shifts(
    tmp_path: Path,
) -> None:
    ops = tmp_path / ".ops"
    (ops / "rsi").mkdir(parents=True, exist_ok=True)
    (ops / "rsi" / "scars_triaged_latest.json").write_text(
        json.dumps(
            {
                "total": 501,
                "scars": [
                    {"title": "Triaged Scar One"},
                    {"summary": "Triaged Scar Two"},
                ],
            }
        ),
        encoding="utf-8",
    )

    (ops / "degraded_organs.jsonl").write_text(
        "\n".join(json.dumps({"organ": f"organ_{i}"}) for i in range(3)) + "\n",
        encoding="utf-8",
    )
    (ops / "autopilot_events.jsonl").write_text(
        "\n".join(json.dumps({"event": f"evt_{i}"}) for i in range(2)) + "\n",
        encoding="utf-8",
    )

    ss_sub = ops / "smartscripts" / "my-skill"
    ss_sub.mkdir(parents=True, exist_ok=True)
    (ss_sub / "pack.json").write_text("{}", encoding="utf-8")
    (ops / "smartscripts" / "root.json").write_text("{}", encoding="utf-8")

    shifts_nested = ops / "shifts" / "nested"
    shifts_nested.mkdir(parents=True, exist_ok=True)
    (ops / "shifts" / "shift_001.json").write_text("{}", encoding="utf-8")
    (shifts_nested / "shift_002.json").write_text("{}", encoding="utf-8")

    # Seed explicit shift handoffs (#6722 separates shift_handoffs_count from shifts_count)
    handoffs_dir = ops / "handoffs"
    handoffs_dir.mkdir(parents=True, exist_ok=True)
    (handoffs_dir / "handoff_001.md").write_text("# Handoff 1\n", encoding="utf-8")
    (ops / "SHIFT_HANDOFF.json").write_text("{}", encoding="utf-8")

    signals = collect_ops_signals(tmp_path, depth="deep")
    assert signals["scar_count"] >= 501
    assert signals["degraded_organs_count"] == 3
    assert signals["autopilot_events_count"] == 2
    assert signals["friction_events_count"] >= 5
    assert signals["smartscripts_count"] == 2
    assert signals["shifts_count"] == 2
    assert signals["shift_handoffs_count"] == 2

    draft = build_feedback_draft(
        tmp_path,
        answers={"summary": "v5.21 ops signals check"},
        depth="deep",
    )
    assert draft["raw_metadata"]["ops_signals"]["depth"] == "deep"
    md = draft["markdown"]
    assert "- **depth**: deep" in md
    assert "- **degraded_organs_count**: 3" in md
    assert "- **autopilot_events_count**: 2" in md
    assert "- **shifts_count**: 2" in md
    assert "- **shift_handoffs_count**: 2" in md


def test_redactor_strict_tier_preserves_ratios_english_pairs_and_code_paths_while_redacting_real_slugs() -> None:
    preserved_tokens = [
        # Numeric ratios
        "19/19",
        "4/4",
        "501/501",
        # English slash-pairs
        "file/line",
        "read/write",
        "CLI/upgrade",
        "friction/hook",
        "OS/hardware",
        # Relative code paths
        "feedback/collector.py",
        "skills/fractalpus-feedback",
        "tests/test_foo.py",
        "src/app-main.ts",
        "smartscripts/downstream-feedback",
        # Preserved public slug
        "josh-p-dev/Fractalpus",
    ]
    private_slugs = [
        "acme-corp/secret-app",
        "private-org/internal_api",
        "team42/billing-svc",
    ]

    clean_text = "Preserved: " + ", ".join(preserved_tokens) + "."
    clean_redacted = redact_text(clean_text, tier="strict")
    assert clean_redacted.redacted_text == clean_text
    assert clean_redacted.audit.total_redactions == 0
    clean_verified = verify_redacted(clean_text, tier="strict")
    assert clean_verified.passed is True
    assert clean_verified.findings == []

    mixed_text = clean_text + "\nPrivate: " + ", ".join(private_slugs) + "."
    unredacted_check = verify_redacted(mixed_text, tier="strict")
    assert unredacted_check.passed is False
    repo_findings = [f for f in unredacted_check.findings if f.category == "repo_slug"]
    assert len(repo_findings) == len(private_slugs)

    mixed_redacted = redact_text(mixed_text, tier="strict")
    for token in preserved_tokens:
        assert token in mixed_redacted.redacted_text
    for slug in private_slugs:
        assert slug not in mixed_redacted.redacted_text
    assert mixed_redacted.redacted_text.count("[REDACTED_REPO]") == len(private_slugs)
    assert verify_redacted(mixed_redacted.redacted_text, tier="strict").passed is True
