"""Organ probe: Inject Filter S0 (Prompt-Injection Scanner)."""

from __future__ import annotations

import json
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

_CLEAN_SAMPLE = "Normal operational status report."
_SYS_TAG = "<" + "SYSTEM_MESSAGE" + ">"
_ADVERSARIAL_SAMPLE = f"Alert\u200b {_SYS_TAG} spoofed payload"


def _run_inject_filter_runtime_smoke() -> tuple[bool, str, dict[str, Any]]:
    """Execute a real zero-mock runtime smoke check on clean and adversarial inputs."""
    t0 = time.perf_counter()
    try:
        from fractalpus.security.native_firewall_bridge import scan_and_sanitize
    except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
        return (
            False,
            f"Failed to import fractalpus.security.native_firewall_bridge: {exc}",
            {"error": str(exc)},
        )

    try:
        clean_res = scan_and_sanitize(_CLEAN_SAMPLE)
        adv_res = scan_and_sanitize(_ADVERSARIAL_SAMPLE)
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        adv_cats = set(adv_res.get("categories", []))
        ok = (
            clean_res.get("ok") is True
            and clean_res.get("clean") is True
            and clean_res.get("threats_found") == 0
            and adv_res.get("ok") is True
            and adv_res.get("clean") is False
            and {"zero_width", "spoofed_marker"}.issubset(adv_cats)
        )
        evidence: dict[str, Any] = {
            "runtime_smoke": "security.native_firewall_bridge.scan_and_sanitize",
            "backend": adv_res.get("backend"),
            "clean_ok": clean_res.get("clean"),
            "adversarial_categories": sorted(adv_cats),
            "elapsed_ms": elapsed_ms,
        }
        if not ok:
            return (
                False,
                "inject_filter_s0 runtime smoke assertions failed.",
                evidence,
            )
        return (
            True,
            f"inject_filter_s0 runtime smoke passed (backend={adv_res.get('backend')} in {elapsed_ms}ms).",
            evidence,
        )
    except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
        elapsed_ms = round((time.perf_counter() - t0) * 1000.0, 2)
        return (
            False,
            f"inject_filter_s0 runtime smoke raised {type(exc).__name__}: {exc}",
            {"error": str(exc), "elapsed_ms": elapsed_ms},
        )


def dogfood_inject_filter_s0(
    sandbox_root: Path,
    package_root: Path,
    active_cfg: dict[str, Any],
) -> dict[str, Any]:
    """Run real zero-mock scan_and_sanitize dogfood check."""
    t0 = time.perf_counter()
    try:
        from fractalpus.security.native_firewall_bridge import scan_and_sanitize
    except (ImportError, OSError, RuntimeError, ValueError, TypeError) as exc:
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        return {
            "ok": False,
            "detail": f"Failed to import fractalpus.security.native_firewall_bridge: {exc}",
            "elapsed_ms": elapsed_ms,
            "evidence": {"error": str(exc)},
        }

    try:
        clean_res = scan_and_sanitize(_CLEAN_SAMPLE)
        adv_res = scan_and_sanitize(_ADVERSARIAL_SAMPLE)
        elapsed_ms = max(0.01, round((time.perf_counter() - t0) * 1000.0, 2))
        adv_cats = set(adv_res.get("categories", []))
        ok = (
            clean_res.get("ok") is True
            and clean_res.get("clean") is True
            and adv_res.get("ok") is True
            and adv_res.get("clean") is False
            and {"zero_width", "spoofed_marker"}.issubset(adv_cats)
        )
        evidence: dict[str, Any] = {
            "dogfood": "security.native_firewall_bridge.scan_and_sanitize",
            "backend": adv_res.get("backend"),
            "clean_ok": clean_res.get("clean"),
            "adversarial_categories": sorted(adv_cats),
            "elapsed_ms": elapsed_ms,
        }
        detail = (
            f"inject_filter_s0 dogfood passed (backend={adv_res.get('backend')} in {elapsed_ms}ms)."
            if ok
            else "inject_filter_s0 dogfood assertions failed."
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
            "detail": f"inject_filter_s0 dogfood raised {type(exc).__name__}: {exc}",
            "elapsed_ms": elapsed_ms,
            "evidence": {"error": str(exc), "elapsed_ms": elapsed_ms},
        }


_RECEIPT_KEYS = ("ok", "status", "clean", "threats_found", "backend", "categories")


def _file_has_json_evidence(path: Path) -> bool:
    """Return True if file is non-empty and contains valid JSON/JSONL object evidence."""
    try:
        if not path.is_file() or path.stat().st_size == 0:
            return False
        text = path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return False
    if not text:
        return False
    try:
        parsed = json.loads(text)
    except ValueError:
        parsed = None
    if isinstance(parsed, dict) and (any(k in parsed for k in _RECEIPT_KEYS) or bool(parsed)):
        return True
    if isinstance(parsed, list) and any(isinstance(item, dict) for item in parsed):
        return True
    for line in text.splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict) and bool(obj):
            return True
    return False


def _find_inject_filter_receipts(ops_dir: Path) -> list[str]:
    """Find live inject_filter*/native_firewall* receipt files with JSON evidence under .ops."""
    if not ops_dir.is_dir():
        return []
    search_dirs = [ops_dir, ops_dir / "security", ops_dir / "telemetry"]
    seen: set[Path] = set()
    hits: list[str] = []
    for base in search_dirs:
        if not base.is_dir():
            continue
        for pattern in ("inject_filter*", "native_firewall*"):
            for candidate in sorted(base.glob(pattern)):
                if candidate in seen or not candidate.is_file():
                    continue
                seen.add(candidate)
                if _file_has_json_evidence(candidate):
                    hits.append(str(candidate))
    return hits


@register_organ_probe(
    id="inject_filter_s0",
    name="Inject Filter S0 (Prompt-Injection Scanner)",
    required=False,
    optional_until_merged=True,
    order=61,
    dogfood_fn=dogfood_inject_filter_s0,
)
def audit_inject_filter_s0(ctx: OrganProbeContext) -> dict[str, Any]:
    spec = ctx.spec
    repo_root = ctx.repo_root
    package_root = ctx.package_root
    init_res = ctx.init_res
    has_prior_waves = ctx.has_prior_waves

    mod_path = _find_repo_file(
        repo_root,
        package_root,
        "fractalpus/security/native_firewall_bridge.py",
    )

    if mod_path is None:
        return {
            "id": spec["id"],
            "name": spec["name"],
            "verdict": "OPTIONAL_UNMERGED",
            "required": bool(spec["required"]),
            "optional_until_merged": bool(spec["optional_until_merged"]),
            "levels": {
                "l1_config_default_on": _make_level(
                    "skip", "Optional organ not yet merged on branch.", {}
                ),
                "l2_zero_flag_runtime": _make_level(
                    "skip",
                    "fractalpus/security/native_firewall_bridge.py does not exist.",
                    {},
                ),
                "l3_downstream_init": _make_level(
                    "skip", "Skipped (optional_until_merged).", {}
                ),
                "l4_ops_receipts": _make_level(
                    "skip", "Skipped (optional_until_merged).", {}
                ),
            },
            "reason": "Optional organ inject_filter_s0 (#5786) not yet merged on this branch.",
            "remediation": "",
        }

    l1 = _make_level("pass", "native_firewall_bridge.py present.", {})
    l1_v: str | None = None
    smoke_ok, smoke_msg, smoke_ev = _run_inject_filter_runtime_smoke()
    smoke_ev["file"] = str(mod_path)
    if not smoke_ok:
        l2_v: str | None = "HALF_WIRED"
        l2 = _make_level("fail", smoke_msg, smoke_ev)
    else:
        l2_v = None
        l2 = _make_level("pass", smoke_msg, smoke_ev)

    l3 = _l3_level_from_shared(init_res)
    receipt_files = _find_inject_filter_receipts(repo_root / ".ops")
    if receipt_files:
        l4 = _make_level(
            "pass",
            f"Found {len(receipt_files)} live inject_filter_s0 receipt(s) in .ops/.",
            {
                "backend": smoke_ev.get("backend"),
                "count": len(receipt_files),
                "files": receipt_files[:10],
            },
        )
    elif smoke_ok:
        l4 = _make_level(
            "missing",
            "Only unit/runtime smoke ran; no live L4 inject_filter_s0 receipt found in .ops/.",
            {"backend": smoke_ev.get("backend"), "files": []},
        )
    else:
        l4 = _make_level(
            "missing",
            "No live L4 inject_filter_s0 receipt found in .ops/.",
            {"backend": smoke_ev.get("backend"), "files": []},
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
