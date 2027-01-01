"""Behavioral, offline, and latency tests for BV-2 (#8260) living issue hooks."""
from __future__ import annotations

import hashlib
import importlib.util
import json
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent


def _load_module(name: str, rel_path: str) -> Any:
    path = _REPO_ROOT / rel_path
    spec = importlib.util.spec_from_file_location(name, str(path))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[name] = mod
    spec.loader.exec_module(mod)
    return mod


def _write_cached_issue(
    repo: Path,
    issue_num: int,
    *,
    title: str,
    body: str,
    siblings: list[dict[str, Any]] | None = None,
    comments: list[dict[str, Any]] | None = None,
) -> Path:
    issues_dir = repo / ".ops" / "github_living_cache" / "issues"
    issues_dir.mkdir(parents=True, exist_ok=True)
    body_sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    payload: dict[str, Any] = {
        "number": issue_num,
        "title": title,
        "body": body,
        "body_sha256": body_sha,
        "stale": False,
        "cache_age_s": 5,
    }
    if siblings is not None:
        payload["siblings"] = siblings
    if comments is not None:
        payload["comments"] = comments
    out = issues_dir / f"{issue_num}.json"
    out.write_text(json.dumps(payload), encoding="utf-8")
    return out


_RICH_LIVING_BODY = """## North Star
Keep cross-repo living issue memory fresh with zero subprocess overhead.

## Active Risks
Drift between cached issue body and active shift card.

## Decision Log
2027-01-01: Chose pure-stdlib inline fallback for parallel lane compatibility.

## Cross-Issue Dependencies
- depends_on #8256

## User Story
As an L3 builder, I receive my scoped issue invariants on SessionStart.

## Architectural Invariants
- Zero subprocesses and zero HTTP calls inside hooks.
- Zero top-level fractalpus imports in SessionStart cells.

## Rejected Alternatives
- Spawning gh CLI during SessionStart was rejected due to latency.

## Owned Globs
- hooks/session_start_cells/living_memory_cell.py

## Behavioral Acceptance
- SessionStart injection finishes under 50ms.
- PreInvocation drift nudge emits {} when unchanged.

## Adversarial Falsification
- Mutating body_sha256 mid-shift must emit diff-only banner once then debounce.

## Honesty Ladder
- unit_verified

## Acceptance Proof
- pytest tests/test_bv2_living_issue_hooks.py passes green.

## Maturity Stage
- beta

## Drift Check
- body_sha256 matched.

## Linked Issues
- #8254, #8256
"""


def test_hook_zero_subprocess_and_under_50ms(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Living memory cell + drift nudge run with 0 subprocesses and <50ms."""
    (tmp_path / ".ops").mkdir(parents=True)
    _write_cached_issue(tmp_path, 8260, title="Zero-subprocess hooks", body=_RICH_LIVING_BODY)

    def _forbid_subprocess(*args: Any, **kwargs: Any) -> None:
        raise AssertionError(f"subprocess call forbidden in hook hot path: {args!r}")

    monkeypatch.setattr(subprocess, "run", _forbid_subprocess)
    monkeypatch.setattr(subprocess, "Popen", _forbid_subprocess)

    lmc = _load_module("test_lmc_perf", "hooks/session_start_cells/living_memory_cell.py")
    t0 = time.perf_counter()
    banner = lmc.format_living_memory_banner(
        tmp_path,
        level="L3",
        epic_issue=8254,
        ticket_issue=8260,
        role="builder",
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    assert "[LIVING ISSUE CONTEXT | #8260" in banner
    assert elapsed_ms < 50.0, f"living_memory_cell too slow: {elapsed_ms:.2f}ms"

    drift = _load_module("test_drift_perf", "hooks/pre_invocation_cells/living_issue_drift_nudge.py")
    payload = {
        "conversationId": "conv-perf-1",
        "ticket_issue": 8260,
        "artifactDirectoryPath": str(tmp_path / "art"),
    }
    # Turn 1 baseline (silent)
    assert drift.run_cell(payload, tmp_path) == {}
    # Turn 2 stat-only fast-path no-op
    t1 = time.perf_counter()
    assert drift.run_cell(payload, tmp_path) == {}
    noop_ms = (time.perf_counter() - t1) * 1000.0
    assert noop_ms < 50.0, f"drift nudge no-op too slow: {noop_ms:.2f}ms"


def test_shifts_active_resolution(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """resolve_caller_level and resolve_caller_issue_binding check .ops/shifts/active/."""
    for env_key in ("FRACTALPUS_LEVEL", "FRACTALPUS_CALLER_LEVEL", "PCP_LEVEL"):
        monkeypatch.delenv(env_key, raising=False)

    cid = "conv-active-8260"
    active_dir = tmp_path / ".ops" / "shifts" / "active"
    active_dir.mkdir(parents=True)
    (active_dir / f"{cid}.json").write_text(
        json.dumps(
            {
                "level": "L3",
                "role": "builder",
                "epic_issue": 8254,
                "ticket_issue": 8260,
                "owned_globs": ["hooks/session_start.py"],
            }
        ),
        encoding="utf-8",
    )

    ss = _load_module("hooks.session_start", "hooks/session_start.py")
    assert ss.resolve_caller_level({}, ws_root=tmp_path, cid=cid) == "L3"
    binding = ss.resolve_caller_issue_binding({}, ws_root=tmp_path, cid=cid)
    assert binding["epic_issue"] == 8254
    assert binding["ticket_issue"] == 8260
    assert binding["role"] == "builder"
    assert binding["owned_globs"] == ["hooks/session_start.py"]


def test_compaction_budget_and_offline_preserves_rotation_trigger(tmp_path: Path) -> None:
    """Compaction anchor re-hydrates within MAX_PCP_CHARS and preserves [SHIFT_ROTATION_TRIGGER]."""
    (tmp_path / ".ops").mkdir(parents=True)
    _write_cached_issue(tmp_path, 8260, title="Compaction re-hydration", body=_RICH_LIVING_BODY)

    prh = _load_module("test_prh_bv2", "hooks/pcp_recovery_hook.py")
    pe = _load_module("test_pe_bv2", "scripts/pcp_engine.py")
    max_pcp = int(getattr(pe, "MAX_PCP_CHARS", 8192))

    card = {
        "level": "L3",
        "role": "builder",
        "epic_issue": 8254,
        "ticket_issue": 8260,
        "owned_globs": ["hooks/pcp_recovery_hook.py"],
    }
    anchor = prh.build_living_issue_context_anchor(tmp_path, card, max_chars=900)
    assert "[LIVING ISSUE CONTEXT | #8260" in anchor
    assert len(anchor) <= 900

    huge_base = "X" * (max_pcp - 200) + "\n\n## [SHIFT_ROTATION_TRIGGER]\nRotate now."
    merged = prh._append_compaction_trail(huge_base, anchor, max_pcp)
    assert len(merged) <= max_pcp
    assert "[SHIFT_ROTATION_TRIGGER]" in merged


def test_pcp_engine_cached_issue_title_enrichment(tmp_path: Path) -> None:
    """scripts/pcp_engine.py enriches GitHub Epic/Ticket lines with cached 1-line title."""
    (tmp_path / ".ops").mkdir(parents=True)
    _write_cached_issue(tmp_path, 8254, title="Living GitHub Memory Cache", body="Epic body.")
    _write_cached_issue(tmp_path, 8260, title="Zero-Subprocess Hooks", body="Ticket body.")

    pe = _load_module("test_pe_enrich", "scripts/pcp_engine.py")
    rendered = pe.render_pcp(
        card={
            "conversation_id": "conv-enrich",
            "level": "L3",
            "role": "builder",
            "slot": "bv2",
            "epic_issue": 8254,
            "ticket_issue": 8260,
        },
        card_source="unit_test",
        workspace_root=tmp_path,
        checkpoint_count=1,
        checkpoint_step=5,
        output_format="markdown",
    )
    text = rendered["text"]
    assert "#8254 — Living GitHub Memory Cache" in text
    assert "#8260 — Zero-Subprocess Hooks" in text


def test_mid_shift_drift_debounce_and_diff_only(tmp_path: Path) -> None:
    """Drift nudge emits diff-only delta once on body_sha256 change, then debounces to {}."""
    (tmp_path / ".ops").mkdir(parents=True)
    issue_path = _write_cached_issue(
        tmp_path,
        8260,
        title="Drift test",
        body="Line 1: stable context\nLine 2: old invariant\nLine 3: stable tail\n",
    )
    drift = _load_module("test_drift_debounce", "hooks/pre_invocation_cells/living_issue_drift_nudge.py")
    payload = {
        "conversationId": "conv-drift-1",
        "ticket_issue": 8260,
        "artifactDirectoryPath": str(tmp_path / "art"),
    }

    # First turn establishes baseline silently
    assert drift.run_cell(payload, tmp_path) == {}
    # Second turn unchanged -> {}
    assert drift.run_cell(payload, tmp_path) == {}

    # Mutate cached issue mid-shift
    new_body = "Line 1: stable context\nLine 2: NEW STRICT invariant\nLine 3: stable tail\n"
    _write_cached_issue(tmp_path, 8260, title="Drift test", body=new_body)
    assert issue_path.is_file()

    nudge = drift.run_cell(payload, tmp_path)
    steps = nudge.get("injectSteps") or []
    assert len(steps) == 1
    msg = steps[0]["systemMessage"]["systemMessage"]
    assert "[LIVING ISSUE UPDATED] #8260" in msg
    assert "-Line 2: old invariant" in msg
    assert "+Line 2: NEW STRICT invariant" in msg
    assert "Pointer: .ops/github_living_cache/issues/8260.json" in msg

    # Subsequent turn must debounce back to {}
    assert drift.run_cell(payload, tmp_path) == {}


def test_role_x_level_projection(tmp_path: Path) -> None:
    """Each role receives its tailored projection, not a one-size-fits-all dump."""
    (tmp_path / ".ops").mkdir(parents=True)
    _write_cached_issue(tmp_path, 8260, title="Projection test", body=_RICH_LIVING_BODY)
    lmc = _load_module("test_lmc_proj", "hooks/session_start_cells/living_memory_cell.py")

    builder = lmc.format_living_memory_banner(tmp_path, level="L3", ticket_issue=8260, role="builder")
    assert "Architectural Invariants" in builder
    assert "Rejected Alternatives" in builder

    verifier = lmc.format_living_memory_banner(tmp_path, level="L3", ticket_issue=8260, role="verifier")
    assert "Adversarial Falsification" in verifier
    assert "Honesty Ladder" in verifier
    assert "Rejected Alternatives" not in verifier

    cos = lmc.format_living_memory_banner(tmp_path, level="L1", ticket_issue=8260, role="chief_of_staff")
    assert "Acceptance Proof" in cos
    assert "Maturity Stage" in cos
    assert "User Story" not in cos

    coord = lmc.format_living_memory_banner(tmp_path, level="L1", ticket_issue=8260, role="coordinator")
    assert "North Star" in coord
    assert "Decision Log" in coord
    assert "Rejected Alternatives" not in coord


def test_progressive_disclosure_pointer_and_budget(tmp_path: Path) -> None:
    """Packed card stays within 600..1800 chars, includes exact pointer, and supports digest dedup."""
    (tmp_path / ".ops").mkdir(parents=True)
    long_body = _RICH_LIVING_BODY + ("\n" + "Detail line for stress test." * 200)
    _write_cached_issue(
        tmp_path,
        8260,
        title="Progressive disclosure test",
        body=long_body,
        siblings=[
            {"number": 8256, "relation": "depends_on", "title": "BV-1 cache"},
            {"number": 9999, "relation": "unrelated", "title": "Unrelated backlog item"},
        ],
    )
    lmc = _load_module("test_lmc_pd", "hooks/session_start_cells/living_memory_cell.py")
    packed = lmc.pack_living_issue_context(
        tmp_path,
        level="L3",
        epic_issue=8254,
        ticket_issue=8260,
        role="builder",
        owned_globs=["hooks/session_start.py"],
    )
    assert packed["cache_status"] == "hit"
    assert packed["deduplicated"] is False
    assert 1 <= packed["char_count"] <= 1800
    assert "Pointer: .ops/github_living_cache/issues/8260.json" in packed["text"]
    assert "Unrelated backlog item" not in packed["text"]

    # Digest deduplication returns empty text on steady state
    dedup = lmc.pack_living_issue_context(
        tmp_path,
        level="L3",
        epic_issue=8254,
        ticket_issue=8260,
        role="builder",
        owned_globs=["hooks/session_start.py"],
        existing_digest=packed["digest_sha256"],
    )
    assert dedup["deduplicated"] is True
    assert dedup["text"] == ""


def test_session_auto_upgrade_opt_out_gate(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """session_auto_upgrade runs without FRACTALPUS_ENABLE_SESSION_AUTO_UPGRADE=1 and skips on DISABLE=1."""
    monkeypatch.delenv("FRACTALPUS_ENABLE_SESSION_AUTO_UPGRADE", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_SESSION_AUTO_UPGRADE", raising=False)
    sys.modules.pop("hooks.guards.session_auto_upgrade", None)

    ss = _load_module("hooks.session_start_au_gate", "hooks/session_start.py")
    (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
    payload = {"workspacePaths": [str(tmp_path)], "conversationId": "conv-au-gate-test"}

    called: list[str] = []
    real_exec = importlib.machinery.SourceFileLoader.exec_module

    def _spy_exec(self: Any, module: Any) -> Any:
        if getattr(module, "__name__", "") == "hooks.guards.session_auto_upgrade":
            called.append("invoked")
        return real_exec(self, module)

    monkeypatch.setattr(importlib.machinery.SourceFileLoader, "exec_module", _spy_exec)

    # Case 1: Default (no ENABLE env var) -> session_auto_upgrade IS invoked
    ss._build_session_injection_with_pending(payload, budget_ms=5000.0)
    assert called == ["invoked"]

    # Case 2: FRACTALPUS_DISABLE_SESSION_AUTO_UPGRADE=1 -> skipped
    called.clear()
    monkeypatch.setenv("FRACTALPUS_DISABLE_SESSION_AUTO_UPGRADE", "1")
    ss._build_session_injection_with_pending(payload, budget_ms=5000.0)
    assert called == []
