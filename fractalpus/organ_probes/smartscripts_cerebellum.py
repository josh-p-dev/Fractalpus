"""Organ probe: Procedural Cerebellum / SmartScripts."""

from __future__ import annotations

import json
import tempfile
import time
from pathlib import Path
from typing import Any

from . import register_organ_probe
from ._common import (
    OrganProbeContext,
    _find_repo_file,
    _l3_level_from_shared,
    _make_level,
    _rollup_organ,
)

_EXEC_RECEIPT_FIELDS = frozenset({"ok", "status", "exit_code", "skill", "workflow"})


def _count_exec_receipts_in_file(path: Path) -> int:
    """Count valid execution receipt records in a JSON or JSONL file."""
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return 0
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return 0
    if not text:
        return 0

    def _is_receipt(obj: Any) -> bool:
        return isinstance(obj, dict) and bool(_EXEC_RECEIPT_FIELDS.intersection(obj.keys()))

    if path.suffix.lower() == ".json":
        try:
            parsed = json.loads(text)
        except ValueError:
            return 0
        if isinstance(parsed, dict):
            nested = parsed.get("exec_receipts")
            if isinstance(nested, list):
                return sum(1 for item in nested if _is_receipt(item))
            return 1 if _is_receipt(parsed) else 0
        if isinstance(parsed, list):
            return sum(1 for item in parsed if _is_receipt(item))
        return 0

    count = 0
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if _is_receipt(obj):
            count += 1
    return count


def _find_smartscripts_exec_receipts(ss_dir: Path) -> tuple[int, list[str]]:
    """Inspect .ops/smartscripts/ for valid exec_receipts JSON/JSONL telemetry."""
    if not ss_dir.is_dir():
        return 0, []
    total = 0
    matched_files: list[str] = []
    for candidate in sorted(ss_dir.rglob("*")):
        if not candidate.is_file():
            continue
        if candidate.suffix.lower() not in {".json", ".jsonl"}:
            continue
        count = _count_exec_receipts_in_file(candidate)
        if count > 0:
            total += count
            matched_files.append(str(candidate))
    return total, matched_files


def _run_smartscripts_runtime_smoke() -> tuple[bool, str, dict[str, Any]]:
    """Execute a real zero-flag SmartScriptStore + SmartScriptRuntime smoke check in a temp dir."""
    t0 = time.perf_counter()
    try:
        from fractalpus.smartscripts.runtime import SmartScriptRuntime, SmartScriptStore
    except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
        return False, f"Failed to import fractalpus.smartscripts.runtime: {exc}", {"error": str(exc)}

    try:
        with tempfile.TemporaryDirectory(prefix="fp_probe_smartscripts_") as tmp:
            store_dir = Path(tmp) / "smartscripts"
            store = SmartScriptStore(store_dir=store_dir)
            runtime = SmartScriptRuntime(store_dir=store_dir)
            skills = store.list_skills()
            elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
            ok = runtime is not None and isinstance(skills, list) and len(skills) >= 1
            evidence: dict[str, Any] = {
                "runtime_smoke": "SmartScriptStore + SmartScriptRuntime + list_skills",
                "builtin_skills_count": len(skills),
                "elapsed_ms": elapsed_ms,
            }
            if not ok:
                return False, "SmartScripts runtime smoke assertions failed.", evidence
            return (
                True,
                f"SmartScriptStore/Runtime zero-flag runtime smoke passed ({len(skills)} built-in skill(s) in {elapsed_ms}ms).",
                evidence,
            )
    except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return False, f"SmartScripts runtime smoke raised {type(exc).__name__}: {exc}", {"error": str(exc), "elapsed_ms": elapsed_ms}


def dogfood_smartscripts_cerebellum(
    sandbox_root: Path,
    package_root: Path,
    active_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Run real zero-mock SmartScriptStore + SmartScriptRuntime dogfood check."""
    t0 = time.perf_counter()
    try:
        from fractalpus.smartscripts.runtime import SmartScriptRuntime, SmartScriptStore
    except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        return {
            "ok": False,
            "detail": f"Failed to import fractalpus.smartscripts.runtime: {exc}",
            "elapsed_ms": elapsed_ms,
            "evidence": {"error": str(exc)},
        }

    try:
        store_dir = sandbox_root / ".ops" / "dogfood_smartscripts"
        store_dir.mkdir(parents=True, exist_ok=True)
        store = SmartScriptStore(store_dir=store_dir)
        runtime = SmartScriptRuntime(store_dir=store_dir)
        skills = store.list_skills()
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        builtin_count = len(skills) if isinstance(skills, list) else 0
        ok = runtime is not None and isinstance(skills, list) and builtin_count >= 1
        evidence: dict[str, Any] = {
            "dogfood": "SmartScriptStore + SmartScriptRuntime + list_skills",
            "builtin_skills_count": builtin_count,
            "store_dir": str(store_dir),
            "elapsed_ms": elapsed_ms,
        }
        detail = (
            f"SmartScriptStore/Runtime dogfood passed ({builtin_count} built-in skill(s) in {elapsed_ms}ms)."
            if ok
            else "SmartScripts dogfood assertions failed."
        )
        return {
            "ok": ok,
            "detail": detail,
            "elapsed_ms": elapsed_ms,
            "evidence": evidence,
        }
    except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        return {
            "ok": False,
            "detail": f"SmartScripts dogfood raised {type(exc).__name__}: {exc}",
            "elapsed_ms": elapsed_ms,
            "evidence": {"error": str(exc), "elapsed_ms": elapsed_ms},
        }


@register_organ_probe(
    id="smartscripts_cerebellum",
    name="Procedural Cerebellum / SmartScripts",
    required=True,
    optional_until_merged=False,
    order=70,
    dogfood_fn=dogfood_smartscripts_cerebellum,
)
def audit_smartscripts_cerebellum(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    ss_runtime = _find_repo_file(repo_root, package_root, "fractalpus/smartscripts/runtime.py")
    doctor_path = _find_repo_file(repo_root, package_root, "fractalpus/doctor.py")

    if ss_runtime is None:
        l1 = _make_level("fail", "Missing fractalpus/smartscripts/runtime.py.", {})
        l1_v: str | None = "HALF_WIRED"
        l2_v: str | None = "HALF_WIRED"
        l2 = _make_level("fail", "Cannot verify SmartScripts runtime; runtime.py missing.", {})
    else:
        doctor_mentions = False
        if doctor_path is not None:
            try:
                doctor_mentions = "smartscript" in doctor_path.read_text(encoding="utf-8", errors="replace").lower()
            except OSError:
                doctor_mentions = False
        if doctor_mentions:
            l1 = _make_level("pass", "SmartScripts package present and referenced in fractalpus/doctor.py.", {"doctor_mentions": True})
            l1_v = None
        else:
            l1 = _make_level("fail", "fractalpus/doctor.py does not reference smartscript checks.", {"doctor_mentions": False})
            l1_v = "HALF_WIRED"

        smoke_ok, smoke_msg, smoke_ev = _run_smartscripts_runtime_smoke()
        smoke_ev["file"] = str(ss_runtime)
        if not smoke_ok:
            l2_v = "HALF_WIRED"
            l2 = _make_level("fail", smoke_msg, smoke_ev)
        else:
            l2_v = None
            l2 = _make_level("pass", smoke_msg, smoke_ev)

    l3 = _l3_level_from_shared(init_res)
    receipt_count, receipt_files = _find_smartscripts_exec_receipts(repo_root / ".ops" / "smartscripts")
    if receipt_count > 0:
        l4 = _make_level(
            "pass",
            f"Found {receipt_count} valid SmartScript execution receipt(s) in {len(receipt_files)} file(s).",
            {"count": receipt_count, "files": receipt_files[:10]},
        )
    else:
        l4 = _make_level(
            "missing",
            "No valid exec_receipts records found in .ops/smartscripts/.",
            {"count": 0, "files": []},
        )

    return _rollup_organ(
        spec,
        {
            "l1_config_default_on": l1,
            "l2_zero_flag_runtime": l2,
            "l3_downstream_init": l3,
            "l4_ops_receipts": l4,
        },
        has_prior_waves=has_prior_waves,
        l1_verdict=l1_v,
        l2_verdict=l2_v,
        l3_verdict="HALF_WIRED",
    )
