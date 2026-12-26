"""Rev 49 Blood-3A: Verification suite for native Blood MAP-Elites (`octopus_brain`).

Covers:
1. Dynamic Blood toolchain discovery (env override, PATH, home, `.ops/fractalpus.json`).
2. Static hazard auditor and self-test:
   - zero `std.Unsafe`
   - zero unseeded maps (`std.Map`, `std.Set`, `std.OrderedMap`, `Map.new`)
   - zero unaudited crypto (`std.crypto.SipKey` allowed for `std.SecureMap`;
     other `std.crypto.*`, `pkg/tls`, `pkg/merkle`, `pkg/jwt`, `pkg/bls`,
     `pkg/kzg`, `pkg/secp256k1` banned)
   - mandatory `std.SecureMap.new` with live randomness in `map_elites.blood`
   - zero `effects.blood` imports
   - `priv fn me_*` prefix hygiene in `map_elites.blood`
   - public hygiene scan via `scripts/check_public_hygiene.py`
3. Live `blood.exe check`, `blood.exe lint`, and `blood.exe test` on a temp
   scratch package containing `map_elites.blood` and `evo_tests.blood`
   (isolated `--db` and `cache prune` in `finally`; never runs `blood doctor`).
4. Live Blood-vs-Python parity test running `me_cli_run_batch` via `blood.exe run`
   against `fractalpus.map_elites.archive.MapElitesArchive` on clamping, 4D cells,
   lower-fitness rejection, higher-fitness displacement, exact `1e-12` tie-break,
   coverage ratio, QD-score, and best candidate.
"""
from __future__ import annotations

from collections.abc import Iterator
import importlib.util
import json
import math
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

import pytest

from fractalpus.map_elites.archive import (
    BehavioralDescriptor,
    EliteEntry,
    MapElitesArchive,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
OCTOPUS_BRAIN_DIR = REPO_ROOT / "fractalpus-native" / "octopus_brain"
MAP_ELITES_BLOOD = OCTOPUS_BRAIN_DIR / "map_elites.blood"
EVO_TESTS_BLOOD = OCTOPUS_BRAIN_DIR / "evo_tests.blood"
HYGIENE_SCRIPT_PATH = REPO_ROOT / "scripts" / "check_public_hygiene.py"

_EXE_SUFFIX = ".exe" if os.name == "nt" else ""
_BLOOD_EXE_NAME = f"blood{_EXE_SUFFIX}"

# Static hazard regexes.
_UNSAFE_RE = re.compile(r"\bstd\.Unsafe\b")
_UNSEEDED_MAP_RE = re.compile(
    r"\b(?:std\.Map|std\.Set|std\.OrderedMap|Map\.new)\b"
)
_SECURE_MAP_RE = re.compile(r"\bstd\.SecureMap\.new\b")
_BANNED_CRYPTO_PKG_RE = re.compile(
    r"\bpkg/(?:tls|merkle|jwt|bls|kzg|secp256k1)\b"
)
_STD_CRYPTO_RE = re.compile(r"\bstd\.crypto(?:\.([A-Za-z_][A-Za-z0-9_]*))?\b")
_EFFECTS_IMPORT_RE = re.compile(r"\beffects\.blood\b")
_PRIV_FN_RE = re.compile(r"\bpriv\s+fn\s+([A-Za-z_][A-Za-z0-9_]*)\b")
_ME_CLI_SIG_RE = re.compile(
    r"\bpub\s+fn\s+me_cli_run_batch\s*\(\s*[A-Za-z_][A-Za-z0-9_]*\s*:\s*([^,\)]+)"
)


# ---------------------------------------------------------------------------
# Helpers: Hygiene Loader, Comment Stripping, Blood Discovery
# ---------------------------------------------------------------------------


def _load_hygiene_scan_file_text() -> Any:
    """Dynamically load `scan_file_text` from `scripts/check_public_hygiene.py`."""
    spec = importlib.util.spec_from_file_location(
        "_blood_3a_check_public_hygiene",
        str(HYGIENE_SCRIPT_PATH),
    )
    if spec is None or spec.loader is None:
        raise RuntimeError(f"Unable to load hygiene scanner from {HYGIENE_SCRIPT_PATH}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_blood_3a_check_public_hygiene"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_blood_3a_check_public_hygiene", None)
        raise
    return mod.scan_file_text


def _strip_comments(source: str) -> str:
    """Strip `//...` and `/*...*/` comments while preserving string literals."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_str = False
    escaped = False
    in_line_comment = False
    in_block_comment = False

    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""

        if in_line_comment:
            if ch == "\n":
                in_line_comment = False
                out.append("\n")
            i += 1
            continue

        if in_block_comment:
            if ch == "*" and nxt == "/":
                in_block_comment = False
                i += 2
                continue
            if ch == "\n":
                out.append("\n")
            i += 1
            continue

        if in_str:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_str = False
            i += 1
            continue

        if ch == '"':
            in_str = True
            out.append(ch)
            i += 1
            continue
        if ch == "/" and nxt == "/":
            in_line_comment = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block_comment = True
            i += 2
            continue

        out.append(ch)
        i += 1

    return "".join(out)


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
    """Return `<repo_root>/.ops/fractalpus.json` and worktree common-dir fallback."""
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
    """Dynamically locate `blood.exe` using documented priority order."""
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


def _prune_blood_cache(blood_exe: Path, tmp_db: Path) -> None:
    """Surface cleanup failures before the scratch database is removed."""
    subprocess.run(
        [str(blood_exe), "cache", "prune", "--db", str(tmp_db)],
        timeout=120,
        check=True,
    )


def audit_octopus_brain_evo_hazards(
    map_elites_path: Path,
    evo_tests_path: Path,
) -> list[str]:
    """Audit `map_elites.blood` and `evo_tests.blood` for static safety invariants."""
    violations: list[str] = []

    for path in (map_elites_path, evo_tests_path):
        if not path.is_file():
            violations.append(f"Missing required Blood source file: {path}")
            continue

        code = _strip_comments(path.read_text(encoding="utf-8", errors="replace"))
        label = path.name

        if _UNSAFE_RE.search(code):
            violations.append(f"{label}: forbidden 'std.Unsafe' reference")

        if _UNSEEDED_MAP_RE.search(code):
            violations.append(
                f"{label}: forbidden unseeded map (std.Map/std.Set/std.OrderedMap/Map.new)"
            )

        for match in _BANNED_CRYPTO_PKG_RE.finditer(code):
            violations.append(f"{label}: forbidden unaudited crypto package '{match.group(0)}'")

        for match in _STD_CRYPTO_RE.finditer(code):
            member = match.group(1)
            if member != "SipKey":
                violations.append(
                    f"{label}: forbidden unaudited crypto reference '{match.group(0)}' "
                    "(only std.crypto.SipKey is allowed for std.SecureMap)"
                )

        if _EFFECTS_IMPORT_RE.search(code):
            violations.append(f"{label}: forbidden 'effects.blood' import/reference")

        if path == map_elites_path:
            if not _SECURE_MAP_RE.search(code):
                violations.append(
                    f"{label}: missing mandatory 'std.SecureMap.new' usage"
                )
            if "Random.Fixed" in code or "SecureMap.with_key" in code:
                violations.append(f"{label}: archive keys must use live randomness")
            for fn_match in _PRIV_FN_RE.finditer(code):
                fn_name = fn_match.group(1)
                if not fn_name.startswith("me_"):
                    violations.append(
                        f"{label}: private helper 'priv fn {fn_name}' must be prefixed 'me_'"
                    )

    return violations


def _write_scratch_package(
    pkg_dir: Path,
    *,
    entry: str | None = None,
    caps: list[str] | None = None,
) -> None:
    """Create a standalone scratch `package.blood` for `fractalpus_octopus_brain`."""
    pkg_dir.mkdir(parents=True, exist_ok=True)
    lines = [
        "Package {",
        '    name: "fractalpus_octopus_brain"',
        '    version: "0.1.0"',
    ]
    if entry is not None:
        lines.append(f'    entry: "{entry}"')
    if caps is not None:
        caps_str = ", ".join(caps)
        lines.append(f"    caps: [{caps_str}]")
    lines.append("    test_caps: [.Scheduler, .Random]")
    lines.append("}")
    (pkg_dir / "package.blood").write_text("\n".join(lines) + "\n", encoding="utf-8")


def _blood_str_literal(value: str) -> str:
    """Escape a Python string as a Blood double-quoted string literal."""
    return json.dumps(value, ensure_ascii=True)


# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


@pytest.fixture
def blood_bin() -> Path | None:
    """Return discovered `blood.exe` path or None if unavailable on this host."""
    return discover_blood_binary(REPO_ROOT)


@pytest.fixture
def scratch_db(tmp_path: Path) -> Iterator[Path]:
    """Each scratch package needs its own Blood database."""
    root = Path(os.environ.get("BLOOD_DB") or tmp_path)
    root.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory(dir=root, prefix="evo-") as directory:
        yield Path(directory)


# ---------------------------------------------------------------------------
# Section 1: Discovery & Static Hazard Auditor Self-Tests (ALWAYS RUN)
# ---------------------------------------------------------------------------


def test_blood_toolchain_discovery_priority_and_hygiene(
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

    monkeypatch.setenv("FRACTALPUS_BLOOD_BIN", str(tmp_path / "missing_blood"))
    monkeypatch.setattr(shutil, "which", lambda _name: None)
    monkeypatch.setattr(Path, "home", lambda: tmp_path / "empty_home")
    monkeypatch.delenv("LOCALAPPDATA", raising=False)

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True)
    runtime_dir = tmp_path / "runtime_root"
    target_bin = runtime_dir / "research" / "blood" / "l2_b" / "bin" / "bin" / _BLOOD_EXE_NAME
    target_bin.parent.mkdir(parents=True)
    target_bin.write_bytes(b"placeholder")
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"paths": {"ops_runtime_dir": str(runtime_dir)}}),
        encoding="utf-8",
    )
    assert discover_blood_binary(tmp_path) == target_bin

    # Self-check public hygiene on this test file.
    scan_file_text = _load_hygiene_scan_file_text()
    this_file = Path(__file__).resolve()
    rel = this_file.relative_to(REPO_ROOT).as_posix()
    findings = scan_file_text(rel, this_file.read_text(encoding="utf-8"))
    assert findings == [], f"Public hygiene violations in {rel}: {findings}"


def test_static_hazard_auditor_allows_random_maps_and_catches_violations(
    tmp_path: Path,
) -> None:
    clean_map = tmp_path / "map_elites.blood"
    clean_tests = tmp_path / "evo_tests.blood"
    clean_map.write_text(
        "namespace fractalpus_octopus_brain\n"
        "// std.Unsafe, std.Map, pkg/tls, std.crypto.sha256 forbidden\n"
        "/* effects.blood must not be imported */\n"
        "priv fn me_new_map() -> std.SecureMap<str, str> needs { std.sys.Random } fails { std.sys.IoError } {\n"
        "    std.SecureMap.new<str, str>()?\n"
        "}\n",
        encoding="utf-8",
    )
    clean_tests.write_text(
        "namespace fractalpus_octopus_brain\n"
        "test fn test_ok() { }\n",
        encoding="utf-8",
    )
    assert audit_octopus_brain_evo_hazards(clean_map, clean_tests) == []

    dirty_map = tmp_path / "dirty_map_elites.blood"
    dirty_tests = tmp_path / "dirty_evo_tests.blood"
    dirty_map.write_text(
        "namespace fractalpus_octopus_brain\n"
        "import effects.blood\n"
        "priv fn bad_helper() {\n"
        "    let _ = std.Unsafe\n"
        "    let _ = std.Map.new()\n"
        "    let _ = std.Set.new()\n"
        "    let _ = std.OrderedMap.new()\n"
        "    let _ = std.SecureMap.with_key(key)\n"
        "    let _ = Map.new()\n"
        "    let _ = std.crypto.sha256\n"
        "    let _ = pkg/tls\n"
        "    let _ = pkg/merkle\n"
        "    let _ = pkg/jwt\n"
        "    let _ = pkg/bls\n"
        "    let _ = pkg/kzg\n"
        "    let _ = pkg/secp256k1\n"
        "}\n",
        encoding="utf-8",
    )
    dirty_tests.write_text("namespace fractalpus_octopus_brain\n", encoding="utf-8")
    violations = audit_octopus_brain_evo_hazards(dirty_map, dirty_tests)
    joined = "\n".join(violations)
    assert "std.Unsafe" in joined
    assert "unseeded map" in joined
    assert "effects.blood" in joined
    assert "std.crypto.sha256" in joined
    for pkg in ("pkg/tls", "pkg/merkle", "pkg/jwt", "pkg/bls", "pkg/kzg", "pkg/secp256k1"):
        assert pkg in joined
    assert "std.SecureMap" in joined
    assert "live randomness" in joined
    assert "bad_helper" in joined


# ---------------------------------------------------------------------------
# Section 2: Static Hazard & Public Hygiene Gate on Real `.blood` Sources
# ---------------------------------------------------------------------------


def test_static_hazard_and_hygiene_on_real_map_elites_blood() -> None:
    if not MAP_ELITES_BLOOD.is_file() or not EVO_TESTS_BLOOD.is_file():
        pytest.skip("fractalpus-native/octopus_brain/{map_elites,evo_tests}.blood not yet present")

    violations = audit_octopus_brain_evo_hazards(MAP_ELITES_BLOOD, EVO_TESTS_BLOOD)
    assert violations == [], "Static hazard violations:\n" + "\n".join(violations)

    scan_file_text = _load_hygiene_scan_file_text()
    hygiene_findings: list[dict[str, Any]] = []
    for path in (MAP_ELITES_BLOOD, EVO_TESTS_BLOOD):
        rel = path.relative_to(REPO_ROOT).as_posix()
        text = path.read_text(encoding="utf-8", errors="replace")
        hygiene_findings.extend(scan_file_text(rel, text))
    assert hygiene_findings == [], f"Public hygiene violations: {hygiene_findings}"


# ---------------------------------------------------------------------------
# Section 3: Live `blood.exe check` / `lint` / `test` Gate
# ---------------------------------------------------------------------------


def test_blood_live_check_lint_and_test(
    blood_bin: Path | None, tmp_path: Path, scratch_db: Path
) -> None:
    if blood_bin is None:
        pytest.skip("Blood compiler binary not available on this host")
    if not MAP_ELITES_BLOOD.is_file() or not EVO_TESTS_BLOOD.is_file():
        pytest.skip("fractalpus-native/octopus_brain/{map_elites,evo_tests}.blood not yet present")

    scratch_pkg = tmp_path / "scratch_pkg"
    _write_scratch_package(scratch_pkg, caps=[".Random"])
    shutil.copy2(MAP_ELITES_BLOOD, scratch_pkg / "map_elites.blood")
    shutil.copy2(EVO_TESTS_BLOOD, scratch_pkg / "evo_tests.blood")

    try:
        for subcmd in ("check", "lint", "test"):
            proc = subprocess.run(
                [str(blood_bin), subcmd, "--db", str(scratch_db)],
                cwd=str(scratch_pkg),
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
        _prune_blood_cache(blood_bin, scratch_db)


# ---------------------------------------------------------------------------
# Section 4: Live Blood-vs-Python Parity Test (`me_cli_run_batch`)
# ---------------------------------------------------------------------------


def _build_parity_batch() -> list[dict[str, Any]]:
    """Deterministic batch exercising clamping, 4D cells, rejection, displacement,
    and exact `1e-12` tie-break."""
    return [
        # 1. Clamping below 0.0 -> (0,0,0,0) in 4x4x4x4
        {
            "candidate_id": "clamp-low",
            "payload_ref": "artifacts/clamp-low.json",
            "fitness": 0.40,
            "speed": -0.5,
            "cost": 0.0,
            "simplicity": -2.0,
            "generality": 0.05,
            "parent_id": "",
            "generation": 0,
            "mutation_operator": "seed",
        },
        # 2. Clamping above 1.0 -> (3,3,3,3) in 4x4x4x4
        {
            "candidate_id": "clamp-high",
            "payload_ref": "artifacts/clamp-high.json",
            "fitness": 0.91,
            "speed": 1.8,
            "cost": 1.0,
            "simplicity": 0.999,
            "generality": 42.0,
            "parent_id": "",
            "generation": 0,
            "mutation_operator": "seed",
        },
        # 3. Distinct mid niche -> (2,1,3,2) in 4x4x4x4
        {
            "candidate_id": "mid-base",
            "payload_ref": "artifacts/mid-base.json",
            "fitness": 0.70,
            "speed": 0.55,
            "cost": 0.30,
            "simplicity": 0.80,
            "generality": 0.60,
            "parent_id": "",
            "generation": 0,
            "mutation_operator": "seed",
        },
        # 4. Lower fitness in (2,1,3,2) -> MUST be rejected
        {
            "candidate_id": "mid-low",
            "payload_ref": "artifacts/mid-low.json",
            "fitness": 0.65,
            "speed": 0.56,
            "cost": 0.31,
            "simplicity": 0.81,
            "generality": 0.61,
            "parent_id": "mid-base",
            "generation": 1,
            "mutation_operator": "mutate",
        },
        # 5. Higher fitness in (2,1,3,2) -> MUST displace mid-base
        {
            "candidate_id": "mid-hi",
            "payload_ref": "artifacts/mid-hi.json",
            "fitness": 0.85,
            "speed": 0.57,
            "cost": 0.32,
            "simplicity": 0.82,
            "generality": 0.62,
            "parent_id": "mid-base",
            "generation": 1,
            "mutation_operator": "mutate",
        },
        # 6. Exact tie (within 1e-12) with higher generation -> MUST displace mid-hi
        {
            "candidate_id": "mid-tie-win",
            "payload_ref": "artifacts/mid-tie-win.json",
            "fitness": 0.85 + 5e-13,
            "speed": 0.57,
            "cost": 0.32,
            "simplicity": 0.82,
            "generality": 0.62,
            "parent_id": "mid-hi",
            "generation": 2,
            "mutation_operator": "tie_probe",
        },
        # 7. Exact tie (within 1e-12) with LOWER generation -> MUST be rejected
        {
            "candidate_id": "mid-tie-lose",
            "payload_ref": "artifacts/mid-tie-lose.json",
            "fitness": 0.85 + 9e-13,
            "speed": 0.57,
            "cost": 0.32,
            "simplicity": 0.82,
            "generality": 0.62,
            "parent_id": "mid-hi",
            "generation": 1,
            "mutation_operator": "tie_probe",
        },
        # 8. Fourth distinct niche -> (3,0,2,1) in 4x4x4x4
        {
            "candidate_id": "fast-expensive",
            "payload_ref": "artifacts/fast-expensive.json",
            "fitness": 0.78,
            "speed": 0.90,
            "cost": 0.10,
            "simplicity": 0.55,
            "generality": 0.30,
            "parent_id": "clamp-low",
            "generation": 1,
            "mutation_operator": "crossover",
        },
    ]


def _make_harness_source(
    jsonl_lines: list[str],
    bins: int,
    strategy: str,
    seed: int,
    *,
    use_vec: bool,
) -> str:
    escaped_lines = [_blood_str_literal(line) for line in jsonl_lines]
    if use_vec:
        lines_init = (
            "    let lines: Vec<str> = [\n"
            + ",\n".join(f"        {lit}" for lit in escaped_lines)
            + "\n    ]\n"
        )
    else:
        lines_init = (
            "    let lines: [str] = [\n"
            + ",\n".join(f"        {lit}" for lit in escaped_lines)
            + "\n    ]\n"
        )
    return (
        "namespace fractalpus_octopus_brain\n\n"
        "pub fn main() -> u8 {\n"
        "    provide { std.sys.Host } { run_parity() }\n"
        "}\n\n"
        "priv fn run_parity() -> u8 needs { std.sys.Stdio, std.sys.Random } {\n"
        f"{lines_init}"
        f"    let out_json = me_cli_run_batch(lines, {bins}u64, {_blood_str_literal(strategy)}, {seed}u64) catch {{\n"
        "        std.sys.IoError { .. } => return 1u8,\n"
        "    }\n"
        "    let out = std.bytes.Bytes.with_capacity(out_json.len() + 1u64)\n"
        "    out.push_str(out_json)\n"
        "    out.push_byte(10u8)\n"
        "    match try std.sys.Stdio.write_out(out.view_of()) {\n"
        "        .Ok(_) => 0u8,\n"
        "        .Err(_) => 1u8,\n"
        "    }\n"
        "}\n"
    )


def test_blood_vs_python_map_elites_parity(
    blood_bin: Path | None, tmp_path: Path, scratch_db: Path
) -> None:
    if blood_bin is None:
        pytest.skip("Blood compiler binary not available on this host")
    if not MAP_ELITES_BLOOD.is_file():
        pytest.skip("fractalpus-native/octopus_brain/map_elites.blood not yet present")

    bins = 4
    strategy = "curiosity"
    seed = 42
    batch = _build_parity_batch()
    jsonl_lines = [json.dumps(item, separators=(",", ":")) for item in batch]

    # Reference Python execution
    py_archive = MapElitesArchive(bins=(bins, bins, bins, bins))
    for item in batch:
        parent = item["parent_id"] if item["parent_id"] else None
        entry = EliteEntry(
            candidate_id=item["candidate_id"],
            payload_ref=item["payload_ref"],
            fitness=item["fitness"],
            descriptor=BehavioralDescriptor(
                speed=item["speed"],
                cost=item["cost"],
                simplicity=item["simplicity"],
                generality=item["generality"],
            ),
            parent_id=parent,
            generation=item["generation"],
            mutation_operator=item["mutation_operator"],
        )
        py_archive.insert(entry)
    py_metrics = py_archive.coverage_metrics()
    py_top = py_archive.top_elites(limit=1)
    assert py_top, "Python archive should contain at least one elite"
    py_best = py_top[0]

    # Detect whether me_cli_run_batch takes Vec<str> or [str]
    map_src = _strip_comments(MAP_ELITES_BLOOD.read_text(encoding="utf-8", errors="replace"))
    sig_match = _ME_CLI_SIG_RE.search(map_src)
    assert sig_match is not None, "Could not find `pub fn me_cli_run_batch` in map_elites.blood"
    param_type = sig_match.group(1).strip()
    use_vec = "Vec" in param_type

    scratch_pkg = tmp_path / "parity_pkg"
    _write_scratch_package(
        scratch_pkg,
        entry="fractalpus_octopus_brain.main",
        caps=[".Stdio", ".Random"],
    )
    shutil.copy2(MAP_ELITES_BLOOD, scratch_pkg / "map_elites.blood")
    (scratch_pkg / "main.blood").write_text(
        _make_harness_source(jsonl_lines, bins, strategy, seed, use_vec=use_vec),
        encoding="utf-8",
    )

    try:
        proc = subprocess.run(
            [str(blood_bin), "run", "--db", str(scratch_db)],
            cwd=str(scratch_pkg),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=300,
            check=False,
        )
        assert proc.returncode == 0, (
            f"blood run parity harness failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        raw_out = proc.stdout.strip()
        assert raw_out, f"Empty stdout from Blood parity harness (stderr={proc.stderr!r})"
        batch_out = json.loads(raw_out)
    finally:
        _prune_blood_cache(blood_bin, scratch_db)

    assert batch_out["schema_version"] == "fractalpus.map_elites.batch.v1"
    assert batch_out["strategy"] == strategy
    assert batch_out["seed"] == seed
    assert batch_out["parse_errors"] == 0
    assert batch_out["accepted_count"] == 6
    assert batch_out["rejected_count"] == 2
    assert isinstance(batch_out["selected_parent_id"], str)

    blood_out = batch_out["archive"]
    assert blood_out["schema_version"] == "fractalpus.map_elites.archive.v1"
    assert blood_out["bins"] == [bins, bins, bins, bins]

    # Exact behavioral & numerical parity checks
    assert blood_out["filled_cells"] == py_metrics.filled_cells == 4
    assert blood_out["total_cells"] == py_metrics.total_cells == bins**4
    assert math.isclose(
        float(blood_out["coverage_ratio"]),
        py_metrics.coverage_ratio,
        rel_tol=1e-9,
        abs_tol=1e-12,
    )
    assert math.isclose(
        float(blood_out["qd_score"]),
        py_metrics.qd_score,
        rel_tol=1e-9,
        abs_tol=1e-11,
    )
    assert py_metrics.max_fitness is not None
    assert math.isclose(
        float(blood_out["max_fitness"]),
        py_metrics.max_fitness,
        rel_tol=1e-9,
        abs_tol=1e-11,
    )
    assert blood_out["best_candidate_id"] == py_best.candidate_id == "clamp-high"
    assert blood_out["total_insertions"] == py_metrics.total_insertions == len(batch)
    assert blood_out["total_displacements"] == py_metrics.total_displacements == 6

    # Verify winning cell elites match Python cell-by-cell (sorted by cell_key)
    blood_cells = blood_out["cells"]
    assert isinstance(blood_cells, list)
    blood_cell_keys = [item["cell_key"] for item in blood_cells]
    assert blood_cell_keys == sorted(blood_cell_keys)
    blood_by_key = {item["cell_key"]: item for item in blood_cells}
    py_by_key = {
        ",".join(str(c) for c in coord): entry
        for coord, entry in py_archive.cells.items()
    }
    assert len(blood_by_key) == len(py_by_key)
    for k in blood_by_key:
        assert k in py_by_key
    for cell_key, py_entry in py_by_key.items():
        b_item = blood_by_key[cell_key]
        assert b_item["candidate_id"] == py_entry.candidate_id
        assert b_item["payload_ref"] == py_entry.payload_ref
        assert b_item["generation"] == py_entry.generation
        assert b_item["mutation_operator"] == py_entry.mutation_operator
        assert math.isclose(
            float(b_item["fitness"]),
            py_entry.fitness,
            rel_tol=1e-9,
            abs_tol=1e-11,
        )
