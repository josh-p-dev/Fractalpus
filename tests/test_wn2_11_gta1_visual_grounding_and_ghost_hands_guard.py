"""Behavioral tests for WN2-11: GTA1 visual grounding judge, DPI roi_norm_milli,
ElementStore persistence, and autonomic Ghost Hands browser subagent guard.
"""
from __future__ import annotations

import base64
import hashlib
import json
import os
from pathlib import Path
import sqlite3
import sys
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID  # noqa: E402
from fractalpus.ghost_hands.gta1_grounding_judge import (  # noqa: E402
    EXECUTION_KIND_FAIL_CLOSED,
    EXECUTION_KIND_HOSTED_API,
    OUTCOME_ACT,
    OUTCOME_ESCALATE,
    OUTCOME_HOLD,
    Gta1Candidate,
    Gta1GroundingJudge,
    Gta1JudgeConfig,
    MonitorDpiGeometry,
    RoiNormMilli,
    build_screenseeker_zoom_plan,
    judge_candidates_gta1,
    px_box_to_roi_norm_milli,
    roi_norm_milli_to_px_box,
    verify_redacted_regions_black,
)
from fractalpus.ghost_hands.element_store import ElementStore  # noqa: E402
from fractalpus.ghost_hands.grounding_cascade import (  # noqa: E402
    GroundingTarget,
    TieredGroundingCascade,
    resolve_gta1_disambiguation,
)
from fractalpus.ghost_hands.jev_vision_pyramid import (  # noqa: E402
    JevVisualPyramid,
    encode_png_rgb,
    load_png_rgb,
    redact_png_regions,
)
from fractalpus.octopus_ledger.emitter import read_ledger_events  # noqa: E402
from hooks import pre_tool_use_dispatcher  # noqa: E402

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _stage_certified_s0_allow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> tuple[Path, str]:
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.delenv("FRACTALPUS_DOUBLE_CHECK_S0", raising=False)
    target_dir = tmp_path / "native_s0_ok"
    target_dir.mkdir(parents=True, exist_ok=True)
    impl_py = target_dir / "_fractalpus-native_impl.py"
    impl_py.write_text(
        "import json\n"
        "print(json.dumps({'decision': 'allow', 'additionalContext': '[NATIVE-S0-OK]'}))\n",
        encoding="utf-8",
        newline="\n",
    )
    if os.name == "nt":
        exe = target_dir / "fractalpus-native.cmd"
        exe.write_text(
            f'@echo off\r\n"{sys.executable}" -B -I "{impl_py}" %*\r\n',
            encoding="utf-8",
        )
    else:
        exe = target_dir / "fractalpus-native"
        exe.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" -B -I "{impl_py}" "$@"\n',
            encoding="utf-8",
            newline="\n",
        )
        exe.chmod(0o755)
    sha = _sha256_file(exe)
    (target_dir / "SHA256SUMS.txt").write_text(
        f"{sha}  {exe.name}\n",
        encoding="utf-8",
        newline="\n",
    )
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(exe))
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_SHA256", sha)
    return exe, sha


def _is_deny(resp: Any) -> bool:
    if not isinstance(resp, dict):
        return False
    if str(resp.get("decision") or "").strip().lower() in {"deny", "block"}:
        return True
    if str(resp.get("permissionDecision") or "").strip().lower() in {"deny", "block"}:
        return True
    if resp.get("continue") is False:
        return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        if str(hso.get("permissionDecision") or "").strip().lower() in {"deny", "block"}:
            return True
        if str(hso.get("decision") or "").strip().lower() in {"deny", "block"}:
            return True
    return False


def _response_text(resp: Any) -> str:
    if not isinstance(resp, dict):
        return ""
    parts: list[str] = []
    for key in ("reason", "systemMessage", "permissionDecisionReason", "additionalContext"):
        val = resp.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        for key in ("permissionDecisionReason", "additionalContext", "reason"):
            val = hso.get(key)
            if isinstance(val, str) and val:
                parts.append(val)
    return "\n".join(parts)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    return [
        json.loads(ln)
        for ln in path.read_text(encoding="utf-8").splitlines()
        if ln.strip()
    ]


def _make_isolated_ws(tmp_path: Path, *, config: dict[str, Any] | None = None) -> Path:
    ws = tmp_path / "ws"
    ops = ws / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    if config is not None:
        (ops / "fractalpus.json").write_text(json.dumps(config), encoding="utf-8")
    return ws


def _draw_rect(
    buf: bytearray,
    width: int,
    height: int,
    x: int,
    y: int,
    w: int,
    h: int,
    rgb: tuple[int, int, int],
) -> None:
    x0, y0 = max(0, x), max(0, y)
    x1, y1 = min(width, x + w), min(height, y + h)
    stride = width * 3
    row = bytes(rgb) * (x1 - x0)
    for py in range(y0, y1):
        off = py * stride + x0 * 3
        buf[off : off + len(row)] = row


def _make_scene_png(
    width: int = 320,
    height: int = 180,
    *,
    sensitive_rect: tuple[int, int, int, int] | None = None,
) -> bytes:
    buf = bytearray([28, 34, 42]) * (width * height)
    _draw_rect(buf, width, height, 20, 20, 28, 24, (64, 160, 240))
    _draw_rect(buf, width, height, 80, 20, 28, 24, (240, 190, 40))
    _draw_rect(buf, width, height, 140, 20, 28, 24, (80, 210, 120))
    if sensitive_rect is not None:
        sx, sy, sw, sh = sensitive_rect
        _draw_rect(buf, width, height, sx, sy, sw, sh, (255, 255, 255))
        _draw_rect(buf, width, height, sx + 2, sy + 2, max(1, sw - 4), max(1, sh - 4), (240, 30, 90))
    return encode_png_rgb(width, height, bytes(buf))


def _make_candidates(count: int = 3) -> list[Gta1Candidate]:
    return [
        Gta1Candidate(
            candidate_id=f"c{i}",
            bbox_px=(20 + i * 60, 20, 28, 24),
            label=f"Control {i}",
            source_tier="som",
            prior_score=1.0 - i * 0.1,
        )
        for i in range(count)
    ]


# ---------------------------------------------------------------------------
# Area 1: Autonomic Ghost Hands browser subagent DENY (fallback + native S0)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("use_native_s0", [False, True])
def test_browser_subagent_denied_autonomically_on_both_dispatch_paths(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    use_native_s0: bool,
) -> None:
    ws = _make_isolated_ws(tmp_path)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ws / ".ops"))
    if use_native_s0:
        _stage_certified_s0_allow(tmp_path, monkeypatch)

    payload = {
        "hook_event_name": "PreToolUse",
        "cwd": str(ws),
        "conversation_id": f"conv-browser-deny-{int(use_native_s0)}",
        "tool_name": "invoke_subagent",
        "tool_input": {
            "TypeName": "browser",
            "Prompt": "Scrape https://example.com",
        },
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(payload, allow_native=use_native_s0)

    assert _is_deny(resp), f"expected deny (native_s0={use_native_s0}), got {resp}"
    text = _response_text(resp)
    assert "fractalpus hands multitab" in text
    assert "fractalpus hands web-rag" in text
    assert "GhostHands().browse_swarm" in text


@pytest.mark.parametrize(
    ("tool_name", "arg_key", "arg_val"),
    [
        ("agent", "subagent_type", "browser"),
        ("task", "subagent_type", "BROWSER"),
        ("Task", "subagentType", " Browser "),
        ("invoke_subagent", "type_name", "Browser"),
    ],
)
def test_agent_and_task_browser_subagent_variants_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    tool_name: str,
    arg_key: str,
    arg_val: str,
) -> None:
    ws = _make_isolated_ws(tmp_path)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ws / ".ops"))
    payload = {
        "hook_event_name": "PreToolUse",
        "cwd": str(ws),
        "tool_name": tool_name,
        "tool_input": {
            arg_key: arg_val,
            "prompt": "Open dashboard and read metrics",
        },
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(payload, allow_native=False)

    assert _is_deny(resp), f"expected deny for {tool_name}({arg_key}={arg_val!r}), got {resp}"
    text = _response_text(resp)
    assert "fractalpus hands multitab" in text
    assert "fractalpus hands web-rag" in text
    assert "GhostHands().browse_swarm" in text


# ---------------------------------------------------------------------------
# Area 2: Valid [GHOST_HANDS_FALLBACK_REASON: ...] allowed + JSONL audit log
# ---------------------------------------------------------------------------


def test_browser_subagent_with_valid_fallback_reason_allows_and_logs_jsonl(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_isolated_ws(tmp_path)
    ops_dir = ws / ".ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    reason = "interactive user-pane OAuth login flow"
    payload = {
        "hook_event_name": "PreToolUse",
        "cwd": str(ws),
        "conversation_id": "conv-oauth-fallback",
        "tool_name": "invoke_subagent",
        "tool_input": {
            "TypeName": "browser",
            "Prompt": f"Sign in to portal [GHOST_HANDS_FALLBACK_REASON: {reason}]",
        },
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(payload, allow_native=False)

    assert not _is_deny(resp), f"expected allow with valid fallback reason, got {resp}"
    text = _response_text(resp)
    assert "[GHOST-HANDS-FALLBACK-LOGGED]" in text

    gap_log = ops_dir / "capability_gaps.jsonl"
    entries = _read_jsonl(gap_log)
    assert len(entries) == 1
    entry = entries[0]
    assert entry["surface"] == "ghost_hands_browser_guard"
    assert entry["tool_name"] == "invoke_subagent"
    assert entry["target"] == "browser"
    assert entry["matched_kind"] == "browser_subagent_fallback"
    assert entry["reason"] == reason
    assert entry["conversation_id"] == "conv-oauth-fallback"
    assert isinstance(entry.get("timestamp_utc"), str) and entry["timestamp_utc"]
    assert "ghost_hands" in entry.get("matched_organs", [])
    assert "cul" in entry.get("matched_organs", [])


# ---------------------------------------------------------------------------
# Area 3: Short/empty reason denied; non-browser & explicit opt-out allowed
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "prompt",
    [
        "Sign in [GHOST_HANDS_FALLBACK_REASON: too short]",
        "Sign in [GHOST_HANDS_FALLBACK_REASON:    ]",
    ],
)
def test_short_or_empty_fallback_reason_still_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    prompt: str,
) -> None:
    ws = _make_isolated_ws(tmp_path)
    ops_dir = ws / ".ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    payload = {
        "hook_event_name": "PreToolUse",
        "cwd": str(ws),
        "tool_name": "invoke_subagent",
        "tool_input": {"TypeName": "browser", "Prompt": prompt},
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(payload, allow_native=False)

    assert _is_deny(resp), f"expected deny for short/empty fallback reason, got {resp}"
    assert "12" in _response_text(resp)
    assert not (ops_dir / "capability_gaps.jsonl").exists()


def test_non_browser_subagent_allowed_without_gap_log(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_isolated_ws(tmp_path)
    ops_dir = ws / ".ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    from hooks.guards import autonomic_organ_bypass_guard

    payload = {
        "hook_event_name": "PreToolUse",
        "cwd": str(ws),
        "tool_name": "invoke_subagent",
        "tool_input": {
            "TypeName": "research",
            "Prompt": "Summarize architecture docs in the repository",
        },
    }
    # Verify autonomic_organ_bypass_guard (and ghost_hands_browser_guard) allow research directly.
    guard_resp = autonomic_organ_bypass_guard.evaluate_pre_tool_use(payload)
    assert not _is_deny(guard_resp), f"expected guard allow for research subagent, got {guard_resp}"

    # Verify full dispatcher allows non-browser coordinator-permitted subagent type cleanly.
    img_payload = {
        "hook_event_name": "PreToolUse",
        "cwd": str(ws),
        "tool_name": "invoke_subagent",
        "tool_input": {
            "TypeName": "image-generator",
            "Prompt": "Generate a small diagram icon",
        },
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(img_payload, allow_native=False)

    assert not _is_deny(resp), f"expected allow for image-generator subagent, got {resp}"
    assert not (ops_dir / "capability_gaps.jsonl").exists()


def test_explicit_config_opt_out_allows_browser_subagent(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ws = _make_isolated_ws(
        tmp_path,
        config={"ghost_hands": {"enabled": False}, "cul": {"enabled": False}},
    )
    ops_dir = ws / ".ops"
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    payload = {
        "hook_event_name": "PreToolUse",
        "cwd": str(ws),
        "tool_name": "invoke_subagent",
        "tool_input": {
            "TypeName": "browser",
            "Prompt": "Scrape https://example.com",
        },
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(payload, allow_native=False)

    assert not _is_deny(resp), f"expected allow when both ghost_hands and cul are disabled, got {resp}"
    assert not (ops_dir / "capability_gaps.jsonl").exists()


# ---------------------------------------------------------------------------
# Area 4: roi_norm_milli DPI round-trip, validation, and ElementStore storage
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("dpi_scale", [1.0, 1.25, 1.5, 2.0])
@pytest.mark.parametrize("origin", [(0, 0), (1920, -180), (-2560, 120)])
@pytest.mark.parametrize("space", ["physical", "logical"])
@pytest.mark.parametrize("box_format", ["xywh", "xyxy"])
def test_roi_norm_milli_round_trip_mixed_dpi_and_origins(
    dpi_scale: float,
    origin: tuple[int, int],
    space: str,
    box_format: str,
) -> None:
    mon = MonitorDpiGeometry(
        monitor_id=f"mon_{dpi_scale}_{origin[0]}",
        origin_x=origin[0],
        origin_y=origin[1],
        width_px=2560,
        height_px=1440,
        dpi_scale=dpi_scale,
    )
    if space == "physical":
        ox, oy, w_lim, h_lim = mon.origin_x, mon.origin_y, mon.width_px, mon.height_px
    else:
        ox, oy = mon.eff_logical_origin_x, mon.eff_logical_origin_y
        w_lim, h_lim = mon.logical_width, mon.logical_height

    x0 = ox + int(round(w_lim * 0.25))
    y0 = oy + int(round(h_lim * 0.30))
    bw = int(round(w_lim * 0.10))
    bh = int(round(h_lim * 0.12))
    src_box = (x0, y0, bw, bh) if box_format == "xywh" else (x0, y0, x0 + bw, y0 + bh)

    roi = px_box_to_roi_norm_milli(src_box, mon, space=space, box_format=box_format)
    assert isinstance(roi, RoiNormMilli)
    assert 0 <= roi.x0 < roi.x1 <= 1000
    assert 0 <= roi.y0 < roi.y1 <= 1000

    reconstructed = roi_norm_milli_to_px_box(roi, mon, space=space, box_format=box_format)
    # 1 milli-unit spans up to width/1000 px (~2.56px at 2560px); check <= max(1, ceil(span/1000))
    tol_x = max(1, int(round(w_lim / 1000.0)))
    tol_y = max(1, int(round(h_lim / 1000.0)))
    tols = (tol_x, tol_y, tol_x, tol_y)
    for got, want, tol in zip(reconstructed, src_box, tols):
        assert abs(got - want) <= tol, (
            f"drift exceeded tolerance for dpi={dpi_scale}, origin={origin}, "
            f"space={space}, fmt={box_format}: got={reconstructed}, want={src_box}, tol={tols}"
        )


def test_roi_norm_milli_1000x1000_exact_1px_round_trip() -> None:
    mon = MonitorDpiGeometry(
        monitor_id="exact_1000",
        origin_x=500,
        origin_y=-300,
        width_px=1000,
        height_px=1000,
        dpi_scale=1.25,
    )
    box = (625, -100, 120, 80)
    roi = px_box_to_roi_norm_milli(box, mon, space="physical", box_format="xywh")
    back = roi_norm_milli_to_px_box(roi, mon, space="physical", box_format="xywh")
    for got, want in zip(back, box):
        assert abs(got - want) <= 1


@pytest.mark.parametrize(
    "bad_args",
    [
        (-1, 0, 100, 100),
        (0, 0, 1001, 100),
        (500, 0, 500, 100),
        (600, 0, 400, 100),
        (0, 300, 100, 200),
        (True, 0, 100, 100),
        (0, 0, False, 100),
        (0.5, 0, 100, 100),
    ],
)
def test_roi_norm_milli_strict_validation_rejects_invalid_coords(
    bad_args: tuple[Any, Any, Any, Any],
) -> None:
    with pytest.raises((TypeError, ValueError)):
        RoiNormMilli(*bad_args)


def test_element_store_roi_norm_milli_persistence_and_migration(tmp_path: Path) -> None:
    db_path = tmp_path / "elements.sqlite3"
    # Pre-create a legacy table without roi_norm_milli_json to exercise safe migration.
    with sqlite3.connect(str(db_path)) as conn:
        conn.execute(
            """
            CREATE TABLE ui_elements_meta (
                id INTEGER PRIMARY KEY AUTOINCREMENT,
                app_origin TEXT NOT NULL,
                route_pattern TEXT NOT NULL,
                element_key TEXT NOT NULL,
                role_tag TEXT NOT NULL,
                attrs TEXT NOT NULL DEFAULT '',
                visible_text TEXT NOT NULL DEFAULT '',
                bbox_json TEXT,
                viewport_hash TEXT NOT NULL DEFAULT '',
                locator_json TEXT,
                last_verified_at REAL NOT NULL,
                use_count INTEGER NOT NULL DEFAULT 0,
                fail_count INTEGER NOT NULL DEFAULT 0,
                demoted INTEGER NOT NULL DEFAULT 0,
                UNIQUE(app_origin, route_pattern, element_key)
            )
            """
        )

    store = ElementStore(db_path)
    try:
        roi = (120, 240, 360, 480)
        rec = store.upsert(
            "https://app.example",
            "/dashboard",
            "save_btn",
            role_tag="button",
            visible_text="Save",
            bbox=[120, 240, 240, 240],
            roi_norm_milli=roi,
        )
        assert rec.roi_norm_milli == roi

        fetched = store.get("https://app.example", "/dashboard", "save_btn")
        assert fetched is not None
        assert fetched.roi_norm_milli == roi

        found = store.search(
            "Save",
            app_origin="https://app.example",
            route_pattern="/dashboard",
        )
        assert found and found[0].record.roi_norm_milli == roi

        with pytest.raises((TypeError, ValueError)):
            store.upsert(
                "https://app.example",
                "/dashboard",
                "bad_btn",
                role_tag="button",
                roi_norm_milli=(900, 100, 100, 200),
            )
    finally:
        store.close()


# ---------------------------------------------------------------------------
# Area 5: GTA1 K-candidate judge, redaction rail, ledger, and wrappers
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("k", [1, 3, 5])
def test_gta1_single_batched_call_evaluates_k_candidates_and_acts(k: int) -> None:
    candidates = _make_candidates(k)
    calls: list[tuple[dict[str, Any], list[dict[str, Any]]]] = []

    def fake_transport(state: dict[str, Any], questions: list[dict[str, Any]], assets: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((state, questions))
        scores = {c.candidate_id: (0.91 if i == 0 else 0.25) for i, c in enumerate(candidates)}
        return {
            "answers": {
                "gta1_choice": candidates[0].candidate_id,
                **{f"gta1_score_{cid}": sc for cid, sc in scores.items()},
            },
            "call_id": f"jev_batch_k{k}",
            "input_tokens": 500,
            "output_tokens": 0,
            "model_id": HOSTED_JEV_MODEL_ID,
            "endpoint": HOSTED_JEV_ENDPOINT,
        }

    cfg = Gta1JudgeConfig(top_k=k)
    result = judge_candidates_gta1(
        "click save icon",
        candidates,
        frame_size=(320, 180),
        config=cfg,
        transport=fake_transport,
    )

    assert len(calls) == 1
    _state, questions = calls[0]
    assert len(questions) == 1 + k
    assert questions[0]["type"] == "choice"
    assert all(q["type"] == "score" for q in questions[1:])
    assert result.outcome == OUTCOME_ACT
    assert result.selected_candidate_id == "c0"
    assert result.confidence == pytest.approx(0.91)
    assert result.execution_kind == EXECUTION_KIND_HOSTED_API
    assert result.abstained is False
    assert result.zoom_plan is None


def test_gta1_borderline_and_narrow_margin_escalate_with_2_level_zoom_plan() -> None:
    candidates = _make_candidates(3)

    def borderline_transport(state: Any, questions: Any, assets: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "scores": {"c0": 0.62, "c1": 0.40, "c2": 0.15},
            "call_id": "jev_borderline",
        }

    res_l1 = judge_candidates_gta1(
        "small toolbar icon",
        candidates,
        frame_size=(320, 180),
        transport=borderline_transport,
        current_zoom_level=0,
    )
    assert res_l1.outcome == OUTCOME_ESCALATE
    assert res_l1.zoom_plan is not None
    assert res_l1.zoom_plan.level == 1
    assert res_l1.zoom_plan.max_levels == 2

    res_l2 = judge_candidates_gta1(
        "small toolbar icon",
        candidates,
        frame_size=(320, 180),
        transport=borderline_transport,
        current_zoom_level=1,
    )
    assert res_l2.outcome == OUTCOME_ESCALATE
    assert res_l2.zoom_plan is not None
    assert res_l2.zoom_plan.level == 2

    # Exhausted zoom levels must fail closed to hold.
    res_exhausted = judge_candidates_gta1(
        "small toolbar icon",
        candidates,
        frame_size=(320, 180),
        transport=borderline_transport,
        current_zoom_level=2,
    )
    assert res_exhausted.outcome == OUTCOME_HOLD
    assert res_exhausted.zoom_plan is None

    # Narrow margin at high confidence also escalates.
    res_narrow = judge_candidates_gta1(
        "ambiguous icons",
        candidates,
        frame_size=(320, 180),
        transport=lambda *a, **kw: {"scores": {"c0": 0.80, "c1": 0.72, "c2": 0.10}},
    )
    assert res_narrow.outcome == OUTCOME_ESCALATE
    assert res_narrow.zoom_plan is not None

    # Helper respects max_levels boundary.
    assert build_screenseeker_zoom_plan(candidates[0], (320, 180), level=3, max_levels=2) is None


@pytest.mark.parametrize(
    ("resp", "expected_reason"),
    [
        ({"scores": {"c0": 0.30, "c1": 0.20, "c2": 0.10}}, "low_confidence"),
        ({"abstained": True}, "model_abstained"),
        ({"unexpected": "garbage"}, "transport_malformed"),
    ],
)
def test_gta1_hold_fail_closed_on_low_conf_abstention_and_malformed(
    resp: dict[str, Any],
    expected_reason: str,
) -> None:
    result = judge_candidates_gta1(
        "find button",
        _make_candidates(3),
        frame_size=(320, 180),
        transport=lambda *a, **kw: resp,
    )
    assert result.outcome == OUTCOME_HOLD
    assert result.abstained is True
    assert result.selected_candidate_id is None
    assert expected_reason in result.reason


def test_gta1_tie_escalates_then_holds_when_zoom_exhausted() -> None:
    tie_transport = lambda *a, **kw: {"scores": {"c0": 0.82, "c1": 0.82, "c2": 0.10}}  # noqa: E731
    res_esc = judge_candidates_gta1(
        "duplicate button",
        _make_candidates(3),
        frame_size=(320, 180),
        transport=tie_transport,
        current_zoom_level=0,
    )
    assert res_esc.outcome == OUTCOME_ESCALATE
    assert res_esc.reason == "ambiguous_tie"
    assert res_esc.zoom_plan is not None

    res_hold = judge_candidates_gta1(
        "duplicate button",
        _make_candidates(3),
        frame_size=(320, 180),
        transport=tie_transport,
        current_zoom_level=2,
    )
    assert res_hold.outcome == OUTCOME_HOLD
    assert res_hold.reason == "zoom_exhausted"


def test_gta1_unconfigured_live_mode_fails_closed_hold(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("TYPESAFE_API_KEY", raising=False)
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    judge = Gta1GroundingJudge(config=Gta1JudgeConfig(live=True), transport=None)
    result = judge.judge("find save button", _make_candidates(2), frame_size=(320, 180))
    assert result.outcome == OUTCOME_HOLD
    assert result.reason == "hosted_jev_unconfigured"
    assert result.execution_kind == EXECUTION_KIND_FAIL_CLOSED


def test_gta1_redaction_check_blocks_unredacted_before_wire_send() -> None:
    sensitive = (200, 100, 60, 30)
    unredacted_png = _make_scene_png(320, 180, sensitive_rect=sensitive)
    assert verify_redacted_regions_black(unredacted_png, [sensitive]) is False

    wire_calls = 0

    def counting_transport(*args: Any, **kwargs: Any) -> dict[str, Any]:
        nonlocal wire_calls
        wire_calls += 1
        return {"scores": {"c0": 0.95, "c1": 0.10, "c2": 0.10}}

    blocked = judge_candidates_gta1(
        "click save",
        _make_candidates(3),
        image_bytes=unredacted_png,
        sensitive_regions=[sensitive],
        transport=counting_transport,
    )
    assert blocked.outcome == OUTCOME_HOLD
    assert blocked.reason == "redaction_verification_failed"
    assert blocked.redaction_verified is False
    assert wire_calls == 0

    redacted_png, _ = redact_png_regions(unredacted_png, [sensitive], fill_rgb=(0, 0, 0))
    assert verify_redacted_regions_black(redacted_png, [sensitive]) is True

    allowed = judge_candidates_gta1(
        "click save",
        _make_candidates(3),
        image_bytes=redacted_png,
        sensitive_regions=[sensitive],
        transport=counting_transport,
    )
    assert allowed.outcome == OUTCOME_ACT
    assert allowed.redaction_verified is True
    assert allowed.redacted_regions_count == 1
    assert wire_calls == 1


def test_gta1_decision_contract_and_effect_emitted_to_ledger(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / "ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    monkeypatch.setenv("FRACTALPUS_OPS_DIR", str(ops_dir))

    res = judge_candidates_gta1(
        "click save",
        _make_candidates(3),
        frame_size=(320, 180),
        transport=lambda *a, **kw: {
            "scores": {"c0": 0.92, "c1": 0.20, "c2": 0.10},
            "call_id": "jev_ledger_act",
        },
        ops_dir=ops_dir,
    )
    assert res.decision_contract.get("schema_version") == "DecisionContractV1"
    assert res.decision_effect.get("schema_version") == "DecisionEffectV1"
    assert res.decision_effect.get("claimed_state") == "EFFECTIVE"

    events = read_ledger_events(ops_dir=ops_dir)
    gta_events = [e for e in events if e.get("organ_id") == res.decision_contract["producer_id"]]
    invoked = [e for e in gta_events if e.get("event_type") == "invoked"]
    effective = [e for e in gta_events if e.get("event_type") == "effective"]
    assert invoked, f"expected invoked ledger event, got {gta_events}"
    assert effective, f"expected effective ledger event, got {gta_events}"
    assert effective[-1]["detail"]["decision_contract"]["schema_version"] == "DecisionContractV1"
    assert effective[-1]["detail"]["decision_effect"]["schema_version"] == "DecisionEffectV1"


def test_jev_pyramid_and_grounding_cascade_gta1_wrappers_redact_and_judge() -> None:
    sensitive = (200, 100, 60, 30)
    raw_png = _make_scene_png(320, 180, sensitive_rect=sensitive)
    candidates = _make_candidates(3)

    captured_assets: list[bytes] = []

    def inspecting_transport(state: Any, questions: Any, assets: dict[str, dict[str, str]], **kwargs: Any) -> dict[str, Any]:
        raw_b64 = assets["gta1_frame"]["data_base64"]
        captured_assets.append(base64.b64decode(raw_b64))
        return {"scores": {"c0": 0.90, "c1": 0.30, "c2": 0.10}, "call_id": "jev_wrapper"}

    pyramid = JevVisualPyramid()
    pyr_res = pyramid.judge_candidates_gta1(
        "click save",
        candidates,
        image=raw_png,
        sensitive_regions=[sensitive],
        transport=inspecting_transport,
        force_stdlib=True,
    )
    assert pyr_res.outcome == OUTCOME_ACT
    assert pyr_res.selected_candidate_id == "c0"
    assert len(captured_assets) == 1
    assert verify_redacted_regions_black(captured_assets[0], [sensitive]) is True

    target = GroundingTarget(
        target_id="save_btn",
        role="button",
        name="Save",
        visual_hint="click save",
        sensitive_regions=(sensitive,),
    )
    casc_res = resolve_gta1_disambiguation(
        target,
        candidates,
        image_bytes=raw_png,
        transport=inspecting_transport,
    )
    assert casc_res.outcome == OUTCOME_ACT
    assert len(captured_assets) == 2
    assert verify_redacted_regions_black(captured_assets[1], [sensitive]) is True

    # Confirm pixel region in sent PNG is strictly #000000
    w, h, rgb = load_png_rgb(captured_assets[1], force_stdlib=True)
    sx, sy, sw, sh = sensitive
    off = (sy * w + sx) * 3
    assert rgb[off : off + 3] == b"\x00\x00\x00"

    cascade = TieredGroundingCascade()
    inst_res = cascade.judge_candidates_gta1(
        target,
        candidates,
        image_bytes=raw_png,
        transport=inspecting_transport,
    )
    assert inst_res.outcome == OUTCOME_ACT
    assert inst_res.selected_candidate_id == "c0"


# ---------------------------------------------------------------------------
# Pass-1 Astra P1 & P2 Regression Tests
# ---------------------------------------------------------------------------


def test_gta1_default_transport_threads_provenance_endpoint_and_unwraps_jev_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """P1 #1 (capture_provenance), P1 #2 (JevDecision envelope unwrap), P2 #6 (base_url)."""
    from types import SimpleNamespace
    import fractalpus.jev_adapter as jev_adapter

    monkeypatch.setenv("JEV_API_KEY", "test-key-for-unit-check")
    recorded_calls: list[dict[str, Any]] = []

    def fake_ask_pack(state: Any, questions: Any, **kwargs: Any) -> Any:
        recorded_calls.append({"state": state, "questions": questions, "kwargs": kwargs})
        return SimpleNamespace(
            answer={
                "answers": {
                    "gta1_choice": "c0",
                    "gta1_score_c0": 0.92,
                    "gta1_score_c1": 0.21,
                }
            },
            call_id="jev_live_01",
            input_tokens=400,
            output_tokens=0,
            cost_usd_est=0.001,
            answered_model=HOSTED_JEV_MODEL_ID,
            status="ok",
        )

    monkeypatch.setattr(jev_adapter, "ask_pack", fake_ask_pack)

    custom_endpoint = "https://custom-jev.example/v1/ask"
    cfg = Gta1JudgeConfig(
        live=True,
        endpoint=custom_endpoint,
        capture_provenance="sandbox_browser_tab",
    )
    raw_png = _make_scene_png(160, 120)
    candidates = _make_candidates(2)

    res = judge_candidates_gta1(
        "click save",
        candidates,
        image_bytes=raw_png,
        config=cfg,
    )
    assert res.outcome == OUTCOME_ACT
    assert res.selected_candidate_id == "c0"
    assert res.candidate_scores == {"c0": 0.92, "c1": 0.21}
    assert len(recorded_calls) == 1
    assert recorded_calls[0]["kwargs"]["capture_provenance"] == "sandbox_browser_tab"
    assert recorded_calls[0]["kwargs"]["base_url"] == custom_endpoint

    # Also verify wrapper threading via JevVisualPyramid and TieredGroundingCascade.
    pyramid = JevVisualPyramid()
    pyr_res = pyramid.judge_candidates_gta1(
        "click save",
        candidates,
        image=raw_png,
        config=Gta1JudgeConfig(live=True, endpoint=custom_endpoint),
        capture_provenance="isolated_hdesk_hwnd",
        force_stdlib=True,
    )
    assert pyr_res.outcome == OUTCOME_ACT
    assert recorded_calls[1]["kwargs"]["capture_provenance"] == "isolated_hdesk_hwnd"

    target = GroundingTarget(target_id="save_btn", role="button", name="Save")
    cascade = TieredGroundingCascade()
    casc_res = cascade.judge_candidates_gta1(
        target,
        candidates,
        image_bytes=raw_png,
        config=Gta1JudgeConfig(live=True, endpoint=custom_endpoint),
        capture_provenance="repo_static_asset",
    )
    assert casc_res.outcome == OUTCOME_ACT
    assert recorded_calls[2]["kwargs"]["capture_provenance"] == "repo_static_asset"


def test_gta1_rejects_duplicate_candidate_ids_and_partial_scores() -> None:
    """P1 #3: duplicate candidate IDs and incomplete score sets must fail closed."""
    dup_candidates = [
        Gta1Candidate(candidate_id="dup", bbox_px=(10, 10, 40, 20), label="A", prior_score=0.9),
        Gta1Candidate(candidate_id="dup", bbox_px=(80, 10, 40, 20), label="B", prior_score=0.5),
    ]
    dup_res = judge_candidates_gta1(
        "click A",
        dup_candidates,
        transport=lambda *a, **kw: {"scores": {"dup": 0.95}},
    )
    assert dup_res.outcome == OUTCOME_HOLD
    assert dup_res.reason == "duplicate_candidate_ids"
    assert dup_res.abstained is True

    # Partial score response (only c0 returned out of c0, c1, c2) must fail closed.
    three_cands = _make_candidates(3)
    partial_res = judge_candidates_gta1(
        "click save",
        three_cands,
        transport=lambda *a, **kw: {"scores": {"c0": 0.95}, "call_id": "jev_partial"},
    )
    assert partial_res.outcome == OUTCOME_HOLD
    assert partial_res.reason == "incomplete_candidate_scores"
    assert partial_res.abstained is True


@pytest.mark.parametrize("bad_score", [95, 1.5, -0.1, float("nan"), float("inf")])
def test_gta1_rejects_out_of_range_or_non_finite_scores(bad_score: float) -> None:
    """P1 #4: out-of-range/non-finite scores must fail closed instead of clamping."""
    cands = _make_candidates(2)
    res = judge_candidates_gta1(
        "click save",
        cands,
        transport=lambda *a, **kw: {"scores": {"c0": bad_score, "c1": 0.2}, "call_id": "jev_bad_score"},
    )
    assert res.outcome == OUTCOME_HOLD
    assert res.abstained is True


def test_screenseeker_zoom_plan_respects_secondary_monitor_origin() -> None:
    """P2 #5: non-zero monitor (origin_x, origin_y) must be preserved in zoom crop."""
    sec_mon = MonitorDpiGeometry(
        monitor_id="secondary_right",
        origin_x=1920,
        origin_y=100,
        width_px=1920,
        height_px=1080,
        dpi_scale=1.0,
    )
    cand = Gta1Candidate(
        candidate_id="sec_btn",
        bbox_px=(2120, 300, 80, 40),
        label="Secondary Save",
    )
    plan = build_screenseeker_zoom_plan(
        cand,
        (sec_mon.width_px, sec_mon.height_px),
        level=1,
        monitor=sec_mon,
    )
    assert plan is not None
    cx, cy, cw, ch = plan.crop_bbox_px
    assert cx >= sec_mon.origin_x
    assert cy >= sec_mon.origin_y
    assert cx + cw <= sec_mon.origin_x + sec_mon.width_px
    assert cy + ch <= sec_mon.origin_y + sec_mon.height_px
    assert cx <= cand.bbox_px[0] and cx + cw >= cand.bbox_px[0] + cand.bbox_px[2]
    assert plan.roi_norm_milli is not None


def test_ghost_hands_guard_does_not_claim_logged_when_disk_append_fails(
    tmp_path: Path,
) -> None:
    """P2 #7: if _append_capability_gap_log fails on disk, fail-open without logged marker."""
    from hooks.guards import ghost_hands_browser_guard as gh_guard

    ops_dir = tmp_path / ".ops"
    (ops_dir / "capability_gaps.jsonl").mkdir(parents=True)
    payload = {
        "tool_name": "invoke_subagent",
        "tool_input": {
            "TypeName": "browser",
            "Prompt": (
                "[GHOST_HANDS_FALLBACK_REASON: Ghost Hands unavailable on isolated host; "
                "need built-in browser for login verification.]"
            ),
        },
        "cwd": str(tmp_path),
    }
    res = gh_guard.evaluate_pre_tool_use(
        payload,
        repo_root=REPO_ROOT,
        ops_dir=ops_dir,
    )
    assert res is None
