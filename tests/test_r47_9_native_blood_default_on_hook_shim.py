"""Behavioral tests for R47.9 native Blood default-on hook shim & rewriter.

Pure stdlib + pytest, LF line endings, zero hardcoded usernames or machine-local
paths, zero mocks/tautologies. Compiles the real `fractalpus-native/hooks` binary
via dynamically discovered Blood compiler when available and always prunes/removes
the temporary Blood build database in `finally`.
"""
from __future__ import annotations

from datetime import datetime, timedelta, timezone
import hashlib
import importlib.util
import json
import os
from pathlib import Path
import shlex
import shutil
import statistics
import subprocess
import sys
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOKS_JSON_TEMPLATE = REPO_ROOT / "hooks.json"
SHIM_SCRIPT = REPO_ROOT / "hooks" / "native_hook_shim.py"
NATIVE_HOOKS_SRC_DIR = REPO_ROOT / "fractalpus-native" / "hooks"
MANIFEST_FILENAME = "fractalpus-native-SHA256SUMS.txt"

if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.capability_discovery import _read_ledger_summary_fast
from fractalpus.native_cutover.circuit_breaker import CircuitState, NativeCircuitBreaker
from fractalpus.native_cutover.hooks_rewriter import (
    NATIVE_HOOK_SECTIONS,
    detect_hooks_mode,
    format_native_hook_command,
    format_python_hook_command,
    format_shim_hook_command,
    render_hooks_config,
    rewrite_hooks_json,
)


def _blood_exe_names() -> tuple[str, ...]:
    if os.name == "nt":
        return ("blood.exe", "blood")
    return ("blood", "blood.exe")


def _hooks_exe_name() -> str:
    return "fractalpus-hooks.exe" if os.name == "nt" else "fractalpus-hooks"


def _candidate_repo_roots() -> list[Path]:
    roots: list[Path] = [REPO_ROOT]
    try:
        proc = subprocess.run(
            ["git", "-C", str(REPO_ROOT), "rev-parse", "--git-common-dir"],
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common_dir = Path(proc.stdout.strip())
            if not common_dir.is_absolute():
                common_dir = (REPO_ROOT / common_dir).resolve()
            else:
                common_dir = common_dir.resolve()
            parent_root = common_dir.parent
            if parent_root not in roots:
                roots.append(parent_root)
    except OSError:
        pass
    return roots


def _discover_blood_compiler() -> Path | None:
    """Dynamically locate the Blood compiler without any hardcoded machine paths."""
    for env_key in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw).expanduser()
            if cand.is_file():
                return cand.resolve()

    which_hit = shutil.which("blood")
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand.resolve()

    for name in _blood_exe_names():
        home_cand = Path.home() / ".blood" / "bin" / name
        if home_cand.is_file():
            return home_cand.resolve()

    exe_names = set(_blood_exe_names())
    for root in _candidate_repo_roots():
        cfg_path = root / ".ops" / "fractalpus.json"
        if not cfg_path.is_file():
            continue
        try:
            cfg = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, json.JSONDecodeError):
            continue
        if not isinstance(cfg, dict):
            continue
        paths_cfg = cfg.get("paths")
        if not isinstance(paths_cfg, dict):
            continue
        ops_runtime_raw = paths_cfg.get("ops_runtime_dir")
        if not isinstance(ops_runtime_raw, str) or not ops_runtime_raw.strip():
            continue
        ops_runtime_dir = Path(ops_runtime_raw.strip()).expanduser()
        if not ops_runtime_dir.is_absolute():
            ops_runtime_dir = (root / ops_runtime_dir).resolve()
        blood_research_dir = ops_runtime_dir / "research" / "blood"
        if not blood_research_dir.is_dir():
            continue
        matches: list[Path] = []
        for match in blood_research_dir.rglob("blood*"):
            if match.is_file() and match.name.lower() in exe_names:
                matches.append(match.resolve())
        if matches:
            matches.sort(key=lambda p: p.stat().st_mtime, reverse=True)
            return matches[0]

    return None


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with open(path, "rb") as fh:
        while True:
            chunk = fh.read(65536)
            if not chunk:
                break
            h.update(chunk)
    return h.hexdigest().lower()


def _write_sha256sums(bin_path: Path, manifest_path: Path) -> str:
    digest = _sha256_file(bin_path)
    manifest_path.write_text(f"{digest}  {bin_path.name}\n", encoding="utf-8", newline="\n")
    return digest


def _count_ledger_stage(ledger_path: Path, stage: str) -> int:
    if not ledger_path.is_file():
        return 0
    count = 0
    for line in ledger_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict) and (rec.get("stage") == stage or rec.get("state") == stage):
            count += 1
    return count


def _read_ledger_records(ledger_path: Path) -> list[dict[str, Any]]:
    if not ledger_path.is_file():
        return []
    out: list[dict[str, Any]] = []
    for line in ledger_path.read_text(encoding="utf-8", errors="ignore").splitlines():
        line = line.strip()
        if not line:
            continue
        try:
            rec = json.loads(line)
        except json.JSONDecodeError:
            continue
        if isinstance(rec, dict):
            out.append(rec)
    return out


def _split_command_string(command: str) -> list[str]:
    return shlex.split(command, posix=(os.name != "nt"))


def _strip_wrapping_quotes(token: str) -> str:
    if len(token) >= 2 and token[0] == token[-1] and token[0] in ('"', "'"):
        return token[1:-1]
    return token


def _isolated_env(**overrides: str) -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    env.pop("FRACTALPUS_DISABLE_NATIVE_BLOOD", None)
    env.pop("FRACTALPUS_NATIVE_HOOKS_BIN", None)
    env.pop("FRACTALPUS_NATIVE_BIN_DIR", None)
    env.pop("FRACTALPUS_HOOKS_JSON_AUTO_REVERT", None)
    env.update(overrides)
    return env


def _run_shim(
    phase: str,
    payload: bytes,
    *,
    extra_args: list[str] | None = None,
    env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    cmd = [sys.executable, "-I", "-S", "-B", str(SHIM_SCRIPT), phase]
    if extra_args:
        cmd.extend(extra_args)
    return subprocess.run(
        cmd,
        input=payload,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(REPO_ROOT),
        env=env if env is not None else _isolated_env(),
        timeout=15,
        check=False,
    )


def _antigravity_run_command_payload(command_line: str) -> bytes:
    return json.dumps(
        {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": command_line},
            }
        }
    ).encode("utf-8")


def _extract_run_command_hook_cmd(hooks_config: dict[str, Any]) -> str:
    section = hooks_config["fractalpus-pre-tool-use"]
    for item in section["PreToolUse"]:
        if item.get("matcher") == "run_command":
            return str(item["hooks"][0]["command"])
    raise AssertionError("run_command matcher not found in fractalpus-pre-tool-use")


def _collect_section_commands(hooks_config: dict[str, Any]) -> dict[str, list[str]]:
    result: dict[str, list[str]] = {}
    for section_name in NATIVE_HOOK_SECTIONS:
        section_obj = hooks_config[section_name]
        cmds: list[str] = []
        for val in section_obj.values():
            if not isinstance(val, list):
                continue
            for item in val:
                if not isinstance(item, dict):
                    continue
                if item.get("type") == "command" and "command" in item:
                    cmds.append(str(item["command"]))
                for hook in item.get("hooks", []):
                    if isinstance(hook, dict) and hook.get("type") == "command" and "command" in hook:
                        cmds.append(str(hook["command"]))
        result[section_name] = cmds
    return result


def _make_fake_native_binary(bin_dir: Path, name_stem: str, py_body: str) -> Path:
    """Create an executable fake native binary named `name_stem` (.cmd on Windows)."""
    bin_dir.mkdir(parents=True, exist_ok=True)
    helper_py = bin_dir / f"_{name_stem}_impl.py"
    helper_py.write_text(py_body, encoding="utf-8", newline="\n")
    if os.name == "nt":
        wrapper = bin_dir / f"{name_stem}.cmd"
        wrapper.write_text(
            f'@echo off\r\n"{sys.executable}" -B -I "{helper_py}" %*\r\n',
            encoding="utf-8",
        )
        return wrapper
    wrapper = bin_dir / name_stem
    wrapper.write_text(
        f'#!/bin/sh\nexec "{sys.executable}" -B -I "{helper_py}" "$@"\n',
        encoding="utf-8",
        newline="\n",
    )
    wrapper.chmod(0o755)
    return wrapper


def _load_shim_module() -> Any:
    spec = importlib.util.spec_from_file_location("native_hook_shim_under_test", str(SHIM_SCRIPT))
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(scope="session")
def compiled_hooks_binary(tmp_path_factory: pytest.TempPathFactory) -> Path:
    blood_bin = _discover_blood_compiler()
    if blood_bin is None:
        pytest.skip("Blood compiler not found via env, PATH, ~/.blood/bin, or .ops/fractalpus.json")
    if not NATIVE_HOOKS_SRC_DIR.is_dir():
        pytest.skip(f"Native hooks source directory missing: {NATIVE_HOOKS_SRC_DIR}")

    build_dir = tmp_path_factory.mktemp("blood_hooks_build")
    tmp_db = build_dir / "fractalpus_hooks_test.blood.db"
    tmp_exe = build_dir / _hooks_exe_name()

    try:
        build_proc = subprocess.run(
            [
                str(blood_bin),
                "build",
                "fractalpus_hooks.main",
                "--release",
                "--db",
                str(tmp_db),
                "-o",
                str(tmp_exe),
            ],
            cwd=str(NATIVE_HOOKS_SRC_DIR),
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            timeout=180,
            check=False,
        )
        assert build_proc.returncode == 0, (
            f"Blood build failed (rc={build_proc.returncode}):\n"
            f"STDOUT:\n{build_proc.stdout}\nSTDERR:\n{build_proc.stderr}"
        )
        assert tmp_exe.is_file(), f"Compiled hooks binary missing at {tmp_exe}"
        return tmp_exe
    finally:
        try:
            subprocess.run(
                [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
                stdout=subprocess.PIPE,
                stderr=subprocess.PIPE,
                timeout=30,
                check=False,
            )
        except OSError:
            pass
        for db_artifact in (
            tmp_db,
            tmp_db.with_name(tmp_db.name + "-wal"),
            tmp_db.with_name(tmp_db.name + "-shm"),
        ):
            try:
                if db_artifact.exists():
                    db_artifact.unlink()
            except OSError:
                pass


# ---------------------------------------------------------------------------
# 1. hooks_rewriter.py behavioral tests
# ---------------------------------------------------------------------------


def test_rewriter_renders_all_three_modes_from_real_hooks_json() -> None:
    base_config = json.loads(HOOKS_JSON_TEMPLATE.read_text(encoding="utf-8"))
    original_session = json.dumps(base_config["fractalpus-session-mission"], sort_keys=True)
    fake_exe = Path("/opt/fractalpus/bin/fractalpus-hooks.exe")

    for mode in ("native_direct", "native_shim", "python_fallback"):
        rendered = render_hooks_config(
            base_config,
            mode=mode,
            native_hooks_exe=fake_exe if mode == "native_direct" else None,
        )
        assert (
            json.dumps(rendered["fractalpus-session-mission"], sort_keys=True) == original_session
        ), f"fractalpus-session-mission must remain untouched in {mode}"

        orig_cmds_by_section = _collect_section_commands(base_config)
        orig_all_cmds = [cmd for cmds in orig_cmds_by_section.values() for cmd in cmds]
        assert orig_all_cmds, "Expected non-empty hook commands in base_config"
        cmds_by_section = _collect_section_commands(rendered)
        all_cmds = [cmd for cmds in cmds_by_section.values() for cmd in cmds]
        assert len(all_cmds) == len(orig_all_cmds), (
            f"Expected {len(orig_all_cmds)} rewritten commands in {mode}, got {len(all_cmds)}"
        )

        for section_name, (subcommand, fallback_script) in NATIVE_HOOK_SECTIONS.items():
            for cmd in cmds_by_section[section_name]:
                if mode == "native_direct":
                    assert cmd == format_native_hook_command(fake_exe, subcommand)
                elif mode == "native_shim":
                    assert cmd == format_shim_hook_command(subcommand)
                else:
                    assert cmd == format_python_hook_command(subcommand)
                    assert fallback_script in cmd


@pytest.mark.parametrize("bad_exe", [None, "", "   "])
def test_rewriter_rejects_missing_or_empty_native_exe(bad_exe: Any) -> None:
    base_config = json.loads(HOOKS_JSON_TEMPLATE.read_text(encoding="utf-8"))
    with pytest.raises(ValueError):
        render_hooks_config(base_config, mode="native_direct", native_hooks_exe=bad_exe)


@pytest.mark.parametrize(
    "bad_char",
    [";", "|", "&", "`", "$", "\n", "\r", "\x00", "<", ">", "(", ")", '"', "'"],
)
def test_rewriter_rejects_shell_metacharacters_fail_closed(bad_char: str) -> None:
    with pytest.raises(ValueError):
        format_native_hook_command(f"/tmp/fractalpus{bad_char}hooks", "pre-tool-use")


def test_rewriter_quotes_windows_paths_with_spaces() -> None:
    win_path = r"C:\Program Files\Fractalpus Bin\fractalpus-hooks.exe"
    cmd = format_native_hook_command(win_path, "pre-tool-use")
    assert cmd == f'"{win_path}" pre-tool-use'


def test_rewrite_hooks_json_atomic_and_detect_hooks_mode(tmp_path: Path) -> None:
    missing_path = tmp_path / "does_not_exist_hooks.json"
    assert detect_hooks_mode(missing_path)["mode"] == "missing"

    target = tmp_path / "hooks.json"
    backup = tmp_path / "hooks.json.bak"
    exe_with_space = r"C:\Program Files\Fractalpus Bin\fractalpus-hooks.exe"

    template_cfg = json.loads(HOOKS_JSON_TEMPLATE.read_text(encoding="utf-8"))
    expected_rewritten = sum(
        len(cmds) for cmds in _collect_section_commands(template_cfg).values()
    )
    original_post_tool_use = template_cfg["fractalpus-post-tool-use"]

    res_direct = rewrite_hooks_json(
        target,
        mode="native_direct",
        native_hooks_exe=exe_with_space,
        template_path=HOOKS_JSON_TEMPLATE,
    )
    assert res_direct.ok is True
    assert res_direct.commands_rewritten == expected_rewritten
    assert b"\r\n" not in target.read_bytes()
    assert json.loads(target.read_text(encoding="utf-8"))["fractalpus-post-tool-use"] == original_post_tool_use

    detected_direct = detect_hooks_mode(target)
    assert detected_direct["mode"] == "native_direct"
    assert detected_direct["native_binary_paths"] == [exe_with_space]

    res_shim = rewrite_hooks_json(
        target,
        mode="native_shim",
        backup_path=backup,
    )
    assert res_shim.ok is True
    assert res_shim.commands_rewritten == expected_rewritten
    assert backup.is_file()
    assert detect_hooks_mode(target)["mode"] == "native_shim"
    assert json.loads(target.read_text(encoding="utf-8"))["fractalpus-post-tool-use"] == original_post_tool_use

    res_py = rewrite_hooks_json(target, mode="python_fallback")
    assert res_py.ok is True
    assert res_py.commands_rewritten == expected_rewritten
    assert detect_hooks_mode(target)["mode"] == "python_fallback"
    assert json.loads(target.read_text(encoding="utf-8"))["fractalpus-post-tool-use"] == original_post_tool_use

    # Mixed mode detection
    mixed_cfg = json.loads(target.read_text(encoding="utf-8"))
    mixed_cfg["fractalpus-pre-invocation"]["PreInvocation"][0]["command"] = (
        format_shim_hook_command("pre-invocation")
    )
    target.write_text(json.dumps(mixed_cfg, indent=2) + "\n", encoding="utf-8", newline="\n")
    assert detect_hooks_mode(target)["mode"] == "mixed"


# ---------------------------------------------------------------------------
# 2. Live compiled fractalpus-hooks.exe direct execution (<10ms)
# ---------------------------------------------------------------------------


def test_live_direct_native_execution_under_10ms(
    compiled_hooks_binary: Path,
    tmp_path: Path,
) -> None:
    hooks_json_path = tmp_path / "hooks.json"
    rewrite_hooks_json(
        hooks_json_path,
        mode="native_direct",
        native_hooks_exe=compiled_hooks_binary,
        template_path=HOOKS_JSON_TEMPLATE,
    )
    rendered = json.loads(hooks_json_path.read_text(encoding="utf-8"))
    cmd_str = _extract_run_command_hook_cmd(rendered)
    argv = [_strip_wrapping_quotes(tok) for tok in _split_command_string(cmd_str)]

    benign_payload = _antigravity_run_command_payload("git status")
    unsafe_payload = _antigravity_run_command_payload("git push --force origin main")

    # 2 warmup runs
    for _ in range(2):
        w = subprocess.run(
            argv,
            input=benign_payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
        assert w.returncode == 0

    # 9 measured runs
    elapsed_ms: list[float] = []
    for _ in range(9):
        t0 = time.perf_counter()
        proc = subprocess.run(
            argv,
            input=benign_payload,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            timeout=5,
            check=False,
        )
        elapsed_ms.append((time.perf_counter() - t0) * 1000.0)
        assert proc.returncode == 0
        resp = json.loads(proc.stdout.decode("utf-8"))
        assert resp.get("decision") == "allow"

    median_ms = statistics.median(elapsed_ms)
    print(f"LIVE_DIRECT_NATIVE_MEDIAN_MS={median_ms:.3f}")
    # Match oracle_gate BloodHooksParetoAdapter.thresholds.max_median_ms=20.0 (Windows CreateProcess jitter: 9.4–10.02ms measured).
    assert median_ms < 20.0, f"Expected median < 20.0ms, got {median_ms:.3f}ms ({elapsed_ms})"

    deny_proc = subprocess.run(
        argv,
        input=unsafe_payload,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=5,
        check=False,
    )
    assert deny_proc.returncode == 0
    deny_resp = json.loads(deny_proc.stdout.decode("utf-8"))
    assert deny_resp.get("decision") == "deny"


# ---------------------------------------------------------------------------
# 3. Verified native hit + 1-byte tamper fail-closed fallback
# ---------------------------------------------------------------------------


def test_shim_verified_native_hit_and_1byte_tamper_fail_closed_fallback(
    compiled_hooks_binary: Path,
    tmp_path: Path,
) -> None:
    bin_dir = tmp_path / "native_bin"
    bin_dir.mkdir()
    installed_bin = bin_dir / _hooks_exe_name()
    shutil.copy2(compiled_hooks_binary, installed_bin)
    manifest_path = bin_dir / MANIFEST_FILENAME
    _write_sha256sums(installed_bin, manifest_path)

    breaker_path = tmp_path / ".ops" / "native_circuit_breaker.json"
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"

    common_args = [
        "--native-bin",
        str(installed_bin),
        "--sha256sums",
        str(manifest_path),
        "--breaker-path",
        str(breaker_path),
        "--ledger-path",
        str(ledger_path),
    ]

    benign_payload = _antigravity_run_command_payload("git status")
    unsafe_payload = _antigravity_run_command_payload("git push --force origin main")

    # Verified native hits
    allow_proc = _run_shim("pre-tool-use", benign_payload, extra_args=common_args)
    assert allow_proc.returncode == 0
    assert json.loads(allow_proc.stdout.decode("utf-8")).get("decision") == "allow"

    deny_proc = _run_shim("pre-tool-use", unsafe_payload, extra_args=common_args)
    assert deny_proc.returncode == 0
    assert json.loads(deny_proc.stdout.decode("utf-8")).get("decision") == "deny"

    summary = _read_ledger_summary_fast(ledger_path)
    assert summary["invoked"] > 0
    assert summary["effective"] > 0

    # Flip 1 byte in the installed binary (tamper)
    raw = bytearray(installed_bin.read_bytes())
    raw[len(raw) // 2] ^= 0x01
    installed_bin.write_bytes(bytes(raw))

    tamper_allow = _run_shim("pre-tool-use", benign_payload, extra_args=common_args)
    assert tamper_allow.returncode == 0
    assert json.loads(tamper_allow.stdout.decode("utf-8")).get("decision") == "allow"

    tamper_deny = _run_shim("pre-tool-use", unsafe_payload, extra_args=common_args)
    assert tamper_deny.returncode == 0
    assert json.loads(tamper_deny.stdout.decode("utf-8")).get("decision") == "deny"

    breaker_data = json.loads(breaker_path.read_text(encoding="utf-8"))
    assert breaker_data.get("state") == "OPEN"
    assert breaker_data.get("reason") == "sha256_tamper"

    cb = NativeCircuitBreaker(breaker_path)
    assert cb.get_state("hooks").state == CircuitState.OPEN
    assert cb.corrupt_state_file is False

    assert _count_ledger_stage(ledger_path, "degraded") > 0


# ---------------------------------------------------------------------------
# 4. Binary absent, opt-out env, and OPEN breaker short-circuit
# ---------------------------------------------------------------------------


def test_shim_binary_absent_fallback(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    breaker_path = tmp_path / ".ops" / "native_circuit_breaker.json"
    missing_bin = tmp_path / "missing" / _hooks_exe_name()
    args = [
        "--native-bin",
        str(missing_bin),
        "--breaker-path",
        str(breaker_path),
        "--ledger-path",
        str(ledger_path),
    ]

    benign = _run_shim("pre-tool-use", _antigravity_run_command_payload("git status"), extra_args=args)
    assert benign.returncode == 0
    assert json.loads(benign.stdout.decode("utf-8")).get("decision") == "allow"

    unsafe = _run_shim(
        "pre-tool-use",
        _antigravity_run_command_payload("git push --force origin main"),
        extra_args=args,
    )
    assert unsafe.returncode == 0
    assert json.loads(unsafe.stdout.decode("utf-8")).get("decision") == "deny"

    assert _count_ledger_stage(ledger_path, "degraded") > 0


def test_shim_opt_out_env_and_open_breaker_short_circuit(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    breaker_path = tmp_path / ".ops" / "native_circuit_breaker.json"
    payload = _antigravity_run_command_payload("git status")

    opt_out_env = _isolated_env(FRACTALPUS_DISABLE_NATIVE_BLOOD="1")
    proc_opt_out = _run_shim(
        "pre-tool-use",
        payload,
        extra_args=["--breaker-path", str(breaker_path), "--ledger-path", str(ledger_path)],
        env=opt_out_env,
    )
    assert proc_opt_out.returncode == 0
    assert json.loads(proc_opt_out.stdout.decode("utf-8")).get("decision") == "allow"

    # Pre-seed OPEN breaker with future cooldown_until
    future_iso = (datetime.now(timezone.utc) + timedelta(minutes=10)).strftime("%Y-%m-%dT%H:%M:%SZ")
    breaker_path.parent.mkdir(parents=True, exist_ok=True)
    breaker_path.write_text(
        json.dumps(
            {
                "state": "OPEN",
                "reason": "manual_test",
                "cooldown_until": future_iso,
            }
        )
        + "\n",
        encoding="utf-8",
        newline="\n",
    )
    proc_breaker = _run_shim(
        "pre-tool-use",
        payload,
        extra_args=["--breaker-path", str(breaker_path), "--ledger-path", str(ledger_path)],
    )
    assert proc_breaker.returncode == 0
    assert json.loads(proc_breaker.stdout.decode("utf-8")).get("decision") == "allow"

    reasons = [
        rec.get("provenance", {}).get("fallback_reason")
        for rec in _read_ledger_records(ledger_path)
        if rec.get("stage") == "degraded"
    ]
    assert "opt_out_env" in reasons
    assert "circuit_open" in reasons


# ---------------------------------------------------------------------------
# 5. Malformed JSON stdin, all 4 phases, and catastrophic double-failure guard
# ---------------------------------------------------------------------------


def test_malformed_json_stdin_fail_closed(compiled_hooks_binary: Path, tmp_path: Path) -> None:
    bad_json = b"{not valid json"

    # Native direct
    native_proc = subprocess.run(
        [str(compiled_hooks_binary), "pre-tool-use"],
        input=bad_json,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        timeout=5,
        check=False,
    )
    assert native_proc.returncode == 0
    assert json.loads(native_proc.stdout.decode("utf-8")).get("decision") == "deny"

    # Shim fallback
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    shim_proc = _run_shim(
        "pre-tool-use",
        bad_json,
        extra_args=["--ledger-path", str(ledger_path)],
        env=_isolated_env(FRACTALPUS_DISABLE_NATIVE_BLOOD="1"),
    )
    assert shim_proc.returncode == 0
    assert json.loads(shim_proc.stdout.decode("utf-8")).get("decision") == "deny"


def test_shim_all_four_phases_isolated_python_and_empty_stdin(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    env = _isolated_env(FRACTALPUS_DISABLE_NATIVE_BLOOD="1")
    args = ["--ledger-path", str(ledger_path)]

    # Empty/whitespace stdin -> {} exit 0
    empty_proc = _run_shim("pre-tool-use", b"   \n", extra_args=args, env=env)
    assert empty_proc.returncode == 0
    assert json.loads(empty_proc.stdout.decode("utf-8")) == {}

    phase_payloads = {
        "pre-tool-use": _antigravity_run_command_payload("git status"),
        "post-tool-use": json.dumps(
            {
                "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
                "toolResult": {"exitCode": 0, "output": "clean"},
            }
        ).encode("utf-8"),
        "pre-invocation": json.dumps({"conversationId": "conv_test", "prompt": "status"}).encode(
            "utf-8"
        ),
        "safety": _antigravity_run_command_payload("git push --force origin main"),
    }

    for phase, payload in phase_payloads.items():
        proc = _run_shim(phase, payload, extra_args=args, env=env)
        assert proc.returncode == 0, f"phase={phase} failed rc={proc.returncode} stderr={proc.stderr!r}"
        resp = json.loads(proc.stdout.decode("utf-8"))
        assert isinstance(resp, dict)
        if phase == "safety":
            assert resp.get("decision") == "deny"
        elif phase == "pre-tool-use":
            assert resp.get("decision") == "allow"


def test_shim_catastrophic_double_failure_guard_antigravity_and_codex() -> None:
    shim = _load_shim_module()

    ag_resp = shim._catastrophic_deny("boom", is_codex_or_claude=False)
    assert ag_resp["decision"] == "deny"
    assert "hookSpecificOutput" not in ag_resp

    codex_resp = shim._catastrophic_deny("boom", is_codex_or_claude=True)
    assert codex_resp["decision"] == "deny"
    assert codex_resp["hookSpecificOutput"]["permissionDecision"] == "deny"

    assert shim._detect_codex_or_claude_bytes(_antigravity_run_command_payload("git status")) is False
    assert (
        shim._detect_codex_or_claude_bytes(
            json.dumps({"hook_event_name": "PreToolUse", "tool_name": "Bash"}).encode("utf-8")
        )
        is True
    )


# ---------------------------------------------------------------------------
# 6. R53.2 strict UTF-8 / JSON constants / --expected-sha256 / parity tests
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("phase", ["pre-tool-use", "safety"])
def test_shim_invalid_utf8_stdin_fail_closed(phase: str, tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    breaker_path = tmp_path / ".ops" / "native_circuit_breaker.json"
    marker = tmp_path / "native_called.txt"
    fake_bin = _make_fake_native_binary(
        tmp_path / "bin",
        "fractalpus-native",
        (
            "import pathlib, sys\n"
            f"pathlib.Path({str(marker)!r}).write_text('called', encoding='utf-8')\n"
            "sys.stdout.write('{\"decision\":\"allow\"}\\n')\n"
        ),
    )
    expected_sha = _sha256_file(fake_bin)

    proc = _run_shim(
        phase,
        b'{"toolCall": "\xff\xfe"}',
        extra_args=[
            "--native-bin",
            str(fake_bin),
            "--expected-sha256",
            expected_sha,
            "--breaker-path",
            str(breaker_path),
            "--ledger-path",
            str(ledger_path),
        ],
    )
    assert proc.returncode == 0
    resp = json.loads(proc.stdout.decode("utf-8"))
    assert resp.get("decision") == "deny"
    assert not marker.exists(), "Native binary must NOT be invoked on invalid UTF-8 stdin"
    assert _count_ledger_stage(ledger_path, "effective") == 0
    degraded = [r for r in _read_ledger_records(ledger_path) if r.get("stage") == "degraded"]
    assert degraded and degraded[-1]["provenance"]["fallback_reason"] == "invalid_stdin_utf8"
    assert degraded[-1]["provenance"]["used_native"] is False


@pytest.mark.parametrize("phase", ["pre-tool-use", "safety"])
@pytest.mark.parametrize("bad_const", [b"NaN", b"Infinity", b"-Infinity"])
def test_shim_nonstandard_json_constants_stdin_fail_closed(
    phase: str,
    bad_const: bytes,
    tmp_path: Path,
) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    breaker_path = tmp_path / ".ops" / "native_circuit_breaker.json"
    marker = tmp_path / "native_called.txt"
    fake_bin = _make_fake_native_binary(
        tmp_path / "bin",
        "fractalpus-native",
        (
            "import pathlib, sys\n"
            f"pathlib.Path({str(marker)!r}).write_text('called', encoding='utf-8')\n"
            "sys.stdout.write('{\"decision\":\"allow\"}\\n')\n"
        ),
    )
    expected_sha = _sha256_file(fake_bin)
    payload = b'{"toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}}, "x": ' + bad_const + b"}"

    proc = _run_shim(
        phase,
        payload,
        extra_args=[
            "--native-bin",
            str(fake_bin),
            "--expected-sha256",
            expected_sha,
            "--breaker-path",
            str(breaker_path),
            "--ledger-path",
            str(ledger_path),
        ],
    )
    assert proc.returncode == 0
    resp = json.loads(proc.stdout.decode("utf-8"))
    assert resp.get("decision") == "deny"
    assert not marker.exists(), "Native binary must NOT be invoked on non-standard JSON stdin"
    assert _count_ledger_stage(ledger_path, "effective") == 0
    degraded = [r for r in _read_ledger_records(ledger_path) if r.get("stage") == "degraded"]
    assert degraded and degraded[-1]["provenance"]["fallback_reason"] == "invalid_stdin_json"
    assert degraded[-1]["provenance"]["used_native"] is False


@pytest.mark.parametrize(
    "stdout_bytes",
    [b'{"decision":"allow","x":NaN}\n', b'{"decision":"allow","x":Infinity}\n', b'{"decision":"allow","x":-Infinity}\n', b'{"decision":"\xff\xfe"}\n'],
)
def test_shim_native_invalid_stdout_records_breaker_and_falls_back(
    stdout_bytes: bytes,
    tmp_path: Path,
) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    breaker_path = tmp_path / ".ops" / "native_circuit_breaker.json"
    fake_bin = _make_fake_native_binary(
        tmp_path / "bin",
        "fractalpus-native",
        f"import sys\nsys.stdout.buffer.write({stdout_bytes!r})\nsys.stdout.buffer.flush()\n",
    )
    expected_sha = _sha256_file(fake_bin)
    args = [
        "--native-bin",
        str(fake_bin),
        "--expected-sha256",
        expected_sha,
        "--breaker-path",
        str(breaker_path),
        "--ledger-path",
        str(ledger_path),
    ]

    benign = _run_shim("pre-tool-use", _antigravity_run_command_payload("git status"), extra_args=args)
    assert benign.returncode == 0
    assert json.loads(benign.stdout.decode("utf-8")).get("decision") == "allow"

    unsafe = _run_shim(
        "pre-tool-use",
        _antigravity_run_command_payload("git push --force origin main"),
        extra_args=args,
    )
    assert unsafe.returncode == 0
    assert json.loads(unsafe.stdout.decode("utf-8")).get("decision") == "deny"

    assert _count_ledger_stage(ledger_path, "effective") == 0
    cb = NativeCircuitBreaker(breaker_path)
    assert cb.corrupt_state_file is False
    st = cb.get_state("hooks")
    assert st.failure_count >= 2
    assert st.last_failure_reason == "native_invalid_json"


@pytest.mark.parametrize(
    ("name_stem", "expected_argv"),
    [
        ("fractalpus-native", ["hooks", "pre-tool-use"]),
        ("fractalpus-hooks", ["pre-tool-use"]),
    ],
)
def test_shim_expected_sha256_supports_unified_and_legacy_binary_names(
    name_stem: str,
    expected_argv: list[str],
    tmp_path: Path,
) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    breaker_path = tmp_path / ".ops" / "native_circuit_breaker.json"
    argv_log = tmp_path / f"{name_stem}_argv.json"
    fake_bin = _make_fake_native_binary(
        tmp_path / "bin",
        name_stem,
        (
            "import json, pathlib, sys\n"
            f"pathlib.Path({str(argv_log)!r}).write_text(json.dumps(sys.argv[1:]), encoding='utf-8')\n"
            "sys.stdout.write(json.dumps({'decision': 'allow', 'reason': 'native-ok'}) + '\\n')\n"
        ),
    )
    expected_sha = _sha256_file(fake_bin)

    proc = _run_shim(
        "pre-tool-use",
        _antigravity_run_command_payload("git status"),
        extra_args=[
            "--native-bin",
            str(fake_bin),
            "--expected-sha256",
            expected_sha,
            "--breaker-path",
            str(breaker_path),
            "--ledger-path",
            str(ledger_path),
        ],
    )
    assert proc.returncode == 0
    resp = json.loads(proc.stdout.decode("utf-8"))
    assert resp.get("decision") == "allow"
    assert resp.get("reason") == "native-ok"
    assert json.loads(argv_log.read_text(encoding="utf-8")) == expected_argv
    effective = [r for r in _read_ledger_records(ledger_path) if r.get("stage") == "effective"]
    assert len(effective) == 1
    assert effective[0]["provenance"]["used_native"] is True
    assert effective[0]["detail"]["used_native"] is True


def test_shim_expected_sha256_1byte_tamper_trips_default_breaker_path(tmp_path: Path) -> None:
    repo_root = tmp_path / "repo"
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True)
    default_breaker = ops_dir / "native_circuit_breaker.json"
    ledger_path = ops_dir / "capability_ledger.jsonl"

    fake_bin = _make_fake_native_binary(
        tmp_path / "bin",
        "fractalpus-native",
        "import sys\nsys.stdout.write('{\"decision\":\"allow\"}\\n')\n",
    )
    original_sha = _sha256_file(fake_bin)

    # Flip 1 byte in the binary (tamper)
    raw = bytearray(fake_bin.read_bytes())
    raw[0] ^= 0x01
    fake_bin.write_bytes(bytes(raw))

    args = [
        "--native-bin",
        str(fake_bin),
        "--expected-sha256",
        original_sha,
        "--repo-root",
        str(repo_root),
    ]

    benign = _run_shim("pre-tool-use", _antigravity_run_command_payload("git status"), extra_args=args)
    assert benign.returncode == 0
    assert json.loads(benign.stdout.decode("utf-8")).get("decision") == "allow"

    unsafe = _run_shim(
        "pre-tool-use",
        _antigravity_run_command_payload("git push --force origin main"),
        extra_args=args,
    )
    assert unsafe.returncode == 0
    assert json.loads(unsafe.stdout.decode("utf-8")).get("decision") == "deny"

    assert default_breaker.is_file()
    cb = NativeCircuitBreaker(default_breaker)
    st = cb.get_state("hooks")
    assert cb.corrupt_state_file is False
    assert st.state == CircuitState.OPEN
    assert st.last_failure_reason == "sha256_mismatch"
    assert st.immediate_open is True
    assert _count_ledger_stage(ledger_path, "effective") == 0


def test_shim_explicit_missing_native_bin_does_not_rediscover_env(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    breaker_path = tmp_path / ".ops" / "native_circuit_breaker.json"
    marker = tmp_path / "env_bin_called.txt"
    env_bin = _make_fake_native_binary(
        tmp_path / "env_bin",
        "fractalpus-hooks",
        (
            "import pathlib, sys\n"
            f"pathlib.Path({str(marker)!r}).write_text('called', encoding='utf-8')\n"
            "sys.stdout.write('{\"decision\":\"allow\"}\\n')\n"
        ),
    )
    env = _isolated_env(FRACTALPUS_NATIVE_HOOKS_BIN=str(env_bin))
    missing_bin = tmp_path / "missing" / "fractalpus-native"
    dummy_sha = "0" * 64

    proc = _run_shim(
        "pre-tool-use",
        _antigravity_run_command_payload("git status"),
        extra_args=[
            "--native-bin",
            str(missing_bin),
            "--expected-sha256",
            dummy_sha,
            "--breaker-path",
            str(breaker_path),
            "--ledger-path",
            str(ledger_path),
        ],
        env=env,
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout.decode("utf-8")).get("decision") == "allow"
    assert not marker.exists(), "Explicit --native-bin must never fall through to FRACTALPUS_NATIVE_HOOKS_BIN"
    cb = NativeCircuitBreaker(breaker_path)
    assert cb.corrupt_state_file is False
    st = cb.get_state("hooks")
    assert st.state == CircuitState.OPEN
    assert st.last_failure_reason == "native_binary_missing"
    assert _count_ledger_stage(ledger_path, "effective") == 0


def test_shim_malformed_expected_sha256_trips_breaker_open(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    breaker_path = tmp_path / ".ops" / "native_circuit_breaker.json"
    fake_bin = _make_fake_native_binary(
        tmp_path / "bin",
        "fractalpus-native",
        "import sys\nsys.stdout.write('{\"decision\":\"allow\"}\\n')\n",
    )

    proc = _run_shim(
        "pre-tool-use",
        _antigravity_run_command_payload("git status"),
        extra_args=[
            "--native-bin",
            str(fake_bin),
            "--expected-sha256",
            "NOT-A-VALID-SHA",
            "--breaker-path",
            str(breaker_path),
            "--ledger-path",
            str(ledger_path),
        ],
    )
    assert proc.returncode == 0
    assert json.loads(proc.stdout.decode("utf-8")).get("decision") == "allow"
    cb = NativeCircuitBreaker(breaker_path)
    assert cb.corrupt_state_file is False
    st = cb.get_state("hooks")
    assert st.state == CircuitState.OPEN
    assert st.last_failure_reason == "expected_sha256_invalid"
    assert _count_ledger_stage(ledger_path, "effective") == 0


def test_shim_post_tool_use_python_parity_bypasses_native(tmp_path: Path) -> None:
    ledger_path = tmp_path / ".ops" / "capability_ledger.jsonl"
    breaker_path = tmp_path / ".ops" / "native_circuit_breaker.json"
    marker = tmp_path / "native_post_called.txt"
    fake_bin = _make_fake_native_binary(
        tmp_path / "bin",
        "fractalpus-native",
        (
            "import pathlib, sys\n"
            f"pathlib.Path({str(marker)!r}).write_text('called', encoding='utf-8')\n"
            "sys.stdout.write('{\"decision\":\"allow\"}\\n')\n"
        ),
    )
    expected_sha = _sha256_file(fake_bin)
    payload = json.dumps(
        {
            "toolCall": {"name": "run_command", "args": {"CommandLine": "git status"}},
            "toolResult": {"exitCode": 0, "output": "clean"},
        }
    ).encode("utf-8")

    proc = _run_shim(
        "post-tool-use",
        payload,
        extra_args=[
            "--native-bin",
            str(fake_bin),
            "--expected-sha256",
            expected_sha,
            "--breaker-path",
            str(breaker_path),
            "--ledger-path",
            str(ledger_path),
        ],
    )
    assert proc.returncode == 0
    resp = json.loads(proc.stdout.decode("utf-8"))
    assert isinstance(resp, dict)
    assert not marker.exists(), "post-tool-use must always delegate to Python for semantic parity"
    cb = NativeCircuitBreaker(breaker_path)
    assert cb.get_state("hooks").state == CircuitState.CLOSED
    assert _count_ledger_stage(ledger_path, "effective") == 0
    degraded = [r for r in _read_ledger_records(ledger_path) if r.get("stage") == "degraded"]
    assert degraded and degraded[-1]["provenance"]["fallback_reason"] == "post_tool_use_python_parity"
    assert degraded[-1]["provenance"]["used_native"] is False
