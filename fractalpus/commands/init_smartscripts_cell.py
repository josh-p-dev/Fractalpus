"""Cellular CLI hook for Default-ON SmartScripts seeding on ``init`` and ``upgrade``."""

from __future__ import annotations

import argparse
import contextlib
import contextvars
import io
import json
import math
import os
import sys
import threading
import time
import urllib.error
from pathlib import Path
from typing import Any, Callable, Iterator

from fractalpus.commands import CommandSpec, upgrade_cmd
from fractalpus.commands.cli_cells import init_cell
from fractalpus.commands.cli_cells._shared import (
    _cli_attr,
    _try_load_migrations_module,
    get_cli_module,
)

_NO_SMARTSCRIPTS_HELP = "Skip Default-ON universal + stack SmartScript seeding."
_SKIP_NATIVE_BINARIES_HELP = "Skip auto-installing verified unified native Blood binary (fractalpus-native)."
_INSTALL_NATIVE_HELP = (
    "Synchronously download and verify the unified native Blood binary from GitHub Releases during init."
)
_DAY0_BUDGET_SECONDS = 3.0
_MANAGED_START_MARKER = "<!-- FRACTALPUS:MANAGED:START -->"
_MANAGED_END_MARKER = "<!-- FRACTALPUS:MANAGED:END -->"
_PLAYBOOK_HEADING = "### 4-System Yin-Yang Keys & Full Power Playbook"
_PLAYBOOK_SECTION = (
    "### 4-System Yin-Yang Keys & Full Power Playbook\n"
    "- **[HIGHLY RECOMMENDED] Keys (echo-free):** "
    "`fractalpus keys set --both --prompt --whitelist-recommended --verify-live` "
    "(OpenRouter `deepseek/deepseek-v4.1-flash-1214` + Jev `jev-1.16.0`; hooks/SmartScripts/Auto-Composer/HyperSquadRunner, offline fail-open).\n"
    "- **4-System Stack:** `Blood S0` (`<5ms` `fractalpus-native`) + "
    "`Jev S1` (`act/escalate/hold`, `fractalpus jev-craft`) + "
    "`Embedded DeepSeek S2` (`intel`, `embedded_s2`, `compose`, `HyperSquadRunner`) + "
    "`Frontier L0-L4` (`bus launch --manifest`, `launch-sniper`).\n"
    "- **Ghost Hands (`v4`):** `fractalpus hands`.\n"
    "- **23-Tool MCP & `C5` Tablets:** `octopus_brain`, `wave_compile`, "
    "`octopus_quality`, `epistemic_tablets`, `astra_sniper`.\n"
    "- **Quality/Races/Media:** `verify-falsify`, `bon-mav race`, "
    "`humanizer`, `podcast`.\n"
)
_LIVING_MEMORY_HEADING = "### Living GitHub Memory"
_LIVING_MEMORY_SECTION = (
    "### Living GitHub Memory\n"
    "- **Issue Templates (non-clobbering):** `.github/ISSUE_TEMPLATE/` "
    "(`epic.yml`, `sub_issue.yml`, `decision.yml`, `config.yml`).\n"
    "- **SmartScripts:** `living-issue-author`, `living-issue-auditor`, "
    "`living-issue-memory-sync`, `living-issue-context-packer` "
    "(seeded automatically via `init` / `upgrade`, offline fail-open).\n"
)
_TRANSPORT_ERROR_TOKENS = (
    "download_sha256sums_failed",
    "download_manifest_failed",
    "download_asset_failed",
    "timeout",
    "timed out",
    "urlerror",
    "http error",
    "connection",
    "network",
    "offline",
    "dns",
    "gaierror",
    "oserror",
    "ssl",
    "unreachable",
    "refused",
    "reset",
    "eof",
)
_CHECKSUM_MISMATCH_TOKENS = (
    "sha256_mismatch",
    "checksum_mismatch",
    "hash_mismatch",
    "source_verification_failed",
    "staged_hash_mismatch",
    "tampered",
    "digest_mismatch",
    "invalid_digest",
    "sha256 mismatch",
    "checksum mismatch",
    "hash mismatch",
    "digest mismatch",
    "tamper",
)


def _is_checksum_mismatch(reason: str, exc: BaseException | None = None) -> bool:
    if exc is not None and isinstance(exc, (TimeoutError, OSError, urllib.error.URLError)):
        return False
    lowered = str(reason or "").lower()
    if any(token in lowered for token in _TRANSPORT_ERROR_TOKENS):
        return False
    return any(token in lowered for token in _CHECKSUM_MISMATCH_TOKENS)


def _format_checksum_mismatch_payload(
    *,
    target_tag: str,
    reason: str,
    binary_path: Any = None,
    expected_sha256: Any = None,
    actual_sha256: Any = None,
) -> dict[str, Any]:
    path_str = str(binary_path or "")
    expected_str = str(expected_sha256) if expected_sha256 else None
    actual_str = str(actual_sha256) if actual_sha256 else None
    reason_str = str(reason or "checksum mismatch")
    parts = [reason_str]
    if path_str:
        parts.append(f"path={path_str}")
    if expected_str:
        parts.append(f"expected_sha256={expected_str}")
    if actual_str:
        parts.append(f"actual_sha256={actual_str}")
    payload: dict[str, Any] = {
        "native_binaries_refresh": "blocked_checksum_mismatch",
        "native_binaries_tag": target_tag,
        "native_binaries_warning": " | ".join(parts),
        "native_binaries_path": path_str,
        "expected_sha256": expected_str,
        "actual_sha256": actual_str,
    }
    return payload


_ACTIVE_DAY0_CONTENTION_BUDGET: contextvars.ContextVar[tuple[float, float] | None] = (
    contextvars.ContextVar("_active_day0_contention_budget", default=None)
)
_CONTENTION_WRAP_LOCK = threading.Lock()


def _wrap_contention_scan_once(target_fn: Callable[..., Any]) -> Callable[..., Any]:
    if getattr(target_fn, "_day0_budget_context_wrapped", False):
        return target_fn

    def _context_bounded(
        repo_dir: Path,
        *,
        timeout_s: float = 4.5,
        top_n: int = 5,
        **kwargs: Any,
    ) -> str | None:
        budget_ctx = _ACTIVE_DAY0_CONTENTION_BUDGET.get()
        if budget_ctx is not None:
            day0_deadline, reserve_seconds = budget_ctx
            remaining = day0_deadline - time.monotonic() - reserve_seconds
            if remaining <= 0.0:
                return None
            capped_timeout = min(float(timeout_s), remaining)
            if capped_timeout <= 0.0:
                return None
            timeout_s = capped_timeout
        return target_fn(repo_dir, timeout_s=timeout_s, top_n=top_n, **kwargs)

    setattr(_context_bounded, "_day0_budget_context_wrapped", True)
    return _context_bounded


@contextlib.contextmanager
def _bounded_day0_contention_scan(
    day0_deadline: float,
    *,
    reserve_seconds: float = 0.5,
) -> Iterator[None]:
    """Bound ``init_cell``'s optional contention scan using a race-free ``ContextVar``."""
    with _CONTENTION_WRAP_LOCK:
        init_cell._run_init_contention_scan = _wrap_contention_scan_once(
            init_cell._run_init_contention_scan
        )
        cli_mod = get_cli_module()
        cli_dict = getattr(cli_mod, "__dict__", None) if cli_mod is not None else None
        if isinstance(cli_dict, dict) and "_run_init_contention_scan" in cli_dict:
            orig_cli_fn = cli_dict.get("_run_init_contention_scan")
            if callable(orig_cli_fn):
                setattr(cli_mod, "_run_init_contention_scan", _wrap_contention_scan_once(orig_cli_fn))
    token = _ACTIVE_DAY0_CONTENTION_BUDGET.set((day0_deadline, reserve_seconds))
    try:
        yield
    finally:
        _ACTIVE_DAY0_CONTENTION_BUDGET.reset(token)


def _write_deferred_day0_report(
    repo_dir: Path,
    *,
    deferred_stages: list[str],
    budget_seconds: float = 0.0,
) -> Path:
    """Write an instant (<1ms) honest deferral report without re-profiling or ledger writes."""
    report_path = repo_dir / ".ops" / "day0_awakening.json"
    detected_ids: list[str] = []
    federation: dict[str, Any] = {"consent_state": "unasked", "enabled": False}
    cfg_path = repo_dir / ".ops" / "fractalpus.json"
    if cfg_path.is_file():
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8"))
            if isinstance(cfg, dict):
                sp = cfg.get("stack_profile")
                if isinstance(sp, dict):
                    raw_stacks = sp.get("detected_stacks") or sp.get("stacks") or []
                    if isinstance(raw_stacks, list):
                        for entry in raw_stacks:
                            sid = entry.get("stack_id") if isinstance(entry, dict) else entry
                            if isinstance(sid, str) and sid.strip():
                                detected_ids.append(sid.strip().lower())
                fed = cfg.get("federation")
                if isinstance(fed, dict) and "consent_state" in fed and "enabled" in fed:
                    federation = {
                        "consent_state": fed.get("consent_state"),
                        "enabled": fed.get("enabled"),
                    }
                else:
                    cfg["federation"] = dict(federation)
                    cfg_path.write_text(
                        json.dumps(cfg, indent=2) + "\n",
                        encoding="utf-8",
                        newline="\n",
                    )
        except (OSError, json.JSONDecodeError):
            pass
    if "godot" not in detected_ids:
        if (repo_dir / "project.godot").is_file() or any(
            (child / "project.godot").is_file()
            for child in repo_dir.iterdir()
            if child.is_dir() and not child.name.startswith(".")
        ):
            detected_ids.append("godot")
    detected_stacks = [{"stack_id": sid} for sid in sorted(set(detected_ids))]
    payload: dict[str, Any] = {
        "schema_version": "1.0",
        "elapsed_seconds": 0.0,
        "budget_seconds": float(budget_seconds),
        "within_budget": False,
        "deferred": True,
        "deferred_stages": list(deferred_stages),
        "detected_stacks": detected_stacks,
        "architect_summary": {
            "bounded_fallback": True,
            "source": "deferred_budget_expired",
        },
        "federation": federation,
        "ledger_events_written": 0,
        "awakening_report_path": ".ops/day0_awakening.json",
    }
    report_path.parent.mkdir(parents=True, exist_ok=True)
    report_path.write_text(json.dumps(payload, indent=2, sort_keys=True) + "\n", encoding="utf-8", newline="\n")
    return report_path


def _maybe_auto_install_native_binary(
    args: argparse.Namespace,
    *,
    allow_network: bool = True,
) -> dict[str, Any]:
    """Best-effort auto-install of verified unified native Blood binary on ``init``.

    Never raises or aborts repository initialization. When ``allow_network`` is
    ``False`` (the Day-0 fast-init default), locally installed binaries are
    still verified in <2ms while remote GitHub downloads are deferred so
    ``fractalpus init`` never breaches the <3.0s Day-0 Awakening budget.
    """
    if (
        getattr(args, "skip_native_binaries", False)
        or os.environ.get("FRACTALPUS_SKIP_NATIVE_AUTO_INSTALL") == "1"
    ):
        return {"native_binaries_refresh": "skipped_flag"}
    if getattr(args, "airgap", False) or os.environ.get("FRACTALPUS_AIRGAP") == "1":
        return {"native_binaries_refresh": "skipped_airgap"}

    try:
        import fractalpus

        raw_version = str(getattr(fractalpus, "__version__", "") or "").strip()
        version = raw_version[1:] if raw_version.startswith("v") else raw_version
    except Exception:
        version = ""
    if not version:
        return {
            "native_binaries_refresh": "warn_offline_fallback",
            "native_binaries_warning": "could not determine plugin version",
        }

    target_tag = f"v{version}"
    if not allow_network:
        env_root = os.environ.get("FRACTALPUS_NATIVE_BIN_DIR", "").strip()
        install_root = Path(env_root) if env_root else (Path.home() / ".config" / "fractalpus" / "bin")
        if not (install_root / version).is_dir() and not (install_root / target_tag).is_dir():
            return {
                "native_binaries_refresh": "deferred_day0_budget",
                "native_binaries_tag": target_tag,
                "native_binaries_hint": (
                    "Run 'fractalpus upgrade --from-github' or "
                    "'fractalpus init --install-native' to install the verified native binary."
                ),
            }
    try:
        from fractalpus.native_cutover.installer import NativeBinaryInstaller

        installer = NativeBinaryInstaller()
        try:
            existing_path, vr = installer.resolve_verified_binary("native", version=version)
        except Exception as exc:
            if _is_checksum_mismatch(str(exc), exc=exc):
                return {
                    "native_binaries_refresh": "blocked_checksum_mismatch",
                    "native_binaries_tag": target_tag,
                    "native_binaries_warning": str(exc),
                }
            existing_path, vr = None, None
        if existing_path is not None and vr is not None and getattr(vr, "verified", False):
            return {
                "native_binaries_refresh": "already_installed",
                "native_binaries_tag": target_tag,
                "native_binaries_path": str(existing_path),
            }
        if vr is not None and (
            getattr(vr, "tampered", False)
            or _is_checksum_mismatch(str(getattr(vr, "reason", "") or ""))
        ):
            vr_binary_path = getattr(vr, "binary_path", None) or (
                str(existing_path) if existing_path is not None else ""
            )
            return _format_checksum_mismatch_payload(
                target_tag=target_tag,
                reason=str(getattr(vr, "reason", "") or "checksum mismatch"),
                binary_path=vr_binary_path,
                expected_sha256=getattr(vr, "expected_sha256", None),
                actual_sha256=getattr(vr, "actual_sha256", None),
            )

        if not allow_network:
            return {
                "native_binaries_refresh": "deferred_day0_budget",
                "native_binaries_tag": target_tag,
                "native_binaries_hint": (
                    "Run 'fractalpus upgrade --from-github' or "
                    "'fractalpus init --install-native' to install the verified native binary."
                ),
            }

        install_fn = getattr(installer, "install_unified_from_github_release", None)
        if not callable(install_fn):
            return {
                "native_binaries_refresh": "warn_offline_fallback",
                "native_binaries_tag": target_tag,
                "native_binaries_warning": (
                    "install_unified_from_github_release not available on NativeBinaryInstaller"
                ),
            }
        result = install_fn(version)
    except Exception as exc:
        status = (
            "blocked_checksum_mismatch"
            if _is_checksum_mismatch(str(exc), exc=exc)
            else "warn_offline_fallback"
        )
        return {
            "native_binaries_refresh": status,
            "native_binaries_tag": target_tag,
            "native_binaries_warning": str(exc),
        }

    ok = bool(getattr(result, "ok", False))
    reason = str(getattr(result, "reason", "") or "")
    tampered = bool(getattr(result, "tampered", False))
    binary_path = getattr(result, "binary_path", None)
    if not binary_path:
        installed_binaries = getattr(result, "installed_binaries", None)
        if isinstance(installed_binaries, dict):
            binary_path = installed_binaries.get("native") or next(
                iter(installed_binaries.values()), None
            )
    if not ok:
        if tampered or _is_checksum_mismatch(reason):
            return _format_checksum_mismatch_payload(
                target_tag=target_tag,
                reason=reason or "checksum mismatch",
                binary_path=binary_path,
                expected_sha256=getattr(result, "expected_sha256", None),
                actual_sha256=getattr(result, "actual_sha256", None),
            )
        return {
            "native_binaries_refresh": "warn_offline_fallback",
            "native_binaries_tag": target_tag,
            "native_binaries_warning": reason or "install failed",
        }
    return {
        "native_binaries_refresh": "refreshed",
        "native_binaries_tag": target_tag,
        "native_binaries_path": str(binary_path or ""),
    }


def _format_stacks(summary: dict[str, Any]) -> str:
    return ", ".join(summary.get("detected_stacks") or []) or "none"


def _inject_four_system_playbook(repo_dir: Path) -> bool:
    """Idempotently inject the compact 4-System playbook before MANAGED:END."""
    agents_path = repo_dir / "AGENTS.md"
    if not agents_path.is_file():
        return False
    try:
        with agents_path.open("r", encoding="utf-8", newline="") as handle:
            text = handle.read()
    except (OSError, UnicodeError):
        return False
    if text.count(_MANAGED_START_MARKER) != 1 or text.count(_MANAGED_END_MARKER) != 1:
        return False
    start_idx = text.find(_MANAGED_START_MARKER)
    end_idx = text.find(_MANAGED_END_MARKER)
    if start_idx >= end_idx:
        return False
    if _PLAYBOOK_HEADING in text:
        return False
    eol = "\r\n" if "\r\n" in text else "\n"
    before = text[:end_idx]
    after = text[end_idx:]
    prefix = before.rstrip("\r\n")
    section = _PLAYBOOK_SECTION.replace("\n", eol)
    updated = f"{prefix}{eol}{eol}{section}{after}"
    with agents_path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(updated)
    return True


def _inject_living_github_memory_block(repo_dir: Path) -> bool:
    """Idempotently inject the Living GitHub Memory block before MANAGED:END."""
    agents_path = repo_dir / "AGENTS.md"
    if not agents_path.is_file():
        return False
    try:
        with agents_path.open("r", encoding="utf-8", newline="") as handle:
            text = handle.read()
    except (OSError, UnicodeError):
        return False
    if text.count(_MANAGED_START_MARKER) != 1 or text.count(_MANAGED_END_MARKER) != 1:
        return False
    start_idx = text.find(_MANAGED_START_MARKER)
    end_idx = text.find(_MANAGED_END_MARKER)
    if start_idx >= end_idx:
        return False
    if _LIVING_MEMORY_HEADING in text:
        return False
    eol = "\r\n" if "\r\n" in text else "\n"
    before = text[:end_idx]
    after = text[end_idx:]
    prefix = before.rstrip("\r\n")
    section = _LIVING_MEMORY_SECTION.replace("\n", eol)
    updated = f"{prefix}{eol}{eol}{section}{after}"
    with agents_path.open("w", encoding="utf-8", newline="") as handle:
        handle.write(updated)
    return True


def _apply_post_init_keys_and_playbook(repo_dir: Path, *, is_json: bool) -> None:
    """Fast (<5ms), zero-network, fail-soft key gitignore, playbook & status step."""
    try:
        from fractalpus.polyglot_onboard import (
            check_recommended_keys_presence,
            ensure_ghost_hands_gitignore,
        )
    except Exception:
        return

    try:
        ensure_ghost_hands_gitignore(repo_dir, dry_run=False)
    except Exception:
        pass

    try:
        _inject_four_system_playbook(repo_dir)
    except Exception:
        pass

    try:
        _inject_living_github_memory_block(repo_dir)
    except Exception:
        pass

    if is_json:
        return

    try:
        status = check_recommended_keys_presence(repo_dir)
        or_ok = bool(status["openrouter"]["configured"])
        jev_ok = bool(status["jev"]["configured"])
        if or_ok and jev_ok:
            print("[Keys] Ready — OpenRouter and Jev API keys are configured.")
        else:
            missing_names = [
                name
                for name, ok in (("OPENROUTER_API_KEY", or_ok), ("JEV_API_KEY", jev_ok))
                if not ok
            ]
            print(
                f"[Keys] Fractalpus works $0 out-of-the-box without API keys "
                f"(optional: {', '.join(missing_names)} not set). "
                "Add them anytime with '/setup-keys' or 'fractalpus keys set --both --prompt'."
            )
    except Exception:
        pass


def _seed_repos_for_upgrade(
    args: argparse.Namespace,
    payload: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Seed Default-ON SmartScripts for single-repo or ``--all-repos`` upgrades (fail-soft)."""
    if getattr(args, "all_repos", False):
        repo_dirs: list[Path] = []
        seen: set[Path] = set()

        def _add_candidate(raw_path: Any) -> None:
            if not raw_path:
                return
            try:
                resolved = Path(str(raw_path)).expanduser().resolve()
            except Exception:
                return
            if resolved.is_dir() and resolved not in seen:
                seen.add(resolved)
                repo_dirs.append(resolved)

        entries = payload.get("repos") if isinstance(payload, dict) else None
        if not isinstance(entries, list):
            mig = _try_load_migrations_module()
            list_fn = getattr(mig, "list_fleet_repos", None) if mig is not None else None
            try:
                fleet = list_fn() if callable(list_fn) else []
            except Exception:
                fleet = []
            entries = fleet.get("repos", []) if isinstance(fleet, dict) else fleet

        for entry in entries if isinstance(entries, list) else []:
            if isinstance(entry, dict):
                if entry.get("status") == "missing" or entry.get("exists") is False:
                    continue
                _add_candidate(entry.get("repo") or entry.get("path"))
            elif isinstance(entry, (str, Path)):
                _add_candidate(entry)

        repos_result: dict[str, Any] = {}
        seeded_count = 0
        for repo_dir in repo_dirs:
            try:
                from fractalpus.smartscripts.fleet_starter_pack import (
                    seed_default_smartscripts,
                )

                summary = seed_default_smartscripts(repo_dir)
                try:
                    from fractalpus.smartscripts.living_issue_pack_seeder import (
                        stamp_living_issue_templates,
                    )

                    summary["living_issue_templates"] = stamp_living_issue_templates(
                        repo_dir, force=False
                    )
                    summary["living_memory_block_injected"] = (
                        _inject_living_github_memory_block(repo_dir)
                    )
                except Exception:
                    pass
                repos_result[str(repo_dir)] = summary
                if isinstance(summary, dict) and summary.get("ok", True):
                    seeded_count += 1
            except Exception as exc:
                repos_result[str(repo_dir)] = {"ok": False, "warning": str(exc)}

        return {
            "all_repos": True,
            "repos": repos_result,
            "total_repos_seeded": seeded_count,
        }

    repo_arg = getattr(args, "repo", None)
    repo_dir = Path(repo_arg).expanduser().resolve() if repo_arg else Path.cwd().resolve()
    try:
        from fractalpus.smartscripts.fleet_starter_pack import seed_default_smartscripts

        summary = seed_default_smartscripts(repo_dir)
        try:
            from fractalpus.smartscripts.living_issue_pack_seeder import (
                stamp_living_issue_templates,
            )

            summary["living_issue_templates"] = stamp_living_issue_templates(
                repo_dir, force=False
            )
            summary["living_memory_block_injected"] = (
                _inject_living_github_memory_block(repo_dir)
            )
        except Exception:
            pass
        return summary
    except Exception as exc:
        return {"ok": False, "warning": str(exc)}


def cmd_init_with_smartscripts(args: argparse.Namespace) -> int:
    """Run ``fractalpus init`` and seed Default-ON SmartScripts unless disabled."""
    raw_deadline = getattr(args, "_day0_deadline", None)
    if (
        isinstance(raw_deadline, (int, float))
        and not isinstance(raw_deadline, bool)
        and math.isfinite(float(raw_deadline))
    ):
        day0_deadline = float(raw_deadline)
    else:
        env_deadline = os.environ.get("FRACTALPUS_INIT_DEADLINE_MONOTONIC", "").strip()
        parsed_env: float | None = None
        if env_deadline:
            try:
                val = float(env_deadline)
                if math.isfinite(val):
                    parsed_env = val
            except ValueError:
                parsed_env = None
        day0_deadline = (
            parsed_env
            if parsed_env is not None
            else (time.monotonic() + _DAY0_BUDGET_SECONDS)
        )
        setattr(args, "_day0_deadline", day0_deadline)
    base_init = _cli_attr("cmd_init", init_cell.cmd_init)
    with _bounded_day0_contention_scan(day0_deadline):
        rc = int(base_init(args))
    if rc == 0:
        repo_dir = Path(getattr(args, "repo_dir", ".")).expanduser().resolve()
        allow_network = bool(
            getattr(args, "install_native", False)
            or os.environ.get("FRACTALPUS_INIT_SYNC_NATIVE_INSTALL") == "1"
        )
        native_info = _maybe_auto_install_native_binary(args, allow_network=allow_network)
        status = native_info.get("native_binaries_refresh")
        is_json = bool(getattr(args, "json", False))
        _apply_post_init_keys_and_playbook(repo_dir, is_json=is_json)
        if status == "refreshed" and not is_json:
            print(
                f"[NativeBin] installed {native_info.get('native_binaries_tag', '')} "
                f"({native_info.get('native_binaries_path', '')})"
            )
        elif status == "already_installed" and not is_json:
            print(
                f"[NativeBin] verified {native_info.get('native_binaries_tag', '')} "
                f"({native_info.get('native_binaries_path', '')})"
            )
        elif status == "deferred_day0_budget" and not is_json:
            print(
                f"[Native] Optional speed-up ({native_info.get('native_binaries_tag', '')}) skipped "
                f"to keep setup fast; {native_info.get('native_binaries_hint', '')}"
            )
        elif status == "blocked_checksum_mismatch":
            print(
                f"[WARN] native binary checksum mismatch blocked "
                f"({native_info.get('native_binaries_tag', '')}): "
                f"{native_info.get('native_binaries_warning', '')}",
                file=sys.stderr,
            )
        elif status == "warn_offline_fallback":
            print(
                f"[WARN] native binary auto-install skipped (offline/unavailable): "
                f"{native_info.get('native_binaries_warning', '')}",
                file=sys.stderr,
            )
    if rc == 0 and not getattr(args, "no_smartscripts", False):
        try:
            from fractalpus.smartscripts.fleet_starter_pack import (
                seed_default_smartscripts,
            )

            summary = seed_default_smartscripts(repo_dir)
        except Exception as exc:
            print(f"[WARN] smartscripts default seeding skipped: {exc}", file=sys.stderr)
        else:
            total = summary.get("total_seeded", 0)
            univ_len = len(summary.get("universal_seeded") or [])
            stacks_str = _format_stacks(summary)
            print(
                f"[SmartScripts] seeded {total} universal+stack script(s) "
                f"(universal={univ_len}, stacks={stacks_str})"
            )
        remaining_budget = day0_deadline - time.monotonic()
        if remaining_budget <= 0.0:
            _write_deferred_day0_report(
                repo_dir,
                deferred_stages=["day0_awakening"],
                budget_seconds=0.0,
            )
            print(
                "[Setup] Core onboarding complete! Optional background indexing was deferred "
                "to keep setup fast (details saved in .ops/day0_awakening.json)."
            )
        else:
            try:
                from fractalpus.octopus_bootstrap import awaken_repo_day0

                day0_result = awaken_repo_day0(repo_dir, budget_seconds=remaining_budget)
            except Exception as exc:
                print(f"[WARN] Day-0 awakening skipped: {exc}", file=sys.stderr)
            else:
                stacks = ", ".join(
                    str(s.get("stack_id", "")) for s in day0_result.detected_stacks if s.get("stack_id")
                ) or "none"
                print(
                    f"[Day-0] awakened in {day0_result.elapsed_seconds:.2f}s "
                    f"(stacks={stacks}, report={day0_result.awakening_report_path})"
                )
    return int(rc)


def cmd_upgrade_with_smartscripts(
    args: argparse.Namespace,
    *,
    base_handler: Callable[[argparse.Namespace], int] | None = None,
) -> int:
    """Run ``fractalpus upgrade``, seed Default-ON SmartScripts, then run Day-0 awakening."""
    handler = base_handler or upgrade_cmd.cmd_upgrade
    if (
        getattr(args, "dry_run", False)
        or getattr(args, "check", False)
        or getattr(args, "no_smartscripts", False)
    ):
        return int(handler(args))

    if getattr(args, "json", False):
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf), upgrade_cmd.defer_day0_awakening():
            rc = int(handler(args))
        raw_out = buf.getvalue()
        if rc != 0:
            sys.stdout.write(raw_out)
            return rc
        try:
            payload = json.loads(raw_out)
        except Exception:
            sys.stdout.write(raw_out)
            return rc
        if not isinstance(payload, dict):
            sys.stdout.write(raw_out)
            return rc

        seed_summary = _seed_repos_for_upgrade(args, payload=payload)
        payload["smartscripts_seed"] = seed_summary
        payload["day0_awakening"] = upgrade_cmd._run_day0_awakening(args=args, payload=payload)
        print(json.dumps(payload, indent=2))
        return rc

    with upgrade_cmd.defer_day0_awakening():
        rc = int(handler(args))
    if rc == 0:
        seed_summary = _seed_repos_for_upgrade(args, payload=None)
        if getattr(args, "all_repos", False):
            total_repos = seed_summary.get("total_repos_seeded", 0)
            print(f"  smartscripts  : [seeded] {total_repos} repo(s)")
        elif seed_summary.get("ok") is True:
            total = seed_summary.get("total_seeded", 0)
            univ_len = len(seed_summary.get("universal_seeded") or [])
            stacks_str = _format_stacks(seed_summary)
            print(
                f"  smartscripts  : [seeded] {total} script(s) "
                f"(universal={univ_len}, stacks={stacks_str})"
            )
        else:
            warning = seed_summary.get("warning") or "seeding failed"
            print(f"  smartscripts  : [warn] {warning}")
        day0_info = upgrade_cmd._run_day0_awakening(args=args, payload=None)
        print(upgrade_cmd._format_day0_line(day0_info))
    return rc


def _make_upgrade_wrapper(
    orig_upgrade_fn: Callable[[argparse.Namespace], int] | None,
) -> Callable[[argparse.Namespace], int]:
    """Wrap an upgrade handler once to attach Default-ON SmartScripts seeding."""
    base_fn = orig_upgrade_fn or upgrade_cmd.cmd_upgrade
    if getattr(base_fn, "_smartscripts_wrapped", False):
        return base_fn

    def _wrapped_upgrade(args: argparse.Namespace) -> int:
        return cmd_upgrade_with_smartscripts(args, base_handler=base_fn)

    setattr(_wrapped_upgrade, "_smartscripts_wrapped", True)
    return _wrapped_upgrade


def register_parser(subparsers: Any) -> Any:
    """Register ``init`` parser with ``--no-smartscripts`` and hook ``upgrade``."""
    init_cell.register_parser(subparsers, skip_cmds=None)

    p_init = subparsers.choices.get("init")
    if p_init is not None:
        if "--no-smartscripts" not in p_init._option_string_actions:
            p_init.add_argument(
                "--no-smartscripts",
                action="store_true",
                default=False,
                dest="no_smartscripts",
                help=_NO_SMARTSCRIPTS_HELP,
            )
        if "--skip-native-binaries" not in p_init._option_string_actions:
            p_init.add_argument(
                "--skip-native-binaries",
                action="store_true",
                default=False,
                dest="skip_native_binaries",
                help=_SKIP_NATIVE_BINARIES_HELP,
            )
        if "--install-native" not in p_init._option_string_actions:
            p_init.add_argument(
                "--install-native",
                action="store_true",
                default=False,
                dest="install_native",
                help=_INSTALL_NATIVE_HELP,
            )
        p_init.set_defaults(func=cmd_init_with_smartscripts)

    p_upgrade = subparsers.choices.get("upgrade")
    if p_upgrade is not None:
        if "--no-smartscripts" not in p_upgrade._option_string_actions:
            p_upgrade.add_argument(
                "--no-smartscripts",
                action="store_true",
                default=False,
                dest="no_smartscripts",
                help=_NO_SMARTSCRIPTS_HELP,
            )
        orig_upgrade_fn = p_upgrade.get_default("func")
        p_upgrade.set_defaults(func=_make_upgrade_wrapper(orig_upgrade_fn))

    return p_init


COMMAND_SPEC = CommandSpec(
    name="init",
    help="Adapt a repository with .ops/, AGENTS.md, Default-ON SmartScripts, and optional .codex/ hooks.",
    register_parser=register_parser,
    handler=cmd_init_with_smartscripts,
    group="core",
    priority=150,
)
