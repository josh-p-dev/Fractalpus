"""Behavioral tests for the Fractalpus Living Doctrine engine.

Covers schema validation, loader/renderer round-trips against real
``docs/DOCTRINE.json`` / ``docs/DOCTRINE.md``, incremental 3-gear capture
honesty/happy-path/fail-closed-airgap, CLI cell discovery and ``--json``
outputs (including lazy ``gate`` wiring), and autopilot ``SUBSYSTEM_SPEC``.
"""

from __future__ import annotations

import argparse
import copy
import json
from pathlib import Path
import subprocess
import sys
import types
from typing import Any

import pytest

from fractalpus.autopilot.subsystems import doctrine_capture as autopilot_sub
from fractalpus.commands import discover_commands, doctrine_cmd, get_command_spec
from fractalpus.doctrine import capture as doctrine_capture
from fractalpus.doctrine.loader import (
    DEFAULT_DOCTRINE_JSON_RELPATH,
    DEFAULT_DOCTRINE_MD_RELPATH,
    load_doctrine_registry,
    save_doctrine_registry,
)
from fractalpus.doctrine.renderer import render_doctrine_markdown
from fractalpus.doctrine.schema import (
    DOCTRINE_SCHEMA_VERSION,
    FORBIDDEN_PRINCIPLE_FIELDS,
    DoctrinePrincipleV1,
    DoctrineRegistryV1,
    DoctrineValidationError,
    validate_doctrine_principle,
    validate_doctrine_registry,
)

REPO_ROOT = Path(__file__).resolve().parents[1]


def _make_principle(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "doctrine_id": "DOC-099",
        "slug": "test-principle-slug",
        "title": "Test Principle Title",
        "principle": "Keep exact invariants deterministic and route semantic judgment to intelligence.",
        "anti_pattern": "Encoding semantic architecture reviews as brittle static string filters.",
        "generator_reasoning": "Deterministic code ensures judgment occurs while calibrated intelligence performs it.",
        "known_flattening_modes": [
            "Replacing semantic classification with hardcoded word lists.",
            "Truncating cross-file context before invoking review.",
        ],
        "constituent_channel": "Hosted S1 inline triage escalating uncertain changes to 1M-context S2.",
        "three_gear_division": {
            "system_0": "Validate schemas, paths, and exact receipts.",
            "system_1": "Classify semantic alignment and escalation need.",
            "system_2": "Synthesize nuanced architecture improvements.",
        },
        "audit_question": "Does this mechanism separate exact checks from semantic judgment?",
        "rubric": {
            "aligned": "Routes semantic decisions to calibrated S1/S2.",
            "violation": "Uses static string rules for semantic intent.",
            "escalate": "Boundary between formal invariant and semantics is unclear.",
        },
        "repetition_rank": 1,
        "repetition_count": 7,
        "status": "candidate",
    }
    data.update(overrides)
    return data


def _make_registry(**overrides: Any) -> dict[str, Any]:
    data: dict[str, Any] = {
        "schema_version": DOCTRINE_SCHEMA_VERSION,
        "generated_utc": "2026-12-28T19:40:00Z",
        "repo": "example-org/example-repo",
        "coverage_receipt": {
            "records_read": 3,
            "total_records": 3,
            "truncated_bytes": 0,
            "sources": ["session_a"],
            "airgap_ok": True,
            "s1_model": "jev-1.16.0",
            "s2_model": "deepseek/deepseek-v4.1-flash-1214:floor",
        },
        "principles": [_make_principle()],
    }
    data.update(overrides)
    return data


def _init_git_repo(path: Path) -> Path:
    path.mkdir(parents=True, exist_ok=True)
    subprocess.run(
        ["git", "init"],
        cwd=str(path),
        check=True,
        capture_output=True,
        text=True,
    )
    return path


def _run_doctrine_cli(argv: list[str], capsys: pytest.CaptureFixture[str]) -> tuple[int, str]:
    parser = argparse.ArgumentParser(prog="fractalpus")
    subparsers = parser.add_subparsers(dest="command")
    doctrine_cmd.register_parser(subparsers)
    args = parser.parse_args(argv)
    exit_code = args.func(args)
    captured = capsys.readouterr()
    return exit_code, captured.out


# ---------------------------------------------------------------------------
# 1. Schema validation
# ---------------------------------------------------------------------------


def test_schema_round_trip_with_armor_fields() -> None:
    raw = _make_registry()
    registry = validate_doctrine_registry(raw)
    assert isinstance(registry, DoctrineRegistryV1)
    assert registry.schema_version == DOCTRINE_SCHEMA_VERSION
    assert len(registry.principles) == 1

    principle = registry.principles[0]
    assert principle.generator_reasoning == raw["principles"][0]["generator_reasoning"]
    assert principle.known_flattening_modes == raw["principles"][0]["known_flattening_modes"]
    assert principle.constituent_channel == raw["principles"][0]["constituent_channel"]

    # Full dict round-trip preserves structure and values.
    dumped = registry.to_dict()
    assert dumped == raw
    reloaded = DoctrineRegistryV1.from_dict(dumped)
    assert reloaded == registry


def test_schema_backward_compat_defaults_without_armor_fields() -> None:
    raw = _make_principle()
    del raw["generator_reasoning"]
    del raw["known_flattening_modes"]
    del raw["constituent_channel"]

    principle = validate_doctrine_principle(raw)
    assert isinstance(principle, DoctrinePrincipleV1)
    assert principle.generator_reasoning == ""
    assert principle.known_flattening_modes == []
    assert principle.constituent_channel == ""


@pytest.mark.parametrize("forbidden_key", sorted(FORBIDDEN_PRINCIPLE_FIELDS))
def test_schema_rejects_forbidden_fields_everywhere(forbidden_key: str) -> None:
    # On principle directly
    bad_principle = _make_principle(**{forbidden_key: ["foo"]})
    with pytest.raises(DoctrineValidationError, match=forbidden_key):
        validate_doctrine_principle(bad_principle)

    # On top-level registry
    bad_registry = _make_registry(**{forbidden_key: ["bar"]})
    with pytest.raises(DoctrineValidationError, match=forbidden_key):
        validate_doctrine_registry(bad_registry)

    # Nested inside rubric / coverage_receipt
    nested_principle = _make_principle()
    nested_principle["rubric"] = dict(nested_principle["rubric"])
    nested_principle["rubric"][forbidden_key] = {"nested": True}
    with pytest.raises(DoctrineValidationError, match=forbidden_key):
        validate_doctrine_principle(nested_principle)

    nested_registry = _make_registry()
    nested_registry["coverage_receipt"] = dict(nested_registry["coverage_receipt"])
    nested_registry["coverage_receipt"][forbidden_key] = ["baz"]
    with pytest.raises(DoctrineValidationError, match=forbidden_key):
        validate_doctrine_registry(nested_registry)


def test_schema_rejects_invalid_status_and_duplicates() -> None:
    with pytest.raises(DoctrineValidationError, match="status"):
        validate_doctrine_principle(_make_principle(status="archived"))

    dup_id_registry = _make_registry(
        principles=[
            _make_principle(doctrine_id="DOC-001", slug="slug-one"),
            _make_principle(doctrine_id="DOC-001", slug="slug-two"),
        ]
    )
    with pytest.raises(DoctrineValidationError, match="Duplicate doctrine_id"):
        validate_doctrine_registry(dup_id_registry)

    dup_slug_registry = _make_registry(
        principles=[
            _make_principle(doctrine_id="DOC-001", slug="same-slug"),
            _make_principle(doctrine_id="DOC-002", slug="same-slug"),
        ]
    )
    with pytest.raises(DoctrineValidationError, match="Duplicate slug"):
        validate_doctrine_registry(dup_slug_registry)


@pytest.mark.parametrize(
    "mutator",
    [
        lambda r: r["principles"][0].__setitem__("repetition_rank", True),
        lambda r: r["principles"][0].__setitem__("repetition_count", False),
        lambda r: r["principles"][0].__setitem__("repetition_rank", 0),
        lambda r: r["coverage_receipt"].__setitem__("records_read", True),
        lambda r: r["coverage_receipt"].__setitem__("total_records", False),
        lambda r: r["coverage_receipt"].__setitem__("records_read", -1),
        lambda r: r["coverage_receipt"].__setitem__("total_records", -1),
        lambda r: r["coverage_receipt"].__setitem__("truncated_bytes", -5),
        lambda r: r["coverage_receipt"].update({"records_read": 5, "total_records": 4}),
        lambda r: r.__setitem__("schema_version", "DoctrineRegistryV99"),
    ],
)
def test_schema_rejects_bad_types_and_coverage_invariants(mutator: Any) -> None:
    raw = copy.deepcopy(_make_registry())
    mutator(raw)
    with pytest.raises(DoctrineValidationError):
        validate_doctrine_registry(raw)


# ---------------------------------------------------------------------------
# 2. Loader & Renderer round-trip
# ---------------------------------------------------------------------------


def test_load_real_doctrine_json_and_render_matches_docs_md() -> None:
    doctrine_json = REPO_ROOT / DEFAULT_DOCTRINE_JSON_RELPATH
    doctrine_md = REPO_ROOT / DEFAULT_DOCTRINE_MD_RELPATH
    assert doctrine_json.is_file()
    assert doctrine_md.is_file()

    registry = load_doctrine_registry(REPO_ROOT)
    assert registry.schema_version == DOCTRINE_SCHEMA_VERSION
    assert len(registry.principles) > 0

    rendered = render_doctrine_markdown(registry)
    expected_md = doctrine_md.read_text(encoding="utf-8").replace("\r\n", "\n")
    assert rendered.replace("\r\n", "\n") == expected_md

    for principle in registry.principles:
        assert f"### {principle.doctrine_id} — {principle.title}" in rendered
        assert "**Generator Reasoning:**" in rendered
        assert "**Constituent Channel:**" in rendered
        assert "**Known Flattening Modes:**" in rendered


def test_atomic_save_and_reload_round_trip(tmp_path: Path) -> None:
    registry = validate_doctrine_registry(_make_registry())
    target = tmp_path / "docs" / "DOCTRINE.json"
    saved_path = save_doctrine_registry(registry, target)
    assert saved_path == target
    assert target.is_file()
    # Ensure no leftover atomic temp files remain.
    leftovers = list(target.parent.glob("*.tmp"))
    assert leftovers == []

    reloaded = load_doctrine_registry(target)
    assert reloaded == registry
    assert reloaded.principles[0].generator_reasoning == registry.principles[0].generator_reasoning


# ---------------------------------------------------------------------------
# 3. Capture offline honesty
# ---------------------------------------------------------------------------


def test_capture_reports_intelligence_unavailable_without_keys(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _init_git_repo(tmp_path)
    monkeypatch.setattr(doctrine_capture, "_is_jev_available", lambda: False)
    monkeypatch.setattr(doctrine_capture, "_is_openrouter_available", lambda: False)
    monkeypatch.delenv("OPENROUTER_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)

    receipt = doctrine_capture.run_doctrine_capture(
        tmp_path,
        harvester=lambda *_a, **_kw: [
            {
                "prompt_id": "p-offline-1",
                "source_harness": "unit_test",
                "text": "Always keep exact formal verification separate from semantic triage.",
            }
        ],
    )

    assert receipt["status"] == "intelligence_unavailable"
    assert receipt["ok"] is True
    assert receipt["candidates"] == []
    assert receipt["new_prompts_count"] == 1
    assert receipt["coverage_receipt"]["truncated_bytes"] == 0
    assert not (tmp_path / doctrine_capture.CANDIDATES_REL_PATH).exists()
    assert not (tmp_path / doctrine_capture.CURSOR_REL_PATH).exists()


# ---------------------------------------------------------------------------
# 4. Capture happy path (mocked S1 + S2 + harvester)
# ---------------------------------------------------------------------------


def test_capture_happy_path_untruncated_armor_and_cursor_dedup(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    save_doctrine_registry(validate_doctrine_registry(_make_registry()), tmp_path / "docs" / "DOCTRINE.json")

    sentinel_tail = "UNIQUE_UNTRUNCATED_TAIL_MARKER_8842"
    long_prompt_text = ("Modular systems evolve cleanly through explicit contracts. " * 120) + sentinel_tail
    assert len(long_prompt_text) > 5000

    prompts_fixture = [
        {
            "prompt_id": "p-happy-1",
            "source_harness": "unit_test",
            "text": long_prompt_text,
        }
    ]
    captured_snapshot: dict[str, Any] = {}

    def fake_s1(new_prompts: list[Any], existing_principles: list[dict[str, Any]]) -> dict[str, Any]:
        assert len(new_prompts) == 1
        assert sentinel_tail in new_prompts[0].text
        return {
            "ok": True,
            "has_new_doctrine": True,
            "selected_prompt_ids": [new_prompts[0].prompt_id],
        }

    def fake_s2(snapshot: dict[str, Any], **kwargs: Any) -> dict[str, Any]:
        captured_snapshot["snapshot"] = snapshot
        captured_snapshot["max_tokens"] = kwargs.get("max_tokens")
        return {
            "candidates": [
                _make_principle(
                    doctrine_id="DOC-101",
                    slug="explicit-contract-evolution",
                    title="Evolve Modular Systems Via Explicit Contracts",
                    principle="Prefer explicit typed interfaces between subsystems so independent modules change safely.",
                    anti_pattern="Sharing undocumented implicit mutable state across unrelated subsystem boundaries.",
                    generator_reasoning="Typed contracts prevent cascading regressions when parallel lanes modify neighboring components.",
                    known_flattening_modes=[
                        "Passing untyped dictionaries whose keys drift silently across callers.",
                    ],
                    constituent_channel="Schema validators at module boundaries backed by S1/S2 cross-file drift checks.",
                    status="candidate",
                )
            ]
        }

    first = doctrine_capture.run_doctrine_capture(
        tmp_path,
        harvester=lambda *_a, **_kw: prompts_fixture,
        s1_client=fake_s1,
        s2_client=fake_s2,
    )

    assert first["status"] == "captured"
    assert first["ok"] is True
    assert first["new_prompts_count"] == 1
    assert first["coverage_receipt"]["truncated_bytes"] == 0
    assert captured_snapshot["max_tokens"] is None
    assert sentinel_tail in captured_snapshot["snapshot"]["new_prompts"][0]["text"]
    assert len(first["candidates"]) == 1

    cand = first["candidates"][0]
    validated = DoctrinePrincipleV1.from_dict(cand)
    assert validated.generator_reasoning
    assert len(validated.known_flattening_modes) >= 1
    assert validated.constituent_channel

    candidates_file = tmp_path / doctrine_capture.CANDIDATES_REL_PATH
    cursor_file = tmp_path / doctrine_capture.CURSOR_REL_PATH
    assert candidates_file.is_file()
    assert cursor_file.is_file()

    stored_candidates = json.loads(candidates_file.read_text(encoding="utf-8"))
    assert stored_candidates["schema_version"] == "DoctrineCandidatesV1"
    assert len(stored_candidates["candidates"]) == 1

    # Second run with identical prompts skips already-seen prompts.
    s1_called_second = False

    def fail_if_called_s1(*_a: Any, **_kw: Any) -> dict[str, Any]:
        nonlocal s1_called_second
        s1_called_second = True
        return {"ok": True, "has_new_doctrine": True}

    second = doctrine_capture.run_doctrine_capture(
        tmp_path,
        harvester=lambda *_a, **_kw: prompts_fixture,
        s1_client=fail_if_called_s1,
        s2_client=fake_s2,
    )

    assert second["status"] == "no_new_prompts"
    assert second["ok"] is True
    assert second["new_prompts_count"] == 0
    assert s1_called_second is False


# ---------------------------------------------------------------------------
# 5. Capture fail-closed airgap & forbidden key rejection
# ---------------------------------------------------------------------------


def test_capture_blocks_secret_and_verbatim_span_without_advancing_cursor(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    raw_secret_prompt = "We need a reliable deployment checklist with rollback safety steps."
    raw_verbatim_span = "never silently discard failing validation checks in production pipelines"

    # Case A: secret leak in S2 candidate (assembled dynamically so literal scanners stay clean)
    leaked_secret = "sk-" + "or-v1-" + ("AbCdEfGhIjKlMnOpQrStUvWx"[:20])
    res_secret = doctrine_capture.run_doctrine_capture(
        tmp_path,
        harvester=lambda *_a, **_kw: [{"prompt_id": "p-sec-1", "text": raw_secret_prompt}],
        s1_client=lambda *_a, **_kw: {"ok": True, "has_new_doctrine": True},
        s2_client=lambda *_a, **_kw: {
            "candidates": [_make_principle(principle=f"Avoid leaking tokens like {leaked_secret}.")]
        },
    )
    assert res_secret["status"] == "airgap_blocked"
    assert res_secret["ok"] is False
    assert res_secret["candidates"] == []
    assert any(v["code"] == "SECRET_LEAK" for v in res_secret["airgap_violations"])
    assert not (tmp_path / doctrine_capture.CANDIDATES_REL_PATH).exists()
    assert not (tmp_path / doctrine_capture.CURSOR_REL_PATH).exists()

    # Case B: verbatim >= 24-char raw prompt span leak in S2 candidate
    assert len(raw_verbatim_span) >= 24
    res_verbatim = doctrine_capture.run_doctrine_capture(
        tmp_path,
        harvester=lambda *_a, **_kw: [
            {"prompt_id": "p-verb-1", "text": f"Reminder: {raw_verbatim_span}."}
        ],
        s1_client=lambda *_a, **_kw: {"ok": True, "has_new_doctrine": True},
        s2_client=lambda *_a, **_kw: {
            "candidates": [
                _make_principle(
                    principle=f'Always remember: "{raw_verbatim_span}".'
                )
            ]
        },
    )
    assert res_verbatim["status"] == "airgap_blocked"
    assert res_verbatim["ok"] is False
    assert res_verbatim["candidates"] == []
    assert len(res_verbatim["airgap_violations"]) >= 1
    assert not (tmp_path / doctrine_capture.CANDIDATES_REL_PATH).exists()
    assert not (tmp_path / doctrine_capture.CURSOR_REL_PATH).exists()


def test_capture_rejects_candidate_with_forbidden_regex_patterns(tmp_path: Path) -> None:
    _init_git_repo(tmp_path)
    bad_cand = _make_principle(regex_patterns=[r"forbidden\s+pattern"])

    res = doctrine_capture.run_doctrine_capture(
        tmp_path,
        harvester=lambda *_a, **_kw: [
            {"prompt_id": "p-forbid-1", "text": "Favor semantic analysis over brittle static matchers."}
        ],
        s1_client=lambda *_a, **_kw: {"ok": True, "has_new_doctrine": True},
        s2_client=lambda *_a, **_kw: {"candidates": [bad_cand]},
    )

    assert res["ok"] is True
    assert res["candidates"] == []
    assert any("regex_patterns" in err for err in res["validation_errors"])


# ---------------------------------------------------------------------------
# 6. CLI registration & --json output
# ---------------------------------------------------------------------------


def test_cli_command_spec_discovery() -> None:
    discover_commands()
    spec = get_command_spec("doctrine")
    assert spec is not None
    assert spec.name == "doctrine"
    assert doctrine_cmd.COMMAND_SPEC.name == "doctrine"


def test_cli_show_render_capture_dry_run_and_audit_json(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # show --json
    rc, out = _run_doctrine_cli(["doctrine", "show", "--repo", str(REPO_ROOT), "--json"], capsys)
    assert rc == 0
    show_payload = json.loads(out)
    assert show_payload["schema_version"] == DOCTRINE_SCHEMA_VERSION
    assert len(show_payload["principles"]) > 0

    # show --id DOC-001 --json
    rc, out = _run_doctrine_cli(
        ["doctrine", "show", "--repo", str(REPO_ROOT), "--id", "DOC-001", "--json"],
        capsys,
    )
    assert rc == 0
    one_payload = json.loads(out)
    assert len(one_payload["principles"]) == 1
    assert one_payload["principles"][0]["doctrine_id"] == "DOC-001"

    # render --json
    rc, out = _run_doctrine_cli(["doctrine", "render", "--repo", str(REPO_ROOT), "--json"], capsys)
    assert rc == 0
    render_payload = json.loads(out)
    assert render_payload["ok"] is True
    assert render_payload["principles_count"] == len(show_payload["principles"])
    assert "DOC-001" in render_payload["markdown"]

    # capture --dry-run --json (isolated tmp_path, offline honest)
    _init_git_repo(tmp_path)
    monkeypatch.setattr(doctrine_capture, "_is_jev_available", lambda: False)
    monkeypatch.setattr(doctrine_capture, "_is_openrouter_available", lambda: False)
    monkeypatch.setattr(
        doctrine_capture,
        "harvest_repo_prompts",
        lambda *_a, **_kw: [{"prompt_id": "cli-p1", "text": "Keep CLI commands composable and self-registering."}],
    )
    rc, out = _run_doctrine_cli(
        ["doctrine", "capture", "--repo", str(tmp_path), "--dry-run", "--json"],
        capsys,
    )
    assert rc == 0
    cap_payload = json.loads(out)
    assert cap_payload["status"] == "intelligence_unavailable"
    assert cap_payload["dry_run"] is True
    assert not (tmp_path / doctrine_capture.CANDIDATES_REL_PATH).exists()

    # audit --json with gate missing -> exit 2 + status == "gate_not_installed"
    monkeypatch.delitem(sys.modules, "fractalpus.doctrine.gate", raising=False)
    real_gate_exists = (REPO_ROOT / "fractalpus" / "doctrine" / "gate.py").is_file()
    if not real_gate_exists:
        rc, out = _run_doctrine_cli(["doctrine", "audit", "--repo", str(REPO_ROOT), "--json"], capsys)
        assert rc == 2
        audit_missing = json.loads(out)
        assert audit_missing["ok"] is False
        assert audit_missing["status"] == "gate_not_installed"

    # audit --json with monkeypatched fake fractalpus.doctrine.gate module
    plan_file = tmp_path / "plan.md"
    plan_file.write_text("# Sample plan\nUse clean cellular drop-ins.\n", encoding="utf-8")
    seen_args: dict[str, Any] = {}

    fake_gate = types.ModuleType("fractalpus.doctrine.gate")

    def fake_evaluate(repo_root: Path, plan_text: str | None = None, **_kw: Any) -> dict[str, Any]:
        seen_args["repo_root"] = repo_root
        seen_args["plan_text"] = plan_text
        return {
            "ok": True,
            "status": "ALIGNED",
            "verdict": "ALIGNED",
            "summary": "Plan aligns with doctrine.",
            "findings": [],
        }

    fake_gate.evaluate_plan_or_diff_against_doctrine = fake_evaluate  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.doctrine.gate", fake_gate)

    rc, out = _run_doctrine_cli(
        ["doctrine", "audit", "--repo", str(tmp_path), "--plan", str(plan_file), "--json"],
        capsys,
    )
    assert rc == 0
    audit_ok = json.loads(out)
    assert audit_ok["ok"] is True
    assert audit_ok["status"] == "ALIGNED"
    assert seen_args["repo_root"] == tmp_path.resolve()
    assert "clean cellular drop-ins" in (seen_args["plan_text"] or "")


# ---------------------------------------------------------------------------
# 7. Autopilot SUBSYSTEM_SPEC discovery
# ---------------------------------------------------------------------------


def test_autopilot_subsystem_spec_and_dry_run_tick(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    spec = autopilot_sub.SUBSYSTEM_SPEC
    assert spec["name"] == "doctrine_capture"
    assert isinstance(spec["cadence_sec"], (int, float)) and spec["cadence_sec"] > 0
    assert isinstance(spec["timeout_sec"], (int, float)) and spec["timeout_sec"] > 0
    assert callable(spec["run"])

    _init_git_repo(tmp_path)
    monkeypatch.setattr(doctrine_capture, "harvest_repo_prompts", lambda *_a, **_kw: [])
    receipt = autopilot_sub.run_doctrine_capture_tick(tmp_path, config={"dry_run": True})
    assert isinstance(receipt, dict)
    assert receipt["ok"] is True
    assert receipt["status"] == "no_new_prompts"
    assert receipt["dry_run"] is True
    assert not (tmp_path / doctrine_capture.CAPTURE_RECEIPT_REL_PATH).exists()
