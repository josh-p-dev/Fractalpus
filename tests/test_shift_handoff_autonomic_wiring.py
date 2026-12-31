"""Behavioral unit tests for autonomic shift rotation wiring & RED send_message unlock (#3779)."""
from __future__ import annotations

import argparse
import json
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.bus import launch as bus_launch  # noqa: E402
from hooks import shift_staleness_guard as ssg  # noqa: E402


# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------

def _make_long_handoff_markdown(directive_line_1: str, directive_line_125: str) -> str:
    """Return a >120-line markdown handoff capsule with verbatim directives at lines 1 and 125."""
    lines = [f"# Shift Handoff — {directive_line_1}"]
    for i in range(2, 125):
        lines.append(f"- Receipt line {i:03d}: verified module_{i}.py sha=abc{i:04d} exit=0")
    lines.append(f"- Final Directive: {directive_line_125}")
    for i in range(126, 135):
        lines.append(f"- Postscript line {i:03d}: trailing context preserved")
    return "\n".join(lines) + "\n"


def _make_red_context_payload(
    tmp_path: Path,
    *,
    tool_name: str,
    tool_args: dict[str, Any],
    context_pct: float = 0.43,
) -> dict[str, Any]:
    """Create a PreToolUse payload at RED staleness via context=43% >= 40%."""
    ws = tmp_path / "ws"
    (ws / ".ops").mkdir(parents=True, exist_ok=True)
    (ws / ".ops" / "fractalpus.json").write_text(
        json.dumps(
            {
                "shift_budgets": {
                    "yellow_context_pct": 0.32,
                    "red_context_pct": 0.40,
                    "context_window_tokens": 1_000_000,
                    "yellow_steps": 900,
                    "red_steps": 1050,
                    "yellow_turns": 150,
                    "red_turns": 175,
                    "yellow_transcript_mb": 4.0,
                    "red_transcript_mb": 8.0,
                    "pcp_rotation_compactions": 4,
                    "red_compactions": 4,
                }
            }
        ),
        encoding="utf-8",
    )
    art = tmp_path / "art"
    art.mkdir(parents=True, exist_ok=True)
    tr = tmp_path / "transcript.jsonl"
    input_tokens = int(context_pct * 1_000_000)
    tr.write_text(
        json.dumps(
            {
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "content": "red staleness probe",
                "input_tokens": input_tokens,
                "cache_read_tokens": 0,
                "output_tokens": 100,
            }
        )
        + "\n",
        encoding="utf-8",
    )
    return {
        "hook_event_name": "PreToolUse",
        "conversationId": "cid-red-3779",
        "cwd": str(ws),
        "artifactDirectoryPath": str(art),
        "transcriptPath": str(tr),
        "toolCall": {"name": tool_name, "args": tool_args},
    }


class _FakePcpEngine:
    def resolve_shifts_dir(self, *, ws_root: Any = None, explicit_shifts_dir: Any = None) -> Path:
        if explicit_shifts_dir:
            return Path(str(explicit_shifts_dir))
        if ws_root is not None:
            return Path(str(ws_root)) / ".ops" / "shifts"
        return Path(".ops/shifts")


class _CaptureStop(Exception):
    """Raised by fake ob once the prompt has been composed & dispatched."""


def _make_fake_ob(out_dir: Path, captured: dict[str, Any]) -> Any:
    """Minimal fake org_bus module that captures the dispatched prompt."""
    ob = types.SimpleNamespace()
    ob.pcp_engine = _FakePcpEngine()
    ob.COMPOSABLE_ROLES = ("builder", "chief_of_staff", "researcher", "verifier")
    ob.BusUserError = RuntimeError
    ob.resolve_project_id = lambda pid, cwd=None: pid or "proj-test"
    ob._validate_explicit_parent_cid = lambda *a, **kw: (True, "")
    ob._validate_and_resolve_output_dir = lambda *a, **kw: (out_dir, str(out_dir / "DONE.json"))
    ob._infer_level_and_role = lambda *, slot="", tags=None, title="": ("L0", "coordinator")
    ob.normalize_owned_glob = lambda g: g

    def _capture_call(*args: Any, **kwargs: Any) -> Any:
        captured["args"] = args
        captured["kwargs"] = kwargs
        # Search for any string containing our handoff text
        for a in args:
            if isinstance(a, str) and ("Incoming Lossless Shift Handoff" in a or "/goal " in a):
                captured["prompt"] = a
        for k, v in kwargs.items():
            if isinstance(v, str) and ("Incoming Lossless Shift Handoff" in v or "/goal " in v):
                captured["prompt"] = v
        raise _CaptureStop("captured")

    # Attach commonly called hooks so _cmd_launch_one_impl reaches prompt dispatch cleanly
    ob.validate_and_resolve_model = lambda model, **kw: model or "gemini-4-neon-xhigh"
    ob.resolve_model_for_level = lambda level, **kw: "gemini-4-neon-xhigh"
    ob.build_pcp_card = lambda **kw: {}
    ob.load_registry = lambda *a, **kw: {"conversations": []}
    ob.check_glob_overlaps = lambda *a, **kw: []
    ob.launch_conversation = _capture_call
    ob.create_conversation = _capture_call
    ob.rpc_create_conversation = _capture_call
    return ob


# ---------------------------------------------------------------------------
# 1. Zero 60-line truncation cliffs in SKILL.md and pcp/levels/{l0..l3}.md
# ---------------------------------------------------------------------------

@pytest.mark.parametrize(
    "rel_path",
    [
        "skills/shift-handoff/SKILL.md",
        "pcp/levels/l0.md",
        "pcp/levels/l1.md",
        "pcp/levels/l2.md",
        "pcp/levels/l3.md",
    ],
)
def test_docs_reference_lossless_handoff_and_forbid_60_line_cliff(rel_path: str) -> None:
    path = REPO_ROOT / rel_path
    assert path.is_file(), f"Missing contract doc: {path}"
    text = path.read_text(encoding="utf-8")
    assert "--handoff-from-cid" in text, f"{rel_path} must reference --handoff-from-cid"
    assert "full_session_handoff_organ" in text, f"{rel_path} must reference full_session_handoff_organ"
    lowered = text.lower()
    # Must not mandate truncating handoffs to 60 lines
    for forbidden in ("truncate to 60 lines", "max 60 lines", "cap at 60 lines", "only 60 lines", "first 60 lines"):
        assert forbidden not in lowered, f"{rel_path} contains forbidden 60-line truncation mandate: {forbidden!r}"


# ---------------------------------------------------------------------------
# 2. synthesize_and_attach_handoff_from_cid
# ---------------------------------------------------------------------------

def test_synthesize_handoff_primary_organ_preserves_full_125_lines(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d1 = "FOUNDER_DIRECTIVE_LINE_1_KEEP_AUTONOMIC_ZERO_CLIP"
    d125 = "FOUNDER_DIRECTIVE_LINE_125_VERBATIM_MUST_SURVIVE"
    full_md = _make_long_handoff_markdown(d1, d125)
    assert len(full_md.splitlines()) > 120

    fake_organ = types.ModuleType("fractalpus.consolidation.full_session_handoff_organ")
    calls: list[dict[str, Any]] = []

    def _synth(*, outgoing_cid: str, out_dir: Path | None = None, repo_root: Path | None = None) -> dict[str, Any]:
        calls.append({"outgoing_cid": outgoing_cid, "out_dir": out_dir, "repo_root": repo_root})
        return {
            "markdown": full_md,
            "handoff_json": {"outgoing_cid": outgoing_cid, "line_count": len(full_md.splitlines())},
        }

    fake_organ.synthesize_lossless_shift_handoff = _synth  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.consolidation.full_session_handoff_organ", fake_organ)

    out_dir = tmp_path / "shift_out"
    res = bus_launch.synthesize_and_attach_handoff_from_cid(
        "cid-out-001", out_dir=out_dir, repo_root=tmp_path
    )

    assert res["ok"] is True
    assert res["source"] == "full_session_handoff_organ"
    assert len(calls) == 1 and calls[0]["outgoing_cid"] == "cid-out-001"
    md_path = out_dir / "SHIFT_HANDOFF.md"
    json_path = out_dir / "SHIFT_HANDOFF.json"
    assert md_path.is_file()
    assert json_path.is_file()
    saved_md = md_path.read_text(encoding="utf-8")
    assert d1 in saved_md
    assert d125 in saved_md
    assert d1 in res["markdown"]
    assert d125 in res["markdown"]


def test_synthesize_handoff_typeerror_fallback_single_kwarg(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d1 = "DIRECTIVE_SINGLE_KWARG_START"
    d125 = "DIRECTIVE_SINGLE_KWARG_END"
    full_md = _make_long_handoff_markdown(d1, d125)

    fake_organ = types.ModuleType("fractalpus.consolidation.full_session_handoff_organ")

    def _synth_only_cid(*, outgoing_cid: str) -> str:
        return full_md

    fake_organ.synthesize_lossless_shift_handoff = _synth_only_cid  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.consolidation.full_session_handoff_organ", fake_organ)

    out_dir = tmp_path / "shift_single_kw"
    res = bus_launch.synthesize_and_attach_handoff_from_cid("cid-single-002", out_dir=out_dir)

    assert res["ok"] is True
    assert res["source"] == "full_session_handoff_organ"
    saved_md = (out_dir / "SHIFT_HANDOFF.md").read_text(encoding="utf-8")
    assert d1 in saved_md
    assert d125 in saved_md
    assert (out_dir / "SHIFT_HANDOFF.json").is_file()


def test_synthesize_handoff_import_error_fallback_to_compressor(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    cid = "cid-fallback-003"
    brain_root = tmp_path / "brain"
    log_dir = brain_root / cid / ".system_generated" / "logs"
    log_dir.mkdir(parents=True, exist_ok=True)

    d_start = "FOUNDER_START_DIRECTIVE_TRANSCRIPT_VERBATIM"
    d_end = "FOUNDER_END_DIRECTIVE_TRANSCRIPT_VERBATIM"
    records = [json.dumps({"source": "USER", "type": "USER_INPUT", "content": d_start})]
    for i in range(1, 124):
        records.append(json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": f"step {i}"}))
    records.append(json.dumps({"source": "USER", "type": "USER_INPUT", "content": d_end}))
    (log_dir / "transcript.jsonl").write_text("\n".join(records) + "\n", encoding="utf-8")

    monkeypatch.setenv("FRACTALPUS_BRAIN_DIR", str(brain_root))
    # Setting sys.modules[name] = None triggers ImportError on import
    monkeypatch.setitem(sys.modules, "fractalpus.consolidation.full_session_handoff_organ", None)

    fake_comp = types.ModuleType("fractalpus.consolidation.lossless_handoff_compressor")

    def _compress(raw_text: str, *, strict: bool = False, max_bytes: int = 65536) -> dict[str, Any]:
        return {"markdown": raw_text, "strict": strict, "max_bytes": max_bytes}

    fake_comp.compress_handoff = _compress  # type: ignore[attr-defined]
    monkeypatch.setitem(sys.modules, "fractalpus.consolidation.lossless_handoff_compressor", fake_comp)

    out_dir = tmp_path / "shift_fallback"
    res = bus_launch.synthesize_and_attach_handoff_from_cid(cid, out_dir=out_dir)

    assert res["ok"] is True
    assert res["source"] == "lossless_handoff_compressor"
    md_path = out_dir / "SHIFT_HANDOFF.md"
    json_path = out_dir / "SHIFT_HANDOFF.json"
    assert md_path.is_file()
    assert json_path.is_file()
    saved_md = md_path.read_text(encoding="utf-8")
    assert d_start in saved_md
    assert d_end in saved_md


def test_synthesize_handoff_real_full_session_organ_end_to_end(tmp_path: Path) -> None:
    """Real integration seam: launch.py calls the real full_session_handoff_organ cleanly."""
    cid = "cid-real-organ-seam-004"
    tr_dir = tmp_path / "transcript_logs"
    tr_dir.mkdir(parents=True, exist_ok=True)
    d1 = "REAL_ORGAN_FOUNDER_DIRECTIVE_ONE"
    d2 = "REAL_ORGAN_FOUNDER_DIRECTIVE_TWO"
    records = [
        json.dumps(
            {
                "step_index": 0,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-28T12:00:00Z",
                "content": f"<USER_REQUEST>{d1}</USER_REQUEST>",
            }
        ),
        json.dumps(
            {
                "step_index": 1,
                "source": "MODEL",
                "type": "PLANNER_RESPONSE",
                "created_at": "2026-12-28T12:01:00Z",
                "content": "Verified integration seam.",
            }
        ),
        json.dumps(
            {
                "step_index": 2,
                "source": "USER_EXPLICIT",
                "type": "USER_INPUT",
                "created_at": "2026-12-28T12:02:00Z",
                "content": f"<USER_REQUEST>{d2}</USER_REQUEST>",
            }
        ),
    ]
    (tr_dir / "transcript.jsonl").write_text("\n".join(records) + "\n", encoding="utf-8")

    out_dir = tmp_path / "real_organ_out"
    res = bus_launch.synthesize_and_attach_handoff_from_cid(
        cid,
        out_dir=out_dir,
        repo_root=tmp_path,
        transcript_dir=tr_dir,
        live_s2=False,
        live_s1=False,
    )

    assert res["ok"] is True
    assert res["source"] == "full_session_handoff_organ"
    assert Path(res["handoff_md_path"]).parent == out_dir
    assert Path(res["handoff_json_path"]).parent == out_dir
    assert d1 in res["markdown"]
    assert d2 in res["markdown"]
    saved_md = (out_dir / "SHIFT_HANDOFF.md").read_text(encoding="utf-8")
    assert d1 in saved_md
    assert d2 in saved_md
    saved_payload = json.loads((out_dir / "SHIFT_HANDOFF.json").read_text(encoding="utf-8"))
    assert saved_payload["outgoing_cid"] == cid
    assert saved_payload["receipt"]["verbatim_user_turns_total"] == 2
    assert saved_payload["receipt"]["verbatim_user_turns_preserved"] == 2


# ---------------------------------------------------------------------------
# 3. CLI parsing & _cmd_launch_one_impl handoff ingestion
# ---------------------------------------------------------------------------

def test_launch_one_cli_parses_handoff_from_cid_without_brief_file() -> None:
    parser = argparse.ArgumentParser()
    sub = parser.add_subparsers(dest="cmd")
    fake_ob = types.SimpleNamespace(COMPOSABLE_ROLES=("builder", "chief_of_staff"))
    bus_launch.register_launch_commands(sub, org_bus_mod=fake_ob)

    args = parser.parse_args(
        [
            "launch-one",
            "--slot",
            "s12",
            "--title",
            "Shift 12",
            "--level",
            "L0",
            "--handoff-from-cid",
            "cid-prev-999",
        ]
    )
    assert args.handoff_from_cid == "cid-prev-999"
    assert args.brief_file == ""


def test_cmd_launch_one_impl_injects_full_synthesized_handoff_and_preserves_goal(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d1 = "GOAL_SYNTH_DIRECTIVE_LINE_1"
    d125 = "GOAL_SYNTH_DIRECTIVE_LINE_125"
    full_md = _make_long_handoff_markdown(d1, d125)

    out_dir = tmp_path / "out_synth"
    brief_file = tmp_path / "brief.md"
    brief_file.write_text("/goal Finish Shift 12 cleanly.\n\nKeep all invariants.", encoding="utf-8")

    monkeypatch.setattr(
        bus_launch,
        "synthesize_and_attach_handoff_from_cid",
        lambda cid, **kw: {
            "ok": True,
            "source": "full_session_handoff_organ",
            "markdown": full_md,
            "handoff_md_path": str(out_dir / "SHIFT_HANDOFF.md"),
            "handoff_json_path": str(out_dir / "SHIFT_HANDOFF.json"),
            "reason": "synthesized",
        },
    )
    monkeypatch.setattr(bus_launch, "_enforce_prelaunch_disk_guard", lambda *a, **kw: (True, {}))
    monkeypatch.setattr(bus_launch, "_resolve_lane_worktree_pool", lambda *a, **kw: {})

    captured_brief: dict[str, str] = {}

    def _spy_preserve(prev: str, new: str) -> str:
        captured_brief["prev"] = prev
        captured_brief["new"] = new
        return bus_launch.preserve_leading_slash_command_across(prev, new)

    monkeypatch.setattr(bus_launch, "preserve_leading_slash_command_across", _spy_preserve)

    args = argparse.Namespace(
        slot="s12",
        title="Shift 12",
        model="",
        tags="l0",
        brief_file=str(brief_file),
        handoff_from_cid="cid-prev-123",
        output_dir=str(out_dir),
        registry_json="",
        project_id="proj-1",
        level="L0",
        role="coordinator",
        parent_cid="",
        allow_unverified_parent=True,
        child_manifest="",
        handoff_file="",
        epic="",
        issue="",
        standalone_issue="",
        parent_issue="",
        pcp_pin=[],
        custom_layer=[],
        repo_root=str(tmp_path),
        shifts_dir=str(tmp_path / "shifts"),
        no_central_index=True,
        owned_glob=[],
        allow_glob_overlap=True,
        auto_role_layer=False,
        sniper=False,
        sniper_file=[],
        allow_l0_model=True,
        goal=None,
        retire_old_cid="",
        no_gh_issue=True,
        allow_peer_takeover=False,
        no_jev=True,
        no_auto_overlay=True,
        disk_warn_gb=None,
        disk_block_gb=None,
        ignore_disk_guard=True,
        no_worktree_pool=True,
    )
    ob = _make_fake_ob(out_dir, {})
    with pytest.raises((Exception, SystemExit)):
        bus_launch._cmd_launch_one_impl(args, ob=ob)

    combined = captured_brief.get("new", "")
    assert combined, "Expected _cmd_launch_one_impl to build combined brief with handoff"
    assert combined.startswith(("[goal](slashCommand;goal) ", "/goal ")), f"Leading /goal was lost: {combined[:40]!r}"
    assert d1 in combined
    assert d125 in combined
    assert len(combined.splitlines()) > 120


def test_cmd_launch_one_impl_injects_full_explicit_handoff_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    d1 = "EXPLICIT_HF_DIRECTIVE_LINE_1"
    d125 = "EXPLICIT_HF_DIRECTIVE_LINE_125"
    full_md = _make_long_handoff_markdown(d1, d125)

    out_dir = tmp_path / "out_hf"
    hf_path = tmp_path / "SHIFT_HANDOFF.md"
    hf_path.write_text(full_md, encoding="utf-8")
    brief_file = tmp_path / "brief.md"
    brief_file.write_text("/goal Continue Shift 13.\n", encoding="utf-8")

    monkeypatch.setattr(bus_launch, "_enforce_prelaunch_disk_guard", lambda *a, **kw: (True, {}))
    monkeypatch.setattr(bus_launch, "_resolve_lane_worktree_pool", lambda *a, **kw: {})

    captured_brief: dict[str, str] = {}

    def _spy_preserve(prev: str, new: str) -> str:
        captured_brief["new"] = new
        return bus_launch.preserve_leading_slash_command_across(prev, new)

    monkeypatch.setattr(bus_launch, "preserve_leading_slash_command_across", _spy_preserve)

    args = argparse.Namespace(
        slot="s13",
        title="Shift 13",
        model="",
        tags="l0",
        brief_file=str(brief_file),
        handoff_from_cid="",
        output_dir=str(out_dir),
        registry_json="",
        project_id="proj-1",
        level="L0",
        role="coordinator",
        parent_cid="",
        allow_unverified_parent=True,
        child_manifest="",
        handoff_file=str(hf_path),
        epic="",
        issue="",
        standalone_issue="",
        parent_issue="",
        pcp_pin=[],
        custom_layer=[],
        repo_root=str(tmp_path),
        shifts_dir=str(tmp_path / "shifts"),
        no_central_index=True,
        owned_glob=[],
        allow_glob_overlap=True,
        auto_role_layer=False,
        sniper=False,
        sniper_file=[],
        allow_l0_model=True,
        goal=None,
        retire_old_cid="",
        no_gh_issue=True,
        allow_peer_takeover=False,
        no_jev=True,
        no_auto_overlay=True,
        disk_warn_gb=None,
        disk_block_gb=None,
        ignore_disk_guard=True,
        no_worktree_pool=True,
    )
    ob = _make_fake_ob(out_dir, {})
    with pytest.raises((Exception, SystemExit)):
        bus_launch._cmd_launch_one_impl(args, ob=ob)

    combined = captured_brief.get("new", "")
    assert combined.startswith(("[goal](slashCommand;goal) ", "/goal "))
    assert d1 in combined
    assert d125 in combined
    assert len(combined.splitlines()) > 120


# ---------------------------------------------------------------------------
# 4. shift_staleness_guard.py at RED staleness (context=43% >= 40%)
# ---------------------------------------------------------------------------

def test_red_allows_send_message_without_magic_marker(tmp_path: Path) -> None:
    payload = _make_red_context_payload(
        tmp_path,
        tool_name="send_message",
        tool_args={
            "Recipient": "cid-parent-1",
            "Message": "Relaying verbatim Founder directive: keep all PRs clean and atomic.",
        },
    )
    assert ssg.handle_pre_tool_use(payload) == {}


@pytest.mark.parametrize(
    "cmd",
    [
        "fractalpus bus handoff --out .ops/shifts/s11",
        "fractalpus handoff-compress --cid cid-prev-123",
        "fractalpus smartscripts run shift-rotate",
        "python -m fractalpus.consolidation.full_session_handoff_organ --cid cid-prev-123",
        "python -m fractalpus.consolidation.lossless_handoff_compressor --in transcript.jsonl",
        "fractalpus bus launch-one --level L0 --handoff-from-cid cid-prev-123",
        "fractalpus bus launch-one --level L0 --handoff-from-cid=cid-prev-123",
    ],
)
def test_red_allows_handoff_synthesis_and_rotation_commands(tmp_path: Path, cmd: str) -> None:
    payload = _make_red_context_payload(
        tmp_path,
        tool_name="run_command",
        tool_args={"CommandLine": cmd},
    )
    assert ssg.handle_pre_tool_use(payload) == {}, f"Expected ALLOWED at RED for: {cmd}"


@pytest.mark.parametrize(
    "tool_name,tool_args",
    [
        ("edit_file", {"Path": "fractalpus/app.py"}),
        ("write_file", {"Path": "fractalpus/app.py"}),
        (
            "run_command",
            {"CommandLine": "fractalpus bus launch-one --level L2 --brief-file .ops/briefs/feature.md"},
        ),
    ],
)
def test_red_still_blocks_non_handoff_edits_and_feature_launches(
    tmp_path: Path, tool_name: str, tool_args: dict[str, Any]
) -> None:
    payload = _make_red_context_payload(
        tmp_path,
        tool_name=tool_name,
        tool_args=tool_args,
    )
    resp = ssg.handle_pre_tool_use(payload)
    assert resp.get("decision") == "deny", f"Expected DENY at RED for {tool_name} {tool_args}: {resp}"
