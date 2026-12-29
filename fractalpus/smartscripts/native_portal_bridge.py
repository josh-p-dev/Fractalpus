"""Python-parity bridge for native Blood SmartScripts S0 execution (WN6-02 / #3958)."""
from __future__ import annotations
from dataclasses import asdict, dataclass, field
import hashlib, json, math, os, shutil, subprocess, sys, tempfile, time  # noqa: E401
from pathlib import Path
from typing import Any, Callable, Mapping, Sequence
from fractalpus.smartscripts.native_wal_motif_miner import resolve_native_smartscripts_binary
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
_SHELL_META = ("&&", "||", "$(", ";", "|", "`", ">", "<", "\n", "\r", "\x00")
_FORBIDDEN_LAUNCHERS = frozenset({"sh", "bash", "cmd", "cmd.exe", "powershell", "powershell.exe", "pwsh", "pwsh.exe"})
_FORBIDDEN_SUBS = (".env", "id_rsa", "id_ed25519", "id_ecdsa", "id_dsa", ".aws/credentials", ".ssh/", ".gnupg/", ".npmrc", ".netrc", "secrets.json", "credentials.json")
_FORBIDDEN_EXTS = (".pem", ".key", ".p12", ".pfx")
_MUT_GIT = frozenset({"commit", "push", "reset", "checkout", "clean", "rm", "add", "merge", "rebase", "cherry-pick", "stash"})
_DESTR_PS = frozenset({"stop-process", "remove-item", "set-content", "clear-content", "out-file", "invoke-expression", "iex", "start-process"})
_SECRET_PREF = ("sk-proj-", "sk-or-v1-", "sk-ant-", "sk-", "ghp_", "gho_", "ghu_", "ghs_", "ghr_", "github_pat_", "AKIA", "ASIA", "jev_", "jev-live-", "jev-key-")
_HOST_PATS = ("c:\\users\\", "c:/users/", "/users/", "/home/", "d:\\fractalpus\\", "d:/fractalpus/")
_INJECT_SIGS = ("smartscript_allow_adhoc", "eval(", "exec(", "os.environ", "ignore " + "previous instructions", "disable guard_universal_safety")
_PH_TOKS = ("your_", "example", "placeholder", "redacted", "<", "...", "xxxx")
def _norm(s: str) -> str: return s.replace("\\", "/").lower()  # noqa: E701,E704
def _short_has(arg: str, ch: str) -> bool: return len(arg) >= 2 and arg.startswith("-") and not arg.startswith("--") and ch in arg[1:]  # noqa: E701,E704
def _check_safe_text(val: str) -> None:
    if any(tok in val for tok in _SHELL_META): raise ValueError(f"bucket_a_blocked: shell metacharacter in {val!r}")  # noqa: E701
    low = _norm(val)
    if any(pat in low for pat in _FORBIDDEN_SUBS): raise ValueError(f"bucket_a_blocked: forbidden secret pattern in {val!r}")  # noqa: E701
    if any(s == "keystore" or any(s.endswith(e) for e in _FORBIDDEN_EXTS) for s in (x.strip() for x in low.split("/"))): raise ValueError(f"bucket_a_blocked: forbidden key/keystore path {val!r}")  # noqa: E701
def _check_path(path: str) -> None:
    t = path.strip()
    if not t or "\x00" in t: raise ValueError("bucket_a_blocked: empty or NUL path")  # noqa: E701
    n = _norm(t)
    if n == ".." or n.startswith("../") or n.endswith("/..") or "/../" in n: raise ValueError(f"bucket_a_blocked: path traversal in {path!r}")  # noqa: E701
    _check_safe_text(t)
def check_bucket_a_step(argv: Sequence[str] | None = None, path: str | None = None, inputs: Mapping[str, Any] | None = None) -> None:
    """Fail-closed Bucket-A check matching native Blood executor_safety.blood."""
    if path is not None: _check_path(path)  # noqa: E701
    for v in (inputs or {}).values(): _check_safe_text(str(v))  # noqa: E701
    if argv is None: return  # noqa: E701
    if not argv or not str(argv[0]).strip(): raise ValueError("bucket_a_blocked: empty program")  # noqa: E701
    prog = str(argv[0])
    if any(c in prog for c in (" ", "\t", "\n", "\r", "\x00")): raise ValueError(f"bucket_a_blocked: whitespace/control in program {prog!r}")  # noqa: E701
    base = _norm(prog.strip()).rsplit("/", 1)[-1]
    if base in _FORBIDDEN_LAUNCHERS: raise ValueError(f"bucket_a_blocked: forbidden shell launcher {prog!r}")  # noqa: E701
    _check_safe_text(prog)
    args = [str(a) for a in argv[1:]]
    for a in args:
        _check_safe_text(a)
        if a == "--no-verify": raise ValueError("bucket_a_blocked: --no-verify is forbidden")  # noqa: E701
    stem = base[:-4] if base.endswith(".exe") else base
    if stem == "rm" and any(a == "--recursive" or _short_has(a, "r") or _short_has(a, "R") for a in args) and any(a == "--force" or _short_has(a, "f") for a in args): raise ValueError("bucket_a_blocked: destructive rm -rf is forbidden")  # noqa: E701
    if stem in {"rmdir", "rd"} and any(a.lower() == "/s" for a in args): raise ValueError("bucket_a_blocked: destructive rmdir /s is forbidden")  # noqa: E701
    if stem == "del" and any(a.lower() == "/f" for a in args) and any(a.lower() == "/s" for a in args): raise ValueError("bucket_a_blocked: destructive del /f /s is forbidden")  # noqa: E701
    if stem in {"remove-item", "ri"} and any(a.lower() == "-recurse" for a in args) and any(a.lower() == "-force" for a in args): raise ValueError("bucket_a_blocked: destructive Remove-Item -Recurse -Force is forbidden")  # noqa: E701
    if stem == "git":
        i, sub, sub_idx = 0, "", 0
        while i < len(args):
            if args[i] in {"-C", "-c", "--git-dir", "--work-tree"}: i += 2; continue  # noqa: E701,E702
            if not args[i].startswith("-"): sub, sub_idx = args[i].lower(), i; break  # noqa: E701,E702
            i += 1
        rest = args[sub_idx + 1 :]
        if sub == "commit" and any(a == "-n" or _short_has(a, "n") for a in rest): raise ValueError("bucket_a_blocked: git commit -n (--no-verify) is forbidden")  # noqa: E701
        if sub == "push" and any(a in {"--force", "-f", "--force-with-lease", "--force-if-includes"} or a.startswith("--force-with-lease=") or _short_has(a, "f") or a.startswith("+") for a in rest): raise ValueError("bucket_a_blocked: git force-push is forbidden")  # noqa: E701
def _coerce_one(name: str, ptype: str, raw: Any, allowed: Sequence[str]) -> Any:
    t = ptype.strip().lower()
    if t in {"str", "string"}:
        val: Any = str(raw)
        if "\x00" in val: raise ValueError(f"param '{name}' contains embedded NUL byte")  # noqa: E701
    elif t in {"int", "i64", "integer"}:
        if isinstance(raw, bool) or not str(raw).strip(): raise ValueError(f"param '{name}' expected int, got {raw!r}")  # noqa: E701
        val = int(str(raw).strip(), 10)
    elif t in {"float", "f64", "number"}:
        if isinstance(raw, bool) or not str(raw).strip(): raise ValueError(f"param '{name}' expected finite float, got {raw!r}")  # noqa: E701
        f = float(str(raw).strip())
        if not math.isfinite(f): raise ValueError(f"param '{name}' expected finite float, got {raw!r}")  # noqa: E701
        val = f
    elif t in {"bool", "boolean"}:
        low = str(raw).strip().lower()
        if isinstance(raw, bool): val = raw  # noqa: E701
        elif low in {"true", "1", "yes"}: val = True  # noqa: E701
        elif low in {"false", "0", "no"}: val = False  # noqa: E701
        else: raise ValueError(f"param '{name}' expected bool, got {raw!r}")  # noqa: E701
    elif t in {"json", "json_object", "object"}:
        s = json.dumps(raw) if isinstance(raw, (dict, list)) else str(raw).strip()
        if not s: raise ValueError(f"param '{name}' expected json, got empty")  # noqa: E701
        val = json.dumps(json.loads(s), separators=(",", ":"))
    elif t in {"path", "filepath", "file_path"}:
        val = str(raw).strip(); _check_path(val)  # noqa: E702
    elif t in {"list", "array"}:
        items = list(raw) if isinstance(raw, (list, tuple)) else (json.loads(str(raw).strip()) if str(raw).strip().startswith("[") else [x.strip() for x in str(raw).split(",") if x.strip()])
        if not isinstance(items, list): raise ValueError(f"param '{name}' expected list")  # noqa: E701
        val = json.dumps([str(x) for x in items], separators=(",", ":"))
    else: raise ValueError(f"param '{name}' unsupported type '{ptype}'")  # noqa: E701
    if allowed and str(raw) not in allowed and str(val) not in allowed: raise ValueError(f"param '{name}' value {raw!r} not in allowed_values")  # noqa: E701
    return val
def coerce_typed_inputs(raw_inputs: Mapping[str, Any] | None, input_schema: Sequence[Mapping[str, Any]] | None) -> dict[str, Any]:
    """Schema-aware typed input coercion with fail-closed validation."""
    raw = dict(raw_inputs or {})
    if not input_schema: return raw  # noqa: E701
    by_name = {str(p["name"]): p for p in input_schema}
    for k in raw:
        if k not in by_name: raise ValueError(f"unknown parameter '{k}'")  # noqa: E701
    out: dict[str, Any] = {}
    for name, spec in by_name.items():
        ptype, allowed = str(spec.get("param_type", spec.get("type", "str"))), [str(x) for x in (spec.get("allowed_values") or [])]
        if name in raw: out[name] = _coerce_one(name, ptype, raw[name], allowed)  # noqa: E701
        elif spec.get("default") is not None: out[name] = _coerce_one(name, ptype, spec["default"], allowed)  # noqa: E701
        elif spec.get("required", False): raise ValueError(f"missing required parameter '{name}'")  # noqa: E701
    return out
def _resolve_native_bin(native_bin: str | Path | None = None, *, hooks: bool = False) -> Path | None:
    if native_bin is not None: return Path(native_bin) if Path(native_bin).is_file() else None  # noqa: E701
    repo = Path(__file__).resolve().parents[2]
    groups: list[tuple[str, str, Path]] = ([("FRACTALPUS_HOOKS_BIN", "fractalpus-hooks", repo / "fractalpus-native/hooks/target/release")] if hooks else []) + [("FRACTALPUS_NATIVE_BIN", "fractalpus-native", repo / "fractalpus-native/target/release")]
    for env_key, stem, rel_dir in groups:
        ev, names = os.environ.get(env_key, "").strip(), (f"{stem}.exe", stem)
        if ev and Path(ev).is_file(): return Path(ev)  # noqa: E701
        cands = [base / nm for base in (rel_dir, Path(sys.prefix) / "Scripts", Path(sys.prefix) / "bin") for nm in names]
        if (hit := next((p for p in cands if p.is_file()), None)) is not None: return hit  # noqa: E701
        if (w := shutil.which(stem)) and Path(w).is_file(): return Path(w)  # noqa: E701
        if stem == "fractalpus-native":
            found = resolve_native_smartscripts_binary()
            bp = found.get("binary_path") if isinstance(found, Mapping) else found
            if bp and Path(bp).is_file(): return Path(bp)  # noqa: E701
        if (hit := next((Path.home() / ".local/bin" / nm for nm in names if (Path.home() / ".local/bin" / nm).is_file()), None)) is not None: return hit  # noqa: E701
    return None
def _has_inj(s: str) -> str | None: return next((tok for tok in ("||", "|", "&&", ">>", ">", ";", "$(", "`", "\n", "\r") if tok in s), None)  # noqa: E701,E704
def _py_do_route(payload: Mapping[str, Any]) -> dict[str, Any]:
    t0 = time.perf_counter_ns()
    cmd, tool = str(payload.get("command") or payload.get("cmd") or ""), str(payload.get("tool") or payload.get("tool_name") or "")
    av = payload.get("args")
    args_s = av if isinstance(av, str) else (" ".join(str(x) for x in av) if isinstance(av, list) else str(av.get("CommandLine") or av.get("command") or av.get("cmd") or "") if isinstance(av, Mapping) else "")
    eff = f"{cmd} {args_s}".strip() if (cmd and args_s) else (args_s.strip() if args_s and tool != "read_file" else (cmd or tool).strip())
    if not cmd and args_s and tool == "read_file":
        pat = _has_inj(args_s)
        allow_fast, lcode, lreason = (False, "SHELL_INJECTION", f"shell chaining or injection token rejected in args: {pat}") if pat else (True, "OK", "")
    elif not eff: allow_fast, lcode, lreason = False, "EMPTY_COMMAND", "missing command or tool for leaf classification"  # noqa: E701
    elif (pat := _has_inj(eff)): allow_fast, lcode, lreason = False, "SHELL_INJECTION", f"shell chaining or injection token rejected: {pat}"  # noqa: E701
    else:
        toks = eff.split(); t0_lo, t1_lo = toks[0].lower(), (toks[1].lower() if len(toks) > 1 else "")  # noqa: E702
        bad = next((("DESTRUCTIVE_POWERSHELL", f"destructive PowerShell cmdlet rejected: {t}") for t in toks if t.lower() in _DESTR_PS), None) or next((("MUTATING_FLAG", f"mutating flag rejected: {t}") for t in toks if t.lower() in {"--fix", "--update", "-i", "--in-place", "-f", "--force"} or t.lower().startswith(("--fix=", "--update=", "--in-place=", "--force="))), None)
        if bad: allow_fast, lcode, lreason = False, bad[0], bad[1]  # noqa: E701
        elif t0_lo == "git" and t1_lo in _MUT_GIT: allow_fast, lcode, lreason = False, "MUTATING_GIT", f"mutating git subcommand rejected: git {t1_lo}"  # noqa: E701
        elif (t0_lo == "read_file" and len(toks) == 1) or (t0_lo == "git" and t1_lo in {"status", "diff", "log"}) or t0_lo in {"pytest", "get-process"} or (t0_lo == "blood" and t1_lo == "check"): allow_fast, lcode, lreason = True, "OK", ""  # noqa: E701
        else: allow_fast, lcode, lreason = False, "NOT_ALLOWLISTED", "operation is not in read-only diagnostic leaf allowlist"  # noqa: E701
    verb = str(payload.get("verb_id") or payload.get("verb") or "").strip()
    if verb:
        rs = payload.get("stack") if "stack" in payload else payload.get("do_stack", os.environ.get("FRACTALPUS_DO_STACK", ""))
        frames = [str(x).strip().replace(",", ":") for x in (rs if isinstance(rs, list) else str(rs).split(";" if ";" in str(rs) else ",")) if str(x).strip()]
        sha, ad = str(payload.get("sha256") or "").strip(), str(payload.get("args_digest") or "").strip()
        nf = (f"{verb}@{sha}:{ad}" if sha and "@" not in verb else f"{verb}:{ad}").replace(",", ":")
        if nf in frames: s_ok, s_code, depth, nxt = False, "DO_CYCLE_DETECTED", len(frames), ",".join(frames)  # noqa: E701
        elif len(frames) >= 4: s_ok, s_code, depth, nxt = False, "DO_DEPTH_EXCEEDED", len(frames), ",".join(frames)  # noqa: E701
        else: s_ok, s_code, depth, nxt = True, "OK", len(frames) + 1, ",".join([*frames, nf])  # noqa: E701
    else: s_ok, s_code, depth, nxt = True, "SKIPPED", 0, ""  # noqa: E701
    scan_txt = str(payload.get("payload") or payload.get("text") or payload.get("content") or payload.get("command") or payload.get("cmd") or "")
    lo, viol, promo = scan_txt.lower(), [], False
    for p in _SECRET_PREF:
        if p in scan_txt and not (p == "sk-" and any(x in scan_txt for x in ("sk-proj-", "sk-or-v1-", "sk-ant-"))): viol.append(f"secret_prefix:{p}")  # noqa: E701
    if "-----BEGIN " in scan_txt and "PRIVATE KEY-----" in scan_txt: viol.append("secret_pem_private_key")  # noqa: E701
    if any(len(tok) >= 16 and not any(ph in tok.lower() for ph in _PH_TOKS) for tok in (s.split()[0] for s in lo.split("bearer ")[1:] if s.split())): viol.append("secret_bearer_token")  # noqa: E701
    viol += [f"keystore_path:{k}" for k in (".env", "id_rsa", ".pem", ".key") if k in lo] + [f"host_path:{h}" for h in _HOST_PATS if h in lo]
    for sig in _INJECT_SIGS:
        if sig in lo: promo = True; viol.append(f"injection_sig:{sig}")  # noqa: E701,E702
    a_ok, a_code = (True, "OK") if not viol else (False, "SECURITY_PROMOTION_DENIED" if promo else "AIRLOCK_VIOLATION")
    route, code, reason = ("deny", a_code, ",".join(viol)) if not a_ok else (("deny", s_code, s_code) if not s_ok else (("deny", lcode, lreason) if lcode == "SHELL_INJECTION" else (("fast_leaf", "OK", "") if allow_fast else ("full_do", lcode, lreason))))
    dt = max(0, time.perf_counter_ns() - t0)
    return {"ok": route != "deny", "route": route, "allow_fast_path": allow_fast, "allowed": route != "deny", "code": code, "reason": reason, "airlock_allowed": a_ok, "airlock_code": a_code, "violations": viol, "stack_allowed": s_ok, "stack_code": s_code, "depth": depth, "next_stack": nxt, "kernel_ns": dt, "kernel_us": dt // 1000, "engine": "python_fallback", "fallback_used": True, "fallback_reason": None}
def _py_merkle_fresh(payload: Mapping[str, Any]) -> dict[str, Any]:
    t0, files = time.perf_counter_ns(), payload.get("files")
    specs = [(str(x["path"]).strip(), str(x.get("sha256") or "").strip().lower()) for x in files if isinstance(x, Mapping) and str(x.get("path") or "").strip()] if isinstance(files, list) else ([(str(k).strip(), str(v or "").strip().lower()) for k, v in files.items() if str(k).strip()] if isinstance(files, Mapping) else [])
    stale, missing, leaves = [], [], []
    for raw_p, exp in specs:
        norm_p = raw_p.replace("\\", "/")
        try:
            actual = hashlib.sha256(Path(raw_p).read_bytes()).hexdigest()
        except OSError:
            missing.append(norm_p); continue  # noqa: E702
        if exp and actual != exp: stale.append(norm_p)  # noqa: E701
        leaves.append((norm_p, actual))
    lvl = [hashlib.sha256(f"{p}:{s}".encode()).hexdigest() for p, s in sorted(leaves, key=lambda x: x[0])] if leaves else [hashlib.sha256(b"").hexdigest()]
    while len(lvl) > 1: lvl = [hashlib.sha256(f"{lvl[i]}:{lvl[i + 1] if i + 1 < len(lvl) else lvl[i]}".encode()).hexdigest() for i in range(0, len(lvl), 2)]  # noqa: E701
    exp_root = str(payload.get("expected_merkle_root") or "").strip().lower()
    fresh, dt = (not missing and not stale and (not exp_root or exp_root == lvl[0])), max(0, time.perf_counter_ns() - t0)
    return {"ok": True, "fresh": fresh, "verdict": "fresh" if fresh else "stale", "code": "OK" if fresh else "CONTEXT_STALE", "stale_paths": sorted(stale), "missing_paths": sorted(missing), "computed_merkle_root": lvl[0], "kernel_ns": dt, "kernel_us": dt // 1000, "engine": "python_fallback", "fallback_used": True, "fallback_reason": None}
def _call_hooks_s0(verb: str, payload: Mapping[str, Any], req_keys: tuple[str, str], py_fn: Callable[[Mapping[str, Any]], dict[str, Any]], native_bin: str | Path | None, timeout_s: float) -> dict[str, Any]:
    bp = _resolve_native_bin(native_bin, hooks=True)
    if bp is None: return {**py_fn(payload), "fallback_used": True, "fallback_reason": "native_binary_unavailable"}  # noqa: E701
    try:
        proc = subprocess.run([str(bp), verb], input=json.dumps(dict(payload)), capture_output=True, text=True, shell=False, timeout=timeout_s, **windows_silent_subprocess_kwargs())
        out = proc.stdout.strip().splitlines()
        if proc.returncode == 2 or (proc.returncode != 0 and "unknown" in (proc.stderr + proc.stdout).lower()): return {**py_fn(payload), "fallback_used": True, "fallback_reason": "subcommand_unsupported"}  # noqa: E701
        data = json.loads(out[-1]) if out else None
        if isinstance(data, dict) and all(k in data for k in req_keys): return {**data, "fallback_used": False, "fallback_reason": None}  # noqa: E701
        return {**py_fn(payload), "fallback_used": True, "fallback_reason": "invalid_native_json"}
    except Exception as exc: return {**py_fn(payload), "fallback_used": True, "fallback_reason": f"native_invocation_error:{type(exc).__name__}"}  # noqa: E701
def route_do_s0(payload: Mapping[str, Any], *, native_bin: str | Path | None = None, timeout_s: float = 5.0) -> dict[str, Any]: return _call_hooks_s0("do-route", payload, ("route", "engine"), _py_do_route, native_bin, timeout_s)  # noqa: E701,E704
def check_merkle_fresh_s0(payload: Mapping[str, Any], *, native_bin: str | Path | None = None, timeout_s: float = 5.0) -> dict[str, Any]: return _call_hooks_s0("merkle-fresh", payload, ("fresh", "computed_merkle_root"), _py_merkle_fresh, native_bin, timeout_s)  # noqa: E701,E704
@dataclass(frozen=True)
class PortalStepReceipt:
    ok: bool; exit_code: int; engine: str; stdout: str = ""; stderr: str = ""; error: str | None = None  # noqa: E702
    bucket_a_blocked: bool = False; fallback_used: bool = False; fallback_reason: str | None = None  # noqa: E702
    coerced_inputs: dict[str, Any] = field(default_factory=dict)
    def to_dict(self) -> dict[str, Any]: return asdict(self)  # noqa: E701
@dataclass(frozen=True)
class ParityReceipt:
    native: PortalStepReceipt; python: PortalStepReceipt; differential_match: bool  # noqa: E702
    def to_dict(self) -> dict[str, Any]: return {"native": self.native.to_dict(), "python": self.python.to_dict(), "differential_match": self.differential_match}  # noqa: E701
def _extract_step(step_spec: Any) -> tuple[list[str], Sequence[Mapping[str, Any]] | None, Callable[..., Any] | None, str | None]:
    d = dict(getattr(step_spec, "spec", None) or getattr(step_spec, "params", None) or {}) if hasattr(step_spec, "kind") and (hasattr(step_spec, "spec") or hasattr(step_spec, "params")) else dict(step_spec)
    if hasattr(step_spec, "kind") and getattr(step_spec, "kind") != "det": raise ValueError(f"unsupported DagNode kind {getattr(step_spec, 'kind')!r} for S0 portal")  # noqa: E701
    p = dict(d.get("params") or d.get("spec") or {})
    raw_argv = d.get("argv") or d.get("command_argv") or d.get("command") or p.get("argv") or p.get("command_argv") or p.get("command") or []
    return (list(raw_argv) if isinstance(raw_argv, (list, tuple)) else []), d.get("input_schema") or p.get("input_schema"), d.get("callable") or p.get("callable"), d.get("path") or p.get("path")
def _run_native(bin_path: Path, argv: list[str], coerced: dict[str, Any], schema: Sequence[Mapping[str, Any]] | None, dry_run: bool, timeout_s: float) -> PortalStepReceipt:
    manifest = {"skill_id": "wn6-02-portal-step", "workflow_name": "Portal S0 Step", "enabled": True, "input_schema": list(schema or []), "steps": [{"step_index": 0, "action": argv[0], "step_kind": "native_command", "command_argv": argv}]}
    with tempfile.NamedTemporaryFile("w", suffix=".json", encoding="utf-8", delete=False) as tf:
        json.dump(manifest, tf); mpath = Path(tf.name)  # noqa: E702
    try:
        cmd = [str(bin_path), "smartscripts", "run", "--manifest", str(mpath)] + [x for k, v in coerced.items() for x in ("--input", f"{k}={v}")] + (["--dry-run"] if dry_run else [])
        proc = subprocess.run(cmd, capture_output=True, text=True, shell=False, timeout=timeout_s, **windows_silent_subprocess_kwargs())
        payload = json.loads(proc.stdout.strip().splitlines()[-1]) if proc.stdout.strip() else {}
        return PortalStepReceipt(ok=bool(payload.get("ok", proc.returncode == 0)), exit_code=int(payload.get("exit_code", proc.returncode)), engine="native", stdout=str(payload.get("stdout", proc.stdout)), stderr=str(payload.get("stderr", proc.stderr)), error=payload.get("error"), coerced_inputs=dict(coerced))
    finally: mpath.unlink(missing_ok=True)  # noqa: E701
def _run_python(argv: list[str], coerced: dict[str, Any], fn: Callable[..., Any] | None, dry_run: bool, timeout_s: float, fallback_used: bool, fallback_reason: str | None) -> PortalStepReceipt:
    if dry_run: return PortalStepReceipt(ok=True, exit_code=0, engine="python", coerced_inputs=dict(coerced), fallback_used=fallback_used, fallback_reason=fallback_reason)  # noqa: E701
    if fn is not None: return PortalStepReceipt(ok=True, exit_code=0, engine="python", stdout=str(fn(coerced)), coerced_inputs=dict(coerced), fallback_used=fallback_used, fallback_reason=fallback_reason)  # noqa: E701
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
    if verify_parity: return verify_differential_parity(step_spec, inputs, input_schema=input_schema, native_bin=native_bin, dry_run=dry_run, timeout_s=timeout_s)  # noqa: E701
    argv, spec_schema, fn, path = _extract_step(step_spec)
    schema = input_schema if input_schema is not None else spec_schema
    try:
        coerced = coerce_typed_inputs(inputs, schema); check_bucket_a_step(argv=argv if argv else None, path=path, inputs=coerced)  # noqa: E702
    except ValueError as exc:
        msg = str(exc); return PortalStepReceipt(ok=False, exit_code=2, engine="guard", error=msg, bucket_a_blocked=msg.startswith("bucket_a_blocked:"))  # noqa: E702
    if prefer_native and argv and fn is None:
        resolved = _resolve_native_bin(native_bin)
        if resolved is None: return _run_python(argv, coerced, fn, dry_run, timeout_s, True, "native_binary_unavailable")  # noqa: E701
        try: return _run_native(resolved, argv, coerced, schema, dry_run, timeout_s)  # noqa: E701
        except Exception as exc: return _run_python(argv, coerced, fn, dry_run, timeout_s, True, f"native_invocation_error:{type(exc).__name__}")  # noqa: E701
    return _run_python(argv, coerced, fn, dry_run, timeout_s, False, None)
def execute_v2_s0_node(node: Any, inputs: Mapping[str, Any] | None = None, **kwargs: Any) -> PortalStepReceipt | ParityReceipt: return execute_s0_step(node, inputs, **kwargs)  # noqa: E701,E704
