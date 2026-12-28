"""3-Arena External Gauntlet adapters (Polyglot Coding, Visual Actuation, Repo Transfer).

Each arena runs in isolated temporary workspaces, collects blind submissions
through :class:`BlindTokenVault` without exposing cohort identity or ground
truth, and grades every artifact with real deterministic verification.
"""

from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import random
import re
import subprocess
import tempfile
import time
from typing import Any
import urllib.error
import urllib.request

from benchmarks.cartridge_transfer.runner import (
    TamperedCartridgeError,
    build_default_task_suite,
    compute_token_cost_usd,
    evolve_repo_a_cartridge,
    import_cartridge_into_repo_b,
    verify_cartridge_integrity,
)
from benchmarks.polyglot_crucibles.fixtures import materialize_sandbox
from benchmarks.screenspot.fixtures import build_screenspot_suite
from fractalpus.cul.grounding_cascade import (
    decode_image_rgb,
    parse_dense_ui_regions,
    resolve_tier0_axtree,
    resolve_tier1_visual_local,
)
from fractalpus.cul.jev_vision_pyramid import compute_iou

from .blind_grader import (
    BlindGrade,
    BlindSubmission,
    BlindTokenVault,
    grade_blind_batch,
    unblind_grades,
)
from .contracts import (
    ARENA_POLYGLOT_CODING,
    ARENA_REPO_TRANSFER,
    ARENA_VISUAL_ACTUATION,
    COHORT_BASELINE,
    COHORT_TREATMENT,
    PROVENANCE_LIVE_EXECUTION,
    PROVENANCE_LOCAL_FIXTURE,
    ArenaTaskResult,
    CohortMetrics,
    resolve_jev_endpoint,
    resolve_jev_model,
    resolve_openrouter_endpoint,
    resolve_openrouter_s2_model,
)


_SANDBOX_ENV_ALLOWLIST: tuple[str, ...] = (
    "PATH",
    "SYSTEMROOT",
    "WINDIR",
    "COMSPEC",
    "PATHEXT",
    "TEMP",
    "TMP",
    "HOME",
    "USERPROFILE",
    "LANG",
    "LC_ALL",
)


def _scrubbed_env() -> dict[str, str]:
    """Return a minimal allowlisted process environment for isolated sandbox checks."""
    env = {k: os.environ[k] for k in _SANDBOX_ENV_ALLOWLIST if k in os.environ}
    env["PYTHONPATH"] = ""
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    return env


def _is_protected_grader_path(rel_path: str) -> bool:
    """Return True if rel_path targets a test/grader file that model edits must not modify."""
    norm = rel_path.replace("\\", "/").lstrip("./").lower()
    parts = [p for p in norm.split("/") if p]
    if not parts:
        return True
    if any(p in {"tests", "test", "__tests__"} for p in parts[:-1]):
        return True
    name = parts[-1]
    if name.startswith("test_") or name.endswith(("_test.py", "_test.js", "_test.ts", "_test.rs", ".test.js", ".test.ts")):
        return True
    return False


def _run_sandbox_command(
    cwd: Path,
    command: tuple[str, ...],
    *,
    timeout_s: float = 30.0,
) -> tuple[int, str, str, float]:
    """Execute a sandbox verification command with an explicit deadline and measure real wall time."""
    t0 = time.perf_counter()
    try:
        proc = subprocess.run(
            list(command),
            cwd=str(cwd),
            env=_scrubbed_env(),
            capture_output=True,
            text=True,
            timeout=timeout_s,
            check=False,
        )
        elapsed_s = time.perf_counter() - t0
        return proc.returncode, proc.stdout, proc.stderr, elapsed_s
    except subprocess.TimeoutExpired:
        elapsed_s = time.perf_counter() - t0
        return 124, "", f"sandbox command timed out after {timeout_s}s", elapsed_s


def _extract_json_object(text: str) -> dict[str, Any]:
    """Parse a JSON object from raw text or a markdown code fence."""
    stripped = text.strip()
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass

    fence_match = re.search(r"```(?:json)?\s*(\{.*?\})\s*```", stripped, flags=re.DOTALL)
    if fence_match:
        parsed = json.loads(fence_match.group(1))
        if isinstance(parsed, dict):
            return parsed

    start = stripped.find("{")
    end = stripped.rfind("}")
    if start != -1 and end > start:
        parsed = json.loads(stripped[start : end + 1])
        if isinstance(parsed, dict):
            return parsed
    raise ValueError("No valid JSON object found in model response")


def _call_openrouter_live(
    messages: list[dict[str, Any]],
    *,
    api_key: str | None = None,
    model: str | None = None,
    endpoint: str | None = None,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Execute a live OpenRouter chat completion call via stdlib urllib (zero max_tokens/USD caps)."""
    from fractalpus.budget.ledger import (
        OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M,
        OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M,
    )

    key = (api_key if api_key is not None else os.environ.get("OPENROUTER_API_KEY", "")).strip()
    if not key:
        raise RuntimeError("OPENROUTER_API_KEY unset; refusing to fake live LLM pass")

    target_url = endpoint or resolve_openrouter_endpoint()
    target_model = model or resolve_openrouter_s2_model()
    payload = {
        "model": target_model,
        "messages": messages,
        "provider": {"sort": "price"},
    }
    body_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        target_url,
        data=body_bytes,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw_bytes = resp.read()
    latency_s = time.perf_counter() - t0
    response_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    raw = json.loads(raw_bytes.decode("utf-8"))

    usage = raw.get("usage") if isinstance(raw.get("usage"), dict) else {}
    raw_cost = usage.get("cost_usd", usage.get("cost"))
    if isinstance(raw_cost, (int, float)):
        cost_usd = float(raw_cost)
    else:
        prompt_tokens = float(usage.get("prompt_tokens") or 0.0)
        completion_tokens = float(usage.get("completion_tokens") or 0.0)
        cost_usd = (
            (prompt_tokens / 1_000_000.0) * float(OPENROUTER_DEEPSEEK_V41_1214_INPUT_USD_PER_1M)
            + (completion_tokens / 1_000_000.0) * float(OPENROUTER_DEEPSEEK_V41_1214_OUTPUT_USD_PER_1M)
        )

    choices = raw.get("choices") or []
    content = ""
    if choices and isinstance(choices[0], dict):
        msg = choices[0].get("message")
        if isinstance(msg, dict):
            content = str(msg.get("content") or "")

    return {
        "request_id": str(raw.get("id") or ""),
        "content": content,
        "response_sha256": response_sha256,
        "latency_s": latency_s,
        "cost_usd": cost_usd,
        "usage": usage,
        "model": str(raw.get("model") or target_model),
        "raw": raw,
    }


def _call_jev_live(
    payload_body: dict[str, Any],
    *,
    api_key: str | None = None,
    model: str | None = None,
    endpoint: str | None = None,
    timeout_s: float = 60.0,
) -> dict[str, Any]:
    """Execute a live Hosted Jev HTTP call via stdlib urllib."""
    key = (api_key if api_key is not None else os.environ.get("JEV_API_KEY", "")).strip()
    if not key:
        raise RuntimeError("JEV_API_KEY unset; refusing to fake live CUL pass")

    target_url = endpoint or resolve_jev_endpoint()
    target_model = model or resolve_jev_model()
    payload = dict(payload_body)
    payload["model"] = target_model

    body_bytes = json.dumps(payload).encode("utf-8")
    req = urllib.request.Request(
        target_url,
        data=body_bytes,
        headers={
            "Authorization": f"Bearer {key}",
            "Content-Type": "application/json",
        },
        method="POST",
    )
    t0 = time.perf_counter()
    with urllib.request.urlopen(req, timeout=timeout_s) as resp:
        raw_bytes = resp.read()
    latency_s = time.perf_counter() - t0
    response_sha256 = hashlib.sha256(raw_bytes).hexdigest()
    raw = json.loads(raw_bytes.decode("utf-8"))

    raw_cost = raw.get("cost_usd", raw.get("cost"))
    if not isinstance(raw_cost, (int, float)) and isinstance(raw.get("usage"), dict):
        raw_cost = raw["usage"].get("cost_usd", raw["usage"].get("cost"))
    cost_usd = float(raw_cost) if isinstance(raw_cost, (int, float)) else 0.0

    return {
        "call_id": str(raw.get("call_id") or raw.get("id") or ""),
        "response_sha256": response_sha256,
        "latency_s": latency_s,
        "cost_usd": cost_usd,
        "pred_point": raw.get("pred_point"),
        "pred_bbox": raw.get("pred_bbox"),
        "region_index": raw.get("region_index"),
        "model": str(raw.get("model") or target_model),
        "raw": raw,
    }


def _collect_sandbox_files(root_dir: Path) -> dict[str, str]:
    """Read text files in a sandbox while skipping VCS/cache directories."""
    excluded_dirs = {".git", "__pycache__", ".pytest_cache", ".mypy_cache"}
    files: dict[str, str] = {}
    for path in sorted(root_dir.rglob("*")):
        if not path.is_file():
            continue
        if any(part in excluded_dirs for part in path.relative_to(root_dir).parts):
            continue
        rel = path.relative_to(root_dir).as_posix()
        try:
            files[rel] = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
    return files


def _normalize_mode(mode: str) -> str:
    if mode not in {"local", "offline", "live"}:
        raise ValueError(f"Unsupported mode {mode!r}; expected 'local', 'offline', or 'live'")
    return "local" if mode == "offline" else mode


def _attempt_live_llm_status() -> tuple[bool, str | None, str | None]:
    """Check whether live OpenRouter LLM execution is configured."""
    model_slug = resolve_openrouter_s2_model()
    api_key = os.environ.get("OPENROUTER_API_KEY", "").strip()
    if not api_key:
        return False, model_slug, "OPENROUTER_API_KEY unset; refusing to fake live LLM pass"
    return True, model_slug, None


def _attempt_live_cul_status() -> tuple[bool, str | None]:
    """Check whether hosted Jev/CUL visual execution is configured."""
    jev_key = os.environ.get("JEV_API_KEY", "").strip()
    if not jev_key:
        return False, "JEV_API_KEY unset; refusing to fake live CUL pass"
    return True, None


def run_polyglot_arena(
    *,
    seed: int = 42,
    mode: str = "local",
    workspace_root: Path | None = None,
) -> list[ArenaTaskResult]:
    """Arena 1: Execute real multi-file polyglot coding bugfix checks in temp sandboxes."""
    mode = _normalize_mode(mode)
    live_ready, live_model, live_reason = (
        _attempt_live_llm_status() if mode == "live" else (False, None, None)
    )
    provenance = PROVENANCE_LIVE_EXECUTION if mode == "live" else PROVENANCE_LOCAL_FIXTURE

    vault = BlindTokenVault(seed=seed + 101)
    submissions: list[BlindSubmission] = []
    timings: dict[tuple[str, str], dict[str, Any]] = {}
    commands_by_task: dict[str, tuple[str, ...]] = {}

    def _execute(root: Path) -> list[ArenaTaskResult]:
        task_id = f"polyglot_python_seed_{seed}"
        cohort_specs = (
            (COHORT_BASELINE, False),
            (COHORT_TREATMENT, True),
        )
        for cohort, apply_fix in cohort_specs:
            sb_dir = root / f"{task_id}_{cohort}"
            sb = materialize_sandbox("python", sb_dir, seed=seed)
            commands_by_task[task_id] = sb.test_command

            t0 = time.perf_counter()
            pre_rc, pre_stdout, pre_stderr, _ = _run_sandbox_command(sb.root_dir, sb.test_command)
            failure_note: str | None = None
            patched_files: list[str] = []
            intervention_credit = 0.0
            cost_usd = 0.0
            cohort_live_verified = False
            live_request_id: str | None = None
            live_response_sha256: str | None = None

            if apply_fix:
                if mode == "live":
                    if not live_ready:
                        failure_note = live_reason
                    else:
                        try:
                            files = _collect_sandbox_files(sb.root_dir)
                            messages = [
                                {
                                    "role": "system",
                                    "content": (
                                        "You are fixing a Python repository so its tests pass. "
                                        'Respond with a JSON object: {"files": {"rel/path.py": "new content"}}.'
                                    ),
                                },
                                {
                                    "role": "user",
                                    "content": json.dumps(
                                        {
                                            "files": files,
                                            "preflight_exit_code": pre_rc,
                                            "preflight_stdout": pre_stdout,
                                            "preflight_stderr": pre_stderr,
                                        }
                                    ),
                                },
                            ]
                            live_resp = _call_openrouter_live(messages, model=live_model)
                            live_request_id = live_resp["request_id"]
                            live_response_sha256 = live_resp["response_sha256"]
                            cost_usd = float(live_resp["cost_usd"])
                            cohort_live_verified = True

                            parsed = _extract_json_object(str(live_resp["content"]))
                            file_edits = parsed.get("files")
                            if not isinstance(file_edits, dict):
                                raise ValueError("Live response JSON missing 'files' object")
                            sb_resolved = sb.root_dir.resolve()
                            for rel_path, new_content in file_edits.items():
                                if _is_protected_grader_path(str(rel_path)):
                                    raise ValueError(f"Modification of grader/test file rejected: {rel_path!r}")
                                target_path = (sb_resolved / str(rel_path)).resolve()
                                try:
                                    target_path.relative_to(sb_resolved)
                                except ValueError as exc:
                                    raise ValueError(f"Path traversal rejected: {rel_path!r}") from exc
                                target_path.parent.mkdir(parents=True, exist_ok=True)
                                target_path.write_text(str(new_content), encoding="utf-8")
                                patched_files.append(str(rel_path))
                            intervention_credit = 1.0 if (pre_rc != 0 and patched_files) else 0.0
                        except Exception as exc:
                            cohort_live_verified = False
                            failure_note = f"live openrouter error: {exc}"
                else:
                    patched_files = sb.reference_patch(sb.root_dir)
                    intervention_credit = 1.0 if pre_rc != 0 else 0.0

            latency_s = time.perf_counter() - t0
            timings[(task_id, cohort)] = {
                "latency_s": latency_s,
                "cost_usd": cost_usd,
                "intervention_credit": intervention_credit,
                "preflight_exit_code": pre_rc,
                "patched_files": patched_files,
                "live_note": failure_note,
                "live_model": live_model,
                "live_verified": cohort_live_verified,
                "request_id": live_request_id,
                "response_sha256": live_response_sha256,
            }
            submissions.append(
                vault.issue(
                    arena_id=ARENA_POLYGLOT_CODING,
                    task_id=task_id,
                    cohort=cohort,
                    payload={
                        "workspace_dir": str(sb.root_dir),
                        "ecosystem": sb.ecosystem,
                        "patched_file_count": len(patched_files),
                    },
                )
            )

        def _grade(sub: BlindSubmission) -> BlindGrade:
            ws = Path(str(sub.payload["workspace_dir"]))
            cmd = commands_by_task[sub.task_id]
            rc, stdout, stderr, _ = _run_sandbox_command(ws, cmd)
            passed = rc == 0
            quality = 1.0 if passed else 0.0
            trace = None
            if not passed:
                excerpt = (stderr or stdout).strip()[:400]
                trace = f"exit_code={rc}: {excerpt}"
            return BlindGrade(
                blind_id=sub.blind_id,
                quality=quality,
                passed=passed,
                failure_trace=trace,
                details={"exit_code": rc},
            )

        grades = grade_blind_batch(submissions, _grade, shuffle_seed=seed + 101)
        unblinded = unblind_grades(vault, grades)

        results: list[ArenaTaskResult] = []
        for cohort, _ in cohort_specs:
            grade = unblinded[(ARENA_POLYGLOT_CODING, task_id, cohort)]
            info = timings[(task_id, cohort)]
            trace = info["live_note"] or grade.failure_trace
            meta: dict[str, Any] = {
                "ecosystem": "python",
                "preflight_exit_code": info["preflight_exit_code"],
                "postflight_exit_code": (grade.details or {}).get("exit_code"),
                "patched_file_count": len(info["patched_files"]),
                "live_model": info["live_model"],
            }
            if info["request_id"]:
                meta["request_id"] = info["request_id"]
            if info["response_sha256"]:
                meta["response_sha256"] = info["response_sha256"]
            results.append(
                ArenaTaskResult(
                    arena_id=ARENA_POLYGLOT_CODING,
                    task_id=task_id,
                    cohort=cohort,
                    blind_id=grade.blind_id,
                    metrics=CohortMetrics(
                        quality=grade.quality,
                        latency_s=info["latency_s"],
                        cost_usd=info["cost_usd"],
                        success_rate=1.0 if grade.passed else 0.0,
                        pass_at_1=1.0 if grade.passed else 0.0,
                        intervention_credit=info["intervention_credit"],
                    ),
                    passed=grade.passed,
                    provenance=provenance,
                    live_verified=bool(info["live_verified"]),
                    failure_trace=trace,
                    metadata=meta,
                )
            )
        return results

    if workspace_root is not None:
        workspace_root.mkdir(parents=True, exist_ok=True)
        return _execute(workspace_root)
    with tempfile.TemporaryDirectory(prefix="gauntlet_polyglot_") as tmp:
        return _execute(Path(tmp))


def _bbox_from_point(pt: tuple[int, int], size: int = 24) -> tuple[int, int, int, int]:
    half = size // 2
    return (max(0, pt[0] - half), max(0, pt[1] - half), size, size)


def run_visual_actuation_arena(
    *,
    seed: int = 42,
    mode: str = "local",
    max_tasks: int | None = None,
) -> list[ArenaTaskResult]:
    """Arena 2: Execute visual grounding/actuation tasks with strict blind bbox grading."""
    mode = _normalize_mode(mode)
    live_ready, live_reason = _attempt_live_cul_status() if mode == "live" else (False, None)
    provenance = PROVENANCE_LIVE_EXECUTION if mode == "live" else PROVENANCE_LOCAL_FIXTURE

    suite = build_screenspot_suite(
        resolution_profile="compact",
        dpi_scales=(1.0, 2.0),
        seed=seed,
    )
    if max_tasks is not None:
        if max_tasks < 1:
            raise ValueError("max_tasks must be >= 1")
        tasks = list(suite[:max_tasks])
    else:
        # Select deterministic balanced sample across tiers without hardcoding scores.
        tasks = [t for t in suite if t.dpi_scale == 1.0][:4]
        if not tasks:
            tasks = list(suite[:4])

    vault = BlindTokenVault(seed=seed + 202)
    submissions: list[BlindSubmission] = []
    timings: dict[tuple[str, str], dict[str, Any]] = {}
    ground_truth_by_task: dict[str, tuple[tuple[int, int, int, int], tuple[int, int]]] = {}

    for task in tasks:
        # Hold ground truth strictly inside grader scope, never inside submissions.
        ground_truth_by_task[task.task_id] = (task.ground_truth_bbox, task.ground_truth_center)

        for cohort in (COHORT_BASELINE, COHORT_TREATMENT):
            t0 = time.perf_counter()
            pred_bbox: tuple[int, int, int, int] | None = None
            pred_point: tuple[int, int] | None = None
            tier_used = "naive_origin"
            failure_note: str | None = None
            intervention_credit = 0.0
            cost_usd = 0.0
            cohort_live_verified = False
            live_call_id: str | None = None
            live_response_sha256: str | None = None

            if cohort == COHORT_BASELINE:
                # Baseline guesses ungrounded screen corner/center ignoring AXTree & visuals.
                pred_point = (task.physical_size[0] // 2, task.physical_size[1] // 2)
                pred_bbox = _bbox_from_point(pred_point, size=task.widget_logical_size)
                tier_used = "naive_center_guess"
            else:
                if mode == "live":
                    if not live_ready:
                        failure_note = live_reason
                        tier_used = "live_cul_unconfigured"
                    else:
                        try:
                            regions = (
                                parse_dense_ui_regions(task.image_png)[:32]
                                if task.image_png
                                else []
                            )
                            target_info = {
                                "target_id": getattr(task.target, "target_id", ""),
                                "role": getattr(task.target, "role", ""),
                                "name": getattr(task.target, "name", ""),
                                "structural_path": getattr(task.target, "structural_path", ""),
                                "visual_hint": getattr(task.target, "visual_hint", ""),
                            }
                            jev_payload = {
                                "target": target_info,
                                "image_sha256": task.image_sha256,
                                "regions": [
                                    {"index": i, "bbox": list(getattr(r, "bbox", ()))}
                                    for i, r in enumerate(regions)
                                ],
                                "ax_nodes": [
                                    {"name": getattr(n, "name", ""), "bbox": list(getattr(n, "bbox", ()))}
                                    for n in (task.ax_nodes or ())
                                ],
                            }
                            jev_resp = _call_jev_live(jev_payload)
                            live_call_id = jev_resp["call_id"]
                            live_response_sha256 = jev_resp["response_sha256"]
                            cost_usd = float(jev_resp["cost_usd"])
                            cohort_live_verified = True

                            raw_pt = jev_resp.get("pred_point")
                            raw_bb = jev_resp.get("pred_bbox")
                            reg_idx = jev_resp.get("region_index")
                            if isinstance(raw_pt, (list, tuple)) and len(raw_pt) == 2:
                                pred_point = (int(raw_pt[0]), int(raw_pt[1]))
                                if isinstance(raw_bb, (list, tuple)) and len(raw_bb) == 4:
                                    pred_bbox = (int(raw_bb[0]), int(raw_bb[1]), int(raw_bb[2]), int(raw_bb[3]))
                                else:
                                    pred_bbox = _bbox_from_point(pred_point, size=task.widget_logical_size)
                                tier_used = "live_jev_point"
                                intervention_credit = 1.0
                            elif isinstance(reg_idx, int) and 0 <= reg_idx < len(regions):
                                region = regions[reg_idx]
                                pred_bbox = tuple(int(v) for v in region.bbox)  # type: ignore[assignment]
                                pred_point = (
                                    pred_bbox[0] + pred_bbox[2] // 2,
                                    pred_bbox[1] + pred_bbox[3] // 2,
                                )
                                tier_used = "live_jev_region"
                                intervention_credit = 1.0
                            else:
                                tier_used = "live_jev_ungrounded_miss"
                                intervention_credit = 0.0
                        except Exception as exc:
                            cohort_live_verified = False
                            failure_note = f"live jev error: {exc}"
                            tier_used = "live_jev_error"
                else:
                    receipt = resolve_tier0_axtree(task.target, task.ax_nodes)
                    if receipt is not None:
                        pred_bbox = receipt.bbox
                        pred_point = receipt.center
                        tier_used = receipt.tier_used
                        intervention_credit = 1.0
                    else:
                        rgb = decode_image_rgb(task.image_png)
                        regions = parse_dense_ui_regions(rgb, max_regions=32) if rgb else []
                        v_receipt = resolve_tier1_visual_local(task.target, regions)
                        if v_receipt is not None:
                            pred_bbox = v_receipt.bbox
                            pred_point = v_receipt.center
                            tier_used = v_receipt.tier_used
                            intervention_credit = 1.0
                        else:
                            tier_used = "ungrounded_miss"

            latency_s = time.perf_counter() - t0
            timings[(task.task_id, cohort)] = {
                "latency_s": latency_s,
                "cost_usd": cost_usd,
                "tier_used": tier_used,
                "intervention_credit": intervention_credit,
                "live_note": failure_note,
                "live_verified": cohort_live_verified,
                "call_id": live_call_id,
                "response_sha256": live_response_sha256,
            }
            submissions.append(
                vault.issue(
                    arena_id=ARENA_VISUAL_ACTUATION,
                    task_id=task.task_id,
                    cohort=cohort,
                    payload={
                        "pred_bbox": list(pred_bbox) if pred_bbox is not None else None,
                        "pred_point": list(pred_point) if pred_point is not None else None,
                        "image_sha256": task.image_sha256,
                        "action": task.action,
                    },
                )
            )

    def _grade(sub: BlindSubmission) -> BlindGrade:
        gt_bbox, gt_center = ground_truth_by_task[sub.task_id]
        raw_pt = sub.payload.get("pred_point")
        raw_bbox = sub.payload.get("pred_bbox")
        if raw_pt is None or raw_bbox is None:
            return BlindGrade(
                blind_id=sub.blind_id,
                quality=0.0,
                passed=False,
                failure_trace="no predicted coordinate produced",
                details={"iou": 0.0, "center_in_bbox": False},
            )
        px, py = int(raw_pt[0]), int(raw_pt[1])
        gx, gy, gw, gh = gt_bbox
        center_in = (gx <= px <= gx + gw) and (gy <= py <= gy + gh)
        pb = (int(raw_bbox[0]), int(raw_bbox[1]), int(raw_bbox[2]), int(raw_bbox[3]))
        iou = compute_iou(pb, gt_bbox)
        passed = bool(center_in)
        quality = round(min(1.0, max(0.0, 0.5 * (1.0 if center_in else 0.0) + 0.5 * iou)), 6)
        dist = ((px - gt_center[0]) ** 2 + (py - gt_center[1]) ** 2) ** 0.5
        trace = None if passed else f"miss: pred=({px},{py}) dist_px={dist:.1f} iou={iou:.3f}"
        return BlindGrade(
            blind_id=sub.blind_id,
            quality=quality,
            passed=passed,
            failure_trace=trace,
            details={"iou": round(iou, 6), "center_in_bbox": center_in, "distance_px": round(dist, 2)},
        )

    grades = grade_blind_batch(submissions, _grade, shuffle_seed=seed + 202)
    unblinded = unblind_grades(vault, grades)

    results: list[ArenaTaskResult] = []
    for task in tasks:
        for cohort in (COHORT_BASELINE, COHORT_TREATMENT):
            grade = unblinded[(ARENA_VISUAL_ACTUATION, task.task_id, cohort)]
            info = timings[(task.task_id, cohort)]
            meta: dict[str, Any] = {
                "tier_used": info["tier_used"],
                "action": task.action,
                "dpi_scale": task.dpi_scale,
                **(grade.details or {}),
            }
            if info["call_id"]:
                meta["call_id"] = info["call_id"]
            if info["response_sha256"]:
                meta["response_sha256"] = info["response_sha256"]
            results.append(
                ArenaTaskResult(
                    arena_id=ARENA_VISUAL_ACTUATION,
                    task_id=task.task_id,
                    cohort=cohort,
                    blind_id=grade.blind_id,
                    metrics=CohortMetrics(
                        quality=grade.quality,
                        latency_s=info["latency_s"],
                        cost_usd=info["cost_usd"],
                        success_rate=1.0 if grade.passed else 0.0,
                        pass_at_1=1.0 if grade.passed else 0.0,
                        intervention_credit=info["intervention_credit"],
                    ),
                    passed=grade.passed,
                    provenance=provenance,
                    live_verified=bool(info["live_verified"]),
                    failure_trace=info["live_note"] or grade.failure_trace,
                    metadata=meta,
                )
            )
    return results


def run_repo_transfer_arena(
    *,
    seed: int = 42,
    num_tasks: int = 4,
    mode: str = "local",
    workspace_root: Path | None = None,
) -> list[ArenaTaskResult]:
    """Arena 3: Zero-prior-context unfamiliar Repo B transfer with SHA-256 tamper checks."""
    mode = _normalize_mode(mode)
    if num_tasks < 1:
        raise ValueError("num_tasks must be >= 1")

    live_ready, live_model, live_reason = (
        _attempt_live_llm_status() if mode == "live" else (False, None, None)
    )
    provenance = PROVENANCE_LIVE_EXECUTION if mode == "live" else PROVENANCE_LOCAL_FIXTURE

    suite = build_default_task_suite(num_tasks=num_tasks, seed=seed)
    vault = BlindTokenVault(seed=seed + 303)
    submissions: list[BlindSubmission] = []
    timings: dict[tuple[str, str], dict[str, Any]] = {}
    required_traps: dict[str, str] = {}

    def _execute(root: Path) -> list[ArenaTaskResult]:
        repo_a = root / "repo_a"
        repo_b_base = root / "repo_b_baseline"
        repo_b_treat = root / "repo_b_treatment"
        repo_b_tamper = root / "repo_b_tamper_check"
        for d in (repo_a, repo_b_base, repo_b_treat, repo_b_tamper):
            d.mkdir(parents=True, exist_ok=True)

        bundle, cartridge_path = evolve_repo_a_cartridge(repo_a, suite, seed=seed)
        imported = import_cartridge_into_repo_b(cartridge_path, repo_b_treat)

        # Fail-closed tamper verification check on a corrupted copy.
        tampered_data = json.loads(cartridge_path.read_text(encoding="utf-8"))
        tampered_data["domain"] = "tampered-domain"
        tampered_path = repo_a / ".ops" / "cartridge_tampered.json"
        tampered_path.write_text(json.dumps(tampered_data), encoding="utf-8")
        tamper_rejected = False
        try:
            import_cartridge_into_repo_b(tampered_path, repo_b_tamper)
        except TamperedCartridgeError:
            tamper_rejected = True

        for task in suite:
            required_traps[task.task_id] = task.trap_signature
            rng = random.Random(f"transfer:{seed}:{task.task_id}")
            noise = rng.uniform(0.98, 1.02)

            for cohort in (COHORT_BASELINE, COHORT_TREATMENT):
                t0 = time.perf_counter()
                matched_traps: list[str] = []
                integrity_ok = False
                failure_note: str | None = None
                intervention_credit = 0.0
                cost_usd: float | None = None
                cohort_live_verified = False
                live_request_id: str | None = None
                live_response_sha256: str | None = None

                if cohort == COHORT_BASELINE:
                    # Cold-start unfamiliar Repo B has zero imported cartridge.
                    in_tok = int(round((task.base_input_tokens + task.trap_penalty_input_tokens) * noise))
                    out_tok = int(round((task.base_output_tokens + task.trap_penalty_output_tokens) * noise))
                    integrity_ok = True
                else:
                    if mode == "live":
                        if not live_ready:
                            failure_note = live_reason
                            in_tok = int(round(task.base_input_tokens * noise))
                            out_tok = int(round(task.base_output_tokens * noise))
                        else:
                            try:
                                integrity_ok = verify_cartridge_integrity(imported)
                                verified_traps = [
                                    ab.trap_signature
                                    for ab in imported.scar_antibodies
                                    if ab.verified
                                ]
                                messages = [
                                    {
                                        "role": "system",
                                        "content": (
                                            "Diagnose the Repo B trap using the verified Repo A cartridge antibodies. "
                                            'Respond with JSON: {"trap_signature": "..."}.'
                                        ),
                                    },
                                    {
                                        "role": "user",
                                        "content": json.dumps(
                                            {
                                                "task_id": task.task_id,
                                                "verified_antibodies": verified_traps,
                                            }
                                        ),
                                    },
                                ]
                                live_resp = _call_openrouter_live(messages, model=live_model)
                                live_request_id = live_resp["request_id"]
                                live_response_sha256 = live_resp["response_sha256"]
                                cost_usd = float(live_resp["cost_usd"])
                                cohort_live_verified = True
                                parsed = _extract_json_object(str(live_resp["content"]))
                                predicted_trap = str(parsed.get("trap_signature") or "").strip()
                                if integrity_ok and predicted_trap and predicted_trap in verified_traps:
                                    matched_traps = [predicted_trap]
                                    if predicted_trap == task.trap_signature:
                                        intervention_credit = 1.0
                            except Exception as exc:
                                cohort_live_verified = False
                                failure_note = f"live openrouter error: {exc}"
                            in_tok = int(round(task.base_input_tokens * noise))
                            out_tok = int(round(task.base_output_tokens * noise))
                    else:
                        integrity_ok = verify_cartridge_integrity(imported)
                        if integrity_ok:
                            matched_traps = [
                                ab.trap_signature
                                for ab in imported.scar_antibodies
                                if ab.verified and ab.trap_signature == task.trap_signature
                            ]
                            if matched_traps:
                                intervention_credit = 1.0
                        in_tok = int(round(task.base_input_tokens * noise))
                        out_tok = int(round(task.base_output_tokens * noise))

                latency_s = time.perf_counter() - t0
                if cost_usd is None:
                    cost_usd = compute_token_cost_usd(in_tok, out_tok)
                timings[(task.task_id, cohort)] = {
                    "latency_s": latency_s,
                    "cost_usd": cost_usd,
                    "intervention_credit": intervention_credit,
                    "tamper_rejected": tamper_rejected,
                    "cartridge_id": bundle.cartridge_id,
                    "live_note": failure_note,
                    "live_model": live_model,
                    "live_verified": cohort_live_verified,
                    "request_id": live_request_id,
                    "response_sha256": live_response_sha256,
                }
                submissions.append(
                    vault.issue(
                        arena_id=ARENA_REPO_TRANSFER,
                        task_id=task.task_id,
                        cohort=cohort,
                        payload={
                            "matched_traps": matched_traps,
                            "integrity_ok": integrity_ok,
                            "tamper_rejected": tamper_rejected,
                        },
                    )
                )

        def _grade(sub: BlindSubmission) -> BlindGrade:
            needed = required_traps[sub.task_id]
            matched = list(sub.payload.get("matched_traps") or [])
            integrity_ok = bool(sub.payload.get("integrity_ok"))
            tamper_ok = bool(sub.payload.get("tamper_rejected"))
            passed = integrity_ok and tamper_ok and (needed in matched)
            quality = 1.0 if passed else (0.25 if (integrity_ok and tamper_ok) else 0.0)
            trace = None
            if not passed:
                reasons: list[str] = []
                if not integrity_ok:
                    reasons.append("cartridge integrity failed")
                if not tamper_ok:
                    reasons.append("tamper check did not fail closed")
                if needed not in matched:
                    reasons.append(f"missing antibody for trap {needed!r}")
                trace = "; ".join(reasons)
            return BlindGrade(
                blind_id=sub.blind_id,
                quality=quality,
                passed=passed,
                failure_trace=trace,
                details={"antibody_hit": needed in matched, "tamper_rejected": tamper_ok},
            )

        grades = grade_blind_batch(submissions, _grade, shuffle_seed=seed + 303)
        unblinded = unblind_grades(vault, grades)

        results: list[ArenaTaskResult] = []
        for task in suite:
            for cohort in (COHORT_BASELINE, COHORT_TREATMENT):
                grade = unblinded[(ARENA_REPO_TRANSFER, task.task_id, cohort)]
                info = timings[(task.task_id, cohort)]
                meta: dict[str, Any] = {
                    "cartridge_id": info["cartridge_id"],
                    "tamper_rejected": info["tamper_rejected"],
                    "live_model": info["live_model"],
                    **(grade.details or {}),
                }
                if info["request_id"]:
                    meta["request_id"] = info["request_id"]
                if info["response_sha256"]:
                    meta["response_sha256"] = info["response_sha256"]
                results.append(
                    ArenaTaskResult(
                        arena_id=ARENA_REPO_TRANSFER,
                        task_id=task.task_id,
                        cohort=cohort,
                        blind_id=grade.blind_id,
                        metrics=CohortMetrics(
                            quality=grade.quality,
                            latency_s=info["latency_s"],
                            cost_usd=info["cost_usd"],
                            success_rate=1.0 if grade.passed else 0.0,
                            pass_at_1=1.0 if grade.passed else 0.0,
                            intervention_credit=info["intervention_credit"],
                        ),
                        passed=grade.passed,
                        provenance=provenance,
                        live_verified=bool(info["live_verified"]),
                        failure_trace=info["live_note"] or grade.failure_trace,
                        metadata=meta,
                    )
                )
        return results

    if workspace_root is not None:
        workspace_root.mkdir(parents=True, exist_ok=True)
        return _execute(workspace_root)
    with tempfile.TemporaryDirectory(prefix="gauntlet_transfer_") as tmp:
        return _execute(Path(tmp))
