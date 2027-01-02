"""Plugin version drift, compounding hooks, organ activation, and registry/worktree hygiene."""

from __future__ import annotations

import ast
import json
import os
import re
import shutil
import subprocess
import sys
import time
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
from fractalpus.vitals.common import (
    _ADVISORY_SEVERITY,
    _GIT_TIMEOUT_SECONDS,
    _PYPROJECT_NAME_RE,
    _PYPROJECT_PROJECT_SECTION_RE,
    _PYPROJECT_VERSION_RE,
    _SEMVER_RE,
    FRACTALPUS_PKG_DIR,
    _load_sibling_loader,
    _parse_numeric_ts,
    _read_json_object,
    _resolve_fractalpus_plugin_dir,
)


def _emit_hygiene_telemetry(
    *,
    ops_dir: Path | None,
    check_name: str,
    effective: bool,
    behavioral_delta: str,
    detail: Mapping[str, Any] | None = None,
) -> None:
    """Emit fail-open DecisionContractV1/DecisionEffectV1 telemetry for hygiene checks."""
    if not (
        os.environ.get("FRACTALPUS_OPS_DIR")
        or (ops_dir is not None and Path(ops_dir).is_dir())
    ):
        return
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        is_effective = bool(effective)
        eff_ops = None if os.environ.get("FRACTALPUS_OPS_DIR") else ops_dir
        payload_detail: dict[str, Any] = {
            "surface": "session_start",
            "event": "vitals.hygiene.checks_hygiene.activation",
            "check": check_name,
        }
        if detail:
            payload_detail.update(detail)
        record_organ_activation(
            "fractalpus.vitals.checks_hygiene",
            phase="session_start",
            invoked=True,
            effective=is_effective,
            provenance="live_execution",
            ops_dir=eff_ops,
            detail=payload_detail,
            decision_contract={
                "schema_version": "DecisionContractV1",
                "default_on": True,
                "activation_mechanism": "session_start",
                "producer_id": "fractalpus.vitals.checks_hygiene",
                "consumer_id": "fractalpus.vitals.runner",
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "claimed_state": "EFFECTIVE" if is_effective else "INVOKED",
                "behavioral_delta": (
                    {"changed": True, "summary": behavioral_delta}
                    if is_effective
                    else {"changed": False, "reason": behavioral_delta}
                ),
            },
        )
    except Exception as exc:  # noqa: BLE001
        return {
            "status": "degraded",
            "degraded_reason": f"DEGRADED:{type(exc).__name__}: {exc}",
        }


def _parse_semver(raw: str | None) -> tuple[int, int, int, tuple[str, ...]] | None:
    """Parse a SemVer 2.0.0 string into ``(major, minor, patch, prerelease_tokens)``."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    match = _SEMVER_RE.match(text)
    if match is None:
        return None
    major, minor, patch = int(match.group(1)), int(match.group(2)), int(match.group(3))
    prerelease = match.group(4)
    tokens = tuple(prerelease.split(".")) if prerelease is not None else ()
    return (major, minor, patch, tokens)


def _compare_semver(
    a: tuple[int, int, int, tuple[str, ...]],
    b: tuple[int, int, int, tuple[str, ...]],
) -> int:
    """Compare two parsed SemVer 2.0.0 tuples per §11, returning -1, 0, or 1."""
    core_a = (a[0], a[1], a[2])
    core_b = (b[0], b[1], b[2])
    if core_a < core_b:
        return -1
    if core_a > core_b:
        return 1

    pre_a, pre_b = a[3], b[3]
    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1

    for tok_a, tok_b in zip(pre_a, pre_b):
        if tok_a == tok_b:
            continue
        num_a = tok_a.isdigit()
        num_b = tok_b.isdigit()
        if num_a and num_b:
            ia, ib = int(tok_a), int(tok_b)
            return -1 if ia < ib else 1
        if num_a != num_b:
            return -1 if num_a else 1
        return -1 if tok_a < tok_b else 1

    if len(pre_a) < len(pre_b):
        return -1
    if len(pre_a) > len(pre_b):
        return 1
    return 0


def _resolve_installed_distribution_version() -> str | None:
    """Resolve installed ``fractalpus`` distribution version from metadata only."""
    try:
        import importlib.metadata

        ver = importlib.metadata.version("fractalpus")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    except (ImportError, OSError, ValueError, AttributeError):
        # Distribution metadata unavailable in editable/uninstalled environments.
        pass
    return None


def _resolve_wheel_version(explicit_version: str | None = None) -> str | None:
    """Resolve the installed ``fractalpus`` wheel version, fail-safe to ``None``."""
    if explicit_version is not None:
        return str(explicit_version).strip() or None
    meta_ver = _resolve_installed_distribution_version()
    if meta_ver is not None:
        return meta_ver
    try:
        import fractalpus  # type: ignore[import-not-found]

        ver = getattr(fractalpus, "__version__", None)
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    except (ImportError, AttributeError, OSError, ValueError):
        # Package version attribute unavailable; caller treats wheel version as None.
        pass
    return None


def _resolve_repo_version(repo_root: Path) -> str | None:
    """Resolve ``[project].version`` from ``<repo_root>/pyproject.toml``."""
    pyproject_path = repo_root / "pyproject.toml"
    try:
        raw_bytes = pyproject_path.read_bytes()
    except OSError:
        return None
    try:
        import tomllib  # type: ignore[import-not-found]
    except ImportError:
        try:
            text = raw_bytes.decode("utf-8-sig")
            section_match = _PYPROJECT_PROJECT_SECTION_RE.search(text)
            if section_match is None:
                return None
            name_match = _PYPROJECT_NAME_RE.search(section_match.group(1))
            if name_match is None:
                return None
            proj_name = (name_match.group(1) or name_match.group(2) or "").strip().lower()
            if proj_name != "fractalpus":
                return None
            ver_match = _PYPROJECT_VERSION_RE.search(section_match.group(1))
            if ver_match is None:
                return None
            ver = (ver_match.group(1) or ver_match.group(2) or "").strip()
            return ver or None
        except (UnicodeDecodeError, ValueError, TypeError):
            # Fallback pyproject regex parse failed; return None so caller reports missing version.
            return None
    try:
        data = tomllib.loads(raw_bytes.decode("utf-8-sig"))
        project = data.get("project")
        if isinstance(project, Mapping):
            proj_name = project.get("name")
            if not isinstance(proj_name, str) or proj_name.strip().lower() != "fractalpus":
                return None
            ver = project.get("version")
            if isinstance(ver, str) and ver.strip():
                return ver.strip()
    except (UnicodeDecodeError, ValueError, TypeError, KeyError):
        # tomllib parse failed; return None so caller reports missing version.
        return None
    return None


def check_plugin_version_drift(
    repo_root: Path,
    *,
    plugin_json_path: Path | None = None,
    wheel_version: str | None = None,
    plugins_dir: Path | str | None = None,
    include_host_split_brain: bool | None = None,
    fast_local_only: bool = False,
) -> dict[str, Any]:
    """Detect plugin/wheel/repo drift plus multi-Python/MCP host split-brain."""
    root = Path(repo_root).expanduser()
    ops_dir = root / ".ops"
    target_plugin_json = (
        Path(plugin_json_path).expanduser()
        if plugin_json_path is not None
        else (_resolve_fractalpus_plugin_dir(plugins_dir) / "plugin.json")
    )
    resolved_wheel_ver = _resolve_wheel_version(wheel_version)
    repo_ver = _resolve_repo_version(root)
    plugin_data = _read_json_object(target_plugin_json)
    raw_plugin_ver = plugin_data.get("version") if isinstance(plugin_data, Mapping) else None
    plugin_ver = (
        raw_plugin_ver.strip()
        if isinstance(raw_plugin_ver, str) and raw_plugin_ver.strip()
        else None
    )
    plugin_semver = _parse_semver(plugin_ver)

    run_split_brain = (
        include_host_split_brain
        if include_host_split_brain is not None
        else (plugin_json_path is None and wheel_version is None)
    )

    def _emit_and_return(payload: dict[str, Any]) -> dict[str, Any]:
        status = str(payload.get("status") or "unknown")
        drift = bool(payload.get("drift_detected"))
        _emit_hygiene_telemetry(
            ops_dir=ops_dir,
            check_name="check_plugin_version_drift",
            effective=(status != "no_plugin_installed"),
            behavioral_delta=f"status={status};drift={drift};fast_local_only={fast_local_only}",
            detail={
                "status": status,
                "drift_detected": drift,
                "fast_local_only": fast_local_only,
            },
        )
        return payload

    def _attach_split_brain(payload: dict[str, Any]) -> dict[str, Any]:
        if not run_split_brain:
            return _emit_and_return(payload)
        sb = check_host_split_brain(
            root,
            plugin_json_path=target_plugin_json,
            plugins_dir=plugins_dir,
            fast_local_only=fast_local_only,
        )
        payload["host_split_brain"] = sb
        sb_alarms = sb.get("alarms") if isinstance(sb, Mapping) else None
        if isinstance(sb_alarms, list) and sb_alarms:
            existing_alarms = list(payload.get("alarms") or [])
            existing_alarms.extend(sb_alarms)
            payload["alarms"] = existing_alarms
            if payload.get("status") == "ok":
                payload["status"] = "advisory"
            payload["drift_detected"] = True
        return _emit_and_return(payload)

    if plugin_data is None or plugin_ver is None or plugin_semver is None:
        if plugin_data is None:
            reason = "missing_or_corrupt_plugin_json"
        elif plugin_ver is None:
            reason = "missing_plugin_version"
        else:
            reason = "unparseable_plugin_version"
        return _emit_and_return(
            {
                "status": "no_plugin_installed",
                "drift_detected": False,
                "plugin_json_path": str(target_plugin_json),
                "plugin_version": plugin_ver,
                "wheel_version": resolved_wheel_ver,
                "repo_version": repo_ver,
                "target_version": None,
                "target_source": None,
                "remediation": None,
                "reason": reason,
                "alarms": [],
            }
        )

    wheel_semver = _parse_semver(resolved_wheel_ver)
    repo_semver = _parse_semver(repo_ver)

    target_version: str | None = None
    target_source: str | None = None
    target_semver: tuple[int, int, int, tuple[str, ...]] | None = None

    if wheel_semver is not None and repo_semver is not None:
        cmp_val = _compare_semver(wheel_semver, repo_semver)
        if cmp_val > 0:
            target_version, target_source, target_semver = resolved_wheel_ver, "wheel", wheel_semver
        elif cmp_val < 0:
            target_version, target_source, target_semver = repo_ver, "repo", repo_semver
        else:
            target_version, target_source, target_semver = resolved_wheel_ver, "wheel+repo", wheel_semver
    elif wheel_semver is not None:
        target_version, target_source, target_semver = resolved_wheel_ver, "wheel", wheel_semver
    elif repo_semver is not None:
        target_version, target_source, target_semver = repo_ver, "repo", repo_semver

    wheel_lags_plugin = bool(
        wheel_semver is not None and _compare_semver(wheel_semver, plugin_semver) < 0
    )

    if target_semver is None or _compare_semver(plugin_semver, target_semver) >= 0:
        if wheel_lags_plugin:
            remediation = (
                "Host wheel version lags installed plugin; run: "
                "fractalpus upgrade --local-main (or reinstall across all local Python interpreters)"
            )
            alarm = {
                "code": "WHEEL_VERSION_DRIFT",
                "severity": _ADVISORY_SEVERITY,
                "detail": (
                    f"Running Python wheel version ({resolved_wheel_ver}) lags installed plugin "
                    f"version ({plugin_ver}). Remediation: {remediation}"
                ),
                "remediation": remediation,
            }
            return _attach_split_brain(
                {
                    "status": "advisory",
                    "drift_detected": True,
                    "wheel_lags_plugin": True,
                    "plugin_json_path": str(target_plugin_json),
                    "plugin_version": plugin_ver,
                    "wheel_version": resolved_wheel_ver,
                    "repo_version": repo_ver,
                    "target_version": plugin_ver,
                    "target_source": "plugin",
                    "remediation": remediation,
                    "alarms": [alarm],
                }
            )
        return _attach_split_brain(
            {
                "status": "ok",
                "drift_detected": False,
                "wheel_lags_plugin": False,
                "plugin_json_path": str(target_plugin_json),
                "plugin_version": plugin_ver,
                "wheel_version": resolved_wheel_ver,
                "repo_version": repo_ver,
                "target_version": target_version,
                "target_source": target_source,
                "remediation": None,
                "alarms": [],
            }
        )

    remediation = "auto-remediated by hooks/session_start.py or run: fractalpus install --mode copy --force"
    alarm = {
        "code": "PLUGIN_VERSION_DRIFT",
        "severity": _ADVISORY_SEVERITY,
        "detail": (
            f"Installed plugin version ({plugin_ver}) lags {target_source} version "
            f"({target_version}). Remediation: {remediation}"
        ),
        "remediation": remediation,
    }
    return _attach_split_brain(
        {
            "status": "advisory",
            "drift_detected": True,
            "plugin_json_path": str(target_plugin_json),
            "plugin_version": plugin_ver,
            "wheel_version": resolved_wheel_ver,
            "repo_version": repo_ver,
            "target_version": target_version,
            "target_source": target_source,
            "remediation": remediation,
            "alarms": [alarm],
        }
    )


def _discover_local_python_interpreters() -> list[Path]:
    """Discover local Python interpreters (current, PATH, and standard Windows/Conda installs)."""
    candidates: list[Path] = []
    if sys.executable:
        candidates.append(Path(sys.executable))
    for name in ("python", "python3"):
        found = shutil.which(name)
        if found:
            candidates.append(Path(found))
    if os.name == "nt":
        try:
            proc = subprocess.run(
                ["where.exe", "python"],
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0:
                for line in proc.stdout.splitlines():
                    p = Path(line.strip())
                    if p.is_file() and "WindowsApps" not in str(p):
                        candidates.append(p)
        except (OSError, subprocess.TimeoutExpired):
            pass
        home = Path.home()
        for rel in (
            home / "miniconda3" / "python.exe",
            home / "anaconda3" / "python.exe",
            home / "AppData" / "Local" / "Programs" / "Python" / "Python311" / "python.exe",
            home / "AppData" / "Local" / "Programs" / "Python" / "Python310" / "python.exe",
            Path("C:/Python311/python.exe"),
            Path("C:/Python310/python.exe"),
        ):
            if rel.is_file():
                candidates.append(rel)

    deduped: list[Path] = []
    seen: set[str] = set()
    for p in candidates:
        try:
            res = p.resolve()
        except OSError:
            continue
        key = str(res).lower() if os.name == "nt" else str(res)
        if key not in seen and res.is_file():
            seen.add(key)
            deduped.append(res)
    return deduped


def _is_same_python_executable(candidate: str | Path) -> bool:
    """Return True when ``candidate`` matches the running ``sys.executable`` path."""
    if not sys.executable:
        return False
    try:
        cand_s = os.path.abspath(str(Path(candidate).expanduser()))
        curr_s = os.path.abspath(sys.executable)
    except OSError:
        return False
    if os.name == "nt":
        return cand_s.lower() == curr_s.lower()
    return cand_s == curr_s


def _probe_python_fractalpus_version(
    python_exe: str,
    *,
    allow_subprocess: bool = True,
) -> str | None:
    """Return installed ``fractalpus`` version in ``python_exe``, or None if absent."""
    if _is_same_python_executable(python_exe):
        return _resolve_installed_distribution_version()
    if not allow_subprocess:
        return None
    try:
        proc = subprocess.run(
            [
                str(python_exe),
                "-c",
                "import importlib.metadata as m; print(m.version('fractalpus'))",
            ],
            capture_output=True,
            text=True,
            timeout=3.0,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode == 0:
            ver = proc.stdout.strip().splitlines()[0].strip() if proc.stdout.strip() else ""
            return ver or None
    except (OSError, subprocess.TimeoutExpired):
        pass
    return None


EXPECTED_MCP_TOOL_COUNT = 23


def _read_mcp_live_manifest(
    repo_root: Path,
    *,
    mcp_manifest: Mapping[str, Any] | None = None,
    mcp_manifest_path: Path | None = None,
) -> dict[str, Any]:
    """Load live MCP manifest (preferring ``.ops/mcp_server_live.json``)."""
    if isinstance(mcp_manifest, Mapping):
        return dict(mcp_manifest)
    candidates = (
        [Path(mcp_manifest_path).expanduser()]
        if mcp_manifest_path is not None
        else [
            repo_root / ".ops" / "mcp_server_live.json",
            repo_root / ".ops" / "mcp_server_status.json",
            repo_root / ".ops" / "mcp_health.json",
        ]
    )
    for rel in candidates:
        data = _read_json_object(rel)
        if isinstance(data, Mapping) and data:
            return dict(data)
    return {}


def _resolve_mcp_server_version(repo_root: Path, explicit_mcp_version: str | None = None) -> str | None:
    if explicit_mcp_version is not None:
        return str(explicit_mcp_version).strip() or None
    env_ver = os.environ.get("FRACTALPUS_MCP_VERSION", "").strip()
    if env_ver:
        return env_ver
    data = _read_mcp_live_manifest(repo_root)
    raw = data.get("version") or data.get("server_version") or data.get("fractalpus_version")
    if isinstance(raw, str) and raw.strip():
        return raw.strip()
    return None


_ALLOWED_NATIVE_BINARY_NAMES = frozenset({"fractalpus-native", "fractalpus-native.exe"})


def _probe_native_blood_binary(binary_path: Path | str | None = None) -> dict[str, Any]:
    """Check whether unified ``fractalpus-native`` binary is present and matches expected identity."""
    if binary_path is not None:
        cand = Path(binary_path).expanduser()
        ok = cand.is_file() and cand.name.lower() in _ALLOWED_NATIVE_BINARY_NAMES
        return {"available": ok, "binary": cand.name if ok else "fractalpus-native", "source": "explicit" if ok else "invalid_identity"}
    found = shutil.which("fractalpus-native")
    if found:
        return {"available": True, "binary": Path(found).name, "source": "path"}
    home = Path.home()
    for cand in (home / ".local" / "bin" / "fractalpus-native.exe", home / ".local" / "bin" / "fractalpus-native"):
        if cand.is_file():
            return {"available": True, "binary": cand.name, "source": "local_bin"}
    return {"available": False, "binary": "fractalpus-native", "source": "missing"}


def _evaluate_mcp_live_parity(
    repo_root: Path,
    *,
    plugin_ver: str | None,
    mcp_version: str | None = None,
    mcp_manifest: Mapping[str, Any] | None = None,
    mcp_manifest_path: Path | None = None,
    expected_mcp_tool_count: int = EXPECTED_MCP_TOOL_COUNT,
    require_positive_evidence: bool = False,
) -> tuple[dict[str, Any], list[str], list[dict[str, str]]]:
    manifest = _read_mcp_live_manifest(repo_root, mcp_manifest=mcp_manifest, mcp_manifest_path=mcp_manifest_path)
    explicit_ver = str(mcp_version).strip() if mcp_version is not None and str(mcp_version).strip() else None
    env_ver = os.environ.get("FRACTALPUS_MCP_VERSION", "").strip() or None
    manifest_ver = None
    if manifest:
        raw_v = manifest.get("version") or manifest.get("server_version") or manifest.get("fractalpus_version")
        if isinstance(raw_v, str) and raw_v.strip():
            manifest_ver = raw_v.strip()
    resolved_ver = explicit_ver or env_ver or manifest_ver
    reasons: list[str] = []
    alarms: list[dict[str, str]] = []
    if require_positive_evidence and not manifest:
        reasons.append("mcp_manifest_missing")
        alarms.append({"code": "MCP_MANIFEST_MISSING", "severity": _ADVISORY_SEVERITY, "detail": "Live MCP manifest (.ops/mcp_server_live.json) is missing.", "remediation": "Start/recycle the MCP server so it writes .ops/mcp_server_live.json."})
    p_sem, m_sem = _parse_semver(plugin_ver), _parse_semver(resolved_ver)
    if require_positive_evidence and m_sem is None:
        reasons.append("mcp_version_missing")
        alarms.append({"code": "MCP_VERSION_MISSING", "severity": _ADVISORY_SEVERITY, "detail": "Live MCP manifest lacks a valid semver version.", "remediation": "Recycle MCP server to emit a complete manifest."})
    elif m_sem is not None and p_sem is not None and _compare_semver(m_sem, p_sem) != 0:
        reasons.append("mcp_version_drift")
        rem = "Recycle the stale MCP server process so its version matches plugin.json."
        alarms.append({"code": "MCP_SERVER_VERSION_DRIFT", "severity": _ADVISORY_SEVERITY, "detail": f"MCP server version ({resolved_ver}) mismatches plugin.json ({plugin_ver}). Remediation: {rem}", "remediation": rem})
    raw_tc = manifest.get("tool_count") if manifest else None
    tool_count = raw_tc if isinstance(raw_tc, int) and not isinstance(raw_tc, bool) else None
    if require_positive_evidence and tool_count is None:
        reasons.append("mcp_tool_count_missing")
        alarms.append({"code": "MCP_TOOL_COUNT_MISSING", "severity": _ADVISORY_SEVERITY, "detail": "Live MCP manifest lacks integer tool_count.", "remediation": "Recycle MCP server to emit tool_count."})
    elif tool_count is not None and tool_count < int(expected_mcp_tool_count):
        reasons.append("mcp_tool_count_drift")
        alarms.append({"code": "MCP_TOOL_COUNT_DRIFT", "severity": _ADVISORY_SEVERITY, "detail": f"Live MCP server exposes {tool_count} tool(s), expected >={expected_mcp_tool_count}.", "remediation": "Recycle stale MCP server process to load the full unified tool surface."})
    raw_root = manifest.get("repo_root") if manifest else None
    root_match: bool | None = None
    if isinstance(raw_root, str) and raw_root.strip():
        try:
            root_match = Path(raw_root).expanduser().resolve() == repo_root.expanduser().resolve()
        except OSError:
            root_match = False
        if not root_match:
            reasons.append("mcp_repo_root_drift")
            alarms.append({"code": "MCP_REPO_ROOT_DRIFT", "severity": _ADVISORY_SEVERITY, "detail": "Live MCP server repo_root does not match active workspace root.", "remediation": "Re-target or restart MCP server against the active workspace root."})
    elif require_positive_evidence:
        root_match = False
        reasons.append("mcp_repo_root_missing")
        alarms.append({"code": "MCP_REPO_ROOT_MISSING", "severity": _ADVISORY_SEVERITY, "detail": "Live MCP manifest lacks repo_root.", "remediation": "Recycle MCP server against the active workspace root."})
    epoch_doc = _read_json_object(repo_root / ".ops" / "upgrade_epoch.json")
    expected_epoch = (epoch_doc.get("upgrade_epoch") if isinstance(epoch_doc, Mapping) and epoch_doc.get("upgrade_epoch") is not None else (epoch_doc.get("epoch") if isinstance(epoch_doc, Mapping) else None))
    live_epoch = manifest.get("upgrade_epoch") if manifest else None
    if expected_epoch is not None and live_epoch != expected_epoch:
        reasons.append("mcp_upgrade_epoch_drift")
        alarms.append({"code": "MCP_UPGRADE_EPOCH_DRIFT", "severity": _ADVISORY_SEVERITY, "detail": f"Live MCP upgrade_epoch ({live_epoch!r}) lags expected epoch ({expected_epoch!r}).", "remediation": "Recycle MCP server so it loads the latest upgrade epoch."})
    return ({"manifest_present": bool(manifest), "version": resolved_ver, "tool_count": tool_count, "expected_tool_count": int(expected_mcp_tool_count), "repo_root_matches": root_match, "upgrade_epoch": live_epoch, "expected_upgrade_epoch": expected_epoch, "parity_ok": not reasons}, reasons, alarms)


def check_parity_gate(
    repo_root: Path,
    *,
    plugin_json_path: Path | None = None,
    plugins_dir: Path | str | None = None,
    python_interpreters: Sequence[Path | str] | None = None,
    mcp_version: str | None = None,
    mcp_manifest: Mapping[str, Any] | None = None,
    mcp_manifest_path: Path | None = None,
    expected_mcp_tool_count: int = EXPECTED_MCP_TOOL_COUNT,
    native_binary_path: Path | str | None = None,
    main_version: str | None = None,
    probe_fn: Any | None = None,
) -> dict[str, Any]:
    """Enforce PARITY(G) across main, wheels, plugin, live 23-tool MCP, and Blood binary."""
    root = Path(repo_root).expanduser()
    sb = check_host_split_brain(
        root,
        plugin_json_path=plugin_json_path,
        plugins_dir=plugins_dir,
        python_interpreters=python_interpreters,
        mcp_version=mcp_version,
        mcp_manifest=mcp_manifest,
        mcp_manifest_path=mcp_manifest_path,
        expected_mcp_tool_count=expected_mcp_tool_count,
        probe_fn=probe_fn,
        require_positive_evidence=True,
    )
    resolved_main = str(main_version).strip() if main_version else _resolve_repo_version(root)
    plugin_ver = sb.get("plugin_version")
    alarms = list(sb.get("alarms") or [])
    drift_reasons = list(sb.get("drift_reasons") or [])
    main_sem, plugin_sem = _parse_semver(resolved_main), _parse_semver(plugin_ver)
    if main_sem is None:
        drift_reasons.append("main_version_missing")
        alarms.append({"code": "MAIN_VERSION_MISSING", "severity": _ADVISORY_SEVERITY, "detail": "Repository pyproject.toml lacks a valid fractalpus semver version.", "remediation": "Restore valid [project].version in pyproject.toml."})
    if plugin_sem is None:
        drift_reasons.append("plugin_version_missing")
        alarms.append({"code": "PLUGIN_VERSION_MISSING", "severity": _ADVISORY_SEVERITY, "detail": "Installed plugin.json is missing or lacks a valid semver version.", "remediation": "Run fractalpus upgrade --local-main."})
    elif main_sem is not None and _compare_semver(plugin_sem, main_sem) != 0:
        drift_reasons.append("plugin_lags_main" if _compare_semver(plugin_sem, main_sem) < 0 else "plugin_version_mismatch")
        alarms.append({"code": "PLUGIN_MAIN_VERSION_DRIFT", "severity": _ADVISORY_SEVERITY, "detail": f"Installed plugin ({plugin_ver}) mismatches main ({resolved_main}).", "remediation": "Run fractalpus upgrade --local-main."})
    wheel_versions = [v for v in (sb.get("interpreter_versions") or {}).values() if _parse_semver(v) is not None]
    if not wheel_versions:
        drift_reasons.append("wheels_missing")
        alarms.append({"code": "HOST_WHEELS_MISSING", "severity": _ADVISORY_SEVERITY, "detail": "No local Python interpreter reported a valid installed fractalpus wheel version.", "remediation": "Install fractalpus across local Python interpreters via fractalpus upgrade --local-main."})
    elif (
        plugin_sem is not None
        and any(_compare_semver(_parse_semver(v), plugin_sem) != 0 for v in wheel_versions if _parse_semver(v) is not None)
        and "python_version_drift" not in drift_reasons
    ):
        drift_reasons.append("wheel_version_mismatch")
        alarms.append({"code": "HOST_PYTHON_VERSION_DRIFT", "severity": _ADVISORY_SEVERITY, "detail": f"Installed wheel versions {sorted(set(wheel_versions))} mismatch plugin ({plugin_ver}).", "remediation": "Run fractalpus upgrade --local-main."})
    native_info = _probe_native_blood_binary(native_binary_path)
    if not native_info["available"]:
        drift_reasons.append("native_blood_missing")
        alarms.append({"code": "NATIVE_BLOOD_MISSING", "severity": _ADVISORY_SEVERITY, "detail": "Unified fractalpus-native Blood binary not found on PATH.", "remediation": "Run fractalpus upgrade --local-main --targets native."})
    parity_ok = not drift_reasons
    return {
        "status": "ok" if parity_ok else _ADVISORY_SEVERITY,
        "parity_ok": parity_ok,
        "up_to_date": parity_ok,
        "drift_reasons": drift_reasons,
        "dimensions": {
            "main": {"version": resolved_main},
            "wheels": {"interpreter_versions": sb.get("interpreter_versions", {}), "lagging_interpreters": sb.get("lagging_interpreters", []), "parity_ok": not any(r in drift_reasons for r in ("python_version_drift", "wheels_missing", "wheel_version_mismatch"))},
            "plugin": {"version": plugin_ver, "parity_ok": not any(r in drift_reasons for r in ("plugin_version_missing", "plugin_lags_main", "plugin_version_mismatch"))},
            "mcp_live": sb.get("mcp_live", {}),
            "native_blood": native_info,
        },
        "alarms": alarms,
    }


def check_host_split_brain(
    repo_root: Path,
    *,
    plugin_json_path: Path | None = None,
    plugins_dir: Path | str | None = None,
    python_interpreters: Sequence[Path | str] | None = None,
    mcp_version: str | None = None,
    mcp_manifest: Mapping[str, Any] | None = None,
    mcp_manifest_path: Path | None = None,
    expected_mcp_tool_count: int = EXPECTED_MCP_TOOL_COUNT,
    probe_fn: Any | None = None,
    require_positive_evidence: bool = False,
    fast_local_only: bool = False,
) -> dict[str, Any]:
    """Detect multi-Python version drift (miniconda3 vs Python311/310) & stale MCP vs plugin.json."""
    root = Path(repo_root).expanduser()
    target_plugin_json = (
        Path(plugin_json_path).expanduser()
        if plugin_json_path is not None
        else (_resolve_fractalpus_plugin_dir(plugins_dir) / "plugin.json")
    )
    plugin_data = _read_json_object(target_plugin_json)
    raw_pver = plugin_data.get("version") if isinstance(plugin_data, Mapping) else None
    plugin_ver = raw_pver.strip() if isinstance(raw_pver, str) and raw_pver.strip() else None
    plugin_semver = _parse_semver(plugin_ver)
    repo_ver = _resolve_repo_version(root)

    if python_interpreters is not None:
        interpreters = [str(p) for p in python_interpreters]
    elif fast_local_only:
        interpreters = [sys.executable] if sys.executable else []
    else:
        interpreters = [str(p) for p in _discover_local_python_interpreters()]
    prober = (
        probe_fn
        if callable(probe_fn)
        else (lambda py: _probe_python_fractalpus_version(py, allow_subprocess=not fast_local_only))
    )
    interpreter_versions: dict[str, str | None] = {}
    for py in interpreters:
        interpreter_versions[py] = prober(py)

    installed_versions = {v for v in interpreter_versions.values() if isinstance(v, str) and v.strip()}
    lagging_interpreters: list[str] = []
    if plugin_semver is not None:
        for py, ver in interpreter_versions.items():
            v_sem = _parse_semver(ver)
            if v_sem is not None and _compare_semver(v_sem, plugin_semver) < 0:
                lagging_interpreters.append(f"{py}={ver}")

    alarms: list[dict[str, str]] = []
    drift_reasons: list[str] = []
    python_drift = len(installed_versions) > 1 or bool(lagging_interpreters)
    if python_drift:
        drift_reasons.append("python_version_drift")
        remediation = "Synchronize all local Python interpreters with `fractalpus upgrade --local-main`."
        alarms.append(
            {
                "code": "HOST_PYTHON_VERSION_DRIFT",
                "severity": _ADVISORY_SEVERITY,
                "detail": (
                    f"Multi-Python Fractalpus version drift detected: "
                    f"versions={sorted(installed_versions)}, plugin={plugin_ver}, "
                    f"lagging={lagging_interpreters}. Remediation: {remediation}"
                ),
                "remediation": remediation,
            }
        )

    mcp_live_info, mcp_reasons, mcp_alarms = _evaluate_mcp_live_parity(
        root,
        plugin_ver=plugin_ver,
        mcp_version=mcp_version,
        mcp_manifest=mcp_manifest,
        mcp_manifest_path=mcp_manifest_path,
        expected_mcp_tool_count=expected_mcp_tool_count,
        require_positive_evidence=require_positive_evidence,
    )
    drift_reasons.extend(mcp_reasons)
    alarms.extend(mcp_alarms)
    mcp_drift = bool(mcp_reasons)
    resolved_mcp_ver = mcp_live_info.get("version")

    return {
        "status": "advisory" if alarms else "ok",
        "split_brain_detected": bool(alarms),
        "parity_ok": not alarms,
        "up_to_date": not alarms,
        "drift_reasons": drift_reasons,
        "python_drift_detected": python_drift,
        "mcp_drift_detected": mcp_drift,
        "plugin_version": plugin_ver,
        "repo_version": repo_ver,
        "mcp_version": resolved_mcp_ver,
        "mcp_live": mcp_live_info,
        "interpreter_versions": interpreter_versions,
        "lagging_interpreters": lagging_interpreters,
        "alarms": alarms,
    }


def _collect_enabled_hook_commands(node: Any, out: list[str]) -> None:
    """Recursively collect ``command`` strings from enabled hook entries."""
    if isinstance(node, Mapping):
        if node.get("enabled") is False:
            return
        cmd = node.get("command")
        if isinstance(cmd, str):
            out.append(cmd)
        for key, value in node.items():
            if key == "command":
                continue
            _collect_enabled_hook_commands(value, out)
    elif isinstance(node, list):
        for item in node:
            _collect_enabled_hook_commands(item, out)


def _extract_referenced_stems_from_script(
    script_path: Path,
    known_stems: set[str],
) -> set[str]:
    """Extract sibling/hook module stems referenced by a dispatcher or helper script."""
    referenced: set[str] = set()
    try:
        source = script_path.read_text(encoding="utf-8", errors="ignore")
    except OSError:
        return referenced
    try:
        tree = ast.parse(source, filename=str(script_path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                func = node.func
                func_name = (
                    func.id
                    if isinstance(func, ast.Name)
                    else (func.attr if isinstance(func, ast.Attribute) else "")
                )
                if (
                    func_name
                    in {
                        "_load_sibling_module",
                        "load_sibling_module",
                        "try_load_sibling_module",
                        "import_module",
                        "spec_from_file_location",
                    }
                    and node.args
                ):
                    arg0 = node.args[0]
                    if isinstance(arg0, ast.Constant) and isinstance(arg0.value, str):
                        val = arg0.value.strip()
                        referenced.add(val.removesuffix(".py").rsplit("/", 1)[-1])
                        referenced.add(val.rsplit(".", 1)[-1])
            elif isinstance(node, ast.ImportFrom) and node.module:
                for mod_part in (node.module, *(alias.name for alias in node.names)):
                    referenced.add(mod_part.rsplit(".", 1)[-1])
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    referenced.add(alias.name.rsplit(".", 1)[-1])
            elif isinstance(node, ast.Constant) and isinstance(node.value, str):
                val = node.value.strip()
                norm_stem = val.removesuffix(".py").rsplit("/", 1)[-1].rsplit(".", 1)[-1]
                if norm_stem in known_stems:
                    referenced.add(norm_stem)
    except SyntaxError:
        for match in re.finditer(r"load_sibling_module\(\s*['\"]([A-Za-z0-9_]+)['\"]", source):
            referenced.add(match.group(1))
    return referenced


def _discover_dispatcher_wired_hooks(
    target_hooks_dir: Path,
    commands: Sequence[str],
    discovered_hooks: Sequence[str],
) -> set[str]:
    """Return hook filenames referenced by enabled ``*_dispatcher.py`` scripts in ``hooks.json``."""
    wired: set[str] = set()
    if not target_hooks_dir.is_dir() or not commands:
        return wired
    stem_to_filename = {Path(name).stem: name for name in discovered_hooks}
    known_stems = set(stem_to_filename)
    dispatcher_files = sorted(
        entry
        for entry in target_hooks_dir.iterdir()
        if entry.is_file() and entry.name.endswith("_dispatcher.py")
    )
    active_dispatchers: list[Path] = []
    for disp in dispatcher_files:
        pat = re.compile(rf"(?:^|[/\\ \t'\"]){re.escape(disp.name)}(?:$|[\s'\"])")
        if any(pat.search(cmd) for cmd in commands):
            active_dispatchers.append(disp)

    queue: list[tuple[Path, int]] = [(disp, 0) for disp in active_dispatchers]
    visited: set[Path] = set()
    while queue:
        script_path, depth = queue.pop(0)
        if script_path in visited:
            continue
        visited.add(script_path)
        refs = _extract_referenced_stems_from_script(script_path, known_stems)
        for stem in refs:
            fname = stem_to_filename.get(stem)
            if fname is not None:
                wired.add(fname)
            if depth == 0:
                sib = target_hooks_dir / f"{stem}.py"
                if sib.is_file() and sib not in visited:
                    queue.append((sib, 1))
    return wired


def _is_deprecated_hook_shim(path: Path) -> bool:
    """Exclude explicitly retired compatibility shims, even in older plugin copies."""
    try:
        with path.open("rb") as source:
            return source.readline(128).startswith(b'"""Deprecated no-op shim')
    except OSError:
        return False


def check_compounding_hooks_unwired(
    repo_root: Path,
    *,
    hooks_dir: Path | None = None,
    hooks_json_path: Path | None = None,
    plugins_dir: Path | str | None = None,
) -> dict[str, Any]:
    """Detect ``*_hook.py`` / ``*_guard.py`` files not referenced by enabled ``hooks.json`` commands."""
    root = Path(repo_root).expanduser()
    if hooks_dir is not None or hooks_json_path is not None:
        target_hooks_dir = (
            Path(hooks_dir).expanduser() if hooks_dir is not None else (root / "hooks")
        )
        target_hooks_json = (
            Path(hooks_json_path).expanduser()
            if hooks_json_path is not None
            else (root / "hooks.json")
        )
        no_dir_reason = "no_hooks_dir"
    elif plugins_dir is not None:
        plugin_dir = _resolve_fractalpus_plugin_dir(plugins_dir)
        target_hooks_dir = plugin_dir / "hooks"
        target_hooks_json = plugin_dir / "hooks.json"
        no_dir_reason = "no_plugin_installed"
    elif (root / "hooks").is_dir() and (root / "hooks.json").is_file():
        target_hooks_dir = root / "hooks"
        target_hooks_json = root / "hooks.json"
        no_dir_reason = "no_hooks_dir"
    else:
        plugin_dir = _resolve_fractalpus_plugin_dir(None)
        target_hooks_dir = plugin_dir / "hooks"
        target_hooks_json = plugin_dir / "hooks.json"
        no_dir_reason = "no_plugin_installed"
    hooks_json_exists = target_hooks_json.is_file()

    if not target_hooks_dir.is_dir():
        result = {
            "status": "ok",
            "hooks_dir": str(target_hooks_dir),
            "hooks_json_path": str(target_hooks_json),
            "hooks_json_exists": hooks_json_exists,
            "discovered_hooks": [],
            "wired_hooks": [],
            "unwired_hooks": [],
            "remediation": None,
            "reason": no_dir_reason,
            "alarms": [],
        }
        _emit_hygiene_telemetry(
            ops_dir=root / ".ops",
            check_name="check_compounding_hooks_unwired",
            effective=False,
            behavioral_delta=f"status=ok;reason={no_dir_reason}",
            detail={"status": "ok", "reason": no_dir_reason, "unwired_count": 0},
        )
        return result

    discovered_hooks = sorted(
        entry.name
        for entry in target_hooks_dir.iterdir()
        if entry.is_file()
        and not entry.name.startswith("_")
        and (entry.name.endswith("_hook.py") or entry.name.endswith("_guard.py"))
        and not _is_deprecated_hook_shim(entry)
    )

    hooks_data = _read_json_object(target_hooks_json)
    commands: list[str] = []
    if isinstance(hooks_data, Mapping):
        for value in hooks_data.values():
            if isinstance(value, Mapping) and value.get("enabled") is False:
                continue
            _collect_enabled_hook_commands(value, commands)

    dispatcher_wired = _discover_dispatcher_wired_hooks(
        target_hooks_dir, commands, discovered_hooks
    )

    wired_hooks: list[str] = []
    unwired_hooks: list[str] = []
    for name in discovered_hooks:
        pat = re.compile(rf"(?:^|[/\\ \t'\"]){re.escape(name)}(?:$|[\s'\"])")
        if any(pat.search(cmd) for cmd in commands) or name in dispatcher_wired:
            wired_hooks.append(name)
        else:
            unwired_hooks.append(name)

    if unwired_hooks:
        remediation = (
            "Register each unwired hook in hooks.json under the appropriate lifecycle event "
            "(or wire through an active dispatcher, or remove/rename obsolete files)."
        )
        alarm = {
            "code": "COMPOUNDING_HOOKS_UNWIRED",
            "severity": _ADVISORY_SEVERITY,
            "detail": (
                f"Unwired hook file(s) in {target_hooks_dir.name}/ not referenced in "
                f"{target_hooks_json.name} or any active dispatcher: {', '.join(unwired_hooks)}. "
                f"Remediation: {remediation}"
            ),
            "remediation": remediation,
        }
        result = {
            "status": "advisory",
            "hooks_dir": str(target_hooks_dir),
            "hooks_json_path": str(target_hooks_json),
            "hooks_json_exists": hooks_json_exists,
            "discovered_hooks": discovered_hooks,
            "wired_hooks": wired_hooks,
            "dispatcher_wired_hooks": sorted(dispatcher_wired),
            "unwired_hooks": unwired_hooks,
            "remediation": remediation,
            "alarms": [alarm],
        }
        _emit_hygiene_telemetry(
            ops_dir=root / ".ops",
            check_name="check_compounding_hooks_unwired",
            effective=True,
            behavioral_delta=f"status=advisory;unwired_count={len(unwired_hooks)}",
            detail={"status": "advisory", "unwired_count": len(unwired_hooks)},
        )
        return result

    result = {
        "status": "ok",
        "hooks_dir": str(target_hooks_dir),
        "hooks_json_path": str(target_hooks_json),
        "hooks_json_exists": hooks_json_exists,
        "discovered_hooks": discovered_hooks,
        "wired_hooks": wired_hooks,
        "dispatcher_wired_hooks": sorted(dispatcher_wired),
        "unwired_hooks": unwired_hooks,
        "remediation": None,
        "alarms": [],
    }
    _emit_hygiene_telemetry(
        ops_dir=root / ".ops",
        check_name="check_compounding_hooks_unwired",
        effective=bool(discovered_hooks),
        behavioral_delta=f"status=ok;wired_count={len(wired_hooks)}",
        detail={"status": "ok", "wired_count": len(wired_hooks), "unwired_count": 0},
    )
    return result


def _derive_health_state(
    *,
    jev_cfg: Mapping[str, Any],
    jev_live_check: Mapping[str, Any],
    astra_check: Mapping[str, Any] | None = None,
    config_keys_check: Mapping[str, Any],
    observer: Mapping[str, Any],
    topology_check: Mapping[str, Any] | None = None,
    gh_check: Mapping[str, Any] | None = None,
) -> str:
    """Derive a single canonical health state from ``HEALTH_STATES``."""
    obs_state = str(observer.get("health_state", "no_opportunity"))
    if obs_state == "telemetry_unknown":
        return "telemetry_unknown"
    if obs_state == "degraded":
        return "degraded"

    if isinstance(topology_check, Mapping) and topology_check.get("status") == "alarm":
        return "degraded"
    if isinstance(gh_check, Mapping) and gh_check.get("status") == "alarm":
        return "degraded"

    astra_map = astra_check if isinstance(astra_check, Mapping) else {}
    any_required = bool(jev_live_check.get("required")) or bool(astra_map.get("required"))
    if jev_cfg.get("enabled") is False and not any_required:
        return "disabled"

    if (
        jev_live_check.get("status") == "alarm"
        or astra_map.get("status") == "alarm"
        or config_keys_check.get("status") == "alarm"
    ):
        return "degraded"

    if jev_live_check.get("required") and int(jev_live_check.get("receipt_count", 0)) == 0:
        return "degraded"

    if not any_required:
        if obs_state == "healthy":
            return "healthy"
        return "disabled" if jev_cfg.get("enabled") is False else "no_opportunity"

    if obs_state == "healthy":
        return "healthy"
    if int(jev_live_check.get("receipt_count", 0)) > 0 or int(astra_map.get("receipt_count", 0)) > 0:
        return "healthy"
    return "no_opportunity"


def _check_organ_activation(
    root: Path,
    *,
    fast_local_only: bool = False,
) -> tuple[dict[str, Any], list[dict[str, str]]]:
    """Run runtime organ-activation audit and return (check_dict, alarms)."""
    if fast_local_only:
        check = {
            "status": "skipped",
            "available": True,
            "ok": True,
            "reason": "fast_local_only",
            "summary": {},
            "failing_organs": [],
            "dormant_organs": [],
        }
        _emit_hygiene_telemetry(
            ops_dir=root / ".ops",
            check_name="_check_organ_activation",
            effective=False,
            behavioral_delta="status=skipped;reason=fast_local_only",
            detail={"status": "skipped", "reason": "fast_local_only"},
        )
        return check, []

    root_cfg_exists = (root / "fractalpus.config.json").is_file()
    ops_cfg_path = root / ".ops" / "fractalpus.json"
    ops_cfg_exists = ops_cfg_path.is_file()
    if not root_cfg_exists and not ops_cfg_exists:
        return (
            {
                "status": "skipped",
                "available": True,
                "ok": True,
                "reason": "fractalpus.config.json not present",
                "summary": {},
                "failing_organs": [],
                "dormant_organs": [],
            },
            [],
        )

    if ops_cfg_exists:
        try:
            ops_cfg = json.loads(ops_cfg_path.read_text(encoding="utf-8"))
        except (OSError, json.JSONDecodeError):
            ops_cfg = None
        if isinstance(ops_cfg, Mapping):
            oa_cfg = ops_cfg.get("organ_activation_audit")
            if oa_cfg is False or (
                isinstance(oa_cfg, Mapping)
                and (
                    oa_cfg.get("enabled") is False
                    or oa_cfg.get("retired") is True
                    or str(oa_cfg.get("status") or "").strip().lower() in {"disabled", "retired"}
                )
            ):
                return (
                    {
                        "status": "skipped",
                        "available": True,
                        "ok": True,
                        "reason": "disabled_in_config",
                        "summary": {},
                        "failing_organs": [],
                        "dormant_organs": [],
                    },
                    [],
                )
            if not root_cfg_exists and not any(
                k in ops_cfg for k in ("adaptive_routing", "shift_budgets", "models")
            ):
                return (
                    {
                        "status": "skipped",
                        "available": True,
                        "ok": True,
                        "reason": "not_full_fractalpus_config",
                        "summary": {},
                        "failing_organs": [],
                        "dormant_organs": [],
                    },
                    [],
                )

    organ_activation_audit: Any | None = None
    try:
        from fractalpus import organ_activation_audit as _mod

        organ_activation_audit = _mod
    except ImportError:
        organ_activation_audit = _load_sibling_loader().try_load_sibling_module(
            "organ_activation_audit",
            base_dir=FRACTALPUS_PKG_DIR,
            cache_name="fractalpus.organ_activation_audit",
        )

    if organ_activation_audit is None:
        return (
            {
                "status": "unavailable",
                "ok": None,
                "error": "fractalpus.organ_activation_audit unavailable",
                "summary": {},
                "failing_organs": [],
                "dormant_organs": [],
            },
            [],
        )

    try:
        report = organ_activation_audit.run_organ_activation_audit(
            repo_root=root,
            include_downstream_init=False,
        )
    except Exception as exc:  # noqa: BLE001
        return (
            {
                "status": "error",
                "ok": None,
                "error": f"{type(exc).__name__}: {exc}",
                "summary": {},
                "failing_organs": [],
                "dormant_organs": [],
            },
            [],
        )

    failing_verdicts = getattr(
        organ_activation_audit,
        "FAILING_VERDICTS",
        frozenset({"SHADOW_ONLY", "FLAG_GATED", "BYPASSED", "HALF_WIRED"}),
    )
    failing_organs: list[str] = []
    dormant_organs: list[str] = []
    alarms: list[dict[str, str]] = []

    raw_organs = report.get("organs")
    if isinstance(raw_organs, Sequence) and not isinstance(raw_organs, (str, bytes)):
        for organ in raw_organs:
            if not isinstance(organ, Mapping):
                continue
            organ_id = str(organ.get("id") or "unknown").strip()
            verdict = str(organ.get("verdict") or "").strip().upper()
            reason = str(organ.get("reason") or "").strip()
            suffix = f": {reason}" if reason else ""
            if verdict in failing_verdicts:
                failing_organs.append(organ_id)
                alarms.append(
                    {
                        "code": "ORGAN_ACTIVATION_FAILED",
                        "severity": "alarm",
                        "detail": f"Organ '{organ_id}' verdict={verdict}{suffix}",
                    }
                )
            elif verdict == "DORMANT":
                dormant_organs.append(organ_id)
                alarms.append(
                    {
                        "code": "ORGAN_DORMANT",
                        "severity": _ADVISORY_SEVERITY,
                        "detail": f"Organ '{organ_id}' verdict=DORMANT{suffix}",
                    }
                )

    raw_failing = report.get("failing_organs")
    if isinstance(raw_failing, Sequence) and not isinstance(raw_failing, (str, bytes)):
        for item in raw_failing:
            organ_id = str(item or "").strip()
            if not organ_id or organ_id in failing_organs:
                continue
            failing_organs.append(organ_id)
            alarms.append(
                {
                    "code": "ORGAN_ACTIVATION_FAILED",
                    "severity": "alarm",
                    "detail": f"Organ '{organ_id}' failed runtime activation audit",
                }
            )

    has_failing_alarm = any(a.get("code") == "ORGAN_ACTIVATION_FAILED" for a in alarms)
    if not report.get("ok", True) and not has_failing_alarm:
        alarms.append(
            {
                "code": "ORGAN_ACTIVATION_FAILED",
                "severity": "alarm",
                "detail": "Organ runtime activation audit reported ok=False",
            }
        )
        has_failing_alarm = True

    summary = dict(report.get("summary") or {}) if isinstance(report.get("summary"), Mapping) else {}
    status = "alarm" if (failing_organs or has_failing_alarm) else ("warning" if dormant_organs else "ok")
    check: dict[str, Any] = {
        "status": status,
        "ok": False if (failing_organs or has_failing_alarm) else bool(report.get("ok", True)),
        "summary": summary,
        "failing_organs": failing_organs,
        "dormant_organs": dormant_organs,
    }
    _emit_hygiene_telemetry(
        ops_dir=root / ".ops",
        check_name="_check_organ_activation",
        effective=True,
        behavioral_delta=(
            f"status={status};failing={len(failing_organs)};dormant={len(dormant_organs)}"
        ),
        detail={
            "status": status,
            "failing_count": len(failing_organs),
            "dormant_count": len(dormant_organs),
        },
    )
    return check, alarms


def _check_registry_entry_staleness(
    entry_id: str,
    entry: Mapping[str, Any],
    *,
    rel_path: str,
    now: float,
    max_stale_age_s: float,
) -> dict[str, Any] | None:
    """Return a stale finding dict if ``entry`` has an expired timestamp field."""
    ts_keys = ("heartbeat_ts", "last_heartbeat_ts", "last_seen_ts", "updated_at", "recorded_at", "ts")
    ts_val: float | None = None
    for key in ts_keys:
        if key in entry:
            ts_val = _parse_numeric_ts(entry.get(key))
            if ts_val is not None:
                break
    if ts_val is None:
        return None
    age_s = now - ts_val
    if age_s > max_stale_age_s:
        return {
            "kind": "stale_registry_entry",
            "path": rel_path,
            "entry": entry_id,
            "age_s": round(age_s, 1),
            "detail": (
                f"Registry entry {entry_id!r} in {rel_path} is stale "
                f"({round(age_s, 1)}s > {max_stale_age_s}s)."
            ),
        }
    return None


def check_registry_worktree_hygiene(
    repo_root: Path | str | None = None,
    *,
    max_stale_age_s: float = 86400.0,
    now_ts: float | None = None,
    fast_local_only: bool = False,
) -> dict[str, Any]:
    """Advisory, fail-open check for stale ``.ops/*registry*.json`` entries and orphaned git worktrees."""
    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    ops_dir = root / ".ops"
    now = float(now_ts) if now_ts is not None else time.time()
    max_age = float(max_stale_age_s)

    findings: list[dict[str, Any]] = []
    stale_count = 0
    corrupt_count = 0
    orphaned_count = 0
    git_skipped = bool(fast_local_only)

    try:
        if ops_dir.is_dir():
            for reg_path in sorted(ops_dir.glob("*registry*.json")):
                if not reg_path.is_file():
                    continue
                rel_path = f".ops/{reg_path.name}"
                try:
                    payload = json.loads(reg_path.read_text(encoding="utf-8-sig"))
                except (OSError, ValueError, TypeError) as exc:
                    corrupt_count += 1
                    findings.append(
                        {
                            "kind": "corrupt_registry",
                            "path": rel_path,
                            "detail": f"Unreadable or corrupt registry JSON {rel_path}: {type(exc).__name__}.",
                        }
                    )
                    continue

                if isinstance(payload, dict):
                    container = payload.get("entries")
                    if isinstance(container, dict):
                        items: list[tuple[str, Any]] = [
                            (str(k), v) for k, v in container.items()
                        ]
                    elif isinstance(container, list):
                        items = [
                            (str(v.get("id") or v.get("name") or i), v)
                            for i, v in enumerate(container)
                            if isinstance(v, Mapping)
                        ]
                    else:
                        top_finding = _check_registry_entry_staleness(
                            reg_path.stem,
                            payload,
                            rel_path=rel_path,
                            now=now,
                            max_stale_age_s=max_age,
                        )
                        if top_finding is not None:
                            stale_count += 1
                            findings.append(top_finding)
                            items = []
                        else:
                            items = [
                                (str(k), v)
                                for k, v in payload.items()
                                if isinstance(v, Mapping)
                            ]
                    for entry_id, entry_val in items:
                        if not isinstance(entry_val, Mapping):
                            continue
                        finding = _check_registry_entry_staleness(
                            entry_id,
                            entry_val,
                            rel_path=rel_path,
                            now=now,
                            max_stale_age_s=max_age,
                        )
                        if finding is not None:
                            stale_count += 1
                            findings.append(finding)
                elif isinstance(payload, list):
                    for i, entry_val in enumerate(payload):
                        if not isinstance(entry_val, Mapping):
                            continue
                        entry_id = str(entry_val.get("id") or entry_val.get("name") or i)
                        finding = _check_registry_entry_staleness(
                            entry_id,
                            entry_val,
                            rel_path=rel_path,
                            now=now,
                            max_stale_age_s=max_age,
                        )
                        if finding is not None:
                            stale_count += 1
                            findings.append(finding)
    except OSError:
        pass

    if not fast_local_only:
        try:
            proc = subprocess.run(
                ["git", "-C", str(root), "worktree", "list", "--porcelain"],
                capture_output=True,
                text=True,
                timeout=_GIT_TIMEOUT_SECONDS,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode != 0:
                git_skipped = True
            else:
                current_wt: str | None = None
                current_prunable = False
                lines = proc.stdout.splitlines() + [""]
                for line in lines:
                    if not line.strip():
                        if current_wt is not None:
                            wt_path = Path(current_wt)
                            if current_prunable or not wt_path.exists():
                                orphaned_count += 1
                                reason = "prunable" if current_prunable else "missing on disk"
                                findings.append(
                                    {
                                        "kind": "orphaned_worktree",
                                        "path": current_wt,
                                        "detail": f"Orphaned git worktree ({reason}): {current_wt}.",
                                    }
                                )
                        current_wt = None
                        current_prunable = False
                    elif line.startswith("worktree "):
                        current_wt = line[len("worktree ") :].strip()
                    elif line.startswith("prunable"):
                        current_prunable = True
        except (OSError, subprocess.TimeoutExpired, ValueError):
            git_skipped = True

    alarms: list[dict[str, str]] = []
    if findings:
        alarms.append(
            {
                "code": "REGISTRY_WORKTREE_HYGIENE",
                "severity": _ADVISORY_SEVERITY,
                "detail": (
                    f"Hygiene advisory: {stale_count} stale registry entry(ies), "
                    f"{corrupt_count} corrupt registry file(s), "
                    f"{orphaned_count} orphaned worktree(s)."
                ),
            }
        )

    result = {
        "status": _ADVISORY_SEVERITY if findings else "ok",
        "severity": _ADVISORY_SEVERITY,
        "stale_registry_count": stale_count,
        "corrupt_registry_count": corrupt_count,
        "orphaned_worktree_count": orphaned_count,
        "git_skipped": git_skipped,
        "findings": findings,
        "alarms": alarms,
    }
    _emit_hygiene_telemetry(
        ops_dir=ops_dir,
        check_name="check_registry_worktree_hygiene",
        effective=True,
        behavioral_delta=(
            f"status={result['status']};findings={len(findings)};git_skipped={git_skipped}"
        ),
        detail={
            "status": result["status"],
            "finding_count": len(findings),
            "git_skipped": git_skipped,
            "fast_local_only": fast_local_only,
        },
    )
    return result


def check_media_privacy_rail(
    repo_root: Path | str | None = None,
    *,
    outbound_payloads: Sequence[str] | Mapping[str, Any] | None = None,
    fast_local_only: bool = False,
) -> dict[str, Any]:
    """Check repository git state and outbound payloads against local media privacy rails."""
    from fractalpus.vitals.media_privacy_rail_auditor import audit_media_privacy_rail

    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    report = audit_media_privacy_rail(
        root,
        outbound_payloads=outbound_payloads,
        fast_local_only=fast_local_only,
    )
    ok = bool(report["ok"])
    violations = list(report["violations"])
    alarms = (
        [
            {
                "code": str(item.get("code") or "MEDIA_PRIVACY_RAIL"),
                "severity": str(item.get("severity") or "alarm"),
                "detail": str(item.get("detail") or ""),
            }
            for item in violations
        ]
        if not ok
        else []
    )
    status = "ok" if ok else "alarm"
    _emit_hygiene_telemetry(
        ops_dir=root / ".ops",
        check_name="check_media_privacy_rail",
        effective=True,
        behavioral_delta=(
            f"status={status};violations={len(violations)};"
            f"ignored_local={int(report['ignored_local_count'])}"
        ),
        detail={
            "status": status,
            "violation_count": len(violations),
            "ignored_local_count": int(report["ignored_local_count"]),
            "fast_local_only": fast_local_only,
        },
    )
    return {
        "status": status,
        "ok": ok,
        "alarms": alarms,
        "violations": violations,
        "ignored_local_count": int(report["ignored_local_count"]),
        "report": report,
    }


def check_zero_silent_zero_gate(
    repo_root: Path | str | None = None,
    *,
    files: Sequence[str] | None = None,
    strict: bool = False,
) -> dict[str, Any]:
    """Run the Zero-Silent-Zero AST gate against repository modules."""
    from fractalpus.vitals.zero_silent_zero_gate import run_gate

    root = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    report = run_gate(repo_root=root, files=files, strict=strict)
    ok = bool(report["ok"])
    violations = list(report["violations"])
    parse_errors = list(report["parse_errors"])
    alarms = [
        {
            "code": str(item.get("violation_code") or "ZERO_SILENT_ZERO"),
            "severity": _ADVISORY_SEVERITY,
            "detail": f"{item.get('file')}:{item.get('line')}: {item.get('reason')}",
        }
        for item in violations
    ]
    alarms.extend(
        {
            "code": "ZERO_SILENT_ZERO_PARSE_ERROR",
            "severity": _ADVISORY_SEVERITY,
            "detail": f"{item.get('file')}: {item.get('error')}",
        }
        for item in parse_errors
    )
    status = "ok" if ok else _ADVISORY_SEVERITY
    _emit_hygiene_telemetry(
        ops_dir=root / ".ops",
        check_name="check_zero_silent_zero_gate",
        effective=True,
        behavioral_delta=(
            f"status={status};scanned={int(report['scanned_files'])};"
            f"violations={len(violations)};parse_errors={len(parse_errors)}"
        ),
        detail={
            "status": status,
            "scanned_files": int(report["scanned_files"]),
            "violation_count": len(violations),
            "parse_error_count": len(parse_errors),
            "strict": bool(strict),
        },
    )
    return {
        "status": status,
        "ok": ok,
        "alarms": alarms,
        "violations": violations,
        "parse_errors": parse_errors,
        "scanned_files": int(report["scanned_files"]),
        "report": report,
    }
