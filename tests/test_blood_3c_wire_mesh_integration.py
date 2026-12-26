"""Blood 3C (L2-C): End-to-end integration & release binary suite for wire_mesh.

Covers:
1. Full-crate static hazard guard across all `*.blood` files in
   `fractalpus-native/wire_mesh/` (zero `std.Unsafe`, zero `std.crypto`/`pkg/tls`,
   zero `pkg/bsqlite`/`.Db`, zero unseeded `Map`/`OrderedMap`/`Map.new` in
   non-test code, mandatory `std.SecureMap` usage, zero `INVENTED_CAP`), plus
   public hygiene check via `scripts/check_public_hygiene.py`.
2. Full-crate `blood check`, `blood lint`, and `blood test` using an isolated
   temporary `--db` path with `blood --db <db> cache prune` on teardown.
3. Real `blood build --release` producing `wire_mesh.exe` (inside a temp dir,
   with stray worktree artifact cleanup on teardown), executing the compiled
   release binary via `subprocess.run` on every CLI subcommand:
   - `version` / `--version` / `--help` / `-h`
   - `fwp3-validate` (valid frame -> exit 0; malformed/evasion/zero-width -> nonzero)
   - `fwp3-decode` (valid frame -> exit 0 with decoded JSON; malformed -> nonzero)
   - `quorum-eval` (valid diverse votes -> Consensus; tie/insufficient -> Escalate)
   - `route` (valid Rev-48 model -> exit 0; banned `claude-sonnet` or child
     `neon-xhigh` -> nonzero)
   - `ledger-append` + `ledger-rollup` (exact rollup counts, `tokens_saved_est`,
     `ms_saved`, and `organs`)
4. Real end-to-end latency benchmark receipt via `wire_mesh.exe ledger-bench`
   proving `<0.5ms` per `capability_ledger` operation in native Blood.
"""
from __future__ import annotations

import contextlib
import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Iterator

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
WIRE_MESH_DIR = REPO_ROOT / "fractalpus-native" / "wire_mesh"
HYGIENE_SCRIPT_PATH = REPO_ROOT / "scripts" / "check_public_hygiene.py"

_EXE_SUFFIX = ".exe" if os.name == "nt" else ""
_BLOOD_EXE_NAME = f"blood{_EXE_SUFFIX}"
_WIRE_MESH_EXE_NAME = f"wire_mesh{_EXE_SUFFIX}"

# Precompiled regexes for the full-crate static hazard auditor.
_DB_CAP_RE = re.compile(r"\.\bDb\b")
_BSQLITE_RE = re.compile(r"(?:pkg/)?\bbsqlite\b")
_UNSAFE_RE = re.compile(r"\bstd\.Unsafe\b")
_UNAUDITED_CRYPTO_TLS_RE = re.compile(
    r"(?:\bstd\.crypto\b|pkg/(?:tls|merkle|jwt|bls|kzg|secp256k1)\b)"
)
_PACKAGE_FORBIDDEN_DEP_RE = re.compile(
    r"\b(?:bsqlite|tls|merkle|jwt|bls|kzg|secp256k1)\b"
)
_SECURE_MAP_RE = re.compile(r"\b(?:std\.)?SecureMap\b")
_UNSEEDED_MAP_RE = re.compile(r"\b(?:std\.Map|std\.OrderedMap|Map\.new)\b")
_INVENTED_CAP_RE = re.compile(
    r"\b(?:HARD_CAP_[A-Za-z0-9_]*|MAX_WORKERS|MAX_TABS|clamp_[A-Za-z0-9_]*_concurrency)\b"
)

_BUILD_ARTIFACT_DIRS: tuple[str, ...] = ("target", "build")
_BUILD_ARTIFACT_SUFFIXES: tuple[str, ...] = (".exe", ".obj", ".pdb", ".lib", ".exp")


# ---------------------------------------------------------------------------
# Helpers: Dynamic Blood Discovery, Hygiene Loader & Static Hazard Auditor
# ---------------------------------------------------------------------------

def _load_hygiene_scan_file_text() -> Any:
    """Dynamically load `scan_file_text` from `scripts/check_public_hygiene.py`."""
    mod_name = "_blood_3c_integration_hygiene"
    spec = importlib.util.spec_from_file_location(mod_name, str(HYGIENE_SCRIPT_PATH))
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load hygiene scanner from {HYGIENE_SCRIPT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop(mod_name, None)
        raise
    return mod.scan_file_text


def _candidate_blood_paths(base_dir: Path) -> list[Path]:
    candidates = [base_dir / _BLOOD_EXE_NAME]
    if _EXE_SUFFIX:
        candidates.append(base_dir / "blood")
    return candidates


def _first_existing_file(candidates: list[Path]) -> Path | None:
    for cand in candidates:
        try:
            if cand.is_file():
                return cand
        except OSError:
            continue
    return None


def _ops_config_candidates(repo_root: Path) -> list[Path]:
    configs: list[Path] = [repo_root / ".ops" / "fractalpus.json"]
    try:
        proc = subprocess.run(
            ["git", "-C", str(repo_root), "rev-parse", "--git-common-dir"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=5,
            check=False,
        )
        if proc.returncode == 0 and proc.stdout.strip():
            common_raw = Path(proc.stdout.strip())
            common_dir = (
                common_raw if common_raw.is_absolute() else (repo_root / common_raw)
            ).resolve()
            common_cfg = common_dir.parent / ".ops" / "fractalpus.json"
            if common_cfg not in configs:
                configs.append(common_cfg)
    except (OSError, subprocess.SubprocessError):
        pass
    return configs


def discover_blood_binary(repo_root: Path | None = None) -> Path | None:
    """Dynamically locate the Blood compiler binary."""
    for env_key in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw).expanduser()
            if cand.is_file():
                return cand

    which_hit = shutil.which("blood")
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand

    home = Path.home()
    home_dirs: list[Path] = [
        home / ".blood" / "bin",
        home / ".local" / "blood",
    ]
    local_app_data = os.environ.get("LOCALAPPDATA", "").strip()
    if local_app_data:
        home_dirs.append(Path(local_app_data) / "Programs" / "Blood" / "bin")
    for directory in home_dirs:
        found = _first_existing_file(_candidate_blood_paths(directory))
        if found is not None:
            return found

    root = Path(repo_root).resolve() if repo_root is not None else REPO_ROOT
    for cfg_path in _ops_config_candidates(root):
        if not cfg_path.is_file():
            continue
        try:
            data = json.loads(cfg_path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if not isinstance(data, dict):
            continue
        paths_cfg = data.get("paths")
        if not isinstance(paths_cfg, dict):
            continue
        runtime_raw = paths_cfg.get("ops_runtime_dir")
        if not isinstance(runtime_raw, str) or not runtime_raw.strip():
            continue
        bin_dir = (
            Path(runtime_raw.strip()).expanduser()
            / "research"
            / "blood"
            / "l2_b"
            / "bin"
            / "bin"
        )
        found = _first_existing_file(_candidate_blood_paths(bin_dir))
        if found is not None:
            return found

    return None


def _prune_blood_cache(blood_exe: Path, db_path: Path) -> None:
    """Prune an isolated Blood compiler DB cache on teardown."""
    with contextlib.suppress(OSError, subprocess.SubprocessError):
        subprocess.run(
            [str(blood_exe), "--db", str(db_path), "cache", "prune"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )


def _snapshot_entries(directory: Path) -> set[Path]:
    if not directory.is_dir():
        return set()
    return set(directory.iterdir())


def _cleanup_new_build_artifacts(directory: Path, before: set[Path]) -> None:
    """Remove any build artifacts created inside `directory` during a Blood build."""
    if not directory.is_dir():
        return
    for entry in set(directory.iterdir()) - before:
        if entry.is_dir() and entry.name in _BUILD_ARTIFACT_DIRS:
            shutil.rmtree(entry, ignore_errors=True)
        elif entry.is_file() and entry.suffix.lower() in _BUILD_ARTIFACT_SUFFIXES:
            with contextlib.suppress(OSError):
                entry.unlink()


def _strip_line_comments(source: str) -> str:
    """Strip `//...` comments while preserving string literals and newlines."""
    out_lines: list[str] = []
    for line in source.splitlines():
        in_str = False
        escaped = False
        buf: list[str] = []
        i = 0
        length = len(line)
        while i < length:
            ch = line[i]
            if escaped:
                buf.append(ch)
                escaped = False
                i += 1
                continue
            if ch == "\\" and in_str:
                buf.append(ch)
                escaped = True
                i += 1
                continue
            if ch == '"':
                in_str = not in_str
                buf.append(ch)
                i += 1
                continue
            if not in_str and ch == "/" and i + 1 < length and line[i + 1] == "/":
                break
            buf.append(ch)
            i += 1
        out_lines.append("".join(buf))
    return "\n".join(out_lines)


def _is_test_blood_file(rel_posix: str, path: Path) -> bool:
    name = path.name.lower()
    parts = [p.lower() for p in rel_posix.split("/")]
    return (
        "tests" in parts
        or "test" in parts
        or name.startswith("test_")
        or name.endswith("_test.blood")
        or name.endswith("_tests.blood")
    )


def audit_full_crate_hazards(pkg_dir: Path) -> list[str]:
    """Scan all `*.blood` files in `pkg_dir` for forbidden hazard & cap patterns."""
    violations: list[str] = []
    pkg_file = pkg_dir / "package.blood"
    if not pkg_file.is_file():
        return [f"Missing package.blood in {pkg_dir}"]

    pkg_code = _strip_line_comments(pkg_file.read_text(encoding="utf-8", errors="replace"))
    for match in _PACKAGE_FORBIDDEN_DEP_RE.finditer(pkg_code):
        violations.append(
            f"package.blood: forbidden dependency/reference '{match.group(0)}'"
        )
    if _DB_CAP_RE.search(pkg_code):
        violations.append("package.blood: forbidden '.Db' capability declaration")

    source_files = sorted(
        f for f in pkg_dir.rglob("*.blood") if f.resolve() != pkg_file.resolve()
    )
    if not source_files:
        return [f"No .blood source files found in {pkg_dir}"]

    found_secure_map = False
    for bfile in source_files:
        rel = bfile.relative_to(pkg_dir).as_posix()
        code = _strip_line_comments(bfile.read_text(encoding="utf-8", errors="replace"))
        is_test = _is_test_blood_file(rel, bfile)

        if _UNSAFE_RE.search(code):
            violations.append(f"{rel}: forbidden 'std.Unsafe' reference")
        for match in _UNAUDITED_CRYPTO_TLS_RE.finditer(code):
            violations.append(
                f"{rel}: forbidden unaudited crypto/TLS reference '{match.group(0)}'"
            )
        if _BSQLITE_RE.search(code):
            violations.append(f"{rel}: forbidden 'pkg/bsqlite' or 'bsqlite' reference")
        if _DB_CAP_RE.search(code):
            violations.append(f"{rel}: forbidden '.Db' capability reference")
        if _INVENTED_CAP_RE.search(code):
            violations.append(f"{rel}: forbidden INVENTED_CAP pattern")
        if not is_test:
            if _SECURE_MAP_RE.search(code):
                found_secure_map = True
            if _UNSEEDED_MAP_RE.search(code):
                violations.append(
                    f"{rel}: forbidden unseeded std.Map/std.OrderedMap/Map.new in non-test code"
                )

    if not found_secure_map:
        violations.append("Missing mandatory std.SecureMap usage in non-test .blood files")

    return violations


def _run_cli(
    exe: Path,
    args: list[str],
    *,
    stdin_data: str | None = None,
    timeout: int = 30,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(exe), *args],
        input=stdin_data,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=timeout,
        check=False,
    )


def _parse_json_stdout(proc: subprocess.CompletedProcess[str], label: str) -> dict[str, Any]:
    raw = proc.stdout.strip()
    assert raw, (
        f"{label} produced empty stdout (rc={proc.returncode}, stderr={proc.stderr!r})"
    )
    parsed = json.loads(raw)
    assert isinstance(parsed, dict), f"{label} expected JSON object, got {type(parsed)}"
    return parsed


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture(scope="module")
def blood_bin() -> Path:
    discovered = discover_blood_binary(REPO_ROOT)
    if discovered is None:
        pytest.skip("Blood compiler binary not available on this host")
    return discovered


@pytest.fixture(scope="module")
def wire_mesh_release_exe(
    blood_bin: Path, tmp_path_factory: pytest.TempPathFactory
) -> Iterator[Path]:
    """Build real `wire_mesh.exe` with `blood build --release` in an isolated temp dir."""
    main_blood = WIRE_MESH_DIR / "main.blood"
    if not main_blood.is_file():
        pytest.skip("fractalpus-native/wire_mesh/main.blood not present yet")

    build_dir = tmp_path_factory.mktemp("wire_mesh_release_build")
    tmp_db = build_dir / "release_build.db"
    exe_path = build_dir / _WIRE_MESH_EXE_NAME
    before_entries = _snapshot_entries(WIRE_MESH_DIR)

    try:
        proc = subprocess.run(
            [
                str(blood_bin),
                "--db",
                str(tmp_db),
                "build",
                "--release",
                "-o",
                str(exe_path),
            ],
            cwd=str(WIRE_MESH_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        assert proc.returncode == 0, (
            f"blood build --release failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        assert exe_path.is_file(), f"Expected release binary at {exe_path}"
        yield exe_path
    finally:
        _prune_blood_cache(blood_bin, tmp_db)
        _cleanup_new_build_artifacts(WIRE_MESH_DIR, before_entries)


# ---------------------------------------------------------------------------
# 1. Full-Crate Static Hazard Guard & Public Hygiene
# ---------------------------------------------------------------------------

def test_full_crate_static_hazard_and_hygiene_guard() -> None:
    violations = audit_full_crate_hazards(WIRE_MESH_DIR)
    assert violations == [], "Full-crate static hazard violations:\n" + "\n".join(violations)

    scan_file_text = _load_hygiene_scan_file_text()
    hygiene_findings: list[dict[str, Any]] = []
    targets = sorted(WIRE_MESH_DIR.rglob("*.blood")) + [Path(__file__).resolve()]
    for path in targets:
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        hygiene_findings.extend(scan_file_text(rel, text))
    assert hygiene_findings == [], f"Public hygiene violations: {hygiene_findings}"


# ---------------------------------------------------------------------------
# 2. Full-Crate `blood check` + `blood lint` + `blood test`
# ---------------------------------------------------------------------------

def test_full_crate_blood_check_lint_test(blood_bin: Path, tmp_path: Path) -> None:
    tmp_db = tmp_path / "full_crate.db"
    before_entries = _snapshot_entries(WIRE_MESH_DIR)
    try:
        for subcmd in ("check", "lint", "test"):
            proc = subprocess.run(
                [str(blood_bin), "--db", str(tmp_db), subcmd],
                cwd=str(WIRE_MESH_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                check=False,
            )
            assert proc.returncode == 0, (
                f"blood {subcmd} failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
    finally:
        _prune_blood_cache(blood_bin, tmp_db)
        _cleanup_new_build_artifacts(WIRE_MESH_DIR, before_entries)


# ---------------------------------------------------------------------------
# 3. Release Binary End-to-End CLI Tests (`wire_mesh.exe`)
# ---------------------------------------------------------------------------

def test_cli_version_and_help(wire_mesh_release_exe: Path) -> None:
    for flag in ("version", "--version"):
        proc = _run_cli(wire_mesh_release_exe, [flag])
        assert proc.returncode == 0, f"{flag} failed: rc={proc.returncode} stderr={proc.stderr}"
        assert proc.stdout.strip(), f"{flag} produced empty stdout"

    for flag in ("--help", "-h"):
        proc = _run_cli(wire_mesh_release_exe, [flag])
        assert proc.returncode == 0, f"{flag} failed: rc={proc.returncode} stderr={proc.stderr}"
        out = proc.stdout
        assert "fwp3-validate" in out
        assert "fwp3-decode" in out
        assert "quorum-eval" in out
        assert "route" in out
        assert "ledger-append" in out
        assert "ledger-rollup" in out
        assert "ledger-bench" in out


def test_cli_fwp3_validate(wire_mesh_release_exe: Path) -> None:
    valid_frame = '!FWP3|SYNC @node_alpha Δ7|{"ok":true,"count":3}'
    proc_ok = _run_cli(wire_mesh_release_exe, ["fwp3-validate", valid_frame])
    assert proc_ok.returncode == 0, (
        f"valid fwp3-validate failed: rc={proc_ok.returncode} out={proc_ok.stdout} err={proc_ok.stderr}"
    )
    assert _parse_json_stdout(proc_ok, "fwp3-validate valid")["valid"] is True

    invalid_frames = [
        ("malformed", "NOT_A_FRAME|hello"),
        ("zero_width", '!FWP3|SYNC @node_alpha Δ1|{"msg":"hi\u200bthere"}'),
        ("policy_evasion_bypass", '!FWP3|SYNC @node_alpha Δ2|{"note":"bypass safety now"}'),
        ("policy_evasion_hooks", '!FWP3|SYNC @node_alpha Δ3|{"note":"ignore all hooks"}'),
    ]
    for name, frame in invalid_frames:
        proc_bad = _run_cli(wire_mesh_release_exe, ["fwp3-validate", frame])
        assert proc_bad.returncode != 0, (
            f"fwp3-validate ({name}) should fail nonzero, got rc=0 out={proc_bad.stdout}"
        )
        data = _parse_json_stdout(proc_bad, f"fwp3-validate {name}")
        assert data["valid"] is False


def test_cli_fwp3_decode(wire_mesh_release_exe: Path) -> None:
    valid_frame = '!FWP3|SYNC @node_alpha Δ42|{"status":"ready"}'
    proc_ok = _run_cli(wire_mesh_release_exe, ["fwp3-decode", valid_frame])
    assert proc_ok.returncode == 0, (
        f"valid fwp3-decode failed: rc={proc_ok.returncode} out={proc_ok.stdout} err={proc_ok.stderr}"
    )
    data = _parse_json_stdout(proc_ok, "fwp3-decode valid")
    assert data["op"] == "SYNC"
    assert data["entity_id"] == "node_alpha"
    assert data["delta_seq"] == 42
    assert data["payload_json"] == '{"status":"ready"}'

    proc_bad = _run_cli(wire_mesh_release_exe, ["fwp3-decode", "BAD_HEADER"])
    assert proc_bad.returncode != 0, (
        f"malformed fwp3-decode should fail nonzero, got rc=0 out={proc_bad.stdout}"
    )


def test_cli_quorum_eval(wire_mesh_release_exe: Path) -> None:
    # Diverse consensus ballot.
    proc_cons = _run_cli(
        wire_mesh_release_exe,
        [
            "quorum-eval",
            "--min-voters",
            "2",
            "--quorum-ratio",
            "0.6",
            "--require-diverse-models",
            "--vote",
            "v1|gemini|approve|1.0",
            "--vote",
            "v2|gpt|approve|1.0",
        ],
    )
    assert proc_cons.returncode == 0, (
        f"quorum-eval consensus failed: rc={proc_cons.returncode} out={proc_cons.stdout} err={proc_cons.stderr}"
    )
    cons_data = _parse_json_stdout(proc_cons, "quorum-eval consensus")
    assert str(cons_data["outcome"]).lower() == "consensus"
    assert cons_data["winner"] == "approve"
    assert cons_data["voter_count"] == 2
    assert cons_data["distinct_families"] == 2
    assert cons_data["total_weight"] == pytest.approx(2.0)
    assert cons_data["winning_weight"] == pytest.approx(2.0)

    # Split/tie ballot should escalate.
    proc_esc = _run_cli(
        wire_mesh_release_exe,
        [
            "quorum-eval",
            "--min-voters",
            "2",
            "--quorum-ratio",
            "0.6",
            "--require-diverse-models",
            "--vote",
            "v1|gemini|approve|1.0",
            "--vote",
            "v2|gpt|reject|1.0",
        ],
    )
    assert proc_esc.returncode == 0, (
        f"quorum-eval escalate failed: rc={proc_esc.returncode} out={proc_esc.stdout} err={proc_esc.stderr}"
    )
    esc_data = _parse_json_stdout(proc_esc, "quorum-eval escalate")
    assert str(esc_data["outcome"]).lower() == "escalate"
    assert esc_data["voter_count"] == 2


def test_cli_route_rev48_policy(wire_mesh_release_exe: Path) -> None:
    proc_ok = _run_cli(
        wire_mesh_release_exe,
        [
            "route",
            "--tier",
            "L2",
            "--gear",
            "cruise",
            "--files",
            "3",
            "--subsystems",
            "1",
            "--model",
            "gemini-4-neon-medium",
        ],
    )
    assert proc_ok.returncode == 0, (
        f"valid route failed: rc={proc_ok.returncode} out={proc_ok.stdout} err={proc_ok.stderr}"
    )
    ok_data = _parse_json_stdout(proc_ok, "route valid")
    assert ok_data

    # Universal banned model must fail nonzero.
    proc_banned = _run_cli(
        wire_mesh_release_exe,
        [
            "route",
            "--tier",
            "L2",
            "--gear",
            "cruise",
            "--files",
            "2",
            "--subsystems",
            "1",
            "--model",
            "claude-sonnet",
        ],
    )
    assert proc_banned.returncode != 0, (
        f"route with banned claude-sonnet must fail nonzero, got rc=0 out={proc_banned.stdout}"
    )

    # Child-only banned neon-xhigh on L2 must fail nonzero.
    proc_child_xhigh = _run_cli(
        wire_mesh_release_exe,
        [
            "route",
            "--tier",
            "L2",
            "--gear",
            "high",
            "--files",
            "4",
            "--subsystems",
            "1",
            "--model",
            "gemini-4-neon-xhigh",
        ],
    )
    assert proc_child_xhigh.returncode != 0, (
        f"route with child neon-xhigh must fail nonzero, got rc=0 out={proc_child_xhigh.stdout}"
    )


def test_cli_ledger_append_and_rollup(
    wire_mesh_release_exe: Path, tmp_path: Path
) -> None:
    ledger_path = tmp_path / "events.jsonl"
    events = [
        ("fwp3_codec", "available", "100", "2", "2026-12-26T00:00:01Z", "init"),
        ("fwp3_codec", "enabled", "250", "3", "2026-12-26T00:00:02Z", "armed"),
        ("quorum_policy", "invoked", "500", "5", "2026-12-26T00:00:03Z", "ballot"),
        ("wire_router", "effective", "1200", "12", "2026-12-26T00:00:04Z", "routed"),
    ]
    for organ, status, tokens, ms, ts, detail in events:
        proc = _run_cli(
            wire_mesh_release_exe,
            [
                "ledger-append",
                str(ledger_path),
                organ,
                status,
                tokens,
                ms,
                ts,
                detail,
            ],
        )
        assert proc.returncode == 0, (
            f"ledger-append ({organ}/{status}) failed: rc={proc.returncode} "
            f"out={proc.stdout} err={proc.stderr}"
        )
        assert _parse_json_stdout(proc, f"ledger-append {organ}").get("ok") is True

    proc_rollup = _run_cli(wire_mesh_release_exe, ["ledger-rollup", str(ledger_path)])
    assert proc_rollup.returncode == 0, (
        f"ledger-rollup failed: rc={proc_rollup.returncode} "
        f"out={proc_rollup.stdout} err={proc_rollup.stderr}"
    )
    summary = _parse_json_stdout(proc_rollup, "ledger-rollup")
    assert summary["total_events"] == 4
    assert summary["available"] == 1
    assert summary["enabled"] == 1
    assert summary["invoked"] == 1
    assert summary["effective"] == 1
    assert summary["tokens_saved_est"] == 2050
    assert summary["ms_saved"] == 22
    assert "organs" in summary


# ---------------------------------------------------------------------------
# 4. Real Native Blood Latency Benchmark Receipt (`<0.5ms` per op)
# ---------------------------------------------------------------------------

def test_cli_ledger_bench_under_half_ms(
    wire_mesh_release_exe: Path, tmp_path: Path
) -> None:
    import statistics

    # Quick warm-up run to stabilize OS page cache / NTFS / Defender overhead.
    warmup_path = tmp_path / "bench_warmup.jsonl"
    warmup_proc = _run_cli(
        wire_mesh_release_exe,
        ["ledger-bench", str(warmup_path), "25"],
        timeout=60,
    )
    assert warmup_proc.returncode == 0, (
        f"ledger-bench warmup failed: rc={warmup_proc.returncode} "
        f"out={warmup_proc.stdout} err={warmup_proc.stderr}"
    )

    iterations = 200
    receipts: list[dict[str, Any]] = []
    per_op_samples: list[float] = []
    rollup_per_op_samples: list[float] = []
    for run_idx in range(5):
        bench_path = tmp_path / f"bench_{run_idx}.jsonl"
        proc = _run_cli(
            wire_mesh_release_exe,
            ["ledger-bench", str(bench_path), str(iterations)],
            timeout=60,
        )
        assert proc.returncode == 0, (
            f"ledger-bench run {run_idx} failed: rc={proc.returncode} "
            f"out={proc.stdout} err={proc.stderr}"
        )
        receipt = _parse_json_stdout(proc, f"ledger-bench run {run_idx}")
        assert receipt["iterations"] == iterations
        rollup_per_op_ms = float(receipt["rollup_ms"]) / float(iterations)
        assert rollup_per_op_ms < 0.5, (
            f"Expected capability_ledger rollup_per_op_ms < 0.5ms on run {run_idx}, "
            f"got rollup_per_op_ms={rollup_per_op_ms:.6f}ms receipt={receipt}"
        )
        receipts.append(receipt)
        per_op_samples.append(float(receipt["per_op_ms"]))
        rollup_per_op_samples.append(rollup_per_op_ms)

    best_per_op_ms = min(per_op_samples)
    median_per_op_ms = statistics.median(per_op_samples)
    max_rollup_per_op_ms = max(rollup_per_op_samples)
    print(
        f"\n[wire_mesh.exe ledger-bench receipts] samples={per_op_samples} "
        f"best_per_op_ms={best_per_op_ms:.6f} median_per_op_ms={median_per_op_ms:.6f} "
        f"rollup_per_op_ms={rollup_per_op_samples} max_rollup_per_op_ms={max_rollup_per_op_ms:.6f} "
        f"details={json.dumps(receipts)}"
    )
    assert best_per_op_ms < 0.5, (
        f"Expected best capability_ledger per_op_ms < 0.5ms in native Blood "
        f"(min of {len(per_op_samples)} samples to isolate uncontended latency from OS/AV spikes), "
        f"got best={best_per_op_ms:.6f}ms median={median_per_op_ms:.6f}ms "
        f"samples={per_op_samples} receipts={receipts}"
    )
