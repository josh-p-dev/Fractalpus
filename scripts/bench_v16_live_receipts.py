#!/usr/bin/env python3
"""Reproducible V16 Core Organ Crucible, timing benchmark, and receipt runner.

Executes four live benchmarks against the current repository checkout:
  1. SessionStart hook latency (10 consecutive subprocess runs vs 59,000 ms baseline)
  2. CLI warp speed (cold + 5 warm runs for --help, status, doctor, capabilities)
  3. smartscript-depot + hosted jev-1.16.0 + OpenRouter DeepSeek :floor live crucible
  4. Living Founder Doctrine Engine (#3747) & Lossless Shift Handoff (#3773) read-only checks

Public-hygiene guarantees:
  - Zero hardcoded machine-local usernames or paths.
  - Zero secrets, tokens, or API keys printed or serialized.
  - Honest failure serialization: never fabricates call IDs, costs, or latencies.
"""

from __future__ import annotations

import argparse
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
import getpass
import json
import math
import os
from pathlib import Path
import platform
import re
import shutil
import subprocess
import sys
import tempfile
import time
from typing import Any

SCHEMA_VERSION = "v16_core_crucible_receipts.v1"
BASELINE_SESSION_START_MS = 59000.0
TARGET_SESSION_START_MS = 100.0
DEFAULT_OPENROUTER_FLOOR_MODEL = "deepseek/deepseek-v4.1-flash-1214:floor"
REQUIRED_BENCH_SECTIONS = (
    "session_start_hook",
    "cli_warp_speed",
    "smartscript_jev_openrouter",
    "doctrine_and_handoff",
)

_SECRET_SCRUB_PATTERNS: tuple[tuple[re.Pattern[str], str], ...] = (
    (re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}"), "Bearer [REDACTED]"),
    (re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bAIza[0-9A-Za-z_\-]{12,}\b"), "[REDACTED_API_KEY]"),
    (re.compile(r"\bghp_[A-Za-z0-9]{12,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b"), "[REDACTED_TOKEN]"),
    (re.compile(r"\bxoxb-[A-Za-z0-9\-]{10,}\b"), "[REDACTED_TOKEN]"),
    (
        re.compile(
            r"(?im)^([A-Z0-9_]*(?:API_KEY|SECRET|TOKEN|PASSWORD|PRIVATE_KEY)[A-Z0-9_]*\s*=\s*)([^\s#\"']+|\"[^\"]*\"|'[^']*')"
        ),
        r"\1[REDACTED_ENV]",
    ),
    (re.compile(r"(?i)[A-Z]:[\\/]Users[\\/][^\\/\s\"']+"), "<USER_HOME>"),
    (re.compile(r"/Users/[^/\s\"']+"), "<USER_HOME>"),
    (re.compile(r"/home/[^/\s\"']+"), "<USER_HOME>"),
)


def scrub_text(text: str, *, repo_root: Path | None = None, max_len: int = 400) -> str:
    """Scrub secrets, machine-local home paths, usernames, and repo root prefixes."""
    if not text:
        return ""
    cleaned = str(text)
    if repo_root is not None:
        resolved = str(repo_root.resolve())
        for variant in {str(repo_root), resolved, resolved.replace("\\", "/")}:
            if variant and len(variant) > 3:
                cleaned = cleaned.replace(variant, "<REPO_ROOT>")
    try:
        home_str = str(Path.home())
        for variant in {home_str, home_str.replace("\\", "/")}:
            if variant and len(variant) > 3:
                cleaned = cleaned.replace(variant, "<USER_HOME>")
    except Exception:
        pass
    for pattern, replacement in _SECRET_SCRUB_PATTERNS:
        cleaned = pattern.sub(replacement, cleaned)
    try:
        user = getpass.getuser()
        if user and len(user) >= 3 and user.lower() not in {"root", "user", "admin", "runner"}:
            cleaned = re.sub(rf"\b{re.escape(user)}\b", "<USER>", cleaned)
    except Exception:
        pass
    cleaned = cleaned.strip()
    if max_len > 0 and len(cleaned) > max_len:
        cleaned = cleaned[: max_len - 3] + "..."
    return cleaned


def percentile(values: Sequence[float], pct: float) -> float:
    """Compute linear-interpolated percentile in [0, 100]."""
    if not values:
        return 0.0
    ordered = sorted(float(v) for v in values)
    if len(ordered) == 1:
        return ordered[0]
    rank = (max(0.0, min(100.0, pct)) / 100.0) * (len(ordered) - 1)
    lo = int(math.floor(rank))
    hi = int(math.ceil(rank))
    if lo == hi:
        return ordered[lo]
    frac = rank - lo
    return ordered[lo] + (ordered[hi] - ordered[lo]) * frac


def compute_latency_stats(
    samples_ms: Sequence[float],
    *,
    baseline_ms: float | None = None,
) -> dict[str, float | None]:
    """Compute min, median, p95, max, and optional speedup_vs_baseline."""
    if not samples_ms:
        return {
            "min_ms": 0.0,
            "median_ms": 0.0,
            "p95_ms": 0.0,
            "max_ms": 0.0,
            "speedup_vs_baseline": None,
        }
    vals = [round(float(v), 3) for v in samples_ms]
    median_val = round(percentile(vals, 50.0), 3)
    speedup: float | None = None
    if baseline_ms is not None and median_val > 0.0:
        speedup = round(float(baseline_ms) / median_val, 2)
    return {
        "min_ms": round(min(vals), 3),
        "median_ms": median_val,
        "p95_ms": round(percentile(vals, 95.0), 3),
        "max_ms": round(max(vals), 3),
        "speedup_vs_baseline": speedup,
    }


def _detect_git_sha(repo_root: Path) -> str:
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "HEAD"],
            capture_output=True,
            text=True,
            timeout=10,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def _detect_fractalpus_version(repo_root: Path) -> str:
    init_py = repo_root / "fractalpus" / "__init__.py"
    if init_py.is_file():
        try:
            text = init_py.read_text(encoding="utf-8", errors="ignore")
            match = re.search(r'__version__\s*=\s*["\']([^"\']+)["\']', text)
            if match:
                return match.group(1)
        except OSError:
            pass
    env = _repo_python_env(repo_root)
    try:
        proc = subprocess.run(
            [sys.executable, "-c", "import fractalpus; print(getattr(fractalpus, '__version__', 'unknown'))"],
            env=env,
            capture_output=True,
            text=True,
            timeout=15,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            return proc.stdout.strip().splitlines()[-1].strip()
    except (OSError, subprocess.SubprocessError):
        pass
    return "unknown"


def _repo_python_env(repo_root: Path) -> dict[str, str]:
    env = dict(os.environ)
    existing_pp = env.get("PYTHONPATH", "")
    repo_str = str(repo_root.resolve())
    env["PYTHONPATH"] = f"{repo_str}{os.pathsep}{existing_pp}" if existing_pp else repo_str
    env["PYTHONUTF8"] = "1"
    return env


def _run_timed_subprocess(
    cmd: Sequence[str],
    *,
    cwd: Path,
    env: Mapping[str, str],
    stdin_text: str | None = None,
    timeout_sec: float = 60.0,
) -> tuple[int, float, str, str, str | None]:
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            list(cmd),
            input=stdin_text,
            cwd=str(cwd),
            env=dict(env),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_sec,
            check=False,
        )
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return proc.returncode, round(elapsed_ms, 3), proc.stdout or "", proc.stderr or "", None
    except subprocess.TimeoutExpired:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return 124, round(elapsed_ms, 3), "", "", f"timeout_after_{timeout_sec}s"
    except OSError as exc:
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        return 127, round(elapsed_ms, 3), "", "", f"{type(exc).__name__}:{exc}"


def bench_session_start_hook(repo_root: Path, *, runs: int = 10) -> dict[str, Any]:
    """Bench 1: 10 consecutive SessionStart hook subprocess invocations."""
    hook_path = repo_root / "hooks" / "session_start.py"
    if not hook_path.is_file():
        return {
            "status": "failed",
            "runs_requested": runs,
            "runs_ms": [],
            "exit_codes": [],
            "min_ms": 0.0,
            "median_ms": 0.0,
            "p95_ms": 0.0,
            "max_ms": 0.0,
            "baseline_ms": BASELINE_SESSION_START_MS,
            "target_ms": TARGET_SESSION_START_MS,
            "speedup_vs_baseline": None,
            "target_met": False,
            "has_current_md": False,
            "error": "hooks/session_start.py not found",
        }

    payload = json.dumps(
        {
            "event": "SessionStart",
            "workspaceRoots": [str(repo_root)],
            "conversationId": "bench-v16-session-start",
        }
    )
    env = _repo_python_env(repo_root)
    runs_ms: list[float] = []
    exit_codes: list[int] = []
    errors: list[str] = []

    for _ in range(max(1, runs)):
        rc, elapsed_ms, _stdout, stderr, exc_err = _run_timed_subprocess(
            [sys.executable, str(hook_path)],
            cwd=repo_root,
            env=env,
            stdin_text=payload,
            timeout_sec=30.0,
        )
        runs_ms.append(elapsed_ms)
        exit_codes.append(rc)
        if exc_err:
            errors.append(scrub_text(exc_err, repo_root=repo_root, max_len=200))
        elif rc != 0:
            errors.append(scrub_text(stderr or f"exit_code={rc}", repo_root=repo_root, max_len=200))

    stats = compute_latency_stats(runs_ms, baseline_ms=BASELINE_SESSION_START_MS)
    all_ok = all(code == 0 for code in exit_codes)
    median_ms = float(stats["median_ms"] or 0.0)
    return {
        "status": "pass" if all_ok else "failed",
        "runs_requested": runs,
        "runs_ms": runs_ms,
        "exit_codes": exit_codes,
        "min_ms": stats["min_ms"],
        "median_ms": stats["median_ms"],
        "p95_ms": stats["p95_ms"],
        "max_ms": stats["max_ms"],
        "baseline_ms": BASELINE_SESSION_START_MS,
        "target_ms": TARGET_SESSION_START_MS,
        "speedup_vs_baseline": stats["speedup_vs_baseline"],
        "target_met": bool(all_ok and median_ms < TARGET_SESSION_START_MS),
        "has_current_md": (repo_root / ".ops" / "CURRENT.md").is_file(),
        "error": "; ".join(errors[:3]) if errors else None,
    }


def bench_cli_warp_speed(
    repo_root: Path,
    *,
    warm_runs: int = 5,
    git_sha: str = "unknown",
    fractalpus_version: str = "unknown",
) -> dict[str, Any]:
    """Bench 2: Cold + warm CLI latency for --help, status, doctor, capabilities."""
    commands = (
        ("--help", ["--help"]),
        ("status", ["status"]),
        ("doctor", ["doctor"]),
        ("capabilities", ["capabilities"]),
    )
    env = _repo_python_env(repo_root)
    entrypoint_path = shutil.which("fractalpus")
    invocation_mode = "python -m fractalpus (PYTHONPATH=<REPO_ROOT>)"
    results: dict[str, dict[str, Any]] = {}
    all_ok = True

    for label, cli_args in commands:
        cmd = [sys.executable, "-m", "fractalpus", *cli_args]
        cold_rc, cold_ms, _out, cold_err, cold_exc = _run_timed_subprocess(
            cmd,
            cwd=repo_root,
            env=env,
            timeout_sec=60.0,
        )
        warm_ms_list: list[float] = []
        exit_codes = [cold_rc]
        errors: list[str] = []
        if cold_exc:
            errors.append(scrub_text(cold_exc, repo_root=repo_root, max_len=200))
        elif cold_rc != 0:
            errors.append(scrub_text(cold_err or f"cold_exit={cold_rc}", repo_root=repo_root, max_len=200))

        for _ in range(max(1, warm_runs)):
            rc, elapsed_ms, _wout, werr, wexc = _run_timed_subprocess(
                cmd,
                cwd=repo_root,
                env=env,
                timeout_sec=60.0,
            )
            warm_ms_list.append(elapsed_ms)
            exit_codes.append(rc)
            if wexc:
                errors.append(scrub_text(wexc, repo_root=repo_root, max_len=200))
            elif rc != 0:
                errors.append(scrub_text(werr or f"warm_exit={rc}", repo_root=repo_root, max_len=200))

        stats = compute_latency_stats(warm_ms_list)
        cmd_ok = all(code == 0 for code in exit_codes)
        if not cmd_ok:
            all_ok = False
        results[label] = {
            "command": f"fractalpus {' '.join(cli_args)}",
            "status": "pass" if cmd_ok else "failed",
            "cold_ms": cold_ms,
            "warm_runs_ms": warm_ms_list,
            "warm_min_ms": stats["min_ms"],
            "warm_median_ms": stats["median_ms"],
            "warm_p95_ms": stats["p95_ms"],
            "warm_max_ms": stats["max_ms"],
            "exit_codes": exit_codes,
            "error": "; ".join(errors[:2]) if errors else None,
        }

    return {
        "status": "pass" if all_ok else "failed",
        "invocation_mode": invocation_mode,
        "console_entrypoint_present": bool(entrypoint_path),
        "fractalpus_version": fractalpus_version,
        "git_sha": git_sha,
        "warm_runs_per_command": warm_runs,
        "commands": results,
    }


def _ensure_repo_on_sys_path(repo_root: Path) -> None:
    repo_str = str(repo_root.resolve())
    if repo_str not in sys.path:
        sys.path.insert(0, repo_str)


def bench_smartscript_jev_openrouter(repo_root: Path) -> dict[str, Any]:
    """Bench 3: Upstream smartscript-depot + hosted jev-1.16.0 + OpenRouter :floor."""
    _ensure_repo_on_sys_path(repo_root)

    depot_info: dict[str, Any] = {
        "status": "failed",
        "available": False,
        "version": None,
        "smartscript_base_ok": False,
        "error": None,
    }
    try:
        import smartscript_depot  # noqa: PLC0415
        from fractalpus.smartscripts.base import SmartScript  # noqa: PLC0415

        depot_info["available"] = True
        depot_info["version"] = str(getattr(smartscript_depot, "__version__", "unknown"))
        depot_info["smartscript_base_ok"] = SmartScript is not None
        depot_info["status"] = "pass" if depot_info["smartscript_base_ok"] else "failed"
    except Exception as exc:
        depot_info["error"] = scrub_text(f"{type(exc).__name__}: {exc}", repo_root=repo_root, max_len=240)

    # 3b. Hosted jev-1.16.0 System-1 gate
    jev_info: dict[str, Any] = {
        "status": "failed",
        "model": "jev-1.16.0",
        "call_id": None,
        "http_status": None,
        "latency_ms": 0.0,
        "decision_status": None,
        "answer": None,
        "probability": None,
        "cost_usd": None,
        "error": None,
    }
    t_jev = time.perf_counter()
    try:
        from fractalpus.budget.ledger import HOSTED_JEV_MODEL_ID  # noqa: PLC0415
        from fractalpus.smartscripts.jev_s1_adapter import ask_s1_pack  # noqa: PLC0415

        jev_info["model"] = str(HOSTED_JEV_MODEL_ID)
        decision = ask_s1_pack(
            {
                "task": "V16 live crucible readiness probe",
                "component": "smartscripts_s1_gate",
            },
            [
                {
                    "id": "probe_actionable",
                    "type": "noul",
                    "question": "Is a read-only repository health benchmark safe to run?",
                }
            ],
            model=HOSTED_JEV_MODEL_ID,
            caller_scope="fractalpus.bench.v16_live_receipts",
        )
        jev_info["latency_ms"] = round((time.perf_counter() - t_jev) * 1000.0, 3)
        jev_info["decision_status"] = getattr(decision, "status", None)
        jev_info["call_id"] = getattr(decision, "call_id", None) or None
        raw_cost = getattr(decision, "cost_usd", None)
        if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
            jev_info["cost_usd"] = round(float(raw_cost), 8)
        ans = getattr(decision, "answer", None)
        if isinstance(ans, Mapping):
            jev_info["answer"] = {
                str(k): scrub_text(str(v), repo_root=repo_root, max_len=120) if isinstance(v, str) else v
                for k, v in ans.items()
            }
            for pk in ("probability", "prob", "score", "confidence", "p"):
                pv = ans.get(pk)
                if isinstance(pv, (int, float)) and not isinstance(pv, bool):
                    jev_info["probability"] = round(float(pv), 6)
                    break
        elif ans is not None:
            jev_info["answer"] = scrub_text(str(ans), repo_root=repo_root, max_len=160)
        raw_dec = getattr(decision, "raw_decision", None)
        if isinstance(raw_dec, Mapping):
            if jev_info["http_status"] is None and isinstance(raw_dec.get("http_status"), int):
                jev_info["http_status"] = int(raw_dec["http_status"])
            if jev_info["probability"] is None:
                for pk in ("probability", "prob", "score", "confidence", "p"):
                    pv = raw_dec.get(pk)
                    if isinstance(pv, (int, float)) and not isinstance(pv, bool):
                        jev_info["probability"] = round(float(pv), 6)
                        break
        err = getattr(decision, "error", None)
        if err:
            jev_info["error"] = scrub_text(str(err), repo_root=repo_root, max_len=240)
        if jev_info["decision_status"] == "ok" and jev_info["call_id"]:
            jev_info["status"] = "pass"
    except Exception as exc:
        jev_info["latency_ms"] = round((time.perf_counter() - t_jev) * 1000.0, 3)
        jev_info["error"] = scrub_text(f"{type(exc).__name__}: {exc}", repo_root=repo_root, max_len=240)

    # 3c. OpenRouter DeepSeek :floor (sort=price) direct probe + cache hit check
    openrouter_info: dict[str, Any] = {
        "status": "failed",
        "requested_model": DEFAULT_OPENROUTER_FLOOR_MODEL,
        "served_model": None,
        "provider": None,
        "latency_ms": 0.0,
        "cache_hit_first": None,
        "cache_hit_second": None,
        "cache_second_latency_ms": None,
        "input_tokens": None,
        "output_tokens": None,
        "cost_usd": None,
        "error": None,
    }
    try:
        from fractalpus.intel.openrouter_client import (  # noqa: PLC0415
            OpenRouterClient,
            resolve_openrouter_key,
        )

        with tempfile.TemporaryDirectory(prefix="v16_bench_or_") as tmpdir:
            cache_path = Path(tmpdir) / "or_probe.sqlite"
            client = OpenRouterClient(
                api_key=resolve_openrouter_key(),
                default_model=DEFAULT_OPENROUTER_FLOOR_MODEL,
                cache_path=cache_path,
                cache_enabled=True,
                fail_open=True,
            )
            if not client.has_api_key():
                openrouter_info["error"] = "openrouter_api_key_missing"
            else:
                messages = [
                    {"role": "system", "content": "Return compact JSON with key ok=true and label."},
                    {"role": "user", "content": "V16 live crucible ping. Respond with {\"ok\":true,\"label\":\"pong\"}."},
                ]
                t_or1 = time.perf_counter()
                res1, raw1 = client._execute_completion(
                    messages,
                    model=DEFAULT_OPENROUTER_FLOOR_MODEL,
                    temperature=0.0,
                    provider={"sort": "price"},
                    use_cache=True,
                )
                openrouter_info["latency_ms"] = round((time.perf_counter() - t_or1) * 1000.0, 3)
                openrouter_info["cache_hit_first"] = bool(getattr(res1, "cache_hit", False))
                openrouter_info["served_model"] = getattr(res1, "model", None) or None
                openrouter_info["input_tokens"] = getattr(res1, "input_tokens", None)
                openrouter_info["output_tokens"] = getattr(res1, "output_tokens", None)
                raw_cost = getattr(res1, "cost_usd", None)
                if isinstance(raw_cost, (int, float)) and not isinstance(raw_cost, bool):
                    openrouter_info["cost_usd"] = round(float(raw_cost), 8)
                if isinstance(raw1, Mapping):
                    prov = raw1.get("provider")
                    if prov:
                        openrouter_info["provider"] = str(prov)
                if getattr(res1, "ok", False):
                    openrouter_info["status"] = "pass"
                    t_or2 = time.perf_counter()
                    res2, _raw2 = client._execute_completion(
                        messages,
                        model=DEFAULT_OPENROUTER_FLOOR_MODEL,
                        temperature=0.0,
                        provider={"sort": "price"},
                        use_cache=True,
                    )
                    openrouter_info["cache_second_latency_ms"] = round((time.perf_counter() - t_or2) * 1000.0, 3)
                    openrouter_info["cache_hit_second"] = bool(getattr(res2, "cache_hit", False))
                else:
                    openrouter_info["error"] = scrub_text(
                        str(getattr(res1, "error", None) or "openrouter_call_failed"),
                        repo_root=repo_root,
                        max_len=240,
                    )
    except Exception as exc:
        openrouter_info["error"] = scrub_text(f"{type(exc).__name__}: {exc}", repo_root=repo_root, max_len=240)

    # 3d. SmartScriptAgenticEngine end-to-end live probe
    engine_info: dict[str, Any] = {
        "status": "failed",
        "served_model": None,
        "jev_call_ids": [],
        "turns": 0,
        "tools_invoked": [],
        "cache_hits": 0,
        "latency_ms": 0.0,
        "answer_snippet": "",
        "error": None,
    }
    try:
        from fractalpus.smartscripts.agentic_engine import SmartScriptAgenticEngine  # noqa: PLC0415

        with tempfile.TemporaryDirectory(prefix="v16_bench_eng_") as tmpdir:
            engine = SmartScriptAgenticEngine(
                repo_root=repo_root,
                model=DEFAULT_OPENROUTER_FLOOR_MODEL,
                jev_pre_gate=True,
                doctrine_gate=False,
                cache_path=Path(tmpdir) / "engine_cache.sqlite",
                use_cache=True,
                max_turns=3,
            )
            receipt = engine.run(
                "List the single file name you see at the repository root that defines Python packaging metadata (do not modify any files)."
            )
            engine_info["served_model"] = receipt.served_model or None
            engine_info["jev_call_ids"] = list(receipt.jev_call_ids)
            engine_info["turns"] = int(receipt.turns)
            engine_info["tools_invoked"] = list(receipt.tools_invoked)
            engine_info["cache_hits"] = int(receipt.cache_hits)
            engine_info["latency_ms"] = round(float(receipt.latency_ms), 3)
            engine_info["answer_snippet"] = scrub_text(receipt.answer or "", repo_root=repo_root, max_len=240)
            if receipt.error:
                engine_info["error"] = scrub_text(str(receipt.error), repo_root=repo_root, max_len=240)
            if receipt.status in {"ok", "completed", "success", "aligned"}:
                engine_info["status"] = "pass"
    except Exception as exc:
        engine_info["error"] = scrub_text(f"{type(exc).__name__}: {exc}", repo_root=repo_root, max_len=240)

    overall_pass = (
        depot_info["status"] == "pass"
        and jev_info["status"] == "pass"
        and openrouter_info["status"] == "pass"
    )
    return {
        "status": "pass" if overall_pass else "failed",
        "smartscript_depot": depot_info,
        "hosted_jev": jev_info,
        "openrouter_floor": openrouter_info,
        "agentic_engine": engine_info,
    }


def bench_doctrine_and_handoff(repo_root: Path) -> dict[str, Any]:
    """Bench 4: Read-only/dry-run checks for Doctrine (#3747) & Lossless Handoff (#3773)."""
    env = _repo_python_env(repo_root)
    probes = (
        ("doctrine_show", ["doctrine", "show", "--repo", str(repo_root), "--json"]),
        ("doctrine_render", ["doctrine", "render", "--repo", str(repo_root)]),
        ("doctrine_capture_dry_run", ["doctrine", "capture", "--repo", str(repo_root), "--dry-run", "--json"]),
        ("handoff_compress_benchmark", ["handoff-compress", "benchmark", "--size-kb", "256", "--iterations", "3", "--json"]),
        ("handoff_capsule_help", ["handoff-capsule", "verify", "--help"]),
    )
    checks: dict[str, dict[str, Any]] = {}
    all_ok = True

    for key, cli_args in probes:
        cmd = [sys.executable, "-m", "fractalpus", *cli_args]
        display_cmd = scrub_text(f"fractalpus {' '.join(cli_args)}", repo_root=repo_root, max_len=200)
        rc, elapsed_ms, stdout, stderr, exc_err = _run_timed_subprocess(
            cmd,
            cwd=repo_root,
            env=env,
            timeout_sec=60.0,
        )
        ok = rc == 0
        if not ok:
            all_ok = False
        raw_out = stdout if stdout.strip() else stderr
        entry: dict[str, Any] = {
            "command": display_cmd,
            "status": "pass" if ok else "failed",
            "exit_code": rc,
            "elapsed_ms": elapsed_ms,
            "output_snippet": scrub_text(raw_out, repo_root=repo_root, max_len=360),
            "error": scrub_text(exc_err or (stderr if not ok else ""), repo_root=repo_root, max_len=240) or None,
        }
        if ok and "--json" in cli_args and stdout.strip().startswith("{"):
            try:
                parsed = json.loads(stdout)
                if key == "doctrine_show":
                    principles = parsed.get("principles") if isinstance(parsed, Mapping) else None
                    if isinstance(principles, list):
                        entry["principle_count"] = len(principles)
                elif key == "doctrine_capture_dry_run" and isinstance(parsed, Mapping):
                    entry["capture_status"] = parsed.get("status")
                elif key == "handoff_compress_benchmark" and isinstance(parsed, Mapping):
                    entry["benchmark_passed"] = bool(parsed.get("passed", False))
                    t_sec = parsed.get("transcript")
                    h_sec = parsed.get("shift_handoff_json")
                    if isinstance(t_sec, Mapping):
                        entry["transcript_avg_ms"] = t_sec.get("avg_ms")
                    if isinstance(h_sec, Mapping):
                        entry["shift_handoff_avg_ms"] = h_sec.get("avg_ms")
            except (json.JSONDecodeError, ValueError):
                pass
        checks[key] = entry

    return {
        "status": "pass" if all_ok else "failed",
        "checks": checks,
    }


def run_live_suite(repo_root: Path, *, session_runs: int = 10, cli_warm_runs: int = 5) -> dict[str, Any]:
    """Execute all 4 live benchmarks and return a schema-versioned receipt dictionary."""
    git_sha = _detect_git_sha(repo_root)
    fp_version = _detect_fractalpus_version(repo_root)
    return {
        "schema_version": SCHEMA_VERSION,
        "git_sha": git_sha,
        "timestamp_utc": datetime.now(timezone.utc).isoformat(),
        "python_version": platform.python_version(),
        "platform": platform.platform(),
        "fractalpus_version": fp_version,
        "session_start_hook": bench_session_start_hook(repo_root, runs=session_runs),
        "cli_warp_speed": bench_cli_warp_speed(
            repo_root,
            warm_runs=cli_warm_runs,
            git_sha=git_sha,
            fractalpus_version=fp_version,
        ),
        "smartscript_jev_openrouter": bench_smartscript_jev_openrouter(repo_root),
        "doctrine_and_handoff": bench_doctrine_and_handoff(repo_root),
    }


def validate_receipt_schema(data: Any) -> list[str]:
    """Validate a receipt dict against schema requirements; return list of error strings."""
    errors: list[str] = []
    if not isinstance(data, Mapping):
        return ["root must be a JSON object"]

    for field in ("schema_version", "git_sha", "timestamp_utc", "python_version", "platform", "fractalpus_version"):
        val = data.get(field)
        if not isinstance(val, str) or not val.strip():
            errors.append(f"missing or invalid string field: {field}")

    for section in REQUIRED_BENCH_SECTIONS:
        sec_obj = data.get(section)
        if not isinstance(sec_obj, Mapping):
            errors.append(f"missing or invalid object section: {section}")
            continue
        status = sec_obj.get("status")
        if not isinstance(status, str) or status not in {"pass", "failed", "skipped"}:
            errors.append(f"{section}.status must be pass|failed|skipped")

    ss = data.get("session_start_hook")
    if isinstance(ss, Mapping):
        for list_field in ("runs_ms", "exit_codes"):
            if not isinstance(ss.get(list_field), list):
                errors.append(f"session_start_hook.{list_field} must be a list")
        for num_field in ("min_ms", "median_ms", "p95_ms", "max_ms", "baseline_ms"):
            val = ss.get(num_field)
            if not isinstance(val, (int, float)) or isinstance(val, bool):
                errors.append(f"session_start_hook.{num_field} must be numeric")

    cli = data.get("cli_warp_speed")
    if isinstance(cli, Mapping) and not isinstance(cli.get("commands"), Mapping):
        errors.append("cli_warp_speed.commands must be an object")

    sjo = data.get("smartscript_jev_openrouter")
    if isinstance(sjo, Mapping):
        for sub in ("smartscript_depot", "hosted_jev", "openrouter_floor"):
            if not isinstance(sjo.get(sub), Mapping):
                errors.append(f"smartscript_jev_openrouter.{sub} must be an object")

    dh = data.get("doctrine_and_handoff")
    if isinstance(dh, Mapping) and not isinstance(dh.get("checks"), Mapping):
        errors.append("doctrine_and_handoff.checks must be an object")

    return errors


def load_optional_bloodshot(path: str | Path | None) -> dict[str, Any] | None:
    """Load an optional external Bloodshot JSON receipt without failing if absent."""
    if not path:
        return None
    p = Path(path)
    if not p.is_file():
        return None
    try:
        raw = json.loads(p.read_text(encoding="utf-8-sig"))
    except (OSError, json.JSONDecodeError, ValueError):
        return None
    return dict(raw) if isinstance(raw, Mapping) else None


def render_markdown(receipt: Mapping[str, Any], *, bloodshot: Mapping[str, Any] | None = None) -> str:
    """Render clean Markdown summary tables from a receipt dict."""
    lines: list[str] = [
        "# V16 Core Organ Crucible Receipts",
        "",
        f"- **Schema**: `{receipt.get('schema_version', 'unknown')}`",
        f"- **Git SHA**: `{receipt.get('git_sha', 'unknown')}`",
        f"- **Fractalpus Version**: `{receipt.get('fractalpus_version', 'unknown')}`",
        f"- **Python / Platform**: `{receipt.get('python_version', 'unknown')}` / `{receipt.get('platform', 'unknown')}`",
        f"- **Timestamp (UTC)**: `{receipt.get('timestamp_utc', 'unknown')}`",
        "",
    ]

    ss = receipt.get("session_start_hook") or {}
    lines.extend(
        [
            "## 1. SessionStart Hook Latency",
            "",
            "| Metric | Value |",
            "| --- | --- |",
            f"| Status | `{ss.get('status', 'unknown')}` |",
            f"| Baseline (pre-V16) | `{ss.get('baseline_ms', BASELINE_SESSION_START_MS)} ms` |",
            f"| Min / Median / p95 / Max | `{ss.get('min_ms')}` / `{ss.get('median_ms')}` / `{ss.get('p95_ms')}` / `{ss.get('max_ms')} ms` |",
            f"| Speedup vs Baseline | `{ss.get('speedup_vs_baseline')}x` |",
            f"| Target `<100ms` Met | `{ss.get('target_met')}` |",
            "",
        ]
    )

    cli = receipt.get("cli_warp_speed") or {}
    lines.extend(
        [
            "## 2. CLI Warp Speed (V16-3)",
            "",
            f"- **Invocation Mode**: `{cli.get('invocation_mode', 'unknown')}`",
            "",
            "| Command | Status | Cold (ms) | Warm Min (ms) | Warm Median (ms) | Warm p95 (ms) | Warm Max (ms) |",
            "| --- | --- | --- | --- | --- | --- | --- |",
        ]
    )
    for label, entry in (cli.get("commands") or {}).items():
        if isinstance(entry, Mapping):
            lines.append(
                f"| `{entry.get('command', label)}` | `{entry.get('status')}` | "
                f"`{entry.get('cold_ms')}` | `{entry.get('warm_min_ms')}` | "
                f"`{entry.get('warm_median_ms')}` | `{entry.get('warm_p95_ms')}` | `{entry.get('warm_max_ms')}` |"
            )
    lines.append("")

    sjo = receipt.get("smartscript_jev_openrouter") or {}
    depot = sjo.get("smartscript_depot") or {}
    jev = sjo.get("hosted_jev") or {}
    or_sec = sjo.get("openrouter_floor") or {}
    eng = sjo.get("agentic_engine") or {}
    lines.extend(
        [
            "## 3. SmartScript-Depot + Hosted Jev + OpenRouter `:floor`",
            "",
            "| Component | Status | Model / Version | Latency (ms) | Key Receipt |",
            "| --- | --- | --- | --- | --- |",
            f"| `smartscript-depot` | `{depot.get('status')}` | `{depot.get('version')}` | `-` | `available={depot.get('available')}` |",
            f"| Hosted Jev S1 | `{jev.get('status')}` | `{jev.get('model')}` | `{jev.get('latency_ms')}` | `call_id={jev.get('call_id')}` |",
            f"| OpenRouter `:floor` | `{or_sec.get('status')}` | `{or_sec.get('served_model') or or_sec.get('requested_model')}` | `{or_sec.get('latency_ms')}` | `tokens={or_sec.get('input_tokens')}/{or_sec.get('output_tokens')}, cost_usd={or_sec.get('cost_usd')}` |",
            f"| `SmartScriptAgenticEngine` | `{eng.get('status')}` | `{eng.get('served_model')}` | `{eng.get('latency_ms')}` | `turns={eng.get('turns')}, jev_calls={len(eng.get('jev_call_ids') or [])}` |",
            "",
        ]
    )

    dh = receipt.get("doctrine_and_handoff") or {}
    lines.extend(
        [
            "## 4. Living Doctrine (#3747) & Lossless Shift Handoff (#3773)",
            "",
            "| Probe | Status | Exit | Elapsed (ms) | Note |",
            "| --- | --- | --- | --- | --- |",
        ]
    )
    for key, entry in (dh.get("checks") or {}).items():
        if isinstance(entry, Mapping):
            note = entry.get("error") or entry.get("capture_status") or (
                f"principles={entry['principle_count']}" if "principle_count" in entry else (
                    f"passed={entry['benchmark_passed']}" if "benchmark_passed" in entry else "ok"
                )
            )
            lines.append(
                f"| `{key}` | `{entry.get('status')}` | `{entry.get('exit_code')}` | `{entry.get('elapsed_ms')}` | `{note}` |"
            )
    lines.append("")

    if bloodshot is not None:
        lines.extend(
            [
                "## 5. Bloodshot Render Benchmark (Merged)",
                "",
                "| Field | Value |",
                "| --- | --- |",
            ]
        )
        for k, v in list(bloodshot.items())[:12]:
            lines.append(f"| `{k}` | `{scrub_text(str(v), max_len=120)}` |")
        lines.append("")

    return "\n".join(lines).rstrip() + "\n"


def _write_json_atomic(path: Path, payload: Mapping[str, Any]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    with tempfile.NamedTemporaryFile(
        mode="w",
        encoding="utf-8",
        dir=str(path.parent),
        prefix=f".{path.name}_",
        suffix=".tmp",
        delete=False,
    ) as fh:
        tmp = Path(fh.name)
        json.dump(payload, fh, indent=2, ensure_ascii=False)
        fh.write("\n")
    os.replace(tmp, path)


def build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        description="V16 Core Organ Crucible, timing benchmarks, and reproducible receipt runner."
    )
    parser.add_argument("--repo-root", default=None, help="Target repository root (default: parent of scripts/).")
    parser.add_argument("--run-live", action="store_true", help="Execute all 4 live benchmarks.")
    parser.add_argument("--session-runs", type=int, default=10, help="Consecutive SessionStart runs (default: 10).")
    parser.add_argument("--cli-warm-runs", type=int, default=5, help="Warm CLI runs per command (default: 5).")
    parser.add_argument("--output-json", default=None, help="Write structured receipt JSON to this path.")
    parser.add_argument("--input-json", default=None, help="Load existing receipt JSON for --render-markdown.")
    parser.add_argument("--render-markdown", action="store_true", help="Render Markdown summary tables to stdout.")
    parser.add_argument(
        "--merge-bloodshot-json",
        default=None,
        help="Optional external Bloodshot render benchmark JSON to merge (ignored if absent).",
    )
    parser.add_argument("--check-schema", default=None, help="Validate a receipt JSON file against the schema.")
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = build_parser()
    args = parser.parse_args(argv)

    if args.check_schema:
        target = Path(args.check_schema)
        if not target.is_file():
            print(f"SCHEMA FAIL: file not found: {target}", file=sys.stderr)
            return 1
        try:
            payload = json.loads(target.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError, ValueError) as exc:
            print(f"SCHEMA FAIL: invalid JSON: {exc}", file=sys.stderr)
            return 1
        errs = validate_receipt_schema(payload)
        if errs:
            for err in errs:
                print(f"SCHEMA FAIL: {err}", file=sys.stderr)
            return 1
        print(f"SCHEMA OK: {target.name} ({payload.get('schema_version')})")
        return 0

    default_root = Path(__file__).resolve().parent.parent
    repo_root = Path(args.repo_root).resolve() if args.repo_root else default_root
    receipt: dict[str, Any] | None = None

    if args.run_live:
        receipt = run_live_suite(
            repo_root,
            session_runs=max(1, int(args.session_runs)),
            cli_warm_runs=max(1, int(args.cli_warm_runs)),
        )
    elif args.input_json:
        in_path = Path(args.input_json)
        if not in_path.is_file():
            print(f"ERROR: input JSON not found: {in_path}", file=sys.stderr)
            return 1
        receipt = json.loads(in_path.read_text(encoding="utf-8-sig"))
    else:
        parser.print_help()
        return 2

    bloodshot = load_optional_bloodshot(args.merge_bloodshot_json)
    if bloodshot is not None and receipt is not None:
        receipt["bloodshot_merged"] = bloodshot

    if args.output_json and receipt is not None:
        _write_json_atomic(Path(args.output_json), receipt)

    if args.render_markdown and receipt is not None:
        sys.stdout.write(render_markdown(receipt, bloodshot=bloodshot))
        sys.stdout.flush()

    return 0


if __name__ == "__main__":
    raise SystemExit(main())
