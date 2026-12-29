"""Behavioral tests for autonomic Ghost Hands seams, MCP tools, live proof, and docs."""

from __future__ import annotations

import argparse
import importlib.util
import json
import re
import sys
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]

# Build banned-naming pattern dynamically so this test file stays clean.
_LEGACY_TOKEN = "c" + "u" + "l"
_BANNED_NAME_RE = re.compile(
    r"\b(?:" + _LEGACY_TOKEN + r"|" + _LEGACY_TOKEN + r"d|" + _LEGACY_TOKEN + r"-capture)\b",
    re.IGNORECASE,
)

EXPECTED_MCP_TOOLS = (
    "ghost_hands_status",
    "ghost_hands_run_goal",
    "ghost_hands_observe",
    "ghost_hands_act",
    "ghost_hands_watch",
    "ghost_hands_handoff",
)

EXPECTED_RECEIPT_KEYS = (
    "verification_status",
    "focus_stolen",
    "cursor_stolen",
    "native_proof",
    "browser_proof",
)


def _load_module_from_file(module_name: str, path: Path) -> Any:
    spec = importlib.util.spec_from_file_location(module_name, str(path))
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to build module spec for {path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _load_hydration_cell() -> Any:
    path = REPO_ROOT / "hooks" / "session_start_cells" / "pcp_hydration_cell.py"
    if not path.is_file():
        pytest.skip("sibling lane file not yet landed: pcp_hydration_cell.py")
    return _load_module_from_file("_test_gh_pcp_hydration_cell", path)


def _load_pre_invocation_dispatcher() -> Any:
    path = REPO_ROOT / "hooks" / "pre_invocation_dispatcher.py"
    if not path.is_file():
        pytest.skip("sibling lane file not yet landed: pre_invocation_dispatcher.py")
    return _load_module_from_file("_test_gh_pre_invocation_dispatcher", path)


def _find_hands_prove_cmd() -> Path | None:
    candidates = (
        REPO_ROOT / "fractalpus" / "cli_cells" / "hands_prove_cmd.py",
        REPO_ROOT / "fractalpus" / "cli" / "hands_prove_cmd.py",
        REPO_ROOT / "fractalpus" / "hands_prove_cmd.py",
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    matches = sorted((REPO_ROOT / "fractalpus").rglob("hands_prove_cmd.py"))
    return matches[0] if matches else None


def _write_probe(ops_dir: Path, payload: dict[str, Any]) -> Path:
    ops_dir.mkdir(parents=True, exist_ok=True)
    probe_path = ops_dir / "ghost_hands_probe.json"
    probe_path.write_text(json.dumps(payload), encoding="utf-8")
    return probe_path


def _fresh_probe_payload(**overrides: Any) -> dict[str, Any]:
    base: dict[str, Any] = {
        "schema_version": "ghost_hands_probe.v1",
        "ready": True,
        "probed_epoch": time.time(),
        "desktop": {
            "platform": "win32",
            "native_backend_available": True,
            "tiers": ["isolated_hdesk", "watchable_os_desktop"],
        },
        "browser": {
            "browser_available": True,
            "cdp_live": True,
        },
        "authority": {
            "kill_switch_engaged": False,
        },
    }
    base.update(overrides)
    return base


# ---------------------------------------------------------------------------
# Group 1: Seam 1 — pcp_hydration_cell.py
# ---------------------------------------------------------------------------


class TestSeam1HydrationCell:
    def test_emits_live_badge_from_fresh_probe_under_15ms(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cell = _load_hydration_cell()
        _write_probe(tmp_path / ".ops", _fresh_probe_payload())
        monkeypatch.delitem(sys.modules, "fractalpus.ghost_hands.autonomic_bootstrap", raising=False)

        # Measure cache-only fast path (take best of 3 to avoid cold filesystem jitter).
        timings_ms: list[float] = []
        badge = ""
        for _ in range(3):
            t0 = time.perf_counter()
            badge = cell.build_ghost_hands_readiness_hint(tmp_path, cache_only=True)
            timings_ms.append((time.perf_counter() - t0) * 1000.0)

        assert badge.startswith("[GHOST HANDS LIVE:")
        assert "Desktop(HDESK+UIA)" in badge
        assert "Watchable PiP" in badge
        assert "Browser(CDP)" in badge
        assert min(timings_ms) < 15.0, f"expected <15ms cache-only read, got {timings_ms}"

    def test_missing_probe_returns_empty_no_fake_ready(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cell = _load_hydration_cell()
        (tmp_path / ".ops").mkdir(parents=True, exist_ok=True)
        monkeypatch.delitem(sys.modules, "fractalpus.ghost_hands.autonomic_bootstrap", raising=False)

        badge = cell.build_ghost_hands_readiness_hint(tmp_path, cache_only=True)
        assert badge == ""
        assert "LIVE" not in badge

    def test_stale_probe_epoch_returns_empty(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cell = _load_hydration_cell()
        _write_probe(
            tmp_path / ".ops",
            _fresh_probe_payload(probed_epoch=time.time() - 600.0),
        )
        monkeypatch.delitem(sys.modules, "fractalpus.ghost_hands.autonomic_bootstrap", raising=False)

        assert cell.build_ghost_hands_readiness_hint(tmp_path, cache_only=True) == ""

    def test_stale_and_malformed_probe_utc_return_empty(self) -> None:
        cell = _load_hydration_cell()
        stale_utc = (datetime.now(timezone.utc) - timedelta(minutes=10)).isoformat()
        stale_payload = _fresh_probe_payload(probed_epoch=None, probed_utc=stale_utc)
        assert cell._format_ghost_hands_probe_badge(stale_payload) == ""

        bad_payload = _fresh_probe_payload(probed_epoch=None, probed_utc="not-a-timestamp")
        assert cell._format_ghost_hands_probe_badge(bad_payload) == ""

    def test_unavailable_probe_never_emits_fake_ready(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cell = _load_hydration_cell()
        monkeypatch.delitem(sys.modules, "fractalpus.ghost_hands.autonomic_bootstrap", raising=False)

        _write_probe(tmp_path / ".ops", _fresh_probe_payload(ready=False))
        assert cell.build_ghost_hands_readiness_hint(tmp_path, cache_only=True) == ""

        _write_probe(
            tmp_path / ".ops",
            _fresh_probe_payload(
                desktop={"platform": "win32", "native_backend_available": False, "tiers": []},
                browser={"browser_available": False, "cdp_live": False},
            ),
        )
        assert cell.build_ghost_hands_readiness_hint(tmp_path, cache_only=True) == ""

    def test_kill_switch_emits_paused_never_live(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        cell = _load_hydration_cell()
        ops_dir = tmp_path / ".ops"
        _write_probe(
            ops_dir,
            _fresh_probe_payload(authority={"kill_switch_engaged": True}),
        )
        monkeypatch.delitem(sys.modules, "fractalpus.ghost_hands.autonomic_bootstrap", raising=False)

        badge = cell.build_ghost_hands_readiness_hint(tmp_path, cache_only=True)
        assert "PAUSED" in badge
        assert "LIVE" not in badge

        (ops_dir / "ghost_hands_kill_switch").write_text("1", encoding="utf-8")
        badge_file = cell.build_ghost_hands_readiness_hint(tmp_path, cache_only=True)
        assert "PAUSED" in badge_file
        assert "LIVE" not in badge_file


# ---------------------------------------------------------------------------
# Group 2: Seam 2 — do_router.py & pre_invocation_dispatcher.py
# ---------------------------------------------------------------------------


class TestSeam2IntentRouting:
    @pytest.mark.parametrize(
        ("prompt", "expected_surface"),
        [
            ("Open Audacity and normalize my vocal track", "desktop"),
            ("check my localhost app on mobile", "browser"),
            ("render 4 angles in Blender", "desktop"),
            ("test the checkout flow", "browser"),
        ],
    )
    def test_natural_gui_prompts_auto_route_without_slash_command(
        self, prompt: str, expected_surface: str
    ) -> None:
        from fractalpus.do_router import (
            build_ghost_hands_reflex_hint,
            classify_ghost_hands_intent,
        )

        result = classify_ghost_hands_intent(prompt, use_s1=False)
        assert result["matched"] is True
        assert result["surface"] == expected_surface
        assert result["route"] == "GHOST_HANDS_AUTO"
        assert result["preview_recommended"] is True
        assert "/ghost-hands" not in prompt.lower()

        hint = build_ghost_hands_reflex_hint(prompt, use_s1=False)
        assert "[GHOST HANDS AUTO-ROUTE" in hint
        assert f"surface={expected_surface}" in hint

    @pytest.mark.parametrize(
        "prompt",
        [
            "refactor the SQL parser",
            "fix unit test in utils.py",
        ],
    )
    def test_non_gui_prompts_do_not_false_trigger(self, prompt: str) -> None:
        from fractalpus.do_router import (
            build_ghost_hands_reflex_hint,
            classify_ghost_hands_intent,
        )

        result = classify_ghost_hands_intent(prompt, use_s1=False)
        assert result["matched"] is False
        assert result["surface"] == "none"
        assert result["route"] == "PASS_THROUGH"
        assert result["preview_recommended"] is False
        assert build_ghost_hands_reflex_hint(prompt, use_s1=False) == ""

    def test_pre_invocation_dispatcher_injects_hint_only_for_gui_prompts(self) -> None:
        disp = _load_pre_invocation_dispatcher()

        gui_payload = {"prompt": "Open Audacity and normalize my vocal track"}
        gui_hint = disp.detect_ghost_hands_pre_invocation_hint(gui_payload)
        assert "[GHOST HANDS AUTO-ROUTE" in gui_hint

        gui_msg_payload = {
            "messages": [{"role": "user", "content": "check my localhost app on mobile"}]
        }
        assert "surface=browser" in disp.detect_ghost_hands_pre_invocation_hint(gui_msg_payload)

        non_gui_payload = {"prompt": "refactor the SQL parser"}
        assert disp.detect_ghost_hands_pre_invocation_hint(non_gui_payload) == ""

        resp_gui = disp.dispatch_pre_invocation(gui_payload, allow_native=False)
        serialized_gui = json.dumps(resp_gui)
        assert "[GHOST HANDS AUTO-ROUTE" in serialized_gui

        resp_non_gui = disp.dispatch_pre_invocation(non_gui_payload, allow_native=False)
        serialized_non_gui = json.dumps(resp_non_gui)
        assert "[GHOST HANDS AUTO-ROUTE" not in serialized_non_gui


# ---------------------------------------------------------------------------
# Group 3: Seam 3 — fractalpus/bus/launch.py
# ---------------------------------------------------------------------------


class TestSeam3BusLaunchLeaseIsolation:
    def test_allocate_ghost_hands_lane_lease_unique_and_deterministic(self) -> None:
        from fractalpus.bus.launch import allocate_ghost_hands_lane_lease

        lease_a1 = allocate_ghost_hands_lane_lease("lane-alpha", surface="desktop", lane_id="l1")
        lease_a2 = allocate_ghost_hands_lane_lease("lane-alpha", surface="desktop", lane_id="l1")
        lease_b = allocate_ghost_hands_lane_lease("lane-beta", surface="browser", lane_id="l2")

        assert lease_a1 == lease_a2
        for key in ("ghost_hands_lease_id", "hdesk_name", "tab_group_id"):
            assert lease_a1[key]
            assert lease_b[key]
            assert lease_a1[key] != lease_b[key]

    def test_enrich_lane_attaches_readiness_and_lease_for_gui_tasks_only(self) -> None:
        from fractalpus.bus.launch import enrich_lane_with_ghost_hands_context

        section_gui, meta_gui = enrich_lane_with_ghost_hands_context(
            prompt_text="render 4 angles in Blender and check localhost preview",
            title="Render + QA",
            slot="qa-lane-1",
            lane_id="lane-1",
        )
        assert "Ghost Hands Auto-Route" in section_gui
        assert meta_gui.get("ghost_hands_auto_routed") is True
        assert meta_gui.get("ghost_hands_lease_id")
        assert meta_gui.get("hdesk_name")
        assert meta_gui.get("tab_group_id")
        assert meta_gui["ghost_hands_lease_id"] in section_gui
        assert meta_gui["hdesk_name"] in section_gui
        assert meta_gui["tab_group_id"] in section_gui

        section_code, meta_code = enrich_lane_with_ghost_hands_context(
            prompt_text="refactor the SQL parser and fix unit test in utils.py",
            title="Parser Cleanup",
            slot="code-lane-1",
            lane_id="lane-2",
        )
        assert section_code == ""
        assert meta_code == {}


# ---------------------------------------------------------------------------
# Group 4: Seam 4 — fractalpus/mcp_server/ghost_hands_tools.py
# ---------------------------------------------------------------------------


class TestSeam4GhostHandsMcpTools:
    def test_all_six_tools_discovered_and_return_honest_json_payloads(
        self, tmp_path: Path
    ) -> None:
        tools_path = REPO_ROOT / "fractalpus" / "mcp_server" / "ghost_hands_tools.py"
        if not tools_path.is_file():
            pytest.skip("sibling lane file not yet landed: ghost_hands_tools.py")

        from fractalpus.mcp_server.discovery import discover_tool_modules
        from fractalpus.mcp_server.tools import call_tool, list_tools

        discover_tool_modules()
        registered = {spec["name"] for spec in list_tools()}
        missing = [name for name in EXPECTED_MCP_TOOLS if name not in registered]
        assert not missing, f"missing expected MCP tools: {missing}"

        sample_args: dict[str, dict[str, Any]] = {
            "ghost_hands_status": {},
            "ghost_hands_run_goal": {"goal": "check local app layout", "dry_run": True},
            "ghost_hands_observe": {},
            "ghost_hands_act": {"action": "focus", "dry_run": True},
            "ghost_hands_watch": {},
            "ghost_hands_handoff": {"action": "list"},
        }
        for tool_name in EXPECTED_MCP_TOOLS:
            payload = call_tool(tool_name, sample_args[tool_name], repo_root=tmp_path)
            assert isinstance(payload, dict), f"{tool_name} must return a dict"
            encoded = json.dumps(payload)
            assert encoded.startswith("{")
            assert not _BANNED_NAME_RE.search(encoded), (
                f"banned naming found in {tool_name} output: {encoded!r}"
            )


# ---------------------------------------------------------------------------
# Group 5: Seam 5 — skills/fractalpus/SKILL.md
# ---------------------------------------------------------------------------


class TestSeam5SkillGuidance:
    def test_skill_contains_autonomic_ghost_hands_and_watchable_preview(self) -> None:
        skill_path = REPO_ROOT / "skills" / "fractalpus" / "SKILL.md"
        if not skill_path.is_file():
            pytest.skip("sibling lane file not yet landed: skills/fractalpus/SKILL.md")

        text = skill_path.read_text(encoding="utf-8")
        assert "Ghost Hands" in text
        assert "Watchable Preview" in text
        assert "no manual slash command required" in text.lower()
        assert "/ghost-hands" not in text.lower()

        gh_lines = [line for line in text.splitlines() if "ghost hands" in line.lower() or "watchable" in line.lower() or "tier-a" in line.lower() or "tier-b" in line.lower()]
        assert gh_lines, "expected Ghost Hands guidance lines in SKILL.md"
        for line in gh_lines:
            assert not _BANNED_NAME_RE.search(line), f"banned naming found in SKILL.md: {line!r}"


# ---------------------------------------------------------------------------
# Group 6: prove_live — fractalpus/ghost_hands/prove_live.py & hands_prove_cmd.py
# ---------------------------------------------------------------------------


class TestProveLiveAndCli:
    def test_cli_parser_accepts_hands_prove_live_json(self) -> None:
        cmd_path = _find_hands_prove_cmd()
        if cmd_path is None:
            pytest.skip("sibling lane file not yet landed: hands_prove_cmd.py")

        mod = _load_module_from_file("_test_gh_hands_prove_cmd", cmd_path)
        register_fn = getattr(mod, "register_prove_live_subparser", None)
        assert callable(register_fn), (
            "hands_prove_cmd.py should expose register_prove_live_subparser"
        )

        parser = argparse.ArgumentParser(prog="fractalpus")
        subparsers = parser.add_subparsers(dest="cmd")
        hands_parser = subparsers.add_parser("hands")
        hands_sub = hands_parser.add_subparsers(dest="hands_cmd")
        register_fn(hands_sub)

        args = parser.parse_args(["hands", "prove-live", "--json"])
        assert getattr(args, "cmd", None) == "hands"
        assert getattr(args, "hands_cmd", None) == "prove-live"
        assert getattr(args, "json", False) is True

    def test_prove_live_receipt_privacy_rail_and_outcome_log(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        prove_path = REPO_ROOT / "fractalpus" / "ghost_hands" / "prove_live.py"
        if not prove_path.is_file():
            pytest.skip("sibling lane file not yet landed: prove_live.py")

        from fractalpus.ghost_hands import prove_live

        # Verify default capture path stays under .ops/captures/prove_live.
        default_dir = prove_live._resolve_output_dir(tmp_path)
        assert default_dir == (tmp_path / ".ops" / "captures" / "prove_live").resolve()
        assert default_dir.is_dir()

        # Verify privacy rail blocks directories outside .ops/.
        with pytest.raises(ValueError, match="Privacy rail violation"):
            prove_live._resolve_output_dir(tmp_path, output_dir=tmp_path / "outside")

        # Verify receipt assembly and JSONL outcome logging via real run_prove_live.
        monkeypatch.setattr(
            prove_live,
            "run_native_desktop_proof",
            lambda _cap, _root, timeout_sec=30.0: {
                "passed": True,
                "focus_stolen": False,
                "cursor_stolen": False,
                "artifact_sha256": "abc123",
            },
        )
        monkeypatch.setattr(
            prove_live,
            "run_browser_proof",
            lambda _cap, _root, timeout_sec=30.0: {
                "passed": True,
                "focus_stolen": False,
                "cursor_stolen": False,
                "dom_delta_verified": True,
                "console_error_count": 0,
            },
        )

        receipt = prove_live.run_prove_live(repo_root=tmp_path, timeout_sec=10.0)
        for key in EXPECTED_RECEIPT_KEYS:
            assert key in receipt, f"missing receipt key: {key}"
        assert receipt["verification_status"] == "LIVE_VERIFIED"
        assert receipt["focus_stolen"] is False
        assert receipt["cursor_stolen"] is False
        assert receipt["captures_dir"] == ".ops/captures/prove_live"
        assert receipt["outcomes_log"] == ".ops/ghost_hands_outcomes.jsonl"

        outcomes_file = tmp_path / ".ops" / "ghost_hands_outcomes.jsonl"
        assert outcomes_file.is_file()
        entries = [json.loads(line) for line in outcomes_file.read_text(encoding="utf-8").splitlines() if line.strip()]
        assert len(entries) == 1
        assert entries[0]["verification_status"] == "LIVE_VERIFIED"
        assert entries[0]["focus_stolen"] is False
        assert entries[0]["cursor_stolen"] is False


# ---------------------------------------------------------------------------
# Group 7: Docs & Zero-Banned-Naming Regression Check
# ---------------------------------------------------------------------------


class TestDocsAndNamingRegression:
    def test_workloads_guide_covers_all_seven_stories_and_clean_naming(self) -> None:
        doc_path = REPO_ROOT / "docs" / "guide" / "GHOST-HANDS-WORKLOADS.md"
        if not doc_path.is_file():
            pytest.skip("sibling lane file not yet landed: GHOST-HANDS-WORKLOADS.md")

        text = doc_path.read_text(encoding="utf-8")
        expected_sections = (
            "Creative Audio / DAW",
            "3D / Design / Video",
            "Live Full-Stack Web QA",
            "Local Desktop Productivity",
            "SaaS Cloud Dashboard Ops with Tier-B Handoff",
            "Parallel Multi-Desktop Swarms",
            "Native App Regression QA",
        )
        for section in expected_sections:
            assert section in text, f"missing workload story: {section}"

        assert "fractalpus hands prove-live --json" in text
        for key in EXPECTED_RECEIPT_KEYS:
            assert key in text, f"missing receipt field documentation: {key}"
        assert ".ops/captures/prove_live/" in text
        assert ".ops/ghost_hands_outcomes.jsonl" in text
        assert not _BANNED_NAME_RE.search(text), "banned naming found in GHOST-HANDS-WORKLOADS.md"

    def test_newly_added_files_have_zero_banned_naming(self) -> None:
        doc_files = [
            REPO_ROOT / "fractalpus" / "ghost_hands" / "prove_live.py",
            REPO_ROOT / "docs" / "guide" / "GHOST-HANDS-WORKLOADS.md",
        ]
        hands_cmd = _find_hands_prove_cmd()
        if hands_cmd is not None:
            doc_files.append(hands_cmd)

        tools_path = REPO_ROOT / "fractalpus" / "mcp_server" / "ghost_hands_tools.py"
        offenders: list[str] = []
        checked = 0

        for path in doc_files:
            if not path.is_file():
                continue
            checked += 1
            matches = _BANNED_NAME_RE.findall(path.read_text(encoding="utf-8"))
            if matches:
                offenders.append(f"{path.relative_to(REPO_ROOT)}: {sorted(set(matches))}")

        if tools_path.is_file():
            checked += 1
            from fractalpus.mcp_server import ghost_hands_tools

            # Verify every user-facing MCP tool definition has zero banned naming.
            for tool_def in ghost_hands_tools.list_ghost_hands_tools():
                serialized = json.dumps(tool_def)
                matches = _BANNED_NAME_RE.findall(serialized)
                if matches:
                    offenders.append(
                        f"mcp_tool:{tool_def.get('name')}: {sorted(set(matches))}"
                    )

        if checked == 0:
            pytest.skip("no newly added sibling files present yet")

        assert not offenders, f"banned naming detected in newly added files: {offenders}"
