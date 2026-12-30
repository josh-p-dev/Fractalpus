#!/usr/bin/env python3
"""Isolated Xvfb + XTest/xdotool hardware-input seat controller."""

import argparse
from concurrent.futures import ThreadPoolExecutor, as_completed
import hashlib
import json
import os
import shutil
import subprocess
import sys
import time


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
                except Exception as exc:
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

    args = parser.parse_args()

    if args.command == "probe":
        result = probe_system()
        print(json.dumps(result, indent=2))
    elif args.command == "run-seats":
        result = run_seats(args.count, args.base_display, args.width, args.height)
        print(json.dumps(result, indent=2))


if __name__ == "__main__":
    main()
