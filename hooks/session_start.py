"""Antigravity SessionStart hook: injects verified live project mission from `.ops/CURRENT.md`.

Fail-closed, scope-checked, pure Python stdlib:
  1. Resolves workspace root from `cwd` / `workspacePaths` in stdin payload.
  2. REQUIRES `.ops/MISSION.json` to exist and pass `pcp_engine.validate_mission_authority`:
       - `status == "active"` (strict string)
       - `scope_repo` equals canonical workspace root (exact equality — never parent/child spoof!)
       - `superseded_by` is null/empty string (non-string fails closed)
  3. Uses the single canonical `pcp_engine.resolve_validated_board_path` (containment-checked
     for BOTH default `.ops/CURRENT.md` and custom `ORG_CONFIG.json -> current_state_path`).
  4. Injects compact header + live board (clamped <= 4,096 chars) via strict Antigravity
     protojson `{"injectSteps": [{"systemMessage": {"systemMessage": ...}}]}`.
  5. Silent (`{}`) on non-initialized repositories (no `.ops/` dir).
"""
from __future__ import annotations

import contextlib
import hashlib
import importlib.metadata
import importlib.util
import json
import os
import re
import shutil
import sys
import tempfile
import threading
import time
import types
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"


def _make_stdlib_hook_envelope() -> Any:
    """Pure-stdlib fallback matching the frozen `hooks/_hook_envelope.py` contract."""

    def read_stdin_json() -> dict[str, Any]:
        try:
            stdin_buf = getattr(sys.stdin, "buffer", None)
            if stdin_buf is not None:
                raw = stdin_buf.read().decode("utf-8-sig", errors="replace")
            else:
                raw = sys.stdin.read().lstrip("\ufeff")
            if not raw.strip():
                return {}
            data = json.loads(raw)
            return data if isinstance(data, dict) else {}
        except Exception:  # noqa: BLE001
            return {}

    def read_json_file(path: Path | str, default: Any = None) -> Any:
        try:
            p = Path(path)
            if not p.is_file():
                return default
            return json.loads(p.read_text(encoding="utf-8-sig", errors="replace"))
        except Exception:  # noqa: BLE001
            return default

    def safe_cid(cid: str) -> str:
        raw = str(cid or "").strip()
        if not raw:
            return ""
        cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", raw)
        cleaned = re.sub(r"\.{2,}", "_", cleaned).strip("._-")
        if not cleaned or cleaned in (".", ".."):
            return "cid_" + hashlib.sha256(raw.encode("utf-8", errors="replace")).hexdigest()[:16]
        return cleaned[:128]

    def parse_hook_event(payload: Any, default_event: str = "SessionStart") -> dict[str, Any]:
        data = payload if isinstance(payload, dict) else {}
        raw_event = str(data.get("hook_event_name") or data.get("event_type") or data.get("event") or default_event).strip()
        raw_cid = str(
            data.get("conversationId")
            or data.get("conversation_id")
            or data.get("session_id")
            or data.get("sessionId")
            or ""
        ).strip()
        raw_cwd = data.get("cwd") if isinstance(data.get("cwd"), str) else None
        raw_ws = data.get("workspacePaths") if isinstance(data.get("workspacePaths"), list) else None
        raw_artifact = data.get("artifactDirectoryPath") or data.get("artifact_dir")
        harness = str(data.get("harness") or "").strip().lower()
        if not harness:
            if "hook_event_name" in data or "session_id" in data:
                harness = "claude"
            else:
                harness = "antigravity"
        return {
            "harness": harness,
            "event_type": raw_event or default_event,
            "conversation_id": raw_cid,
            "safe_conversation_id": safe_cid(raw_cid),
            "cwd": raw_cwd,
            "workspace_paths": raw_ws,
            "artifact_dir": raw_artifact,
        }

    def format_hook_response(
        *args: Any,
        harness: str = "antigravity",
        event_type: str = "SessionStart",
        system_message: str = "",
        **kwargs: Any,
    ) -> dict[str, Any]:
        if args and not system_message and isinstance(args[0], str):
            system_message = args[0]
        if not system_message:
            return {}
        h = str(harness or "antigravity").strip().lower()
        if h in ("claude", "claude-code", "codex"):
            return {
                "hookSpecificOutput": {
                    "hookEventName": str(event_type or "SessionStart"),
                    "additionalContext": system_message,
                }
            }
        return {"injectSteps": [{"systemMessage": {"systemMessage": system_message}}]}

    def emit_response(response: dict[str, Any], *, flush: bool = True) -> None:
        sys.stdout.write(json.dumps(response if isinstance(response, dict) else {}))
        if flush:
            sys.stdout.flush()

    def atomic_write_json(path: Path | str, data: Any) -> None:
        target = Path(path)
        target.parent.mkdir(parents=True, exist_ok=True)
        tmp_path: str | None = None
        try:
            fd, tmp_path = tempfile.mkstemp(prefix=f".{target.name}.", suffix=".tmp", dir=str(target.parent))
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                json.dump(data, fh, indent=2)
                fh.write("\n")
                fh.flush()
            os.replace(tmp_path, str(target))
            tmp_path = None
        finally:
            if tmp_path is not None:
                try:
                    os.unlink(tmp_path)
                except OSError:
                    pass

    @contextlib.contextmanager
    def file_lock(lock_path: Path | str, timeout_s: float = 0.5) -> Any:
        lp = Path(lock_path)
        lp.parent.mkdir(parents=True, exist_ok=True)
        lock_fd: int | None = None
        deadline = time.monotonic() + max(0.0, float(timeout_s))
        while True:
            try:
                lock_fd = os.open(str(lp), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
                break
            except FileExistsError:
                try:
                    if time.time() - lp.stat().st_mtime > 10.0:
                        lp.unlink()
                        continue
                except OSError:
                    pass
                if time.monotonic() >= deadline:
                    break
                time.sleep(0.02)
            except OSError:
                break
        try:
            yield lock_fd is not None
        finally:
            if lock_fd is not None:
                try:
                    os.close(lock_fd)
                except OSError:
                    pass
                try:
                    lp.unlink()
                except OSError:
                    pass

    return types.SimpleNamespace(
        read_stdin_json=read_stdin_json,
        read_json_file=read_json_file,
        safe_cid=safe_cid,
        parse_hook_event=parse_hook_event,
        format_hook_response=format_hook_response,
        emit_response=emit_response,
        atomic_write_json=atomic_write_json,
        file_lock=file_lock,
    )


def _load_hook_envelope() -> Any:
    """Load sibling `hooks/_hook_envelope.py` when present, else use stdlib fallback."""
    cached = sys.modules.get("_hook_envelope")
    if cached is not None:
        return cached
    env_path = Path(__file__).resolve().parent / "_hook_envelope.py"
    if env_path.is_file():
        try:
            spec = importlib.util.spec_from_file_location("_hook_envelope", env_path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules["_hook_envelope"] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop("_hook_envelope", None)
                    raise
                return mod
        except Exception:  # noqa: BLE001
            pass
    try:
        from . import _hook_envelope as _rel_env  # type: ignore[import-not-found]

        return _rel_env
    except Exception:  # noqa: BLE001
        return _make_stdlib_hook_envelope()


_hook_envelope = _load_hook_envelope()


def _event_field(event: Any, name: str, default: Any = None) -> Any:
    val = event.get(name, default) if isinstance(event, dict) else getattr(event, name, default)
    if hasattr(val, "value"):
        return val.value
    return val


def _load_script_module(module_name: str) -> Any:
    """Load a module from `_SCRIPTS_DIR` without mutating `sys.path`."""
    cached = sys.modules.get(module_name)
    if cached is not None:
        return cached
    module_path = _SCRIPTS_DIR / f"{module_name}.py"
    spec = importlib.util.spec_from_file_location(module_name, module_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {module_name} from {module_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    try:
        spec.loader.exec_module(module)
    except Exception:
        sys.modules.pop(module_name, None)
        raise
    return module


config_loader = _load_script_module("config_loader")

_DEGRADED_ORGAN_RECORDER_LOADED = False
_DEGRADED_ORGAN_RECORDER_FN: Any = None


def _record_degraded_organ(
    organ: str,
    exc: BaseException,
    *,
    context: str = "",
    ops_dir: Path | None = None,
) -> None:
    """Record a degraded optional organ (sk_13) without writing non-JSON to stdout."""
    global _DEGRADED_ORGAN_RECORDER_LOADED, _DEGRADED_ORGAN_RECORDER_FN
    if not _DEGRADED_ORGAN_RECORDER_LOADED:
        _DEGRADED_ORGAN_RECORDER_LOADED = True
        try:
            deps_mod = sys.modules.get("fractalpus.bus_cells._deps")
            if deps_mod is None:
                import importlib

                deps_mod = importlib.import_module("fractalpus.bus_cells._deps")
            fn = getattr(deps_mod, "record_degraded_organ", None)
            if callable(fn):
                _DEGRADED_ORGAN_RECORDER_FN = fn
        except Exception:  # noqa: BLE001
            _DEGRADED_ORGAN_RECORDER_FN = None

    if callable(_DEGRADED_ORGAN_RECORDER_FN):
        try:
            _DEGRADED_ORGAN_RECORDER_FN(organ, exc, context=context, ops_dir=ops_dir)
            return
        except Exception:  # noqa: BLE001
            pass

    if os.environ.get("FRACTALPUS_QUIET_DEGRADED_ORGANS") == "1":
        return

    ctx_label = context or "session_start"
    err_type = type(exc).__name__
    err_msg = str(exc)
    try:
        sys.stderr.write(f"[degraded-organ] {organ} ({ctx_label}): {err_type}: {err_msg}\n")
    except Exception:  # noqa: BLE001
        pass

    if ops_dir is not None:
        try:
            ops_path = Path(ops_dir)
            if ops_path.is_dir():
                entry = {
                    "ts_utc": datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
                    "organ": str(organ),
                    "context": ctx_label,
                    "error_type": err_type,
                    "error": err_msg[:300],
                }
                with (ops_path / "degraded_organs.jsonl").open("a", encoding="utf-8", newline="\n") as fh:
                    fh.write(json.dumps(entry, separators=(",", ":")) + "\n")
        except Exception:  # noqa: BLE001
            pass


try:
    org_vitals = _load_script_module("org_vitals")
except Exception as _exc:  # noqa: BLE001
    _record_degraded_organ("org_vitals", _exc, context="module_load")
    org_vitals = None  # type: ignore[assignment]

MAX_CURRENT_CHARS = 4096
_BASELINE_COMMENT_RE = re.compile(r"<!--\s*fractalpus:baseline=([0-9a-fA-F]{7,40})\s*-->")
_BASELINE_MAIN_RE = re.compile(r"\bmain\s*@\s*([0-9a-fA-F]{7,40})\b")
_GUARDRAILS_HEADER_RE = re.compile(
    r"(?im)^#{1,6}\s+.*(?:guardrail|invariant|hard\s+lock|safety\s+rail).*$"
)


def parse_current_baseline_sha(body: str) -> str | None:
    """Parse baseline commit SHA from `CURRENT.md` (`<!-- fractalpus:baseline=<sha> -->` or `main @ <sha>`)."""
    m = _BASELINE_COMMENT_RE.search(body)
    if m:
        return m.group(1)
    m = _BASELINE_MAIN_RE.search(body)
    if m:
        return m.group(1)
    return None


def _resolve_git_dir(ws_root: Path) -> Path | None:
    """Resolve the `.git` directory for `ws_root` (supports normal repos and linked worktrees)."""
    dot_git = ws_root / ".git"
    if dot_git.is_dir():
        return dot_git
    if dot_git.is_file():
        try:
            text = dot_git.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            return None
        if text.startswith("gitdir:"):
            raw = text[len("gitdir:") :].strip()
            git_dir = Path(raw)
            if not git_dir.is_absolute():
                git_dir = (ws_root / git_dir).resolve()
            return git_dir if git_dir.is_dir() else None
    return None


def _read_git_head_log(ws_root: Path) -> list[tuple[str, str]]:
    """Return `(sha, message)` entries from `.git/logs/HEAD` in oldest-to-newest order (pure Python)."""
    git_dir = _resolve_git_dir(ws_root)
    if git_dir is None:
        return []
    candidates = [git_dir / "logs" / "HEAD"]
    commondir_file = git_dir / "commondir"
    if commondir_file.is_file():
        try:
            rel = commondir_file.read_text(encoding="utf-8", errors="replace").strip()
            common_dir = (git_dir / rel).resolve() if rel else None
            if common_dir is not None:
                candidates.append(common_dir / "logs" / "HEAD")
        except OSError:
            pass
    log_path = next((p for p in candidates if p.is_file()), None)
    if log_path is None:
        return []
    try:
        lines = log_path.read_text(encoding="utf-8", errors="replace").splitlines()
    except OSError:
        return []
    entries: list[tuple[str, str]] = []
    for line in lines:
        if "\t" not in line:
            continue
        meta, msg = line.split("\t", 1)
        parts = meta.split()
        if len(parts) < 2:
            continue
        new_sha = parts[1]
        if not new_sha or set(new_sha) == {"0"}:
            continue
        # Strip leading reflog prefix like "commit: " / "commit (initial): "
        if ": " in msg:
            msg = msg.split(": ", 1)[1]
        entries.append((new_sha, msg.strip()))
    return entries


def _get_current_staleness_banner(ws_root: Path, body: str) -> str:
    """Return a staleness banner when `CURRENT.md`'s baseline SHA lags `HEAD`, else empty string.

    Uses pure-Python `.git/logs/HEAD` parsing (zero subprocess/network imports).
    """
    baseline = parse_current_baseline_sha(body)
    if not baseline:
        return ""
    baseline_lc = baseline.lower()
    entries = _read_git_head_log(ws_root)
    if not entries:
        return ""
    behind = 0
    found = False
    for sha, _msg in reversed(entries):
        if sha.lower().startswith(baseline_lc):
            found = True
            break
        behind += 1
    if not found or behind <= 0:
        return ""
    recent_lines = [f"{sha[:7]} {msg}" for sha, msg in reversed(entries[-5:])]
    banner = f"[STALE: {behind} commits behind HEAD]"
    if recent_lines:
        banner = f"{banner}\n" + "\n".join(recent_lines)
    return banner


def _split_guardrails_section(body: str) -> tuple[str, str]:
    """Split bottom guardrails section (if present) from the main `CURRENT.md` body."""
    matches = list(_GUARDRAILS_HEADER_RE.finditer(body))
    if not matches:
        return body, ""
    last = matches[-1]
    return body[: last.start()].rstrip(), body[last.start() :].strip()


def _truncate_at_boundary(text: str, limit: int) -> str:
    """Truncate `text` to at most `limit` chars on a section or newline boundary (never mid-word)."""
    if limit <= 0:
        return ""
    if len(text) <= limit:
        return text
    window = text[:limit]
    # Prefer cutting at a markdown section boundary (`\n#` or `\n##`).
    section_idx = max(window.rfind("\n## "), window.rfind("\n# "))
    if section_idx > 0:
        return window[:section_idx].rstrip()
    # Next prefer a newline boundary.
    nl_idx = window.rfind("\n")
    if nl_idx > 0:
        return window[:nl_idx].rstrip()
    # Single-line fallback: cut on whitespace so we never slice mid-word.
    ws_idx = window.rfind(" ")
    if ws_idx > 0:
        return window[:ws_idx].rstrip()
    return window.rstrip()


def _truncate_current_md(body: str, max_chars: int, filename: str) -> str:
    """Truncate `CURRENT.md` cleanly at newline/section boundaries while preserving bottom guardrails."""
    if len(body) <= max_chars:
        return body
    marker = f"\n...[truncated at {max_chars} chars; read `{filename}` directly]"
    main_part, guardrails = _split_guardrails_section(body)
    if guardrails:
        # Reserve space for the preserved guardrails section + marker.
        reserved = len(marker) + len(guardrails) + 2
        if reserved < max_chars:
            head_budget = max_chars - reserved
            head = _truncate_at_boundary(main_part, head_budget)
            return f"{head}{marker}\n\n{guardrails}"
        # Guardrails alone are large: truncate main minimally and keep as much of guardrails as fits.
        guardrails_budget = max(0, max_chars - len(marker))
        return f"{_truncate_at_boundary(guardrails, guardrails_budget)}{marker}"
    head = _truncate_at_boundary(body, max_chars)
    return f"{head}{marker}"
PORTFOLIO_CACHE_SCHEMA = "mega_epic_portfolio.v1"
BOARD_AUDIT_CACHE_SCHEMA = "board_audit_cache.v1"
PORTFOLIO_CACHE_REFRESH_SEC = 1800
PORTFOLIO_CACHE_STALE_SEC = 3600
PORTFOLIO_REFRESH_TIMEOUT_SEC = 2.5
PORTFOLIO_GH_LIMIT = 200
MAX_PORTFOLIO_DIGEST_CHARS = 1200
MATURITY_LADDER = (
    "PROPOSED -> IMPLEMENTED -> UNIT_VERIFIED -> INTEGRATION_VERIFIED -> "
    "LIVE_VERIFIED -> ADOPTED -> MEASURED_BENEFIT"
)
_SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_AUTONOMIC_REFLEX = (
    "Autonomic Fractalpus Reflex: (1) L0->L1->L2->worker via `fractalpus bus` — zero native `/swarm` or direct code edits at L0/L1; "
    "(2) offload ops/bookkeeping to `chief_of_staff`; (3) run `/research-plan` before non-trivial builds; "
    "(4) live-sync GitHub Issues (`fractalpus board`); (5) update docs in every code PR; "
    "(6) use compounding engines (symbol_guard, telemetry/graveyard, BudgetLedger, CUL, Fractalpus)."
)
_COMPOUNDING_HEARTBEAT = (
    "[COMPOUNDING ACTIVE] symbol_guard | dogfood_telemetry/graveyard scars | BudgetLedger | CUL visual-qa | Fractalpus Org OS"
)


def _read_board_audit_cache(ws_root: Path) -> dict[str, Any] | None:
    """Read `<ws_root>/.ops/board_audit_cache.json` using pure stdlib; return dict or None."""
    cache_path = Path(ws_root) / ".ops" / "board_audit_cache.json"
    try:
        if not cache_path.is_file():
            return None
        data = json.loads(cache_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("board_audit_cache", exc, context="read_cache", ops_dir=Path(ws_root) / ".ops")
        return None
    return data if isinstance(data, dict) else None


def format_board_audit_digest(cache: dict[str, Any] | None) -> str:
    """Format a concise single-line board drift banner from cached audit counts, or empty string."""
    if not isinstance(cache, dict):
        return ""
    try:
        stale_in_progress = int(cache.get("stale_in_progress") or 0)
        starved_mega_epics = int(cache.get("starved_mega_epics") or 0)
        total_findings = int(cache.get("total_findings") or 0)
    except (TypeError, ValueError):
        return ""
    if stale_in_progress <= 0 and starved_mega_epics <= 0 and total_findings <= 0:
        return ""
    return (
        f"[BOARD DRIFT] stale_in_progress={stale_in_progress} "
        f"starved_mega_epics={starved_mega_epics} total={total_findings} "
        "(run: python scripts/org_vitals.py --check-board)"
    )


def build_compounding_heartbeat() -> str:
    """Return compact single-line compounding heartbeat (<= 220 chars) naming all 5 engines."""
    return _COMPOUNDING_HEARTBEAT


def build_triad_readiness_hint() -> str:
    """Return 1-line cached 4-System Yin-Yang readiness hint (<0.2ms, zero network calls)."""
    has_key = bool(os.environ.get("OPENROUTER_API_KEY", "").strip())
    if not has_key:
        try:
            has_key = (Path.home() / ".fractalpus" / "secrets.json").is_file()
        except OSError:
            has_key = False
    if has_key:
        return "Triad: Blood S0 | Jev S1 | DeepSeek V4.1-1214 S2 (ready)"
    return "Triad: Blood S0 | Jev S1 | DeepSeek V4.1-1214 S2 (set OPENROUTER_API_KEY to unlock $0.02/1M embedded S2)"


_AUTONOMIC_BOOTSTRAP_MOD: Any = None


def _load_autonomic_bootstrap() -> Any:
    """Load `fractalpus.cul.autonomic_bootstrap` without mutating `sys.path`."""
    global _AUTONOMIC_BOOTSTRAP_MOD
    if _AUTONOMIC_BOOTSTRAP_MOD is not None:
        return _AUTONOMIC_BOOTSTRAP_MOD

    existing_pkg = sys.modules.get("fractalpus.cul.autonomic_bootstrap")
    if existing_pkg is not None:
        _AUTONOMIC_BOOTSTRAP_MOD = existing_pkg
        return existing_pkg

    mod_name = "_gh4_autonomic_bootstrap"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        _AUTONOMIC_BOOTSTRAP_MOD = existing
        return existing

    mod_path = Path(__file__).resolve().parent.parent / "fractalpus" / "cul" / "autonomic_bootstrap.py"
    if mod_path.is_file():
        try:
            spec = importlib.util.spec_from_file_location(mod_name, mod_path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(mod_name, None)
                    raise
                _AUTONOMIC_BOOTSTRAP_MOD = mod
                return mod
        except Exception:  # noqa: BLE001
            pass

    try:
        from fractalpus.cul import autonomic_bootstrap as _mod

        _AUTONOMIC_BOOTSTRAP_MOD = _mod
        return _mod
    except Exception:  # noqa: BLE001
        return None


def build_ghost_hands_readiness_hint(ws_root: Path | None) -> str:
    """Return compact Ghost Hands readiness hint (<15ms, cached, no socket probe) or empty string."""
    if ws_root is None:
        return ""
    mod = _load_autonomic_bootstrap()
    if mod is None:
        return ""
    try:
        res = mod.format_ghost_hands_hint(ws_root, use_cache=True, probe_cdp_socket=False)
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("ghost_hands_bootstrap", exc, context="readiness_hint", ops_dir=Path(ws_root) / ".ops")
        return ""
    return str(res or "").strip()


_PORTAL_COMPOSER_MOD: Any = None


def _load_portal_composer() -> Any:
    """Lazy-load `fractalpus.portal_composer` without mutating `sys.path`."""
    global _PORTAL_COMPOSER_MOD
    if _PORTAL_COMPOSER_MOD is not None:
        return _PORTAL_COMPOSER_MOD

    existing_pkg = sys.modules.get("fractalpus.portal_composer")
    if existing_pkg is not None:
        _PORTAL_COMPOSER_MOD = existing_pkg
        return existing_pkg

    mod_name = "_fractalpus_portal_composer"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        _PORTAL_COMPOSER_MOD = existing
        return existing

    mod_path = Path(__file__).resolve().parent.parent / "fractalpus" / "portal_composer.py"
    if mod_path.is_file():
        try:
            spec = importlib.util.spec_from_file_location(mod_name, mod_path)
            if spec is not None and spec.loader is not None:
                mod = importlib.util.module_from_spec(spec)
                sys.modules[mod_name] = mod
                try:
                    spec.loader.exec_module(mod)
                except Exception:
                    sys.modules.pop(mod_name, None)
                    raise
                _PORTAL_COMPOSER_MOD = mod
                return mod
        except Exception:  # noqa: BLE001
            pass

    try:
        from fractalpus import portal_composer as _mod

        _PORTAL_COMPOSER_MOD = _mod
        return _mod
    except Exception:  # noqa: BLE001
        return None


def build_portal_skill_reflex_hint(ws_root: Path | None, task_context: str = "") -> str:
    """Return a concise 1-line `[PORTAL-REFLEX]` hint (<15ms, zero network/subprocess) or `""`."""
    if ws_root is None:
        return ""
    mod = _load_portal_composer()
    if mod is None:
        return ""
    fn = getattr(mod, "select_autonomic_skill_reflexes", None)
    if not callable(fn):
        return ""
    try:
        capsule = fn(
            repo_root=ws_root,
            task_context=task_context,
            evaluator=None,
            max_skills=2,
            max_combos=1,
            max_chars=240,
        )
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("portal_composer", exc, context="skill_reflex", ops_dir=Path(ws_root) / ".ops")
        return ""
    skills = getattr(capsule, "active_skills", ()) or ()
    if not skills:
        return ""
    skill_ids = ",".join(str(getattr(s, "skill_id", "")).strip() for s in skills[:2] if getattr(s, "skill_id", ""))
    if not skill_ids:
        return ""
    reason = " ".join(str(getattr(skills[0], "trigger_reason", "") or "").split())
    line = f"[PORTAL-REFLEX] {skill_ids}: {reason}" if reason else f"[PORTAL-REFLEX] {skill_ids}"
    return line[:220]


_HIPPORAG_SCAR_FILES = (
    "graveyard_scars_index.json",
    "graveyard.jsonl",
    "causal_memory.jsonl",
    "causal_graveyard.json",
    "blackboard_g1.json",
)
_PARETO_RECEIPT_FILES = (
    "routing_ledger.jsonl",
    "tier_outcomes.jsonl",
    "role_outcomes.jsonl",
    "jev_receipts.jsonl",
    "budget_ledger.db",
)


_HIPPORAG_LAST_INVOKED = False
_PARETO_LAST_INVOKED = False


def build_hipporag_preflight_hint(
    ws_root: Path | None,
    *,
    task_context: str = "",
    max_chars: int = 450,
    budget_ms: float = 150.0,
) -> str:
    """Return compact bounded HippoRAG-2 PPR pre-flight scar/clue block (<200ms, zero subprocess)."""
    global _HIPPORAG_LAST_INVOKED
    _HIPPORAG_LAST_INVOKED = False
    if ws_root is None or max_chars <= 0 or budget_ms <= 0.0:
        return ""
    ops_dir = Path(ws_root) / ".ops"
    if not ops_dir.is_dir():
        return ""
    has_any = any((ops_dir / name).is_file() for name in _HIPPORAG_SCAR_FILES) or (
        ops_dir / "research" / "prior_art_pyramid.jsonl"
    ).is_file()
    if not has_any:
        return ""
    try:
        from fractalpus.rsi.consult import consult_context

        _HIPPORAG_LAST_INVOKED = True
        res = consult_context(
            repo_root=ws_root,
            ops_dir=ops_dir,
            slot="session_start",
            brief_text=str(task_context or "")[:1000],
            max_chars=max_chars,
            budget_ms=min(float(budget_ms), 180.0),
            use_cache=True,
            include_scars=True,
        )
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("hipporag_scars", exc, context="session_start_preflight", ops_dir=ops_dir)
        return ""

    if not isinstance(res, dict):
        return ""
    sections = res.get("sections")
    scars_text = str(sections.get("scars") or "").strip() if isinstance(sections, dict) else ""
    if not scars_text:
        return ""
    # Strip markdown heading if present and wrap under compact [HIPPORAG-2 SCARS] tag
    lines = [ln.strip() for ln in scars_text.splitlines() if ln.strip() and not ln.strip().startswith("###")]
    if not lines:
        return ""
    block = "[HIPPORAG-2 SCARS]\n" + "\n".join(lines)
    if len(block) > max_chars:
        block = block[: max(0, max_chars - 3)].rstrip() + "..."
    return block


def build_pareto_radar_hint(ws_root: Path | None, *, budget_ms: float = 50.0) -> str:
    """Return compact 1-line `[PARETO-RADAR]` summary when telemetry receipts exist (<50ms, zero subprocess)."""
    global _PARETO_LAST_INVOKED
    _PARETO_LAST_INVOKED = False
    if ws_root is None or budget_ms <= 0.0:
        return ""
    ops_dir = Path(ws_root) / ".ops"
    if not ops_dir.is_dir():
        return ""
    has_receipts = any((ops_dir / name).is_file() for name in _PARETO_RECEIPT_FILES) or (
        ops_dir / "specialization" / "role_outcomes.jsonl"
    ).is_file()
    if not has_receipts:
        return ""
    try:
        from fractalpus.vitals.pareto_radar import CANONICAL_GEARS, compute_pareto_radar

        _PARETO_LAST_INVOKED = True
        report = compute_pareto_radar(repo_root=ws_root, ops_dir=ops_dir)
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("pareto_radar", exc, context="session_start_vitals", ops_dir=ops_dir)
        return ""
    if not isinstance(report, dict) or report.get("cold_start"):
        return ""

    parts: list[str] = []
    per_gear = report.get("per_gear")
    if isinstance(per_gear, dict):
        frontier = [
            g
            for g in CANONICAL_GEARS
            if isinstance(per_gear.get(g), dict) and per_gear[g].get("pareto_frontier")
        ]
        if frontier:
            parts.append(f"frontier={','.join(frontier)}")
    routing = report.get("routing_summary")
    if isinstance(routing, dict):
        dec = int(routing.get("total_decisions") or 0)
        if dec > 0:
            parts.append(f"routing={dec}")
    jev = report.get("jev_telemetry")
    if isinstance(jev, dict):
        calls = int(jev.get("call_count") or 0)
        if calls > 0:
            j_cost = float(jev.get("total_cost_usd") or 0.0)
            parts.append(f"jev={calls}(${j_cost:.4f})")
    budget = report.get("budget_summary")
    if isinstance(budget, dict):
        spent = float(budget.get("total_spent_usd") or 0.0)
        if spent > 0.0 or int(budget.get("committed_reservations") or 0) > 0:
            parts.append(f"spent=${spent:.4f}")
    if not parts:
        return ""
    line = "[PARETO-RADAR] " + " | ".join(parts)
    return line[:220]


_ARRIVAL_TABLETS_CACHE_MAX_FILE_BYTES = 16 * 1024
_RSI_SCORECARD_CACHE_MAX_FILE_BYTES = 32 * 1024


def _read_arrival_tablets_cache(
    ops_dir: Path,
    *,
    max_bytes: int = 4096,
    max_chars: int = 480,
) -> list[str] | None:
    """Read cached C5 Arrival Tablets alerts from ``.ops/arrival_tablets_cache.json`` (<2ms, pure stdlib).

    Returns ``None`` when cache is missing, oversized, or malformed (so callers may
    fall back to bounded live scan), or a list of bounded alert lines (possibly empty
    when all cached tablets are CONFIRMED).
    """
    cache_path = ops_dir / "arrival_tablets_cache.json"
    if not cache_path.is_file():
        return None
    try:
        if cache_path.stat().st_size > _ARRIVAL_TABLETS_CACHE_MAX_FILE_BYTES:
            return None
        raw = json.loads(cache_path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(raw, dict):
        return None
    has_recognized_schema = any(k in raw for k in ("diffs", "alerts", "lines", "banner"))
    if not has_recognized_schema:
        return None

    lines: list[str] = []
    diffs = raw.get("diffs")
    if isinstance(diffs, list):
        for diff in diffs:
            if not isinstance(diff, dict):
                continue
            verdict = str(diff.get("verdict") or "").strip()
            if not verdict or verdict == "CONFIRMED":
                continue
            tid = str(diff.get("tablet_id") or "unknown").strip()
            assumption = " ".join(str(diff.get("falsifies_assumption") or "").split())
            lines.append(f"[EPISTEMIC-TABLET] {tid} ({verdict}): {assumption}"[:200])

    if not lines:
        for key in ("alerts", "lines"):
            items = raw.get(key)
            if isinstance(items, list):
                for item in items:
                    text = " ".join(str(item or "").split())
                    if text:
                        lines.append(text[:200])
                if lines:
                    break

    if not lines:
        banner = raw.get("banner")
        if isinstance(banner, str) and banner.strip():
            lines.append(" ".join(banner.split())[:max_chars])

    bounded: list[str] = []
    used_chars = 0
    used_bytes = 0
    for line in lines:
        sep_chars = 1 if bounded else 0
        line_bytes = len(line.encode("utf-8"))
        if used_chars + sep_chars + len(line) > max_chars:
            rem = max_chars - used_chars - sep_chars
            if rem > 16:
                clipped = line[: rem - 3].rstrip() + "..."
                if used_bytes + sep_chars + len(clipped.encode("utf-8")) <= max_bytes:
                    bounded.append(clipped)
            break
        if used_bytes + sep_chars + line_bytes > max_bytes:
            break
        bounded.append(line)
        used_chars += sep_chars + len(line)
        used_bytes += sep_chars + line_bytes
    return bounded


def write_arrival_tablets_cache(
    ws_root: Path | str,
    report: Any = None,
) -> Path:
    """Atomically write ``.ops/arrival_tablets_cache.json`` from a tablet report or live run."""
    root = Path(ws_root)
    cache_path = root / ".ops" / "arrival_tablets_cache.json"
    if report is None:
        from fractalpus.epistemic.arrival_tablets import run_arrival_tablets

        report = run_arrival_tablets(root)
    if hasattr(report, "to_dict") and callable(report.to_dict):
        payload = report.to_dict()
    elif isinstance(report, dict):
        payload = dict(report)
    else:
        payload = {"alerts": [str(report)]}
    _hook_envelope.atomic_write_json(cache_path, payload)
    return cache_path


def _fmt_scorecard_pct(val: Any) -> str:
    if isinstance(val, bool) or val is None:
        return "n/a"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "n/a"
    if num != num:  # NaN
        return "n/a"
    return f"{round(num * 100.0)}%"


def _fmt_scorecard_min(val: Any) -> str:
    if isinstance(val, bool) or val is None:
        return "n/a"
    try:
        num = float(val)
    except (TypeError, ValueError):
        return "n/a"
    if num != num:
        return "n/a"
    if num.is_integer():
        return f"{int(num)}m"
    return f"{num:.1f}m"


def build_rsi_scorecard_banner(
    ws_root: Path | None,
    *,
    max_chars: int = 320,
) -> str:
    """Read ``.ops/rsi/latest_wave_scorecard.json`` (<2ms, pure stdlib) and format <=320-char banner."""
    if ws_root is None or max_chars <= 0:
        return ""
    sc_path = Path(ws_root) / ".ops" / "rsi" / "latest_wave_scorecard.json"
    if not sc_path.is_file():
        return ""
    try:
        if sc_path.stat().st_size > _RSI_SCORECARD_CACHE_MAX_FILE_BYTES:
            return ""
        data = json.loads(sc_path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(data, dict):
        return ""

    wave_id = str(data.get("wave_id") or "wave").strip() or "wave"
    pass1 = _fmt_scorecard_pct(data.get("pass1_astra_pass_rate"))
    merge_p50 = _fmt_scorecard_min(data.get("median_pr_open_to_merge_min"))
    organ_eff = _fmt_scorecard_pct(data.get("organ_effective_ratio"))
    raw_live = data.get("live_effective_organs_count")
    live_n = int(raw_live) if isinstance(raw_live, int) and not isinstance(raw_live, bool) else 0
    upgrade_lag = _fmt_scorecard_min(data.get("host_self_upgrade_lag_min"))
    raw_fp = data.get("autonomous_reap_false_positive_count")
    false_reaps = int(raw_fp) if isinstance(raw_fp, int) and not isinstance(raw_fp, bool) else 0
    zero_share = _fmt_scorecard_pct(data.get("zero_dollar_smartscript_share"))

    base = (
        f"[RSI-SCORECARD {wave_id}] "
        f"pass1_astra={pass1} | "
        f"pr_merge_p50={merge_p50} | "
        f"organ_eff={organ_eff}({live_n} live) | "
        f"upgrade_lag={upgrade_lag} | "
        f"false_reaps={false_reaps} | "
        f"$0_share={zero_share}"
    )
    autophagy = data.get("autophagy_due")
    if isinstance(autophagy, list):
        names = [str(x).strip() for x in autophagy if str(x).strip()]
        if names:
            suffix = f" | autophagy_due=[{','.join(names[:4])}]"
            if len(base) + len(suffix) <= max_chars:
                base += suffix
    if len(base) > max_chars:
        if max_chars <= 3:
            return base[:max_chars]
        return base[: max_chars - 3].rstrip() + "..."
    return base


def build_epistemic_turn0_hint(
    ws_root: Path | None,
    *,
    budget_ms: float = 5.0,
    max_chars: int = 480,
    lane_context: dict[str, Any] | None = None,
    scan_tablets: bool = False,
) -> str:
    """Wait at most the hint budget for optional Turn-0 alerts.

    Cache-first: reads ``.ops/arrival_tablets_cache.json`` in <2ms via pure stdlib.
    Falls back to bounded live tablet scan only when cache is absent and budget allows.
    A slow optional reader must never hold up exit.
    """
    deadline = time.perf_counter() + budget_ms / 1000
    if ws_root is None or budget_ms <= 0.0 or max_chars <= 0:
        return ""
    if os.environ.get("FRACTALPUS_DISABLE_EPISTEMIC_HINT") == "1":
        return ""
    ops_dir = Path(ws_root) / ".ops"
    radar_path = ops_dir / "capability_radar.jsonl"
    cache_path = ops_dir / "arrival_tablets_cache.json"

    # Fast synchronous path: when arrival_tablets_cache.json exists (<=16KB) and radar is absent,
    # read and parse directly on the main thread (zero threading.Thread spawn) in <1ms.
    has_radar = radar_path.is_file()
    if not has_radar:
        try:
            cache_stat = cache_path.stat()
            cache_ok_size = cache_stat.st_size <= _ARRIVAL_TABLETS_CACHE_MAX_FILE_BYTES
        except OSError:
            cache_ok_size = False
        if cache_ok_size:
            cached_lines = _read_arrival_tablets_cache(ops_dir, max_bytes=4096, max_chars=max_chars)
            if cached_lines is not None:
                if not cached_lines:
                    return ""
                block = "\n".join(cached_lines)
                if len(block) > max_chars:
                    block = block[: max(0, max_chars - 3)].rstrip() + "..."
                return block
        if not scan_tablets:
            return ""

    hint = ""

    def collect() -> None:
        nonlocal hint
        try:
            hint = _collect_epistemic_hint(
                ops_dir, radar_path, lane_context, scan_tablets, deadline, max_chars
            )
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("epistemic_turn0_hint", exc, context="turn0_hint", ops_dir=ops_dir)

    # Reserve a millisecond for scheduling and returning to the hook.
    if time.perf_counter() >= deadline - 0.001:
        return ""
    worker = threading.Thread(target=collect, daemon=True)
    try:
        worker.start()
    except RuntimeError:
        return ""
    # Windows timed thread joins can round a 4ms wait up to a ~16ms tick.
    # Python's high-resolution sleep keeps these brief checks sub-millisecond.
    while worker.is_alive():
        remaining = deadline - time.perf_counter() - 0.001
        if remaining <= 0:
            return ""
        time.sleep(min(remaining, 0.00025))
    return hint if time.perf_counter() < deadline else ""


def _collect_epistemic_hint(
    ops_dir: Path,
    radar_path: Path,
    lane_context: dict[str, Any] | None,
    scan_tablets: bool,
    deadline: float,
    max_chars: int,
) -> str:
    lines: list[str] = []
    cached_lines = _read_arrival_tablets_cache(ops_dir, max_bytes=4096, max_chars=max_chars)
    if cached_lines is not None:
        lines.extend(cached_lines)
    elif scan_tablets and time.perf_counter() < deadline:
        ws_root = ops_dir.parent
        # 1. C5 Arrival Tablets — bounded fast fallback only when cache is absent.
        try:
            from fractalpus.epistemic.arrival_tablets import run_arrival_tablets
        except ImportError:
            run_arrival_tablets = None  # type: ignore[assignment]

        if callable(run_arrival_tablets):
            try:
                is_fractalpus_repo = (Path(ws_root) / "fractalpus" / "smartscripts").is_dir() or (
                    Path(ws_root) / "fractalpus" / "epistemic"
                ).is_dir()
                report = run_arrival_tablets(ws_root)
                if getattr(report, "checked", 0) > 0:
                    for diff in getattr(report, "diffs", ()):
                        verdict = str(getattr(diff, "verdict", ""))
                        if verdict and verdict != "CONFIRMED":
                            evidence = getattr(diff, "evidence", ()) or ()
                            if (
                                not is_fractalpus_repo
                                and verdict == "BLOCKED_P0"
                                and evidence
                                and all(
                                    "Cannot inspect source:" in str(e)
                                    and "No such file or directory" in str(e)
                                    for e in evidence
                                )
                            ):
                                continue
                            tid = str(getattr(diff, "tablet_id", "unknown"))
                            assumption = " ".join(str(getattr(diff, "falsifies_assumption", "")).split())
                            lines.append(f"[EPISTEMIC-TABLET] {tid} ({verdict}): {assumption}"[:200])
            except Exception as exc:  # noqa: BLE001
                _record_degraded_organ("epistemic_arrival_tablets", exc, context="turn0_hint", ops_dir=ops_dir)

    if time.perf_counter() < deadline and radar_path.is_file():
        # Radar construction also reads the consequence ledger. Skip oversized
        # inputs before any parser can occupy the GIL past the deadline.
        for name in (
            "active_lane.json",
            "capability_radar.jsonl",
            "capability_radar_consequences.jsonl",
            "reopen_triggers.jsonl",
        ):
            try:
                if (ops_dir / name).stat().st_size > 16 * 1024:
                    return "\n".join(lines)[:max_chars]
            except FileNotFoundError:
                continue
        if time.perf_counter() >= deadline:
            return "\n".join(lines)[:max_chars]
        lane_data = lane_context
        if lane_data is None:
            lane_file = ops_dir / "active_lane.json"
            if lane_file.is_file():
                try:
                    raw_lane = json.loads(lane_file.read_text(encoding="utf-8-sig"))
                    if isinstance(raw_lane, dict):
                        lane_data = raw_lane
                except Exception:  # noqa: BLE001
                    lane_data = None

        if isinstance(lane_data, dict):
            try:
                from fractalpus.epistemic.capability_radar import (
                    ActiveLaneContext,
                    CapabilityRadar,
                )
            except ImportError:
                CapabilityRadar = None  # type: ignore[assignment,misc]
                ActiveLaneContext = None  # type: ignore[assignment,misc]

            if CapabilityRadar is not None and ActiveLaneContext is not None:
                try:
                    reopen_registry = None
                    reopen_path = ops_dir / "reopen_triggers.jsonl"
                    if reopen_path.is_file():
                        try:
                            from fractalpus.epistemic.reopen_triggers import (
                                ReopenTriggerRegistry,
                            )

                            reopen_registry = ReopenTriggerRegistry(reopen_path)
                        except ImportError:
                            reopen_registry = None

                    radar = CapabilityRadar(radar_path)
                    lane = ActiveLaneContext(
                        lane_id=str(lane_data.get("lane_id") or "turn0"),
                        open_files=tuple(str(x) for x in (lane_data.get("open_files") or ())),
                        open_domains=tuple(str(x) for x in (lane_data.get("open_domains") or ())),
                        abstraction_tags=tuple(
                            str(x) for x in (lane_data.get("abstraction_tags") or ())
                        ),
                        open_decision_ids=tuple(
                            str(x) for x in (lane_data.get("open_decision_ids") or ())
                        ),
                        active_implementations=tuple(
                            str(x) for x in (lane_data.get("active_implementations") or ())
                        ),
                    )
                    pings, _ = radar.match_lane(lane, reopen_registry=reopen_registry)
                    for ping in pings[:3]:
                        one_line = " ".join(str(getattr(ping, "one_line_ping", "")).split())
                        if one_line:
                            lines.append(f"[EPISTEMIC-RADAR] {one_line}"[:220])
                except Exception as exc:  # noqa: BLE001
                    _record_degraded_organ(
                        "epistemic_capability_radar", exc, context="turn0_hint", ops_dir=ops_dir
                    )

    if not lines:
        return ""
    block = "\n".join(lines)
    if len(block) > max_chars:
        block = block[: max(0, max_chars - 3)].rstrip() + "..."
    return block


def build_autopilot_readiness_hint(ws_root: Path | None) -> str:
    """Read `.ops/autopilot_daemon.json` if present (<2ms, pure stdlib, fail-open)."""
    if ws_root is None:
        return ""
    ops_dir = Path(ws_root) / ".ops"
    daemon_path = ops_dir / "autopilot_daemon.json"
    if not daemon_path.is_file():
        return ""
    try:
        raw = json.loads(daemon_path.read_text(encoding="utf-8-sig"))
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("autopilot_daemon", exc, context="read_status", ops_dir=ops_dir)
        return ""
    if not isinstance(raw, dict):
        return ""
    status = str(raw.get("status") or raw.get("state") or "ready").strip()
    tokens = [f"status={status}"]
    pid = raw.get("pid")
    if isinstance(pid, int) and not isinstance(pid, bool) and pid > 0:
        tokens.append(f"pid={pid}")
    mode = str(raw.get("mode") or raw.get("gear") or "").strip()
    if mode:
        tokens.append(f"mode={mode}")
    wave = str(raw.get("wave_id") or raw.get("wave") or "").strip()
    if wave:
        tokens.append(f"wave={wave}")
    line = "[AUTOPILOT] " + " ".join(tokens)
    return line[:140]


def _parse_semver(raw: Any) -> tuple[int, int, int, tuple[str, ...]] | None:
    """Parse strict SemVer 2.0.0 `MAJOR.MINOR.PATCH[-PRERELEASE][+BUILD]`; ignore build metadata."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    m = _SEMVER_RE.match(text)
    if m is None:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre_raw = m.group(4)
    prerelease = tuple(pre_raw.split(".")) if pre_raw is not None else ()
    return (major, minor, patch, prerelease)


def _compare_semver(
    a: tuple[int, int, int, tuple[str, ...]],
    b: tuple[int, int, int, tuple[str, ...]],
) -> int:
    """Compare two parsed SemVer 2.0.0 tuples; return -1, 0, or 1."""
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
    for id_a, id_b in zip(pre_a, pre_b):
        if id_a == id_b:
            continue
        a_num = id_a.isascii() and id_a.isdigit()
        b_num = id_b.isascii() and id_b.isdigit()
        if a_num and b_num:
            ia, ib = int(id_a), int(id_b)
            return -1 if ia < ib else 1
        if a_num != b_num:
            return -1 if a_num else 1
        return -1 if id_a < id_b else 1
    if len(pre_a) < len(pre_b):
        return -1
    if len(pre_a) > len(pre_b):
        return 1
    return 0


def _format_semver(parsed: tuple[int, int, int, tuple[str, ...]]) -> str:
    base = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
    if parsed[3]:
        return f"{base}-{'.'.join(parsed[3])}"
    return base


def read_cached_update_banner(ws_root: Path, *, plugin_root: Path | None = None) -> str:
    """Read `<ws_root>/.ops/fractalpus.lock.json` offline and return update banner or empty string."""
    lock_path = Path(ws_root) / ".ops" / "fractalpus.lock.json"
    try:
        if not lock_path.is_file():
            return ""
        data = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""

    latest_parsed = _parse_semver(data.get("latest_version"))
    if latest_parsed is None:
        return ""

    if "installed_version" in data and data.get("installed_version") not in (None, ""):
        installed_raw = data.get("installed_version")
    elif "version" in data and data.get("version") not in (None, ""):
        installed_raw = data.get("version")
    elif plugin_root is not None:
        plugin_json = Path(plugin_root) / "plugin.json"
        try:
            if not plugin_json.is_file():
                return ""
            p_data = json.loads(plugin_json.read_text(encoding="utf-8-sig"))
            installed_raw = p_data.get("version") if isinstance(p_data, dict) else None
        except Exception:
            return ""
    else:
        return ""

    installed_parsed = _parse_semver(installed_raw)
    if installed_parsed is None:
        return ""
    if _compare_semver(latest_parsed, installed_parsed) > 0:
        return f"[FRACTALPUS UPDATE AVAILABLE: {_format_semver(installed_parsed)} -> {_format_semver(latest_parsed)}]"
    return ""


_CLOSED_BACKLOG_STATES: frozenset[str] = frozenset({
    "closed",
    "done",
    "resolved",
    "merged",
    "completed",
    "cancelled",
    "canceled",
    "retired",
})
_PRIORITY_RANK: dict[str, int] = {"p0": 0, "critical": 0, "p1": 1, "high": 1, "p2": 2, "medium": 2, "p3": 3, "low": 3}
_PARITY_CACHE_CANDIDATES: tuple[tuple[str, ...], ...] = (
    ("parity_cache.json",),
    ("host_parity.json",),
    ("cache", "parity.json"),
    ("vitals_cache.json",),
)
_SCAR_RULE_CANDIDATES: tuple[tuple[str, ...], ...] = (
    ("rsi", "compiled_scar_rules.json"),
    ("compiled_scar_rules.json",),
)


def _clamp_line(text: str, limit: int) -> str:
    clean = " ".join(str(text or "").split())
    if limit <= 0:
        return ""
    if len(clean) <= limit:
        return clean
    if limit <= 3:
        return clean[:limit]
    return clean[: limit - 3].rstrip() + "..."


def _read_json_stdlib(path: Path) -> Any:
    try:
        if not path.is_file():
            return None
        return json.loads(path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return None


def read_latest_shift_capsule_hint(ws_root: Path, *, max_chars: int = 340) -> str:
    """Read newest valid `ShiftCapsuleV1` using pure stdlib (<2ms, fail-open)."""
    ops_dir = Path(ws_root) / ".ops"
    if not ops_dir.is_dir() or max_chars <= 0:
        return ""
    candidates: list[tuple[int, Path]] = []
    direct = ops_dir / "shift_capsule.json"
    try:
        if direct.is_file():
            candidates.append((direct.stat().st_mtime_ns, direct))
    except OSError:
        pass
    capsules_dir = ops_dir / "capsules"
    try:
        if capsules_dir.is_dir():
            with os.scandir(capsules_dir) as it:
                for entry in it:
                    if not entry.name.endswith(".json"):
                        continue
                    try:
                        if entry.is_file():
                            candidates.append((entry.stat().st_mtime_ns, Path(entry.path)))
                    except OSError:
                        continue
    except OSError:
        pass
    if not candidates:
        return ""
    candidates.sort(key=lambda pair: pair[0], reverse=True)
    capsule: dict[str, Any] | None = None
    for _mtime, path in candidates[:12]:
        data = _read_json_stdlib(path)
        if isinstance(data, dict) and data.get("schema_version") == "shift_capsule/v1":
            capsule = data
            break
    if capsule is None:
        return ""
    cid = str(capsule.get("capsule_id") or "")[:12]
    scope = str(capsule.get("scope_id") or "")
    wave = str(capsule.get("wave_id") or "")
    head = str(capsule.get("git_head_sha") or "")[:12]
    status = str(capsule.get("freshness_status") or "unknown")
    is_expired = status == "expired"
    expiry_raw = capsule.get("expiry_utc")
    if isinstance(expiry_raw, str) and expiry_raw.strip():
        try:
            exp_text = expiry_raw.strip()
            if exp_text.endswith("Z"):
                exp_text = exp_text[:-1] + "+00:00"
            exp_dt = datetime.fromisoformat(exp_text)
            if exp_dt.tzinfo is None:
                exp_dt = exp_dt.replace(tzinfo=timezone.utc)
            if datetime.now(timezone.utc) > exp_dt.astimezone(timezone.utc):
                status = "expired"
                is_expired = True
        except ValueError:
            pass
    stale_files = capsule.get("stale_files")
    stale_count = len(stale_files) if isinstance(stale_files, list) else 0
    lines = [
        f"[SHIFT CAPSULE] id={cid} scope={scope} wave={wave} head={head} status={status} stale={stale_count}"
    ]
    if is_expired:
        lines.append("- expired: invariants/receipts omitted until capsule refresh")
    else:
        invariants = capsule.get("invariants")
        if isinstance(invariants, list):
            for inv in invariants:
                if len(lines) >= 3:
                    break
                if isinstance(inv, dict) and not inv.get("stale") and str(inv.get("text") or "").strip():
                    lines.append(f"- inv: {_clamp_line(inv['text'], 96)}")
        if len(lines) < 3:
            receipts = capsule.get("verified_receipts")
            if isinstance(receipts, list):
                for rec in receipts:
                    if len(lines) >= 3:
                        break
                    if isinstance(rec, dict) and not rec.get("stale") and str(rec.get("cmd") or "").strip():
                        ec = rec.get("exit_code", "?")
                        lines.append(f"- rcpt[exit={ec}]: {_clamp_line(rec['cmd'], 76)}")
    out = "\n".join(lines)
    if len(out) > max_chars:
        out = _clamp_line(lines[0], max_chars) if max_chars < 60 else out[: max_chars - 3].rstrip() + "..."
    return out


def read_integration_backlog_hint(
    ws_root: Path,
    *,
    max_items: int = 5,
    max_chars: int = 440,
) -> str:
    """Read top-5 open items from `.ops/integration_backlog.json` (pure stdlib, fail-open)."""
    if max_items <= 0 or max_chars <= 0:
        return ""
    path = Path(ws_root) / ".ops" / "integration_backlog.json"
    data = _read_json_stdlib(path)
    if data is None:
        return ""
    if isinstance(data, list):
        raw_items = data
    elif isinstance(data, dict):
        raw_items = None
        for key in ("items", "obligations", "backlog", "open_items"):
            val = data.get(key)
            if isinstance(val, list):
                raw_items = val
                break
        if raw_items is None:
            return ""
    else:
        return ""

    open_items: list[tuple[int, int, dict[str, Any]]] = []
    for idx, item in enumerate(raw_items):
        if not isinstance(item, dict):
            continue
        if item.get("resolved") is True:
            continue
        st = str(item.get("status") or item.get("state") or "open").strip().lower()
        if st in _CLOSED_BACKLOG_STATES:
            continue
        prio_raw = str(item.get("priority") or "").strip().lower()
        rank = _PRIORITY_RANK.get(prio_raw, 3)
        open_items.append((rank, idx, item))

    if not open_items:
        return ""
    open_items.sort(key=lambda t: (t[0], t[1]))
    chosen = [t[2] for t in open_items[:max_items]]
    lines = [f"[INTEGRATION BACKLOG] open={len(open_items)} (top {len(chosen)}):"]
    for item in chosen:
        item_id = str(
            item.get("id")
            or item.get("obligation_id")
            or (f"#{item['issue']}" if item.get("issue") is not None else "item")
        ).strip()
        label = str(
            item.get("title")
            or item.get("summary")
            or item.get("obligation")
            or item.get("description")
            or ""
        ).strip()
        consumer = str(item.get("consumer") or item.get("target_consumer") or "").strip()
        suffix = f" -> {consumer}" if consumer else ""
        lines.append(f"- {item_id}: {_clamp_line(label, 58)}{_clamp_line(suffix, 24)}")
    out = "\n".join(lines)
    if len(out) > max_chars:
        kept: list[str] = [lines[0]]
        used = len(lines[0])
        for line in lines[1:]:
            if used + 1 + len(line) > max_chars:
                break
            kept.append(line)
            used += 1 + len(line)
        out = "\n".join(kept)[:max_chars]
    return out


def _read_tail_jsonl_lines(path: Path, max_bytes: int = 16384) -> list[dict[str, Any]]:
    try:
        with path.open("rb") as fh:
            fh.seek(0, os.SEEK_END)
            size = fh.tell()
            start = max(0, size - max_bytes)
            fh.seek(start)
            chunk = fh.read().decode("utf-8", errors="replace")
    except OSError:
        return []
    lines = chunk.splitlines()
    if start > 0 and lines:
        lines = lines[1:]
    out: list[dict[str, Any]] = []
    for line in reversed(lines):
        line = line.strip()
        if not line:
            continue
        try:
            obj = json.loads(line)
        except ValueError:
            continue
        if isinstance(obj, dict):
            out.append(obj)
    return out


def read_active_compiled_scars_hint(
    ws_root: Path,
    *,
    max_scars: int = 3,
    max_chars: int = 380,
) -> str:
    """Read active compiled scars (fallback: graveyard index/tail) via pure stdlib."""
    if max_scars <= 0 or max_chars <= 0:
        return ""
    ops_dir = Path(ws_root) / ".ops"
    if not ops_dir.is_dir():
        return ""

    current_wave: int | None = None
    mission_data = _read_json_stdlib(ops_dir / "MISSION.json")
    if isinstance(mission_data, dict):
        aw = mission_data.get("active_wave")
        raw_wave = aw.get("wave") if isinstance(aw, dict) else mission_data.get("revision")
        if isinstance(raw_wave, int) and not isinstance(raw_wave, bool):
            current_wave = raw_wave
        elif isinstance(raw_wave, str):
            wm = re.search(r"(?:rev|wave)[_-]?(\d+)", raw_wave, re.IGNORECASE)
            if wm:
                current_wave = int(wm.group(1))
            elif raw_wave.strip().isdigit():
                current_wave = int(raw_wave.strip())

    entries: list[str] = []
    for parts in _SCAR_RULE_CANDIDATES:
        data = _read_json_stdlib(ops_dir.joinpath(*parts))
        raw_rules: list[Any] | None = None
        if isinstance(data, list):
            raw_rules = data
        elif isinstance(data, dict):
            for key in ("rules", "scars", "active_rules"):
                val = data.get(key)
                if isinstance(val, list):
                    raw_rules = val
                    break
        if not raw_rules:
            continue
        for rule in raw_rules:
            if len(entries) >= max_scars:
                break
            if not isinstance(rule, dict):
                continue
            if rule.get("enabled") is False or rule.get("active") is False or rule.get("expired") is True:
                continue
            st = str(rule.get("status") or "active").strip().lower()
            if st in ("expired", "disabled", "retired", "superseded"):
                continue
            created_w = rule.get("created_wave_index")
            ttl_w = rule.get("expires_after_waves")
            if (
                current_wave is not None
                and isinstance(created_w, int)
                and not isinstance(created_w, bool)
                and created_w > 0
                and isinstance(ttl_w, int)
                and not isinstance(ttl_w, bool)
                and ttl_w > 0
                and current_wave > created_w + ttl_w
            ):
                continue
            rid = str(rule.get("rule_id") or rule.get("id") or "scar").strip()
            sev = str(rule.get("severity") or "P1").strip().upper()
            text = str(rule.get("title") or rule.get("reason") or rule.get("pattern_or_ast_predicate") or "").strip()
            if text:
                entries.append(f"- [{sev} {rid[:28]}] {_clamp_line(text, 72)}")
        if entries:
            break

    if not entries:
        idx_data = _read_json_stdlib(ops_dir / "graveyard_scars_index.json")
        raw_idx = (
            idx_data
            if isinstance(idx_data, list)
            else (idx_data.get("scars") or idx_data.get("entries") if isinstance(idx_data, dict) else None)
        )
        if isinstance(raw_idx, list):
            for scar in raw_idx:
                if len(entries) >= max_scars:
                    break
                if not isinstance(scar, dict) or scar.get("expired") is True:
                    continue
                sid = str(scar.get("id") or scar.get("scar_id") or "graveyard").strip()
                text = str(scar.get("title") or scar.get("lesson") or scar.get("summary") or scar.get("symptom") or "").strip()
                if text:
                    entries.append(f"- [{sid[:28]}] {_clamp_line(text, 76)}")

    if not entries:
        grave_path = ops_dir / "graveyard.jsonl"
        if grave_path.is_file():
            for row in _read_tail_jsonl_lines(grave_path):
                if len(entries) >= max_scars:
                    break
                st = str(row.get("status") or "active").strip().lower()
                if st in ("resolved", "retired", "superseded", "expired"):
                    continue
                sid = str(row.get("id") or row.get("scar_id") or row.get("category") or "grave").strip()
                text = str(row.get("lesson") or row.get("title") or row.get("summary") or row.get("reason") or "").strip()
                if text:
                    entries.append(f"- [{sid[:28]}] {_clamp_line(text, 76)}")

    if not entries:
        return ""
    lines = ["[ACTIVE SCARS]", *entries]
    out = "\n".join(lines)
    if len(out) > max_chars:
        kept = [lines[0]]
        used = len(lines[0])
        for line in lines[1:]:
            if used + 1 + len(line) > max_chars:
                break
            kept.append(line)
            used += 1 + len(line)
        out = "\n".join(kept)[:max_chars]
    return out


def read_cached_parity_alert(
    ws_root: Path,
    *,
    plugin_root: Path | None = None,
    max_chars: int = 320,
) -> str:
    """Return a <=2-line cached downstream split-brain / stale-MCP / newer-release alert."""
    ops_dir = Path(ws_root) / ".ops"
    if not ops_dir.is_dir() or max_chars <= 0:
        return ""

    reasons: list[str] = []
    seen: set[str] = set()

    def _add(tag: str) -> None:
        if tag and tag not in seen:
            seen.add(tag)
            reasons.append(tag)

    newer_release = False
    for parts in _PARITY_CACHE_CANDIDATES:
        raw = _read_json_stdlib(ops_dir.joinpath(*parts))
        if not isinstance(raw, dict):
            continue
        state: dict[str, Any] = raw
        if isinstance(raw.get("host_split_brain"), dict):
            state = raw["host_split_brain"]
        else:
            checks = raw.get("checks")
            pvd = checks.get("plugin_version_drift") if isinstance(checks, dict) else None
            if isinstance(pvd, dict) and isinstance(pvd.get("host_split_brain"), dict):
                state = pvd["host_split_brain"]
        if state.get("python_drift_detected") is True:
            _add("multi-Python drift")
        if state.get("mcp_drift_detected") is True or state.get("mcp_stale") is True or state.get("stale_mcp") is True:
            mv = state.get("mcp_version")
            pv = state.get("plugin_version")
            _add(f"stale MCP ({mv} vs {pv})" if mv and pv else "stale MCP")
        tool_cnt = state.get("mcp_tool_count")
        exp_cnt = state.get("expected_mcp_tool_count")
        if isinstance(tool_cnt, int) and isinstance(exp_cnt, int) and exp_cnt > 0 and tool_cnt < exp_cnt:
            _add(f"MCP {tool_cnt}/{exp_cnt} tools")
        if state.get("native_verified") is False or state.get("native_ok") is False or state.get("native_split_brain") is True:
            _add("unverified native binary")
        deg = state.get("degraded_smartscripts")
        if isinstance(deg, list) and deg:
            _add(f"{len(deg)} degraded SmartScripts")
        elif isinstance(deg, int) and not isinstance(deg, bool) and deg > 0:
            _add(f"{deg} degraded SmartScripts")
        if state.get("wrong_repo_root") is True:
            _add("wrong MCP repo_root")
        lat_s = state.get("latest_version")
        inst_s = state.get("installed_version") or state.get("plugin_version")
        lat_p = _parse_semver(lat_s)
        inst_p = _parse_semver(inst_s)
        if lat_p is not None and inst_p is not None and _compare_semver(lat_p, inst_p) > 0:
            newer_release = True
            _add(f"newer release {_format_semver(inst_p)}->{_format_semver(lat_p)}")
        if state.get("split_brain_detected") is True and not reasons:
            _add("host split-brain")

    if not reasons:
        # Check lock file only if no parity cache reported drift (update banner handles plain version lag)
        return ""
    # If lock file also has a newer release while split-brain exists, surface it on line 1
    if not newer_release:
        lock_data = _read_json_stdlib(ops_dir / "fractalpus.lock.json")
        if isinstance(lock_data, dict):
            lat_p = _parse_semver(lock_data.get("latest_version"))
            inst_raw = lock_data.get("installed_version") or lock_data.get("version")
            if not inst_raw and plugin_root is not None:
                pdata = _read_json_stdlib(Path(plugin_root) / "plugin.json")
                inst_raw = pdata.get("version") if isinstance(pdata, dict) else None
            inst_p = _parse_semver(inst_raw)
            if lat_p is not None and inst_p is not None and _compare_semver(lat_p, inst_p) > 0:
                newer_release = True
                _add(f"newer release {_format_semver(inst_p)}->{_format_semver(lat_p)}")

    cure = (
        "Cure: `fractalpus upgrade --from-github` then `fractalpus doctor --fix`"
        if newer_release
        else "Cure: `fractalpus doctor --fix` (or `fractalpus upgrade --local-main`)"
    )
    line1_budget = max(32, max_chars - len(cure) - 1)
    line1 = _clamp_line("[PARITY ALERT] " + "; ".join(reasons), line1_budget)
    alert = f"{line1}\n{cure}"
    if len(alert) > max_chars:
        return alert[:max_chars].rstrip()
    return alert


def build_rev64_hydration_block(
    ws_root: Path,
    *,
    plugin_root: Path | None = None,
    max_chars: int = 1280,
    include_parity_alert: bool = False,
) -> str:
    """Assemble pure-stdlib `<10ms` Rev-64 SessionStart hydration (capsule + backlog + scars)."""
    blocks: list[str] = []
    if include_parity_alert:
        try:
            pa = read_cached_parity_alert(ws_root, plugin_root=plugin_root)
            if pa:
                blocks.append(pa)
        except Exception:  # noqa: BLE001
            pass
    for fn in (
        read_latest_shift_capsule_hint,
        read_integration_backlog_hint,
        read_active_compiled_scars_hint,
    ):
        try:
            part = fn(ws_root)
            if part:
                blocks.append(part)
        except Exception:  # noqa: BLE001
            pass
    if not blocks:
        return ""
    out = "\n".join(blocks)
    if len(out) <= max_chars:
        return out
    kept: list[str] = []
    used = 0
    for block in blocks:
        add = len(block) + (1 if kept else 0)
        if used + add <= max_chars:
            kept.append(block)
            used += add
        else:
            rem = max_chars - used - (1 if kept else 0)
            if rem > 40:
                kept.append(block[: rem - 3].rstrip() + "...")
            break
    return "\n".join(kept)


_AUTO_SYNC_LOCK_STALE_SEC = 30.0
_INSTALLED_FILES_MANIFEST = ".fractalpus-installed-files.json"
_INSTALLED_FILES_SCHEMA = "fractalpus.installed_files.v1"
_SAFE_MANAGED_PAYLOAD_DIRS = frozenset({"hooks", "scripts", "pcp", "skills", "rules", "agents"})
_TREE_MANIFEST_SKIP_NAMES = frozenset({".auto_sync.lock", _INSTALLED_FILES_MANIFEST})


def _retry_windows_lock(fn: Any, *args: Any, retries: int = 3, base_delay: float = 0.02) -> Any:
    """Retry `fn(*args)` on transient Windows file-lock PermissionError/WinError 5,32."""
    for attempt in range(retries):
        try:
            return fn(*args)
        except PermissionError:
            if attempt >= retries - 1:
                raise
        except OSError as exc:
            if getattr(exc, "winerror", None) not in (5, 32) or attempt >= retries - 1:
                raise
        time.sleep(base_delay * (2**attempt))


def _compute_tree_manifest(root: Path) -> tuple[str, dict[str, str]]:
    """Compute per-file SHA-256 map (`posix` relpath -> hex) and deterministic `tree_sha256`."""
    files: dict[str, str] = {}
    root_path = Path(root)
    for dirpath, dirnames, filenames in os.walk(root_path):
        dirnames[:] = sorted(d for d in dirnames if d != "__pycache__")
        dp = Path(dirpath)
        for fname in sorted(filenames):
            if fname.endswith(".pyc") or fname in _TREE_MANIFEST_SKIP_NAMES:
                continue
            fpath = dp / fname
            try:
                rel = fpath.relative_to(root_path).as_posix()
                h = hashlib.sha256()
                with fpath.open("rb") as fh:
                    while True:
                        chunk = fh.read(65536)
                        if not chunk:
                            break
                        h.update(chunk)
                files[rel] = h.hexdigest()
            except OSError:
                continue
    tree_hasher = hashlib.sha256()
    for rel in sorted(files):
        tree_hasher.update(f"{rel}\0{files[rel]}\n".encode("utf-8"))
    return tree_hasher.hexdigest(), files


def _read_installed_manifest(plugin_dir: Path) -> dict[str, Any] | None:
    """Read `<plugin_dir>/.fractalpus-installed-files.json` safely; return dict or None."""
    data = _hook_envelope.read_json_file(Path(plugin_dir) / _INSTALLED_FILES_MANIFEST, None)
    return data if isinstance(data, dict) else None


def _prune_empty_dirs(start_dir: Path, stop_at: Path) -> None:
    """Prune empty parent directories upward from `start_dir`, stopping strictly below `stop_at`."""
    try:
        stop_resolved = stop_at.resolve()
        cur = start_dir.resolve()
    except OSError:
        return
    while cur != stop_resolved:
        try:
            cur.relative_to(stop_resolved)
        except ValueError:
            break
        try:
            if not any(cur.iterdir()):
                cur.rmdir()
            else:
                break
        except OSError:
            break
        cur = cur.parent


def _cleanup_stale_tilde_dirs(parent_dir: Path) -> None:
    """Best-effort removal of stale `~-*` temp folders in `parent_dir`."""
    try:
        entries = list(parent_dir.iterdir())
    except OSError:
        return
    for entry in entries:
        if entry.name.startswith("~-") and entry.is_dir():
            try:
                _retry_windows_lock(shutil.rmtree, entry)
            except OSError:
                pass


def _extract_pyproject_version(pyproject_path: Path) -> str:
    """Extract `version = "..."` from `pyproject.toml` without external deps."""
    try:
        text = pyproject_path.read_text(encoding="utf-8-sig")
    except OSError:
        return ""
    match = re.search(r'(?m)^\s*version\s*=\s*["\']([^"\']+)["\']', text)
    return match.group(1).strip() if match else ""


def _atomic_copy2(src: Path, dst: Path) -> None:
    """Atomically copy `src` onto `dst` via a closed sibling temp file + `os.replace`."""
    dst.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            dir=str(dst.parent),
            prefix=f".{dst.name}.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
        _retry_windows_lock(shutil.copy2, src, tmp_path)
        _retry_windows_lock(os.replace, tmp_path, dst)
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def auto_sync_plugin_if_needed(
    *,
    plugin_dir: Path | None = None,
    wheel_version: str | None = None,
    wheel_plugin_root: Path | None = None,
) -> str:
    """Auto-sync installed plugin assets from wheel `_plugin_root` when SemVer or SHA-256 differs.

    Pure stdlib, fail-open, zero network/subprocess. Never touches `~/.config/fractalpus/config.json`
    or workspace `.ops/` overrides.
    Returns:
      - `[AUTO-UPGRADED PLUGIN: X -> Y]` on SemVer upgrade
      - `[AUTO-SYNCED PLUGIN CONTENT: X]` on same-version content rebuild
      - `[PLUGIN DRIFT WARNING] ...` on git checkout lagging wheel SemVer
      - `""` on no-op / opt-out / fail-open error
    """
    if os.environ.get("FRACTALPUS_NO_AUTO_PLUGIN_SYNC") == "1":
        return ""

    if plugin_dir is not None:
        resolved_plugin = Path(plugin_dir)
    else:
        default_plugin = Path.home() / ".gemini" / "config" / "plugins" / "fractalpus"
        if (default_plugin / "plugin.json").is_file():
            resolved_plugin = default_plugin
        else:
            resolved_plugin = Path(__file__).resolve().parent.parent

    plugin_manifest = resolved_plugin / "plugin.json"
    try:
        if not plugin_manifest.is_file():
            return ""
        plugin_data = json.loads(plugin_manifest.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(plugin_data, dict):
        return ""
    plugin_parsed = _parse_semver(plugin_data.get("version"))
    if plugin_parsed is None:
        return ""

    fractalpus_mod: Any = None
    if wheel_version is not None:
        resolved_wheel_version: Any = wheel_version
    else:
        resolved_wheel_version = ""
        try:
            import fractalpus as _fp  # noqa: E402

            fractalpus_mod = _fp
            candidate = getattr(_fp, "__version__", None)
            if isinstance(candidate, str) and candidate.strip():
                resolved_wheel_version = candidate
        except Exception:  # noqa: BLE001
            pass
        if not resolved_wheel_version:
            try:
                resolved_wheel_version = importlib.metadata.version("fractalpus")
            except Exception:  # noqa: BLE001
                return ""

    wheel_parsed = _parse_semver(resolved_wheel_version)
    if wheel_parsed is None:
        return ""
    semver_cmp = _compare_semver(wheel_parsed, plugin_parsed)

    # BS-09: Never overwrite a git checkout (`.git` dir or worktree `.git` file); warn if lagging wheel.
    if (resolved_plugin / ".git").exists():
        if semver_cmp > 0:
            return (
                f"[PLUGIN DRIFT WARNING] Git checkout at {resolved_plugin} is at "
                f"{_format_semver(plugin_parsed)} while wheel is {_format_semver(wheel_parsed)}; "
                "skipping auto-sync."
            )
        return ""

    if semver_cmp < 0:
        return ""

    if wheel_plugin_root is not None:
        resolved_wheel_root = Path(wheel_plugin_root)
    else:
        try:
            if fractalpus_mod is None:
                import fractalpus as _fp  # noqa: E402

                fractalpus_mod = _fp
            mod_file = getattr(fractalpus_mod, "__file__", None)
            if not mod_file:
                return ""
            resolved_wheel_root = Path(mod_file).resolve().parent / "_plugin_root"
        except Exception:  # noqa: BLE001
            return ""

    try:
        if not resolved_wheel_root.is_dir():
            return ""
        if resolved_wheel_root.resolve() == resolved_plugin.resolve():
            return ""
    except OSError:
        return ""

    # Validate source manifest BEFORE walking, locking, or copying anything.
    src_manifest = resolved_wheel_root / "plugin.json"
    try:
        if not src_manifest.is_file():
            return ""
        src_data = json.loads(src_manifest.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return ""
    if not isinstance(src_data, dict):
        return ""
    src_parsed = _parse_semver(src_data.get("version"))
    if src_parsed is None:
        return ""
    if _compare_semver(src_parsed, wheel_parsed) != 0 or _compare_semver(src_parsed, plugin_parsed) < 0:
        return ""

    # BS-07: Compute source tree manifest; fast no-op when SemVer & installed manifest hash match.
    src_tree_sha, src_files = _compute_tree_manifest(resolved_wheel_root)
    installed_manifest = _read_installed_manifest(resolved_plugin)
    if semver_cmp == 0:
        if isinstance(installed_manifest, dict):
            inst_ver_parsed = _parse_semver(installed_manifest.get("version"))
            inst_tree_sha = installed_manifest.get("tree_sha256")
            if (
                inst_ver_parsed is not None
                and _compare_semver(inst_ver_parsed, wheel_parsed) == 0
                and isinstance(inst_tree_sha, str)
                and inst_tree_sha == src_tree_sha
            ):
                return ""

    # Serialize concurrent auto-syncs via `<resolved_plugin>/.auto_sync.lock`.
    lock_path = resolved_plugin / ".auto_sync.lock"
    lock_fd: int | None = None
    lock_acquired = False
    try:
        lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
        lock_acquired = True
    except FileExistsError:
        try:
            is_stale = (time.time() - lock_path.stat().st_mtime) > _AUTO_SYNC_LOCK_STALE_SEC
        except OSError:
            return ""
        if not is_stale:
            return ""
        try:
            lock_path.unlink()
        except OSError:
            return ""
        try:
            lock_fd = os.open(str(lock_path), os.O_CREAT | os.O_EXCL | os.O_WRONLY)
            lock_acquired = True
        except OSError:
            return ""
    except OSError:
        return ""

    if lock_fd is not None:
        try:
            os.write(lock_fd, f"{os.getpid()} {time.time():.6f}\n".encode("ascii", errors="ignore"))
        except OSError:
            pass
        finally:
            try:
                os.close(lock_fd)
            except OSError:
                pass

    try:
        # Re-read and re-validate destination manifest under the lock.
        try:
            if not plugin_manifest.is_file():
                return ""
            plugin_data = json.loads(plugin_manifest.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
            return ""
        if not isinstance(plugin_data, dict):
            return ""
        plugin_parsed = _parse_semver(plugin_data.get("version"))
        if plugin_parsed is None:
            return ""
        semver_cmp = _compare_semver(wheel_parsed, plugin_parsed)
        if semver_cmp < 0 or _compare_semver(src_parsed, wheel_parsed) != 0:
            return ""

        installed_manifest = _read_installed_manifest(resolved_plugin)
        if semver_cmp == 0 and isinstance(installed_manifest, dict):
            inst_ver_parsed = _parse_semver(installed_manifest.get("version"))
            if (
                inst_ver_parsed is not None
                and _compare_semver(inst_ver_parsed, wheel_parsed) == 0
                and installed_manifest.get("tree_sha256") == src_tree_sha
            ):
                return ""

        manifest_src: Path | None = None
        other_files: list[tuple[str, Path, Path]] = []
        src_managed_top_dirs: set[str] = set()
        try:
            for dirpath, dirnames, filenames in os.walk(resolved_wheel_root):
                dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                dp = Path(dirpath)
                for fname in filenames:
                    if fname.endswith(".pyc") or fname in _TREE_MANIFEST_SKIP_NAMES:
                        continue
                    src = dp / fname
                    rel = src.relative_to(resolved_wheel_root)
                    rel_posix = rel.as_posix()
                    if len(rel.parts) > 1 and rel.parts[0] in _SAFE_MANAGED_PAYLOAD_DIRS:
                        src_managed_top_dirs.add(rel.parts[0])
                    if rel_posix == "plugin.json":
                        manifest_src = src
                    else:
                        other_files.append((rel_posix, src, resolved_plugin / rel))
        except OSError:
            return ""

        if manifest_src is None:
            return ""

        # Clean stale ~-* temp folders, atomic copy + retry, advance plugin.json ONLY if all others succeed.
        _cleanup_stale_tilde_dirs(resolved_plugin.parent)
        failed_count = 0
        for _rel_posix, src, dst in other_files:
            try:
                _atomic_copy2(src, dst)
            except OSError:
                failed_count += 1
                continue

        if failed_count > 0:
            return ""

        # BS-08: Delete orphan files from previous manifest or safe managed payload dirs present in source.
        prev_files_map = installed_manifest.get("files") if isinstance(installed_manifest, dict) else None
        orphan_rels: set[str] = set()
        if isinstance(prev_files_map, dict):
            for prev_rel in prev_files_map:
                if not isinstance(prev_rel, str):
                    continue
                norm = prev_rel.replace("\\", "/").lstrip("./")
                if not norm or norm in src_files or norm == "plugin.json":
                    continue
                if norm.startswith(".ops/") or norm in _TREE_MANIFEST_SKIP_NAMES:
                    continue
                orphan_rels.add(norm)
        for top_dir_name in src_managed_top_dirs:
            dst_top = resolved_plugin / top_dir_name
            if not dst_top.is_dir():
                continue
            try:
                for dirpath, dirnames, filenames in os.walk(dst_top):
                    dirnames[:] = [d for d in dirnames if d != "__pycache__"]
                    dp = Path(dirpath)
                    for fname in filenames:
                        if fname.endswith(".pyc") or fname in _TREE_MANIFEST_SKIP_NAMES:
                            continue
                        if fname.startswith("."):
                            continue
                        rel_posix = (dp / fname).relative_to(resolved_plugin).as_posix()
                        if rel_posix not in src_files:
                            orphan_rels.add(rel_posix)
            except OSError:
                pass

        plugin_resolved = resolved_plugin.resolve()
        for rel_posix in sorted(orphan_rels):
            if rel_posix.startswith(".ops/") or rel_posix in _TREE_MANIFEST_SKIP_NAMES:
                continue
            parts = Path(rel_posix).parts
            if not parts or ".." in parts:
                continue
            if len(parts) == 1 and parts[0].startswith("."):
                continue
            target = resolved_plugin / Path(*parts)
            try:
                target_resolved = target.resolve()
                target_resolved.relative_to(plugin_resolved)
            except (OSError, ValueError):
                continue
            if target.is_file() or target.is_symlink():
                try:
                    target.unlink()
                    _prune_empty_dirs(target.parent, plugin_resolved)
                except OSError:
                    pass

        try:
            _atomic_copy2(manifest_src, plugin_manifest)
        except OSError:
            return ""

        # Verify plugin.json and pyproject.toml versions after sync.
        try:
            post_manifest = json.loads(plugin_manifest.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
            return ""
        post_manifest_ver = _parse_semver(
            post_manifest.get("version") if isinstance(post_manifest, dict) else None
        )
        if post_manifest_ver is None or _compare_semver(post_manifest_ver, wheel_parsed) != 0:
            return ""

        pyproject_path = resolved_plugin / "pyproject.toml"
        if pyproject_path.is_file():
            post_pyproject_ver = _parse_semver(_extract_pyproject_version(pyproject_path))
            if post_pyproject_ver is None or _compare_semver(post_pyproject_ver, wheel_parsed) != 0:
                return ""

        # Persist installed-files manifest atomically after plugin.json succeeds.
        manifest_payload = {
            "schema": _INSTALLED_FILES_SCHEMA,
            "version": _format_semver(wheel_parsed),
            "tree_sha256": src_tree_sha,
            "files": src_files,
        }
        try:
            _hook_envelope.atomic_write_json(resolved_plugin / _INSTALLED_FILES_MANIFEST, manifest_payload)
        except Exception:  # noqa: BLE001
            pass

        if semver_cmp > 0:
            return f"[AUTO-UPGRADED PLUGIN: {_format_semver(plugin_parsed)} -> {_format_semver(wheel_parsed)}]"
        return f"[AUTO-SYNCED PLUGIN CONTENT: {_format_semver(wheel_parsed)}]"
    finally:
        if lock_acquired:
            try:
                lock_path.unlink()
            except OSError:
                pass


def _parse_portfolio_epoch(cache_data: dict[str, Any]) -> float | None:
    """Parse UTC epoch seconds from ISO-8601 `fetched_at` or numeric `fetched_at_epoch`."""
    raw_iso = cache_data.get("fetched_at")
    if isinstance(raw_iso, str) and raw_iso.strip():
        text = raw_iso.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    raw_epoch = cache_data.get("fetched_at_epoch")
    if isinstance(raw_epoch, (int, float)) and not isinstance(raw_epoch, bool):
        return float(raw_epoch)
    return None


def _normalize_labels(raw_labels: Any) -> list[str]:
    """Normalize labels from list[str] or list[{'name': str}] into lowercase strings."""
    if not isinstance(raw_labels, list):
        return []
    out: list[str] = []
    for entry in raw_labels:
        name: Any = None
        if isinstance(entry, str):
            name = entry
        elif isinstance(entry, dict):
            name = entry.get("name")
        if isinstance(name, str):
            cleaned = name.strip().lower()
            if cleaned:
                out.append(cleaned)
    return out


def _extract_maturity(item: dict[str, Any], labels: list[str]) -> str:
    """Extract maturity stage from explicit field or `maturity:*` label; default PROPOSED."""
    explicit = item.get("maturity")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().upper()
    for lbl in labels:
        if lbl.startswith("maturity:"):
            stage = lbl.split(":", 1)[1].strip().upper()
            if stage:
                return stage
    return "PROPOSED"


def _normalize_mega_epic(raw: Any) -> dict[str, Any] | None:
    """Normalize a single Mega-Epic entry from cache or `gh issue list` output."""
    if not isinstance(raw, dict):
        return None
    number = raw.get("number")
    if type(number) is not int:
        return None
    title = raw.get("title")
    title_str = title.strip() if isinstance(title, str) else ""
    updated = raw.get("updatedAt")
    updated_str = updated.strip() if isinstance(updated, str) else ""
    labels = _normalize_labels(raw.get("labels"))
    maturity = _extract_maturity(raw, labels)
    entry: dict[str, Any] = {
        "number": number,
        "title": title_str,
        "updatedAt": updated_str,
        "labels": labels,
        "maturity": maturity,
    }
    ac = raw.get("active_children")
    if type(ac) is int:
        entry["active_children"] = ac
    return entry


def _is_mega_epic_starved(item: dict[str, Any]) -> bool:
    """An open Mega-Epic is starved iff active_children is explicitly int 0 or `status:starved`."""
    ac = item.get("active_children")
    if type(ac) is int and ac == 0:
        return True
    if "status:starved" in _normalize_labels(item.get("labels")):
        return True
    return False


def _read_portfolio_cache(cache_path: Path, gh_repo: str) -> dict[str, Any] | None:
    """Read `<ws_root>/.ops/mega_epics_cache.json` safely; return None if missing/corrupt/mismatched."""
    try:
        if not cache_path.is_file():
            return None
        raw = json.loads(cache_path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(raw, dict):
        return None
    cache_repo = raw.get("repo")
    if isinstance(cache_repo, str) and cache_repo.strip():
        if cache_repo.strip().lower() != gh_repo.strip().lower():
            return None
    raw_epics = raw.get("mega_epics")
    if not isinstance(raw_epics, list):
        return None
    epics: list[dict[str, Any]] = []
    for entry in raw_epics:
        norm = _normalize_mega_epic(entry)
        if norm is not None:
            epics.append(norm)
    return {
        "schema": raw.get("schema") or PORTFOLIO_CACHE_SCHEMA,
        "fetched_at": raw.get("fetched_at"),
        "fetched_at_epoch": raw.get("fetched_at_epoch"),
        "repo": gh_repo,
        "truncated": bool(raw.get("truncated")),
        "mega_epics": epics,
    }


def _write_portfolio_cache_atomic(cache_path: Path, payload: dict[str, Any]) -> None:
    """Atomically write cache JSON via temp file in `.ops/` + `os.replace`."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(cache_path.parent),
            prefix=".mega_epics_cache.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
        os.replace(tmp_path, str(cache_path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _refresh_mega_epics_from_gh(
    gh_repo: str,
    *,
    timeout: float = PORTFOLIO_REFRESH_TIMEOUT_SEC,
) -> dict[str, Any] | None:
    """Bounded `gh issue list` refresh for open `type:mega-epic` issues; fails open to None."""
    args = [
        "issue", "list",
        "--repo", gh_repo,
        "--label", "type:mega-epic",
        "--state", "open",
        "--limit", str(PORTFOLIO_GH_LIMIT),
        "--json", "number,title,updatedAt,labels",
    ]
    try:
        gh_board = _load_script_module("gh_board")
        try:
            raw_stdout = gh_board.run_gh(args, timeout=timeout)
        except TypeError:
            raw_stdout = gh_board.run_gh(args)
    except Exception:  # noqa: BLE001
        return None
    try:
        parsed = json.loads(raw_stdout)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(parsed, list):
        return None
    epics: list[dict[str, Any]] = []
    for entry in parsed:
        norm = _normalize_mega_epic(entry)
        if norm is not None:
            epics.append(norm)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "schema": PORTFOLIO_CACHE_SCHEMA,
        "fetched_at": now_iso,
        "repo": gh_repo,
        "truncated": len(parsed) >= PORTFOLIO_GH_LIMIT,
        "mega_epics": epics,
    }


def _format_portfolio_digest(
    epics: list[dict[str, Any]],
    *,
    cache_age_sec: float | None,
) -> str:
    """Format `[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]` digest strictly <= 1200 chars."""
    is_stale = cache_age_sec is None or cache_age_sec > PORTFOLIO_CACHE_STALE_SEC
    starved_nums = [e["number"] for e in epics if _is_mega_epic_starved(e)]

    head_lines = ["[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]"]
    if is_stale:
        age_txt = f"{int(cache_age_sec // 60)}m" if cache_age_sec is not None else "unknown"
        head_lines.append(
            f"[STARVATION ALARM] PORTFOLIO_CACHE_STALE (age={age_txt}; refresh failed or offline)."
        )
    if starved_nums:
        nums_str = ", ".join(f"#{n}" for n in starved_nums[:12])
        head_lines.append(
            f"[STARVATION ALARM] Open Mega-Epic(s) starved (no active children or status:starved): {nums_str}"
        )

    tail_lines: list[str] = []
    if epics:
        tail_lines.append(f"Maturity Ladder: {MATURITY_LADDER}")

    body_lines: list[str] = []
    if not epics:
        body_lines.append("- (none open)")
    else:
        for idx, epic in enumerate(epics):
            num = epic["number"]
            title = epic.get("title") or "(untitled)"
            if len(title) > 72:
                title = title[:69].rstrip() + "..."
            mat = epic.get("maturity") or "PROPOSED"
            if _is_mega_epic_starved(epic):
                status = "STARVED"
            elif type(epic.get("active_children")) is int:
                status = f"active={epic['active_children']}"
            else:
                status = "open"
            candidate = f"- #{num} {title} [{mat}] ({status})"
            remaining = len(epics) - (idx + 1)
            overflow_note = f"- ...(+{remaining} more)" if remaining > 0 else ""
            # Check total length with head + body_lines + candidate + optional overflow + tail
            trial_lines = head_lines + body_lines + [candidate]
            if overflow_note:
                trial_lines.append(overflow_note)
            trial_lines.extend(tail_lines)
            if len("\n".join(trial_lines)) <= MAX_PORTFOLIO_DIGEST_CHARS:
                body_lines.append(candidate)
            else:
                more_cnt = len(epics) - idx
                body_lines.append(f"- ...(+{more_cnt} more)")
                break

    result = "\n".join(head_lines + body_lines + tail_lines)
    if len(result) > MAX_PORTFOLIO_DIGEST_CHARS:
        result = result[: MAX_PORTFOLIO_DIGEST_CHARS - 3].rstrip() + "..."
    return result


def build_strategic_portfolio_digest(
    ws_root: Path,
    cfg: dict[str, Any] | None = None,
    *,
    now_epoch: float | None = None,
) -> str:
    """Load/refresh `.ops/mega_epics_cache.json` and return portfolio digest ('' on external repos)."""
    if cfg is None:
        cfg = config_loader.load_config(ws_root)
    gh_repo = config_loader.resolve_github_repo(cfg=cfg)
    if not gh_repo:
        return ""

    cache_path = Path(ws_root) / ".ops" / "mega_epics_cache.json"
    now_ts = time.time() if now_epoch is None else float(now_epoch)

    cache_data = _read_portfolio_cache(cache_path, gh_repo)
    cache_age_sec: float | None = None
    if cache_data is not None:
        fetched_ts = _parse_portfolio_epoch(cache_data)
        if fetched_ts is not None:
            cache_age_sec = max(0.0, now_ts - fetched_ts)

    if cache_data is None or cache_age_sec is None or cache_age_sec > PORTFOLIO_CACHE_REFRESH_SEC:
        refreshed = _refresh_mega_epics_from_gh(gh_repo)
        if refreshed is not None:
            try:
                _write_portfolio_cache_atomic(cache_path, refreshed)
            except Exception:  # noqa: BLE001
                pass
            cache_data = refreshed
            cache_age_sec = 0.0

    if cache_data is None:
        return ""

    return _format_portfolio_digest(cache_data.get("mega_epics") or [], cache_age_sec=cache_age_sec)


def validate_mission_authority(mission: Any, workspace_root: Path) -> tuple[bool, str]:
    pcp_engine = _load_script_module("pcp_engine")
    return pcp_engine.validate_mission_authority(mission, workspace_root)


_ASTRA_DOCS_EXTS = (".md", ".rst", ".txt", ".png", ".jpg", ".jpeg", ".svg", ".gif")
_ASTRA_TIMEOUT_SEC = 1.5


def _is_docs_only_path(path: str) -> bool:
    norm = path.replace("\\", "/").strip().lower()
    while norm.startswith("./"):
        norm = norm[2:]
    if not norm:
        return True
    if norm.startswith("docs/"):
        return True
    return norm.endswith(_ASTRA_DOCS_EXTS)


def _has_local_astra_pass1_receipt(ws_root: Path) -> bool:
    """Return True if a local astra_pass1 receipt artifact exists (offline, fast)."""
    candidates = [
        ws_root / ".ops",
        ws_root / ".ops" / "receipts",
        ws_root,
    ]
    for base in candidates:
        if not base.is_dir():
            continue
        try:
            for p in base.iterdir():
                name = p.name.lower()
                if p.is_file() and (
                    (
                        name.startswith("astra_pass1")
                        and name.endswith(".json")
                        and name != "astra_pass1_status.json"
                    )
                    or name == "sniper_audit.meta.json"
                ):
                    return True
        except OSError:
            continue
    done_path = ws_root / ".ops" / "DONE.json"
    if done_path.is_file():
        try:
            data = json.loads(done_path.read_text(encoding="utf-8-sig"))
            if isinstance(data, dict):
                for key in ("astra_pass1_receipt", "astra_pass1_verdict"):
                    val = data.get(key)
                    if isinstance(val, str) and val.strip():
                        return True
                ap1 = data.get("astra_pass1")
                if isinstance(ap1, dict):
                    for key in ("verdict", "meta_path", "receipt", "status"):
                        val = ap1.get(key)
                        if isinstance(val, str) and val.strip():
                            return True
        except Exception:  # noqa: BLE001
            pass
    return False


def _read_current_git_branch(ws_root: Path) -> str:
    """Read current branch name from `.git/HEAD` using pure Python (zero subprocess)."""
    git_dir = _resolve_git_dir(ws_root)
    if git_dir is None:
        return ""
    head_path = git_dir / "HEAD"
    try:
        raw = head_path.read_text(encoding="utf-8", errors="replace").strip()
    except OSError:
        return ""
    if raw.startswith("ref: refs/heads/"):
        return raw[len("ref: refs/heads/") :].strip()
    return ""


def _read_cached_changed_files(ws_root: Path) -> list[str]:
    """Read cached changed files from `.ops/DONE.json` or `.ops/astra_pass1_status.json` (pure Python)."""
    for rel in ("DONE.json", "astra_pass1_status.json"):
        p = ws_root / ".ops" / rel
        if not p.is_file():
            continue
        try:
            data = json.loads(p.read_text(encoding="utf-8-sig"))
        except Exception:  # noqa: BLE001
            continue
        if not isinstance(data, dict):
            continue
        raw = data.get("files_changed")
        if not isinstance(raw, list):
            raw = data.get("changed_files")
        if isinstance(raw, list):
            files = [str(f).strip() for f in raw if isinstance(f, str) and f.strip()]
            if files:
                return files
    return []


def build_astra_pass1_banner(ws_root: Path) -> str:
    """Return a concise non-blocking 1-line Astra Pass-1 reminder if needed, else '' (zero subprocess)."""
    try:
        branch = _read_current_git_branch(ws_root)
        if not branch or branch in ("main", "master"):
            return ""
        changed = _read_cached_changed_files(ws_root)
        if not changed:
            return ""
        non_docs = [p for p in changed if not _is_docs_only_path(p)]
        if not non_docs:
            return ""
        if _has_local_astra_pass1_receipt(ws_root):
            return ""
        return (
            f"[ASTRA PASS-1 REMINDER] Branch `{branch}` has {len(non_docs)} non-docs file(s) ahead of main "
            "with no astra_pass1 receipt — run 1 Pass-1 audit before PR merge (cap: max_astra_audits_per_pr=1; no Round-2+ loops)."
        )
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("astra_pass1_banner", exc, context="session_start", ops_dir=Path(ws_root) / ".ops")
        return ""


def _commit_pending_inbox_writes(pending_writes: list[tuple[Path, dict[str, Any]]]) -> None:
    """Atomically persist deferred durable bus inbox status updates."""
    for msg_path, msg_data in pending_writes:
        try:
            _hook_envelope.atomic_write_json(msg_path, msg_data)
        except Exception:  # noqa: BLE001
            pass


_ACTIVE_WATCH_STATUSES = ("active", "pending", "armed", "")
_LEGACY_WATCH_TTL_S = 1800.0


def _is_pid_alive(pid: Any) -> bool:
    """Cross-platform pure-stdlib check for whether a numeric PID is alive."""
    if isinstance(pid, bool) or not isinstance(pid, int) or pid <= 0:
        return False
    if os.name == "nt":
        import ctypes

        PROCESS_QUERY_LIMITED_INFORMATION = 0x1000
        STILL_ACTIVE = 259
        ERROR_ACCESS_DENIED = 5
        try:
            kernel32 = ctypes.WinDLL("kernel32", use_last_error=True)
            kernel32.OpenProcess.argtypes = [ctypes.c_uint32, ctypes.c_int, ctypes.c_uint32]
            kernel32.OpenProcess.restype = ctypes.c_void_p
            kernel32.GetExitCodeProcess.argtypes = [ctypes.c_void_p, ctypes.POINTER(ctypes.c_ulong)]
            kernel32.GetExitCodeProcess.restype = ctypes.c_int
            kernel32.CloseHandle.argtypes = [ctypes.c_void_p]
            kernel32.CloseHandle.restype = ctypes.c_int
            handle = kernel32.OpenProcess(PROCESS_QUERY_LIMITED_INFORMATION, False, int(pid))
            if not handle:
                return ctypes.get_last_error() == ERROR_ACCESS_DENIED
            try:
                exit_code = ctypes.c_ulong(0)
                ok = kernel32.GetExitCodeProcess(handle, ctypes.byref(exit_code))
                return bool(ok and exit_code.value == STILL_ACTIVE)
            finally:
                kernel32.CloseHandle(handle)
        except (OSError, OverflowError, ValueError):
            return False
    try:
        os.kill(int(pid), 0)
    except ProcessLookupError:
        return False
    except PermissionError:
        return True
    except OSError:
        return False
    return True


def _parse_watch_iso_utc_ts(raw: Any) -> float | None:
    if not isinstance(raw, str):
        return None
    s = raw.strip()
    if not s:
        return None
    try:
        if s.endswith("Z"):
            s = s[:-1] + "+00:00"
        dt = datetime.fromisoformat(s)
        if dt.tzinfo is None:
            dt = dt.replace(tzinfo=timezone.utc)
        return dt.timestamp()
    except (ValueError, TypeError, OverflowError):
        return None


def _is_watch_entry_live(
    w: dict[str, Any],
    *,
    now_ts: float | None = None,
    legacy_ttl_s: float = _LEGACY_WATCH_TTL_S,
) -> bool:
    w_status = str(w.get("status") if w.get("status") is not None else "active").strip().lower()
    if w_status not in _ACTIVE_WATCH_STATUSES:
        return False
    if "pid" in w:
        return _is_pid_alive(w.get("pid"))
    ref_now = time.time() if now_ts is None else float(now_ts)
    ts = _parse_watch_iso_utc_ts(w.get("updated_utc") or w.get("created_utc"))
    if ts is not None and (ref_now - ts) > legacy_ttl_s:
        return False
    return True


def _should_prune_watch_entry(
    w: Any,
    *,
    now_ts: float,
    legacy_ttl_s: float = _LEGACY_WATCH_TTL_S,
) -> bool:
    if not isinstance(w, dict):
        return False
    w_status = str(w.get("status") if w.get("status") is not None else "active").strip().lower()
    if w_status not in _ACTIVE_WATCH_STATUSES:
        return False
    return not _is_watch_entry_live(w, now_ts=now_ts, legacy_ttl_s=legacy_ttl_s)


def _prune_stale_bus_watches_obj(
    raw_watches: Any,
    *,
    now_ts: float | None = None,
    legacy_ttl_s: float = _LEGACY_WATCH_TTL_S,
) -> tuple[Any, bool]:
    ref_now = time.time() if now_ts is None else float(now_ts)
    if isinstance(raw_watches, list):
        filtered = [w for w in raw_watches if not _should_prune_watch_entry(w, now_ts=ref_now, legacy_ttl_s=legacy_ttl_s)]
        return filtered, len(filtered) != len(raw_watches)
    if isinstance(raw_watches, dict):
        if "watches" in raw_watches:
            inner = raw_watches.get("watches")
            if isinstance(inner, dict):
                filtered_d = {
                    k: v
                    for k, v in inner.items()
                    if not _should_prune_watch_entry(v, now_ts=ref_now, legacy_ttl_s=legacy_ttl_s)
                }
                if len(filtered_d) != len(inner):
                    updated = dict(raw_watches)
                    updated["watches"] = filtered_d
                    return updated, True
            elif isinstance(inner, list):
                filtered_l = [
                    w for w in inner if not _should_prune_watch_entry(w, now_ts=ref_now, legacy_ttl_s=legacy_ttl_s)
                ]
                if len(filtered_l) != len(inner):
                    updated = dict(raw_watches)
                    updated["watches"] = filtered_l
                    return updated, True
        else:
            filtered_d = {
                k: v
                for k, v in raw_watches.items()
                if not _should_prune_watch_entry(v, now_ts=ref_now, legacy_ttl_s=legacy_ttl_s)
            }
            if len(filtered_d) != len(raw_watches):
                return filtered_d, True
    return raw_watches, False


def _extract_watch_entries(raw_watches: Any) -> list[dict[str, Any]]:
    """Safely extract dict watch entries from `{"watches": [...]}`, `{"watches": {...}}`, `{id: {...}}`, or `[...]`."""
    candidates: list[Any] = []
    if isinstance(raw_watches, list):
        candidates = raw_watches
    elif isinstance(raw_watches, dict):
        inner = raw_watches.get("watches")
        if isinstance(inner, list):
            candidates = inner
        elif isinstance(inner, dict):
            candidates = list(inner.values())
        elif "watches" not in raw_watches:
            candidates = list(raw_watches.values())
    return [w for w in candidates if isinstance(w, dict)]


_CONSENT_AND_MEMORY_MOD: Any = None


def _resolve_shifts_dir_for_session(ws_root: Path, cfg: dict[str, Any] | None = None) -> Path | None:
    """Resolve shifts_dir from config, env, or _hook_envelope (pure stdlib, fail-open)."""
    try:
        if cfg is None:
            cfg = config_loader.load_config(ws_root)
        if isinstance(cfg, dict):
            paths_cfg = cfg.get("paths")
            if isinstance(paths_cfg, dict):
                raw_sd = str(paths_cfg.get("shifts_dir") or "").strip()
                if raw_sd:
                    sd_path = Path(raw_sd)
                    return sd_path if sd_path.is_absolute() else (ws_root / sd_path)
    except Exception:  # noqa: BLE001
        pass
    env_sd = os.environ.get("FRACTALPUS_SHIFTS_DIR", "").strip()
    if env_sd:
        return Path(env_sd)
    env_resolver = getattr(_hook_envelope, "resolve_shifts_dir", None)
    if callable(env_resolver):
        try:
            resolved = env_resolver(ws_root)
            if resolved is not None and Path(resolved).is_dir():
                return Path(resolved)
        except Exception:  # noqa: BLE001
            pass
    default_sd = ws_root / ".ops" / "shifts"
    return default_sd if default_sd.is_dir() else None


def _make_session_ledger_records(
    capability_id: str,
    *,
    effective: bool,
    execution_id: str,
    now_iso: str,
    kind: str = "organ",
    detail: dict[str, Any] | None = None,
) -> list[dict[str, Any]]:
    """Build canonical invoked (+ effective iff honest positive output) ledger records."""
    safe_cap = str(capability_id).strip()
    inv_id = hashlib.sha256(f"{execution_id}:{safe_cap}:inv:{now_iso}".encode("utf-8")).hexdigest()[:24]
    base: dict[str, Any] = {
        "schema_version": "1.0",
        "timestamp_utc": now_iso,
        "execution_id": execution_id,
        "capability_id": safe_cap,
        "organ": safe_cap,
        "organ_id": safe_cap,
        "kind": kind,
        "provenance": "live_execution",
        "detail": dict(detail) if isinstance(detail, dict) else {},
    }
    rows = [{**base, "event_id": inv_id, "parent_event_id": None, "stage": "invoked", "state": "invoked"}]
    if effective:
        eff_id = hashlib.sha256(f"{execution_id}:{safe_cap}:eff:{now_iso}".encode("utf-8")).hexdigest()[:24]
        rows.append(
            {**base, "event_id": eff_id, "parent_event_id": inv_id, "stage": "effective", "state": "effective"}
        )
    return rows


def _append_session_ledger_batch(ops_dir: Path, records: list[dict[str, Any]]) -> bool:
    """Single batched <2ms fail-closed locked append to `.ops/capability_ledger.jsonl` (pure stdlib)."""
    if not records or not ops_dir.is_dir():
        return False
    ledger_path = ops_dir / "capability_ledger.jsonl"
    lock_path = ops_dir / ".capability_ledger.jsonl.lock"
    payload = (
        "\n".join(json.dumps(rec, ensure_ascii=False, separators=(",", ":")) for rec in records) + "\n"
    ).encode("utf-8")
    deadline = time.monotonic() + 0.025
    try:
        with lock_path.open("a+b") as lfh:
            locked = False
            if os.name == "nt":
                import msvcrt  # type: ignore[import-not-found]
            else:
                import fcntl  # type: ignore[import-not-found]
            while True:
                try:
                    if os.name == "nt":
                        lfh.seek(0)
                        msvcrt.locking(lfh.fileno(), msvcrt.LK_NBLCK, 1)
                    else:
                        fcntl.flock(lfh.fileno(), fcntl.LOCK_EX | fcntl.LOCK_NB)
                    locked = True
                    break
                except OSError:
                    if time.monotonic() >= deadline:
                        return False
                    time.sleep(0.004)
            try:
                with ledger_path.open("ab") as fh:
                    fh.write(payload)
                return True
            finally:
                if locked:
                    try:
                        if os.name == "nt":
                            lfh.seek(0)
                            msvcrt.locking(lfh.fileno(), msvcrt.LK_UNLCK, 1)
                        else:
                            fcntl.flock(lfh.fileno(), fcntl.LOCK_UN)
                    except OSError:
                        pass
    except Exception:  # noqa: BLE001
        return False


def _dispatch_optional_consent_and_memory(
    ws_root: Path,
    *,
    cid: str,
    trigger: str,
    task_context: str,
    ops_dir: Path,
    cfg: dict[str, Any] | None = None,
    record_ledger: bool = True,
    ledger_collector: list[dict[str, Any]] | None = None,
    execution_id: str = "",
    now_iso: str = "",
) -> str:
    """Fail-closed optional dispatch for `hooks/session_start_consent_and_memory.py`."""
    global _CONSENT_AND_MEMORY_MOD
    mod = _CONSENT_AND_MEMORY_MOD
    if mod is None:
        mod_name = "_session_start_consent_and_memory"
        existing = sys.modules.get(mod_name)
        if existing is not None:
            mod = existing
            _CONSENT_AND_MEMORY_MOD = mod
        else:
            try:
                from hooks import session_start_consent_and_memory as _scm_pkg_mod

                mod = _scm_pkg_mod
                _CONSENT_AND_MEMORY_MOD = mod
            except ImportError:
                mod = None
            if mod is None:
                mod_path = Path(__file__).resolve().parent / "session_start_consent_and_memory.py"
                if not mod_path.is_file():
                    return ""
                try:
                    spec = importlib.util.spec_from_file_location(mod_name, mod_path)
                    if spec is None or spec.loader is None:
                        return ""
                    loaded = importlib.util.module_from_spec(spec)
                    sys.modules[mod_name] = loaded
                    try:
                        spec.loader.exec_module(loaded)
                    except Exception:
                        sys.modules.pop(mod_name, None)
                        raise
                    mod = loaded
                    _CONSENT_AND_MEMORY_MOD = mod
                except Exception as exc:  # noqa: BLE001
                    _record_degraded_organ("session_start_consent_and_memory", exc, context="module_load", ops_dir=ops_dir)
                    return ""
    runner = getattr(mod, "run_session_start_hook", None)
    if not callable(runner):
        return ""
    resolved_shifts_dir = _resolve_shifts_dir_for_session(ws_root, cfg=cfg)
    t_cm0 = time.perf_counter()
    try:
        try:
            res = runner(
                ws_root,
                trigger=trigger,
                conversation_id=cid or None,
                shifts_dir=resolved_shifts_dir,
                task_context=task_context,
                record_ledger=record_ledger,
            )
        except TypeError:
            res = runner(
                ws_root,
                trigger=trigger,
                conversation_id=cid or None,
                task_context=task_context,
            )
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("session_start_consent_and_memory", exc, context="session_start", ops_dir=ops_dir)
        return ""
    if not isinstance(res, dict):
        return ""
    ctx = str(res.get("additionalContext") or "").strip()
    if ledger_collector is not None:
        ts_iso = now_iso or datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
        exec_id = execution_id or f"ss_{hashlib.sha256(ts_iso.encode('utf-8')).hexdigest()[:12]}"
        cm_ms = round((time.perf_counter() - t_cm0) * 1000.0, 3)
        ledger_collector.extend(_make_session_ledger_records(
            "session_start_consent_and_memory", effective=bool(ctx), execution_id=exec_id, now_iso=ts_iso,
            kind="hook", detail={"chars": len(ctx), "elapsed_ms": cm_ms},
        ))
        cm = res.get("cone_memory")
        if isinstance(cm, dict) and cm.get("available"):
            ledger_collector.extend(_make_session_ledger_records(
                "memory_cone_injector", effective=bool(cm.get("effective")) and int(cm.get("chars") or 0) > 0,
                execution_id=exec_id, now_iso=ts_iso, kind="memory_organ",
                detail={k: int(cm.get(k) or 0) for k in ("glob_count", "chars", "ppr_hits", "pheromone_hits", "scar_hits")}
                | {"elapsed_ms": float(cm.get("elapsed_ms") or 0.0)},
            ))
        gy = res.get("graveyard_cells")
        if isinstance(gy, dict) and gy.get("invoked"):
            ledger_collector.extend(_make_session_ledger_records(
                "graveyard_cells", effective=bool(gy.get("effective")) and int(gy.get("scar_hits") or 0) > 0,
                execution_id=exec_id, now_iso=ts_iso, kind="memory_organ",
                detail={"scar_hits": int(gy.get("scar_hits") or 0), "chars": int(gy.get("chars") or 0),
                        "source": str(gy.get("source") or "graveyard_cells"), "elapsed_ms": float(gy.get("elapsed_ms") or 0.0)},
            ))
        fo = res.get("federation_onboarding")
        if isinstance(fo, dict) and fo.get("available"):
            fo_chars = int(fo.get("chars") or 0)
            ledger_collector.extend(_make_session_ledger_records(
                "federation_consent", effective=bool(fo.get("should_prompt")) and fo_chars > 0,
                execution_id=exec_id, now_iso=ts_iso, kind="organ",
                detail={"consent_state": str(fo.get("consent_state") or "unknown"), "should_prompt": bool(fo.get("should_prompt")), "chars": fo_chars},
            ))
    return ctx


def _build_session_injection_with_pending(
    payload: dict[str, Any],
) -> tuple[dict[str, Any], list[tuple[Path, dict[str, Any]]]]:
    pending_inbox_writes: list[tuple[Path, dict[str, Any]]] = []
    event = _hook_envelope.parse_hook_event(payload, default_event="SessionStart")
    harness = str(_event_field(event, "harness", "antigravity") or "antigravity")
    event_type = str(_event_field(event, "event_type", "SessionStart") or "SessionStart")
    ws_paths = _event_field(event, "workspace_paths", None)
    if not isinstance(ws_paths, list):
        ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    cwd = _event_field(event, "cwd", None)
    if not isinstance(cwd, str):
        cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    artifact_dir = _event_field(event, "artifact_dir", None) or payload.get("artifactDirectoryPath")
    cid = str(_event_field(event, "conversation_id", "") or "").strip()
    if not cid:
        cid = str(payload.get("conversationId") or payload.get("conversation_id") or payload.get("session_id") or "").strip()

    # pcp_engine reads user config on import. Keep it inside main()'s error boundary.
    pcp_engine = _load_script_module("pcp_engine")
    ws_root = pcp_engine.resolve_workspace_root(cwd, ws_paths)
    if ws_root is None:
        return {}, pending_inbox_writes
    ops_dir = ws_root / ".ops"
    if not ops_dir.is_dir():
        return {}, pending_inbox_writes

    env_plugin_root = os.environ.get("PLUGIN_ROOT")
    plugin_root = env_plugin_root or str(Path(__file__).resolve().parent.parent)
    cfg = config_loader.load_config(ws_root)
    org_name = str(cfg.get("org_name") or "Fractalpus").upper()
    header_bits = [f"[{org_name} LIVE MISSION BRIEF | workspace={ws_root} | plugin={plugin_root}]"]
    update_banner = read_cached_update_banner(ws_root, plugin_root=Path(plugin_root))
    if update_banner:
        header_bits.append(update_banner)
    try:
        parity_alert = read_cached_parity_alert(ws_root, plugin_root=Path(plugin_root))
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("parity_alert", exc, context="session_start", ops_dir=ops_dir)
        parity_alert = ""
    if parity_alert:
        header_bits.append(parity_alert)
    try:
        auto_sync_banner = auto_sync_plugin_if_needed(
            plugin_dir=Path(env_plugin_root) if env_plugin_root else None
        )
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("auto_sync_plugin", exc, context="session_start", ops_dir=ops_dir)
        auto_sync_banner = ""
    if auto_sync_banner:
        header_bits.append(auto_sync_banner)
    compounding_heartbeat = build_compounding_heartbeat()
    if org_vitals is not None:
        try:
            vitals_report = org_vitals.run_vitals(repo_root=ws_root, fast_local_only=True)
            vitals_banner = org_vitals.format_vitals_banner(vitals_report)
            if vitals_banner:
                header_bits.append(vitals_banner)
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("org_vitals", exc, context="run_vitals", ops_dir=ops_dir)
    astra_banner = build_astra_pass1_banner(ws_root)
    if astra_banner:
        header_bits.append(astra_banner)
    board_drift_banner = format_board_audit_digest(_read_board_audit_cache(ws_root))
    if board_drift_banner:
        header_bits.append(board_drift_banner)
    header_prefix = "\n".join(header_bits)

    # Fail closed if `.ops/MISSION.json` is missing or unreadable!
    mission_path = ops_dir / "MISSION.json"
    if not mission_path.is_file():
        msg = (
            f"{header_prefix}\n"
            "Notice: `.ops/MISSION.json` is missing — live board NOT auto-injected (fail-closed authority). "
            "Run `/init-org` or create a valid `.ops/MISSION.json` before relying on `.ops/CURRENT.md`.\n"
            f"{_AUTONOMIC_REFLEX}\n"
            f"{compounding_heartbeat}"
        )
        return (
            _hook_envelope.format_hook_response(harness=harness, event_type=event_type, system_message=msg),
            pending_inbox_writes,
        )

    try:
        mission = json.loads(mission_path.read_text(encoding="utf-8-sig"))
    except Exception:
        msg = (
            f"{header_prefix}\n"
            "Notice: `.ops/MISSION.json` is invalid JSON — live board NOT injected.\n"
            f"{_AUTONOMIC_REFLEX}\n"
            f"{compounding_heartbeat}"
        )
        return (
            _hook_envelope.format_hook_response(harness=harness, event_type=event_type, system_message=msg),
            pending_inbox_writes,
        )

    ok, reason = validate_mission_authority(mission, ws_root)
    if not ok:
        msg = (
            f"{header_prefix}\n"
            f"Notice: `.ops/MISSION.json` does NOT govern this session ({reason}). "
            "Verify live git/PR state and run `/init-org` or update `.ops/MISSION.json` if starting a new campaign.\n"
            f"{_AUTONOMIC_REFLEX}\n"
            f"{compounding_heartbeat}"
        )
        return (
            _hook_envelope.format_hook_response(harness=harness, event_type=event_type, system_message=msg),
            pending_inbox_writes,
        )

    rev = mission.get("revision", "?")
    auth = mission.get("authorized_by", "unknown")
    updated = mission.get("updated_utc", "unknown")
    header_bits.append(f"Authority: status=active rev={rev} authorized_by={auth} updated_utc={updated}")
    try:
        rev64_hydration = build_rev64_hydration_block(
            ws_root,
            plugin_root=Path(plugin_root),
            include_parity_alert=False,
        )
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("rev64_hydration", exc, context="session_start", ops_dir=ops_dir)
        rev64_hydration = ""
    if rev64_hydration:
        header_bits.append(rev64_hydration)

    l0_m = config_loader.resolve_model("l0", cfg=cfg)
    l1_m = config_loader.resolve_model("l1", cfg=cfg)
    l2_m = config_loader.resolve_model("l2", cfg=cfg)
    sub_m = config_loader.resolve_model("subagent", cfg=cfg)
    worker_m = config_loader.resolve_model("worker", cfg=cfg)
    bm = cfg.get("banned_models") or {}
    univ_banned = ", ".join(str(x) for x in (bm.get("universal_substrings") or []))
    banned_clause = f" (banned: {univ_banned})" if univ_banned else ""
    sw_label = f"worker={worker_m}, subagent={sub_m}" if worker_m != sub_m else f"default subagent/worker={sub_m}"
    header_bits.append(
        f"Model Routing Mandate: L0={l0_m} | default L1={l1_m} | default L2={l2_m} | {sw_label}{banned_clause}."
    )
    if hasattr(config_loader, "resolve_topology"):
        topo = config_loader.resolve_topology(cfg=cfg)
    else:
        raw_topo = cfg.get("topology") if isinstance(cfg.get("topology"), dict) else {}
        topo = {
            "max_parallel_l1": raw_topo.get("max_parallel_l1"),
            "max_parallel_l2_per_l1": raw_topo.get("max_parallel_l2_per_l1"),
            "max_workers_per_l2": raw_topo.get("max_workers_per_l2"),
            "forbid_direct_code_edits_at": raw_topo.get("forbid_direct_code_edits_at", ["L0", "L1"]),
        }
    max_l1 = "unlimited" if not topo.get("max_parallel_l1") else topo["max_parallel_l1"]
    max_l2 = "unlimited" if not topo.get("max_parallel_l2_per_l1") else topo["max_parallel_l2_per_l1"]
    max_wk = "unlimited" if not topo.get("max_workers_per_l2") else topo["max_workers_per_l2"]
    no_edit = ",".join(str(x).upper() for x in (topo.get("forbid_direct_code_edits_at") or ["l0", "l1"]))
    header_bits.append(
        f"Fractal Topology Mandate (limits: {max_l1} L1 | {max_l2} L2/L1 | {max_wk} workers/L2; no direct code edits at {no_edit}): "
        "Spawn L1/L2 via `fractalpus bus launch-one --level <L1|L2> --slot <slot> --title \"<title>\" --epic <N> --issue <M> --brief-file <brief.md> --output-dir <dir>` "
        "and L2 workers via `swarm{action:\"add\", workspace:\"inherit\"}`. WHY Fractalpus Parallelism Works:\n"
        "- Isolated context windows & zero context rot across independent conversations.\n"
        "- Independent `/swarm` boards at every level (zero cross-talk, reactive wakeup).\n"
        f"- True massive parallel fan-out across `L0 -> L1 -> L2 -> worker` ({max_l1} x {max_l2} x {max_wk})."
    )
    peer_swarms = config_loader.resolve_peer_swarms(cfg=cfg)
    for peer in peer_swarms:
        if isinstance(peer, dict) and str(peer.get("owner_label") or "").strip():
            pname = str(peer.get("name") or peer["owner_label"])
            proles = ",".join(str(r) for r in (peer.get("roles") or []))
            olb = str(peer["owner_label"]).strip()
            min_ft = int(peer.get("min_ready_feature_tickets") or 2)
            r_iss = peer.get("relay_issue")
            relay_txt = f" | relay=#{r_iss}" if r_iss else ""
            header_bits.append(
                f"Peer-Swarm Co-Ownership Mandate ({pname} | roles={proles} | label={olb} | min_feature_lanes={min_ft}{relay_txt}): "
                f"NEVER hog the backlog or relegate {pname} to docs/hygiene grunt work! Keep >= {min_ft} unblocked, first-class "
                f"feature tickets (`{olb}`, non-hygiene) curated on GitHub Issues (`fractalpus bus` mechanically blocks "
                f"local L1/L2 launches if peer feature lanes drop below {min_ft} or if you poach `{olb}`!), and post crisp SHA + lane updates on the relay at every wave."
            )
    gh_repo = config_loader.resolve_github_repo(cfg=cfg)
    if gh_repo:
        header_bits.append(
            f"GitHub Board Mandate (repo={gh_repo}): Plan on GitHub Epics & Sub-Issues (`fractalpus board`) BEFORE spawning waves; "
            f"run `fractalpus board` on wake-up, bind every L1/L2 to a distinct "
            "`--epic <N> --issue <M>` + disjoint file boundary (`fractalpus bus` enforces this!), and sync status & receipts "
            "on claim (`in-progress`), PR open (`in-review`, required with `gh_issue_updated: true` before `DONE.json` validates!), "
            "and merge (`close`/SHA)."
        )
    else:
        header_bits.append(
            "GitHub Issues Planning Law: Plan on GitHub Epics & Sub-Issues (`fractalpus board`) BEFORE spawning waves; "
            "bind every L1/L2 to a distinct `--epic <N> --issue <M>` + disjoint file boundary; "
            "sync status & receipts on claim (`in-progress`), PR open (`in-review`), and merge (`close`/SHA). "
            "(Set `github.repo` in `.ops/fractalpus.json` to enable hard pre-launch enforcement.)"
        )
    header_bits.append(
        "Research-First & RSI Mandate: For non-trivial epics, run Phase 1 read-only scouts "
        "(researcher+architect+skeptic -> disjoint plan.md) via `/research-plan` BEFORE editing code; "
        "keep coordinators razor-thin (<30 steps/wave) via `chief_of_staff` (`/ops-delegate`); "
        "capture wave lessons in `/rsi-loop`."
    )
    portfolio_digest = build_strategic_portfolio_digest(ws_root, cfg=cfg)
    if portfolio_digest:
        header_bits.append(portfolio_digest)
    header_bits.append(_AUTONOMIC_REFLEX)
    header_bits.append(compounding_heartbeat)
    header_bits.append(build_triad_readiness_hint())
    t_ss0 = time.perf_counter()
    ss_now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%S.%fZ")
    ss_exec_id = f"ss_{hashlib.sha256(f'{ss_now_iso}:{cid}:{ws_root}'.encode('utf-8')).hexdigest()[:12]}"
    ledger_batch: list[dict[str, Any]] = []

    ghost_hands_hint = build_ghost_hands_readiness_hint(ws_root)
    if ghost_hands_hint:
        header_bits.append(ghost_hands_hint)

    t_pr0 = time.perf_counter()
    pareto_hint = build_pareto_radar_hint(ws_root)
    if _PARETO_LAST_INVOKED:
        ledger_batch.extend(_make_session_ledger_records(
            "pareto_radar", effective=bool(pareto_hint), execution_id=ss_exec_id, now_iso=ss_now_iso,
            detail={"package": "fractalpus.vitals", "chars": len(pareto_hint), "elapsed_ms": round((time.perf_counter() - t_pr0) * 1000.0, 3)},
        ))
    autopilot_hint = build_autopilot_readiness_hint(ws_root)
    if pareto_hint and autopilot_hint:
        header_bits.append(f"{pareto_hint} | {autopilot_hint}")
    elif pareto_hint:
        header_bits.append(pareto_hint)
    elif autopilot_hint:
        header_bits.append(autopilot_hint)

    t_ep0 = time.perf_counter()
    epistemic_hint = build_epistemic_turn0_hint(ws_root, budget_ms=10.0, scan_tablets=True)
    if os.environ.get("FRACTALPUS_DISABLE_EPISTEMIC_HINT") != "1":
        ledger_batch.extend(_make_session_ledger_records(
            "epistemic", effective=bool(epistemic_hint), execution_id=ss_exec_id, now_iso=ss_now_iso,
            detail={"chars": len(epistemic_hint), "elapsed_ms": round((time.perf_counter() - t_ep0) * 1000.0, 3)},
        ))
    if epistemic_hint:
        header_bits.append(epistemic_hint)

    current_path, board_status = pcp_engine.resolve_validated_board_path(ws_root)
    if board_status == "board_path_escapes_workspace":
        return {}, pending_inbox_writes

    body = ""
    if board_status == "ok" and current_path is not None:
        try:
            body = current_path.read_text(encoding="utf-8", errors="replace").strip()
        except OSError:
            body = ""
        if body:
            max_chars = int(config_loader.resolve_shift_budgets(cfg=cfg).get("max_current_chars", MAX_CURRENT_CHARS))
            staleness_banner = _get_current_staleness_banner(ws_root, body)
            body = _truncate_current_md(body, max_chars, current_path.name)
            if staleness_banner:
                body = f"{staleness_banner}\n\n{body}"

    t_pc0 = time.perf_counter()
    portal_reflex_hint = build_portal_skill_reflex_hint(ws_root, task_context=body)
    if _PORTAL_COMPOSER_MOD is not None:
        ledger_batch.extend(_make_session_ledger_records(
            "portal_composer", effective=bool(portal_reflex_hint), execution_id=ss_exec_id, now_iso=ss_now_iso,
            detail={"chars": len(portal_reflex_hint), "elapsed_ms": round((time.perf_counter() - t_pc0) * 1000.0, 3)},
        ))
    if portal_reflex_hint:
        header_bits.append(portal_reflex_hint)

    t_hr0 = time.perf_counter()
    hipporag_hint = build_hipporag_preflight_hint(ws_root, task_context=body, budget_ms=15.0)
    if _HIPPORAG_LAST_INVOKED:
        ledger_batch.extend(_make_session_ledger_records(
            "hipporag_scars", effective=bool(hipporag_hint), execution_id=ss_exec_id, now_iso=ss_now_iso,
            kind="memory_organ", detail={"chars": len(hipporag_hint), "elapsed_ms": round((time.perf_counter() - t_hr0) * 1000.0, 3)},
        ))
    if hipporag_hint:
        header_bits.append(hipporag_hint)

    if not body and not (ws_root / ".ops" / "bus_inbox").is_dir() and not (ws_root / ".ops" / "bus_watches.json").is_file():
        return {}, pending_inbox_writes

    # F-1 / F-9: Durable bus inbox consumption (§4 complete lifecycle, lock-protected, safe_cid, deferred writes)
    safe_id = _hook_envelope.safe_cid(cid) if cid else ""
    if safe_id:
        inbox_dir = ws_root / ".ops" / "bus_inbox"
        if inbox_dir.is_dir():
            inbox_entries: list[str] = []
            now_utc = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
            lock_path = inbox_dir / f".{safe_id}.lock"
            with _hook_envelope.file_lock(lock_path, timeout_s=0.5):
                msg_files = sorted(inbox_dir.glob(f"{safe_id}_*.json"))
                loaded_msgs: list[tuple[Path, dict[str, Any]]] = []
                superseded_ids: set[str] = set()
                already_handled_keys: set[str] = set()
                for msg_path in msg_files:
                    msg_data = _hook_envelope.read_json_file(msg_path, None)
                    if not isinstance(msg_data, dict):
                        continue
                    loaded_msgs.append((msg_path, msg_data))
                    sup_id = str(msg_data.get("supersedes_id") or "").strip()
                    if sup_id:
                        superseded_ids.add(sup_id)
                    st = str(msg_data.get("status") or "").strip().lower()
                    if st in ("delivered", "acknowledged"):
                        dedup_key = str(msg_data.get("idempotency_key") or msg_data.get("message_id") or msg_data.get("id") or "").strip()
                        if dedup_key:
                            already_handled_keys.add(dedup_key)

                seen_keys: set[str] = set(already_handled_keys)
                for msg_path, msg_data in loaded_msgs:
                    st = str(msg_data.get("status") or "").strip().lower()
                    if st not in ("queued", "unread", "notified"):
                        continue
                    msg_id = str(msg_data.get("message_id") or msg_data.get("id") or msg_path.stem).strip()
                    if msg_id in superseded_ids:
                        continue
                    dedup_key = str(msg_data.get("idempotency_key") or msg_id).strip()
                    if dedup_key and dedup_key in seen_keys:
                        continue
                    if dedup_key:
                        seen_keys.add(dedup_key)

                    sender = str(msg_data.get("from") or msg_data.get("sender") or "bus").strip()
                    subj = str(msg_data.get("subject") or msg_data.get("kind") or msg_path.name).strip()
                    ts = str(msg_data.get("timestamp") or msg_data.get("created_utc") or "").strip()
                    sup_id = str(msg_data.get("supersedes_id") or "").strip()
                    body_text = str(msg_data.get("body") or msg_data.get("message") or "").strip()

                    meta_parts = [f"id={msg_id}", f"from={sender}"]
                    if ts:
                        meta_parts.append(f"ts={ts}")
                    if sup_id:
                        meta_parts.append(f"supersedes={sup_id}")
                    header_line = f"- [{ ' | '.join(meta_parts) }] {subj}"

                    updated_data = dict(msg_data)
                    if len(body_text) <= 4000:
                        entry = f"- [{sender}] {subj}: {body_text}" if body_text else f"- [{sender}] {subj}"
                        updated_data["status"] = "delivered"
                        updated_data["delivered_utc"] = now_utc
                    else:
                        preview = body_text[:400].replace("\n", " ").rstrip()
                        entry = (
                            f"{header_line}\n"
                            f"  [TRUNCATED: {len(body_text)} chars > 4000] Preview: {preview}...\n"
                            f"  File: {msg_path}\n"
                            f"  Full read & ack: fractalpus bus inbox --cid {safe_id} --full --ack"
                        )
                        updated_data["status"] = "notified"
                        updated_data["notified_utc"] = now_utc

                    updated_data["delivery_attempts"] = int(msg_data.get("delivery_attempts") or 0) + 1
                    updated_data["last_surfaced_utc"] = now_utc
                    updated_data["last_surfaced_by"] = "session_start"
                    inbox_entries.append(entry)
                    pending_inbox_writes.append((msg_path, updated_data))
            if inbox_entries:
                header_bits.append("[DURABLE BUS INBOX]\n" + "\n".join(inbox_entries))

    # E7 Comms v2 inbox auto-drain (fail-open, bounded to <=2000 chars)
    cid_val = str(safe_id or cid or "").strip()
    if cid_val and ops_dir.is_dir():
        try:
            from fractalpus.comms import drain_inbox_for_session_start

            sc_role = ""
            sc_slot = ""
            sc_level = ""
            try:
                resolved_card, _, _ = pcp_engine.resolve_shift_card(
                    conversation_id=cid,
                    artifact_dir=artifact_dir,
                    cwd=ws_root,
                )
                if isinstance(resolved_card, dict):
                    sc_role = str(resolved_card.get("role") or "").strip()
                    sc_slot = str(resolved_card.get("slot") or "").strip()
                    sc_level = str(resolved_card.get("level") or "").strip()
            except Exception:  # noqa: BLE001
                pass

            comms_res = drain_inbox_for_session_start(
                cid_val,
                role=sc_role,
                slot=sc_slot,
                level=sc_level,
                ops_dir=ops_dir,
            )
            if isinstance(comms_res, dict) and int(comms_res.get("drained_count") or 0) > 0:
                rendered = str(comms_res.get("rendered_summary") or "").strip()
                if rendered:
                    if len(rendered) > 2000:
                        rendered = rendered[:1997] + "..."
                    header_bits.append("[COMMS V2 INBOX]\n" + rendered)
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("comms_v2_inbox", exc, context="session_start_drain", ops_dir=ops_dir)

    # F-1 / F-9: Active bus watches re-arming & §5 fast watch recovery
    watches_path = ws_root / ".ops" / "bus_watches.json"
    if watches_path.is_file():
        try:
            obs_mod = _load_script_module("org_bus_supervisor")
            restore_fn = getattr(obs_mod, "restore_persisted_watches", None)
            if callable(restore_fn):
                restore_fn(watches_path=watches_path, repo_root=ws_root)
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("org_bus_supervisor", exc, context="restore_watches", ops_dir=ops_dir)
        try:
            now_ts = time.time()
            raw_watches = _hook_envelope.read_json_file(watches_path, None)
            pruned_watches, did_prune = _prune_stale_bus_watches_obj(raw_watches, now_ts=now_ts)
            if did_prune:
                try:
                    _hook_envelope.atomic_write_json(watches_path, pruned_watches)
                except Exception as exc:  # noqa: BLE001
                    _record_degraded_organ("bus_watches", exc, context="prune_write", ops_dir=ops_dir)
                raw_watches = pruned_watches
            watch_list = _extract_watch_entries(raw_watches)
            rearm_lines: list[str] = []
            for w in watch_list:
                if not _is_watch_entry_live(w, now_ts=now_ts):
                    continue
                w_cid = str(w.get("conversation_id") or w.get("cid") or "").strip()
                w_id = str(w.get("id") or w.get("watch_id") or "").strip()
                if w_cid:
                    rearm_lines.append(
                        f"- [Rev 43 Push-First Comms v2] Child {w_cid} pushes completion via "
                        "native `send_message` / `fractalpus bus send`; ensure singleton OS "
                        "heartbeat_supervisor is running (`fractalpus autopilot start --background --subsystems heartbeat`)."
                    )
                elif w_id:
                    rearm_lines.append(
                        f"- [Rev 43 Push-First Comms v2] Watch {w_id} superseded by push-first "
                        "Comms v2 (`send_message` / `fractalpus bus send` + singleton OS "
                        "`fractalpus autopilot start --background --subsystems heartbeat`)."
                    )
                else:
                    rearm_lines.append(
                        "- [Rev 43 Push-First Comms v2] Use native `send_message` / "
                        "`fractalpus bus send` + singleton OS `fractalpus autopilot start "
                        "--background --subsystems heartbeat` (no per-agent polling loops)."
                    )
            if rearm_lines:
                header_bits.append("[ACTIVE BUS WATCHES]\n" + "\n".join(rearm_lines))
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("bus_watches", exc, context="read_watches", ops_dir=ops_dir)

    # F-1 / F-9: Compact 1-line capability/config-skew & SmartScript hint (degrades cleanly)
    try:
        if org_vitals is not None and hasattr(org_vitals, "format_compact_hint"):
            hint = str(org_vitals.format_compact_hint(ws_root) or "").strip()
            if hint:
                header_bits.append(hint)
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("org_vitals", exc, context="format_compact_hint", ops_dir=ops_dir)

    # Action-time capability & SmartScript index (fail-soft if unavailable)
    try:
        from fractalpus import capability_discovery as _cap_discovery

        try:
            _cap_index = _cap_discovery.build_action_time_capability_index(
                ws_root,
                task_context=body,
            )
        except TypeError:
            _cap_index = _cap_discovery.build_action_time_capability_index(ws_root)

        if isinstance(_cap_index, dict):
            _prompt_block = str(_cap_index.get("prompt_block") or "").strip()
            if _prompt_block:
                header_bits.append(_prompt_block)
            else:
                _hints = _cap_index.get("decision_hints")
                _hint_parts: list[str] = []
                if isinstance(_hints, list):
                    _hint_parts = [str(h).strip() for h in _hints if str(h).strip()]
                if not _hint_parts:
                    _scripts = _cap_index.get("smartscripts")
                    if isinstance(_scripts, list) and _scripts:
                        _enabled = [
                            str(s.get("skill_id"))
                            for s in _scripts
                            if isinstance(s, dict) and s.get("enabled") and not s.get("degraded") and s.get("skill_id")
                        ]
                        if _enabled:
                            _hint_parts.append(f"SmartScripts({len(_enabled)}): {', '.join(_enabled[:5])}")
                    _caps = _cap_index.get("capabilities")
                    if isinstance(_caps, dict) and _caps:
                        _enabled_caps = sorted(str(k) for k, v in _caps.items() if v)
                        if _enabled_caps:
                            _hint_parts.append(f"Capabilities: {', '.join(_enabled_caps[:6])}")
                if _hint_parts:
                    header_bits.append("[CAPABILITY INDEX] " + " | ".join(_hint_parts))
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("capability_discovery", exc, context="session_start", ops_dir=ops_dir)

    # Codex registers hooks/session_start_consent_and_memory.py directly in .codex/hooks.json;
    # avoid double-dispatching recall, context, and ledger receipts on Codex.
    if harness != "codex":
        try:
            _cm_ctx = _dispatch_optional_consent_and_memory(
                ws_root,
                cid=cid,
                trigger=event_type,
                task_context=body,
                ops_dir=ops_dir,
                cfg=cfg,
                record_ledger=False,
                ledger_collector=ledger_batch,
                execution_id=ss_exec_id,
                now_iso=ss_now_iso,
            )
            if _cm_ctx:
                header_bits.append(_cm_ctx)
        except Exception as exc:  # noqa: BLE001
            _record_degraded_organ("session_start_consent_and_memory", exc, context="session_start", ops_dir=ops_dir)

    # F-5 / F-17: Bootstrap-to-Official-L0 auto-spawn & archive directive + L0 [RSI-SCORECARD] banner
    try:
        resolved_card, card_source, _ = pcp_engine.resolve_shift_card(
            conversation_id=cid,
            artifact_dir=artifact_dir,
            cwd=ws_root,
        )
        card_level = (
            str(resolved_card.get("level") or "").strip().upper()
            if isinstance(resolved_card, dict)
            else ""
        )
        if card_source == "interactive_default" or card_level == "L0":
            scorecard_banner = build_rsi_scorecard_banner(ws_root)
            if scorecard_banner:
                header_bits.append(scorecard_banner)
        if card_source == "interactive_default" and not any("[STRATEGIC PORTFOLIO" in b for b in header_bits):
            header_bits.append(
                '[BOOTSTRAP-TO-OFFICIAL-L0] Interactive chat has no bus-created L0 shift card. '
                'Upon receiving a substantive mission from the user: '
                '(1) immediately say "Got it — spawning an official pinned [L0] to own this mission", '
                '(2) spawn a real bus-created pinned [L0] via `fractalpus bus launch-one --level L0 ...` carrying the full mission, and '
                '(3) retire/archive this bootstrap chat after `[HANDOFF_ACK]`.'
            )
    except Exception as exc:  # noqa: BLE001
        _record_degraded_organ("pcp_shift_card", exc, context="bootstrap_check", ops_dir=ops_dir)

    msg = ("\n".join(header_bits) + "\n\n" + body) if body else "\n".join(header_bits)
    ss_elapsed_ms = round((time.perf_counter() - t_ss0) * 1000.0, 3)
    ledger_batch.extend(
        _make_session_ledger_records(
            "session_start",
            effective=bool(msg.strip()),
            execution_id=ss_exec_id,
            now_iso=ss_now_iso,
            kind="hook",
            detail={"chars": len(msg), "harness": harness, "event_type": event_type, "elapsed_ms": ss_elapsed_ms},
        )
    )
    _append_session_ledger_batch(ops_dir, ledger_batch)
    response = _hook_envelope.format_hook_response(harness=harness, event_type=event_type, system_message=msg)
    return response, pending_inbox_writes


def build_session_injection(payload: dict[str, Any]) -> dict[str, Any]:
    response, pending_inbox_writes = _build_session_injection_with_pending(payload)
    if pending_inbox_writes:
        _commit_pending_inbox_writes(pending_inbox_writes)
    return response


def _run_self_test() -> int:
    global _refresh_mega_epics_from_gh
    orig_refresh = _refresh_mega_epics_from_gh
    gh_calls: list[str] = []
    mock_result: dict[str, Any] | None = None

    def _mock_refresh(gh_repo: str, *, timeout: float = PORTFOLIO_REFRESH_TIMEOUT_SEC) -> dict[str, Any] | None:
        _ = timeout
        gh_calls.append(gh_repo)
        return mock_result

    orig_no_sync = os.environ.get("FRACTALPUS_NO_AUTO_PLUGIN_SYNC")
    orig_user_config = os.environ.get("FRACTALPUS_USER_CONFIG")
    _refresh_mega_epics_from_gh = _mock_refresh
    try:
        os.environ["FRACTALPUS_NO_AUTO_PLUGIN_SYNC"] = "1"
        with tempfile.TemporaryDirectory() as td:
            os.environ["FRACTALPUS_USER_CONFIG"] = str(Path(td) / "__no_user_config__.json")
            root = Path(td) / "demo_repo"
            ops = root / ".ops"
            ops.mkdir(parents=True)
            (ops / "CURRENT.md").write_text("# Current Mission\nShip v1 cleanly.", encoding="utf-8")

            # 1. Missing MISSION.json -> fails closed (NEVER injects CURRENT.md!), still injects reflex
            r_nomiss = build_session_injection({"cwd": str(root)})
            txt_nm = r_nomiss["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "missing" in txt_nm.lower() and "Ship v1 cleanly." not in txt_nm, r_nomiss
            assert _AUTONOMIC_REFLEX in txt_nm and "Research-First & RSI Mandate" not in txt_nm, r_nomiss

            # 1b. Invalid JSON MISSION.json -> fails closed, still injects reflex
            (ops / "MISSION.json").write_text("{not valid json", encoding="utf-8")
            r_badjson = build_session_injection({"cwd": str(root)})
            txt_bj = r_badjson["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "invalid json" in txt_bj.lower() and "Ship v1 cleanly." not in txt_bj, r_badjson
            assert _AUTONOMIC_REFLEX in txt_bj and "Research-First & RSI Mandate" not in txt_bj, r_badjson

            # 2. Active exact matching scope -> injects .ops/CURRENT.md
            (ops / "MISSION.json").write_text(
                json.dumps({
                    "status": "active", "scope_repo": ".", "revision": 3,
                    "authorized_by": "human", "superseded_by": None, "updated_utc": "2026-12-17T22:00:00Z",
                }),
                encoding="utf-8",
            )
            r_ok = build_session_injection({"cwd": str(root)})
            assert "Ship v1 cleanly." in r_ok["injectSteps"][0]["systemMessage"]["systemMessage"], r_ok

            # 3. Custom `current_state_path` inside workspace works; escaping workspace fails closed
            (root / "ops").mkdir()
            (root / "ops" / "CURRENT-STATE.md").write_text("# Custom Board\nAlt path works.", encoding="utf-8")
            (ops / "ORG_CONFIG.json").write_text(json.dumps({"current_state_path": "ops/CURRENT-STATE.md"}), encoding="utf-8")
            r_alt = build_session_injection({"cwd": str(root)})
            assert "Alt path works." in r_alt["injectSteps"][0]["systemMessage"]["systemMessage"], r_alt

            (ops / "ORG_CONFIG.json").write_text(json.dumps({"current_state_path": "../outside.md"}), encoding="utf-8")
            assert build_session_injection({"cwd": str(root)}) == {}
            (ops / "ORG_CONFIG.json").unlink()

            # 4. Superseded (string OR malformed non-string) -> fails closed
            for bad_sup in ("mission-v2", 42, True):
                (ops / "MISSION.json").write_text(
                    json.dumps({"status": "active", "scope_repo": ".", "superseded_by": bad_sup}),
                    encoding="utf-8",
                )
                r_sup = build_session_injection({"cwd": str(root)})
                txt_sup = r_sup["injectSteps"][0]["systemMessage"]["systemMessage"]
                assert "Ship v1 cleanly." not in txt_sup, (bad_sup, r_sup)
                assert _AUTONOMIC_REFLEX in txt_sup and "Research-First & RSI Mandate" not in txt_sup, (bad_sup, r_sup)

            # 5. Parent or child scope_repo spoofing -> fails closed (exact equality!)
            for bad_scope in (str(Path(td)), str(root / "subdir")):
                (ops / "MISSION.json").write_text(
                    json.dumps({"status": "active", "scope_repo": bad_scope, "superseded_by": None}),
                    encoding="utf-8",
                )
                r_mis = build_session_injection({"cwd": str(root)})
                assert "scope_mismatch" in r_mis["injectSteps"][0]["systemMessage"]["systemMessage"], (bad_scope, r_mis)

            # 6. .ops/fractalpus.json `github` block injects mandatory GitHub Board banner
            (ops / "MISSION.json").write_text(
                json.dumps({"status": "active", "scope_repo": ".", "revision": 4, "authorized_by": "human", "superseded_by": None}),
                encoding="utf-8",
            )
            (ops / "fractalpus.json").write_text(
                json.dumps({
                    "github": {
                        "repo": "owner/repo",
                        "peer_swarms": [{"name": "Partner Swarm", "roles": ["build", "qa"], "owner_label": "owner:partner-swarm", "min_ready_feature_tickets": 2, "relay_issue": 1}],
                    },
                }),
                encoding="utf-8",
            )
            r_gh = build_session_injection({"cwd": str(root)})
            msg_gh = r_gh["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "GitHub Board Mandate (repo=owner/repo)" in msg_gh, r_gh
            assert "Epics & Sub-Issues" in msg_gh and "fractalpus board" in msg_gh, r_gh
            _cfg_gh = config_loader.load_config(root)
            _exp_l0 = config_loader.resolve_model("l0", cfg=_cfg_gh)
            _exp_l1 = config_loader.resolve_model("l1", cfg=_cfg_gh)
            _exp_l2 = config_loader.resolve_model("l2", cfg=_cfg_gh)
            assert f"Model Routing Mandate: L0={_exp_l0} | default L1={_exp_l1} | default L2={_exp_l2} |" in msg_gh, r_gh
            assert "Fractal Topology Mandate" in msg_gh, r_gh
            assert "fractalpus bus launch-one" in msg_gh, r_gh
            assert "org_bus.py" not in msg_gh and "gh_board.py" not in msg_gh, r_gh
            assert "Peer-Swarm Co-Ownership Mandate (Partner Swarm" in msg_gh, r_gh
            assert _AUTONOMIC_REFLEX in msg_gh, r_gh
            assert "Research-First & RSI Mandate" in msg_gh, r_gh

            # 7. Uninitialized repo -> silent {}
            plain = Path(td) / "plain_repo"
            (plain / ".git").mkdir(parents=True)
            assert build_session_injection({"cwd": str(plain)}) == {}

            # 8. Offline SemVer 2.0.0 update banner (.ops/fractalpus.lock.json)
            p_chain = [
                "1.0.0-alpha",
                "1.0.0-alpha.1",
                "1.0.0-alpha.beta",
                "1.0.0-beta",
                "1.0.0-beta.2",
                "1.0.0-beta.11",
                "1.0.0-rc.1",
                "1.0.0",
            ]
            for idx in range(len(p_chain) - 1):
                a_sv = _parse_semver(p_chain[idx])
                b_sv = _parse_semver(p_chain[idx + 1])
                assert a_sv is not None and b_sv is not None
                assert _compare_semver(a_sv, b_sv) == -1, (p_chain[idx], p_chain[idx + 1])
                assert _compare_semver(b_sv, a_sv) == 1, (p_chain[idx + 1], p_chain[idx])
            assert _compare_semver(_parse_semver("1.2.0+build.1"), _parse_semver("1.2.0+build.2")) == 0  # type: ignore[arg-type]

            lock_path = ops / "fractalpus.lock.json"
            lock_path.write_text(
                "\ufeff" + json.dumps({"installed_version": "1.1.0", "latest_version": "1.2.0"}),
                encoding="utf-8",
            )
            assert read_cached_update_banner(root) == "[FRACTALPUS UPDATE AVAILABLE: 1.1.0 -> 1.2.0]"

            # Prerelease < release shows banner; release > prerelease suppresses
            lock_path.write_text(json.dumps({"installed_version": "1.2.0-rc.1", "latest_version": "1.2.0"}), encoding="utf-8")
            assert read_cached_update_banner(root) == "[FRACTALPUS UPDATE AVAILABLE: 1.2.0-rc.1 -> 1.2.0]"
            lock_path.write_text(json.dumps({"installed_version": "1.2.0", "latest_version": "1.2.0-rc.1"}), encoding="utf-8")
            assert read_cached_update_banner(root) == ""

            # Equal, downgrade, stale update_available flag, build metadata only, invalid, non-dict -> silent
            for bad_lock in (
                json.dumps({"installed_version": "1.2.0", "latest_version": "1.2.0", "update_available": True}),
                json.dumps({"installed_version": "1.3.0", "latest_version": "1.2.0", "update_available": True}),
                json.dumps({"installed_version": "1.2.0+b1", "latest_version": "1.2.0+b2"}),
                json.dumps({"installed_version": "dev", "latest_version": "1.2.0"}),
                json.dumps({"installed_version": "1.1.0", "latest_version": "latest"}),
                json.dumps({"installed_version": "1.1.0", "latest_version": 200}),
                json.dumps(["not", "a", "dict"]),
                "{corrupt",
            ):
                lock_path.write_text(bad_lock, encoding="utf-8")
                assert read_cached_update_banner(root) == "", bad_lock

            # Fallback to plugin.json version when installed_version/version absent
            fake_plugin = Path(td) / "fake_plugin"
            fake_plugin.mkdir()
            (fake_plugin / "plugin.json").write_text(json.dumps({"version": "1.0.5"}), encoding="utf-8")
            lock_path.write_text(json.dumps({"latest_version": "1.2.0"}), encoding="utf-8")
            assert read_cached_update_banner(root, plugin_root=fake_plugin) == "[FRACTALPUS UPDATE AVAILABLE: 1.0.5 -> 1.2.0]"

            # Banner placed before body so max_current_chars truncation NEVER clips it
            (ops / "CURRENT.md").write_text("X" * 6000, encoding="utf-8")
            lock_path.write_text(json.dumps({"installed_version": "1.1.0", "latest_version": "1.2.0"}), encoding="utf-8")
            r_upd = build_session_injection({"cwd": str(root)})
            msg_upd = r_upd["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert msg_upd.splitlines()[1] == "[FRACTALPUS UPDATE AVAILABLE: 1.1.0 -> 1.2.0]", msg_upd[:300]
            assert "truncated at" in msg_upd, msg_upd[-200:]

            # 9. Strategic Portfolio digest & starvation alarms (mocked offline)
            if True:
                # 9a. External Cold Day-1 Repo (github.repo == "") -> silent skip, zero gh calls
                (ops / "CURRENT.md").write_text("# Current Mission\nShip v1 cleanly.", encoding="utf-8")
                (ops / "fractalpus.json").write_text(json.dumps({"github": {"repo": ""}}), encoding="utf-8")
                cache_path = ops / "mega_epics_cache.json"
                if cache_path.exists():
                    cache_path.unlink()
                gh_calls.clear()
                r_ext = build_session_injection({"cwd": str(root)})
                msg_ext = r_ext["injectSteps"][0]["systemMessage"]["systemMessage"]
                assert "[STRATEGIC PORTFOLIO" not in msg_ext, msg_ext
                assert "[STARVATION ALARM]" not in msg_ext, msg_ext
                assert gh_calls == [], gh_calls

                # Restore configured github.repo for remaining portfolio tests
                (ops / "fractalpus.json").write_text(json.dumps({"github": {"repo": "owner/repo"}}), encoding="utf-8")
                now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

                # 9b. Fresh cache with non-starved mega-epic -> digest injected, no alarm, <= 1200 chars
                cache_path.write_text(
                    json.dumps({
                        "schema": "mega_epic_portfolio.v1",
                        "fetched_at": now_iso,
                        "repo": "owner/repo",
                        "mega_epics": [
                            {
                                "number": 317,
                                "title": "Mega-Epic D: Strategic Continuity & RSI",
                                "updatedAt": now_iso,
                                "labels": ["type:mega-epic", "maturity:implemented"],
                                "maturity": "IMPLEMENTED",
                                "active_children": 1,
                            }
                        ],
                    }),
                    encoding="utf-8",
                )
                gh_calls.clear()
                r_pf = build_session_injection({"cwd": str(root)})
                msg_pf = r_pf["injectSteps"][0]["systemMessage"]["systemMessage"]
                assert "[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]" in msg_pf, msg_pf
                assert "#317" in msg_pf and "IMPLEMENTED" in msg_pf, msg_pf
                assert MATURITY_LADDER in msg_pf, msg_pf
                assert "[STARVATION ALARM]" not in msg_pf, msg_pf
                assert gh_calls == [], gh_calls
                pf_digest = build_strategic_portfolio_digest(root)
                assert len(pf_digest) <= MAX_PORTFOLIO_DIGEST_CHARS, len(pf_digest)

                # 9c. Starved mega-epic via active_children == 0 -> [STARVATION ALARM]
                cache_path.write_text(
                    json.dumps({
                        "schema": "mega_epic_portfolio.v1",
                        "fetched_at": now_iso,
                        "repo": "owner/repo",
                        "mega_epics": [
                            {
                                "number": 318,
                                "title": "Orphan Mega-Epic",
                                "labels": ["type:mega-epic"],
                                "active_children": 0,
                            }
                        ],
                    }),
                    encoding="utf-8",
                )
                d_starved0 = build_strategic_portfolio_digest(root)
                assert "[STARVATION ALARM]" in d_starved0 and "#318" in d_starved0 and "STARVED" in d_starved0, d_starved0

                # 9c2. Starved mega-epic via status:starved label; active_children=None is NOT starved
                cache_path.write_text(
                    json.dumps({
                        "schema": "mega_epic_portfolio.v1",
                        "fetched_at": now_iso,
                        "repo": "owner/repo",
                        "mega_epics": [
                            {
                                "number": 319,
                                "title": "Labeled Starved Epic",
                                "labels": [{"name": "type:mega-epic"}, {"name": "status:starved"}],
                                "active_children": None,
                            },
                            {
                                "number": 320,
                                "title": "Unknown Children Not Starved",
                                "labels": [{"name": "type:mega-epic"}, {"name": "maturity:unit_verified"}],
                                "active_children": None,
                            },
                        ],
                    }),
                    encoding="utf-8",
                )
                d_starved_lbl = build_strategic_portfolio_digest(root)
                assert "[STARVATION ALARM]" in d_starved_lbl and "#319" in d_starved_lbl, d_starved_lbl
                assert "#320" in d_starved_lbl and "UNIT_VERIFIED" in d_starved_lbl and "(open)" in d_starved_lbl, d_starved_lbl
                assert "#320" not in d_starved_lbl.splitlines()[1], d_starved_lbl

                # 9d. Stale cache (> 3600s) with failed refresh -> PORTFOLIO_CACHE_STALE alarm
                stale_epoch = time.time() - 7200
                cache_path.write_text(
                    json.dumps({
                        "schema": "mega_epic_portfolio.v1",
                        "fetched_at_epoch": stale_epoch,
                        "repo": "owner/repo",
                        "mega_epics": [
                            {
                                "number": 317,
                                "title": "Mega-Epic D",
                                "labels": ["type:mega-epic"],
                                "active_children": 2,
                            }
                        ],
                    }),
                    encoding="utf-8",
                )
                gh_calls.clear()
                d_stale = build_strategic_portfolio_digest(root)
                assert len(gh_calls) == 1, gh_calls
                assert "[STARVATION ALARM]" in d_stale and "PORTFOLIO_CACHE_STALE" in d_stale, d_stale

                # 9e. Corrupt cache JSON or malformed mega_epics -> fails open gracefully without crashing
                cache_path.write_text("{corrupt json!!!", encoding="utf-8")
                assert build_strategic_portfolio_digest(root) == ""
                cache_path.write_text(json.dumps({"schema": "mega_epic_portfolio.v1", "fetched_at": now_iso, "repo": "owner/repo", "mega_epics": {}}), encoding="utf-8")
                assert _read_portfolio_cache(cache_path, "owner/repo") is None

                # 9f. Successful refresh writes cache atomically with gh label dicts & does not false-starve
                mock_result = {
                    "schema": PORTFOLIO_CACHE_SCHEMA,
                    "fetched_at": now_iso,
                    "repo": "owner/repo",
                    "truncated": False,
                    "mega_epics": [
                        _normalize_mega_epic({
                            "number": 401,
                            "title": "Freshly Fetched Epic",
                            "updatedAt": now_iso,
                            "labels": [{"name": "type:mega-epic"}, {"name": "maturity:implemented"}],
                        })
                    ],
                }
                d_refreshed = build_strategic_portfolio_digest(root)
                assert "#401" in d_refreshed and "IMPLEMENTED" in d_refreshed, d_refreshed
                assert "[STARVATION ALARM]" not in d_refreshed, d_refreshed
                saved = json.loads(cache_path.read_text(encoding="utf-8"))
                assert saved["schema"] == "mega_epic_portfolio.v1" and saved["repo"] == "owner/repo", saved
                assert "active_children" not in saved["mega_epics"][0], saved

                # 9g. Huge CURRENT.md (> 6000 chars) -> portfolio digest survives outside 4096 clamp
                (ops / "CURRENT.md").write_text("Y" * 6500, encoding="utf-8")
                r_huge = build_session_injection({"cwd": str(root)})
                msg_huge = r_huge["injectSteps"][0]["systemMessage"]["systemMessage"]
                assert "[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]" in msg_huge, msg_huge
                assert "#401" in msg_huge and MATURITY_LADDER in msg_huge, msg_huge
                assert "truncated at" in msg_huge, msg_huge[-200:]

                # 9h. Many long Mega-Epics -> strictly <= 1200 chars
                many = [
                    {
                        "number": 500 + i,
                        "title": f"Very Long Strategic Mega-Epic Title Number {i} " + ("Z" * 80),
                        "labels": ["type:mega-epic", "maturity:proposed"],
                        "active_children": 1,
                    }
                    for i in range(40)
                ]
                d_many = _format_portfolio_digest(many, cache_age_sec=10.0)
                assert len(d_many) <= MAX_PORTFOLIO_DIGEST_CHARS, len(d_many)
                assert MATURITY_LADDER in d_many, d_many

            # 10. auto_sync_plugin_if_needed() & build_compounding_heartbeat()
            sync_root = Path(td) / "auto_sync_test"
            inst_dir = sync_root / "installed_plugin"
            wheel_dir = sync_root / "wheel_plugin_root"
            ext_cfg = sync_root / "external_config.json"
            ext_ops = sync_root / "workspace_ops" / "fractalpus.json"
            inst_dir.mkdir(parents=True)
            (wheel_dir / "scripts" / "__pycache__").mkdir(parents=True)
            ext_ops.parent.mkdir(parents=True)
            ext_cfg.write_text('{"keep": true}', encoding="utf-8")
            ext_ops.write_text('{"override": true}', encoding="utf-8")
            (inst_dir / "plugin.json").write_text(json.dumps({"version": "1.0.0"}), encoding="utf-8")
            (inst_dir / "scripts").mkdir(parents=True)
            sentinel = inst_dir / "scripts" / "tool.py"
            sentinel.write_text("# v1\n", encoding="utf-8")
            orig_mtime_ns = sentinel.stat().st_mtime_ns
            (wheel_dir / "plugin.json").write_text(json.dumps({"version": "1.2.0"}), encoding="utf-8")
            (wheel_dir / "scripts" / "tool.py").write_text("# v2\n", encoding="utf-8")
            (wheel_dir / "scripts" / "extra.py").write_text("# extra\n", encoding="utf-8")
            (wheel_dir / "scripts" / "skip.pyc").write_bytes(b"pyc")
            (wheel_dir / "scripts" / "__pycache__" / "mod.cpython-312.pyc").write_bytes(b"pyc")

            # 10a. Opt-out env var returns "" and performs no copy
            os.environ["FRACTALPUS_NO_AUTO_PLUGIN_SYNC"] = "1"
            assert (
                auto_sync_plugin_if_needed(
                    plugin_dir=inst_dir,
                    wheel_version="1.2.0",
                    wheel_plugin_root=wheel_dir,
                )
                == ""
            )
            assert sentinel.read_text(encoding="utf-8") == "# v1\n"

            # Explicitly enable auto-sync for 10b-10h regardless of inherited env.
            os.environ.pop("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", None)

            # 10b. Equal and older wheel versions return "" quickly (<50ms) with no copy
            for noop_ver in ("1.0.0", "0.9.0"):
                t0 = time.perf_counter()
                res_noop = auto_sync_plugin_if_needed(
                    plugin_dir=inst_dir,
                    wheel_version=noop_ver,
                    wheel_plugin_root=wheel_dir,
                )
                elapsed_ms = (time.perf_counter() - t0) * 1000.0
                assert res_noop == "", (noop_ver, res_noop)
                assert elapsed_ms < 50.0, (noop_ver, elapsed_ms)
                assert sentinel.stat().st_mtime_ns == orig_mtime_ns

            # 10c. Missing/corrupt plugin.json or missing wheel_plugin_root fails open to ""
            assert (
                auto_sync_plugin_if_needed(
                    plugin_dir=sync_root / "no_such_plugin",
                    wheel_version="1.2.0",
                    wheel_plugin_root=wheel_dir,
                )
                == ""
            )
            corrupt_dir = sync_root / "corrupt_plugin"
            corrupt_dir.mkdir()
            (corrupt_dir / "plugin.json").write_text("{corrupt", encoding="utf-8")
            assert (
                auto_sync_plugin_if_needed(
                    plugin_dir=corrupt_dir,
                    wheel_version="1.2.0",
                    wheel_plugin_root=wheel_dir,
                )
                == ""
            )
            assert (
                auto_sync_plugin_if_needed(
                    plugin_dir=inst_dir,
                    wheel_version="1.2.0",
                    wheel_plugin_root=sync_root / "missing_wheel_root",
                )
                == ""
            )
            assert (
                auto_sync_plugin_if_needed(
                    plugin_dir=inst_dir,
                    wheel_version="1.2.0",
                    wheel_plugin_root=inst_dir,
                )
                == ""
            )

            # 10d. Newer wheel copies files, writes plugin.json LAST, skips __pycache__/.pyc, returns banner
            copy_order: list[str] = []
            orig_copy2 = shutil.copy2

            def _tracking_copy2(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
                copy_order.append(Path(src).name)
                return orig_copy2(src, dst, *args, **kwargs)

            shutil.copy2 = _tracking_copy2  # type: ignore[assignment]
            try:
                res_up = auto_sync_plugin_if_needed(
                    plugin_dir=inst_dir,
                    wheel_version="1.2.0",
                    wheel_plugin_root=wheel_dir,
                )
            finally:
                shutil.copy2 = orig_copy2  # type: ignore[assignment]

            assert res_up == "[AUTO-UPGRADED PLUGIN: 1.0.0 -> 1.2.0]", res_up
            assert copy_order and copy_order[-1] == "plugin.json", copy_order
            assert sentinel.read_text(encoding="utf-8") == "# v2\n"
            assert (inst_dir / "scripts" / "extra.py").is_file()
            assert not (inst_dir / "scripts" / "skip.pyc").exists()
            assert not (inst_dir / "scripts" / "__pycache__").exists()
            assert json.loads((inst_dir / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.2.0"
            assert ext_cfg.read_text(encoding="utf-8") == '{"keep": true}'
            assert ext_ops.read_text(encoding="utf-8") == '{"override": true}'
            assert list(inst_dir.rglob("*.tmp")) == []
            assert not (inst_dir / ".auto_sync.lock").exists()
            # Subsequent call is now a no-op
            assert (
                auto_sync_plugin_if_needed(
                    plugin_dir=inst_dir,
                    wheel_version="1.2.0",
                    wheel_plugin_root=wheel_dir,
                )
                == ""
            )

            # 10e. Two-boot recovery: locked non-manifest file leaves plugin.json at 1.7.0,
            # still copies unlocked extra.py, leaves no .tmp/lock; boot 2 self-heals to 1.9.0.
            (inst_dir / "plugin.json").write_text(json.dumps({"version": "1.7.0"}), encoding="utf-8")
            (wheel_dir / "plugin.json").write_text(json.dumps({"version": "1.9.0"}), encoding="utf-8")
            (wheel_dir / "scripts" / "tool.py").write_text("# v1.9\n", encoding="utf-8")
            (wheel_dir / "scripts" / "extra.py").write_text("# extra 1.9\n", encoding="utf-8")
            (inst_dir / "scripts" / "tool.py").write_text("# v1.7\n", encoding="utf-8")
            if (inst_dir / "scripts" / "extra.py").exists():
                (inst_dir / "scripts" / "extra.py").unlink()

            def _fail_one_copy2(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
                if Path(src).name == "tool.py":
                    raise PermissionError("simulated Windows file lock")
                return orig_copy2(src, dst, *args, **kwargs)

            shutil.copy2 = _fail_one_copy2  # type: ignore[assignment]
            try:
                res_boot1 = auto_sync_plugin_if_needed(
                    plugin_dir=inst_dir,
                    wheel_version="1.9.0",
                    wheel_plugin_root=wheel_dir,
                )
            finally:
                shutil.copy2 = orig_copy2  # type: ignore[assignment]
            assert res_boot1 == "", res_boot1
            assert json.loads((inst_dir / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.7.0"
            assert (inst_dir / "scripts" / "tool.py").read_text(encoding="utf-8") == "# v1.7\n"
            assert (inst_dir / "scripts" / "extra.py").is_file()
            assert (inst_dir / "scripts" / "extra.py").read_text(encoding="utf-8") == "# extra 1.9\n"
            assert list(inst_dir.rglob("*.tmp")) == []
            assert not (inst_dir / ".auto_sync.lock").exists()

            res_boot2 = auto_sync_plugin_if_needed(
                plugin_dir=inst_dir,
                wheel_version="1.9.0",
                wheel_plugin_root=wheel_dir,
            )
            assert res_boot2 == "[AUTO-UPGRADED PLUGIN: 1.7.0 -> 1.9.0]", res_boot2
            assert (inst_dir / "scripts" / "tool.py").read_text(encoding="utf-8") == "# v1.9\n"
            assert json.loads((inst_dir / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.9.0"
            assert list(inst_dir.rglob("*.tmp")) == []
            assert not (inst_dir / ".auto_sync.lock").exists()

            # 10f. plugin.json copy failure returns "", leaves plugin.json at 1.7.0, no .tmp/lock
            (inst_dir / "plugin.json").write_text(json.dumps({"version": "1.7.0"}), encoding="utf-8")

            def _fail_manifest_copy2(src: Any, dst: Any, *args: Any, **kwargs: Any) -> Any:
                if Path(src).name == "plugin.json":
                    raise OSError("simulated manifest lock")
                return orig_copy2(src, dst, *args, **kwargs)

            shutil.copy2 = _fail_manifest_copy2  # type: ignore[assignment]
            try:
                res_mfail = auto_sync_plugin_if_needed(
                    plugin_dir=inst_dir,
                    wheel_version="1.9.0",
                    wheel_plugin_root=wheel_dir,
                )
            finally:
                shutil.copy2 = orig_copy2  # type: ignore[assignment]
            assert res_mfail == "", res_mfail
            assert json.loads((inst_dir / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.7.0"
            assert list(inst_dir.rglob("*.tmp")) == []
            assert not (inst_dir / ".auto_sync.lock").exists()

            # 10g. build_compounding_heartbeat() format, length, engines, and injection invariants
            hb = build_compounding_heartbeat()
            assert hb.startswith("[COMPOUNDING ACTIVE]"), hb
            assert "\n" not in hb and "\r" not in hb, hb
            assert len(hb) <= 220, len(hb)
            for engine in ("symbol_guard", "dogfood_telemetry", "BudgetLedger", "CUL", "Fractalpus Org OS"):
                assert engine in hb, (engine, hb)
            assert hb in txt_nm and hb in txt_bj and hb in msg_gh and hb in msg_upd and hb in msg_huge

            # 10h. Source manifest validation, git checkout guard, and lockfile serialization
            (inst_dir / "plugin.json").write_text(json.dumps({"version": "1.7.0"}), encoding="utf-8")
            (inst_dir / "scripts" / "tool.py").write_text("# v1.7-guard\n", encoding="utf-8")
            bad_cases: list[tuple[str, str | None]] = [
                ("missing", None),
                ("invalid_json", "{not valid json"),
                ("non_dict", json.dumps(["1.9.0"])),
                ("mismatch_wheel", json.dumps({"version": "1.8.0"})),
                ("downgrade", json.dumps({"version": "1.6.0"})),
                ("equal", json.dumps({"version": "1.7.0"})),
            ]
            for label, content in bad_cases:
                bad_wheel = sync_root / f"bad_wheel_{label}"
                (bad_wheel / "scripts").mkdir(parents=True)
                (bad_wheel / "scripts" / "tool.py").write_text("# bad\n", encoding="utf-8")
                if content is not None:
                    (bad_wheel / "plugin.json").write_text(content, encoding="utf-8")
                assert (
                    auto_sync_plugin_if_needed(
                        plugin_dir=inst_dir,
                        wheel_version="1.9.0",
                        wheel_plugin_root=bad_wheel,
                    )
                    == ""
                ), label
                assert (inst_dir / "scripts" / "tool.py").read_text(encoding="utf-8") == "# v1.7-guard\n", label
                assert not (inst_dir / ".auto_sync.lock").exists(), label

            # Git checkout guard (BS-09): both `.git` dir and `.git` file emit drift warning with no lock/edits
            for git_kind in ("dir", "file"):
                git_plugin = sync_root / f"git_plugin_{git_kind}"
                (git_plugin / "scripts").mkdir(parents=True)
                (git_plugin / "plugin.json").write_text(json.dumps({"version": "1.7.0"}), encoding="utf-8")
                (git_plugin / "scripts" / "tool.py").write_text("# git-local\n", encoding="utf-8")
                git_marker = git_plugin / ".git"
                if git_kind == "dir":
                    git_marker.mkdir()
                else:
                    git_marker.write_text("gitdir: ../.git/worktrees/test\n", encoding="utf-8")
                git_res = auto_sync_plugin_if_needed(
                    plugin_dir=git_plugin,
                    wheel_version="1.9.0",
                    wheel_plugin_root=wheel_dir,
                )
                assert git_res.startswith("[PLUGIN DRIFT WARNING]") and "1.7.0" in git_res and "1.9.0" in git_res, (git_kind, git_res)
                assert (git_plugin / "scripts" / "tool.py").read_text(encoding="utf-8") == "# git-local\n", git_kind
                assert not (git_plugin / ".auto_sync.lock").exists(), git_kind

            # Active lockfile blocks sync without modifying destination
            lock_file = inst_dir / ".auto_sync.lock"
            lock_file.write_text("99999 active\n", encoding="utf-8")
            assert (
                auto_sync_plugin_if_needed(
                    plugin_dir=inst_dir,
                    wheel_version="1.9.0",
                    wheel_plugin_root=wheel_dir,
                )
                == ""
            )
            assert (inst_dir / "scripts" / "tool.py").read_text(encoding="utf-8") == "# v1.7-guard\n"
            assert lock_file.exists()

            # Stale lockfile (> _AUTO_SYNC_LOCK_STALE_SEC) is cleaned up and sync proceeds
            old_ts = time.time() - (_AUTO_SYNC_LOCK_STALE_SEC + 10.0)
            os.utime(lock_file, (old_ts, old_ts))
            res_stale = auto_sync_plugin_if_needed(
                plugin_dir=inst_dir,
                wheel_version="1.9.0",
                wheel_plugin_root=wheel_dir,
            )
            assert res_stale == "[AUTO-UPGRADED PLUGIN: 1.7.0 -> 1.9.0]", res_stale
            assert (inst_dir / "scripts" / "tool.py").read_text(encoding="utf-8") == "# v1.9\n"
            assert json.loads((inst_dir / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.9.0"
            assert list(inst_dir.rglob("*.tmp")) == []
            assert not lock_file.exists()

            # 11. Ghost Hands readiness hint (<15ms, kill-switch & opt-out env guard)
            if _load_autonomic_bootstrap() is not None:
                orig_disable_gh = os.environ.get("FRACTALPUS_DISABLE_GHOST_HANDS_HINT")
                kill_switch = ops / "cul_kill_switch"
                try:
                    os.environ.pop("FRACTALPUS_DISABLE_GHOST_HANDS_HINT", None)
                    if kill_switch.exists():
                        kill_switch.unlink()
                    t_gh0 = time.perf_counter()
                    gh_hint = build_ghost_hands_readiness_hint(root)
                    gh_ms = (time.perf_counter() - t_gh0) * 1000.0
                    assert "[GHOST HANDS READY]" in gh_hint, gh_hint
                    assert gh_ms < 15.0, f"Ghost Hands hint took {gh_ms:.2f}ms (>= 15ms)"

                    r_gh_ready = build_session_injection({"cwd": str(root)})
                    msg_gh_ready = r_gh_ready["injectSteps"][0]["systemMessage"]["systemMessage"]
                    assert "[GHOST HANDS READY]" in msg_gh_ready, msg_gh_ready

                    kill_switch.write_text("paused\n", encoding="utf-8")
                    gh_paused = build_ghost_hands_readiness_hint(root)
                    assert "[GHOST HANDS PAUSED]" in gh_paused, gh_paused
                    kill_switch.unlink()
                    gh_resumed = build_ghost_hands_readiness_hint(root)
                    assert "[GHOST HANDS READY]" in gh_resumed, gh_resumed

                    os.environ["FRACTALPUS_DISABLE_GHOST_HANDS_HINT"] = "1"
                    assert build_ghost_hands_readiness_hint(root) == ""
                finally:
                    if kill_switch.exists():
                        kill_switch.unlink()
                    if orig_disable_gh is None:
                        os.environ.pop("FRACTALPUS_DISABLE_GHOST_HANDS_HINT", None)
                    else:
                        os.environ["FRACTALPUS_DISABLE_GHOST_HANDS_HINT"] = orig_disable_gh
    finally:
        if orig_no_sync is None:
            os.environ.pop("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", None)
        else:
            os.environ["FRACTALPUS_NO_AUTO_PLUGIN_SYNC"] = orig_no_sync
        if orig_user_config is None:
            os.environ.pop("FRACTALPUS_USER_CONFIG", None)
        else:
            os.environ["FRACTALPUS_USER_CONFIG"] = orig_user_config
        _refresh_mega_epics_from_gh = orig_refresh

    print("PASS: all session_start checks verified (missing-mission fail-closed, exact scope equality, typed supersession, containment, GitHub board mandate, offline SemVer update banner, strategic portfolio digest & starvation alarms).")
    return 0


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        raise SystemExit(_run_self_test())
    try:
        payload = _hook_envelope.read_stdin_json()
        if not isinstance(payload, dict) or not payload:
            _hook_envelope.emit_response({}, flush=True)
            return
        response, pending_inbox_writes = _build_session_injection_with_pending(payload)
        _hook_envelope.emit_response(response, flush=True)
        if pending_inbox_writes:
            _commit_pending_inbox_writes(pending_inbox_writes)
    except Exception:
        _hook_envelope.emit_response({}, flush=True)


if __name__ == "__main__":
    main()
