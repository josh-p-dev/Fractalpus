#!/usr/bin/env python3
"""Isolated Xvfb + XTest/xdotool hardware-input seat controller."""

import argparse
import base64
import hashlib
import json
import os
import shutil
import signal
import struct
import subprocess
import sys
import tempfile
import time
from concurrent.futures import ThreadPoolExecutor, as_completed

CANVAS_APP_CODE = """
import sys
import tkinter as tk

w = int(sys.argv[1])
h = int(sys.argv[2])

root = tk.Tk()
root.geometry(f"{w}x{h}+0+0")
root.title("ghost_seat")

canvas = tk.Canvas(root, width=w, height=h, bg="white", highlightthickness=0)
canvas.pack(fill="both", expand=True)

state = {"last_x": None, "last_y": None, "keys": []}

def on_press(e):
    state["last_x"], state["last_y"] = e.x, e.y
    canvas.create_oval(e.x - 10, e.y - 10, e.x + 10, e.y + 10, fill="#e63946", outline="")

def on_drag(e):
    if state["last_x"] is not None and state["last_y"] is not None:
        canvas.create_line(state["last_x"], state["last_y"], e.x, e.y, fill="#1d3557", width=6)
    state["last_x"], state["last_y"] = e.x, e.y

def on_release(e):
    canvas.create_rectangle(e.x - 6, e.y - 6, e.x + 6, e.y + 6, fill="#2a9d8f", outline="")
    state["last_x"], state["last_y"] = None, None

def on_key(e):
    ch = e.char if e.char else e.keysym
    state["keys"].append(ch)
    txt = "".join(state["keys"][-20:])
    canvas.delete("keytext")
    canvas.create_text(10, 10, anchor="nw", text=txt, fill="#000000", font=("TkDefaultFont", 14, "bold"), tags="keytext")

canvas.bind("<Button-1>", on_press)
canvas.bind("<B1-Motion>", on_drag)
canvas.bind("<ButtonRelease-1>", on_release)
root.bind("<Key>", on_key)

root.update_idletasks()
root.update()
canvas.focus_set()
print("READY", flush=True)
root.mainloop()
"""


def _read_meminfo_mb():
    info = {}
    try:
        with open("/proc/meminfo", "r", encoding="utf-8") as fh:
            for line in fh:
                parts = line.split()
                if len(parts) >= 2 and parts[0].endswith(":"):
                    key = parts[0][:-1]
                    try:
                        info[key] = int(parts[1]) / 1024.0
                    except ValueError:
                        pass
    except OSError:
        pass
    return {
        "total_mb": round(info.get("MemTotal", 0.0), 2),
        "available_mb": round(info.get("MemAvailable", 0.0), 2),
    }


def _read_proc_rss_mb(pid):
    if pid is None:
        return 0.0
    try:
        with open(f"/proc/{pid}/status", "r", encoding="utf-8") as fh:
            for line in fh:
                if line.startswith("VmRSS:"):
                    parts = line.split()
                    if len(parts) >= 2:
                        return int(parts[1]) / 1024.0
    except (OSError, ValueError):
        pass
    return 0.0


def _sha256_file(path):
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest()


def _percentile(values, p):
    if not values:
        return 0.0
    ordered = sorted(values)
    idx = (len(ordered) - 1) * (p / 100.0)
    low = int(idx)
    high = min(low + 1, len(ordered) - 1)
    frac = idx - low
    return ordered[low] + (ordered[high] - ordered[low]) * frac


def probe_system():
    xvfb_path = shutil.which("Xvfb")
    xdotool_path = shutil.which("xdotool")
    nvidia_smi_path = shutil.which("nvidia-smi")
    vulkaninfo_path = shutil.which("vulkaninfo")

    nvidia_gpus = []
    if nvidia_smi_path:
        try:
            proc = subprocess.run(
                [nvidia_smi_path, "--query-gpu=name,memory.total", "--format=csv,noheader"],
                capture_output=True,
                text=True,
                timeout=5,
                check=False,
            )
            if proc.returncode == 0 and proc.stdout.strip():
                nvidia_gpus = [line.strip() for line in proc.stdout.splitlines() if line.strip()]
        except (OSError, subprocess.SubprocessError):
            pass

    dri_devices = []
    if os.path.isdir("/dev/dri"):
        try:
            dri_devices = sorted(os.listdir("/dev/dri"))
        except OSError:
            pass

    return {
        "xvfb_available": xvfb_path is not None,
        "xvfb_path": xvfb_path,
        "xdotool_available": xdotool_path is not None,
        "xdotool_path": xdotool_path,
        "gpu": {
            "nvidia_smi_available": nvidia_smi_path is not None,
            "nvidia_gpus": nvidia_gpus,
            "dri_devices": dri_devices,
            "vulkaninfo_available": vulkaninfo_path is not None,
        },
        "cpu_count": os.cpu_count() or 0,
        "memory": _read_meminfo_mb(),
    }


def _wait_for_path(path, timeout_s=10.0, require_non_empty=False):
    deadline = time.monotonic() + timeout_s
    while time.monotonic() < deadline:
        if os.path.exists(path):
            if not require_non_empty:
                return True
            try:
                if os.path.getsize(path) > 0:
                    return True
            except OSError:
                pass
        time.sleep(0.02)
    return False


def _run_single_seat(seat_index, display_num, width, height):
    display = f":{display_num}"
    socket_path = f"/tmp/.X11-unix/X{display_num}"
    fbdir = f"/tmp/fb_{display_num}"
    fb_path = os.path.join(fbdir, "Xvfb_screen0")
    env = os.environ.copy()
    env["DISPLAY"] = display

    xvfb_proc = None
    canvas_proc = None
    t_start = time.monotonic()
    boot_latency_ms = 0.0
    pre_hash = ""
    post_hash = ""
    rss_mb = 0.0
    pixel_delta_verified = False

    try:
        shutil.rmtree(fbdir, ignore_errors=True)
        os.makedirs(fbdir, exist_ok=True)

        xvfb_proc = subprocess.Popen(
            [
                "Xvfb",
                display,
                "-fbdir",
                fbdir,
                "-screen",
                "0",
                f"{width}x{height}x24",
                "-nolisten",
                "tcp",
                "-noreset",
            ],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )

        if not _wait_for_path(socket_path, timeout_s=10.0):
            raise RuntimeError(f"Xvfb socket did not appear for {display}")

        canvas_proc = subprocess.Popen(
            [sys.executable, "-c", CANVAS_APP_CODE, str(width), str(height)],
            env=env,
            stdout=subprocess.PIPE,
            stderr=subprocess.DEVNULL,
            text=True,
        )

        ready_line = ""
        if canvas_proc.stdout is not None:
            ready_line = canvas_proc.stdout.readline().strip()
        if ready_line != "READY":
            raise RuntimeError(f"Canvas app did not become ready on {display}")

        if not _wait_for_path(fb_path, timeout_s=5.0, require_non_empty=True):
            raise RuntimeError(f"Xvfb framebuffer missing for {display}")

        boot_latency_ms = (time.monotonic() - t_start) * 1000.0
        pre_hash = _sha256_file(fb_path)

        x1 = max(10, width // 4)
        y1 = max(10, height // 4)
        x2 = max(20, width // 2)
        y2 = max(20, height // 2)
        x3 = max(30, (width * 3) // 4)
        y3 = max(30, (height * 3) // 4)

        xdotool_cmd = [
            "xdotool",
            "mousemove", "--sync", str(x1), str(y1),
            "click", "1",
            "mousemove", "--sync", str(x2), str(y2),
            "mousedown", "1",
            "mousemove", "--sync", str(x3), str(y3),
            "mouseup", "1",
            "key", "g",
        ]
        subprocess.run(
            xdotool_cmd,
            env=env,
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
            timeout=10,
            check=False,
        )

        time.sleep(0.05)
        post_hash = _sha256_file(fb_path)
        pixel_delta_verified = bool(pre_hash and post_hash and pre_hash != post_hash)

        rss_mb = _read_proc_rss_mb(xvfb_proc.pid) + _read_proc_rss_mb(canvas_proc.pid)

    finally:
        for proc in (canvas_proc, xvfb_proc):
            if proc is not None and proc.poll() is None:
                proc.terminate()
        for proc in (canvas_proc, xvfb_proc):
            if proc is not None:
                try:
                    proc.wait(timeout=3)
                except subprocess.TimeoutExpired:
                    proc.kill()
                    try:
                        proc.wait(timeout=2)
                    except subprocess.TimeoutExpired:
                        pass
        shutil.rmtree(fbdir, ignore_errors=True)

    return {
        "seat_index": seat_index,
        "display": display,
        "pre_hash": pre_hash,
        "post_hash": post_hash,
        "pixel_delta_verified": pixel_delta_verified,
        "boot_latency_ms": round(boot_latency_ms, 2),
        "rss_mb": round(rss_mb, 2),
    }


def run_seats(count, base_display, width, height):
    seats = []
    if count > 0:
        with ThreadPoolExecutor(max_workers=count) as executor:
            futures = [
                executor.submit(_run_single_seat, i, base_display + i, width, height)
                for i in range(count)
            ]
            for fut in as_completed(futures):
                try:
                    seats.append(fut.result())
                except Exception as exc:  # noqa: BLE001 - isolate per-seat failures in batch run
                    seats.append({
                        "seat_index": -1,
                        "display": "",
                        "pre_hash": "",
                        "post_hash": "",
                        "pixel_delta_verified": False,
                        "boot_latency_ms": 0.0,
                        "rss_mb": 0.0,
                        "error": str(exc),
                    })

    seats.sort(key=lambda s: s["seat_index"])
    passed_seats = sum(1 for s in seats if s.get("pixel_delta_verified"))
    latencies = [s["boot_latency_ms"] for s in seats if s["boot_latency_ms"] > 0]
    rss_values = [s["rss_mb"] for s in seats]
    total_rss_mb = round(sum(rss_values), 2)
    per_seat_rss_mb_avg = round(total_rss_mb / count, 2) if count > 0 else 0.0
    pass_rate = round(passed_seats / count, 4) if count > 0 else 0.0

    return {
        "seat_count": count,
        "passed_seats": passed_seats,
        "pixel_delta_pass_rate": pass_rate,
        "boot_latency_p50_ms": round(_percentile(latencies, 50), 2),
        "boot_latency_p99_ms": round(_percentile(latencies, 99), 2),
        "per_seat_rss_mb_avg": per_seat_rss_mb_avg,
        "total_rss_mb": total_rss_mb,
        "gpu_probe": probe_system(),
        "input_methods_used": ["mouse_move", "mouse_click", "mouse_drag", "key_press"],
        "seats": seats,
    }


def _normalize_display(display):
    raw = str(display).strip()
    if not raw:
        raise ValueError("display must not be empty")
    num_str = raw.removeprefix(":")
    if not num_str.isdigit():
        raise ValueError(f"invalid X11 display: {display!r}")
    return f":{num_str}", int(num_str)


_BUTTON_MAP = {
    "left": "1",
    "middle": "2",
    "right": "3",
    "1": "1",
    "2": "2",
    "3": "3",
}


def build_capture_png_command(output_path):
    """Build the scrot command used to capture the live X11 root window."""
    return ["scrot", "-o", str(output_path)]


def build_xdotool_command(
    kind,
    *,
    x=None,
    y=None,
    end_x=None,
    end_y=None,
    button="left",
    delta_y=None,
    key=None,
    keys=None,
    text=None,
):
    """Build a genuine xdotool argv list for the requested input action."""
    norm_kind = str(kind or "").strip().lower()
    btn_code = _BUTTON_MAP.get(str(button or "left").strip().lower())
    if btn_code is None:
        raise ValueError(f"unsupported mouse button: {button!r}")

    cmd = ["xdotool"]

    if norm_kind in {"move", "mousemove", "mouse_move"}:
        if x is None or y is None:
            raise ValueError(f"{norm_kind} requires --x and --y")
        cmd.extend(["mousemove", "--sync", str(int(x)), str(int(y))])
        return cmd

    if norm_kind in {"click", "mouse_click", "left_click", "right_click"}:
        if norm_kind == "right_click":
            btn_code = "3"
        if x is not None and y is not None:
            cmd.extend(["mousemove", "--sync", str(int(x)), str(int(y))])
        cmd.extend(["click", btn_code])
        return cmd

    if norm_kind in {"double_click", "mouse_double_click"}:
        if x is not None and y is not None:
            cmd.extend(["mousemove", "--sync", str(int(x)), str(int(y))])
        cmd.extend(["click", "--repeat", "2", "--delay", "50", btn_code])
        return cmd

    if norm_kind in {"mousedown", "mouse_down"}:
        if x is not None and y is not None:
            cmd.extend(["mousemove", "--sync", str(int(x)), str(int(y))])
        cmd.extend(["mousedown", btn_code])
        return cmd

    if norm_kind in {"mouseup", "mouse_up"}:
        if x is not None and y is not None:
            cmd.extend(["mousemove", "--sync", str(int(x)), str(int(y))])
        cmd.extend(["mouseup", btn_code])
        return cmd

    if norm_kind in {"drag", "mouse_drag"}:
        if x is None or y is None or end_x is None or end_y is None:
            raise ValueError(f"{norm_kind} requires --x, --y, --end-x, and --end-y")
        cmd.extend([
            "mousemove", "--sync", str(int(x)), str(int(y)),
            "mousedown", btn_code,
            "mousemove", "--sync", str(int(end_x)), str(int(end_y)),
            "mouseup", btn_code,
        ])
        return cmd

    if norm_kind in {"scroll", "wheel"}:
        dy = 0 if delta_y is None else int(delta_y)
        if dy == 0:
            raise ValueError("scroll requires non-zero --delta-y")
        if x is not None and y is not None:
            cmd.extend(["mousemove", "--sync", str(int(x)), str(int(y))])
        scroll_btn = "4" if dy > 0 else "5"
        repeats = max(1, abs(dy) // 120) if abs(dy) >= 120 else max(1, abs(dy))
        cmd.extend(["click", "--repeat", str(repeats), scroll_btn])
        return cmd

    if norm_kind in {"key", "key_press", "hotkey", "chord"}:
        if keys:
            if isinstance(keys, str):
                parts = [part.strip() for part in keys.split(",") if part.strip()]
            else:
                parts = [str(part).strip() for part in keys if str(part).strip()]
            if not parts:
                raise ValueError(f"{norm_kind} requires non-empty --keys or --key")
            cmd.extend(["key", "+".join(parts)])
            return cmd
        if not key:
            raise ValueError(f"{norm_kind} requires --key or --keys")
        cmd.extend(["key", str(key)])
        return cmd

    if norm_kind in {"type", "text", "key_type"}:
        if text is None:
            raise ValueError(f"{norm_kind} requires --text")
        cmd.extend(["type", "--delay", "12", "--", str(text)])
        return cmd

    raise ValueError(f"unsupported input kind: {kind!r}")


def _capture_fallback_pillow(display, output_path):
    try:
        from PIL import ImageGrab  # type: ignore[import-not-found]
    except ImportError:
        return False, "pillow_unavailable"
    try:
        image = ImageGrab.grab(xdisplay=display)
        image.save(output_path, format="PNG")
    except (OSError, ValueError, RuntimeError) as exc:
        return False, f"pillow_failed:{exc}"
    return True, "pillow_imagegrab"


def _capture_fallback_xwd_pillow(display_num, output_path):
    fb_path = f"/tmp/fb_{display_num}/Xvfb_screen0"
    if not os.path.exists(fb_path):
        return False, "fb_missing"
    try:
        from PIL import Image  # type: ignore[import-not-found]
    except ImportError:
        return False, "pillow_unavailable"
    try:
        with open(fb_path, "rb") as fh:
            data = fh.read()
        if len(data) < 100:
            return False, "fb_too_small"
        header_size, file_version, _pixmap_format, pixmap_depth, width, height = struct.unpack(
            ">6I", data[:24]
        )
        if file_version != 7 or width <= 0 or height <= 0:
            return False, "fb_invalid_header"
        ncolors = struct.unpack(">I", data[76:80])[0]
        pixel_offset = header_size + ncolors * 12
        bpl = struct.unpack(">I", data[48:52])[0]
        raw_pixels = data[pixel_offset:]
        mode = "RGBX" if pixmap_depth >= 24 else "RGB"
        img = Image.frombytes("RGB", (width, height), raw_pixels, "raw", "BGRX" if mode == "RGBX" else "RGB", bpl, 1)
        img.save(output_path, format="PNG")
    except (OSError, ValueError, struct.error, RuntimeError) as exc:
        return False, f"xwd_failed:{exc}"
    return True, "xvfb_raw_fb"


def capture_png(display, out_path=None, include_base64=False):
    """Capture live X11 screen pixels to PNG via scrot with Pillow/raw-fb fallback."""
    norm_display, display_num = _normalize_display(display)
    env = os.environ.copy()
    env["DISPLAY"] = norm_display

    temp_path = None
    target_path = out_path
    if not target_path:
        fd, temp_path = tempfile.mkstemp(prefix="ghost_seat_", suffix=".png")
        os.close(fd)
        target_path = temp_path

    capture_method = ""
    error_detail = ""
    try:
        scrot_cmd = build_capture_png_command(target_path)
        scrot_ok = False
        try:
            proc = subprocess.run(
                scrot_cmd,
                env=env,
                stdout=subprocess.DEVNULL,
                stderr=subprocess.PIPE,
                text=True,
                timeout=10,
                check=False,
            )
            if proc.returncode == 0 and os.path.exists(target_path) and os.path.getsize(target_path) > 0:
                scrot_ok = True
                capture_method = "scrot"
            else:
                error_detail = (proc.stderr or "").strip() or f"scrot_rc_{proc.returncode}"
        except (OSError, subprocess.SubprocessError) as exc:
            error_detail = f"scrot_error:{exc}"

        if not scrot_ok:
            fb_ok, fb_detail = _capture_fallback_xwd_pillow(display_num, target_path)
            if fb_ok and os.path.exists(target_path) and os.path.getsize(target_path) > 0:
                capture_method = fb_detail
            else:
                pil_ok, pil_detail = _capture_fallback_pillow(norm_display, target_path)
                if pil_ok and os.path.exists(target_path) and os.path.getsize(target_path) > 0:
                    capture_method = pil_detail
                else:
                    return {
                        "ok": False,
                        "display": norm_display,
                        "bytes": 0,
                        "error": f"{error_detail}; {fb_detail}; {pil_detail}",
                    }

        with open(target_path, "rb") as fh:
            png_bytes = fh.read()

        payload = {
            "ok": True,
            "display": norm_display,
            "bytes": len(png_bytes),
            "capture_method": capture_method,
        }
        if out_path:
            payload["out"] = out_path
        if include_base64 or not out_path:
            payload["png_base64"] = base64.b64encode(png_bytes).decode("ascii")
        return payload
    finally:
        if temp_path and os.path.exists(temp_path):
            try:
                os.unlink(temp_path)
            except OSError:
                pass


def send_input(
    display,
    kind,
    *,
    x=None,
    y=None,
    end_x=None,
    end_y=None,
    button="left",
    delta_y=None,
    key=None,
    keys=None,
    text=None,
):
    """Execute a genuine xdotool hardware-input command against the X11 display."""
    norm_display, _ = _normalize_display(display)
    cmd = build_xdotool_command(
        kind,
        x=x,
        y=y,
        end_x=end_x,
        end_y=end_y,
        button=button,
        delta_y=delta_y,
        key=key,
        keys=keys,
        text=text,
    )
    env = os.environ.copy()
    env["DISPLAY"] = norm_display
    try:
        proc = subprocess.run(
            cmd,
            env=env,
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
    except (OSError, subprocess.SubprocessError) as exc:
        return {
            "ok": False,
            "display": norm_display,
            "kind": kind,
            "command": cmd,
            "returncode": -1,
            "hardware_path": "x11_xdotool",
            "error": str(exc),
        }

    result = {
        "ok": proc.returncode == 0,
        "display": norm_display,
        "kind": kind,
        "command": cmd,
        "returncode": proc.returncode,
        "hardware_path": "x11_xdotool",
    }
    if proc.stderr and proc.stderr.strip():
        result["stderr"] = proc.stderr.strip()
    return result


def serve_seat(display, width, height):
    """Launch Xvfb on the requested display, announce readiness, and wait for termination."""
    norm_display, display_num = _normalize_display(display)
    socket_path = f"/tmp/.X11-unix/X{display_num}"
    stop_flag = {"stopping": False}

    def _handle_stop(_signum, _frame):
        stop_flag["stopping"] = True

    signal.signal(signal.SIGTERM, _handle_stop)
    signal.signal(signal.SIGINT, _handle_stop)

    xvfb_cmd = [
        "Xvfb",
        norm_display,
        "-screen",
        "0",
        f"{int(width)}x{int(height)}x24",
        "-nolisten",
        "tcp",
        "-noreset",
    ]
    xvfb_proc = subprocess.Popen(
        xvfb_cmd,
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    try:
        if not _wait_for_path(socket_path, timeout_s=10.0):
            raise RuntimeError(f"Xvfb socket did not appear for {norm_display}")
        print(
            json.dumps({
                "ok": True,
                "display": norm_display,
                "width": int(width),
                "height": int(height),
                "socket_path": socket_path,
                "pid": xvfb_proc.pid,
            }),
            flush=True,
        )
        while not stop_flag["stopping"]:
            if xvfb_proc.poll() is not None:
                return xvfb_proc.returncode or 1
            time.sleep(0.1)
    finally:
        if xvfb_proc.poll() is None:
            xvfb_proc.terminate()
            try:
                xvfb_proc.wait(timeout=5)
            except subprocess.TimeoutExpired:
                xvfb_proc.kill()
                try:
                    xvfb_proc.wait(timeout=2)
                except subprocess.TimeoutExpired:
                    pass
    return 0


def main():
    parser = argparse.ArgumentParser(description="Ghost Seat Xvfb + xdotool controller")
    subparsers = parser.add_subparsers(dest="command", required=True)

    probe_parser = subparsers.add_parser("probe", help="Probe Xvfb, xdotool, GPU, CPU/RAM")
    probe_parser.add_argument("--json", action="store_true", help="Output JSON")

    run_parser = subparsers.add_parser("run-seats", help="Boot and verify concurrent Xvfb seats")
    run_parser.add_argument("--count", type=int, required=True, help="Number of concurrent seats")
    run_parser.add_argument("--base-display", type=int, default=100, help="Base X11 display number")
    run_parser.add_argument("--width", type=int, default=320, help="Screen width")
    run_parser.add_argument("--height", type=int, default=240, help="Screen height")
    run_parser.add_argument("--json", action="store_true", help="Output JSON")

    serve_parser = subparsers.add_parser("serve-seat", help="Serve a live Xvfb display until signaled")
    serve_parser.add_argument("--display", default="100", help="X11 display number or :N")
    serve_parser.add_argument("--width", type=int, default=800, help="Screen width")
    serve_parser.add_argument("--height", type=int, default=540, help="Screen height")

    capture_parser = subparsers.add_parser("capture-png", help="Capture live X11 screen pixels as PNG")
    capture_parser.add_argument("--display", required=True, help="X11 display number or :N")
    capture_parser.add_argument("--out", default=None, help="Output PNG path")
    capture_parser.add_argument("--base64", action="store_true", help="Include base64-encoded PNG in JSON")

    input_parser = subparsers.add_parser("send-input", help="Send genuine xdotool input to an X11 display")
    input_parser.add_argument("--display", required=True, help="X11 display number or :N")
    input_parser.add_argument("--kind", required=True, help="Input action kind")
    input_parser.add_argument("--x", type=int, default=None, help="Target X coordinate")
    input_parser.add_argument("--y", type=int, default=None, help="Target Y coordinate")
    input_parser.add_argument("--end-x", type=int, default=None, help="Drag end X coordinate")
    input_parser.add_argument("--end-y", type=int, default=None, help="Drag end Y coordinate")
    input_parser.add_argument("--button", default="left", choices=("left", "right", "middle"), help="Mouse button")
    input_parser.add_argument("--delta-y", type=int, default=None, help="Scroll delta Y")
    input_parser.add_argument("--key", default=None, help="Keysym for key action")
    input_parser.add_argument("--keys", default=None, help="Comma-separated keysyms for chord/hotkey")
    input_parser.add_argument("--text", default=None, help="Text string for type action")

    args = parser.parse_args()

    if args.command == "probe":
        result = probe_system()
        print(json.dumps(result, indent=2))
    elif args.command == "run-seats":
        result = run_seats(args.count, args.base_display, args.width, args.height)
        print(json.dumps(result, indent=2))
    elif args.command == "serve-seat":
        sys.exit(serve_seat(args.display, args.width, args.height))
    elif args.command == "capture-png":
        result = capture_png(args.display, out_path=args.out, include_base64=args.base64)
        print(json.dumps(result))
        if not result.get("ok"):
            sys.exit(1)
    elif args.command == "send-input":
        result = send_input(
            args.display,
            args.kind,
            x=args.x,
            y=args.y,
            end_x=args.end_x,
            end_y=args.end_y,
            button=args.button,
            delta_y=args.delta_y,
            key=args.key,
            keys=args.keys,
            text=args.text,
        )
        print(json.dumps(result))
        if not result.get("ok"):
            sys.exit(1)


if __name__ == "__main__":
    main()
