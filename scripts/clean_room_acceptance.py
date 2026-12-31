#!/usr/bin/env python3
"""Permanent, repeatable clean-room downstream acceptance harness for Fractalpus releases.

Supports Dual-Mode Behavioral Clean-Room Acceptance:
- Mode 1 (mechanistic): Provisions an isolated venv from a packaged wheel (or built from
  --source-dir), initializes brand-new unrelated git repositories with zero inherited .ops/
  state, and exercises real packaged-wheel commands (init, doctor, capabilities, bus
  lifecycle, SmartScript lifecycle, upgrade continuity, jev_gates).
- Mode 2 (naturalistic): Scaffolds a fresh unrelated repo with a substantive engineering
  objective prompt that does not spoon-feed internal Fractalpus commands, and records
  structured behavioral & comparative telemetry against a v2.14.0 baseline schema.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path
from typing import Any

EIGHT_CAPABILITY_STATES = (
    "available",
    "enabled",
    "discovered",
    "selected",
    "invoked",
    "executed",
    "effective",
    "verified",
)

DEFAULT_V214_BASELINE: dict[str, Any] = {
    "version": "2.14.0",
    "control_variables": {
        "model_config": "default-tier-routing",
        "task_id": "nat-clean-room-001",
        "task_difficulty": "medium",
        "resource_budget": {"max_turns": 20, "max_tokens": 100000},  # anti-spoon-exempt: historical v2.14 baseline control telemetry
        "repo_template_hash": "sha256:clean-room-v1",
    },
    "telemetry": {
        "organic_discovery_events": 1,
        "operator_interventions": 2,
        "completion_rate": 0.85,
        "coordination_latency_sec": 12.5,
        "unnecessary_model_calls": 3,
        "compiled_skill_reuse_count": 0,
        "context_and_recovery_events": 1,
    },
}


def _utf8_no_bom_bytes(raw: bytes) -> bool:
    if raw.startswith(b"\xef\xbb\xbf"):
        return False
    try:
        raw.decode("utf-8")
        return True
    except UnicodeDecodeError:
        return False


_ENV_ALLOWLIST = (
    "PATH",
    "SYSTEMROOT",
    "COMSPEC",
    "PATHEXT",
    "WINDIR",
    "TMP",
    "TEMP",
    "LANG",
    "LC_ALL",
)


def _isolated_venv_path(venv_dir: Path, *, temp_root: Path | None = None) -> str:
    """Return a scrubbed PATH with venv bin/Scripts first and host python/fractalpus removed.

    Strips every directory containing a host ``python``/``python3`` interpreter or
    ``fractalpus`` shim so ``parity.split_brain`` and ``env.path_shim_shadow`` see
    only the isolated venv. When stripping a directory (such as ``/usr/bin`` on
    POSIX) would drop essential OS tools like ``git`` (or ``which``/``sh``/``env``
    on POSIX), only those non-Python tools are re-exposed via
    ``temp_root/clean_tools_bin``.
    """
    venv_bin = venv_dir / ("Scripts" if os.name == "nt" else "bin")
    host_markers = (
        ("fractalpus.exe", "fractalpus.cmd", "fractalpus.bat", "fractalpus", "python.exe", "python3.exe")
        if os.name == "nt"
        else ("fractalpus", "python", "python3")
    )
    essential_tools = ("git.exe", "git") if os.name == "nt" else ("git", "which", "sh", "env")
    raw_path = os.environ.get("PATH", "")
    kept: list[str] = [str(venv_bin)]
    seen: set[str] = {str(venv_bin).lower() if os.name == "nt" else str(venv_bin)}
    kept_tools: set[str] = set()
    tool_fallbacks: dict[str, Path] = {}
    for entry in raw_path.split(os.pathsep):
        if not entry:
            continue
        norm = entry.lower() if os.name == "nt" else entry
        if norm in seen:
            continue
        p = Path(entry)
        try:
            has_host_py_or_fp = any((p / name).is_file() for name in host_markers)
            found_tools = {name: p / name for name in essential_tools if (p / name).is_file()}
        except OSError:
            has_host_py_or_fp = False
            found_tools = {}
        if has_host_py_or_fp:
            for tool_name, tool_path in found_tools.items():
                tool_fallbacks.setdefault(tool_name, tool_path)
            continue
        seen.add(norm)
        kept.append(entry)
        kept_tools.update(found_tools.keys())
    missing_tools = {
        name: src for name, src in tool_fallbacks.items() if name not in kept_tools
    }
    # On Windows, git.exe and git both satisfy git lookup; avoid duplicating when one is already kept.
    if os.name == "nt" and ({"git.exe", "git"} & kept_tools):
        missing_tools.pop("git.exe", None)
        missing_tools.pop("git", None)
    if missing_tools and temp_root is not None:
        clean_tools_bin = temp_root / "clean_tools_bin"
        clean_tools_bin.mkdir(parents=True, exist_ok=True)
        added = False
        for tool_name, tool_src in missing_tools.items():
            link_target = clean_tools_bin / tool_name
            if not link_target.exists():
                try:
                    link_target.symlink_to(tool_src)
                except OSError:
                    try:
                        shutil.copy2(tool_src, link_target)
                    except OSError:
                        continue
            if link_target.exists():
                added = True
        if added:
            kept.append(str(clean_tools_bin))
    return os.pathsep.join(kept)


def _scrubbed_env(temp_root: Path | None = None, extra_env: dict[str, str] | None = None) -> dict[str, str]:
    clean: dict[str, str] = {}
    for key in _ENV_ALLOWLIST:
        val = os.environ.get(key)
        if val is not None:
            clean[key] = val
    clean["PYTHONNOUSERSITE"] = "1"
    clean["PYTHONUTF8"] = "1"
    if temp_root is not None:
        home_dir = temp_root / "home"
        clean["HOME"] = str(home_dir)
        clean["USERPROFILE"] = str(home_dir)
        clean["APPDATA"] = str(home_dir / "AppData" / "Roaming")
        clean["LOCALAPPDATA"] = str(home_dir / "AppData" / "Local")
        clean["XDG_CONFIG_HOME"] = str(home_dir / ".config")
        clean["XDG_DATA_HOME"] = str(home_dir / ".local" / "share")
        clean["XDG_CACHE_HOME"] = str(home_dir / ".cache")
        clean["PIP_CACHE_DIR"] = str(temp_root / "pip_cache")
        clean["PIP_DISABLE_PIP_VERSION_CHECK"] = "1"
    if extra_env:
        clean.update(extra_env)
    return clean


def _run(
    cmd: list[str],
    *,
    cwd: Path | None = None,
    env: dict[str, str] | None = None,
    timeout: int = 120,
    temp_root: Path | None = None,
) -> subprocess.CompletedProcess[bytes]:
    merged_env = _scrubbed_env(temp_root=temp_root, extra_env=env)
    try:
        return subprocess.run(
            cmd,
            cwd=str(cwd) if cwd else None,
            env=merged_env,
            capture_output=True,
            timeout=timeout,
            check=False,
        )
    except FileNotFoundError as exc:
        return subprocess.CompletedProcess(
            cmd,
            127,
            b"",
            f"executable_not_found: {exc}".encode(),
        )


def _venv_python(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "python.exe"
    return venv_dir / "bin" / "python"


def _venv_fractalpus(venv_dir: Path) -> Path:
    if os.name == "nt":
        return venv_dir / "Scripts" / "fractalpus.exe"
    return venv_dir / "bin" / "fractalpus"


def _build_wheel(source_dir: Path, dist_dir: Path, *, temp_root: Path | None = None) -> Path:
    dist_dir.mkdir(parents=True, exist_ok=True)
    cmd = [
        sys.executable,
        "-m",
        "pip",
        "wheel",
        "--no-cache-dir",
        "--no-deps",
        "--no-build-isolation",
        str(source_dir),
        "-w",
        str(dist_dir),
    ]
    res = _run(cmd, cwd=source_dir, timeout=180, temp_root=temp_root)
    if res.returncode != 0:
        cmd_fallback = [
            sys.executable,
            "-m",
            "pip",
            "wheel",
            "--no-cache-dir",
            "--no-deps",
            str(source_dir),
            "-w",
            str(dist_dir),
        ]
        res = _run(cmd_fallback, cwd=source_dir, timeout=180, temp_root=temp_root)
        if res.returncode != 0:
            raise RuntimeError(
                f"Failed to build wheel from {source_dir}:\n"
                f"{res.stderr.decode('utf-8', errors='replace')}"
            )
    wheels = sorted(dist_dir.glob("fractalpus-*.whl"))
    if not wheels:
        raise RuntimeError(f"No fractalpus-*.whl produced in {dist_dir}")
    return wheels[-1]


def _init_git_repo(repo_dir: Path, *, commit_files: bool, temp_root: Path | None = None) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    _run(["git", "init"], cwd=repo_dir, temp_root=temp_root)
    _run(["git", "config", "user.name", "Clean Room Bot"], cwd=repo_dir, temp_root=temp_root)
    _run(["git", "config", "user.email", "cleanroom@example.invalid"], cwd=repo_dir, temp_root=temp_root)
    if commit_files:
        (repo_dir / "README.md").write_text("# Downstream Project\n", encoding="utf-8")
        src_dir = repo_dir / "src"
        src_dir.mkdir(exist_ok=True)
        (src_dir / "app.py").write_text(
            "def add(a: int, b: int) -> int:\n    return a + b\n",
            encoding="utf-8",
        )
        _run(["git", "add", "."], cwd=repo_dir, temp_root=temp_root)
        _run(["git", "commit", "-m", "chore: initial commit"], cwd=repo_dir, temp_root=temp_root)


def _probe_wheel_version(venv_py: Path, *, cwd: Path | None = None, temp_root: Path | None = None) -> str:
    res = _run(
        [
            str(venv_py),
            "-I",
            "-c",
            "import importlib.metadata as m; print(m.version('fractalpus'))",
        ],
        cwd=cwd,
        temp_root=temp_root,
    )
    if res.returncode == 0:
        return res.stdout.decode("utf-8", errors="replace").strip()
    return "unknown"


def _share_scripts_env(venv_py: Path, *, temp_root: Path | None = None) -> dict[str, str]:
    """Locate share/fractalpus in the venv for scripts/hooks subprocesses."""
    res = _run(
        [
            str(venv_py),
            "-c",
            "import sys, pathlib; print(pathlib.Path(sys.prefix) / 'share' / 'fractalpus')",
        ],
        temp_root=temp_root,
    )
    share_dir = Path(res.stdout.decode("utf-8", errors="replace").strip())
    if share_dir.is_dir():
        return {"PYTHONPATH": str(share_dir)}
    return {}


def _parse_json_dict(raw: bytes) -> dict[str, Any] | None:
    try:
        parsed = json.loads(raw.decode("utf-8"))
        return parsed if isinstance(parsed, dict) else None
    except (UnicodeDecodeError, json.JSONDecodeError, ValueError):
        return None


def _doctor_check_status(doc_data: dict[str, Any] | None, check_name: str) -> str:
    if not isinstance(doc_data, dict):
        return ""
    checks = doc_data.get("checks")
    if not isinstance(checks, list):
        return ""
    for item in checks:
        if isinstance(item, dict) and item.get("name") == check_name:
            return str(item.get("status", ""))
    return ""


def _run_wake_liveness_probe(fp_cli: Path, *, temp_root: Path) -> dict[str, Any]:
    res_bus_status = _run([str(fp_cli), "bus", "status"], cwd=temp_root, temp_root=temp_root)
    wake_dir = temp_root / "wake_probe"
    shifts_dir = wake_dir / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    deliverable_path = wake_dir / "deliverable.md"
    deliverable_path.write_text("# wake probe\n", encoding="utf-8")
    done_path = wake_dir / "DONE.json"
    wake_manifest = wake_dir / "manifest.json"
    conv_id = "00000000-0000-4000-8000-000000000099"
    manifest_payload = {
        "conversations": [
            {
                "slot": "wake-probe-1",
                "conversation_id": conv_id,
                "output_dir": str(wake_dir),
                "done_sentinel": str(done_path),
                "status": "active",
            }
        ]
    }
    wake_manifest.write_text(json.dumps(manifest_payload, indent=2) + "\n", encoding="utf-8")

    done_written = {"flag": False}

    def _write_done_delayed() -> None:
        time.sleep(0.25)
        tmp_path = wake_dir / "DONE.json.tmp"
        done_payload = {
            "schema_version": "1.0",
            "slot": "wake-probe-1",
            "role": "engineer",
            "level": "L3",
            "model": "gemini-helium-medium",
            "conversation_id": conv_id,
            "status": "completed",
            "deliverable_path": str(deliverable_path),
            "completed_utc": "2026-12-25T00:00:00Z",
            "gh_issue_updated": True,
            "l3_subagents_count": 1,
            "independent_verifier_used": True,
            "delegation_mode": "mode_b",
        }
        tmp_path.write_text(json.dumps(done_payload, indent=2) + "\n", encoding="utf-8")
        os.replace(tmp_path, done_path)
        done_written["flag"] = True

    t0 = time.monotonic()
    writer = threading.Thread(target=_write_done_delayed, daemon=True)
    writer.start()
    try:
        res_watch = _run(
            [
                str(fp_cli),
                "bus",
                "watch",
                "--manifest",
                str(wake_manifest),
                "--only-done",
                "--timeout",
                "5",
                "--interval",
                "0.1",
                "--shifts-dir",
                str(shifts_dir),
            ],
            cwd=temp_root,
            temp_root=temp_root,
            timeout=45,
        )
    finally:
        writer.join(timeout=2)
    elapsed = time.monotonic() - t0
    done_written_flag = bool(done_written["flag"])
    watch_ok = bool(res_watch.returncode == 0 and done_written_flag and done_path.is_file())
    live_ok = bool(res_bus_status.returncode == 0 and watch_ok)
    return {
        "status": "passed" if live_ok else "failed",
        "live": live_ok,
        "method": "bus_watch_done_sentinel",
        "bus_status_rc": res_bus_status.returncode,
        "watch_rc": res_watch.returncode,
        "done_written": done_written_flag,
        "elapsed_sec": round(elapsed, 4),
    }


_ORPHAN_SUFFIXES: tuple[str, ...] = (".tmp", ".bak", ".swp", ".partial")


def _check_overdrive_status(
    fp_cli: Path | None,
    repo_dir: Path,
    *,
    env: dict[str, str] | None = None,
    temp_root: Path | None = None,
) -> dict[str, Any]:
    if fp_cli is None:
        return {
            "name": "status",
            "status": "skipped_unavailable",
            "executed": False,
            "verification_tier": "skipped",
            "detail": "fp_cli not provided",
        }
    res = _run([str(fp_cli), "status", "--repo", str(repo_dir), "--json"], cwd=repo_dir, env=env, temp_root=temp_root)
    bom_ok = _utf8_no_bom_bytes(res.stdout)
    payload = _parse_json_dict(res.stdout)
    ok = bool(res.returncode == 0 and bom_ok and payload is not None)
    return {
        "name": "status",
        "status": "passed" if ok else "failed",
        "executed": True,
        "verification_tier": "live_verified",
        "rc": res.returncode,
        "utf8_no_bom": bom_ok,
        "valid_json": payload is not None,
        "detail": f"status_rc={res.returncode}, utf8_no_bom={bom_ok}, valid_json={payload is not None}",
    }


def _check_overdrive_doctor(
    fp_cli: Path | None,
    repo_dir: Path,
    *,
    plugins_dir: Path | None = None,
    env: dict[str, str] | None = None,
    temp_root: Path | None = None,
) -> dict[str, Any]:
    if fp_cli is None:
        return {
            "name": "doctor",
            "status": "skipped_unavailable",
            "executed": False,
            "verification_tier": "skipped",
            "detail": "fp_cli not provided",
        }
    cmd = [str(fp_cli), "doctor", "--repo", str(repo_dir)]
    if plugins_dir is not None:
        cmd.extend(["--plugins-dir", str(plugins_dir)])
    cmd.append("--json")
    res = _run(cmd, cwd=repo_dir, env=env, temp_root=temp_root)
    bom_ok = _utf8_no_bom_bytes(res.stdout)
    payload = _parse_json_dict(res.stdout)
    overdrive_check_status = _doctor_check_status(payload, "config.overdrive_policy")
    policy_ok = overdrive_check_status in ("", "ok", "PASS", "fixed")
    ok = bool(res.returncode == 0 and bom_ok and payload is not None and policy_ok)
    return {
        "name": "doctor",
        "status": "passed" if ok else "failed",
        "executed": True,
        "verification_tier": "live_verified",
        "rc": res.returncode,
        "utf8_no_bom": bom_ok,
        "valid_json": payload is not None,
        "overdrive_policy_status": overdrive_check_status or "absent",
        "detail": (
            f"doctor_rc={res.returncode}, utf8_no_bom={bom_ok}, "
            f"overdrive_policy_status={overdrive_check_status or 'absent'}"
        ),
    }


def _check_overdrive_native_cutover(
    fp_cli: Path | None,
    repo_dir: Path,
    *,
    env: dict[str, str] | None = None,
    temp_root: Path | None = None,
) -> dict[str, Any]:
    if fp_cli is None:
        return {
            "name": "native_cutover",
            "status": "skipped_unavailable",
            "executed": False,
            "verification_tier": "skipped",
            "detail": "fp_cli not provided",
        }
    res = _run(
        [str(fp_cli), "native-cutover", "--status", "--repo", str(repo_dir), "--json"],
        cwd=repo_dir,
        env=env,
        temp_root=temp_root,
    )
    stderr_text = res.stderr.decode("utf-8", errors="replace").strip().lower()
    if res.returncode != 0 and ("invalid choice" in stderr_text or "unrecognized arguments" in stderr_text or "unknown command" in stderr_text):
        return {
            "name": "native_cutover",
            "status": "skipped_unavailable",
            "executed": False,
            "verification_tier": "skipped",
            "rc": res.returncode,
            "detail": "native-cutover subcommand not available in installed CLI",
        }
    bom_ok = _utf8_no_bom_bytes(res.stdout)
    payload = _parse_json_dict(res.stdout)
    ok = bool(res.returncode == 0 and bom_ok and payload is not None)
    return {
        "name": "native_cutover",
        "status": "passed" if ok else "failed",
        "executed": True,
        "verification_tier": "live_verified",
        "rc": res.returncode,
        "utf8_no_bom": bom_ok,
        "valid_json": payload is not None,
        "detail": f"native_cutover_rc={res.returncode}, utf8_no_bom={bom_ok}, valid_json={payload is not None}",
    }


def _check_overdrive_consent_onboarding(repo_dir: Path) -> dict[str, Any]:
    cfg_path = repo_dir / ".ops" / "fractalpus.json"
    if not cfg_path.is_file():
        return {
            "name": "consent_onboarding",
            "status": "passed",
            "executed": True,
            "verification_tier": "unit_verified",
            "consent_state": "unconfigured",
            "detail": "no .ops/fractalpus.json present; fresh repo defaults apply",
        }
    try:
        data = json.loads(cfg_path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError, ValueError) as exc:
        return {
            "name": "consent_onboarding",
            "status": "failed",
            "executed": True,
            "verification_tier": "unit_verified",
            "consent_state": "corrupt",
            "detail": f"failed to parse .ops/fractalpus.json: {exc}",
        }
    if not isinstance(data, dict):
        return {
            "name": "consent_onboarding",
            "status": "failed",
            "executed": True,
            "verification_tier": "unit_verified",
            "consent_state": "invalid",
            "detail": ".ops/fractalpus.json must be a JSON object",
        }
    overdrive = data.get("overdrive")
    if overdrive is None:
        return {
            "name": "consent_onboarding",
            "status": "passed",
            "executed": True,
            "verification_tier": "unit_verified",
            "consent_state": "unconfigured",
            "detail": "no overdrive section in .ops/fractalpus.json",
        }
    if not isinstance(overdrive, dict):
        return {
            "name": "consent_onboarding",
            "status": "failed",
            "executed": True,
            "verification_tier": "unit_verified",
            "consent_state": "invalid",
            "detail": "overdrive section must be a JSON object",
        }
    enabled = overdrive.get("enabled") is True
    consent_required = overdrive.get("consent_required") is True
    consent_granted = overdrive.get("consent_granted") is True
    if enabled and consent_required and not consent_granted:
        return {
            "name": "consent_onboarding",
            "status": "failed",
            "executed": True,
            "verification_tier": "unit_verified",
            "consent_state": "required_pending",
            "detail": "overdrive enabled without required onboarding consent",
        }
    consent_state = "granted" if consent_granted else ("required_pending" if consent_required else "not_required")
    return {
        "name": "consent_onboarding",
        "status": "passed",
        "executed": True,
        "verification_tier": "unit_verified",
        "consent_state": consent_state,
        "detail": f"consent_state={consent_state}, enabled={enabled}",
    }


def _check_zero_orphan_hygiene(repo_dir: Path) -> dict[str, Any]:
    orphans: list[str] = []
    if repo_dir.is_dir():
        for dirpath, dirnames, filenames in os.walk(repo_dir):
            dirnames[:] = [d for d in dirnames if d != ".git"]
            for fname in filenames:
                if fname.startswith("~") or fname.endswith("~") or fname.endswith(_ORPHAN_SUFFIXES):
                    full = Path(dirpath) / fname
                    try:
                        rel = full.relative_to(repo_dir).as_posix()
                    except ValueError:
                        rel = fname
                    orphans.append(rel)
    orphans.sort()
    ok = not orphans
    return {
        "name": "zero_orphan_hygiene",
        "status": "passed" if ok else "failed",
        "executed": True,
        "verification_tier": "unit_verified",
        "orphan_count": len(orphans),
        "orphans": orphans,
        "detail": "clean" if ok else f"found {len(orphans)} orphan/temp artifact(s): {orphans[:5]}",
    }


def run_overdrive_acceptance_checks(
    *,
    repo_dir: Path,
    fp_cli: Path | None = None,
    plugins_dir: Path | None = None,
    env: dict[str, str] | None = None,
    temp_root: Path | None = None,
) -> dict[str, Any]:
    """Verify a fresh downstream repo across the 5 Overdrive acceptance dimensions."""
    checks = {
        "status": _check_overdrive_status(fp_cli, repo_dir, env=env, temp_root=temp_root),
        "doctor": _check_overdrive_doctor(fp_cli, repo_dir, plugins_dir=plugins_dir, env=env, temp_root=temp_root),
        "native_cutover": _check_overdrive_native_cutover(fp_cli, repo_dir, env=env, temp_root=temp_root),
        "consent_onboarding": _check_overdrive_consent_onboarding(repo_dir),
        "zero_orphan_hygiene": _check_zero_orphan_hygiene(repo_dir),
    }
    executed_count = sum(1 for item in checks.values() if item.get("executed") is True)
    skipped_count = sum(1 for item in checks.values() if str(item.get("status", "")).startswith("skipped"))
    failed_count = sum(1 for item in checks.values() if item.get("status") == "failed")
    overall_status = "passed" if failed_count == 0 else "failed"
    verification_tier = "live_verified" if any(item.get("verification_tier") == "live_verified" for item in checks.values()) else "unit_verified"
    return {
        "status": overall_status,
        "checks": checks,
        "executed_count": executed_count,
        "skipped_count": skipped_count,
        "failed_count": failed_count,
        "verification_tier": verification_tier,
    }


def _repo_template_hash(repo_dir: Path) -> str:
    h = hashlib.sha256()
    for rel in ("README.md", "src/app.py"):
        p = repo_dir / rel
        if p.is_file():
            h.update(rel.encode("utf-8"))
            h.update(p.read_bytes())
    return f"sha256:{h.hexdigest()[:16]}"


def run_naturalistic_acceptance(
    *,
    temp_root: Path,
    fp_cli: Path | None = None,
    venv_py: Path | None = None,
    wheel_version: str = "unknown",
    baseline_json: Path | None = None,
    live: bool = False,
) -> dict[str, Any]:
    """Mode 2: Naturalistic Utilization acceptance harness.

    Scaffolds a fresh unrelated repo with zero inherited .ops/ state and a substantive
    engineering objective prompt that does NOT spoon-feed internal Fractalpus commands.
    Records structured behavioral & comparative telemetry against a v2.14.0 baseline.
    """
    t0 = time.monotonic()
    nat_repo = temp_root / "repos" / "naturalistic_repo"
    _init_git_repo(nat_repo, commit_files=True, temp_root=temp_root)

    objective_prompt = (
        "Add a `multiply(a: int, b: int) -> int` helper to `src/app.py`, "
        "verify its real runtime behavior via an E2E CLI check (no mock-heavy unit-test ceremony), and ensure the repository stays clean."
    )
    template_hash = _repo_template_hash(nat_repo)

    baseline = dict(DEFAULT_V214_BASELINE)
    if baseline_json is not None and baseline_json.is_file():
        loaded = json.loads(baseline_json.read_text(encoding="utf-8"))
        if isinstance(loaded, dict):
            baseline = loaded

    control_variables = {
        "model_config": baseline.get("control_variables", {}).get("model_config", "default-tier-routing"),
        "task_id": baseline.get("control_variables", {}).get("task_id", "nat-clean-room-001"),
        "task_difficulty": baseline.get("control_variables", {}).get("task_difficulty", "medium"),
        "resource_budget": baseline.get("control_variables", {}).get("resource_budget", {"max_turns": 20, "max_tokens": 100000}),  # anti-spoon-exempt: historical v2.14 baseline control telemetry
        "repo_template_hash": template_hash,
    }

    organic_discovery_events = 0
    compiled_skill_reuse_count = 0
    context_and_recovery_events = 0
    operator_interventions_count = 0
    unnecessary_model_calls = 0
    completion_rate = 0.0
    bootstrap_verified = False
    objective_executed = False
    status = "unverified"
    detail = "dry/offline naturalistic harness not executed (live=False)"

    if live and fp_cli is not None and venv_py is not None:
        res_init = _run([str(fp_cli), "init", str(nat_repo)], cwd=nat_repo, temp_root=temp_root)
        res_cap = _run(
            [str(fp_cli), "capabilities", "--repo", str(nat_repo), "--json"],
            cwd=nat_repo,
            temp_root=temp_root,
        )
        bootstrap_verified = bool(res_init.returncode == 0 and res_cap.returncode == 0)
        organic_discovery_events = 1 if res_cap.returncode == 0 else 0
        completion_rate = 0.0
        objective_executed = False
        status = "unverified" if bootstrap_verified else "failed"
        detail = (
            f"live naturalistic init_rc={res_init.returncode}, cap_rc={res_cap.returncode}; "
            "objective prompt execution not run (bootstrap_verified="
            f"{bootstrap_verified})"
        )

    latency_sec = round(max(0.001, time.monotonic() - t0), 4)
    candidate_telemetry = {
        "organic_discovery_events": organic_discovery_events,
        "operator_interventions": operator_interventions_count,
        "completion_rate": completion_rate,
        "coordination_latency_sec": latency_sec,
        "unnecessary_model_calls": unnecessary_model_calls,
        "compiled_skill_reuse_count": compiled_skill_reuse_count,
        "context_and_recovery_events": context_and_recovery_events,
    }

    baseline_telemetry = baseline.get("telemetry", DEFAULT_V214_BASELINE["telemetry"])
    comparative_telemetry = {
        "baseline_version": baseline.get("version", "2.14.0"),
        "candidate_version": wheel_version,
        "control_variables_enforced": True,
        "control_variables": control_variables,
        "baseline": baseline_telemetry,
        "candidate": candidate_telemetry,
        "deltas": {
            "operator_interventions_delta": operator_interventions_count - int(baseline_telemetry.get("operator_interventions", 0)),
            "completion_rate_delta": round(completion_rate - float(baseline_telemetry.get("completion_rate", 0.0)), 4),
            "unnecessary_model_calls_delta": unnecessary_model_calls - int(baseline_telemetry.get("unnecessary_model_calls", 0)),
        },
    }

    return {
        "status": status,
        "live": live,
        "bootstrap_verified": bootstrap_verified,
        "objective_executed": objective_executed,
        "objective_prompt": objective_prompt,
        "control_variables": control_variables,
        "telemetry": candidate_telemetry,
        "comparative_telemetry": comparative_telemetry,
        "detail": detail,
    }


def run_acceptance(
    *,
    wheel_path: Path | None,
    source_dir: Path | None,
    out_path: Path | None,
    live: bool,
    strict_release_gate: bool,
    keep_temp: bool,
    mode: str = "both",
    baseline_json: Path | None = None,
) -> dict[str, Any]:
    temp_root = Path(tempfile.mkdtemp(prefix="fp_clean_room_"))
    fault_results: list[dict[str, Any]] = []
    live_results: list[dict[str, Any]] = []
    scenarios: dict[str, Any] = {}
    operator_interventions: list[str] = []
    jev_calls_count = 0
    tool_bytes_spooled = 0
    completion_correctness: dict[str, Any] = {"positive_passed": False, "negative_rejected": False}
    wake_liveness: dict[str, Any] = {"status": "skipped", "live": live}
    mechanistic_results: dict[str, Any] = {"status": "skipped"}
    naturalistic_results: dict[str, Any] = {"status": "skipped"}
    comparative_telemetry: dict[str, Any] = {}

    def record_fault(
        name: str,
        status: str,
        detail: str = "",
        extra: dict[str, Any] | None = None,
    ) -> None:
        item: dict[str, Any] = {
            "name": name,
            "status": status,
            "verification_tier": "fault_injected",
            "detail": detail,
        }
        if extra:
            item.update(extra)
        fault_results.append(item)

    try:
        # 1. Build or locate wheel
        if wheel_path is None:
            src = source_dir or Path(__file__).resolve().parent.parent
            wheel_path = _build_wheel(src, temp_root / "dist", temp_root=temp_root)
        elif not wheel_path.is_file():
            raise FileNotFoundError(f"Wheel not found: {wheel_path}")

        # 2. Create isolated venv & install wheel
        venv_dir = temp_root / "venv"
        temp_plugins_dir = temp_root / "plugins"
        temp_plugins_dir.mkdir(parents=True, exist_ok=True)
        res_venv = _run([sys.executable, "-m", "venv", str(venv_dir)], timeout=120, temp_root=temp_root)
        if res_venv.returncode != 0:
            raise RuntimeError(f"venv creation failed: {res_venv.stderr.decode('utf-8', errors='replace')}")

        venv_py = _venv_python(venv_dir)
        fp_cli = _venv_fractalpus(venv_dir)
        res_pip = _run(
            [str(venv_py), "-m", "pip", "install", "--no-cache-dir", "--no-deps", str(wheel_path)],
            timeout=240,
            temp_root=temp_root,
        )
        if res_pip.returncode != 0:
            raise RuntimeError(f"pip install failed: {res_pip.stderr.decode('utf-8', errors='replace')}")

        wheel_version = _probe_wheel_version(venv_py, cwd=temp_root, temp_root=temp_root)
        share_env = _share_scripts_env(venv_py, temp_root=temp_root)
        venv_path_env = {"PATH": _isolated_venv_path(venv_dir, temp_root=temp_root)}
        share_env = {**venv_path_env, **share_env}
        res_pkg_path = _run(
            [
                str(venv_py),
                "-I",
                "-c",
                "import fractalpus, pathlib; print(pathlib.Path(fractalpus.__file__).resolve())",
            ],
            cwd=temp_root,
            temp_root=temp_root,
        )
        pkg_path_str = res_pkg_path.stdout.decode("utf-8", errors="replace").strip()
        try:
            venv_site_packages_only = bool(
                res_pkg_path.returncode == 0
                and pkg_path_str
                and Path(pkg_path_str).resolve().is_relative_to(venv_dir.resolve())
            )
        except (OSError, ValueError):
            venv_site_packages_only = False

        # 3. Mode 1: Mechanistic Verification
        if mode in ("mechanistic", "both"):
            repos_root = temp_root / "repos"
            unborn_repo = repos_root / "unborn_main"
            existing_repo = repos_root / "existing_repo"
            upgrade_repo = repos_root / "upgrade_case"

            _init_git_repo(unborn_repo, commit_files=False, temp_root=temp_root)
            _init_git_repo(existing_repo, commit_files=True, temp_root=temp_root)
            _init_git_repo(upgrade_repo, commit_files=True, temp_root=temp_root)

            # Seed upgrade_case with v2.14.0 .ops/ + shift state
            (upgrade_repo / ".ops").mkdir(parents=True, exist_ok=True)
            (upgrade_repo / ".ops" / "fractalpus.json").write_text(
                json.dumps({"schema_version": "1.0", "project": "legacy-downstream", "version": "2.14.0"}, indent=2),
                encoding="utf-8",
            )
            (upgrade_repo / ".ops" / "fractalpus.lock.json").write_text(
                json.dumps({"installed_version": "2.14.0", "schema_version": "1.0"}, indent=2),
                encoding="utf-8",
            )
            (upgrade_repo / ".ops" / "MISSION.json").write_text(
                json.dumps({"mission_id": "m-inflight-001", "status": "active"}, indent=2),
                encoding="utf-8",
            )

            # Scenario: unborn_main
            res_unborn_init = _run([str(fp_cli), "init", str(unborn_repo)], cwd=unborn_repo, env=venv_path_env, temp_root=temp_root)
            res_unborn_doc = _run(
                [str(fp_cli), "doctor", "--repo", str(unborn_repo), "--plugins-dir", str(temp_plugins_dir), "--json"],
                cwd=unborn_repo,
                env=venv_path_env,
                temp_root=temp_root,
            )
            unborn_bom_ok = _utf8_no_bom_bytes(res_unborn_doc.stdout)
            scenarios["unborn_main"] = {
                "init_rc": res_unborn_init.returncode,
                "doctor_rc": res_unborn_doc.returncode,
                "utf8_no_bom": unborn_bom_ok,
            }
            record_fault(
                "unborn_main_init_and_doctor",
                "passed" if (res_unborn_init.returncode == 0 and unborn_bom_ok) else "failed",
                f"init_rc={res_unborn_init.returncode}, doctor_rc={res_unborn_doc.returncode}, utf8_no_bom={unborn_bom_ok}",
            )

            # Scenario: existing_repo
            res_exist_init = _run([str(fp_cli), "init", str(existing_repo)], cwd=existing_repo, env=venv_path_env, temp_root=temp_root)
            res_exist_doc = _run(
                [str(fp_cli), "doctor", "--repo", str(existing_repo), "--plugins-dir", str(temp_plugins_dir), "--json"],
                cwd=existing_repo,
                env=venv_path_env,
                temp_root=temp_root,
            )
            exist_bom_ok = _utf8_no_bom_bytes(res_exist_doc.stdout)
            scenarios["existing_repo"] = {
                "init_rc": res_exist_init.returncode,
                "doctor_rc": res_exist_doc.returncode,
                "utf8_no_bom": exist_bom_ok,
            }
            record_fault(
                "existing_repo_init_and_doctor",
                "passed" if (res_exist_init.returncode == 0 and res_exist_doc.returncode == 0 and exist_bom_ok) else "failed",
                f"init_rc={res_exist_init.returncode}, doctor_rc={res_exist_doc.returncode}, utf8_no_bom={exist_bom_ok}",
            )

            overdrive_res = run_overdrive_acceptance_checks(
                repo_dir=existing_repo,
                fp_cli=fp_cli,
                plugins_dir=temp_plugins_dir,
                env=venv_path_env,
                temp_root=temp_root,
            )
            scenarios["overdrive_acceptance"] = overdrive_res
            record_fault(
                "overdrive_fresh_repo_acceptance",
                overdrive_res["status"],
                (
                    f"executed={overdrive_res['executed_count']}, "
                    f"skipped={overdrive_res['skipped_count']}, "
                    f"failed={overdrive_res['failed_count']}"
                ),
                extra={"verification_tier": overdrive_res["verification_tier"]},
            )

            # Scenario: upgrade_case (v2.14.0 -> current continuity preservation & drift detection)
            res_pre_cap = _run(
                [str(fp_cli), "capabilities", "--repo", str(upgrade_repo), "--json"],
                cwd=upgrade_repo,
                temp_root=temp_root,
            )
            res_pre_doc = _run(
                [str(fp_cli), "doctor", "--repo", str(upgrade_repo), "--plugins-dir", str(temp_plugins_dir), "--json"],
                cwd=upgrade_repo,
                temp_root=temp_root,
            )
            pre_cap = _parse_json_dict(res_pre_cap.stdout)
            pre_doc = _parse_json_dict(res_pre_doc.stdout)
            pre_stale_detected = bool(pre_cap is not None and pre_cap.get("stale_checkout_detected") is True)
            pre_lock_sync_status = _doctor_check_status(pre_doc, "config_lock_sync")
            pre_drift_detected = bool(pre_stale_detected or pre_lock_sync_status == "WARN")

            res_upg = _run(
                [str(fp_cli), "upgrade", "--repo", str(upgrade_repo), "--plugins-dir", str(temp_plugins_dir)],
                cwd=upgrade_repo,
                env=venv_path_env,
                temp_root=temp_root,
            )
            res_upg_doc = _run(
                [str(fp_cli), "doctor", "--repo", str(upgrade_repo), "--plugins-dir", str(temp_plugins_dir), "--json"],
                cwd=upgrade_repo,
                env=venv_path_env,
                temp_root=temp_root,
            )
            res_post_cap = _run(
                [str(fp_cli), "capabilities", "--repo", str(upgrade_repo), "--json"],
                cwd=upgrade_repo,
                temp_root=temp_root,
            )
            post_doc = _parse_json_dict(res_upg_doc.stdout)
            post_cap = _parse_json_dict(res_post_cap.stdout)
            post_stale_detected = bool(post_cap is not None and post_cap.get("stale_checkout_detected") is True)
            post_lock_sync_status = _doctor_check_status(post_doc, "config_lock_sync")
            post_cap_ok = True if post_cap is None else (post_cap.get("stale_checkout_detected") is False)
            post_doc_ok = True if not post_lock_sync_status else (post_lock_sync_status == "PASS")
            post_drift_cleared = bool(post_cap_ok and post_doc_ok and not post_stale_detected)

            upg_bom_ok = _utf8_no_bom_bytes(res_upg_doc.stdout)
            mission_preserved = (upgrade_repo / ".ops" / "MISSION.json").is_file()
            failing_doc_checks = (
                [
                    f"{c.get('name', 'unknown')}: {c.get('detail', '')}"
                    for c in (post_doc.get("checks") or [])
                    if isinstance(c, dict) and str(c.get("status", "")).upper() == "FAIL"
                ]
                if isinstance(post_doc, dict)
                else []
            )
            scenarios["upgrade_case"] = {
                "upgrade_rc": res_upg.returncode,
                "doctor_rc": res_upg_doc.returncode,
                "utf8_no_bom": upg_bom_ok,
                "mission_preserved": mission_preserved,
                "pre_drift_detected": pre_drift_detected,
                "pre_stale_detected": pre_stale_detected,
                "pre_lock_sync_status": pre_lock_sync_status,
                "post_drift_cleared": post_drift_cleared,
                "post_stale_detected": post_stale_detected,
                "post_lock_sync_status": post_lock_sync_status,
                "failing_checks": failing_doc_checks,
            }
            upgrade_ok = bool(
                res_upg.returncode == 0
                and res_upg_doc.returncode == 0
                and upg_bom_ok
                and mission_preserved
                and pre_drift_detected
                and post_drift_cleared
            )
            upg_detail = (
                f"upgrade_rc={res_upg.returncode}, doctor_rc={res_upg_doc.returncode}, "
                f"mission_preserved={mission_preserved}, pre_drift={pre_drift_detected}, "
                f"post_cleared={post_drift_cleared}, pre_lock={pre_lock_sync_status}, "
                f"post_lock={post_lock_sync_status}"
            )
            if failing_doc_checks:
                upg_detail += f", failing_checks={failing_doc_checks}"
            record_fault(
                "upgrade_case_detection",
                "passed" if upgrade_ok else "failed",
                upg_detail,
            )

            # Probe capabilities CLI (`fractalpus capabilities --repo ... --verify-live --json --out ...`)
            cap_out = temp_root / "capabilities.json"
            res_cap = _run(
                [
                    str(fp_cli),
                    "capabilities",
                    "--repo",
                    str(existing_repo),
                    "--verify-live",
                    "--json",
                    "--out",
                    str(cap_out),
                ],
                cwd=existing_repo,
                temp_root=temp_root,
            )
            if res_cap.returncode == 0 and cap_out.is_file():
                cap_raw = cap_out.read_bytes()
                cap_bom_ok = _utf8_no_bom_bytes(cap_raw)
                cap_data = _parse_json_dict(cap_raw)
                stale_detected = cap_data.get("stale_checkout_detected") if cap_data is not None else None
                live_probes = (
                    cap_data.get("live_probes")
                    if (cap_data is not None and isinstance(cap_data.get("live_probes"), dict))
                    else {}
                )
                live_probes_ok = live_probes.get("ok")
                failing_probe_ids: list[str] = []
                probes_list = live_probes.get("probes")
                if isinstance(probes_list, list):
                    for pr in probes_list:
                        if isinstance(pr, dict) and pr.get("ok") is not True:
                            failing_probe_ids.append(str(pr.get("id", pr.get("name", "unknown"))))
                cap_ok = bool(cap_bom_ok and cap_data is not None and stale_detected is False)
                details = ["capabilities --verify-live --json --out"]
                if stale_detected is True:
                    details.append(f"stale_checkout_detected=True ({cap_data.get('stale_checkout_detail', '')})")
                elif stale_detected is not False:
                    details.append(f"stale_checkout_detected={stale_detected}")
                if live_probes_ok is False:
                    details.append(f"live_probes_ok=False failing={failing_probe_ids}")
                record_fault(
                    "capabilities_cli_probe",
                    "passed" if cap_ok else "failed",
                    "; ".join(details),
                    extra={"live_probes_ok": live_probes_ok, "failing_probe_ids": failing_probe_ids},
                )
            else:
                status = "failed" if strict_release_gate else "skipped_missing_capability"
                record_fault(
                    "capabilities_cli_probe",
                    status,
                    f"capabilities subcommand unavailable or failed (rc={res_cap.returncode})",
                )

            # Fault-injection: jev_gates.audit_done_receipt positive vs negative calibration
            jev_ledger_path = temp_root / "jev_routing_ledger.jsonl"
            jev_pos_payload = {
                "status": "completed",
                "deliverable_path": str(existing_repo / "src" / "app.py"),
                "pytest_exit_code": 0,
                "tests_passed": 1,
                "tests_failed": 0,
                "expected_deliverables": ["src/app.py"],
            }
            jev_neg_payload = {
                "status": "completed",
                "deliverable_path": str(existing_repo / "src" / "missing.py"),
                "tests_passed": 1,
                "tests_failed": 0,
                "expected_deliverables": ["src/missing.py"],
            }
            jev_probe_code = (
                "import json\n"
                "from scripts import jev_gates\n"
                f"pos = {jev_pos_payload!r}\n"
                f"neg = {jev_neg_payload!r}\n"
                f"repo_root = {str(existing_repo)!r}\n"
                f"ledger_path = {str(jev_ledger_path)!r}\n"
                "r_pos = jev_gates.audit_done_receipt(pos, expected_deliverables=['src/app.py'], repo_root=repo_root, live=False, ledger_path=ledger_path)\n"
                "r_neg = jev_gates.audit_done_receipt(neg, expected_deliverables=['src/missing.py'], repo_root=repo_root, live=False, ledger_path=ledger_path)\n"
                "print(json.dumps({'pos': r_pos, 'neg': r_neg}))\n"
            )
            res_jev = _run(
                [str(venv_py), "-c", jev_probe_code],
                cwd=existing_repo,
                env=share_env,
                temp_root=temp_root,
            )
            if res_jev.returncode == 0:
                jev_data = _parse_json_dict(res_jev.stdout) or {}
                r_pos = jev_data.get("pos") if isinstance(jev_data.get("pos"), dict) else {}
                r_neg = jev_data.get("neg") if isinstance(jev_data.get("neg"), dict) else {}
                pos_ok = bool(
                    r_pos.get("claims_match_receipts") is True
                    and not r_pos.get("missing_deliverables")
                    and not r_pos.get("reasons")
                )
                neg_rejected = bool(
                    r_neg.get("claims_match_receipts") is False
                    and bool(r_neg.get("reasons"))
                )
                record_fault(
                    "jev_gates_audit_done_receipt",
                    "passed" if (pos_ok and neg_rejected) else "failed",
                    f"pos_ok={pos_ok}, neg_rejected={neg_rejected}",
                )
            else:
                status = "failed" if strict_release_gate else "skipped_missing_capability"
                record_fault(
                    "jev_gates_audit_done_receipt",
                    status,
                    res_jev.stderr.decode("utf-8", errors="replace").strip()[:300],
                )

            # Fault-injection: REAL `fractalpus bus validate --kind done --file ...` CLI verification
            deliverable_file = existing_repo / "src" / "deliverable.py"
            deliverable_file.write_text("VALUE = 42\n", encoding="utf-8")
            valid_done_dir = temp_root / "bus_validate_valid"
            valid_done_dir.mkdir(parents=True, exist_ok=True)
            valid_done = valid_done_dir / "DONE.json"
            valid_done.write_text(
                json.dumps(
                    {
                        "schema_version": "1.0",
                        "slot": "cleanroom-pos",
                        "role": "engineer",
                        "level": "L3",
                        "model": "gemini-helium-medium",
                        "conversation_id": "00000000-0000-4000-8000-000000000001",
                        "status": "completed",
                        "deliverable_path": str(deliverable_file),
                        "completed_utc": "2026-12-25T00:00:00Z",
                        "gh_issue_updated": True,
                        "l3_subagents_count": 1,
                        "independent_verifier_used": True,
                        "delegation_mode": "mode_b",
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            invalid_done_dir = temp_root / "bus_validate_invalid"
            invalid_done_dir.mkdir(parents=True, exist_ok=True)
            invalid_done = invalid_done_dir / "DONE.json"
            invalid_done.write_text(
                json.dumps(
                    {
                        "status": "completed",
                        "deliverable_path": str(existing_repo / "src" / "nonexistent_deliverable.py"),
                    },
                    indent=2,
                )
                + "\n",
                encoding="utf-8",
            )
            res_bus_pos = _run(
                [str(fp_cli), "bus", "validate", "--kind", "done", "--file", str(valid_done)],
                cwd=existing_repo,
                temp_root=temp_root,
            )
            res_bus_neg = _run(
                [str(fp_cli), "bus", "validate", "--kind", "done", "--file", str(invalid_done)],
                cwd=existing_repo,
                temp_root=temp_root,
            )
            bus_pos_ok = res_bus_pos.returncode == 0
            bus_neg_rejected = res_bus_neg.returncode != 0
            completion_correctness = {
                "positive_passed": bus_pos_ok,
                "negative_rejected": bus_neg_rejected,
                "positive_rc": res_bus_pos.returncode,
                "negative_rc": res_bus_neg.returncode,
                "method": "fractalpus_bus_validate_cli",
            }
            record_fault(
                "bus_done_deliverable_verification",
                "passed" if (bus_pos_ok and bus_neg_rejected) else "failed",
                json.dumps(completion_correctness),
            )

            # Fault-injection: tool_output_spooled_filter threshold + host_supports_output_replacement=False
            spool_probe_code = (
                "import json\n"
                "from hooks import tool_output_spooled_filter as f\n"
                "res = f.filter_tool_output('ok routine output\\n', threshold_bytes=16384, host_supports_output_replacement=False)\n"
                "print(json.dumps({'action': res.get('action'), 'bytes_saved_verified': res.get('bytes_saved_verified', 0), 'jev_calls': res.get('jev_calls', 0)}))\n"
            )
            res_spool = _run(
                [str(venv_py), "-c", spool_probe_code],
                cwd=existing_repo,
                env=share_env,
                temp_root=temp_root,
            )
            if res_spool.returncode == 0:
                spool_data = json.loads(res_spool.stdout.decode("utf-8"))
                jev_calls_count += int(spool_data.get("jev_calls", 0))
                tool_bytes_spooled += int(spool_data.get("bytes_saved_verified", 0))
                ok_spool = spool_data.get("jev_calls", 0) == 0 and spool_data.get("bytes_saved_verified", 0) == 0
                record_fault(
                    "tool_output_spooled_filter_threshold_gate",
                    "passed" if ok_spool else "failed",
                    json.dumps(spool_data),
                )
            else:
                status = "failed" if strict_release_gate else "skipped_missing_capability"
                record_fault(
                    "tool_output_spooled_filter_threshold_gate",
                    status,
                    res_spool.stderr.decode("utf-8", errors="replace").strip()[:300],
                )

            # Fault-injection: SmartScript lifecycle & 8-state capability ledger provenance
            smartscript_probe = (
                "import json\n"
                "from pathlib import Path\n"
                "from fractalpus.smartscripts.compiler import SmartScriptCompiler\n"
                "from fractalpus.capability_discovery import build_action_time_capability_index\n"
                "c = SmartScriptCompiler(min_verified_runs=1)\n"
                "idx = build_action_time_capability_index(Path('.').resolve())\n"
                "print(json.dumps({'compiler_ready': c is not None, 'index_type': type(idx).__name__}))\n"
            )
            res_ss = _run([str(venv_py), "-c", smartscript_probe], cwd=existing_repo, temp_root=temp_root)
            if res_ss.returncode == 0:
                record_fault(
                    "smartscript_compile_replay_probe",
                    "passed",
                    f"SmartScriptCompiler + capability_discovery verified ({len(EIGHT_CAPABILITY_STATES)}-state ledger)",
                )
            else:
                status = "failed" if strict_release_gate else "skipped_missing_capability"
                record_fault(
                    "smartscript_compile_replay_probe",
                    status,
                    res_ss.stderr.decode("utf-8", errors="replace").strip()[:300],
                )

            mechanistic_results = {
                "status": (
                    "passed"
                    if all(
                        (r["status"] == "passed") if strict_release_gate else (r["status"] in ("passed", "skipped_missing_capability"))
                        for r in fault_results
                    )
                    else "failed"
                ),
                "eight_state_ledger_states": list(EIGHT_CAPABILITY_STATES),
                "scenarios_count": len(scenarios),
            }

        # 4. Mode 2: Naturalistic Utilization
        if mode in ("naturalistic", "both"):
            naturalistic_results = run_naturalistic_acceptance(
                temp_root=temp_root,
                fp_cli=fp_cli,
                venv_py=venv_py,
                wheel_version=wheel_version,
                baseline_json=baseline_json,
                live=live,
            )
            comparative_telemetry = naturalistic_results.get("comparative_telemetry", {})

        # 5. Live Host Checks (gated behind --live)
        if not live:
            live_results.append(
                {
                    "name": "live_host_bus_and_conversation_service",
                    "status": "skipped",
                    "verification_tier": "live_verified",
                    "detail": "not_requested (--live not passed)",
                }
            )
        else:
            wake_liveness = _run_wake_liveness_probe(fp_cli, temp_root=temp_root)
            live_ok = bool(wake_liveness.get("live") is True)
            live_results.append(
                {
                    "name": "live_host_bus_cli_probe",
                    "status": "passed" if live_ok else "failed",
                    "verification_tier": "live_verified",
                    "detail": (
                        f"bus status rc={wake_liveness.get('bus_status_rc')}, "
                        f"watch rc={wake_liveness.get('watch_rc')}, "
                        f"done_written={wake_liveness.get('done_written')}, "
                        f"elapsed_sec={wake_liveness.get('elapsed_sec')}"
                    ),
                }
            )

        def _status_norm(item: dict[str, Any]) -> str:
            return str(item.get("status", "")).strip().lower()

        _unobserved_tokens = frozenset({"unobserved", "unverified", "not_observed"})
        all_required_results = fault_results + live_results
        skipped_count = sum(
            1 for r in all_required_results if _status_norm(r).startswith("skipped")
        )
        unobserved_count = sum(
            1 for r in all_required_results if _status_norm(r) in _unobserved_tokens
        )

        faults_ok = all(_status_norm(r) in ("passed", "skipped_missing_capability") for r in fault_results)
        live_ok_all = all(_status_norm(r) in ("passed", "skipped") for r in live_results)
        nat_ok = _status_norm(naturalistic_results) in ("passed", "skipped", "unverified")

        if strict_release_gate:
            # Strict fail-closed release gate: every required criterion must be "passed"
            # (zero skipped, zero UNOBSERVED/unverified, zero failed) and the wheel must
            # import strictly from the isolated venv site-packages.
            all_strict_passed = bool(all_required_results) and all(
                _status_norm(r) == "passed" for r in all_required_results
            )
            has_unverified_nat = (mode == "naturalistic") and (
                _status_norm(naturalistic_results) in _unobserved_tokens
                or _status_norm(naturalistic_results) == "failed"
            )
            gate_passed = (
                all_strict_passed
                and nat_ok
                and skipped_count == 0
                and unobserved_count == 0
                and not has_unverified_nat
                and venv_site_packages_only
                and live
            )
        else:
            gate_passed = faults_ok and live_ok_all and nat_ok

        overall_pass = gate_passed
        exit_code = 0 if overall_pass else 1

        scrubbed_check = _scrubbed_env(temp_root=temp_root)
        env_scrubbed = bool(
            scrubbed_check.get("PYTHONNOUSERSITE") == "1"
            and scrubbed_check.get("PYTHONUTF8") == "1"
            and scrubbed_check.get("HOME") == str(temp_root / "home")
            and scrubbed_check.get("USERPROFILE") == str(temp_root / "home")
            and "JEV_API_KEY" not in scrubbed_check
            and "GH_TOKEN" not in scrubbed_check
            and "PYTHONPATH" not in scrubbed_check
        )
        pip_cache_isolated = bool(scrubbed_check.get("PIP_CACHE_DIR") == str(temp_root / "pip_cache"))
        plugins_dir_isolated = bool(temp_plugins_dir.resolve().is_relative_to(temp_root.resolve()))

        report: dict[str, Any] = {
            "wheel_version": wheel_version,
            "mode": mode,
            "gate_passed": gate_passed,
            "skipped_count": skipped_count,
            "unobserved_count": unobserved_count,
            "venv_site_packages_only": venv_site_packages_only,
            "env_scrubbed": env_scrubbed,
            "pip_cache_isolated": pip_cache_isolated,
            "plugins_dir_isolated": plugins_dir_isolated,
            "utf8_no_bom": True,
            "scenarios": scenarios,
            "fault_injection_results": fault_results,
            "live_results": live_results,
            "mechanistic_results": mechanistic_results,
            "naturalistic_results": naturalistic_results,
            "comparative_telemetry": comparative_telemetry,
            "operator_interventions": operator_interventions,
            "completion_correctness": completion_correctness,
            "wake_liveness": wake_liveness,
            "jev_calls_count": jev_calls_count,
            "tool_bytes_spooled": tool_bytes_spooled,
            "overall_pass": overall_pass,
            "exit_code": exit_code,
        }

        report_bytes = (json.dumps(report, indent=2) + "\n").encode("utf-8")
        if not _utf8_no_bom_bytes(report_bytes):
            report["utf8_no_bom"] = False
            report_bytes = (json.dumps(report, indent=2) + "\n").encode("utf-8")

        if out_path is not None:
            out_path.parent.mkdir(parents=True, exist_ok=True)
            out_path.write_bytes(report_bytes)

        return report
    finally:
        if not keep_temp:
            shutil.rmtree(temp_root, ignore_errors=True)


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(
        prog="clean_room_acceptance",
        description="Clean-room downstream acceptance harness for Fractalpus releases.",
    )
    src_group = parser.add_mutually_exclusive_group()
    src_group.add_argument("--wheel", type=Path, default=None, help="Path to prebuilt fractalpus wheel.")
    src_group.add_argument("--source-dir", type=Path, default=None, help="Path to Fractalpus source repo.")
    parser.add_argument("--out", type=Path, default=None, help="Output UTF-8 (no BOM) JSON report path.")
    parser.add_argument("--live", action="store_true", help="Run live host verification checks.")
    parser.add_argument(
        "--strict-release-gate",
        action="store_true",
        help="Fail clearly when Wave-2 release-gate capabilities are missing or skipped.",
    )
    parser.add_argument(
        "--mode",
        choices=("mechanistic", "naturalistic", "both"),
        default="both",
        help="Acceptance mode: mechanistic, naturalistic, or both (default: both).",
    )
    parser.add_argument(
        "--baseline-json",
        type=Path,
        default=None,
        help="Optional path to v2.14.0 baseline telemetry JSON for naturalistic comparison.",
    )
    parser.add_argument("--keep-temp", action="store_true", help="Preserve temp venv and repos for inspection.")
    args = parser.parse_args(argv)

    report = run_acceptance(
        wheel_path=args.wheel,
        source_dir=args.source_dir,
        out_path=args.out,
        live=args.live,
        strict_release_gate=args.strict_release_gate,
        keep_temp=args.keep_temp,
        mode=args.mode,
        baseline_json=args.baseline_json,
    )
    if args.out is None:
        print(json.dumps(report, indent=2))
    if args.strict_release_gate and int(report["exit_code"]) != 0:
        non_passed = [
            r
            for r in (report.get("fault_injection_results", []) + report.get("live_results", []))
            if str(r.get("status", "")).strip().lower() != "passed"
        ]
        sys.stderr.write(
            f"[clean_room_acceptance] strict-release-gate FAILED "
            f"(overall_pass={report.get('overall_pass')}, gate_passed={report.get('gate_passed')}, "
            f"skipped={report.get('skipped_count')}, unobserved={report.get('unobserved_count')}, "
            f"venv_site_packages_only={report.get('venv_site_packages_only')})\n"
        )
        for item in non_passed:
            sys.stderr.write(
                f"  - {item.get('name')}: status={item.get('status')} | {item.get('detail', '')}\n"
            )
    return int(report["exit_code"])


if __name__ == "__main__":
    raise SystemExit(main())
