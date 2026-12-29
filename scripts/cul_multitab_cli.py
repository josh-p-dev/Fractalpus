#!/usr/bin/env python3
"""Single runnable multi-tab / multi-window concurrency CLI for Fractalpus Ghost Hands.

Wraps the Ghost Hands multi-tab, WebRAG, and R7 Dad-Proof report stack behind one CLI:
- ``run``: Run N parallel isolated research/QA lanes via ``cul_web_rag``
  (``cul_research_scout`` -> ``cul_jev_parser``) with wall-clock speedup
  measurement, ``focus_stolen`` verification, and char/token compression stats.
- ``review-ux``: Build a self-contained R7 UX review report for a URL.
- ``check-frames``: Build a self-contained R7 report over captured frame images.
- ``compare``: Build a self-contained R7 A/B comparison report.
- ``digest``: Build a self-contained R7 multi-tab research digest report.
- ``web-swarm``: Run concurrent tabs dynamically via ``fractalpus.ghost_hands.web_swarm``.
- ``attach-browser``: Discover and attach to a user browser via CDP, or print launch hints.
- ``bench-cdp``: Lazy-load and delegate to ``benchmarks/cul/cul_cdp_multitab_bench.py``.
- ``bench-hwnd``: Lazy-load and delegate to ``benchmarks/cul/cul_hwnd_scaling_bench.py``.

Zero ``sys.path`` mutations; sibling scripts load via ``_sibling_loader``.
Benchmark scripts under ``benchmarks/cul/`` are loaded strictly on demand so
importing this module never fails when benchmarks are absent.
"""

from __future__ import annotations

import argparse
from collections.abc import Callable, Mapping, Sequence
from concurrent.futures import ThreadPoolExecutor, wait
from dataclasses import dataclass
import importlib.util
import inspect
import json
from pathlib import Path
import sys
import time
from types import ModuleType
from typing import Any

from fractalpus.ghost_hands.web_swarm import (
    TabActionStep,
    TabTaskSpec,
    WebSwarmOrchestrator,
    render_web_swarm_markdown,
)

try:
    from fractalpus.ghost_hands.real_browser_bridge import (
        DEFAULT_SWARM_TAB_GROUP_COLOR,
        DEFAULT_SWARM_TAB_GROUP_NAME,
        attach_user_browser,
        discover_local_cdp_endpoints,
        generate_user_cdp_launch_hint,
        redact_cdp_tokens,
    )
except ImportError:
    DEFAULT_SWARM_TAB_GROUP_COLOR = "purple"
    DEFAULT_SWARM_TAB_GROUP_NAME = "Fractalpus Swarm"
    attach_user_browser = None  # type: ignore[assignment]
    discover_local_cdp_endpoints = None  # type: ignore[assignment]
    generate_user_cdp_launch_hint = None  # type: ignore[assignment]
    import re as _re_redact

    def redact_cdp_tokens(text: str) -> str:  # type: ignore[misc]
        return _re_redact.sub(
            r"(/devtools/(?:browser|page|target)/)[^\s\"'/]+",
            r"\1<redacted>",
            str(text),
        )

try:
    from scripts._sibling_loader import load_sibling_module
except ImportError:
    try:
        from _sibling_loader import load_sibling_module  # type: ignore[no-redef]
    except ImportError:
        _loader_path = Path(__file__).resolve().parent / "_sibling_loader.py"
        _loader_spec = importlib.util.spec_from_file_location("_sibling_loader", _loader_path)
        if _loader_spec is None or _loader_spec.loader is None:
            raise ImportError(f"Could not load _sibling_loader from {_loader_path}")
        _loader_mod = importlib.util.module_from_spec(_loader_spec)
        _loader_spec.loader.exec_module(_loader_mod)
        load_sibling_module = _loader_mod.load_sibling_module

_SCRIPTS_DIR = Path(__file__).resolve().parent
REPO_ROOT = _SCRIPTS_DIR.parent
_BENCHMARKS_DIR = REPO_ROOT / "benchmarks" / "cul"

_web_rag = load_sibling_module("cul_web_rag", base_dir=_SCRIPTS_DIR)


def _load_benchmark_module(name: str) -> ModuleType:
    """Lazy-load a benchmark script from ``benchmarks/cul/<name>.py``."""
    target = _BENCHMARKS_DIR / f"{name}.py"
    if not target.is_file():
        raise FileNotFoundError(
            f"Benchmark module '{name}' not found at {target}. "
            "Ensure benchmarks/cul/ scripts are present before running benchmark subcommands."
        )
    spec = importlib.util.spec_from_file_location(f"_cul_bench_{name}", target)
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Could not create module spec for benchmark '{name}' at {target}")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except Exception as exc:
        raise RuntimeError(f"Failed to load benchmark '{name}' from {target}: {exc}") from exc
    return module


def _load_r7_reports() -> ModuleType:
    """Lazy-load ``scripts/cul_r7_reports.py`` when R7 subcommands run."""
    return load_sibling_module("cul_r7_reports", base_dir=_SCRIPTS_DIR)


@dataclass(frozen=True)
class LaneSpec:
    """Specification for one isolated multi-tab research/QA lane."""

    lane_id: str
    query: str
    urls: list[str]
    scout_mode: str = "auto"
    jev_live: bool | None = None
    min_score: float = 0.25


def _default_focus_probe() -> int:
    """Return the current Win32 foreground HWND as an int, or 0 on non-Windows."""
    if sys.platform != "win32":
        return 0
    try:
        import ctypes

        hwnd = ctypes.windll.user32.GetForegroundWindow()
        return int(hwnd) if hwnd else 0
    except Exception:
        return 0


def _runner_accepts_no_cache(runner: Callable[..., Any]) -> bool:
    """Return True if ``runner`` accepts a ``no_cache`` keyword argument."""
    try:
        sig = inspect.signature(runner)
    except (TypeError, ValueError):
        return False
    for param in sig.parameters.values():
        if param.name == "no_cache" and param.kind in (
            inspect.Parameter.POSITIONAL_OR_KEYWORD,
            inspect.Parameter.KEYWORD_ONLY,
        ):
            return True
        if param.kind is inspect.Parameter.VAR_KEYWORD:
            return True
    return False


def parse_lane_spec_arg(
    raw: str,
    index: int,
    *,
    scout_mode: str = "auto",
    jev_live: bool | None = None,
    min_score: float = 0.25,
) -> LaneSpec:
    """Parse ``"query|url1,url2"`` or ``"lane_id::query|url1,url2"`` into a ``LaneSpec``."""
    text = str(raw or "").strip()
    if "|" not in text:
        raise ValueError(f"Invalid --lane spec (expected 'query|url1,url2'): {raw!r}")
    left, right = text.split("|", 1)
    left = left.strip()
    if "::" in left:
        lane_id, query = left.split("::", 1)
        lane_id = lane_id.strip() or f"lane-{index + 1}"
        query = query.strip()
    else:
        lane_id = f"lane-{index + 1}"
        query = left
    urls = [u.strip() for u in right.split(",") if u.strip()]
    if not query:
        raise ValueError(f"Invalid --lane spec (empty query): {raw!r}")
    if not urls:
        raise ValueError(f"Invalid --lane spec (empty urls): {raw!r}")
    return LaneSpec(
        lane_id=lane_id,
        query=query,
        urls=urls,
        scout_mode=scout_mode,
        jev_live=jev_live,
        min_score=min_score,
    )


def _coerce_lane_urls(raw_urls: Any) -> list[str]:
    if isinstance(raw_urls, str):
        return [u.strip() for u in raw_urls.split(",") if u.strip()]
    if isinstance(raw_urls, Sequence) and not isinstance(raw_urls, (str, bytes)):
        return [str(u).strip() for u in raw_urls if str(u).strip()]
    return []


def load_digest_urls(
    *,
    urls_file: str | Path | None = None,
    urls: Sequence[str] | None = None,
) -> list[str]:
    """Load URLs for ``digest`` from JSON/text file and/or CLI arguments."""
    loaded: list[str] = []

    if urls_file is not None and str(urls_file).strip():
        raw_text = Path(urls_file).read_text(encoding="utf-8")
        stripped = raw_text.lstrip()
        parsed_json = False
        if stripped.startswith(("[", "{")):
            try:
                payload = json.loads(raw_text)
                if isinstance(payload, list):
                    loaded.extend(str(u).strip() for u in payload if str(u).strip())
                    parsed_json = True
                elif isinstance(payload, Mapping) and isinstance(payload.get("urls"), list):
                    loaded.extend(str(u).strip() for u in payload["urls"] if str(u).strip())
                    parsed_json = True
            except json.JSONDecodeError:
                parsed_json = False
        if not parsed_json:
            for line in raw_text.splitlines():
                clean = line.strip()
                if not clean or clean.startswith("#"):
                    continue
                loaded.append(clean)

    if urls:
        for entry in urls:
            loaded.extend(u.strip() for u in str(entry).split(",") if u.strip())

    return loaded


def load_lanes(
    *,
    lane_args: Sequence[str] | None = None,
    lanes_file: str | Path | None = None,
    query: str | None = None,
    urls: Sequence[str] | None = None,
    scout_mode: str = "auto",
    jev_live: bool | None = None,
    min_score: float = 0.25,
) -> list[LaneSpec]:
    """Load lane specs from ``--lanes-file``, repeatable ``--lane``, or ``--query``/``--urls``."""
    specs: list[LaneSpec] = []

    if lanes_file is not None:
        raw_text = Path(lanes_file).read_text(encoding="utf-8")
        payload = json.loads(raw_text)
        items = payload.get("lanes") if isinstance(payload, Mapping) else payload
        if not isinstance(items, list):
            raise ValueError("lanes-file must contain a JSON list or an object with a 'lanes' list")
        for idx, item in enumerate(items):
            if not isinstance(item, Mapping):
                raise ValueError(f"Lane entry at index {idx} must be a JSON object")
            lane_id = str(item.get("lane_id") or item.get("id") or f"lane-{len(specs) + 1}").strip()
            lane_query = str(item.get("query") or "").strip()
            lane_urls = _coerce_lane_urls(item.get("urls"))
            if not lane_query or not lane_urls:
                raise ValueError(f"Lane entry {lane_id!r} requires non-empty 'query' and 'urls'")
            specs.append(
                LaneSpec(
                    lane_id=lane_id,
                    query=lane_query,
                    urls=lane_urls,
                    scout_mode=str(item.get("scout_mode") or scout_mode),
                    jev_live=(None if item.get("jev_live", jev_live) is None else bool(item.get("jev_live", jev_live))),
                    min_score=float(item.get("min_score", min_score)),
                )
            )

    if lane_args:
        for raw in lane_args:
            specs.append(
                parse_lane_spec_arg(
                    raw,
                    len(specs),
                    scout_mode=scout_mode,
                    jev_live=jev_live,
                    min_score=min_score,
                )
            )

    if query and urls:
        clean_urls: list[str] = []
        for entry in urls:
            clean_urls.extend(u.strip() for u in str(entry).split(",") if u.strip())
        if clean_urls:
            specs.append(
                LaneSpec(
                    lane_id=f"lane-{len(specs) + 1}",
                    query=str(query).strip(),
                    urls=clean_urls,
                    scout_mode=scout_mode,
                    jev_live=jev_live,
                    min_score=min_score,
                )
            )

    if not specs:
        raise ValueError("No lanes provided; supply --lane, --lanes-file, or --query with --urls")
    return specs


def _failed_lane_dict(
    lane: LaneSpec,
    *,
    error: str,
    elapsed_s: float,
) -> dict[str, Any]:
    return {
        "lane_id": lane.lane_id,
        "query": lane.query,
        "urls": list(lane.urls),
        "ok": False,
        "error": error,
        "elapsed_s": elapsed_s,
        "scout_mode": lane.scout_mode,
        "jev_mode": "fallback",
        "cache_hit": False,
        "honesty_label": "unit_verified",
        "raw_chars": 0,
        "capsule_chars": 0,
        "reduction_pct": 0.0,
        "kept_count": 0,
        "total_capsules": 0,
        "urls_requested": len(lane.urls),
        "blocked_urls": [],
        "evidence": [],
    }


def _execute_one_lane(
    lane: LaneSpec,
    runner: Callable[..., Mapping[str, Any]],
    *,
    no_cache: bool = False,
) -> dict[str, Any]:
    t0 = time.perf_counter()
    try:
        if no_cache and _runner_accepts_no_cache(runner):
            res = runner(lane, no_cache=True)
        else:
            res = runner(lane)
        elapsed_s = round(time.perf_counter() - t0, 6)
        raw_chars = int(res.get("raw_chars") or 0)
        capsule_chars = int(res.get("capsule_chars") or 0)
        reduction_pct = float(res.get("reduction_pct") or 0.0)
        urls_succeeded = res.get("urls_succeeded")
        urls_failed = res.get("urls_failed")
        lane_ok = True
        lane_error: str | None = None
        if urls_failed is not None and int(urls_failed) > 0 and (urls_succeeded is None or int(urls_succeeded) == 0):
            lane_ok = False
            lane_error = f"all {int(urls_failed)} url(s) failed"
        return {
            "lane_id": lane.lane_id,
            "query": lane.query,
            "urls": list(lane.urls),
            "ok": lane_ok,
            "error": lane_error,
            "elapsed_s": elapsed_s,
            "scout_mode": str(res.get("scout_mode") or lane.scout_mode),
            "jev_mode": str(res.get("jev_mode") or "fallback"),
            "cache_hit": bool(res.get("cache_hit", False)),
            "honesty_label": str(res.get("honesty_label") or "unit_verified"),
            "raw_chars": raw_chars,
            "capsule_chars": capsule_chars,
            "reduction_pct": reduction_pct,
            "kept_count": int(res.get("kept_count") or 0),
            "total_capsules": int(res.get("total_capsules") or 0),
            "urls_requested": int(res.get("urls_requested") or len(lane.urls)),
            "blocked_urls": list(res.get("blocked_urls") or []),
            "evidence": list(res.get("evidence") or []),
        }
    except Exception as exc:
        elapsed_s = round(time.perf_counter() - t0, 6)
        return _failed_lane_dict(lane, error=f"{type(exc).__name__}: {exc}", elapsed_s=elapsed_s)


def render_markdown_report(result: Mapping[str, Any]) -> str:
    """Render a ``run_parallel_lanes`` result dict as a compact Markdown report."""
    lines: list[str] = [
        "# Multi-Tab Concurrency CLI Report",
        "",
        (
            f"- **honesty_label:** `{result.get('honesty_label', 'unit_verified')}` | "
            f"**lanes:** `{result.get('lanes_succeeded', 0)}/{result.get('lanes_total', 0)}` ok | "
            f"**max_workers:** `{result.get('max_workers', 1)}`"
        ),
        (
            f"- **parallel_elapsed_s:** `{result.get('parallel_elapsed_s', 0.0):.4f}s` | "
            f"**serial_elapsed_s ({result.get('serial_mode', 'estimated_sum')}):** "
            f"`{result.get('serial_elapsed_s', 0.0):.4f}s` | "
            f"**speedup:** `{result.get('wall_clock_speedup_x', 0.0):.2f}x`"
        ),
        (
            f"- **focus_stolen:** `{result.get('focus_stolen', 0)}` "
            f"(`{result.get('foreground_before', 0)}` -> `{result.get('foreground_after', 0)}`)"
        ),
        (
            f"- **compression:** `{result.get('raw_chars', 0)}` -> `{result.get('capsule_chars', 0)}` chars "
            f"(`{result.get('reduction_pct', 0.0):.2f}%` reduction, "
            f"`{result.get('chars_saved', 0)}` chars / ~`{result.get('estimated_tokens_saved', 0)}` tokens saved)"
        ),
        "",
        "## Lanes",
        "",
        "| Lane | Status | Scout/Jev | Elapsed (s) | Chars (raw->cap) | Kept | Query |",
        "| --- | --- | --- | ---: | --- | ---: | --- |",
    ]
    for lane in result.get("lanes", []):
        status = "ok" if lane.get("ok") else f"err: {lane.get('error')}"
        lines.append(
            f"| `{lane.get('lane_id')}` | {status} | "
            f"`{lane.get('scout_mode')}/{lane.get('jev_mode')}` | "
            f"{float(lane.get('elapsed_s', 0.0)):.3f} | "
            f"{lane.get('raw_chars', 0)}->{lane.get('capsule_chars', 0)} | "
            f"{lane.get('kept_count', 0)}/{lane.get('total_capsules', 0)} | "
            f"{lane.get('query')} |"
        )
    lines.append("")
    lines.append("## Findings")
    lines.append("")
    for lane in result.get("lanes", []):
        lines.append(f"### `{lane.get('lane_id')}` — {lane.get('query')}")
        evidence = lane.get("evidence") or []
        if not evidence:
            lines.append("- _No evidence retained._")
        else:
            for item in evidence:
                url = str(item.get("url") or "").strip()
                title = str(item.get("title") or "").strip() or url
                category = str(item.get("category") or "relevant")
                score = float(item.get("score") or 0.0)
                snippet = str(item.get("snippet") or "").strip()
                lines.append(f"- [{title}]({url}) — `{category}` (score: {score:.2f}): {snippet}")
        lines.append("")
    blocked_urls = result.get("blocked_urls") or []
    if blocked_urls:
        lines.append("## Blocked URLs")
        lines.append("")
        for entry in blocked_urls:
            if isinstance(entry, Mapping):
                b_url = str(entry.get("url") or "").strip()
                b_reason = str(entry.get("reason") or "BLOCKED").strip()
                b_detail = str(entry.get("detail") or "").strip()
                suffix = f": {b_detail}" if b_detail else ""
                lines.append(f"- `{b_url}` — `{b_reason}`{suffix}")
            else:
                lines.append(f"- {entry}")
        lines.append("")
    return "\n".join(lines).rstrip() + "\n"


def run_parallel_lanes(
    lanes: Sequence[LaneSpec],
    *,
    max_workers: int | None = None,
    timeout_s: float = 15.0,
    browser_path: str = "",
    measure_serial: bool = False,
    lane_runner: Callable[..., Mapping[str, Any]] | None = None,
    focus_probe: Callable[[], int] | None = None,
) -> dict[str, Any]:
    """Execute ``lanes`` concurrently across threads with per-lane timeout handling."""
    if not lanes:
        raise ValueError("lanes must be non-empty")

    probe = focus_probe if focus_probe is not None else _default_focus_probe
    web_rag_supports_no_cache = _runner_accepts_no_cache(_web_rag.run_web_rag)

    def _default_runner(lane: LaneSpec, *, no_cache: bool = False) -> Mapping[str, Any]:
        kwargs: dict[str, Any] = {
            "urls": lane.urls,
            "scout_mode": lane.scout_mode,
            "jev_live": lane.jev_live,
            "min_score": lane.min_score,
            "browser_path": browser_path,
            "timeout_s": timeout_s,
        }
        if no_cache and web_rag_supports_no_cache:
            kwargs["no_cache"] = True
        return _web_rag.run_web_rag(lane.query, **kwargs)

    runner = lane_runner if lane_runner is not None else _default_runner
    workers = max(1, min(len(lanes), max_workers if max_workers else len(lanes)))

    fg_before = int(probe())
    t_par_start = time.perf_counter()
    results_by_idx: dict[int, dict[str, Any]] = {}
    pool = ThreadPoolExecutor(max_workers=workers)
    timed_out = False
    try:
        futures = {
            pool.submit(_execute_one_lane, lane, runner): idx
            for idx, lane in enumerate(lanes)
        }
        effective_timeout = timeout_s if (timeout_s is not None and timeout_s > 0) else None
        done, not_done = wait(futures.keys(), timeout=effective_timeout)
        for fut in done:
            idx = futures[fut]
            results_by_idx[idx] = fut.result()
        if not_done:
            timed_out = True
            elapsed_timeout = round(time.perf_counter() - t_par_start, 6)
            for fut in not_done:
                fut.cancel()
                idx = futures[fut]
                results_by_idx[idx] = _failed_lane_dict(
                    lanes[idx],
                    error=f"TimeoutError: lane exceeded timeout_s={timeout_s}",
                    elapsed_s=elapsed_timeout,
                )
    finally:
        if timed_out:
            pool.shutdown(wait=False, cancel_futures=True)
        else:
            pool.shutdown(wait=True)

    parallel_elapsed_s = time.perf_counter() - t_par_start
    fg_after = int(probe())

    ordered = [results_by_idx[i] for i in range(len(lanes))]

    if measure_serial:
        t_ser_start = time.perf_counter()
        for lane in lanes:
            _execute_one_lane(lane, runner, no_cache=True)
        serial_elapsed_s = time.perf_counter() - t_ser_start
        serial_mode = "measured"
    else:
        serial_elapsed_s = sum(float(r["elapsed_s"]) for r in ordered)
        serial_mode = "estimated_sum"

    speedup = round(serial_elapsed_s / parallel_elapsed_s, 3) if parallel_elapsed_s > 0 else 0.0
    raw_chars = sum(int(r["raw_chars"]) for r in ordered)
    capsule_chars = sum(int(r["capsule_chars"]) for r in ordered)
    urls_requested = sum(int(r.get("urls_requested") or 0) for r in ordered)
    blocked_urls = [b for r in ordered for b in (r.get("blocked_urls") or [])]
    chars_saved = max(0, raw_chars - capsule_chars)
    reduction_pct = round((chars_saved / raw_chars) * 100.0, 2) if raw_chars > 0 else 0.0
    lanes_succeeded = sum(1 for r in ordered if r["ok"])
    lanes_failed = len(ordered) - lanes_succeeded
    all_ok = bool(ordered) and all(r["ok"] for r in ordered)
    any_live = any(r["ok"] and r["scout_mode"] == "live" for r in ordered)

    result: dict[str, Any] = {
        "tool": "cul_multitab_cli",
        "command": "run",
        "honesty_label": "live_verified" if (all_ok and any_live) else "unit_verified",
        "lanes_total": len(ordered),
        "lanes_succeeded": lanes_succeeded,
        "lanes_failed": lanes_failed,
        "max_workers": workers,
        "parallel_elapsed_s": round(parallel_elapsed_s, 6),
        "serial_elapsed_s": round(serial_elapsed_s, 6),
        "serial_mode": serial_mode,
        "wall_clock_speedup_x": speedup,
        "focus_stolen": 1 if fg_before != fg_after else 0,
        "foreground_before": fg_before,
        "foreground_after": fg_after,
        "raw_chars": raw_chars,
        "capsule_chars": capsule_chars,
        "chars_saved": chars_saved,
        "reduction_pct": reduction_pct,
        "estimated_tokens_saved": chars_saved // 4,
        "urls_requested": urls_requested,
        "blocked_urls": blocked_urls,
        "lanes": ordered,
    }
    result["markdown"] = render_markdown_report(result)
    return result


def _write_output(text: str, out_path: str) -> None:
    if out_path:
        path = Path(out_path)
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text, encoding="utf-8")


def _format_r7_report(r7: ModuleType, report: Mapping[str, Any], fmt: str) -> str:
    if fmt == "html":
        return str(r7.render_html_report(report))
    if fmt == "markdown":
        return str(r7.render_markdown_report(report))
    return json.dumps(report, indent=2) + "\n"


def _ext_format(path_str: str) -> str | None:
    suffix = Path(path_str).suffix.lower()
    if suffix in (".html", ".htm"):
        return "html"
    if suffix in (".md", ".markdown"):
        return "markdown"
    if suffix == ".json":
        return "json"
    return None


def _emit_r7_report(
    r7: ModuleType,
    report: Mapping[str, Any],
    *,
    out_path: str,
    fmt: str,
) -> None:
    if out_path:
        ext_fmt = _ext_format(out_path)
        if ext_fmt == fmt:
            r7.write_report_bundle(report, out_path)
        else:
            _write_output(_format_r7_report(r7, report, fmt), out_path)
    else:
        print(_format_r7_report(r7, report, fmt), end="")


def _add_r7_output_args(parser: argparse.ArgumentParser) -> None:
    parser.add_argument("--out", default="", help="Optional path to write the report.")
    parser.add_argument(
        "--format",
        choices=("html", "markdown", "json"),
        default="html",
        help="Output format (default: html).",
    )


def _resolve_real_browser_bridge() -> tuple[Any, Any, Any]:
    """Bind ``real_browser_bridge`` callables lazily once available on disk."""
    global DEFAULT_SWARM_TAB_GROUP_COLOR
    global DEFAULT_SWARM_TAB_GROUP_NAME
    global attach_user_browser
    global discover_local_cdp_endpoints
    global generate_user_cdp_launch_hint

    if (
        attach_user_browser is None
        or discover_local_cdp_endpoints is None
        or generate_user_cdp_launch_hint is None
    ):
        try:
            from fractalpus.ghost_hands import real_browser_bridge as _rbb

            DEFAULT_SWARM_TAB_GROUP_COLOR = getattr(
                _rbb, "DEFAULT_SWARM_TAB_GROUP_COLOR", DEFAULT_SWARM_TAB_GROUP_COLOR
            )
            DEFAULT_SWARM_TAB_GROUP_NAME = getattr(
                _rbb, "DEFAULT_SWARM_TAB_GROUP_NAME", DEFAULT_SWARM_TAB_GROUP_NAME
            )
            attach_user_browser = getattr(_rbb, "attach_user_browser", None)
            discover_local_cdp_endpoints = getattr(_rbb, "discover_local_cdp_endpoints", None)
            generate_user_cdp_launch_hint = getattr(_rbb, "generate_user_cdp_launch_hint", None)
        except ImportError:
            pass
    return (
        attach_user_browser,
        discover_local_cdp_endpoints,
        generate_user_cdp_launch_hint,
    )


def _fallback_cdp_launch_hint(port: int, browser: str) -> str:
    """Return a platform-appropriate browser command with remote debugging enabled."""
    target = str(browser or "chrome").strip().lower()
    debug_flag = f"--remote-debugging-port={int(port)}"
    if sys.platform == "win32":
        bins = {
            "chrome": r'"C:\Program Files\Google\Chrome\Application\chrome.exe"',
            "edge": r'"C:\Program Files (x86)\Microsoft\Edge\Application\msedge.exe"',
            "brave": r'"C:\Program Files\BraveSoftware\Brave-Browser\Application\brave.exe"',
            "chromium": "chromium.exe",
        }
        binary = bins.get(target, bins["chrome"])
        return f"{binary} {debug_flag}"
    if sys.platform == "darwin":
        apps = {
            "chrome": "Google Chrome",
            "edge": "Microsoft Edge",
            "brave": "Brave Browser",
            "chromium": "Chromium",
        }
        app_name = apps.get(target, apps["chrome"])
        return f'open -a "{app_name}" --args {debug_flag}'
    bins = {
        "chrome": "google-chrome",
        "edge": "microsoft-edge",
        "brave": "brave-browser",
        "chromium": "chromium",
    }
    binary = bins.get(target, bins["chrome"])
    return f"{binary} {debug_flag}"


def _format_launch_hint(port: int, browser: str, hint_fn: Any) -> str:
    """Return a CDP launch hint from ``real_browser_bridge`` or the platform fallback."""
    if hint_fn is not None:
        return str(hint_fn(port=int(port), browser=browser))
    return _fallback_cdp_launch_hint(int(port), browser)


def load_web_swarm_tasks(
    *,
    tasks_file: str | Path | None = None,
    urls_file: str | Path | None = None,
    urls: Sequence[str] | None = None,
    query: str = "",
    deadline_s: float = 20.0,
    capture_screenshot: bool = False,
) -> list[TabTaskSpec]:
    """Load ``TabTaskSpec`` items from ``--tasks-file``, ``--urls-file``, and/or ``--urls``."""
    tasks: list[TabTaskSpec] = []

    if tasks_file is not None and str(tasks_file).strip():
        raw_text = Path(tasks_file).read_text(encoding="utf-8")
        payload = json.loads(raw_text)
        items = payload.get("tasks") if isinstance(payload, Mapping) else payload
        if not isinstance(items, list):
            raise ValueError(
                "tasks-file must contain a JSON array or an object with a 'tasks' list"
            )
        for idx, item in enumerate(items):
            if not isinstance(item, Mapping):
                raise ValueError(f"Task entry at index {idx} must be a JSON object")
            entry = dict(item)
            raw_steps = entry.get("steps")
            if raw_steps is not None:
                if not isinstance(raw_steps, list):
                    raise ValueError(f"Task entry at index {idx} field 'steps' must be a list")
                coerced_steps: list[TabActionStep] = []
                for step_idx, step_item in enumerate(raw_steps):
                    if isinstance(step_item, TabActionStep):
                        coerced_steps.append(step_item)
                    elif isinstance(step_item, Mapping):
                        coerced_steps.append(TabActionStep.from_dict(step_item))
                    else:
                        raise ValueError(
                            f"Task entry {idx} step {step_idx} must be a JSON object"
                        )
                entry["steps"] = coerced_steps
            if query and not entry.get("query"):
                entry["query"] = query
            entry.setdefault("deadline_s", deadline_s)
            if capture_screenshot:
                entry["capture_screenshot"] = True
            else:
                entry.setdefault("capture_screenshot", False)
            tasks.append(TabTaskSpec.from_dict(entry, index=len(tasks)))

    extra_urls = load_digest_urls(urls_file=urls_file, urls=urls)
    for url in extra_urls:
        tasks.append(
            TabTaskSpec(
                tab_id=f"tab-{len(tasks) + 1}",
                url=url,
                query=query,
                deadline_s=deadline_s,
                capture_screenshot=capture_screenshot,
            )
        )

    if not tasks:
        raise ValueError(
            "No web-swarm tasks provided; supply --tasks-file, --urls-file, or --urls"
        )
    return tasks


def _render_attach_browser_markdown(payload: Mapping[str, Any]) -> str:
    """Render an ``attach-browser`` result dictionary as Markdown text."""
    status = str(payload.get("status") or "unknown")
    lines: list[str] = [
        "# Attach Browser Report",
        "",
        f"- **status:** `{status}`",
    ]
    if payload.get("browser"):
        lines.append(f"- **browser:** `{payload['browser']}`")
    if payload.get("http_url"):
        lines.append(f"- **endpoint:** `{payload['http_url']}`")
    if payload.get("browser_ws_url"):
        lines.append(f"- **browser_ws_url:** `{payload['browser_ws_url']}`")
    if payload.get("port") is not None:
        lines.append(f"- **port:** `{payload['port']}`")
    if payload.get("user_tabs_preserved") is not None:
        lines.append(f"- **user_tabs_preserved:** `{payload['user_tabs_preserved']}`")
    if payload.get("tab_group_name"):
        color = payload.get("tab_group_color") or DEFAULT_SWARM_TAB_GROUP_COLOR
        lines.append(f"- **tab_group:** `{payload['tab_group_name']}` (`{color}`)")
    if payload.get("error"):
        lines.append(f"- **error:** `{payload['error']}`")
    if payload.get("launch_hint"):
        lines.extend(
            [
                "",
                "## Launch Hint",
                "",
                "```",
                str(payload["launch_hint"]),
                "```",
            ]
        )
    return "\n".join(lines).rstrip() + "\n"


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        description="Unified multi-tab / multi-window concurrency & R7 report CLI for Fractalpus Ghost Hands"
    )
    sub = parser.add_subparsers(dest="subcommand", required=True)

    p_run = sub.add_parser("run", help="Run N parallel isolated WebRAG + Jev lanes")
    p_run.add_argument(
        "--lane",
        action="append",
        default=None,
        help="Repeatable lane spec: 'query|url1,url2' or 'id::query|url1,url2'.",
    )
    p_run.add_argument("--lanes-file", default=None, help="JSON file of lane specs.")
    p_run.add_argument("--query", default=None, help="Single-lane query (used with --urls).")
    p_run.add_argument("--urls", nargs="*", default=None, help="URLs for --query.")
    p_run.add_argument(
        "--scout-mode",
        choices=("mock", "live", "auto"),
        default="auto",
        help="Scout mode for cul_web_rag (default: auto).",
    )
    p_run.add_argument(
        "--jev-live",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable live Jev API calls (default: auto based on credentials).",
    )
    p_run.add_argument("--min-score", type=float, default=0.25, help="Minimum relevance score.")
    p_run.add_argument("--max-workers", type=int, default=None, help="Max concurrent lane threads.")
    p_run.add_argument("--timeout", type=float, default=15.0, help="Per-lane timeout in seconds.")
    p_run.add_argument("--browser-path", default="", help="Optional Chromium/Edge binary path.")
    p_run.add_argument(
        "--measure-serial",
        action="store_true",
        help="Run a sequential baseline pass to measure exact wall-clock speedup.",
    )
    p_run.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    p_run.add_argument("--json", action="store_true", help="Shorthand for --format json.")
    p_run.add_argument("--out", default="", help="Optional path to write output.")

    p_ux = sub.add_parser("review-ux", help="Build a Dad-Proof R7 UX review report for a URL")
    p_ux.add_argument("--url", required=True, help="Target URL to review.")
    p_ux.add_argument("--desktop", action="store_true", help="Include desktop viewport (1280x720).")
    p_ux.add_argument("--mobile", action="store_true", help="Include mobile viewport (390x844).")
    p_ux.add_argument("--brief", default="", help="Optional UX review goal or focus.")
    p_ux.add_argument("--mode", choices=("mock", "live", "auto"), default="auto")
    _add_r7_output_args(p_ux)

    p_frames = sub.add_parser("check-frames", help="Build a Dad-Proof R7 report over frame images")
    p_frames.add_argument("--dir", required=True, dest="frames_dir", help="Directory containing captured frames.")
    p_frames.add_argument("--brief", default="", help="Optional frame inspection goal.")
    p_frames.add_argument("--mode", choices=("mock", "live", "auto"), default="auto")
    _add_r7_output_args(p_frames)

    p_cmp = sub.add_parser("compare", help="Build a Dad-Proof R7 A/B comparison report")
    p_cmp.add_argument("--a", required=True, dest="target_a", help="First URL or image/file path.")
    p_cmp.add_argument("--b", required=True, dest="target_b", help="Second URL or image/file path.")
    p_cmp.add_argument("--brief", default="", help="Optional comparison goal.")
    p_cmp.add_argument("--mode", choices=("mock", "live", "auto"), default="auto")
    _add_r7_output_args(p_cmp)

    p_digest = sub.add_parser("digest", help="Build a Dad-Proof R7 multi-tab research digest report")
    p_digest.add_argument("--topic", required=True, help="Research topic or question.")
    p_digest.add_argument("--urls-file", default=None, help="JSON list/object or newline-delimited URLs file.")
    p_digest.add_argument("--urls", nargs="*", default=None, help="Space- or comma-separated URLs.")
    p_digest.add_argument("--max-tabs", type=int, default=6, help="Maximum concurrent tabs (default: 6).")
    p_digest.add_argument("--mode", choices=("mock", "live", "auto"), default="auto")
    p_digest.add_argument(
        "--jev-live",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable live Jev API calls (default: auto based on credentials).",
    )
    _add_r7_output_args(p_digest)

    p_swarm = sub.add_parser(
        "web-swarm",
        help="Run concurrent multi-tab web tasks via fractalpus.ghost_hands.web_swarm",
    )
    p_swarm.add_argument("--urls", nargs="*", default=None, help="Space- or comma-separated URLs.")
    p_swarm.add_argument("--urls-file", default=None, help="JSON list/object or newline-delimited URLs file.")
    p_swarm.add_argument(
        "--tasks-file",
        default=None,
        help="JSON array of TabTaskSpec dicts or {'tasks': [...]} with optional steps.",
    )
    p_swarm.add_argument("--query", default="", help="Default query context for tasks.")
    p_swarm.add_argument(
        "--max-tabs",
        type=int,
        default=None,
        help="Optional concurrent tab target (default: None = live OS RAM-adaptive unbounded).",
    )
    p_swarm.add_argument(
        "--max-per-domain",
        type=int,
        default=3,
        help="Maximum concurrent tabs per domain (default: 3).",
    )
    p_swarm.add_argument(
        "--mode",
        choices=("persistent_profile", "persistent", "profile", "attach", "attach_user", "auto"),
        default="persistent_profile",
        help="Browser acquisition mode (default: persistent_profile).",
    )
    p_swarm.add_argument(
        "--allow-live-browser-attach",
        action="store_true",
        default=False,
        help="Explicitly opt in to attaching to a live user browser profile.",
    )
    p_swarm.add_argument(
        "--allow-public-https",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Allow public HTTPS origins beyond --allowed-origin entries (default: True; BLOCKED_SSRF remains fail-closed).",
    )
    p_swarm.add_argument(
        "--allowed-origin",
        action="append",
        default=[],
        help="Repeatable explicit origin allowlist entry (e.g. https://example.com).",
    )
    p_swarm.add_argument("--cdp-port", type=int, default=None, help="Explicit CDP port.")
    p_swarm.add_argument("--cdp-url", default=None, help="Explicit CDP HTTP or WebSocket URL.")
    p_swarm.add_argument("--profile-dir", default=None, help="Persistent browser profile directory.")
    p_swarm.add_argument("--visible", action="store_true", help="Show the persistent browser window.")
    p_swarm.add_argument(
        "--offscreen",
        action=argparse.BooleanOptionalAction,
        default=True,
        help="Position persistent browser window offscreen when not visible (default: True).",
    )
    p_swarm.add_argument("--allow-loopback", action="store_true", help="Allow loopback target URLs.")
    p_swarm.add_argument("--allow-http", action="store_true", help="Allow plain public HTTP target URLs.")
    p_swarm.add_argument("--jev-distill", action="store_true", help="Distill extracted text via ultra-fast sub-penny hosted Jev System-1 API (jev-1.16.0, with $0 local deterministic fallback).")
    p_swarm.add_argument(
        "--jev-live",
        action=argparse.BooleanOptionalAction,
        default=None,
        help="Enable/disable live hosted Jev API calls during distillation (default: auto).",
    )
    p_swarm.add_argument("--ax-depth", type=int, default=8, help="Accessibility.getFullAXTree depth bound (default: 8).")
    p_swarm.add_argument(
        "--screenshot-format",
        choices=("jpeg", "png", "webp"),
        default="jpeg",
        help="Default Page.captureScreenshot format (default: jpeg).",
    )
    p_swarm.add_argument("--screenshot-quality", type=int, default=75, help="JPEG/WebP screenshot quality (default: 75).")
    p_swarm.add_argument(
        "--min-free-ram-mb",
        type=int,
        default=1024,
        help="Minimum free OS RAM headroom (MiB) before adaptive backpressure engages (default: 1024).",
    )
    p_swarm.add_argument("--screenshot", action="store_true", help="Capture screenshots for tasks.")
    p_swarm.add_argument(
        "--measure-serial",
        action="store_true",
        help="Measure sequential baseline duration for exact speedup calculation.",
    )
    p_swarm.add_argument("--deadline", type=float, default=20.0, help="Per-tab deadline in seconds (default: 20.0).")
    p_swarm.add_argument(
        "--format",
        choices=("markdown", "json"),
        default="markdown",
        help="Output format (default: markdown).",
    )
    p_swarm.add_argument("--json", action="store_true", help="Shorthand for --format json.")
    p_swarm.add_argument("--out", default="", help="Optional path to write output.")

    p_attach = sub.add_parser(
        "attach-browser",
        help="Discover and attach to a user browser over CDP, or print a launch hint",
    )
    p_attach.add_argument("--port", type=int, default=None, help="CDP remote debugging port to probe or attach.")
    p_attach.add_argument("--cdp-url", default=None, help="Explicit CDP endpoint URL.")
    p_attach.add_argument(
        "--browser",
        choices=("chrome", "edge", "brave", "chromium"),
        default="chrome",
        help="Browser name used when generating launch hints (default: chrome).",
    )
    p_attach.add_argument(
        "--tab-group",
        default=DEFAULT_SWARM_TAB_GROUP_NAME,
        help="Tab group name reserved for swarm-managed tabs.",
    )
    p_attach.add_argument(
        "--tab-group-color",
        default=DEFAULT_SWARM_TAB_GROUP_COLOR,
        help="Tab group color reserved for swarm-managed tabs.",
    )
    p_attach.add_argument(
        "--hint-only",
        action="store_true",
        help="Print only the browser remote-debugging launch hint without connecting.",
    )
    p_attach.add_argument(
        "--allow-live-browser-attach",
        action="store_true",
        default=False,
        help="Explicitly opt in to attaching to a live user browser profile.",
    )
    p_attach.add_argument("--timeout", type=float, default=1.5, help="Discovery and attach timeout in seconds.")
    p_attach.add_argument("--json", action="store_true", help="Output JSON instead of Markdown.")
    p_attach.add_argument("--out", default="", help="Optional path to write output.")

    p_cdp = sub.add_parser("bench-cdp", help="Run multi-tab CDP concurrency benchmark")
    p_cdp.add_argument("--tabs", default="1,2,4,8", help="Comma-separated tab counts.")
    p_cdp.add_argument("--commands-per-tab", type=int, default=20, help="Commands per tab.")
    p_cdp.add_argument("--mode", choices=("mock", "live", "auto"), default="auto")
    p_cdp.add_argument("--browser-path", default="")
    p_cdp.add_argument("--mock-delay-ms", type=float, default=0.0)
    p_cdp.add_argument("--output", default="")

    p_hwnd = sub.add_parser("bench-hwnd", help="Run Win32 multi-window PostMessageW benchmark")
    p_hwnd.add_argument("--windows", default="1,2,4,8", help="Comma-separated window counts.")
    p_hwnd.add_argument("--messages-per-window", type=int, default=5000)
    p_hwnd.add_argument("--baseline-khz", type=float, default=26.9)
    p_hwnd.add_argument("--output", default="")

    args = parser.parse_args(argv)

    if args.subcommand == "run":
        lanes = load_lanes(
            lane_args=args.lane,
            lanes_file=args.lanes_file,
            query=args.query,
            urls=args.urls,
            scout_mode=args.scout_mode,
            jev_live=args.jev_live,
            min_score=args.min_score,
        )
        result = run_parallel_lanes(
            lanes,
            max_workers=args.max_workers,
            timeout_s=args.timeout,
            browser_path=args.browser_path,
            measure_serial=args.measure_serial,
        )
        fmt = "json" if args.json else args.format
        text = (json.dumps(result, indent=2) + "\n") if fmt == "json" else result["markdown"]
        _write_output(text, args.out)
        print(text, end="")
        blocked = result.get("blocked_urls") or []
        has_ssrf_block = any(
            isinstance(b, Mapping) and b.get("reason") == "BLOCKED_SSRF"
            for b in blocked
        )
        urls_requested = int(result.get("urls_requested") or 0)
        all_blocked = urls_requested > 0 and len(blocked) >= urls_requested
        if has_ssrf_block or all_blocked:
            return 2
        return 0 if result["lanes_succeeded"] > 0 else 1

    if args.subcommand == "review-ux":
        r7 = _load_r7_reports()
        desktop = bool(args.desktop or not args.mobile)
        mobile = bool(args.mobile)
        report = r7.build_review_ux_report(
            args.url,
            desktop=desktop,
            mobile=mobile,
            brief=args.brief,
            mode=args.mode,
        )
        _emit_r7_report(r7, report, out_path=args.out, fmt=args.format)
        if (report.get("metadata") or {}).get("blocked_reason") == "BLOCKED_SSRF":
            return 2
        return 0

    if args.subcommand == "check-frames":
        r7 = _load_r7_reports()
        report = r7.build_check_frames_report(
            args.frames_dir,
            brief=args.brief,
            mode=args.mode,
        )
        _emit_r7_report(r7, report, out_path=args.out, fmt=args.format)
        return 0

    if args.subcommand == "compare":
        r7 = _load_r7_reports()
        report = r7.build_compare_report(
            args.target_a,
            args.target_b,
            brief=args.brief,
            mode=args.mode,
        )
        _emit_r7_report(r7, report, out_path=args.out, fmt=args.format)
        return 0

    if args.subcommand == "digest":
        r7 = _load_r7_reports()
        urls = load_digest_urls(urls_file=args.urls_file, urls=args.urls)
        report = r7.build_digest_report(
            args.topic,
            urls,
            max_tabs=args.max_tabs,
            mode=args.mode,
            jev_live=args.jev_live,
        )
        _emit_r7_report(r7, report, out_path=args.out, fmt=args.format)
        return 0

    if args.subcommand == "web-swarm":
        tasks = load_web_swarm_tasks(
            tasks_file=args.tasks_file,
            urls_file=args.urls_file,
            urls=args.urls,
            query=args.query,
            deadline_s=args.deadline,
            capture_screenshot=args.screenshot,
        )
        orchestrator = WebSwarmOrchestrator(
            max_tabs=args.max_tabs,
            max_per_domain=args.max_per_domain,
            browser_mode=args.mode,
            allow_live_browser_attach=args.allow_live_browser_attach,
            cdp_port=args.cdp_port,
            cdp_url=args.cdp_url,
            profile_dir=args.profile_dir,
            visible=args.visible,
            offscreen=args.offscreen,
            allow_public_https=args.allow_public_https,
            allow_public_http=args.allow_http,
            allow_loopback=args.allow_loopback,
            allowed_origins=tuple(args.allowed_origin or ()),
            ax_tree_depth=args.ax_depth,
            screenshot_format=args.screenshot_format,
            screenshot_quality=args.screenshot_quality,
            jev_live=args.jev_live,
            min_free_ram_mb=args.min_free_ram_mb,
            default_deadline_s=args.deadline,
        )
        report = orchestrator.run_tasks(
            tasks,
            jev_distill=args.jev_distill,
            jev_live=args.jev_live,
            measure_serial=args.measure_serial,
        )
        fmt = "json" if args.json else args.format
        text = (
            (json.dumps(report.to_dict(), indent=2) + "\n")
            if fmt == "json"
            else render_web_swarm_markdown(report)
        )
        _write_output(text, args.out)
        print(text, end="")
        if report.results and all(r.status == "BLOCKED" for r in report.results):
            return 2
        return 0 if report.tabs_succeeded > 0 else 1

    if args.subcommand == "attach-browser":
        attach_fn, discover_fn, hint_fn = _resolve_real_browser_bridge()
        hint_port = int(args.port) if args.port is not None else 9222
        launch_hint = _format_launch_hint(hint_port, args.browser, hint_fn)
        if args.hint_only:
            payload: dict[str, Any] = {
                "status": "hint",
                "browser": args.browser,
                "port": hint_port,
                "tab_group_name": args.tab_group,
                "tab_group_color": args.tab_group_color,
                "launch_hint": launch_hint,
            }
            text = (
                (json.dumps(payload, indent=2) + "\n")
                if args.json
                else _render_attach_browser_markdown(payload)
            )
            _write_output(text, args.out)
            print(text, end="")
            return 0

        if attach_fn is None or discover_fn is None:
            payload = {
                "status": "unavailable",
                "browser": args.browser,
                "port": hint_port,
                "tab_group_name": args.tab_group,
                "tab_group_color": args.tab_group_color,
                "error": "real_browser_bridge module is unavailable",
                "launch_hint": launch_hint,
            }
            text = (
                (json.dumps(payload, indent=2) + "\n")
                if args.json
                else _render_attach_browser_markdown(payload)
            )
            _write_output(text, args.out)
            print(text, end="")
            return 1

        try:
            if not args.cdp_url:
                endpoints = discover_fn(custom_port=args.port, timeout=args.timeout)
                if not endpoints:
                    payload = {
                        "status": "not_found",
                        "browser": args.browser,
                        "port": hint_port,
                        "endpoints_found": 0,
                        "tab_group_name": args.tab_group,
                        "tab_group_color": args.tab_group_color,
                        "launch_hint": launch_hint,
                    }
                    text = (
                        (json.dumps(payload, indent=2) + "\n")
                        if args.json
                        else _render_attach_browser_markdown(payload)
                    )
                    _write_output(text, args.out)
                    print(text, end="")
                    return 1

            session = attach_fn(
                port=args.port,
                cdp_url=args.cdp_url,
                tab_group_name=args.tab_group,
                tab_group_color=args.tab_group_color,
                allow_live_browser_attach=args.allow_live_browser_attach,
                timeout=args.timeout,
            )
            info = session.info() if hasattr(session, "info") else None
            initial_targets = getattr(session, "initial_user_target_ids", ())
            endpoint_obj = getattr(session, "endpoint", None)
            raw_ws_url = str(
                (
                    getattr(info, "browser_ws_url", getattr(session, "browser_ws_url", ""))
                    if info is not None
                    else getattr(session, "browser_ws_url", "")
                )
                or ""
            )
            payload = {
                "status": "attached",
                "browser": (
                    getattr(info, "browser_name", args.browser)
                    if info is not None
                    else args.browser
                ),
                "http_url": (
                    getattr(info, "http_url", getattr(session, "http_url", ""))
                    if info is not None
                    else getattr(session, "http_url", "")
                ),
                "browser_ws_url": redact_cdp_tokens(raw_ws_url) if raw_ws_url else "",
                "port": (
                    args.port
                    if args.port is not None
                    else getattr(endpoint_obj, "port", None)
                ),
                "user_tabs_preserved": len(initial_targets),
                "tab_group_name": (
                    getattr(info, "tab_group_name", args.tab_group)
                    if info is not None
                    else args.tab_group
                ),
                "tab_group_color": (
                    getattr(info, "tab_group_color", args.tab_group_color)
                    if info is not None
                    else args.tab_group_color
                ),
                "pid": (
                    getattr(info, "pid", None)
                    if info is not None
                    else getattr(session, "pid", None)
                ),
            }
            text = (
                (json.dumps(payload, indent=2) + "\n")
                if args.json
                else _render_attach_browser_markdown(payload)
            )
            _write_output(text, args.out)
            print(text, end="")
            return 0
        except Exception as exc:
            payload = {
                "status": "error",
                "browser": args.browser,
                "port": hint_port,
                "tab_group_name": args.tab_group,
                "tab_group_color": args.tab_group_color,
                "error": f"{type(exc).__name__}: {exc}",
                "launch_hint": launch_hint,
            }
            text = (
                (json.dumps(payload, indent=2) + "\n")
                if args.json
                else _render_attach_browser_markdown(payload)
            )
            _write_output(text, args.out)
            print(text, end="")
            return 1

    if args.subcommand == "bench-cdp":
        tab_counts = [int(x.strip()) for x in args.tabs.split(",") if x.strip()]
        if not tab_counts or any(n <= 0 for n in tab_counts):
            parser.error("--tabs must contain positive integers")
        cdp_bench = _load_benchmark_module("cul_cdp_multitab_bench")
        payload = cdp_bench.run_benchmark(
            tab_counts=tab_counts,
            commands_per_tab=args.commands_per_tab,
            mode=args.mode,
            browser_path=args.browser_path,
            mock_delay_ms=args.mock_delay_ms,
        )
        text = json.dumps(payload, indent=2) + "\n"
        _write_output(text, args.output)
        print(text, end="")
        return 0

    if args.subcommand == "bench-hwnd":
        if sys.platform != "win32":
            print("bench-hwnd is only supported on Windows (win32).", file=sys.stderr)
            return 1
        hwnd_bench = _load_benchmark_module("cul_hwnd_scaling_bench")
        hwnd_argv = [
            "--windows",
            args.windows,
            "--messages-per-window",
            str(args.messages_per_window),
            "--baseline-khz",
            str(args.baseline_khz),
        ]
        if args.output:
            hwnd_argv.extend(["--output", args.output])
        return int(hwnd_bench.main(hwnd_argv))

    return 2


if __name__ == "__main__":
    raise SystemExit(main())
