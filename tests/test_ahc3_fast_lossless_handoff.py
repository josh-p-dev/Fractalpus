"""Adversarial & live timing tests for AHC-3 (#9747): <10s Fast Bounded Lossless Shift Handoff."""

from __future__ import annotations

import json
import time
from pathlib import Path
from typing import Any, Self
from urllib import request as urllib_request

import pytest

from fractalpus.bus.launch_cells import handoff as handoff_mod
from fractalpus.consolidation import full_session_handoff_organ as organ
from fractalpus.consolidation import handoff_prewarm


def _build_large_synthetic_transcript(
    transcript_dir: Path,
    *,
    target_bytes: int = 2_150_000,
    include_ops_current: Path | None = None,
) -> tuple[list[str], str]:
    """Generate a realistic 2+ MB multi-turn transcript.jsonl with directives, PRs, CIDs & errors."""
    transcript_dir.mkdir(parents=True, exist_ok=True)
    compact_path = transcript_dir / "transcript.jsonl"

    directives = [
        "FOUNDER_DIRECTIVE_1: Cure timeout_after_45.0s on Epic #9742 and issue #9747 without losing a single verbatim turn.",
        "FOUNDER_DIRECTIVE_2: Keep S0 deterministic harvest under 1s and preserve PR #9750 plus child CID 11111111-2222-3333-4444-555555555555.",
        "FOUNDER_DIRECTIVE_3: On S2 timeout, NEVER emit a hollow minimal stub; return deterministic_s0_lossless.",
    ]

    records: list[dict[str, Any]] = []
    step = 0
    for idx, directive in enumerate(directives):
        step += 1
        records.append(
            {
                "step_index": step,
                "type": "USER_INPUT",
                "source": "USER",
                "created_at": f"2027-01-01T20:0{idx}:00Z",
                "content": f"<USER_REQUEST>\n{directive}\n</USER_REQUEST>",
            }
        )

    step += 1
    records.append(
        {
            "step_index": step,
            "type": "TOOL_RESULT",
            "source": "TOOL",
            "status": "ERROR",
            "created_at": "2027-01-01T20:05:00Z",
            "content": "Command exited with code 1: pytest failed on synthetic fixture #9747 (spawned 22222222-3333-4444-5555-666666666666)",
        }
    )

    lines = [json.dumps(r, ensure_ascii=False) for r in records]
    current_bytes = sum(len(line.encode("utf-8")) + 1 for line in lines)

    filler_body = (
        "PLANNER_TRACE: Auditing #9742 #9747 PR #9750 child cid 33333333-4444-5555-6666-777777777777. "
        + ("log_segment_alpha_beta_gamma_delta " * 40)
    )
    while current_bytes < target_bytes:
        step += 1
        rec = {
            "step_index": step,
            "type": "PLANNER_RESPONSE",
            "source": "MODEL",
            "created_at": "2027-01-01T20:10:00Z",
            "tool_calls": [{"name": "run_command"}],
            "content": filler_body,
        }
        line = json.dumps(rec, ensure_ascii=False)
        lines.append(line)
        current_bytes += len(line.encode("utf-8")) + 1

    compact_path.write_text("\n".join(lines) + "\n", encoding="utf-8")

    current_md_marker = "CURRENT_MD_SNAPSHOT_EPIC_9742_ACTIVE_PR_9750"
    if include_ops_current is not None:
        ops_dir = include_ops_current / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "CURRENT.md").write_text(
            f"# Live Ops\n- {current_md_marker}\n- Active Issue: #9747\n",
            encoding="utf-8",
        )

    return directives, current_md_marker


def test_large_2mb_transcript_completes_under_10s_losslessly(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    repo_root = tmp_path / "repo"
    out_dir = tmp_path / "out"
    directives, current_md_marker = _build_large_synthetic_transcript(
        logs_dir,
        target_bytes=2_150_000,
        include_ops_current=repo_root,
    )
    assert (logs_dir / "transcript.jsonl").stat().st_size >= 2_000_000

    t0 = time.perf_counter()
    res = organ.synthesize_lossless_shift_handoff(
        "cid-ahc3-2mb",
        out_dir,
        transcript_dir=logs_dir,
        repo_root=repo_root,
        live_s2=False,
        live_s1=False,
        use_prewarm_cache=False,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    receipt = res["receipt"]
    md = res["handoff_markdown"]

    assert elapsed_ms < 10_000.0, f"Expected <10000ms, got {elapsed_ms:.1f}ms"
    assert receipt["fallback_reason"] != "timeout_after_45.0s"
    assert receipt["fallback_mode"] == organ.FALLBACK_MODE_DETERMINISTIC_S0_LOSSLESS
    assert receipt["verbatim_user_turns_preserved"] == receipt["verbatim_user_turns_total"] == len(directives)
    for d in directives:
        assert d in md
    assert current_md_marker in md
    assert "9742" in md
    assert "9747" in md
    assert "11111111-2222-3333-4444-555555555555" in md
    assert receipt["tool_errors_count"] >= 1


def test_hung_s2_callable_returns_deterministic_s0_lossless_under_9_5s(tmp_path: Path) -> None:
    logs_dir = tmp_path / "logs"
    out_dir = tmp_path / "out_hung"
    directives, _ = _build_large_synthetic_transcript(logs_dir, target_bytes=250_000)

    def _hung_s2(**_kwargs: Any) -> str:
        time.sleep(20.0)
        return json.dumps({"executive_summary": "should never arrive"})

    t0 = time.perf_counter()
    res = organ.synthesize_lossless_shift_handoff(
        "cid-ahc3-hung-s2",
        out_dir,
        transcript_dir=logs_dir,
        live_s2=True,
        live_s1=False,
        openrouter_fn=_hung_s2,
        use_prewarm_cache=False,
    )
    elapsed_s = time.perf_counter() - t0
    receipt = res["receipt"]
    md = res["handoff_markdown"]

    assert elapsed_s < 9.5, f"Hung S2 exceeded 9.5s bound: {elapsed_s:.2f}s"
    assert receipt["fallback_mode"] == organ.FALLBACK_MODE_DETERMINISTIC_S0_LOSSLESS
    assert str(receipt["fallback_reason"]).startswith("timeout:")
    assert receipt["fallback_reason"] != "timeout_after_45.0s"
    assert receipt["verbatim_user_turns_preserved"] == receipt["verbatim_user_turns_total"] == len(directives)
    for d in directives:
        assert d in md


def test_yellow_prewarm_caches_s0_for_sub_2s_red_rotation(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    logs_dir = tmp_path / "logs"
    red_out = tmp_path / "red_out"
    cid = "cid-ahc3-prewarm"
    directives, current_md_marker = _build_large_synthetic_transcript(
        logs_dir,
        target_bytes=2_050_000,
        include_ops_current=repo_root,
    )

    prewarm_res = handoff_prewarm.run_prewarm_sync(
        repo_root,
        cid,
        context_pct=75.0,
        step_index=100,
        transcript_dir=logs_dir,
    )
    assert prewarm_res["ok"] is True
    assert prewarm_res["status"] == "prewarmed"

    t0 = time.perf_counter()
    red_res = organ.synthesize_lossless_shift_handoff(
        cid,
        red_out,
        repo_root=repo_root,
        live_s2=True,
        live_s1=True,
        use_prewarm_cache=True,
    )
    red_elapsed_s = time.perf_counter() - t0

    assert red_elapsed_s < 2.0, f"RED rotation with prewarm took {red_elapsed_s:.3f}s"
    assert red_res["receipt"]["prewarm_cache_hit"] is True
    assert red_res["receipt"]["verbatim_user_turns_preserved"] == len(directives)
    assert red_res["receipt"]["verbatim_user_turns_total"] == len(directives)
    assert current_md_marker in red_res["handoff_markdown"]
    for d in directives:
        assert d in red_res["handoff_markdown"]


def test_live_http_path_makes_at_most_one_bounded_s2_call(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logs_dir = tmp_path / "logs"
    out_dir = tmp_path / "out_single_call"
    _build_large_synthetic_transcript(logs_dir, target_bytes=600_000)

    urlopen_calls: list[float] = []

    class _FakeResp:
        def __enter__(self) -> Self:
            return self

        def __exit__(self, *_args: object) -> None:
            return None

        def read(self) -> bytes:
            return json.dumps(
                {
                    "choices": [
                        {
                            "message": {
                                "content": json.dumps(
                                    {
                                        "executive_summary": "Single bounded S2 ok",
                                        "behavioral_post_mortem": [],
                                        "architectural_decisions": [],
                                        "rejected_dead_ends": [],
                                        "live_state_and_checklist": ["Resume"],
                                    }
                                )
                            }
                        }
                    ]
                }
            ).encode("utf-8")

    def _fake_urlopen(_req: Any, timeout: float = 0.0) -> _FakeResp:
        urlopen_calls.append(float(timeout))
        return _FakeResp()

    monkeypatch.setattr(organ, "resolve_openrouter_key", lambda: "synthetic-test-key")
    monkeypatch.setattr(urllib_request, "urlopen", _fake_urlopen)

    res = organ.synthesize_lossless_shift_handoff(
        "cid-ahc3-single-http",
        out_dir,
        transcript_dir=logs_dir,
        live_s2=True,
        live_s1=True,
        use_prewarm_cache=False,
    )
    assert len(urlopen_calls) == 1
    assert urlopen_calls[0] <= 8.0
    assert res["receipt"]["s2_status"] == "ok"
    assert res["receipt"]["repair_passes"] == 0


def test_handoff_cell_timeout_never_emits_hollow_minimal_stub(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    logs_dir = tmp_path / "logs"
    repo_root = tmp_path / "repo"
    out_dir = tmp_path / "out_cell_timeout"
    directives, current_md_marker = _build_large_synthetic_transcript(
        logs_dir,
        target_bytes=200_000,
        include_ops_current=repo_root,
    )

    def _slow_organ(*_args: Any, **_kwargs: Any) -> dict[str, Any]:
        time.sleep(0.5)
        return {"handoff_markdown": "too late"}

    monkeypatch.setattr(organ, "synthesize_lossless_shift_handoff", _slow_organ)

    res = handoff_mod.synthesize_and_attach_handoff_from_cid(
        "cid-ahc3-cell-timeout",
        out_dir=out_dir,
        repo_root=repo_root,
        transcript_dir=logs_dir,
        timeout_s=0.05,
    )
    assert res["ok"] is False
    assert res["degraded"] is True
    assert res["timed_out"] is True
    assert res["fallback_mode"] == "deterministic_s0_lossless"
    assert "Minimal Shift Handoff (Timeout Fallback)" not in res["markdown"]
    assert res["verbatim_user_turns_preserved"] == res["verbatim_user_turns_total"] == len(directives)
    for d in directives:
        assert d in res["markdown"]
    assert current_md_marker in res["markdown"]
