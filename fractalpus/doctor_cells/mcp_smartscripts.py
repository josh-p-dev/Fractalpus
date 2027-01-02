"""Ops state scaffolding, SmartScript integrity, and organ runtime activation checks."""

from __future__ import annotations

import json
import os
from pathlib import Path
from typing import Any

from ._common import (
    _CACHE_MISS,
    _atomic_write_json,
    _cache_get,
    _cache_set,
    _load_disk_cache,
    _make_check,
    _read_json,
    _resolve_attr,
    _resolve_ops_dir,
    _save_disk_cache,
    _sha256_file,
    _sha256_text_crlf,
    _sha256_text_lf,
    _utc_now,
)

_MISSION_TEMPLATE: dict[str, Any] = {
    "schema_version": "1.0",
    "mission": "Describe the active mission objective.",
    "status": "active",
    "updated_at": "",
}
_CURRENT_TEMPLATE = (
    "# Current Mission State\n\n"
    "- Status: active\n"
    "- Next action: update this file with the active shift summary.\n"
)


def _inspect_smartscripts_summary(repo_root: Path) -> dict[str, Any]:
    cache_key = f"smartscripts_summary:{repo_root}"
    cached_summary = _cache_get(cache_key)
    if cached_summary is not _CACHE_MISS:
        return dict(cached_summary)
    resolve_ops_dir = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)
    ss_dir = resolve_ops_dir(repo_root) / "smartscripts"
    if not ss_dir.is_dir():
        summary = {"present": False, "total": 0, "healthy": 0, "degraded": []}
        _cache_set(cache_key, summary)
        return dict(summary)
    disk_cache = _load_disk_cache("smartscripts_summary_v1")
    disk_dirty = False
    total = 0
    degraded: list[str] = []
    for skill_dir in sorted(p for p in ss_dir.iterdir() if p.is_dir()):
        active_path = skill_dir / "active.json"
        health_path = skill_dir / "health.json"
        try:
            a_st = active_path.stat() if active_path.is_file() else None
            h_st = health_path.stat() if health_path.is_file() else None
        except OSError:
            a_st = h_st = None
        dir_key = os.path.normcase(os.path.abspath(str(skill_dir)))
        prev = disk_cache.get(dir_key)
        if isinstance(prev, dict) and prev.get("status") == "ok":
            m_rel = prev.get("manifest_rel")
            m_check = (skill_dir / m_rel) if isinstance(m_rel, str) and m_rel else None
            try:
                m_st = m_check.stat() if (m_check is not None and m_check.is_file()) else None
            except OSError:
                m_st = None
            sig = [
                a_st.st_mtime_ns if a_st else None,
                a_st.st_size if a_st else None,
                h_st.st_mtime_ns if h_st else None,
                h_st.st_size if h_st else None,
                m_st.st_mtime_ns if m_st else None,
                m_st.st_size if m_st else None,
            ]
            if prev.get("sig") == sig:
                total += 1
                continue

        active_data, active_err = _read_json(active_path) if a_st is not None else (None, "missing")
        health_data, health_err = _read_json(health_path) if h_st is not None else (None, "missing")
        active_obj = active_data if (not active_err and isinstance(active_data, dict)) else {}
        health_obj = health_data if (not health_err and isinstance(health_data, dict)) else {}
        active_ver = active_obj.get("active_version")
        manifest_path = skill_dir / (f"v{active_ver}.manifest.json" if active_ver else "v1.manifest.json")
        if not manifest_path.is_file():
            manifests = sorted(skill_dir.glob("v*.manifest.json"))
            manifest_path = manifests[-1] if manifests else manifest_path
        if not manifest_path.is_file() and not active_obj and not health_obj:
            continue
        total += 1
        states = {
            str(rec.get(k, "")).strip().lower()
            for rec in (health_obj, active_obj)
            for k in ("health_state", "skill_status", "status", "state")
        }
        m_data, m_err = _read_json(manifest_path) if manifest_path.is_file() else (None, None)
        is_bad = (
            bool(states & {"degraded", "quarantined", "retired", "invalid"})
            or health_obj.get("degraded") is True
            or active_obj.get("degraded") is True
            or (manifest_path.is_file() and (m_err is not None or not isinstance(m_data, dict) or m_data.get("degraded") is True))
        )
        if is_bad:
            degraded.append(skill_dir.name)
            if dir_key in disk_cache:
                disk_cache.pop(dir_key, None)
                disk_dirty = True
        else:
            try:
                m_st_ok = manifest_path.stat() if manifest_path.is_file() else None
            except OSError:
                m_st_ok = None
            disk_cache[dir_key] = {
                "status": "ok",
                "manifest_rel": manifest_path.name if m_st_ok is not None else "",
                "sig": [
                    a_st.st_mtime_ns if a_st else None,
                    a_st.st_size if a_st else None,
                    h_st.st_mtime_ns if h_st else None,
                    h_st.st_size if h_st else None,
                    m_st_ok.st_mtime_ns if m_st_ok else None,
                    m_st_ok.st_size if m_st_ok else None,
                ],
            }
            disk_dirty = True
    if disk_dirty:
        _save_disk_cache("smartscripts_summary_v1", disk_cache)
    summary = {"present": True, "total": total, "healthy": total - len(degraded), "degraded": degraded}
    _cache_set(cache_key, summary)
    return dict(summary)


def _check_ops_state_files(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "ops.state_files"
    resolve_ops_dir = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)
    utc_now = _resolve_attr("_utc_now", _utc_now)
    mission = resolve_ops_dir(repo_root, filename="MISSION.json") / "MISSION.json"
    current = resolve_ops_dir(repo_root, filename="CURRENT.md") / "CURRENT.md"
    missing: list[str] = []
    if not mission.is_file():
        missing.append(".ops/MISSION.json")
    if not current.is_file():
        missing.append(".ops/CURRENT.md")

    if not missing:
        return _make_check(cid, severity="WARN", status="ok", symptom=".ops/MISSION.json and .ops/CURRENT.md are present.")

    if ctx["apply_fix"]:
        created: list[str] = []
        ops_dir = resolve_ops_dir(repo_root)
        ops_dir.mkdir(parents=True, exist_ok=True)
        if not mission.is_file():
            tpl = dict(_MISSION_TEMPLATE)
            tpl["updated_at"] = utc_now().isoformat().replace("+00:00", "Z")
            _atomic_write_json(ops_dir / "MISSION.json", tpl)
            created.append(".ops/MISSION.json")
        if not current.is_file():
            (ops_dir / "CURRENT.md").write_text(_CURRENT_TEMPLATE, encoding="utf-8", newline="\n")
            created.append(".ops/CURRENT.md")
        return _make_check(
            cid,
            severity="WARN",
            status="fixed",
            fixable=True,
            fixed=True,
            symptom=f"Scaffolded missing state file(s): {', '.join(created)}.",
            root_cause="Required .ops state files were absent.",
            evidence={"created": created},
        )

    return _make_check(
        cid,
        severity="WARN",
        status="warn",
        fixable=True,
        symptom=f"Missing .ops state file(s): {', '.join(missing)}.",
        root_cause="Repository .ops state directory is not initialized.",
        evidence={"missing": missing},
        remediation="fractalpus doctor --fix --check ops.state_files",
    )


def _check_smartscripts_integrity(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "smartscripts.integrity"
    resolve_ops_dir = _resolve_attr("_resolve_ops_dir", _resolve_ops_dir)
    sha256_file = _resolve_attr("_sha256_file", _sha256_file)
    sha256_text_lf = _resolve_attr("_sha256_text_lf", _sha256_text_lf)
    sha256_text_crlf = _resolve_attr("_sha256_text_crlf", _sha256_text_crlf)
    ss_dir = resolve_ops_dir(repo_root) / "smartscripts"
    if not ss_dir.is_dir():
        return _make_check(cid, severity="ERROR", status="ok", symptom="No .ops/smartscripts directory present.")

    drifted: list[str] = []
    legacy_drift: list[str] = []
    fixed_legacy: list[str] = []
    degraded: list[str] = []
    checked = 0
    cache_hits = 0
    disk_cache = _load_disk_cache("smartscripts_integrity_v1")
    disk_dirty = False
    manifest_cls: Any = None
    for manifest in sorted(ss_dir.glob("*/v1.manifest.json")):
        checked += 1
        script_path = manifest.parent / "v1_script.py"
        try:
            m_st = manifest.stat()
            s_st = script_path.stat() if script_path.is_file() else None
        except OSError:
            m_st = s_st = None
        m_key = os.path.normcase(os.path.abspath(str(manifest)))
        sig = [
            m_st.st_mtime_ns if m_st else None,
            m_st.st_size if m_st else None,
            s_st.st_mtime_ns if s_st else None,
            s_st.st_size if s_st else None,
        ]
        prev = disk_cache.get(m_key)
        if (
            m_st is not None
            and isinstance(prev, dict)
            and prev.get("status") == "ok"
            and prev.get("sig") == sig
        ):
            cache_hits += 1
            continue

        data, err = _read_json(manifest)
        if err or not isinstance(data, dict):
            drifted.append(f"{manifest.parent.name}:invalid_manifest")
            if m_key in disk_cache:
                disk_cache.pop(m_key, None)
                disk_dirty = True
            continue
        bad = False
        if data.get("degraded") is True:
            degraded.append(manifest.parent.name)
            bad = True
        expected = data.get("sha256") or data.get("script_sha256")
        if isinstance(expected, str) and expected.strip():
            if not script_path.is_file():
                drifted.append(f"{manifest.parent.name}:missing_script")
                bad = True
            else:
                expected_low = expected.strip().lower()
                if (
                    sha256_file(script_path).lower() != expected_low
                    and sha256_text_lf(script_path).lower() != expected_low
                    and sha256_text_crlf(script_path).lower() != expected_low
                ):
                    drifted.append(f"{manifest.parent.name}:sha256_mismatch")
                    bad = True
        if not bad and isinstance(data.get("manifest_sha256"), str) and all(
            k in data for k in ("skill_id", "workflow_name", "version")
        ):
            try:
                if manifest_cls is None:
                    from fractalpus.smartscripts.compiler import SmartScriptManifest

                    manifest_cls = SmartScriptManifest

                parsed = manifest_cls.from_dict(data)
                status, detail = parsed.classify_integrity(
                    script_path if script_path.is_file() else None,
                    raw_manifest=data,
                )
                if status == "legacy_schema_drift":
                    if ctx.get("apply_fix"):
                        from fractalpus.smartscripts.runtime_cells.store import (
                            SmartScriptStore,
                        )

                        mig = SmartScriptStore(ss_dir).migrate_legacy_manifest(
                            manifest,
                            skill_id=manifest.parent.name,
                            version_hint=1,
                            dry_run=False,
                        )
                        if mig.get("status") == "migrated":
                            fixed_legacy.append(f"{manifest.parent.name}:{detail}")
                            if m_key in disk_cache:
                                disk_cache.pop(m_key, None)
                                disk_dirty = True
                        else:
                            drifted.append(f"{manifest.parent.name}:manifest_sha256_mismatch")
                            bad = True
                    else:
                        legacy_drift.append(f"{manifest.parent.name}:{detail}")
                        bad = True
                elif status == "tampered":
                    drifted.append(f"{manifest.parent.name}:manifest_sha256_mismatch")
                    bad = True
            except (KeyError, ValueError, TypeError):
                pass
        if bad:
            if m_key in disk_cache:
                disk_cache.pop(m_key, None)
                disk_dirty = True
        elif m_st is not None and not fixed_legacy:
            disk_cache[m_key] = {"status": "ok", "sig": sig}
            disk_dirty = True

    if disk_dirty:
        _save_disk_cache("smartscripts_integrity_v1", disk_cache)

    if drifted or degraded:
        remediation = "Regenerate or restore the affected SmartScript manifest and script."
        if legacy_drift:
            remediation = (
                "Run `fractalpus smartscripts doctor --fix` for legacy manifest drift; "
                "regenerate or restore any tampered/degraded SmartScript."
            )
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            fixable=bool(legacy_drift),
            symptom=f"SmartScript integrity failure: drifted={drifted}, legacy_drift={legacy_drift}, degraded={degraded}",
            root_cause="Manifest SHA-256 mismatch or degraded flag set.",
            evidence={
                "checked": checked,
                "cache_hits": cache_hits,
                "drifted": drifted,
                "legacy_drift": legacy_drift,
                "fixed_legacy": fixed_legacy,
                "degraded": degraded,
            },
            remediation=remediation,
        )

    if legacy_drift:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=True,
            symptom=f"Legacy SmartScript manifest schema drift detected: {legacy_drift}",
            root_cause="Manifest SHA-256 was sealed under a known older canonical schema.",
            evidence={
                "checked": checked,
                "cache_hits": cache_hits,
                "legacy_drift": legacy_drift,
            },
            remediation="fractalpus smartscripts doctor --fix",
        )

    if fixed_legacy:
        return _make_check(
            cid,
            severity="ERROR",
            status="fixed",
            fixable=True,
            fixed=True,
            symptom=f"Migrated {len(fixed_legacy)} legacy SmartScript manifest(s): {fixed_legacy}",
            root_cause="Manifest SHA-256 was sealed under a known older canonical schema.",
            evidence={
                "checked": checked,
                "cache_hits": cache_hits,
                "fixed_legacy": fixed_legacy,
            },
        )

    return _make_check(
        cid,
        severity="ERROR",
        status="ok",
        symptom=f"Verified {checked} SmartScript manifest(s).",
        evidence={"checked": checked, "cache_hits": cache_hits},
    )


def _check_organ_runtime_activation(repo_root: Path, ctx: dict[str, Any]) -> dict[str, Any]:
    cid = "organ.runtime_activation"
    _ = ctx
    root_cfg_exists = (repo_root / "fractalpus.config.json").is_file()
    ops_cfg_path = repo_root / ".ops" / "fractalpus.json"
    ops_cfg_exists = ops_cfg_path.is_file()
    if not root_cfg_exists and not ops_cfg_exists:
        return _make_check(
            cid,
            severity="INFO",
            status="ok",
            symptom="Organ runtime activation audit skipped (uninitialized repository).",
            evidence={"available": True, "skipped": True, "reason": "not_applicable"},
        )
    ops_local_cfg_path = repo_root / ".ops" / "fractalpus.local.json"
    ops_cfg: dict[str, Any] | None = None
    for cfg_path in (ops_cfg_path, ops_local_cfg_path):
        if not cfg_path.is_file():
            continue
        try:
            parsed = json.loads(cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            return _make_check(
                cid,
                severity="INFO",
                status="ok",
                symptom="Organ runtime activation audit skipped (invalid JSON in .ops config).",
                evidence={"available": True, "skipped": True, "reason": "invalid_config_json"},
            )
        if not isinstance(parsed, dict):
            return _make_check(
                cid,
                severity="INFO",
                status="ok",
                symptom="Organ runtime activation audit skipped (invalid JSON in .ops config).",
                evidence={"available": True, "skipped": True, "reason": "invalid_config_json"},
            )
        if cfg_path == ops_cfg_path:
            ops_cfg = parsed
    if isinstance(ops_cfg, dict):
        oa_cfg = ops_cfg.get("organ_activation_audit")
        if oa_cfg is False or (
            isinstance(oa_cfg, dict)
            and (
                oa_cfg.get("enabled") is False
                or oa_cfg.get("retired") is True
                or str(oa_cfg.get("status") or "").strip().lower() in {"disabled", "retired"}
            )
        ):
            return _make_check(
                cid,
                severity="INFO",
                status="ok",
                symptom="Organ runtime activation audit skipped (disabled in config).",
                evidence={"available": True, "skipped": True, "reason": "disabled_in_config"},
            )
    if ctx.get("fast_default_run"):
        import importlib.util

        try:
            spec = importlib.util.find_spec("fractalpus.organ_activation_audit")
        except (ImportError, ModuleNotFoundError, ValueError):
            spec = None
        if spec is None:
            return _make_check(
                cid,
                severity="WARN",
                status="warn",
                fixable=False,
                symptom="Organ runtime activation audit module is unavailable.",
                root_cause="fractalpus.organ_activation_audit spec not found.",
                evidence={"available": False, "fast_mode": True},
                remediation="Ensure fractalpus/organ_activation_audit.py is installed and importable.",
            )
        return _make_check(
            cid,
            severity="INFO",
            status="ok",
            symptom=(
                "Organ runtime activation audit ready (fast doctor mode; "
                "run `fractalpus doctor --check organ.runtime_activation` for full audit)."
            ),
            evidence={
                "available": True,
                "fast_mode": True,
            },
        )

    try:
        from fractalpus import organ_activation_audit  # type: ignore[import-not-found]
    except ImportError as exc:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom="Organ runtime activation audit module is unavailable.",
            root_cause=f"ImportError loading fractalpus.organ_activation_audit: {exc}",
            evidence={"available": False, "error": str(exc)},
            remediation="Ensure fractalpus/organ_activation_audit.py is installed and importable.",
        )

    try:
        fast_ids: list[str] = []
        if not ctx.get("single_check") and not ctx.get("verify_live"):
            fast_ids = [
                str(o["id"])
                for o in getattr(organ_activation_audit, "ORGANS_REGISTRY", ())
                if isinstance(o, dict) and o.get("id") and o.get("id") != "subpackage_wiring_coverage"
            ]
        if fast_ids:
            try:
                report = organ_activation_audit.run_organ_activation_audit(
                    repo_root=repo_root,
                    include_downstream_init=False,
                    organ_ids=fast_ids,
                )
            except TypeError:
                report = organ_activation_audit.run_organ_activation_audit(
                    repo_root=repo_root,
                    include_downstream_init=False,
                )
        else:
            report = organ_activation_audit.run_organ_activation_audit(
                repo_root=repo_root,
                include_downstream_init=False,
            )
    except Exception as exc:
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom=f"Organ runtime activation audit raised {type(exc).__name__}: {exc}",
            root_cause="Unexpected exception while auditing organ runtime activation.",
            evidence={"available": True, "error": f"{type(exc).__name__}: {exc}"},
            remediation="Inspect fractalpus.organ_activation_audit for runtime errors.",
        )

    if not isinstance(report, dict):
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom="Organ runtime activation audit returned a non-dict report.",
            root_cause="Unexpected return type from run_organ_activation_audit.",
            evidence={"available": True, "type": type(report).__name__},
            remediation="Ensure run_organ_activation_audit returns the documented report dict.",
        )

    summary = report.get("summary") if isinstance(report.get("summary"), dict) else {}
    failing_verdicts = getattr(
        organ_activation_audit,
        "FAILING_VERDICTS",
        frozenset({"SHADOW_ONLY", "FLAG_GATED", "BYPASSED", "HALF_WIRED"}),
    )
    failing_organs: list[str] = [
        str(oid) for oid in (report.get("failing_organs") or []) if oid
    ]
    organs = report.get("organs") if isinstance(report.get("organs"), list) else []
    for org in organs:
        if isinstance(org, dict) and org.get("verdict") in failing_verdicts:
            oid = str(org.get("id") or "")
            if oid and oid not in failing_organs:
                failing_organs.append(oid)

    dormant_count = int(summary.get("dormant", 0) or 0)
    dormant_organs = [
        str(org.get("id"))
        for org in organs
        if isinstance(org, dict) and org.get("verdict") == "DORMANT" and org.get("id")
    ]
    evidence = {
        "available": True,
        "ok": report.get("ok"),
        "summary": summary,
        "failing_organs": failing_organs,
        "dormant_organs": dormant_organs,
        "elapsed_ms": report.get("elapsed_ms"),
    }

    if failing_organs or not report.get("ok", False):
        failing_label = ", ".join(failing_organs) if failing_organs else "unknown"
        return _make_check(
            cid,
            severity="ERROR",
            status="error",
            fixable=False,
            symptom=f"Core organ runtime activation failure: {failing_label}",
            root_cause="One or more core organs are SHADOW_ONLY, FLAG_GATED, BYPASSED, or HALF_WIRED.",
            evidence=evidence,
            remediation="Run `python -m fractalpus.organ_activation_audit` for per-organ details and remediations.",
        )

    if dormant_count > 0 or dormant_organs:
        dormant_label = ", ".join(dormant_organs) if dormant_organs else f"{dormant_count} organ(s)"
        return _make_check(
            cid,
            severity="WARN",
            status="warn",
            fixable=False,
            symptom=f"Core organ(s) active in config but dormant (zero recent receipts): {dormant_label}",
            root_cause="One or more active organs have no L4 ops receipts yet.",
            evidence=evidence,
            remediation="Run `python -m fractalpus.organ_activation_audit --strict-live` to inspect dormant organs.",
        )

    return _make_check(
        cid,
        severity="INFO",
        status="ok",
        symptom=f"All {summary.get('total', len(organs))} core organ(s) passed runtime activation checks.",
        evidence=evidence,
    )


CELL_CHECKS = {
    "ops.state_files": _check_ops_state_files,
    "smartscripts.integrity": _check_smartscripts_integrity,
    "organ.runtime_activation": _check_organ_runtime_activation,
}
