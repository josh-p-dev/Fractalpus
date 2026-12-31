"""Ultra-fast (<5ms) native Blood CLI hot-path portal with fail-closed SHA-256 verification."""

from __future__ import annotations

import os
import sys
import time
from collections.abc import Sequence
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    # On Python 3.10–3.12, importing pathlib also loads urllib.parse.
    from pathlib import Path

NATIVE_HOTPATH_DOMAINS: tuple[str, ...] = (
    "status", "bus", "mcp", "hooks", "intel", "quality", "architect",
)
CREATE_NO_WINDOW: int = 0x08000000

_POLICY: Any = None
_YIN_YANG_EXACT: frozenset[str] = frozenset(
    {"--verify-live", "--jev", "--openrouter", "--deepseek", "-h", "--help"}
)
_YIN_YANG_PREFIXES: tuple[str, ...] = (
    "--verify-live=", "--jev=", "--openrouter=", "--deepseek=",
)
_BUS_MONKEYPATCH_MODULES: tuple[str, ...] = (
    "scripts.org_bus", "org_bus", "scripts.fractalpus_cli", "fractalpus_cli",
)
_BUS_DIRECTORY_NATIVE_SUBCOMMANDS: frozenset[str] = frozenset({"load", "resolve"})
_BUS_STATUS_PYTHON_ONLY_FLAGS: frozenset[str] = frozenset({
    "--manifest", "--registry-json", "--tree", "--ascii", "--summary",
    "--format", "--include-retired", "--all-active", "--all",
    "--only-active", "--max-age-hours",
})
_BUS_STATUS_PYTHON_ONLY_PREFIXES: tuple[str, ...] = tuple(
    f"{flag}=" for flag in _BUS_STATUS_PYTHON_ONLY_FLAGS
)
_HEX_CHARS: frozenset[str] = frozenset("0123456789abcdef")


def _policy() -> Any:
    """Load ``native_cutover/policy.py`` directly without importing heavy package modules."""
    global _POLICY
    if _POLICY is not None:
        return _POLICY
    mod = sys.modules.get("fractalpus.native_cutover.policy")
    if mod is not None:
        _POLICY = mod
        return mod
    import importlib.util

    policy_path = os.path.join(
        os.path.dirname(os.path.abspath(__file__)),
        "native_cutover",
        "policy.py",
    )
    spec = importlib.util.spec_from_file_location("fractalpus.native_cutover.policy", policy_path)
    if spec is None or spec.loader is None:
        raise ImportError(f"Unable to load native dispatch policy from {policy_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["fractalpus.native_cutover.policy"] = mod
    spec.loader.exec_module(mod)
    _POLICY = mod
    return mod


def is_native_disabled() -> bool:
    """Return True when native Blood hot-path routing is explicitly disabled."""
    return bool(_policy().is_native_blood_disabled())


def is_native_first_enabled() -> bool:
    """Return True when native-first routing is enabled and not disabled."""
    return bool(_policy().is_native_first_enabled())


def has_yin_yang_s1_s2_flags(argv: Sequence[str]) -> bool:
    """Return True if argv requests S1/S2 live intelligence or help flags."""
    return any(tok in _YIN_YANG_EXACT or tok.startswith(_YIN_YANG_PREFIXES) for tok in argv)


def _win_kwargs() -> dict[str, Any]:
    return {"creationflags": CREATE_NO_WINDOW} if os.name == "nt" else {}


def _sha256_file(path: Path) -> str:
    import hashlib

    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _lookup_sha256sums(sums_path: Path, filename: str) -> str | None:
    from pathlib import Path

    try:
        text = sums_path.read_text(encoding="utf-8", errors="replace")
    except OSError:
        return None
    target = filename.lower() if os.name == "nt" else filename
    for raw_line in text.splitlines():
        line = raw_line.strip()
        if not line or line.startswith("#"):
            continue
        parts = line.split(None, 1)
        if len(parts) != 2:
            continue
        digest = parts[0].strip().lower()
        if len(digest) != 64 or any(c not in _HEX_CHARS for c in digest):
            continue
        entry = parts[1].strip().lstrip("*").strip()
        if entry.startswith(("./", ".\\")):
            entry = entry[2:]
        base = Path(entry).name
        if os.name == "nt":
            if base.lower() == target or entry.lower() == target:
                return digest
        elif base == target or entry == target:
            return digest
    return None


def _candidate_binary_paths(repo_root: Path | None) -> list[Path]:
    import shutil
    from pathlib import Path

    names = (
        ("fractalpus-native.exe", "fractalpus-native")
        if os.name == "nt"
        else ("fractalpus-native", "fractalpus-native.exe")
    )
    candidates: list[Path] = []
    env_bin = os.environ.get(_policy().NATIVE_BIN_ENV, "").strip()
    if env_bin:
        p = Path(env_bin).expanduser()
        if p.is_file():
            candidates.append(p)

    primary = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    roots = [primary]
    plugin_root = Path(__file__).resolve().parents[1]
    try:
        if primary.resolve() != plugin_root:
            roots.append(plugin_root)
    except OSError:
        roots.append(plugin_root)

    for root in roots:
        for rel in (Path("fractalpus-native/target/release"), Path(".ops/bin")):
            candidates.extend(root / rel / name for name in names)
    candidates.extend(Path.home() / ".fractalpus" / "bin" / name for name in names)
    which_hit = shutil.which("fractalpus-native")
    if which_hit:
        candidates.append(Path(which_hit))

    seen: set[str] = set()
    unique: list[Path] = []
    for cand in candidates:
        key = str(cand).lower() if os.name == "nt" else str(cand)
        if key not in seen:
            seen.add(key)
            unique.append(cand)
    return unique


def resolve_native_binary(repo_root: Path | None = None) -> tuple[Path | None, str, str]:
    """Resolve and SHA-256 verify ``fractalpus-native``; fail closed on mismatch."""
    if is_native_disabled():
        return (None, "", "native_disabled")

    exe: Path | None = None
    for cand in _candidate_binary_paths(repo_root):
        try:
            if cand.is_file():
                exe = cand.resolve()
                break
        except OSError:
            continue
    if exe is None:
        return (None, "", "binary_not_found")

    try:
        actual_sha256 = _sha256_file(exe)
    except OSError:
        return (None, "", "binary_unreadable")

    sums_path = exe.parent / "SHA256SUMS.txt"
    if not sums_path.is_file():
        return (None, actual_sha256, "sha256sums_missing")
    expected = _lookup_sha256sums(sums_path, exe.name)
    if expected is None:
        return (None, actual_sha256, "sha256sums_entry_missing")
    if expected != actual_sha256:
        return (None, actual_sha256, "sha256_mismatch")
    return (exe, actual_sha256, "verified_sha256sums")


def _normalize_domain(domain: str) -> str:
    cleaned = "".join(ch if ch.isalnum() else "_" for ch in str(domain).strip().lower())
    return "_".join(p for p in cleaned.split("_") if p) or "native"


def record_native_portal_receipt(
    ledger_path: Path,
    *,
    domain: str,
    used_native: bool,
    elapsed_ms: float,
    binary_sha256: str = "",
    fallback_reason: str = "",
    python_baseline_ms: float = 60.0,
) -> dict[str, Any]:
    """Append canonical ``invoked`` + ``effective``/``degraded`` JSONL receipt pair."""
    import json
    import uuid
    from datetime import datetime, timezone
    from pathlib import Path

    norm = _normalize_domain(domain)
    cap_id = f"native_blood.{norm}"
    exec_id, evt1_id, evt2_id = uuid.uuid4().hex, uuid.uuid4().hex, uuid.uuid4().hex
    ts = datetime.now(timezone.utc).isoformat().replace("+00:00", "Z")
    lat = round(max(0.0, float(elapsed_ms)), 3)
    base_ms = round(max(0.0, float(python_baseline_ms)), 3)
    saved = round(max(0.0, base_ms - lat), 3) if used_native else 0.0
    sha = str(binary_sha256 or "")
    execution_mode = "native_executed" if used_native else "python_fallback"

    invoked_meta = {
        "domain": norm, "target": str(domain), "crate": norm, "used_native": bool(used_native),
        "execution_mode": execution_mode,
        "latency_ms": 0.0, "python_baseline_ms": base_ms, "saved_ms": 0.0, "binary_sha256": sha,
    }
    final_meta: dict[str, Any] = {
        "domain": norm, "target": str(domain), "crate": norm, "used_native": bool(used_native),
        "execution_mode": execution_mode,
        "latency_ms": lat, "python_baseline_ms": base_ms, "saved_ms": saved, "binary_sha256": sha,
    }
    if used_native:
        final_meta["native_ms"] = lat
    else:
        final_meta["fallback_reason"] = str(fallback_reason or "native_unavailable")

    def _evt(eid: str, parent: str | None, st: str, meta: dict[str, Any]) -> dict[str, Any]:
        return {
            "schema_version": "1.0", "event_id": eid, "execution_id": exec_id,
            "parent_event_id": parent, "capability_id": cap_id, "kind": "native_blood",
            "state": st, "stage": st, "used_native": bool(used_native),
            "execution_mode": execution_mode,
            "provenance": "live_execution", "timestamp": ts, "timestamp_utc": ts,
            "detail": dict(meta), "details": dict(meta), "metadata": dict(meta),
        }

    evt1 = _evt(evt1_id, None, "invoked", invoked_meta)
    evt2 = _evt(evt2_id, evt1_id, "effective" if used_native else "degraded", final_meta)

    path = Path(ledger_path)
    path.parent.mkdir(parents=True, exist_ok=True)
    raw = (
        json.dumps(evt1, separators=(",", ":"), sort_keys=True) + "\n"
        + json.dumps(evt2, separators=(",", ":"), sort_keys=True) + "\n"
    ).encode("utf-8")
    fd = os.open(str(path), os.O_APPEND | os.O_CREAT | os.O_WRONLY, 0o644)
    try:
        os.write(fd, raw)
    finally:
        os.close(fd)

    return {
        "execution_id": exec_id, "capability_id": cap_id, "used_native": bool(used_native),
        "execution_mode": execution_mode,
        "ledger_path": str(path), "saved_ms": saved, "latency_ms": lat, "events": [evt1, evt2],
    }


def _resolve_ledger_path(repo_root: Path | None, ledger_path: Path | None) -> Path | None:
    from pathlib import Path

    if ledger_path is not None:
        return Path(ledger_path)
    base = Path(repo_root).expanduser() if repo_root is not None else Path.cwd()
    return (base / ".ops" / "capability_ledger.jsonl") if (base / ".ops").is_dir() else None


def _best_effort_record(ledger_path: Path | None, **kwargs: Any) -> None:
    if ledger_path is None:
        return
    try:
        record_native_portal_receipt(ledger_path, **kwargs)
    except Exception:
        pass


def _emit_native_version(as_json: bool, available: bool, version: str | None, exe: Path | None, sha: str, reason: str) -> int:
    import json

    if as_json:
        print(json.dumps({
            "available": available, "version": version,
            "binary_path": str(exe) if exe is not None else None,
            "sha256": sha, "reason": reason,
        }, indent=2))
    elif available and exe is not None:
        print(f"{version} ({exe} sha256={sha[:12]} {reason})")
    else:
        print(f"fractalpus-native unavailable ({reason})")
    return 0


def _handle_native_version(argv: Sequence[str], repo_root: Path | None) -> int:
    import subprocess

    as_json = "--json" in argv[1:]
    exe, sha, reason = resolve_native_binary(repo_root)
    if exe is not None:
        try:
            proc = subprocess.run(
                [str(exe), "--version"],
                capture_output=True, text=True, timeout=5.0, check=False, **_win_kwargs(),
            )
            if proc.returncode == 0:
                ver = (proc.stdout or proc.stderr or "").strip()
                return _emit_native_version(as_json, True, ver, exe, sha, reason)
            reason = f"native_exit_{proc.returncode}"
        except (OSError, subprocess.SubprocessError):
            reason = "version_probe_failed"
    return _emit_native_version(as_json, False, None, None, sha, reason)


def _route_hotpath(
    cmd: str, stripped_rest: list[str], *, explicit_native: bool, native_first: bool,
) -> tuple[str, list[str]] | None:
    first = stripped_rest[0] if stripped_rest else ""
    if cmd == "status":
        return ("status", ["status", *stripped_rest]) if explicit_native else None
    if cmd == "bus":
        if (
            first in ("status", "inbox", "directory")
            and (explicit_native or native_first)
            and not any(mod in sys.modules for mod in _BUS_MONKEYPATCH_MODULES)
        ):
            if first == "directory":
                sub = stripped_rest[1] if len(stripped_rest) > 1 else ""
                if sub not in _BUS_DIRECTORY_NATIVE_SUBCOMMANDS:
                    return None
            elif first == "status" and any(
                tok in _BUS_STATUS_PYTHON_ONLY_FLAGS
                or tok.startswith(_BUS_STATUS_PYTHON_ONLY_PREFIXES)
                for tok in stripped_rest[1:]
            ):
                return None
            return ("bus", ["bus", *stripped_rest])
        return None
    if cmd == "hooks":
        if first in ("--version", "pre-tool-use", "post-tool-use", "pre-invocation"):
            return ("hooks", ["hooks", *stripped_rest])
        return None
    if cmd == "architect":
        if first in ("scan", "cones") and (explicit_native or native_first):
            return ("architect", ["architect", *stripped_rest])
        return None
    if cmd == "mcp":
        if first in ("serve", "--version") and (explicit_native or native_first):
            return ("mcp", ["mcp", *stripped_rest])
        return None
    if cmd == "quality-gates":
        return ("quality", ["quality-gates", *stripped_rest])
    if cmd in ("intel", "quality") and (explicit_native or native_first):
        return (cmd, [cmd, *stripped_rest])
    return None


def try_native_cli_hotpath(
    argv: Sequence[str],
    *,
    repo_root: Path | None = None,
    ledger_path: Path | None = None,
) -> int | None:
    """Execute ``argv`` via verified native Blood binary, or return ``None`` for Python fallback."""
    if argv and argv[0] == "--native-version" and all(t == "--json" for t in argv[1:]):
        return _handle_native_version(argv, repo_root)
    if not argv or is_native_disabled() or has_yin_yang_s1_s2_flags(argv):
        return None

    cmd = argv[0]
    rest = list(argv[1:])
    explicit_native = any(t in ("--native", "--fast") for t in rest)
    stripped_rest = [t for t in rest if t not in ("--native", "--fast")]
    routed = _route_hotpath(
        cmd, stripped_rest, explicit_native=explicit_native, native_first=is_native_first_enabled(),
    )
    if routed is None:
        return None

    domain, forward_args = routed
    resolved_ledger = _resolve_ledger_path(repo_root, ledger_path)
    policy = _policy()
    exe, sha, reason = resolve_native_binary(repo_root)
    gate = policy.evaluate_native_dispatch_gate(
        verified=exe is not None,
        has_binary=exe is not None,
        tampered=(reason == "sha256_mismatch"),
        verification_reason=reason,
    )
    if not gate.allow_native or exe is None:
        if explicit_native or gate.tampered:
            _best_effort_record(
                resolved_ledger, domain=domain, used_native=False,
                elapsed_ms=0.0, binary_sha256=sha, fallback_reason=gate.reason,
            )
        return None

    import json
    import subprocess

    raw_timeout = os.environ.get("FRACTALPUS_NATIVE_PORTAL_TIMEOUT_S", "").strip()
    try:
        timeout_s = max(0.1, float(raw_timeout)) if raw_timeout else 2.0
    except ValueError:
        timeout_s = 2.0

    t0 = time.perf_counter()
    proc: subprocess.CompletedProcess[str] | None = None
    timed_out = False
    os_error_msg: str | None = None
    try:
        proc = subprocess.run(
            [str(exe), *forward_args],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **_win_kwargs(),
        )
    except subprocess.TimeoutExpired:
        timed_out = True
    except OSError as exc:
        os_error_msg = str(exc)

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    outcome = policy.classify_native_process_outcome(
        returncode=proc.returncode if proc is not None else None,
        timed_out=timed_out,
        os_error=os_error_msg,
        fallback_on_nonzero=True,
    )
    if outcome.used_native and proc is not None:
        stdout_text = proc.stdout or ""
        if not stdout_text.strip():
            _best_effort_record(
                resolved_ledger, domain=domain, used_native=False,
                elapsed_ms=elapsed_ms, binary_sha256=sha, fallback_reason="native_empty_stdout",
            )
            return None
        if "--json" in forward_args:
            try:
                json.loads(stdout_text)
            except (ValueError, TypeError):
                _best_effort_record(
                    resolved_ledger, domain=domain, used_native=False,
                    elapsed_ms=elapsed_ms, binary_sha256=sha, fallback_reason="native_invalid_json",
                )
                return None
        sys.stdout.write(stdout_text)
        sys.stdout.flush()
        stderr_text = proc.stderr or ""
        if stderr_text:
            sys.stderr.write(stderr_text)
            sys.stderr.flush()
        _best_effort_record(
            resolved_ledger, domain=domain, used_native=True,
            elapsed_ms=elapsed_ms, binary_sha256=sha,
        )
        return 0
    if timed_out:
        _best_effort_record(
            resolved_ledger, domain=domain, used_native=False,
            elapsed_ms=elapsed_ms, binary_sha256=sha, fallback_reason=outcome.reason,
        )
        return None
    if os_error_msg is not None:
        _best_effort_record(
            resolved_ledger, domain=domain, used_native=False,
            elapsed_ms=elapsed_ms, binary_sha256=sha, fallback_reason="os_error",
        )
        return None
    if outcome.should_fallback or proc is None:
        _best_effort_record(
            resolved_ledger, domain=domain, used_native=False,
            elapsed_ms=elapsed_ms, binary_sha256=sha, fallback_reason=outcome.reason,
        )
        return None

    _best_effort_record(
        resolved_ledger, domain=domain, used_native=False,
        elapsed_ms=elapsed_ms, binary_sha256=sha, fallback_reason=outcome.reason,
    )
    return int(proc.returncode)
