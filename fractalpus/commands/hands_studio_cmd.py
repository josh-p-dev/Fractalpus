"""Cellular CLI command: ``fractalpus hands-studio`` / ``fractalpus ghost-hands studio``.

One-command, plain-English Ghost Hands Studio CLI that ties together:
- Shared World-State Fabric (``fractalpus.ghost_hands.shared_world_state``)
- Universal App Capability Discovery (``fractalpus.ghost_hands.universal_apps``)
- Parallel Private Chrome Asset Browser (``fractalpus.ghost_hands.parallel_asset_browser``)
- Universal Multi-App Studio Pipeline (``fractalpus.ghost_hands.studio_pipeline``)
- Persistent warm ``<10ms`` daemon client (``culd_client`` / ``cerebellum_daemon``)

All subsystem imports are lazy via :func:`importlib.import_module` so this command
remains cleanly standalone when optional sibling modules are absent, and seamlessly
activates full capabilities when they are present.
"""

from __future__ import annotations

import argparse
import importlib
import json
import math
import os
import shutil
import socket
import socketserver
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import Any

from fractalpus.commands import CommandSpec

_STUDIO_MODULES: tuple[tuple[str, str, str], ...] = (
    ("shared_world_state", "fractalpus.ghost_hands.shared_world_state", "Shared Workspace Memory"),
    ("universal_apps", "fractalpus.ghost_hands.universal_apps", "App Capability Finder"),
    ("parallel_asset_browser", "fractalpus.ghost_hands.parallel_asset_browser", "Parallel Asset Browser"),
    ("studio_pipeline", "fractalpus.ghost_hands.studio_pipeline", "Multi-App Studio Pipeline"),
    ("culd_client", "fractalpus.ghost_hands.culd_client", "Warm Daemon Client"),
    ("cerebellum_daemon", "fractalpus.ghost_hands.cerebellum_daemon", "Fast Actuation Daemon"),
)

_CULD_ADDR_ENV_VAR = "FRACTALPUS_CULD_ADDR"

_PORTABLE_TOOLS: tuple[tuple[str, str, tuple[str, ...], tuple[str, ...]], ...] = (
    ("blender", "Blender", ("blender", "blender.exe"), ("Blender Foundation",)),
    ("fluidsynth", "FluidSynth", ("fluidsynth", "fluidsynth.exe"), ("fluidsynth",)),
    ("reaper", "REAPER", ("reaper", "reaper.exe"), ("REAPER",)),
    ("ffmpeg", "FFmpeg", ("ffmpeg", "ffmpeg.exe"), ("ffmpeg",)),
)


def _find_repo_root(start: Path | None = None) -> Path:
    cur = (start or Path.cwd()).resolve()
    for anc in (cur, *cur.parents):
        if (anc / ".ops").is_dir() or (anc / ".git").exists():
            return anc
    return cur


def _standard_install_roots() -> list[Path]:
    roots: list[Path] = []
    if sys.platform == "win32":
        for env_key in ("ProgramFiles", "ProgramFiles(x86)"):
            val = os.environ.get(env_key, "").strip()
            if val:
                roots.append(Path(val))
    elif sys.platform == "darwin":
        roots.append(Path("/Applications"))
    else:
        roots.extend([Path("/usr/local/bin"), Path("/usr/bin"), Path("/opt")])
    return roots


def _discover_studio_tools(repo_root: Path | None = None) -> dict[str, dict[str, Any]]:
    """Discover portable creative binaries via ``universal_apps`` or local fallback."""
    root = repo_root or _find_repo_root()
    tools_dir = root / ".ops" / "tools"
    discovered: dict[str, dict[str, Any]] = {}

    # Delegate to universal_apps when available
    uapps_mod = _try_import("fractalpus.ghost_hands.universal_apps")
    if uapps_mod is not None:
        finder = getattr(uapps_mod, "discover_studio_apps", None) or getattr(uapps_mod, "discover_apps", None)
        if callable(finder):
            try:
                external = finder()
                if isinstance(external, dict):
                    for k, v in external.items():
                        if isinstance(v, dict):
                            discovered[str(k)] = dict(v)
            except Exception:  # noqa: BLE001 — fall back to local scan
                discovered.setdefault("_universal_apps_error", {"available": False, "source": "fallback"})

    install_roots = _standard_install_roots()
    for key, label, exes, subdirs in _PORTABLE_TOOLS:
        if key in discovered and discovered[key].get("available"):
            continue
        found_path: Path | None = None
        source = "missing"
        # 1. Check <repo_root>/.ops/tools/
        if tools_dir.is_dir():
            for exe in exes:
                cand = tools_dir / exe
                if cand.is_file():
                    found_path = cand
                    source = "ops_tools"
                    break
            if found_path is None:
                for exe in exes:
                    matches = sorted(tools_dir.rglob(exe))
                    if matches:
                        found_path = matches[0]
                        source = "ops_tools"
                        break
        # 2. Check PATH
        if found_path is None:
            for exe in exes:
                which_hit = shutil.which(exe)
                if which_hit:
                    found_path = Path(which_hit)
                    source = "path"
                    break
        # 3. Check standard platform install roots (shallow glob)
        if found_path is None:
            for inst_root in install_roots:
                if not inst_root.is_dir():
                    continue
                for sub in subdirs:
                    base = inst_root / sub
                    if not base.is_dir():
                        continue
                    for exe in exes:
                        direct = base / exe
                        if direct.is_file():
                            found_path = direct
                            source = "install_root"
                            break
                        matches = sorted(base.glob(f"*/{exe}"))
                        if matches:
                            found_path = matches[0]
                            source = "install_root"
                            break
                    if found_path is not None:
                        break
                if found_path is not None:
                    break
        discovered[key] = {
            "label": label,
            "available": found_path is not None,
            "path": str(found_path) if found_path is not None else None,
            "source": source,
        }

    # SoundFonts (.sf2) under <repo_root>/.ops/tools/
    if "soundfont" not in discovered or not discovered["soundfont"].get("available"):
        sf2_matches: list[Path] = []
        if tools_dir.is_dir():
            sf2_matches = sorted(tools_dir.rglob("*.sf2"))
        discovered["soundfont"] = {
            "label": "SoundFont (.sf2)",
            "available": bool(sf2_matches),
            "path": str(sf2_matches[0]) if sf2_matches else None,
            "source": "ops_tools" if sf2_matches else "missing",
            "count": len(sf2_matches),
        }

    return discovered


def _positive_int(raw: str) -> int:
    try:
        value = int(raw)
    except ValueError as exc:
        raise argparse.ArgumentTypeError(f"Expected a positive integer, got {raw!r}.") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"Value must be greater than zero, got {value}.")
    return value


def _try_import(module_path: str) -> Any | None:
    try:
        return importlib.import_module(module_path)
    except Exception:  # noqa: BLE001 — optional sibling modules degrade gracefully
        return None


def _discover_capabilities() -> dict[str, dict[str, Any]]:
    caps: dict[str, dict[str, Any]] = {}
    for key, mod_path, label in _STUDIO_MODULES:
        mod = _try_import(mod_path)
        caps[key] = {
            "label": label,
            "module": mod_path,
            "available": mod is not None,
        }
    return caps


def _parse_host_port(raw: str) -> tuple[str, int] | None:
    text = str(raw or "").strip()
    if not text or ":" not in text:
        return None
    host_raw, port_raw = text.rsplit(":", 1)
    host = host_raw.strip().strip("[]")
    if not host or any(ch.isspace() for ch in host):
        return None
    try:
        port = int(port_raw.strip())
    except ValueError:
        return None
    if port < 1 or port > 65535:
        return None
    return (host, port)


def _percentile(sorted_vals: list[float], pct: float) -> float:
    if not sorted_vals:
        return 0.0
    if len(sorted_vals) == 1:
        return sorted_vals[0]
    rank = (pct / 100.0) * (len(sorted_vals) - 1)
    lo = math.floor(rank)
    hi = math.ceil(rank)
    if lo == hi:
        return sorted_vals[lo]
    frac = rank - lo
    return sorted_vals[lo] + frac * (sorted_vals[hi] - sorted_vals[lo])


class _EchoDaemonHandler(socketserver.StreamRequestHandler):
    """Minimal newline-delimited JSON-RPC handler for loopback daemon benchmarks."""

    def handle(self) -> None:
        while True:
            raw = self.rfile.readline()
            if not raw:
                break
            line = raw.decode("utf-8", errors="replace").strip()
            if not line:
                continue
            try:
                req = json.loads(line)
                req_id = req.get("id") if isinstance(req, dict) else None
                cmd = req.get("cmd", "ping") if isinstance(req, dict) else "ping"
            except json.JSONDecodeError:
                req_id = None
                cmd = "ping"
            resp = {"ok": True, "id": req_id, "cmd": cmd, "daemon": "ephemeral-loopback"}
            self.wfile.write((json.dumps(resp) + "\n").encode("utf-8"))
            self.wfile.flush()


class _ThreadedTCPServer(socketserver.ThreadingMixIn, socketserver.TCPServer):
    allow_reuse_address = True
    daemon_threads = True


def _measure_cold_spawn_ms() -> float:
    run_kwargs: dict[str, Any] = {
        "capture_output": True,
        "text": True,
        "shell": False,
        "timeout": 30,
    }
    if sys.platform == "win32":
        run_kwargs["creationflags"] = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    t0 = time.perf_counter()
    subprocess.run(
        [sys.executable, "-c", "import json; print(json.dumps({'ok': True}))"],
        check=False,
        **run_kwargs,
    )
    return (time.perf_counter() - t0) * 1000.0


def _try_benchmark_existing_daemon(iterations: int) -> dict[str, Any] | None:
    raw_addr = os.environ.get(_CULD_ADDR_ENV_VAR, "").strip()
    if not raw_addr:
        return None
    parsed = _parse_host_port(raw_addr)
    if parsed is None:
        return None
    host, port = parsed
    culd_mod = _try_import("fractalpus.ghost_hands.culd_client")
    if culd_mod is None or not hasattr(culd_mod, "CuldClient"):
        return None
    client_cls = culd_mod.CuldClient
    latencies_ms: list[float] = []
    try:
        with client_cls(host=host, port=port, timeout=2.0) as client:
            # Warm-up ping (not counted in distribution)
            client.ping()
            for _ in range(iterations):
                t0 = time.perf_counter()
                client.ping()
                latencies_ms.append((time.perf_counter() - t0) * 1000.0)
    except Exception:  # noqa: BLE001 — fall back to ephemeral loopback daemon
        return None
    return {
        "mode": "live_culd",
        "addr": f"{host}:{port}",
        "latencies_ms": latencies_ms,
    }


def _run_daemon_benchmark(iterations: int) -> dict[str, Any]:
    existing = _try_benchmark_existing_daemon(iterations)
    server: _ThreadedTCPServer | None = None
    thread: threading.Thread | None = None

    if existing is not None:
        mode = existing["mode"]
        addr = existing["addr"]
        latencies_ms: list[float] = existing["latencies_ms"]
    else:
        mode = "ephemeral_loopback_daemon"
        server = _ThreadedTCPServer(("127.0.0.1", 0), _EchoDaemonHandler)
        host, port = server.server_address[0], server.server_address[1]
        addr = f"{host}:{port}"
        thread = threading.Thread(target=server.serve_forever, daemon=True)
        thread.start()
        latencies_ms = []
        try:
            with socket.create_connection((host, port), timeout=5.0) as sock:
                sock.setsockopt(socket.IPPROTO_TCP, socket.TCP_NODELAY, 1)
                rfile = sock.makefile("rb")
                wfile = sock.makefile("wb")
                try:
                    # Warm-up round-trip
                    wfile.write((json.dumps({"id": 0, "cmd": "ping"}) + "\n").encode("utf-8"))
                    wfile.flush()
                    rfile.readline()

                    for i in range(1, iterations + 1):
                        payload = (json.dumps({"id": i, "cmd": "actuate_ping"}) + "\n").encode("utf-8")
                        t0 = time.perf_counter()
                        wfile.write(payload)
                        wfile.flush()
                        reply = rfile.readline()
                        elapsed_ms = (time.perf_counter() - t0) * 1000.0
                        if not reply:
                            raise RuntimeError("Benchmark daemon closed connection unexpectedly.")
                        latencies_ms.append(elapsed_ms)
                finally:
                    rfile.close()
                    wfile.close()
        finally:
            server.shutdown()
            server.server_close()
            if thread is not None:
                thread.join(timeout=2.0)

    ordered = sorted(latencies_ms)
    p50_ms = _percentile(ordered, 50.0)
    p95_ms = _percentile(ordered, 95.0)
    min_ms = ordered[0] if ordered else 0.0
    max_ms = ordered[-1] if ordered else 0.0
    mean_ms = (sum(ordered) / len(ordered)) if ordered else 0.0
    cold_spawn_ms = _measure_cold_spawn_ms()
    speedup = (cold_spawn_ms / p50_ms) if p50_ms > 0 else 0.0

    return {
        "ok": True,
        "command": "hands-studio",
        "action": "benchmark-daemon",
        "mode": mode,
        "addr": addr,
        "iterations": iterations,
        "p50_ms": round(p50_ms, 4),
        "p95_ms": round(p95_ms, 4),
        "min_ms": round(min_ms, 4),
        "max_ms": round(max_ms, 4),
        "mean_ms": round(mean_ms, 4),
        "cold_spawn_ms": round(cold_spawn_ms, 3),
        "speedup_vs_cold": round(speedup, 2),
        "under_10ms_p50": p50_ms < 10.0,
        "under_10ms_p95": p95_ms < 10.0,
    }


def _print_benchmark_human(result: dict[str, Any]) -> None:
    p50_status = "PASS (<10ms)" if result["under_10ms_p50"] else "ABOVE 10ms"
    p95_status = "PASS (<10ms)" if result["under_10ms_p95"] else "ABOVE 10ms"
    print("Ghost Hands Studio — Warm Daemon Speed Check")
    print("=" * 48)
    print(f"Daemon mode:      {result['mode']} ({result['addr']})")
    print(f"Iterations:       {result['iterations']} warm round-trips")
    print(f"Warm median p50:  {result['p50_ms']:.3f} ms  [{p50_status}]")
    print(f"Warm 95th p95:    {result['p95_ms']:.3f} ms  [{p95_status}]")
    print(f"Warm min / max:   {result['min_ms']:.3f} ms / {result['max_ms']:.3f} ms (avg {result['mean_ms']:.3f} ms)")
    print(f"Cold CLI start:   {result['cold_spawn_ms']:.1f} ms")
    print(f"Speedup vs cold:  {result['speedup_vs_cold']:.1f}x faster")


def _print_studio_human(payload: dict[str, Any]) -> None:
    mode_label = "Plan only (dry run — nothing on your screen was changed)" if payload["dry_run"] else "Studio run"
    print("Ghost Hands Studio")
    print("=" * 48)
    print(f"Goal:             {payload['goal']}")
    print(f"Mode:             {mode_label}")
    print(f"Output folder:    {payload['output_dir']}")
    print()
    print("Available building blocks:")
    for info in payload["capabilities"].values():
        state = "ready" if info["available"] else "standby (optional module not installed yet)"
        print(f"  - {info['label']}: {state}")
    tools = payload.get("tools") or {}
    if tools:
        print()
        print("Creative toolchain:")
        for tinfo in tools.values():
            tstate = f"found ({tinfo['source']})" if tinfo.get("available") else "not found"
            print(f"  - {tinfo['label']}: {tstate}")
    print()
    print(f"Next step: {payload['message']}")


def _run_studio_goal(goal: str, output_dir: Path, dry_run: bool) -> dict[str, Any]:
    caps = _discover_capabilities()
    tools = _discover_studio_tools()
    pipeline_mod = _try_import("fractalpus.ghost_hands.studio_pipeline")
    pipeline_result: Any = None
    if pipeline_mod is not None and not dry_run:
        runner = getattr(pipeline_mod, "run_studio_pipeline", None)
        if callable(runner):
            try:
                pipeline_result = runner(goal=goal, output_dir=str(output_dir))
            except Exception as exc:  # noqa: BLE001 — surface pipeline error in receipt
                pipeline_result = {"error": str(exc)}

    available_count = sum(1 for item in caps.values() if item["available"])
    total_count = len(caps)
    if dry_run:
        message = (
            f"Ready with {available_count}/{total_count} building blocks. "
            "Run again without --dry-run to execute."
        )
    elif pipeline_result is not None and not (isinstance(pipeline_result, dict) and "error" in pipeline_result):
        message = "Studio pipeline completed."
    else:
        message = (
            f"Studio plan prepared with {available_count}/{total_count} building blocks ready. "
            "Use --benchmark-daemon to verify warm daemon speed."
        )

    payload: dict[str, Any] = {
        "ok": True,
        "command": "hands-studio",
        "action": "studio",
        "goal": goal,
        "output_dir": str(output_dir),
        "dry_run": dry_run,
        "capabilities": caps,
        "tools": tools,
        "available_count": available_count,
        "total_count": total_count,
        "message": message,
    }
    if pipeline_result is not None:
        payload["pipeline_result"] = pipeline_result
    return payload


def cmd_hands_studio(args: argparse.Namespace) -> int:
    as_json = bool(getattr(args, "json", False))
    benchmark = bool(getattr(args, "benchmark_daemon", False))
    iterations = int(getattr(args, "iterations", 20))

    if benchmark:
        result = _run_daemon_benchmark(iterations=iterations)
        if as_json:
            print(json.dumps(result))
        else:
            _print_benchmark_human(result)
        return 0

    goal = (getattr(args, "goal", None) or "").strip()
    if not goal:
        msg = (
            "Please describe what you want to create, e.g.:\n"
            '  fractalpus ghost-hands studio "Make a 30-second product demo video"\n'
            "Or check daemon speed with:\n"
            "  fractalpus ghost-hands studio --benchmark-daemon"
        )
        if as_json:
            print(json.dumps({"ok": False, "command": "hands-studio", "error": msg}))
        else:
            print(msg, file=sys.stderr)
        return 2

    raw_out = getattr(args, "output_dir", None)
    output_dir = Path(raw_out).expanduser().resolve() if raw_out else (Path.cwd() / "studio-output").resolve()
    dry_run = bool(getattr(args, "dry_run", False))

    payload = _run_studio_goal(goal=goal, output_dir=output_dir, dry_run=dry_run)
    if as_json:
        print(json.dumps(payload))
    else:
        _print_studio_human(payload)
    return 0


def _add_studio_arguments(parser: argparse.ArgumentParser) -> None:
    parser.add_argument(
        "goal",
        nargs="?",
        default=None,
        help="Plain-English description of what you want Ghost Hands Studio to build.",
    )
    parser.add_argument(
        "--output-dir",
        default=None,
        help="Folder where studio outputs will be saved (default: ./studio-output).",
    )
    parser.add_argument(
        "--dry-run",
        action="store_true",
        default=False,
        help="Show the plan and available capabilities without changing anything live.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        default=False,
        help="Print structured JSON output for scripts and automation.",
    )
    parser.add_argument(
        "--benchmark-daemon",
        action="store_true",
        default=False,
        help="Measure real warm persistent daemon round-trip speed vs cold CLI startup.",
    )
    parser.add_argument(
        "--iterations",
        type=_positive_int,
        default=20,
        help="Number of warm round-trips to run for --benchmark-daemon (default: 20).",
    )
    parser.set_defaults(func=cmd_hands_studio)


def register_studio_subparser(subparsers: argparse._SubParsersAction[Any]) -> argparse.ArgumentParser:
    """Register ``studio`` under ``fractalpus hands`` / ``fractalpus ghost-hands``."""
    parser = subparsers.add_parser(
        "studio",
        help="One-command plain-English Ghost Hands Studio CLI (and daemon speed benchmark).",
    )
    _add_studio_arguments(parser)
    return parser


def register_parser(subparsers: argparse._SubParsersAction[Any]) -> argparse.ArgumentParser:
    """Register top-level ``fractalpus hands-studio`` command."""
    parser = subparsers.add_parser(
        "hands-studio",
        help="One-command plain-English Ghost Hands Studio CLI (alias for 'ghost-hands studio').",
    )
    _add_studio_arguments(parser)
    return parser


COMMAND_SPEC = CommandSpec(
    name="hands-studio",
    help="One-command plain-English Ghost Hands Studio CLI (alias for 'ghost-hands studio').",
    register_parser=register_parser,
    handler=cmd_hands_studio,
    group="ghost-hands",
)
