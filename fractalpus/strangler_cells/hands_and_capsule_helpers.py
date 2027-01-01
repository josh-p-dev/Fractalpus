"""Pure, stateless helper cells extracted from ``hands_cmd.py`` and ``proof_carrying_capsules.py``.

FK-3 #8964 (Epic #8958) strangler-fig cellular extraction.
Invariants:
- Zero circular imports: MUST NOT import ``fractalpus.commands.hands_cmd`` or
  ``fractalpus.proof_carrying_capsules`` at module load time.
- Uses ``datetime.timezone.utc`` for Python 3.10+ compatibility.
- Zero ``INVENTED_CAP`` constants.
"""

from __future__ import annotations

import argparse
import hashlib
import json
import math
import os
import sys
import time
from collections.abc import Mapping, Sequence
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

# ---------------------------------------------------------------------------
# Pure helpers extracted from fractalpus.commands.hands_cmd
# ---------------------------------------------------------------------------


def gh_parse_hwnd_int(raw: str) -> int | None:
    """Parse a decimal or hex HWND string into an integer, or ``None``."""
    s = raw.strip().lower()
    try:
        if s.startswith("0x"):
            return int(s, 16)
        return int(s, 10)
    except ValueError:
        return None


def gh_hwnd_is_allowlisted(raw_hwnd: str, allowlist: list[str]) -> bool:
    """Return ``True`` when ``raw_hwnd`` matches ``allowlist`` or ``owned-demo``."""
    norm = raw_hwnd.strip().lower()
    if not norm:
        return False
    if norm == "owned-demo":
        return True
    norm_int = gh_parse_hwnd_int(norm)
    for entry in allowlist:
        cand = str(entry).strip().lower()
        if not cand:
            continue
        if cand == norm:
            return True
        if norm_int is not None:
            cand_int = gh_parse_hwnd_int(cand)
            if cand_int is not None and cand_int == norm_int:
                return True
    return False


def gh_get_caller_tier() -> str | None:
    """Return the normalized caller tier from ``FRACTALPUS_LEVEL`` / ``PCP_LEVEL``."""
    for env_key in ("FRACTALPUS_LEVEL", "PCP_LEVEL"):
        val = os.environ.get(env_key, "").strip().upper()
        if val:
            return val
    return None


def gh_utc_now_iso() -> str:
    """Return current UTC timestamp in compact ISO-8601 ``Z`` format."""
    return datetime.now(timezone.utc).replace(microsecond=0).isoformat().replace("+00:00", "Z")


def gh_resolve_path(raw: str, repo_root: Path) -> Path:
    """Resolve ``raw`` relative to ``repo_root`` if not already absolute."""
    p = Path(raw).expanduser()
    if p.is_absolute():
        return p
    return repo_root / p


def gh_binary_names() -> tuple[str, ...]:
    """Return OS-ordered candidate filenames for ``ghost-hands-cli``."""
    if sys.platform == "win32" or os.name == "nt":
        return ("ghost-hands-cli.exe", "ghost-hands-cli")
    return ("ghost-hands-cli", "ghost-hands-cli.exe")


def gh_parse_daemon_addr(raw: str) -> tuple[str, int] | None:
    """Parse ``host:port`` (including ``[ipv6]:port``) into ``(host, port)`` or ``None``."""
    text = str(raw or "").strip()
    if not text or ":" not in text:
        return None
    host_raw, port_raw = text.rsplit(":", 1)
    host = host_raw.strip()
    if host.startswith("[") and host.endswith("]"):
        host = host[1:-1].strip()
    if not host or any(ch.isspace() for ch in host):
        return None
    try:
        port = int(port_raw.strip())
    except ValueError:
        return None
    if port < 1 or port > 65535:
        return None
    return (host, port)


def gh_build_outcome_record(
    command: str,
    payload: dict[str, Any],
    *,
    exit_code: int | None = None,
) -> dict[str, Any]:
    """Normalize a Ghost Hands command payload into an outcome log record."""
    raw_latency = payload.get("action_latency_ms", 0.0)
    if isinstance(raw_latency, bool) or not isinstance(raw_latency, (int, float)):
        latency = 0.0
    else:
        latency = float(raw_latency)

    record: dict[str, Any] = {
        "timestamp_utc": str(payload.get("timestamp_utc") or gh_utc_now_iso()),
        "command": str(payload.get("command") or command),
        "backend": str(payload.get("backend") or "unknown"),
        "task_success": bool(payload.get("task_success") is True),
        "action_latency_ms": latency,
        "dirty_rect_hit": bool(payload.get("dirty_rect_hit") is True),
        "preempted": bool(payload.get("preempted") is True),
        "abstained": bool(payload.get("abstained") is True),
    }
    for key in (
        "mode",
        "reason",
        "wndproc_clicks",
        "wndproc_keys",
        "dirty_tiles_count",
        "ok",
        "exit_code",
        "gh_daemon_keepalive",
        "gh_daemon_fallback",
        "gh_daemon_error",
    ):
        if key in payload:
            record[key] = payload[key]
    if exit_code is not None and "exit_code" not in record:
        record["exit_code"] = exit_code
    return record


def gh_parse_json_stdout(stdout_text: str) -> dict[str, Any] | None:
    """Parse a JSON object from stdout, falling back to the last JSON line."""
    stripped = stdout_text.strip()
    if not stripped:
        return None
    try:
        parsed = json.loads(stripped)
        if isinstance(parsed, dict):
            return parsed
    except json.JSONDecodeError:
        pass
    for line in reversed(stripped.splitlines()):
        cand = line.strip()
        if not cand.startswith("{"):
            continue
        try:
            parsed = json.loads(cand)
            if isinstance(parsed, dict):
                return parsed
        except json.JSONDecodeError:
            continue
    return None


def gh_median(values: list[float]) -> float | None:
    """Return the median of ``values``, or ``None`` if empty."""
    if not values:
        return None
    ordered = sorted(values)
    n = len(ordered)
    mid = n // 2
    if n % 2 == 1:
        return ordered[mid]
    return (ordered[mid - 1] + ordered[mid]) / 2.0


def positive_int(raw: str) -> int:
    """Argparse type validator enforcing a positive integer (>= 1)."""
    try:
        value = int(raw)
    except (TypeError, ValueError) as exc:
        raise argparse.ArgumentTypeError(f"must be a positive integer, got {raw!r}") from exc
    if value <= 0:
        raise argparse.ArgumentTypeError(f"must be a positive integer (>= 1), got {value}")
    return value


def format_hands_human(subcmd: str, payload: dict[str, Any]) -> str:
    """Render a human-readable summary for ``fractalpus hands <subcmd>``."""
    lines: list[str] = []

    if subcmd == "status":
        hint = payload.get("readiness_hint") or payload.get("hint") or payload.get("summary")
        is_ready = payload.get("ready")
        if is_ready is None:
            is_ready = payload.get("ok")
        lines.append(f"Ghost Hands Status: {hint if hint is not None else ('ready' if is_ready else 'check readiness')}")

        desktop = payload.get("desktop")
        if not isinstance(desktop, dict):
            desktop = payload.get("universal_desktop")
        if not isinstance(desktop, dict):
            desktop = {}
        raw_tiers = desktop.get("tiers") if desktop.get("tiers") is not None else payload.get("tiers")

        gh_cli_avail = desktop.get("ghost_hands_cli_available")
        if gh_cli_avail is None:
            gh_cli_avail = desktop.get("gh_cli_available")
        if gh_cli_avail is None:
            gh_cli_avail = desktop.get("native_cli_available")
        gh_cli_path = desktop.get("ghost_hands_cli_path") or desktop.get("gh_cli_path") or desktop.get("native_cli_path")
        if gh_cli_avail is not None:
            gh_cli_str = f"{bool(gh_cli_avail)} ({gh_cli_path})" if gh_cli_path else str(bool(gh_cli_avail))
        else:
            gh_cli_str = str(
                desktop.get(
                    "ghost_hands_cli",
                    desktop.get("gh_cli", payload.get("ghost_hands_cli", payload.get("gh_cli", "unknown"))),
                )
            )

        ghd_avail = desktop.get("ghost_handsd_available")
        if ghd_avail is None:
            ghd_avail = desktop.get("gh_daemon_available")
        if ghd_avail is None:
            ghd_avail = desktop.get("daemon_available")
        ghd_path = desktop.get("ghost_handsd_path") or desktop.get("gh_daemon_path") or desktop.get("daemon_path")
        if ghd_avail is not None:
            ghd_str = f"{bool(ghd_avail)} ({ghd_path})" if ghd_path else str(bool(ghd_avail))
        else:
            ghd_str = str(
                desktop.get(
                    "ghost_handsd",
                    desktop.get("gh_daemon", payload.get("ghost_handsd", payload.get("gh_daemon", "unknown"))),
                )
            )

        native_backend = desktop.get("native_backend_available")
        if native_backend is None:
            native_backend = desktop.get("native_backend")
        if native_backend is None:
            native_backend = desktop.get("backend_available", payload.get("native_backend", "unknown"))

        lines.append("Universal Desktop Matrix:")
        lines.append(f"  platform           : {desktop.get('platform') or payload.get('platform') or sys.platform}")
        lines.append(f"  ghost-hands-cli    : {gh_cli_str}")
        lines.append(f"  ghost-handsd       : {ghd_str}")
        lines.append(f"  native_backend     : {native_backend}")
        for tier_name, tier_label in (
            ("isolated_hdesk", "Isolated HDESK"),
            ("watchable_os_desktop", "Watchable Virtual Desktops 2..N"),
            ("foreground_copilot", "Foreground Co-Pilot"),
        ):
            lookup_names = (tier_name, "watchable_vd") if tier_name == "watchable_os_desktop" else (tier_name,)
            if isinstance(raw_tiers, dict):
                tier_val = next((raw_tiers[n] for n in lookup_names if n in raw_tiers), desktop.get(tier_name, "unknown"))
            elif isinstance(raw_tiers, (list, tuple, set)):
                tier_val = "available" if any(n in raw_tiers for n in lookup_names) else "unavailable"
            else:
                tier_val = next((desktop[n] for n in lookup_names if n in desktop), "unknown")
            lines.append(f"  tier {tier_label:31s}: {tier_val}")

        browser = payload.get("browser") if isinstance(payload.get("browser"), dict) else {}
        binary = browser.get("binary_path") or browser.get("binary_name") or "none"
        cdp_live = bool(browser.get("cdp_live", payload.get("cdp_live", False)))
        cdp_endpoint = (
            browser.get("cdp_endpoint")
            or browser.get("endpoint")
            or (
                f"{browser.get('cdp_host') or browser.get('host')}:{browser.get('cdp_port') or browser.get('port')}"
                if (browser.get("cdp_host") or browser.get("host")) and (browser.get("cdp_port") or browser.get("port"))
                else "none"
            )
        )
        lines.append("Dual-Mode Real Browser:")
        lines.append(f"  binary             : {binary}")
        lines.append(f"  cdp_endpoint       : {cdp_endpoint} (live={cdp_live})")
        if browser.get("persistent_profile_dir"):
            lines.append(f"  profile_dir        : {browser['persistent_profile_dir']}")
        if browser.get("attach_launch_hint"):
            lines.append(f"  attach_launch_hint : {browser['attach_launch_hint']}")

        modules = payload.get("modules") if isinstance(payload.get("modules"), dict) else {}
        lines.append("Ghost Hands Modules:")
        if modules:
            for mod_name, mod_state in modules.items():
                lines.append(f"  {mod_name:20s}: {mod_state}")
        else:
            lines.append("  (none reported)")

        authority = payload.get("authority") if isinstance(payload.get("authority"), dict) else {}
        lines.append("Kill-Switch & Tier A/B Policy:")
        if authority:
            for k, v in authority.items():
                val_str = str(v).replace("ghost_hands_kill_switch", "ghost_hands_kill_switch").replace("gh_outcomes", "ghost_hands_outcomes")
                lines.append(f"  {k:20s}: {val_str}")
        else:
            lines.append(f"  kill_switch_engaged : {bool(payload.get('kill_switch_engaged', False))}")

        probe_ms = payload.get("probe_ms")
        from_cache = payload.get("from_cache")
        timing_parts: list[str] = []
        if probe_ms is not None:
            timing_parts.append(f"probe_ms={probe_ms}")
        if from_cache is not None:
            timing_parts.append(f"from_cache={bool(from_cache)}")
        if timing_parts:
            lines.append("Timing: " + " ".join(timing_parts))
        return "\n".join(lines)

    if subcmd == "attach":
        cdp_live = bool(payload.get("cdp_live"))
        if cdp_live:
            endpoint = (
                payload.get("cdp_endpoint")
                or payload.get("endpoint")
                or (
                    f"{payload.get('host')}:{payload.get('port')}"
                    if payload.get("host") and payload.get("port")
                    else "unknown"
                )
            )
            lines.append(f"Live CDP endpoint discovered: {endpoint}")
            if payload.get("browser_version"):
                lines.append(f"  browser_version : {payload['browser_version']}")
            if payload.get("ws_debugger_url"):
                lines.append(f"  ws_debugger_url : {payload['ws_debugger_url']}")
        else:
            shortcut = payload.get("launch_shortcut") or payload.get("attach_launch_hint") or ""
            lines.append("No live Chrome/Edge CDP endpoint detected.")
            if shortcut:
                lines.append(f"Launch: {shortcut}")
            endpoint = payload.get("cdp_endpoint") or payload.get("endpoint")
            if endpoint:
                lines.append(f"  cdp_endpoint : {endpoint}")
            host = payload.get("host")
            port = payload.get("port")
            if host or port:
                lines.append(f"  target   : {host or '127.0.0.1'}:{port or 9222}")
            if payload.get("guidance"):
                lines.append(f"  guidance : {payload['guidance']}")
        return "\n".join(lines)

    if subcmd == "gauntlet":
        lines.append(
            f"gauntlet: ok={bool(payload.get('ok'))} "
            f"output_dir={payload.get('output_dir', '')}"
        )
        return "\n".join(lines)

    if subcmd == "chaos-probes":
        probes = payload.get("probes") if isinstance(payload.get("probes"), dict) else {}
        lines.append(f"chaos-probes: ok={bool(payload.get('ok'))} count={len(probes)}")
        for name, result in probes.items():
            p_ok = result.get("ok") if isinstance(result, dict) else bool(result)
            lines.append(f"  {name}: ok={p_ok}")
        return "\n".join(lines)

    if subcmd == "facade":
        lines.append(
            f"facade: ok={bool(payload.get('ok'))} "
            f"cli={payload.get('ghost_hands_cli_path', '')} "
            f"cdp_live={payload.get('cdp_live', 'unknown')}"
        )
        return "\n".join(lines)

    if subcmd == "policy":
        lines.append(f"Policy tier={payload.get('tier', 'unknown')} allowed={payload.get('allowed', 'unknown')}")
        lines.append(f"  requires_human_handoff : {bool(payload.get('requires_human_handoff', False))}")
        lines.append(f"  rule_id                : {payload.get('rule_id', '')}")
        lines.append(f"  reason                 : {payload.get('reason', '')}")
        if payload.get("handoff_hint"):
            lines.append(f"  handoff_hint           : {payload['handoff_hint']}")
        return "\n".join(lines)

    header_parts = [f"hands {subcmd}: ok={bool(payload.get('ok'))}"]
    for key in ("surface", "tier", "desktop_tier", "app", "goal", "mode", "backend"):
        val = (payload.get("resolved_surface") or payload.get("surface")) if key == "surface" else payload.get(key)
        if val not in (None, ""):
            header_parts.append(f"{key}={val}")
    lines.append(" ".join(header_parts))

    policy = payload.get("policy") if isinstance(payload.get("policy"), dict) else None
    if policy is not None:
        p_tier = policy.get("tier", "unknown")
        p_allowed = policy.get("allowed", "unknown")
        p_handoff = bool(policy.get("requires_human_handoff", False))
        lines.append(f"  policy  : tier={p_tier} allowed={p_allowed} requires_human_handoff={p_handoff}")
    if payload.get("kill_switch_engaged"):
        lines.append("  kill_switch_engaged: True")
    paused_count = payload.get("paused_tier_b_count")
    if paused_count:
        lines.append(f"  paused_tier_b_count: {paused_count}")
    elif payload.get("paused_tier_b"):
        lines.append(f"  paused_tier_b      : {payload['paused_tier_b']}")
    handoffs = payload.get("handoffs")
    if isinstance(handoffs, list) and handoffs:
        lines.append(f"  handoffs ({len(handoffs)}):")
        for item in handoffs:
            lines.append(f"    - {item}")
    elif handoffs:
        lines.append(f"  handoffs: {handoffs}")

    if subcmd == "windows":
        windows = payload.get("windows")
        if isinstance(windows, list):
            lines.append(f"  windows ({len(windows)}):")
            for win in windows:
                if isinstance(win, dict):
                    hwnd = win.get("hwnd", "")
                    title = win.get("title") or win.get("name") or ""
                    proc = win.get("app") or win.get("process") or win.get("class_name") or ""
                    parts = [p for p in (str(hwnd) if hwnd != "" else "", str(proc), str(title)) if p]
                    lines.append("    - " + " | ".join(parts))
                else:
                    lines.append(f"    - {win}")

    if subcmd == "capture":
        if payload.get("captured") is not None:
            lines.append(f"  captured : {payload['captured']}")
        if payload.get("out_path"):
            lines.append(f"  out_path : {payload['out_path']}")

    if payload.get("guidance"):
        lines.append(f"  guidance : {payload['guidance']}")
    if payload.get("error"):
        lines.append(f"  error    : {payload['error']}")
    return "\n".join(lines)


# ---------------------------------------------------------------------------
# Pure helpers extracted from fractalpus.proof_carrying_capsules
# ---------------------------------------------------------------------------


class SandboxBudgetExceeded(RuntimeError):
    """Raised when AST replay exceeds step or wall-clock budget."""


def eval_ast_sandboxed(
    node: Any,
    env: Mapping[str, float],
    *,
    max_steps: int,
    deadline_ns: int,
) -> float:
    """Pure-Python bounded AST evaluator with zero builtins/OS/network/file access."""
    steps = 0

    def _eval(cur: Any) -> float:
        nonlocal steps
        steps += 1
        if steps > max_steps:
            raise SandboxBudgetExceeded("max_replay_steps_exceeded")
        if time.perf_counter_ns() > deadline_ns:
            raise SandboxBudgetExceeded("max_replay_budget_ms_exceeded")

        op = str(getattr(cur, "op", "")).lower()
        args = getattr(cur, "args", ())
        if op == "const":
            val = args[0] if args else getattr(cur, "value", 0.0)
            return float(val)
        if op == "var":
            name = str(args[0] if args else getattr(cur, "name", ""))
            if name not in env:
                raise KeyError(f"unbound variable: {name}")
            return float(env[name])
        if op in ("neg", "abs", "sin", "cos", "tanh", "exp", "sqrt", "not"):
            child = args[0] if args else getattr(cur, "left", None)
            val = _eval(child)
            if op == "neg":
                return -val
            if op == "abs":
                return abs(val)
            if op == "sin":
                return math.sin(val)
            if op == "cos":
                return math.cos(val)
            if op == "tanh":
                return math.tanh(val)
            if op == "exp":
                return math.exp(max(-50.0, min(50.0, val)))
            if op == "sqrt":
                if val < 0.0:
                    raise ValueError("sqrt_domain_error")
                return math.sqrt(val)
            if op == "not":
                return 0.0 if val != 0.0 else 1.0
        if op in (
            "add",
            "sub",
            "mul",
            "div",
            "mod",
            "min",
            "max",
            "eq",
            "ne",
            "lt",
            "le",
            "gt",
            "ge",
            "and",
            "or",
        ):
            left = args[0] if len(args) >= 1 else getattr(cur, "left", None)
            right = args[1] if len(args) >= 2 else getattr(cur, "right", None)
            lv = _eval(left)
            rv = _eval(right)
            if op == "add":
                return lv + rv
            if op == "sub":
                return lv - rv
            if op == "mul":
                return lv * rv
            if op == "div":
                if abs(rv) < 1e-12:
                    raise ZeroDivisionError("division_by_zero")
                return lv / rv
            if op == "mod":
                if abs(rv) < 1e-12:
                    raise ZeroDivisionError("modulo_by_zero")
                return lv % rv
            if op == "min":
                return min(lv, rv)
            if op == "max":
                return max(lv, rv)
            if op == "eq":
                return 1.0 if lv == rv else 0.0
            if op == "ne":
                return 1.0 if lv != rv else 0.0
            if op == "lt":
                return 1.0 if lv < rv else 0.0
            if op == "le":
                return 1.0 if lv <= rv else 0.0
            if op == "gt":
                return 1.0 if lv > rv else 0.0
            if op == "ge":
                return 1.0 if lv >= rv else 0.0
            if op == "and":
                return 1.0 if (lv != 0.0 and rv != 0.0) else 0.0
            if op == "or":
                return 1.0 if (lv != 0.0 or rv != 0.0) else 0.0
        if op == "if":
            cond = args[0] if len(args) >= 1 else getattr(cur, "cond", None)
            then_branch = args[1] if len(args) >= 2 else getattr(cur, "then_branch", None)
            else_branch = args[2] if len(args) >= 3 else getattr(cur, "else_branch", None)
            return _eval(then_branch) if _eval(cond) != 0.0 else _eval(else_branch)
        raise ValueError(f"unsupported_ast_op:{op}")

    result = _eval(node)
    if not math.isfinite(result):
        raise ValueError("non_finite_result")
    return result


def replay_golden_vectors(
    primitives: Sequence[Any],
    proof_certificate: Mapping[str, Any],
    *,
    max_replay_steps: int,
    max_replay_budget_ms: float,
) -> tuple[bool, int, int, str]:
    """Replay golden vectors against each primitive AST in an isolated sandbox."""
    vectors = proof_certificate.get("golden_vectors", ())
    if not isinstance(vectors, Sequence) or isinstance(vectors, (str, bytes)):
        return (False, 0, 0, "invalid_golden_vectors")

    prim_by_id = {p.primitive_id: p for p in primitives}
    prim_by_name = {p.name: p for p in primitives}
    total = len(vectors)
    passed = 0
    deadline_ns = time.perf_counter_ns() + int(max_replay_budget_ms * 1_000_000)

    for vec in vectors:
        if not isinstance(vec, Mapping):
            return (False, passed, total, "invalid_golden_vector_entry")
        target = None
        if "primitive_id" in vec:
            target = prim_by_id.get(str(vec["primitive_id"]))
        elif "primitive_name" in vec:
            target = prim_by_name.get(str(vec["primitive_name"]))
        elif len(primitives) == 1:
            target = primitives[0]
        if target is None:
            return (False, passed, total, "golden_vector_target_not_found")

        raw_inputs = vec.get("inputs", {})
        if isinstance(raw_inputs, Mapping):
            env = {str(k): float(v) for k, v in raw_inputs.items()}
        elif isinstance(raw_inputs, Sequence) and not isinstance(raw_inputs, (str, bytes)):
            env = {f"_hole_{i}": float(v) for i, v in enumerate(raw_inputs)}
        else:
            return (False, passed, total, "invalid_golden_vector_inputs")
        expected = float(vec["expected"])
        tol = float(vec.get("tol", 1e-6))

        try:
            actual = eval_ast_sandboxed(
                target.body,
                env,
                max_steps=max_replay_steps,
                deadline_ns=deadline_ns,
            )
        except Exception as exc:  # noqa: BLE001 - fail-closed sandbox replay
            return (False, passed, total, f"replay_error:{exc}")

        if abs(actual - expected) > tol:
            return (False, passed, total, "golden_vector_mismatch")
        passed += 1

    return (True, passed, total, "ok")


def is_sha256_hex(value: Any) -> bool:
    """Return ``True`` when ``value`` is a 64-character hexadecimal SHA-256 string."""
    if not isinstance(value, str) or len(value) != 64:
        return False
    try:
        bytes.fromhex(value)
        return True
    except ValueError:
        return False


def is_finite_real(value: Any) -> bool:
    """Return ``True`` when ``value`` is a finite int/float (excluding bool)."""
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def sha256_file_hex(path: Path) -> str:
    """Compute the lowercase hex SHA-256 digest of ``path`` in 64 KiB chunks."""
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def is_safe_artifact_name(name: str) -> bool:
    """Return ``True`` when ``name`` is a bare filename with no path traversal."""
    if not name or not isinstance(name, str):
        return False
    if name in (".", ".."):
        return False
    if "/" in name or "\\" in name or ":" in name:
        return False
    return not Path(name).is_absolute()


def extract_artifact_checksums_leaf(
    leaf: Mapping[str, Any],
) -> tuple[dict[str, str], str | None, list[str]]:
    """Extract ``(artifacts_map, sha256sums_sha256, errors)`` from ``artifact_checksums`` leaf."""
    errors: list[str] = []
    sha256sums_raw = leaf.get("sha256sums_sha256")
    sha256sums_expected: str | None = None
    if sha256sums_raw is not None:
        if is_sha256_hex(sha256sums_raw):
            sha256sums_expected = str(sha256sums_raw).lower()
        else:
            errors.append("invalid sha256sums_sha256 digest in artifact_checksums leaf")

    artifacts_map: dict[str, str] = {}
    nested = leaf.get("artifacts")
    if isinstance(nested, Mapping):
        for fname, digest in nested.items():
            name_s = str(fname)
            if not is_safe_artifact_name(name_s):
                errors.append(f"unsafe artifact filename: {name_s!r}")
                continue
            if not is_sha256_hex(digest):
                errors.append(f"invalid sha256 digest for artifact {name_s!r}")
                continue
            artifacts_map[name_s] = str(digest).lower()
    else:
        for fname, digest in leaf.items():
            name_s = str(fname)
            if name_s == "sha256sums_sha256":
                continue
            if not is_safe_artifact_name(name_s):
                errors.append(f"unsafe artifact filename: {name_s!r}")
                continue
            if not is_sha256_hex(digest):
                errors.append(f"invalid sha256 digest for artifact {name_s!r}")
                continue
            artifacts_map[name_s] = str(digest).lower()

    if not artifacts_map and not errors:
        errors.append("artifact_checksums leaf contains no artifacts")
    return artifacts_map, sha256sums_expected, errors


def parse_sha256sums_text(text: str) -> tuple[dict[str, str], list[str]]:
    """Parse standard ``SHA256SUMS.txt`` content into ``(entries, errors)``."""
    entries: dict[str, str] = {}
    errors: list[str] = []
    for lineno, raw_line in enumerate(text.splitlines(), start=1):
        line = raw_line.strip()
        if not line:
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            errors.append(f"malformed SHA256SUMS.txt line {lineno}")
            continue
        digest, fname = parts[0].strip().lower(), parts[1].strip()
        fname = fname.removeprefix("*")
        if not is_sha256_hex(digest):
            errors.append(f"invalid digest on SHA256SUMS.txt line {lineno}")
            continue
        if not is_safe_artifact_name(fname):
            errors.append(f"unsafe filename on SHA256SUMS.txt line {lineno}: {fname!r}")
            continue
        entries[fname] = digest
    return entries, errors
