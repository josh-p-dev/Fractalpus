"""Python-parity bridge for native Blood SmartScripts S0 execution (WN6-02)."""
from __future__ import annotations
from dataclasses import asdict, dataclass, field
import json
import math
from pathlib import Path
import subprocess
import tempfile
from typing import Any, Callable, Mapping, Sequence
from fractalpus.smartscripts.native_wal_motif_miner import resolve_native_smartscripts_binary
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

_SHELL_META = ("&&", "||", "$(", ";", "|", "`", ">", "<", "\n", "\r", "\x00")
_FORBIDDEN_LAUNCHERS = frozenset({"sh", "bash", "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe"})
_FORBIDDEN_SUBS = (".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", ".aws/credentials", ".ssh/", ".gnupg/", ".npmrc", ".netrc", "secrets.json", "credentials.json")
_FORBIDDEN_EXTS = (".pem", ".key", ".p12", ".pfx")

def _norm(s: str) -> str:
    return s.replace("\\", "/").lower()

def _check_safe_text(val: str) -> None:
    if any(tok in val for tok in _SHELL_META):
        raise ValueError(f"bucket_a_blocked: shell metacharacter in {val!r}")
    low = _norm(val)
    if any(pat in low for pat in _FORBIDDEN_SUBS):
        raise ValueError(f"bucket_a_blocked: forbidden secret pattern in {val!r}")
    if any(s == "keystore" or any(s.endswith(e) for e in _FORBIDDEN_EXTS) for s in (x.strip() for x in low.split("/"))):
        raise ValueError(f"bucket_a_blocked: forbidden key/keystore path {val!r}")

def _check_path(path: str) -> None:
    t = path.strip()
    if not t or "\x00" in t:
        raise ValueError("bucket_a_blocked: empty or NUL path")
    n = _norm(t)
    if n == ".." or n.startswith("../") or n.endswith("/..") or "/../" in n:
        raise ValueError(f"bucket_a_blocked: path traversal in {path!r}")
    _check_safe_text(t)

def _short_has(arg: str, ch: str) -> bool:
    return len(arg) >= 2 and arg.startswith("-") and not arg.startswith("--") and ch in arg[1:]

def check_bucket_a_step(argv: Sequence[str] | None = None, path: str | None = None, inputs: Mapping[str, Any] | None = None) -> None:
    """Fail-closed Bucket-A check matching native Blood executor_safety.blood."""
    if path is not None:
        _check_path(path)
    for v in (inputs or {}).values():
        _check_safe_text(str(v))
    if argv is None:
        return
    if not argv or not str(argv[0]).strip():
        raise ValueError("bucket_a_blocked: empty program")
    prog = str(argv[0])
    if any(c in prog for c in (" ", "\t", "\n", "\r", "\x00")):
        raise ValueError(f"bucket_a_blocked: whitespace/control in program {prog!r}")
    base = _norm(prog.strip()).rsplit("/", 1)[-1]
    if base in _FORBIDDEN_LAUNCHERS:
        raise ValueError(f"bucket_a_blocked: forbidden shell launcher {prog!r}")
    _check_safe_text(prog)
    args = [str(a) for a in argv[1:]]
    for a in args:
        _check_safe_text(a)
        if a == "--no-verify":
            raise ValueError("bucket_a_blocked: --no-verify is forbidden")
    stem = base[:-4] if base.endswith(".exe") else base
    if stem == "rm" and any(a == "--recursive" or _short_has(a, "r") or _short_has(a, "R") for a in args) and any(a == "--force" or _short_has(a, "f") for a in args):
        raise ValueError("bucket_a_blocked: destructive rm -rf is forbidden")
    if stem in {"rmdir", "rd"} and any(a.lower() == "/s" for a in args):
        raise ValueError("bucket_a_blocked: destructive rmdir /s is forbidden")
    if stem == "del" and any(a.lower() == "/f" for a in args) and any(a.lower() == "/s" for a in args):
        raise ValueError("bucket_a_blocked: destructive del /f /s is forbidden")
    if stem in {"remove-item", "ri"} and any(a.lower() == "-recurse" for a in args) and any(a.lower() == "-force" for a in args):
        raise ValueError("bucket_a_blocked: destructive Remove-Item -Recurse -Force is forbidden")
    if stem == "git":
        i, sub, sub_idx = 0, "", 0
        while i < len(args):
            if args[i] in {"-C", "-c", "--git-dir", "--work-tree"}:
                i += 2
                continue
            if not args[i].startswith("-"):
                sub, sub_idx = args[i].lower(), i
                break
            i += 1
        rest = args[sub_idx + 1 :]
        if sub == "commit" and any(a == "-n" or _short_has(a, "n") for a in rest):
            raise ValueError("bucket_a_blocked: git commit -n (--no-verify) is forbidden")
        if sub == "push" and any(a in {"--force", "-f", "--force-with-lease", "--force-if-includes"} or a.startswith("--force-with-lease=") or _short_has(a, "f") or a.startswith("+") for a in rest):
            raise ValueError("bucket_a_blocked: git force-push is forbidden")

def _coerce_one(name: str, ptype: str, raw: Any, allowed: Sequence[str]) -> Any:
    t = ptype.strip().lower()
    if t in {"str", "string"}:
        s = str(raw)
        if "\x00" in s:
            raise ValueError(f"param '{name}' contains embedded NUL byte")
        val: Any = s
    elif t in {"int", "i64", "integer"}:
        if isinstance(raw, bool) or not str(raw).strip():
            raise ValueError(f"param '{name}' expected int, got {raw!r}")
        val = int(str(raw).strip(), 10)
    elif t in {"float", "f64", "number"}:
        if isinstance(raw, bool) or not str(raw).strip():
            raise ValueError(f"param '{name}' expected finite float, got {raw!r}")
        f = float(str(raw).strip())
        if not math.isfinite(f):
            raise ValueError(f"param '{name}' expected finite float, got {raw!r}")
        val = f
    elif t in {"bool", "boolean"}:
        low = str(raw).strip().lower()
        if isinstance(raw, bool):
            val = raw
        elif low in {"true", "1", "yes"}:
            val = True
        elif low in {"false", "0", "no"}:
            val = False
        else:
            raise ValueError(f"param '{name}' expected bool, got {raw!r}")
    elif t in {"json", "json_object", "object"}:
        s = json.dumps(raw) if isinstance(raw, (dict, list)) else str(raw).strip()
        if not s:
            raise ValueError(f"param '{name}' expected json, got empty")
        val = json.dumps(json.loads(s), separators=(",", ":"))
    elif t in {"path", "filepath", "file_path"}:
        s = str(raw).strip()
        _check_path(s)
        val = s
    elif t in {"list", "array"}:
        items = list(raw) if isinstance(raw, (list, tuple)) else (json.loads(str(raw).strip()) if str(raw).strip().startswith("[") else [x.strip() for x in str(raw).split(",") if x.strip()])
        if not isinstance(items, list):
            raise ValueError(f"param '{name}' expected list")
        val = json.dumps([str(x) for x in items], separators=(",", ":"))
    else:
        raise ValueError(f"param '{name}' unsupported type '{ptype}'")
    if allowed and str(raw) not in allowed and str(val) not in allowed:
        raise ValueError(f"param '{name}' value {raw!r} not in allowed_values")
    return val

def coerce_typed_inputs(raw_inputs: Mapping[str, Any] | None, input_schema: Sequence[Mapping[str, Any]] | None) -> dict[str, Any]:
    """Schema-aware typed input coercion with fail-closed validation."""
    raw = dict(raw_inputs or {})
    if not input_schema:
        return raw
    by_name = {str(p["name"]): p for p in input_schema}
    for k in raw:
        if k not in by_name:
            raise ValueError(f"unknown parameter '{k}'")
    out: dict[str, Any] = {}
    for name, spec in by_name.items():
        ptype, allowed = str(spec.get("param_type", spec.get("type", "str"))), [str(x) for x in (spec.get("allowed_values") or [])]
        if name in raw:
            out[name] = _coerce_one(name, ptype, raw[name], allowed)
        elif spec.get("default") is not None:
            out[name] = _coerce_one(name, ptype, spec["default"], allowed)
        elif spec.get("required", False):
            raise ValueError(f"missing required parameter '{name}'")
    return out

def _resolve_native_bin(native_bin: str | Path | None = None) -> Path | None:
    if native_bin is not None:
        return Path(native_bin) if Path(native_bin).is_file() else None
    found = resolve_native_smartscripts_binary()
    bp = found.get("binary_path") if isinstance(found, Mapping) else found
    if bp and Path(bp).is_file():
        return Path(bp)
    for cand in (Path.home() / ".local/bin/fractalpus-native.exe", Path.home() / ".local/bin/fractalpus-native"):
        if cand.is_file():
            return cand
    return None

@dataclass(frozen=True)
class PortalStepReceipt:
    ok: bool; exit_code: int; engine: str; stdout: str = ""; stderr: str = ""; error: str | None = None  # noqa: E702
    bucket_a_blocked: bool = False; fallback_used: bool = False; fallback_reason: str | None = None  # noqa: E702
    coerced_inputs: dict[str, Any] = field(default_factory=dict)
    def to_dict(self) -> dict[str, Any]:
        return asdict(self)

@dataclass(frozen=True)
class ParityReceipt:
    native: PortalStepReceipt; python: PortalStepReceipt; differential_match: bool  # noqa: E702
    def to_dict(self) -> dict[str, Any]:
        return {"native": self.native.to_dict(), "python": self.python.to_dict(), "differential_match": self.differential_match}

def _extract_step(step_spec: Any) -> tuple[list[str], Sequence[Mapping[str, Any]] | None, Callable[..., Any] | None, str | None]:
    if hasattr(step_spec, "kind") and (hasattr(step_spec, "spec") or hasattr(step_spec, "params")):
        if getattr(step_spec, "kind") != "det":
            raise ValueError(f"unsupported DagNode kind {getattr(step_spec, 'kind')!r} for S0 portal")
        d = dict(getattr(step_spec, "spec", None) or getattr(step_spec, "params", None) or {})
    else:
        d = dict(step_spec)
    p = dict(d.get("params") or d.get("spec") or {})
    raw_argv = d.get("argv") or d.get("command_argv") or d.get("command") or p.get("argv") or p.get("command_argv") or p.get("command") or []
    argv = list(raw_argv) if isinstance(raw_argv, (list, tuple)) else []
    return argv, d.get("input_schema") or p.get("input_schema"), d.get("callable") or p.get("callable"), d.get("path") or p.get("path")

def _run_native(bin_path: Path, argv: list[str], coerced: dict[str, Any], schema: Sequence[Mapping[str, Any]] | None, dry_run: bool, timeout_s: float) -> PortalStepReceipt:
    manifest = {"skill_id": "wn6-02-portal-step", "workflow_name": "Portal S0 Step", "enabled": True, "input_schema": list(schema or []), "steps": [{"step_index": 0, "action": argv[0], "step_kind": "native_command", "command_argv": argv}]}
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
        json.dump(manifest, tf)
        mpath = Path(tf.name)
    try:
        cmd = [str(bin_path), "smartscripts", "run", "--manifest", str(mpath)] + [x for k, v in coerced.items() for x in ("--input", f"{k}={v}")] + (["--dry-run"] if dry_run else [])
        proc = subprocess.run(cmd, capture_output=True, text=True, shell=False, timeout=timeout_s, **windows_silent_subprocess_kwargs())
        payload = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
        return PortalStepReceipt(ok=bool(payload.get("ok", proc.returncode == 0)), exit_code=int(payload.get("exit_code", proc.returncode)), engine="native", stdout=str(payload.get("stdout", proc.stdout)), stderr=str(payload.get("stderr", proc.stderr)), error=payload.get("error"), coerced_inputs=dict(coerced))
    finally:
        mpath.unlink(missing_ok=True)

def _run_python(argv: list[str], coerced: dict[str, Any], fn: Callable[..., Any] | None, dry_run: bool, timeout_s: float, fallback_used: bool, fallback_reason: str | None) -> PortalStepReceipt:
    if dry_run:
        return PortalStepReceipt(ok=True, exit_code=0, engine="python", coerced_inputs=dict(coerced), fallback_used=fallback_used, fallback_reason=fallback_reason)
    if fn is not None:
        return PortalStepReceipt(ok=True, exit_code=0, engine="python", stdout=str(fn(coerced)), coerced_inputs=dict(coerced), fallback_used=fallback_used, fallback_reason=fallback_reason)
    proc = subprocess.run(argv, capture_output=True, text=True, shell=False, timeout=timeout_s, **windows_silent_subprocess_kwargs())
    return PortalStepReceipt(ok=proc.returncode == 0, exit_code=proc.returncode, engine="python", stdout=proc.stdout, stderr=proc.stderr, coerced_inputs=dict(coerced), fallback_used=fallback_used, fallback_reason=fallback_reason)

def verify_differential_parity(step_spec: Any, inputs: Mapping[str, Any] | None = None, *, input_schema: Sequence[Mapping[str, Any]] | None = None, native_bin: str | Path | None = None, dry_run: bool = False, timeout_s: float = 30.0) -> ParityReceipt:
    """Run both native and pure-Python S0 paths and verify differential I/O equivalence."""
    nat = execute_s0_step(step_spec, inputs, input_schema=input_schema, native_bin=native_bin, dry_run=dry_run, timeout_s=timeout_s, prefer_native=True, verify_parity=False)
    py = execute_s0_step(step_spec, inputs, input_schema=input_schema, native_bin=None, dry_run=dry_run, timeout_s=timeout_s, prefer_native=False, verify_parity=False)
    assert isinstance(nat, PortalStepReceipt) and isinstance(py, PortalStepReceipt)
    return ParityReceipt(native=nat, python=py, differential_match=(nat.ok == py.ok and nat.exit_code == py.exit_code and nat.bucket_a_blocked == py.bucket_a_blocked and nat.coerced_inputs == py.coerced_inputs))

def execute_s0_step(step_spec: Any, inputs: Mapping[str, Any] | None = None, *, input_schema: Sequence[Mapping[str, Any]] | None = None, native_bin: str | Path | None = None, dry_run: bool = False, timeout_s: float = 30.0, prefer_native: bool = True, verify_parity: bool = False) -> PortalStepReceipt | ParityReceipt:
    """Execute an S0 deterministic step via native Blood with fail-closed Bucket-A & Python parity."""
    if verify_parity:
        return verify_differential_parity(step_spec, inputs, input_schema=input_schema, native_bin=native_bin, dry_run=dry_run, timeout_s=timeout_s)
    argv, spec_schema, fn, path = _extract_step(step_spec)
    schema = input_schema if input_schema is not None else spec_schema
    try:
        coerced = coerce_typed_inputs(inputs, schema)
        check_bucket_a_step(argv=argv if argv else None, path=path, inputs=coerced)
    except ValueError as exc:
        msg = str(exc)
        return PortalStepReceipt(ok=False, exit_code=2, engine="guard", error=msg, bucket_a_blocked=msg.startswith("bucket_a_blocked:"))
    if prefer_native and argv and fn is None:
        resolved = _resolve_native_bin(native_bin)
        if resolved is None:
            return _run_python(argv, coerced, fn, dry_run, timeout_s, True, "native_binary_unavailable")
        try:
            return _run_native(resolved, argv, coerced, schema, dry_run, timeout_s)
        except Exception as exc:
            return _run_python(argv, coerced, fn, dry_run, timeout_s, True, f"native_invocation_error:{type(exc).__name__}")
    return _run_python(argv, coerced, fn, dry_run, timeout_s, False, None)

def execute_v2_s0_node(node: Any, inputs: Mapping[str, Any] | None = None, **kwargs: Any) -> PortalStepReceipt | ParityReceipt:
    """Route a smartscript.v2 DagNode(kind='det') through the native S0 portal bridge."""
    return execute_s0_step(node, inputs, **kwargs)
