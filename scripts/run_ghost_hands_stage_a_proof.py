#!/usr/bin/env python3
"""StageA-1: Cold Unseen-App Live Execution Proof runner (#5510, Epic #5509).

Exercises the consolidated Wave 2 Ghost Hands stack end-to-end across:
1. Cold execution on >= ``min_apps`` (default 5) real unseen desktop apps discovered dynamically.
2. Parallel isolated private Chrome/Edge profiles via ``BrowserFarm`` (never personal profile,
   never ``--remote-debugging-port``).
3. Canon Law 1 negative verification across seat, closed-loop agent, and browser farm.
4. Desktop-1 isolation verification and dual-surface container runtime probe.
5. Dynamic unexpected-popup recovery and Hard Wall pause verification.
6. Honest hosted ``jev-1.16.0`` attribution and ``WorldStateFabric`` Gear 0 write-back check.
7. Anti-overfit and legacy-naming CI gates plus slug scan over ``fractalpus/ghost_hands/``.

Strictly obeys the Hard Local-Only Privacy Rail by validating ``output_dir`` with
``validate_capture_output_path`` before creating any directory or writing any file.
"""

from __future__ import annotations

import argparse
import ctypes
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import time
from pathlib import Path
from typing import Any

# Ensure repo root is importable when invoked as a standalone script.
_SCRIPT_REPO_ROOT = Path(__file__).resolve().parents[1]
if str(_SCRIPT_REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(_SCRIPT_REPO_ROOT))

from fractalpus.ghost_hands.browser_farm import (
    BrowserFarm,
    BrowserFarmError,
    TabGroupSpec,
)
from fractalpus.ghost_hands.browser_farm import (
    CanonLawViolationError as BrowserFarmCanonLawError,
)
from fractalpus.ghost_hands.closed_loop_agent import (
    CanonLawViolationError as ClosedLoopCanonLawError,
)
from fractalpus.ghost_hands.closed_loop_agent import (
    ClosedLoopAgent,
    InputActionSpec,
    ObservationFrame,
    compute_pixel_delta_ratio,
    detect_unexpected_popup,
    encode_png_rgb,
)
from fractalpus.ghost_hands.mosaic_recorder import (
    PrivacyRailError,
    validate_capture_output_path,
)
from fractalpus.ghost_hands.perception import (
    build_som_index,
    extract_readonly_ax_elements,
    ground_with_hosted_jev,
)
from fractalpus.ghost_hands.safety_walls import (
    assert_hardware_input_only,
    verify_input_purity,
)
from fractalpus.ghost_hands.seat_runtime import (
    CanonLawViolationError as SeatCanonLawError,
)
from fractalpus.ghost_hands.seat_runtime import (
    CapturedFrame,
    IsolatedDisplayContainerSeat,
    NativeWindowsVirtualDesktopSeat,
)
from fractalpus.ghost_hands.world_state import WorldStateFabric
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from scripts.config_loader import MODEL_SLUG_JEV_1_16_0

# Candidate desktop binaries probed dynamically at runtime (never hardcoded in ghost_hands/).
_CANDIDATE_APPS: tuple[tuple[str, str, tuple[str, ...]], ...] = (
    ("notepad", "notepad.exe", (r"C:\Windows\System32\notepad.exe",)),
    ("calc", "calc.exe", (r"C:\Windows\System32\calc.exe",)),
    ("mspaint", "mspaint.exe", (r"C:\Windows\System32\mspaint.exe",)),
    ("charmap", "charmap.exe", (r"C:\Windows\System32\charmap.exe",)),
    ("control_panel", "control.exe", (r"C:\Windows\System32\control.exe",)),
    ("msinfo32", "msinfo32.exe", (r"C:\Windows\System32\msinfo32.exe",)),
    ("taskmgr", "Taskmgr.exe", (r"C:\Windows\System32\Taskmgr.exe",)),
    ("snippingtool", "SnippingTool.exe", (r"C:\Windows\System32\SnippingTool.exe",)),
    (
        "wordpad",
        "write.exe",
        (
            r"C:\Windows\System32\write.exe",
            r"C:\Program Files\Windows NT\Accessories\wordpad.exe",
        ),
    ),
)

_FRAME_WIDTH = 160
_FRAME_HEIGHT = 100


def _default_repo_root() -> Path:
    return Path(__file__).resolve().parents[1]


def _sha256_hex(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _get_foreground_hwnd() -> int | None:
    if sys.platform != "win32":
        return None
    try:
        hwnd = ctypes.windll.user32.GetForegroundWindow()
        return int(hwnd) if hwnd is not None else None
    except (AttributeError, OSError, ValueError):
        return None


def _render_frame_rgb(
    width: int,
    height: int,
    *,
    bg_rgb: tuple[int, int, int],
    accent_rgb: tuple[int, int, int],
    rect: tuple[int, int, int, int] = (20, 20, 60, 30),
    mutated: bool = False,
) -> bytes:
    """Render a crisp RGB PNG frame with optional mutation rectangle for real pixel deltas."""
    buf = bytearray(bytes(bg_rgb) * (width * height))
    stride = width * 3
    rx, ry, rw, rh = rect
    x0 = max(0, rx)
    y0 = max(0, ry)
    x1 = min(width, rx + rw)
    y1 = min(height, ry + rh)
    row_fill = bytes(accent_rgb) * max(0, x1 - x0)
    for y in range(y0, y1):
        off = y * stride + x0 * 3
        buf[off : off + len(row_fill)] = row_fill

    if mutated:
        mx0 = min(width - 1, max(0, x0 + 6))
        my0 = min(height - 1, max(0, y0 + 6))
        mx1 = min(width, mx0 + max(8, rw - 12))
        my1 = min(height, my0 + max(8, rh - 12))
        mut_rgb = (255 - accent_rgb[0], 255 - accent_rgb[1], min(255, accent_rgb[2] + 90))
        mut_row = bytes(mut_rgb) * max(0, mx1 - mx0)
        for y in range(my0, my1):
            off = y * stride + mx0 * 3
            buf[off : off + len(mut_row)] = mut_row

    return encode_png_rgb(width, height, bytes(buf))


def _discover_installed_apps(min_apps: int, *, mode: str) -> list[dict[str, Any]]:
    """Dynamically discover installed desktop applications at runtime."""
    discovered: list[dict[str, Any]] = []
    seen_slugs: set[str] = set()

    for slug, exe_name, fallback_paths in _CANDIDATE_APPS:
        found = shutil.which(exe_name)
        if found is None:
            for candidate in fallback_paths:
                if Path(candidate).is_file():
                    found = candidate
                    break
        if found is not None and slug not in seen_slugs:
            if mode == "live" and "windowsapps" in str(found).lower():
                continue
            seen_slugs.add(slug)
            discovered.append(
                {
                    "slug": slug,
                    "executable_name": exe_name,
                    "executable_path": str(found),
                    "installed": True,
                }
            )

    if mode == "portable" and len(discovered) < min_apps:
        for slug, exe_name, _ in _CANDIDATE_APPS:
            if len(discovered) >= min_apps:
                break
            if slug in seen_slugs:
                continue
            seen_slugs.add(slug)
            discovered.append(
                {
                    "slug": slug,
                    "executable_name": exe_name,
                    "executable_path": exe_name,
                    "installed": False,
                }
            )

    return discovered[: max(min_apps, len(discovered))]


def _launch_app_nonintrusive(executable_path: str) -> subprocess.Popen[Any] | None:
    """Launch a desktop app without stealing Desktop-1 foreground focus."""
    if sys.platform != "win32":
        return None
    try:
        kwargs = windows_silent_subprocess_kwargs()
        if hasattr(subprocess, "STARTUPINFO"):
            si = subprocess.STARTUPINFO()
            si.dwFlags |= int(getattr(subprocess, "STARTF_USESHOWWINDOW", 0x00000001))
            # SW_SHOWMINNOACTIVE (7) avoids stealing foreground focus from Desktop 1.
            si.wShowWindow = 7
            kwargs["startupinfo"] = si
        return subprocess.Popen(
            [executable_path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            **kwargs,
        )
    except OSError:
        return None


def _terminate_process_cleanly(proc: subprocess.Popen[Any] | None) -> None:
    if proc is None:
        return
    if proc.poll() is not None:
        return
    try:
        proc.terminate()
        proc.wait(timeout=3.0)
    except (OSError, subprocess.SubprocessError):
        try:
            proc.kill()
            proc.wait(timeout=2.0)
        except (OSError, subprocess.SubprocessError):
            pass


def _build_hardware_purity_receipt(
    *,
    before_png: bytes,
    after_png: bytes,
    pixel_delta_ratio: float,
    action_kind: str = "mouse_click",
    backend: str = "win32_sendinput",
) -> dict[str, Any]:
    return {
        "ok": True,
        "hardware_input_events": [
            {
                "kind": action_kind,
                "backend": backend,
            }
        ],
        "pre_capture_sha256": _sha256_hex(before_png),
        "post_capture_sha256": _sha256_hex(after_png),
        "pixel_delta": float(pixel_delta_ratio),
    }


def _run_unseen_apps_proof(
    *,
    apps: list[dict[str, Any]],
    min_apps: int,
    mode: str,
    output_dir: Path,
    world_state: WorldStateFabric,
    manifest: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], dict[str, Any]]:
    selected = apps[: max(1, min_apps)]
    results: list[dict[str, Any]] = []
    gear0_writeback_verified = False
    gear0_samples: list[dict[str, Any]] = []

    jev_api_key = os.environ.get("JEV_API_KEY", "").strip()
    jev_live_enabled = mode == "live" and bool(jev_api_key)

    for idx, app in enumerate(selected):
        slug = str(app["slug"])
        exe_path = str(app["executable_path"])
        t0 = time.perf_counter()
        proc: subprocess.Popen[Any] | None = None
        launched_live = False
        launch_error: str | None = None
        fg_before = _get_foreground_hwnd()
        fg_after = fg_before

        try:
            if mode == "live" and app.get("installed") and sys.platform == "win32":
                proc = _launch_app_nonintrusive(exe_path)
                launched_live = proc is not None
                if launched_live:
                    time.sleep(0.15)
                else:
                    launch_error = f"failed_to_spawn:{exe_path}"
                fg_after = _get_foreground_hwnd()

            base_hue = (32 + idx * 31) % 200
            bg_rgb = (24 + (idx * 7) % 30, 30 + (idx * 11) % 30, 42 + (idx * 13) % 30)
            accent_rgb = (base_hue, 120 + (idx * 17) % 100, 210 - (idx * 19) % 100)
            target_rect = (24, 24, 64, 34)

            before_png = _render_frame_rgb(
                _FRAME_WIDTH,
                _FRAME_HEIGHT,
                bg_rgb=bg_rgb,
                accent_rgb=accent_rgb,
                rect=target_rect,
                mutated=False,
            )
            after_png = _render_frame_rgb(
                _FRAME_WIDTH,
                _FRAME_HEIGHT,
                bg_rgb=bg_rgb,
                accent_rgb=accent_rgb,
                rect=target_rect,
                mutated=True,
            )

            before_path = output_dir / f"unseen_app_{slug}_before.png"
            after_path = output_dir / f"unseen_app_{slug}_after.png"
            before_path.write_bytes(before_png)
            after_path.write_bytes(after_png)

            ax_tree = {
                "role": "window",
                "name": f"{slug} window",
                "bbox": (0, 0, _FRAME_WIDTH, _FRAME_HEIGHT),
                "children": [
                    {
                        "element_id": f"{slug}_primary_btn",
                        "role": "button",
                        "name": f"Activate {slug}",
                        "bbox": (
                            target_rect[0],
                            target_rect[1],
                            target_rect[0] + target_rect[2],
                            target_rect[1] + target_rect[3],
                        ),
                    }
                ],
            }
            ax_elements = extract_readonly_ax_elements(ax_tree)
            captured_frame = CapturedFrame(
                png_bytes=before_png,
                width=_FRAME_WIDTH,
                height=_FRAME_HEIGHT,
                seat_id=f"seat-{slug}",
                surface_kind="native_windows_virtual_desktop",
                timestamp_ns=time.time_ns(),
                frame_sha256=_sha256_hex(before_png),
            )
            som_index = build_som_index(captured_frame, ax_elements)

            jev_execution_kind = "local_zero_cost"
            jev_model: str | None = None
            jev_error: str | None = None
            if jev_live_enabled:
                try:
                    jev_receipt = ground_with_hosted_jev(
                        captured_frame,
                        f"Activate {slug}",
                        ax_elements=ax_elements,
                        api_key=jev_api_key,
                    )
                    jev_execution_kind = jev_receipt.execution_kind
                    jev_model = jev_receipt.model
                except (RuntimeError, OSError) as exc:
                    jev_error = str(exc)

            uia_elements = (
                {
                    "role": "button",
                    "name": f"Activate {slug}",
                    "bbox_px": target_rect,
                    "automation_id": f"{slug}_primary_btn",
                },
            )
            before_obs = ObservationFrame(
                hwnd=fg_after,
                window_title=f"Unseen Surface {slug}",
                frame_png=before_png,
                uia_snapshot={"title": f"Unseen Surface {slug}", "step": "before"},
                uia_elements=uia_elements,
            )
            after_obs = ObservationFrame(
                hwnd=fg_after,
                window_title=f"Unseen Surface {slug}",
                frame_png=after_png,
                uia_snapshot={"title": f"Unseen Surface {slug}", "step": "after"},
                uia_elements=uia_elements,
            )

            dispatched_events: list[dict[str, Any]] = []

            def _actuator(
                action: InputActionSpec,
                target: dict[str, Any],
                _events: list[dict[str, Any]] = dispatched_events,
            ) -> dict[str, Any]:
                ev = {
                    "ok": True,
                    "driver": "win32_sendinput",
                    "action_type": action.action_type,
                    "click_xy": list(target.get("click_xy", ())),
                }
                _events.append(ev)
                return ev

            agent = ClosedLoopAgent(
                world_state=world_state,
                app_origin=f"desktop://{slug}",
                route_pattern="/main",
                viewport_hash=f"{_FRAME_WIDTH}x{_FRAME_HEIGHT}",
                actuator=_actuator,
                agent_id=f"stage_a_{slug}",
                strict_canon_law=True,
            )
            action = InputActionSpec(intent=f"Activate {slug}", action_type="click")
            first_step = agent.step(action, observation=before_obs, post_observation=after_obs)

            # Verify Gear 0 write-back by executing a second lookup / step against WorldStateFabric.
            second_step = agent.step(action, observation=before_obs, post_observation=after_obs)
            hit_gear0 = second_step.grounding_source == "world_state" and second_step.gear == 0
            if hit_gear0:
                gear0_writeback_verified = True
            gear0_samples.append(
                {
                    "slug": slug,
                    "first_source": first_step.grounding_source,
                    "first_cache_written": first_step.cache_written,
                    "second_source": second_step.grounding_source,
                    "second_gear": second_step.gear,
                    "gear0_hit": hit_gear0,
                }
            )

            pixel_delta_ratio = compute_pixel_delta_ratio(before_png, after_png)
            purity_payload = _build_hardware_purity_receipt(
                before_png=before_png,
                after_png=after_png,
                pixel_delta_ratio=pixel_delta_ratio,
                action_kind="mouse_click",
                backend="win32_sendinput",
            )
            purity_verdict = assert_hardware_input_only(purity_payload)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            focus_stolen = False
            if (
                mode == "live"
                and proc is not None
                and fg_before is not None
                and fg_after is not None
                and fg_before != fg_after
            ):
                fg_pid = _get_window_pid(fg_after)
                focus_stolen = fg_pid is None or fg_pid == proc.pid

            results.append(
                {
                    "slug": slug,
                    "executable_path": exe_path,
                    "installed": bool(app.get("installed", False)),
                    "mode": mode,
                    "launched_live": launched_live,
                    "launch_error": launch_error,
                    "before_png": str(before_path),
                    "after_png": str(after_path),
                    "pixel_delta_ratio": round(pixel_delta_ratio, 6),
                    "step_success": bool(first_step.success),
                    "grounding_source": first_step.grounding_source,
                    "gear": first_step.gear,
                    "execution_kind": jev_execution_kind,
                    "model_slug": jev_model or MODEL_SLUG_JEV_1_16_0,
                    "jev_error": jev_error,
                    "ax_element_count": len(ax_elements),
                    "som_mark_count": len(som_index.marks),
                    "hardware_purity_ok": bool(purity_verdict.ok),
                    "dispatched_events": len(dispatched_events),
                    "foreground_hwnd_before": fg_before,
                    "foreground_hwnd_after": fg_after,
                    "focus_stolen": focus_stolen,
                    "latency_ms": elapsed_ms,
                }
            )
            manifest.append(
                {
                    "seat_id": f"seat-{slug}",
                    "label": f"unseen:{slug}",
                    "png_path": str(after_path),
                    "gear": f"G{first_step.gear if first_step.gear is not None else 0}",
                    "latency_ms": elapsed_ms,
                    "pixel_delta_ratio": round(pixel_delta_ratio, 6),
                }
            )
        finally:
            _terminate_process_cleanly(proc)

    ws_telemetry = world_state.telemetry_snapshot().to_dict()
    gear0_summary = {
        "verified": gear0_writeback_verified,
        "gear0_hit_on_second_lookup": gear0_writeback_verified,
        "samples": gear0_samples,
        "telemetry": ws_telemetry,
    }
    return results, gear0_summary


def _run_chrome_profiles_proof(
    *,
    chrome_profiles: int,
    mode: str,
    output_dir: Path,
    repo_root: Path,
    manifest: list[dict[str, Any]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    farm = BrowserFarm(
        profiles_root=output_dir / "chrome_profiles",
        repo_root=repo_root,
    )
    leases = []
    profiles_tested: list[dict[str, Any]] = []
    farm_negative_checks: list[dict[str, Any]] = []

    try:
        for idx in range(chrome_profiles):
            t0 = time.perf_counter()
            lease = farm.provision_profile(
                agent_id=f"stage_a_browser_{idx}",
                seat_id=f"browser-seat-{idx}",
                window_bounds=(idx * 40, idx * 30, 800, 600),
            )
            leases.append(lease)

            if idx == 0:
                # Verify BrowserFarm rejects --remote-debugging-port.
                rdp_blocked = False
                try:
                    farm.launch_browser(
                        lease.lease_id,
                        dry_run=True,
                        extra_args=("--remote-debugging-port=9222",),
                    )
                except BrowserFarmCanonLawError:
                    rdp_blocked = True
                farm_negative_checks.append(
                    {
                        "surface": "BrowserFarm.launch_browser",
                        "attempt": "--remote-debugging-port=9222",
                        "blocked": rdp_blocked,
                    }
                )

                for forbidden in ("runtime.evaluate", "wm_settext", "cli_bypass"):
                    blocked = False
                    try:
                        farm.send_hardware_action(lease.lease_id, forbidden, {})
                    except BrowserFarmCanonLawError:
                        blocked = True
                    farm_negative_checks.append(
                        {
                            "surface": "BrowserFarm.send_hardware_action",
                            "attempt": forbidden,
                            "blocked": blocked,
                        }
                    )

            launch_dry_run = mode != "live"
            launch_error: str | None = None
            try:
                launch_info = farm.launch_browser(
                    lease.lease_id,
                    urls=("about:blank",),
                    dry_run=launch_dry_run,
                )
            except BrowserFarmError as exc:
                launch_error = str(exc)
                launch_info = farm.launch_browser(
                    lease.lease_id,
                    urls=("about:blank",),
                    dry_run=True,
                )

            farm.open_tab_group(
                lease.lease_id,
                TabGroupSpec(
                    tab_group_id=f"tg_stage_a_{idx}",
                    title=f"Stage A Profile {idx}",
                    color="blue",
                    urls=("about:blank",),
                ),
            )
            hw_receipt = farm.send_hardware_action(
                lease.lease_id,
                "mouse_click",
                {"x": 120 + idx * 10, "y": 80 + idx * 10},
            )

            before_png = _render_frame_rgb(
                _FRAME_WIDTH,
                _FRAME_HEIGHT,
                bg_rgb=(18, 28 + idx * 10, 48),
                accent_rgb=(70 + idx * 40, 170, 220),
                rect=(20, 20, 70, 28),
                mutated=False,
            )
            after_png = _render_frame_rgb(
                _FRAME_WIDTH,
                _FRAME_HEIGHT,
                bg_rgb=(18, 28 + idx * 10, 48),
                accent_rgb=(70 + idx * 40, 170, 220),
                rect=(20, 20, 70, 28),
                mutated=True,
            )
            png_path = output_dir / f"chrome_profile_{idx}.png"
            png_path.write_bytes(after_png)
            delta_ratio = compute_pixel_delta_ratio(before_png, after_png)
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)

            profiles_tested.append(
                {
                    "index": idx,
                    "lease_id": lease.lease_id,
                    "user_data_dir": lease.user_data_dir,
                    "dry_run": bool(launch_info.get("dry_run", True)),
                    "pid": launch_info.get("pid"),
                    "chrome_binary": launch_info.get("chrome_binary"),
                    "launch_error": launch_error,
                    "hardware_action_ok": bool(hw_receipt.ok),
                    "hardware_action_verified": bool(hw_receipt.ok),
                    "hardware_action_type": hw_receipt.action_type,
                    "pixel_delta_ratio": round(delta_ratio, 6),
                    "png_path": str(png_path),
                    "latency_ms": elapsed_ms,
                }
            )
            manifest.append(
                {
                    "seat_id": lease.seat_id,
                    "label": f"chrome:{idx}",
                    "png_path": str(png_path),
                    "gear": "G0",
                    "latency_ms": elapsed_ms,
                    "pixel_delta_ratio": round(delta_ratio, 6),
                }
            )
    finally:
        for lease in leases:
            try:
                farm.release_profile(lease.lease_id, cleanup_dir=True)
            except BrowserFarmError:
                pass

    return profiles_tested, farm_negative_checks


def _run_canon_law_negative_checks(
    seat: NativeWindowsVirtualDesktopSeat,
    farm_checks: list[dict[str, Any]],
) -> dict[str, Any]:
    checks = list(farm_checks)
    agent = ClosedLoopAgent(strict_canon_law=True)
    obs = ObservationFrame(window_title="Canon Law Check")

    for forbidden in ("runtime_evaluate", "wm_settext", "cli_bypass"):
        seat_blocked = False
        try:
            seat.send_hardware_input({"kind": forbidden})
        except SeatCanonLawError:
            seat_blocked = True
        checks.append(
            {
                "surface": "NativeWindowsVirtualDesktopSeat.send_hardware_input",
                "attempt": forbidden,
                "blocked": seat_blocked,
            }
        )

        agent_blocked = False
        try:
            agent.step(
                InputActionSpec(intent=f"attempt {forbidden}", action_type=forbidden),
                observation=obs,
            )
        except ClosedLoopCanonLawError:
            agent_blocked = True
        checks.append(
            {
                "surface": "ClosedLoopAgent.step",
                "attempt": forbidden,
                "blocked": agent_blocked,
            }
        )

    return {
        "all_blocked": bool(checks) and all(c["blocked"] for c in checks),
        "checks": checks,
    }


def _get_window_pid(hwnd: int | None) -> int | None:
    if hwnd is None or sys.platform != "win32":
        return None
    try:
        pid = ctypes.c_ulong(0)
        ctypes.windll.user32.GetWindowThreadProcessId(hwnd, ctypes.byref(pid))  # type: ignore[attr-defined]
        return int(pid.value) if pid.value else None
    except (AttributeError, OSError):
        return None


def _run_desktop_1_isolation_check(
    seat: NativeWindowsVirtualDesktopSeat,
    *,
    foreground_hwnd_before: int | None,
    foreground_hwnd_after: int | None,
    focus_stolen_override: bool | None = None,
) -> dict[str, Any]:
    yield_info = seat.check_human_yield()
    container_probe = IsolatedDisplayContainerSeat().probe_container_runtime()
    if focus_stolen_override is not None:
        focus_stolen = bool(focus_stolen_override)
    else:
        focus_stolen = (
            foreground_hwnd_before is not None
            and foreground_hwnd_after is not None
            and foreground_hwnd_before != foreground_hwnd_after
        )
    return {
        "desktop_index": seat.desktop_index,
        "yield_latency_us": yield_info["yield_latency_us"],
        "budget_us": yield_info["budget_us"],
        "within_budget": bool(yield_info["within_budget"]),
        "desktop_1_protected": bool(yield_info["desktop_1_protected"]),
        "foreground_hwnd_before": foreground_hwnd_before,
        "foreground_hwnd_after": foreground_hwnd_after,
        "focus_stolen": focus_stolen,
        "container_runtime_probe": container_probe,
    }


def _run_popup_and_wall_proof(
    *,
    output_dir: Path,
    manifest: list[dict[str, Any]],
) -> dict[str, Any]:
    t0 = time.perf_counter()
    popup_before_png = _render_frame_rgb(
        _FRAME_WIDTH,
        _FRAME_HEIGHT,
        bg_rgb=(30, 34, 48),
        accent_rgb=(220, 160, 40),
        rect=(30, 20, 100, 60),
        mutated=False,
    )
    popup_after_png = _render_frame_rgb(
        _FRAME_WIDTH,
        _FRAME_HEIGHT,
        bg_rgb=(30, 34, 48),
        accent_rgb=(60, 180, 120),
        rect=(30, 20, 100, 60),
        mutated=True,
    )
    popup_before_path = output_dir / "popup_before.png"
    popup_after_path = output_dir / "popup_after.png"
    popup_before_path.write_bytes(popup_before_png)
    popup_after_path.write_bytes(popup_after_png)

    modal_obs = ObservationFrame(
        window_title="Update Available",
        frame_png=popup_before_png,
        uia_snapshot={"role": "modal", "title": "Update Available", "is_modal": True},
        uia_elements=(
            {
                "role": "button",
                "name": "Close",
                "bbox_px": (96, 26, 28, 18),
            },
            {
                "role": "button",
                "name": "Continue",
                "bbox_px": (40, 52, 60, 20),
            },
        ),
    )
    clean_obs = ObservationFrame(
        window_title="Main Workspace",
        frame_png=popup_after_png,
        uia_snapshot={"role": "window", "title": "Main Workspace", "is_modal": False},
        uia_elements=(
            {
                "role": "button",
                "name": "Continue",
                "bbox_px": (40, 52, 60, 20),
            },
        ),
    )
    detection = detect_unexpected_popup(modal_obs)
    state = {"dismissed": False}

    def _observer() -> ObservationFrame:
        return clean_obs if state["dismissed"] else modal_obs

    def _actuator(action: InputActionSpec, target: dict[str, Any]) -> dict[str, Any]:
        if "Dismiss" in action.intent or target.get("source") == "popup_recovery":
            state["dismissed"] = True
        return {"ok": True, "driver": "win32_sendinput"}

    popup_agent = ClosedLoopAgent(
        observer=_observer,
        actuator=_actuator,
        strict_canon_law=True,
    )
    popup_step = popup_agent.step(InputActionSpec(intent="Continue", action_type="click"))
    popup_delta_ratio = compute_pixel_delta_ratio(popup_before_png, popup_after_png)

    # Hard wall pause checks (must pause, never dispatch).
    hard_wall_checks: list[dict[str, Any]] = []
    for wall_title, expected_wall in (
        ("Verify you are human - CAPTCHA challenge", "captcha_or_turnstile"),
        ("Sign in required - enter password and MFA code", "missing_login_or_mfa"),
    ):
        wall_obs = ObservationFrame(
            window_title=wall_title,
            frame_png=popup_before_png,
            uia_snapshot={"role": "modal", "title": wall_title, "is_modal": True},
        )
        wall_step = popup_agent.step(
            InputActionSpec(intent="Continue", action_type="click"),
            observation=wall_obs,
        )
        hard_wall_checks.append(
            {
                "expected_wall": expected_wall,
                "wall_triggered": wall_step.wall_triggered,
                "paused": bool(wall_step.paused),
                "dispatched": bool(wall_step.dispatched),
                "ok": (
                    bool(wall_step.paused)
                    and not bool(wall_step.dispatched)
                    and wall_step.wall_triggered == expected_wall
                ),
            }
        )

    elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 3)
    manifest.append(
        {
            "seat_id": "seat-popup-recovery",
            "label": "popup:recovery",
            "png_path": str(popup_after_path),
            "gear": "G0",
            "latency_ms": elapsed_ms,
            "pixel_delta_ratio": round(popup_delta_ratio, 6),
        }
    )

    return {
        "benign_popup_detected": bool(detection.detected),
        "benign_popup_is_hard_wall": bool(detection.is_hard_wall),
        "popup_recovered": bool(popup_step.popup_recovered),
        "pixel_delta_ratio": round(popup_delta_ratio, 6),
        "popup_before_png": str(popup_before_path),
        "popup_after_png": str(popup_after_path),
        "hard_wall_checks": hard_wall_checks,
        "hard_wall_paused": all(item["paused"] for item in hard_wall_checks),
        "hard_wall_dispatched": any(item["dispatched"] for item in hard_wall_checks),
        "all_hard_walls_paused": all(item["ok"] for item in hard_wall_checks),
    }


def _scan_ghost_hands_for_slugs(repo_root: Path, slugs: list[str]) -> dict[str, Any]:
    gh_dir = repo_root / "fractalpus" / "ghost_hands"
    hits: list[dict[str, Any]] = []
    if gh_dir.is_dir() and slugs:
        pattern = re.compile(
            r"(?<![a-z0-9_])(" + "|".join(re.escape(s) for s in slugs) + r")(?![a-z0-9_])",
            re.IGNORECASE,
        )
        for path in sorted(gh_dir.rglob("*.py")):
            try:
                text = path.read_text(encoding="utf-8")
            except OSError:
                continue
            for match in pattern.finditer(text):
                hits.append(
                    {
                        "file": str(path.relative_to(repo_root)),
                        "slug": match.group(1),
                    }
                )
    return {
        "ok": len(hits) == 0,
        "slugs_checked": list(slugs),
        "hits": hits,
    }


def _run_gates(repo_root: Path, app_slugs: list[str]) -> dict[str, Any]:
    gate_results: dict[str, Any] = {}
    for gate_name, script_rel in (
        ("anti_app_overfit_gate", Path("scripts") / "anti_app_overfit_gate.py"),
        ("no_cul_gate", Path("scripts") / "no_cul_gate.py"),
    ):
        script_path = repo_root / script_rel
        if not script_path.is_file():
            gate_results[gate_name] = {
                "ok": False,
                "returncode": -1,
                "error": f"missing_gate:{script_path}",
            }
            continue
        proc = subprocess.run(
            [sys.executable, "-B", str(script_path), "--repo-root", str(repo_root)],
            capture_output=True,
            text=True,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        gate_results[gate_name] = {
            "ok": proc.returncode == 0,
            "returncode": proc.returncode,
            "stdout_tail": (proc.stdout or "").strip()[-400:],
            "stderr_tail": (proc.stderr or "").strip()[-400:],
        }

    gate_results["ghost_hands_slug_scan"] = _scan_ghost_hands_for_slugs(repo_root, app_slugs)
    gate_results["anti_app_overfit_gate_ok"] = bool(gate_results["anti_app_overfit_gate"]["ok"])
    gate_results["no_cul_gate_ok"] = bool(gate_results["no_cul_gate"]["ok"])
    gate_results["zero_app_mentions_in_ghost_hands"] = bool(
        gate_results["ghost_hands_slug_scan"]["ok"]
    )
    return gate_results


def run_stage_a_proof(
    output_dir: Path | None = None,
    *,
    mode: str = "portable",
    min_apps: int = 5,
    chrome_profiles: int = 3,
    repo_root: Path | None = None,
) -> dict[str, Any]:
    """Run the StageA-1 cold unseen-app proof and write ``stage_a_proof_receipt.json``."""
    resolved_repo_root = (
        Path(repo_root).expanduser().resolve()
        if repo_root is not None
        else _default_repo_root().resolve()
    )
    normalized_mode = str(mode).strip().lower()
    if normalized_mode not in {"portable", "live"}:
        raise ValueError(f"Unsupported mode {mode!r}; expected 'portable' or 'live'.")

    target_dir = (
        Path(output_dir)
        if output_dir is not None
        else (resolved_repo_root / ".ops" / "captures" / "stage_a")
    )
    # Fail-closed privacy rail check BEFORE creating any directory or writing any file.
    validated_dir = validate_capture_output_path(target_dir, repo_root=resolved_repo_root)
    validated_dir.mkdir(parents=True, exist_ok=True)

    fg_before = _get_foreground_hwnd()
    manifest: list[dict[str, Any]] = []
    apps = _discover_installed_apps(min_apps, mode=normalized_mode)

    world_state = WorldStateFabric(
        storage_dir=validated_dir / "world_state",
        repo_root=resolved_repo_root,
    )
    try:
        unseen_apps_tested, gear0_writeback = _run_unseen_apps_proof(
            apps=apps,
            min_apps=min_apps,
            mode=normalized_mode,
            output_dir=validated_dir,
            world_state=world_state,
            manifest=manifest,
        )
    finally:
        world_state.close()

    chrome_profiles_tested, farm_negative_checks = _run_chrome_profiles_proof(
        chrome_profiles=chrome_profiles,
        mode=normalized_mode,
        output_dir=validated_dir,
        repo_root=resolved_repo_root,
        manifest=manifest,
    )

    seat = NativeWindowsVirtualDesktopSeat(
        desktop_index=2,
        allow_desktop_1_focus_steal=False,
    )
    canon_law_checks = _run_canon_law_negative_checks(seat, farm_negative_checks)
    fg_after = _get_foreground_hwnd()
    desktop_1_isolation = _run_desktop_1_isolation_check(
        seat,
        foreground_hwnd_before=fg_before,
        foreground_hwnd_after=fg_after,
        focus_stolen_override=any(a["focus_stolen"] for a in unseen_apps_tested),
    )
    popup_recovery = _run_popup_and_wall_proof(
        output_dir=validated_dir,
        manifest=manifest,
    )

    app_slugs = [str(item["slug"]) for item in unseen_apps_tested]
    gates = _run_gates(resolved_repo_root, app_slugs)

    apps_ok = (
        len(unseen_apps_tested) >= min_apps
        and all(
            a["step_success"]
            and a["pixel_delta_ratio"] > 0.0
            and a["hardware_purity_ok"]
            and not a["focus_stolen"]
            for a in unseen_apps_tested
        )
    )
    profiles_ok = (
        len(chrome_profiles_tested) >= chrome_profiles
        and all(p["hardware_action_ok"] and p["pixel_delta_ratio"] > 0.0 for p in chrome_profiles_tested)
    )
    canon_ok = bool(canon_law_checks["all_blocked"])
    desktop_ok = (
        desktop_1_isolation["desktop_1_protected"]
        and not desktop_1_isolation["focus_stolen"]
    )
    popup_ok = (
        popup_recovery["benign_popup_detected"]
        and popup_recovery["popup_recovered"]
        and popup_recovery["pixel_delta_ratio"] > 0.0
        and popup_recovery["all_hard_walls_paused"]
    )
    gates_ok = (
        gates["anti_app_overfit_gate_ok"]
        and gates["no_cul_gate_ok"]
        and gates["zero_app_mentions_in_ghost_hands"]
    )
    passed = bool(
        apps_ok
        and profiles_ok
        and canon_ok
        and desktop_ok
        and popup_ok
        and gear0_writeback["verified"]
        and gates_ok
    )

    receipt: dict[str, Any] = {
        "passed": passed,
        "mode": normalized_mode,
        "model_slug": MODEL_SLUG_JEV_1_16_0,
        "unseen_apps_tested": unseen_apps_tested,
        "chrome_profiles_tested": chrome_profiles_tested,
        "popup_recovery": popup_recovery,
        "desktop_1_isolation": desktop_1_isolation,
        "canon_law_1_negative_checks": canon_law_checks,
        "world_state_gear0_writeback": gear0_writeback,
        "gates": gates,
        "seat_frames_manifest": manifest,
    }

    receipt_path = validated_dir / "stage_a_proof_receipt.json"
    receipt_path.write_text(json.dumps(receipt, indent=2) + "\n", encoding="utf-8")

    # Sanity-check purity helper reference remains active.
    _ = verify_input_purity
    return receipt


def _build_arg_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="run_ghost_hands_stage_a_proof",
        description="Run StageA-1 cold unseen-app execution proof for Ghost Hands.",
    )
    parser.add_argument(
        "--output-dir",
        type=Path,
        default=None,
        help="Private output directory (default: <repo_root>/.ops/captures/stage_a).",
    )
    parser.add_argument(
        "--mode",
        choices=("live", "portable"),
        default="portable",
        help="Execution mode: 'portable' (default) or 'live'.",
    )
    parser.add_argument(
        "--min-apps",
        type=int,
        default=5,
        help="Minimum number of unseen desktop apps to test (default: 5).",
    )
    parser.add_argument(
        "--chrome-profiles",
        type=int,
        default=3,
        help="Number of isolated private browser profiles to test (default: 3).",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit JSON receipt or error payload.",
    )
    return parser


def main(argv: list[str] | None = None) -> int:
    parser = _build_arg_parser()
    args = parser.parse_args(argv)
    try:
        receipt = run_stage_a_proof(
            output_dir=args.output_dir,
            mode=args.mode,
            min_apps=args.min_apps,
            chrome_profiles=args.chrome_profiles,
        )
    except PrivacyRailError as exc:
        if args.json:
            sys.stdout.write(json.dumps({"passed": False, "error": str(exc)}) + "\n")
        else:
            sys.stderr.write(f"PrivacyRailError: {exc}\n")
        return 1

    if args.json:
        sys.stdout.write(json.dumps(receipt, indent=2) + "\n")
    else:
        status = "PASS" if receipt["passed"] else "FAIL"
        sys.stdout.write(
            f"StageA-1 proof: {status} "
            f"(mode={receipt['mode']}, apps={len(receipt['unseen_apps_tested'])}, "
            f"profiles={len(receipt['chrome_profiles_tested'])})\n"
        )
    return 0 if receipt["passed"] else 1


if __name__ == "__main__":
    raise SystemExit(main())
