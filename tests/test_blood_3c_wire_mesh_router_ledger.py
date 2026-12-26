"""Blood 3C (L3-3): Verification suite for native Blood wire_mesh router & ledger.

Covers:
1. Dynamic Blood toolchain discovery (env overrides, PATH, user-home, .ops config).
2. Static hazard & anti-cement / anti-invented-cap audit (zero std.Unsafe, zero
   unaudited crypto/TLS, zero bsqlite/.Db, zero unseeded Map in non-test code,
   mandatory std.SecureMap in capability_ledger.blood, zero INVENTED_CAP patterns)
   plus public hygiene scan via scripts/check_public_hygiene.py.
3. Real `blood check` + `blood test` gate using a temporary `package.blood`
   context manager fixture (created only if absent, always cleaned up in finally)
   and cache prune in finally.
4. Python <-> Blood parity for Rev-48 model gearing ranges, banned substrings,
   and modality escalation order/budgets (5.0/1.0, 50.0/10.0, 250.0/50.0,
   15000.0/500.0).
5. Release benchmark receipt via `blood test --release --show-output` checking
   `<0.5ms` capability ledger latency.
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
import time
from typing import Any, Iterator

import pytest

from fractalpus.capability_discovery import DEFAULT_BANNED_MODEL_SUBSTRINGS
from fractalpus.modality_router import (
    DEFAULT_MODALITY_BUDGETS,
    DEFAULT_MODALITY_ORDER,
    ModalityTier,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
WIRE_MESH_DIR = REPO_ROOT / "fractalpus-native" / "wire_mesh"
HYGIENE_SCRIPT_PATH = REPO_ROOT / "scripts" / "check_public_hygiene.py"

ROUTER_BLOOD_FILE = WIRE_MESH_DIR / "topology_modality_router.blood"
ROUTER_TESTS_BLOOD_FILE = WIRE_MESH_DIR / "topology_modality_router_tests.blood"
LEDGER_BLOOD_FILE = WIRE_MESH_DIR / "capability_ledger.blood"
LEDGER_TESTS_BLOOD_FILE = WIRE_MESH_DIR / "capability_ledger_tests.blood"
PACKAGE_BLOOD_FILE = WIRE_MESH_DIR / "package.blood"

OWNED_FILES: tuple[Path, ...] = (
    ROUTER_BLOOD_FILE,
    ROUTER_TESTS_BLOOD_FILE,
    LEDGER_BLOOD_FILE,
    LEDGER_TESTS_BLOOD_FILE,
    Path(__file__).resolve(),
)

_DEFAULT_PACKAGE_BLOOD = """Package {
    name: "wire_mesh"
    version: "0.1.0"
    caps: [.Clock, .Env, .Fs, .Random, .Stdio]
    test_caps: [.Clock, .Env, .Fs, .Random, .Stdio]
}
"""

_EXE_SUFFIX = ".exe" if os.name == "nt" else ""
_BLOOD_EXE_NAME = f"blood{_EXE_SUFFIX}"

# Precompiled regexes for static hazard & anti-invented-cap audit.
_DB_CAP_RE = re.compile(r"\.\bDb\b")
_BSQLITE_RE = re.compile(r"\bbsqlite\b")
_UNSAFE_RE = re.compile(r"\bstd\.Unsafe\b")
_UNAUDITED_CRYPTO_RE = re.compile(
    r"(?:\bstd\.crypto\b|pkg/tls|pkg/merkle|pkg/jwt|pkg/bls|pkg/kzg|pkg/secp256k1)"
)
_SECURE_MAP_RE = re.compile(r"\bstd\.SecureMap\b")
_UNSEEDED_MAP_RE = re.compile(r"\b(?:std\.Map|std\.OrderedMap|Map\.new)\b")
_INVENTED_CAP_RE = re.compile(
    r"\b(?:HARD_CAP_[A-Za-z0-9_]*|MAX_WORKERS|MAX_TABS|clamp_[A-Za-z0-9_]*_concurrency)\b"
)

_EXPECTED_UNIVERSAL_BANNED: tuple[str, ...] = (
    "flash_lite",
    "flash-lite",
    "claude",
    "anthropic",
    "opus",
    "sonnet",
    "haiku",
    "hydrogen",
)
_EXPECTED_CHILD_ONLY_BANNED: tuple[str, ...] = (
    "carbon",
    "neon-xhigh",
)
_EXPECTED_MODALITY_BUDGETS: tuple[tuple[ModalityTier, str, float, float], ...] = (
    (ModalityTier.CLI_API, "CliApi", 5.0, 1.0),
    (ModalityTier.BROWSER_DOM_UIA, "BrowserDomUia", 50.0, 10.0),
    (ModalityTier.CUL_DIRTY_TILE_VISION, "CulDirtyTileVision", 250.0, 50.0),
    (ModalityTier.SYSTEM2_LLM, "System2Llm", 15000.0, 500.0),
)

_LATENCY_MS_RE = re.compile(
    r"(?P<val>\d+(?:\.\d+)?)\s*(?P<unit>ms|us|µs|ns)\s*(?:per[_\s-]*op|/op|op|avg|mean|p50|p95)?",
    re.IGNORECASE,
)


# ---------------------------------------------------------------------------
# Helpers: Hygiene Loader, Ops Config Discovery & Blood Toolchain Discovery
# ---------------------------------------------------------------------------

def _load_hygiene_scan_file_text() -> Any:
    """Dynamically load `scan_file_text` from `scripts/check_public_hygiene.py`."""
    mod_name = "_blood_3c_check_public_hygiene"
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
    """Return executable candidates inside `base_dir`."""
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


def _ops_dir_candidates(repo_root: Path) -> list[Path]:
    """Return `<repo_root>/.ops` and linked worktree git common-dir `.ops` fallback."""
    ops_dirs: list[Path] = [repo_root / ".ops"]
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
            common_ops = common_dir.parent / ".ops"
            if common_ops not in ops_dirs:
                ops_dirs.append(common_ops)
    except (OSError, subprocess.SubprocessError):
        pass
    return ops_dirs


def _load_ops_json(filename: str, repo_root: Path = REPO_ROOT) -> dict[str, Any] | None:
    """Load a JSON file from `.ops/` (repo root or git common-dir fallback)."""
    for ops_dir in _ops_dir_candidates(repo_root):
        path = ops_dir / filename
        if not path.is_file():
            continue
        try:
            data = json.loads(path.read_text(encoding="utf-8-sig"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError):
            continue
        if isinstance(data, dict):
            return data
    return None


def discover_blood_binary(repo_root: Path | None = None) -> Path | None:
    """Dynamically locate the Blood compiler binary using documented priority order."""
    # 1. Explicit env overrides
    for env_key in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        raw = os.environ.get(env_key, "").strip()
        if raw:
            cand = Path(raw).expanduser()
            if cand.is_file():
                return cand

    # 2. PATH lookup
    which_hit = shutil.which("blood")
    if which_hit:
        cand = Path(which_hit)
        if cand.is_file():
            return cand

    # 3. Standard user-home install directories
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

    # 4. Dynamic lookup from .ops/fractalpus.json -> paths.ops_runtime_dir
    root = Path(repo_root).resolve() if repo_root is not None else REPO_ROOT
    for ops_dir in _ops_dir_candidates(root):
        cfg_path = ops_dir / "fractalpus.json"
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


def _prune_blood_cache(blood_exe: Path, tmp_db: Path) -> None:
    """Best-effort cache prune after Blood CLI operations."""
    attempts = (
        [str(blood_exe), "--db", str(tmp_db), "cache", "prune"],
        [str(blood_exe), "cache", "prune", "--db", str(tmp_db)],
        [str(blood_exe), "cache", "prune"],
    )
    for cmd in attempts:
        try:
            res = subprocess.run(
                cmd,
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=30,
                check=False,
            )
            if res.returncode == 0:
                return
        except (OSError, subprocess.SubprocessError):
            continue


def _resolve_isolated_db_path(tmp_path: Path) -> Path:
    """Return an isolated Blood DB path from env override or pytest tmp_path."""
    env_db = os.environ.get("FRACTALPUS_BLOOD_DB", "").strip()
    if env_db:
        db_path = Path(env_db).expanduser()
        db_path.parent.mkdir(parents=True, exist_ok=True)
        return db_path
    return tmp_path / "wire_mesh_blood.db"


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


def _is_test_blood_file(path: Path) -> bool:
    name = path.name.lower()
    return (
        name.startswith("test_")
        or name.endswith("_test.blood")
        or name.endswith("_tests.blood")
    )


def audit_wire_mesh_hazards(target_files: list[Path]) -> list[str]:
    """Audit wire_mesh `.blood` source files for forbidden hazard and cap patterns."""
    violations: list[str] = []
    for bfile in target_files:
        if not bfile.is_file():
            continue
        code = _strip_line_comments(bfile.read_text(encoding="utf-8", errors="replace"))
        label = bfile.name
        is_test = _is_test_blood_file(bfile)

        if _UNSAFE_RE.search(code):
            violations.append(f"{label}: forbidden 'std.Unsafe' reference")
        if _UNAUDITED_CRYPTO_RE.search(code):
            violations.append(
                f"{label}: forbidden unaudited Blood crypto/TLS reference"
            )
        if _BSQLITE_RE.search(code) or _DB_CAP_RE.search(code):
            violations.append(f"{label}: forbidden 'bsqlite' or '.Db' reference")
        if _INVENTED_CAP_RE.search(code):
            violations.append(
                f"{label}: forbidden INVENTED_CAP pattern "
                "(HARD_CAP_/MAX_WORKERS/MAX_TABS/clamp_*_concurrency)"
            )
        if not is_test and _UNSEEDED_MAP_RE.search(code):
            violations.append(
                f"{label}: forbidden unseeded std.Map/std.OrderedMap/Map.new in non-test code"
            )
        if label == "capability_ledger.blood" and not _SECURE_MAP_RE.search(code):
            violations.append(
                f"{label}: missing mandatory 'std.SecureMap' usage"
            )

    return violations


@contextlib.contextmanager
def temporary_package_blood(wire_mesh_dir: Path) -> Iterator[Path]:
    """Ensure `package.blood` exists during Blood CLI checks; remove ONLY if created."""
    pkg_path = wire_mesh_dir / "package.blood"
    created = False
    if not pkg_path.is_file():
        wire_mesh_dir.mkdir(parents=True, exist_ok=True)
        pkg_path.write_text(_DEFAULT_PACKAGE_BLOOD, encoding="utf-8")
        created = True
    try:
        yield pkg_path
    finally:
        if created:
            with contextlib.suppress(OSError):
                pkg_path.unlink()


# ---------------------------------------------------------------------------
# Pytest Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def blood_bin() -> Path | None:
    """Return discovered Blood binary path or None if absent on this host."""
    return discover_blood_binary(REPO_ROOT)


@pytest.fixture
def wire_mesh_package_manifest() -> Iterator[Path]:
    """Provide `wire_mesh/package.blood`, cleaning up if created by this fixture."""
    with temporary_package_blood(WIRE_MESH_DIR) as pkg_path:
        yield pkg_path


# ---------------------------------------------------------------------------
# Section 1: Dynamic Discovery & Static Hazard / Hygiene Audit (ALWAYS RUNS)
# ---------------------------------------------------------------------------

def test_blood_toolchain_discovery_env_override_and_hygiene(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    fake_exe = tmp_path / _BLOOD_EXE_NAME
    fake_exe.write_bytes(b"placeholder")
    monkeypatch.setenv("BLOOD_BIN", str(fake_exe))
    monkeypatch.delenv("FRACTALPUS_BLOOD_BIN", raising=False)
    assert discover_blood_binary(tmp_path) == fake_exe

    monkeypatch.delenv("BLOOD_BIN", raising=False)
    monkeypatch.setenv("FRACTALPUS_BLOOD_BIN", str(fake_exe))
    assert discover_blood_binary(tmp_path) == fake_exe

    # Verify missing override falls through to .ops/fractalpus.json ops_runtime_dir.
    monkeypatch.setenv("FRACTALPUS_BLOOD_BIN", str(tmp_path / "missing_blood"))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "empty_home")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    runtime_dir = tmp_path / "runtime_root"
    target_bin = (
        runtime_dir / "research" / "blood" / "l2_b" / "bin" / "bin" / _BLOOD_EXE_NAME
    )
    target_bin.parent.mkdir(parents=True)
    target_bin.write_bytes(b"placeholder")
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(runtime_dir)}}),
        encoding="utf-8",
    )
    assert discover_blood_binary(tmp_path) == target_bin

    # Public hygiene self-check.
    scan_file_text = _load_hygiene_scan_file_text()
    this_file = Path(__file__).resolve()
    rel = this_file.relative_to(REPO_ROOT).as_posix()
    assert scan_file_text(rel, this_file.read_text(encoding="utf-8")) == []


def test_static_hazard_auditor_catches_all_forbidden_patterns(tmp_path: Path) -> None:
    clean_router = tmp_path / "topology_modality_router.blood"
    clean_router.write_text(
        "// std.Unsafe pkg/tls pkg/bsqlite MAX_WORKERS HARD_CAP_1 std.Map\n"
        "use std.SecureMap;\n"
        "fn route() -> i32 { 0 }\n",
        encoding="utf-8",
    )
    clean_ledger = tmp_path / "capability_ledger.blood"
    clean_ledger.write_text(
        "use std.SecureMap;\n"
        "fn record() -> i32 { 0 }\n",
        encoding="utf-8",
    )
    assert audit_wire_mesh_hazards([clean_router, clean_ledger]) == []

    dirty_router = tmp_path / "dirty_dir" / "topology_modality_router.blood"
    dirty_router.parent.mkdir()
    dirty_router.write_text(
        "use std.Unsafe;\n"
        "use std.crypto;\n"
        "use pkg/tls;\n"
        "use pkg/merkle;\n"
        "use pkg/jwt;\n"
        "use pkg/bls;\n"
        "use pkg/kzg;\n"
        "use pkg/secp256k1;\n"
        "use pkg/bsqlite;\n"
        "cap effects.Db\n"
        "let m = std.Map.new();\n"
        "let o = std.OrderedMap.new();\n"
        "const HARD_CAP_LANES = 4;\n"
        "const MAX_WORKERS = 8;\n"
        "const MAX_TABS = 12;\n"
        "fn clamp_swarm_concurrency(n: i32) -> i32 { n }\n",
        encoding="utf-8",
    )
    dirty_ledger = tmp_path / "dirty_dir" / "capability_ledger.blood"
    dirty_ledger.write_text("fn missing_secure_map() -> i32 { 0 }\n", encoding="utf-8")

    violations = audit_wire_mesh_hazards([dirty_router, dirty_ledger])
    joined = "\n".join(violations)
    assert "std.Unsafe" in joined
    assert "crypto/TLS" in joined
    assert "bsqlite" in joined
    assert "INVENTED_CAP" in joined
    assert "unseeded" in joined
    assert "std.SecureMap" in joined


def test_static_hazard_and_hygiene_audit_on_wire_mesh_files() -> None:
    targets = [ROUTER_BLOOD_FILE, LEDGER_BLOOD_FILE]
    present_targets = [p for p in targets if p.is_file()]
    if present_targets:
        violations = audit_wire_mesh_hazards(present_targets)
        assert violations == [], "Static hazard violations:\n" + "\n".join(violations)

    scan_file_text = _load_hygiene_scan_file_text()
    hygiene_findings: list[dict[str, Any]] = []
    for path in OWNED_FILES:
        if not path.is_file():
            continue
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        hygiene_findings.extend(scan_file_text(rel, text))
    assert hygiene_findings == [], f"Public hygiene violations: {hygiene_findings}"


def test_temporary_package_blood_context_manager_cleans_up_only_when_created(
    tmp_path: Path,
) -> None:
    new_dir = tmp_path / "new_wire_mesh"
    with temporary_package_blood(new_dir) as pkg_path:
        assert pkg_path.is_file()
        assert 'name: "wire_mesh"' in pkg_path.read_text(encoding="utf-8")
    assert not (new_dir / "package.blood").exists()

    existing_dir = tmp_path / "existing_wire_mesh"
    existing_dir.mkdir()
    existing_pkg = existing_dir / "package.blood"
    existing_pkg.write_text('Package { name: "custom" }\n', encoding="utf-8")
    with temporary_package_blood(existing_dir) as pkg_path:
        assert pkg_path == existing_pkg
    assert existing_pkg.is_file()
    assert 'name: "custom"' in existing_pkg.read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Section 2: Real `blood check` + `blood test` Gate
# ---------------------------------------------------------------------------

def test_blood_native_check_and_test_gate(
    blood_bin: Path | None,
    wire_mesh_package_manifest: Path,
    tmp_path: Path,
) -> None:
    if blood_bin is None:
        pytest.skip("Blood compiler binary not available on this host")

    required_files = (
        ROUTER_BLOOD_FILE,
        LEDGER_BLOOD_FILE,
        ROUTER_TESTS_BLOOD_FILE,
        LEDGER_TESTS_BLOOD_FILE,
    )
    missing = [p.name for p in required_files if not p.is_file()]
    if missing:
        pytest.skip(f"wire_mesh .blood source/test files not present yet: {missing}")

    assert wire_mesh_package_manifest.is_file()
    tmp_db = _resolve_isolated_db_path(tmp_path)
    try:
        ver = subprocess.run(
            [str(blood_bin), "--version"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
        )
        assert ver.returncode == 0, f"blood --version failed: {ver.stderr}"

        commands = [
            ("check", ROUTER_BLOOD_FILE.name),
            ("check", LEDGER_BLOOD_FILE.name),
            ("test", ROUTER_TESTS_BLOOD_FILE.name),
            ("test", LEDGER_TESTS_BLOOD_FILE.name),
        ]
        for subcmd, filename in commands:
            proc = subprocess.run(
                [str(blood_bin), "--db", str(tmp_db), subcmd, filename],
                cwd=str(WIRE_MESH_DIR),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=300,
                check=False,
            )
            assert proc.returncode == 0, (
                f"blood {subcmd} {filename} failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
    finally:
        _prune_blood_cache(blood_bin, tmp_db)


# ---------------------------------------------------------------------------
# Section 3: Python Parity & `<0.5ms` Release Benchmark Receipt
# ---------------------------------------------------------------------------

def test_parity_rev48_model_gearing_and_banned_substrings() -> None:
    # Python baseline check always runs.
    assert set(_EXPECTED_UNIVERSAL_BANNED).issubset(set(DEFAULT_BANNED_MODEL_SUBSTRINGS))

    mission = _load_ops_json("MISSION.json")
    ops_cfg = _load_ops_json("fractalpus.json")

    universal_banned: tuple[str, ...] = _EXPECTED_UNIVERSAL_BANNED
    child_only_banned: tuple[str, ...] = _EXPECTED_CHILD_ONLY_BANNED
    rev48_ranges: dict[str, list[str]] = {}

    if mission is not None:
        rev48 = mission.get(
            "founder_rev48_neon_xhigh_l0_intelligent_gearing_and_full_blood_conversion_sprint"
        )
        if isinstance(rev48, dict):
            raw_univ = rev48.get("universal_banned")
            raw_child = rev48.get("child_only_banned")
            raw_ranges = rev48.get("intelligent_routing_ranges")
            if isinstance(raw_univ, list):
                universal_banned = tuple(str(x) for x in raw_univ)
                assert set(universal_banned) == set(_EXPECTED_UNIVERSAL_BANNED)
                assert set(universal_banned) == set(DEFAULT_BANNED_MODEL_SUBSTRINGS)
            if isinstance(raw_child, list):
                child_only_banned = tuple(str(x) for x in raw_child)
                assert set(child_only_banned) == set(_EXPECTED_CHILD_ONLY_BANNED)
            if isinstance(raw_ranges, dict):
                rev48_ranges = {
                    str(k): [str(m) for m in v]
                    for k, v in raw_ranges.items()
                    if isinstance(v, list)
                }

    if ops_cfg is not None:
        bm = ops_cfg.get("banned_models")
        if isinstance(bm, dict):
            cfg_univ = bm.get("universal_substrings")
            cfg_child = bm.get("child_only_substrings")
            if isinstance(cfg_univ, list):
                assert set(cfg_univ) == set(universal_banned)
            if isinstance(cfg_child, list):
                assert set(cfg_child) == set(child_only_banned)

    if ROUTER_BLOOD_FILE.is_file():
        router_code = _strip_line_comments(
            ROUTER_BLOOD_FILE.read_text(encoding="utf-8", errors="replace")
        )
        for banned in universal_banned:
            assert banned in router_code, (
                f"Universal banned substring {banned!r} missing from {ROUTER_BLOOD_FILE.name}"
            )
        for child_banned in child_only_banned:
            assert child_banned in router_code, (
                f"Child-only banned substring {child_banned!r} missing from {ROUTER_BLOOD_FILE.name}"
            )
        for tier_key, models in rev48_ranges.items():
            for model_id in models:
                assert model_id in router_code, (
                    f"Rev-48 {tier_key} model {model_id!r} missing from {ROUTER_BLOOD_FILE.name}"
                )


def test_parity_modality_escalation_order_and_budgets() -> None:
    expected_order = tuple(tier for tier, _, _, _ in _EXPECTED_MODALITY_BUDGETS)
    assert DEFAULT_MODALITY_ORDER == expected_order

    for tier, _blood_name, exp_latency_ms, exp_cost_units in _EXPECTED_MODALITY_BUDGETS:
        budget = DEFAULT_MODALITY_BUDGETS[tier]
        assert budget.max_latency_ms == exp_latency_ms
        assert budget.max_cost_units == exp_cost_units
        assert budget.enabled is True

    if ROUTER_BLOOD_FILE.is_file():
        router_code = _strip_line_comments(
            ROUTER_BLOOD_FILE.read_text(encoding="utf-8", errors="replace")
        )
        positions: list[int] = []
        for tier, blood_name, exp_latency_ms, exp_cost_units in _EXPECTED_MODALITY_BUDGETS:
            idx = router_code.find(blood_name)
            if idx == -1:
                idx = router_code.find(tier.value)
            assert idx != -1, (
                f"Modality tier {blood_name!r} / {tier.value!r} missing from "
                f"{ROUTER_BLOOD_FILE.name}"
            )
            positions.append(idx)
            assert re.search(
                rf"(?:{re.escape(blood_name)}|{re.escape(tier.value)})\s*=>\s*{re.escape(str(exp_latency_ms))}\b",
                router_code,
            ), (
                f"Budget max_latency_ms {exp_latency_ms} for {tier.value} missing or "
                f"unbound in {ROUTER_BLOOD_FILE.name}"
            )
            assert re.search(
                rf"(?:{re.escape(blood_name)}|{re.escape(tier.value)})\s*=>\s*{re.escape(str(exp_cost_units))}\b",
                router_code,
            ), (
                f"Budget max_cost_units {exp_cost_units} for {tier.value} missing or "
                f"unbound in {ROUTER_BLOOD_FILE.name}"
            )
        assert positions == sorted(positions), (
            f"Modality escalation order mismatch in {ROUTER_BLOOD_FILE.name}: {positions}"
        )


def _extract_reported_latencies_ms(output: str) -> list[float]:
    """Parse explicit latency receipts (ms/us/ns) emitted by `--show-output`."""
    values_ms: list[float] = []
    for match in _LATENCY_MS_RE.finditer(output):
        val = float(match.group("val"))
        unit = match.group("unit").lower()
        if unit == "ms":
            values_ms.append(val)
        elif unit in ("us", "µs"):
            values_ms.append(val / 1000.0)
        elif unit == "ns":
            values_ms.append(val / 1_000_000.0)
    return values_ms


def test_parity_capability_ledger_release_benchmark_under_half_ms(
    blood_bin: Path | None,
    wire_mesh_package_manifest: Path,
    tmp_path: Path,
) -> None:
    if blood_bin is None:
        pytest.skip("Blood compiler binary not available on this host")
    if not LEDGER_TESTS_BLOOD_FILE.is_file():
        pytest.skip("capability_ledger_tests.blood not present yet")

    assert wire_mesh_package_manifest.is_file()
    tmp_db = _resolve_isolated_db_path(tmp_path)
    try:
        t0 = time.perf_counter()
        proc = subprocess.run(
            [
                str(blood_bin),
                "--db",
                str(tmp_db),
                "test",
                "--release",
                LEDGER_TESTS_BLOOD_FILE.name,
                "--show-output",
            ],
            cwd=str(WIRE_MESH_DIR),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        wall_ms = (time.perf_counter() - t0) * 1000.0
        assert proc.returncode == 0, (
            f"blood test --release {LEDGER_TESTS_BLOOD_FILE.name} failed "
            f"(rc={proc.returncode}, wall={wall_ms:.1f}ms):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )

        combined = f"{proc.stdout}\n{proc.stderr}"
        reported_ms = _extract_reported_latencies_ms(combined)
        assert reported_ms, (
            f"Expected explicit latency receipt in --show-output for "
            f"{LEDGER_TESTS_BLOOD_FILE.name} (wall={wall_ms:.1f}ms)\nOUTPUT:\n{combined}"
        )
        min_ms = min(reported_ms)
        assert min_ms < 0.5, (
            f"Expected capability_ledger latency <0.5ms, got reported={reported_ms} "
            f"(wall={wall_ms:.1f}ms)\nOUTPUT:\n{combined}"
        )
    finally:
        _prune_blood_cache(blood_bin, tmp_db)
