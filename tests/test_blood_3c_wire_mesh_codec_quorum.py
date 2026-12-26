"""Blood 3C / L2-A / L3-2: Verification suite for native Blood wire_mesh codec & quorum.

Covers:
1. Dynamic Blood v0.0.23 toolchain discovery and public hygiene self-check.
2. Static hazard guard verification (zero std.Unsafe, zero unaudited crypto/TLS,
   zero bsqlite/.Db capability, mandatory std.SecureMap, zero unseeded Map/OrderedMap)
   and public hygiene scan on fractalpus-native/wire_mesh/**/*.blood.
3. Native Blood `check`, `lint`, and `test` gate (with `--db <tmp_db>` and cache prune).
4. Real Python <-> Blood parity tests via a temporary Blood CLI harness invoking
   the real exported `fwp3_codec` and `quorum_policy` functions:
   - !FWP3 encode/decode/validate & FWP3_HEADER_RE parity
   - !FWP3 fail-closed rejection (syntax, zero-width steganography, policy evasion,
     duplicate JSON keys, opaque base64/hex covert blobs)
   - `make_federated_entity_id` valid & invalid parity
   - `canonical_model_family` normalization parity
   - `evaluate_quorum` vs `QuorumBallot.tally()` parity (consensus, tie, insufficient
     voters, homogeneous model rejection, duplicate voter_id Sybil rejection)
   - Blood weighted votes & Byzantine fault tolerance (BFT) mode.
"""
from __future__ import annotations

import importlib.util
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
from typing import Any, Iterator
import zlib

import pytest

from blood_3c_toolchain import prune_blood_cache, resolve_isolated_db_path, run_blood

from fractalpus.quorum_policy import (
    BallotOutcome,
    QuorumBallot,
    Vote,
    _canonical_model_family,
)
from fractalpus.wire_protocol import (
    EvidenceGraph,
    FWP3_HEADER_RE,
    WireProtocolError,
    ZERO_WIDTH_RE,
    _CANONICAL_DIGEST_KEYS,
    _POLICY_EVASION_PATTERNS,
    decode_delta_ref,
    encode_delta_ref,
    make_federated_entity_id,
    validate_wire_message,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
WIRE_MESH_DIR = REPO_ROOT / "fractalpus-native" / "wire_mesh"
HYGIENE_SCRIPT_PATH = REPO_ROOT / "scripts" / "check_public_hygiene.py"

_EXE_SUFFIX = ".exe" if os.name == "nt" else ""
_BLOOD_EXE_NAME = f"blood{_EXE_SUFFIX}"

# Precompiled regexes for the static hazard auditor.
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

_VALID_SHA256 = "a" * 64


# ---------------------------------------------------------------------------
# Helpers: Dynamic Hygiene Loader & Blood Toolchain Discovery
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


def audit_wire_mesh_hazards(
    pkg_dir: Path, *, require_secure_map: bool = True
) -> list[str]:
    """Audit a Blood `wire_mesh` package directory for forbidden hazard patterns."""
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
        if require_secure_map:
            violations.append(f"No .blood source files found under {pkg_dir}")
        return violations

    found_secure_map = False
    for bfile in source_files:
        rel = bfile.relative_to(pkg_dir).as_posix()
        code = _strip_line_comments(bfile.read_text(encoding="utf-8", errors="replace"))
        is_test = _is_test_blood_file(rel, bfile)

        if _BSQLITE_RE.search(code):
            violations.append(f"{rel}: forbidden 'pkg/bsqlite' or 'bsqlite' reference")
        if _UNSAFE_RE.search(code):
            violations.append(f"{rel}: forbidden 'std.Unsafe' reference")
        for match in _UNAUDITED_CRYPTO_TLS_RE.finditer(code):
            violations.append(
                f"{rel}: forbidden unaudited crypto/TLS reference '{match.group(0)}'"
            )
        if _DB_CAP_RE.search(code):
            violations.append(f"{rel}: forbidden '.Db' capability reference")

        if not is_test:
            if _SECURE_MAP_RE.search(code):
                found_secure_map = True
            if _UNSEEDED_MAP_RE.search(code):
                violations.append(
                    f"{rel}: forbidden unseeded Map/OrderedMap/Map.new in non-test code"
                )

    if require_secure_map and not found_secure_map:
        violations.append(
            "Missing required std.SecureMap usage in non-test .blood files"
        )

    return violations


def _wire_mesh_sources_present() -> bool:
    return (
        (WIRE_MESH_DIR / "fwp3_codec.blood").is_file()
        and (WIRE_MESH_DIR / "quorum_policy.blood").is_file()
    )


# ---------------------------------------------------------------------------
# Temporary Blood CLI Parity Harness
# ---------------------------------------------------------------------------

_PARITY_HARNESS_MAIN_BLOOD = r'''namespace wire_mesh

priv fn write_line(s: str) needs { std.sys.Stdio } {
    let out = std.bytes.Bytes.with_capacity(s.len() + 1u64)
    out.push_str(s)
    out.push_byte(10u8)
    match try std.sys.Stdio.write_out(out.view_of()) {
        .Ok(_) => (),
        .Err(_) => std.sys.Stdio.eprintln("stdout write failed"),
    }
}

priv fn escape_json_str(s: str) -> str {
    let out = std.bytes.Bytes.with_capacity(s.len() + 2u64)
    out.push_byte(34u8)
    for i in 0u64..s.len() {
        let b = s.byte(i)
        if b == 34u8 {
            out.push_str("\\\"")
        } else if b == 92u8 {
            out.push_str("\\\\")
        } else if b == 10u8 {
            out.push_str("\\n")
        } else if b == 13u8 {
            out.push_str("\\r")
        } else if b == 9u8 {
            out.push_str("\\t")
        } else {
            out.push_byte(b)
        }
    }
    out.push_byte(34u8)
    out.to_str() ?? "\"\""
}

priv fn read_all_stdin() -> str needs { std.sys.Stdio } {
    let buf = std.bytes.Bytes.new()
    loop {
        let chunk = std.bytes.Bytes.new()
        let n_opt: Option<u64> = try std.sys.Stdio.read_in(mut chunk)
        let n = match n_opt {
            .Some(v) => v,
            .None => break,
        }
        if n == 0u64 {
            break
        }
        buf.push_bytes(chunk.view_of())
    }
    buf.to_str() ?? ""
}

priv fn outcome_str(o: wire_mesh.quorum_policy.BallotOutcome) -> str {
    match o {
        .Consensus => "CONSENSUS",
        .Escalate => "ESCALATE",
    }
}

priv fn quorum_err_str(e: wire_mesh.quorum_policy.QuorumError) -> str {
    match e {
        .InvalidConfig => "InvalidConfig",
        .InvalidVote => "InvalidVote",
        .DuplicateVoter => "DuplicateVoter",
        .RandomSourceError => "RandomSourceError",
    }
}

priv fn run_encode_fwp3(args: Vec<str>) -> u8 needs { std.sys.Random, std.sys.Stdio } {
    if args.len() < 4u64 {
        write_line("{\"ok\":false,\"error\":\"usage: encode_fwp3 op entity_id delta_seq [payload_json]\"}")
        return 2u8
    }
    let op = args[1u64].clone()
    let entity_id = args[2u64].clone()
    let delta_seq: u64 = std.num.parse_u64(args[3u64]) catch {
        _ => {
            write_line("{\"ok\":false,\"error\":\"invalid_delta_seq\"}")
            return 1u8
        },
    }
    let payload_opt: Option<str> = if args.len() >= 5u64 {
        .Some(args[4u64].clone())
    } else {
        .None
    }
    let frame = wire_mesh.fwp3_codec.Fwp3Frame {
        op: move op,
        entity_id: move entity_id,
        delta_seq: delta_seq,
        payload_json: move payload_opt,
    }
    match try wire_mesh.fwp3_codec.encode_fwp3(frame) {
        .Ok(raw) => {
            let escaped = escape_json_str(raw)
            write_line("{\"ok\":true,\"frame\":${escaped}}")
            0u8
        },
        .Err(_) => {
            write_line("{\"ok\":false,\"error\":\"encode_fwp3_failed\"}")
            1u8
        },
    }
}

priv fn run_decode_fwp3() -> u8 needs { std.sys.Random, std.sys.Stdio } {
    let raw = read_all_stdin()
    match try wire_mesh.fwp3_codec.decode_fwp3(raw) {
        .Ok(frame) => {
            let op_j = escape_json_str(frame.op)
            let eid_j = escape_json_str(frame.entity_id)
            let p_str = match frame.payload_json {
                .Some(p) => p,
                .None => "".clone(),
            }
            let p_j = escape_json_str(p_str)
            let seq = frame.delta_seq
            write_line("{\"ok\":true,\"op\":${op_j},\"entity_id\":${eid_j},\"delta_seq\":${seq},\"payload_json\":${p_j}}")
            0u8
        },
        .Err(_) => {
            write_line("{\"ok\":false,\"error\":\"decode_fwp3_failed\"}")
            1u8
        },
    }
}

priv fn run_validate_fwp3() -> u8 needs { std.sys.Random, std.sys.Stdio } {
    let raw = read_all_stdin()
    if wire_mesh.fwp3_codec.validate_fwp3(raw) {
        write_line("{\"valid\":true}")
    } else {
        write_line("{\"valid\":false}")
    }
    0u8
}

priv fn run_make_federated_entity_id() -> u8 needs { std.sys.Stdio } {
    let raw = read_all_stdin()
    let parts = raw.split("\n")
    if parts.len() < 2u64 {
        write_line("{\"ok\":false,\"error\":\"expected repo_id and topic separated by newline\"}")
        return 2u8
    }
    let repo_id = parts[0u64].clone()
    let topic = parts[1u64].clone()
    match try wire_mesh.fwp3_codec.make_federated_entity_id(repo_id, topic) {
        .Ok(eid) => {
            let eid_j = escape_json_str(eid)
            write_line("{\"ok\":true,\"entity_id\":${eid_j}}")
            0u8
        },
        .Err(_) => {
            write_line("{\"ok\":false,\"error\":\"invalid_federated_entity_id\"}")
            1u8
        },
    }
}

priv fn run_canonical_model_family(args: Vec<str>) -> u8 needs { std.sys.Stdio } {
    if args.len() < 2u64 {
        write_line("{\"ok\":false,\"error\":\"usage: canonical_model_family raw\"}")
        return 2u8
    }
    let fam = wire_mesh.quorum_policy.canonical_model_family(args[1u64].clone())
    let fam_j = escape_json_str(fam)
    write_line("{\"ok\":true,\"family\":${fam_j}}")
    0u8
}

priv fn parse_f64_simple(s: str) -> Option<f64> {
    let t = s.trim()
    if t.is_empty() {
        return .None
    }
    let parts = t.split(".")
    if parts.len() == 1u64 {
        let whole: u64 = std.num.parse_u64(parts[0u64]) catch { _ => return .None }
        return .Some(whole.to_f64())
    }
    if parts.len() == 2u64 {
        let whole: u64 = std.num.parse_u64(parts[0u64]) catch { _ => return .None }
        let frac_s = parts[1u64]
        let frac_u: u64 = std.num.parse_u64(frac_s) catch { _ => return .None }
        let denom: f64 = 1.0
        for _ in 0u64..frac_s.len() {
            denom = denom * 10.0
        }
        return .Some(whole.to_f64() + frac_u.to_f64() / denom)
    }
    .None
}

priv fn run_evaluate_quorum() -> u8 needs { std.sys.Random, std.sys.Stdio } {
    let raw = read_all_stdin()
    let lines = raw.split("\n")
    if lines.is_empty() {
        write_line("{\"ok\":false,\"error\":\"empty_input\"}")
        return 2u8
    }
    let cfg_parts = lines[0u64].trim().split("|")
    if cfg_parts.len() < 4u64 {
        write_line("{\"ok\":false,\"error\":\"invalid_config_line\"}")
        return 2u8
    }
    let min_voters: u64 = std.num.parse_u64(cfg_parts[0u64].trim()) catch {
        _ => {
            write_line("{\"ok\":false,\"error\":\"invalid_min_voters\"}")
            return 2u8
        },
    }
    let require_diverse: bool = cfg_parts[1u64].trim() == "true"
    let quorum_ratio: f64 = match parse_f64_simple(cfg_parts[2u64].trim()) {
        .Some(v) => v,
        .None => {
            write_line("{\"ok\":false,\"error\":\"invalid_quorum_ratio\"}")
            return 2u8
        },
    }
    let bft_mode: bool = cfg_parts[3u64].trim() == "true"

    let votes: Vec<wire_mesh.quorum_policy.WeightedVote> = []
    for i in 1u64..lines.len() {
        let line = lines[i].trim()
        if line.is_empty() {
            continue
        }
        let vp = line.split("|")
        if vp.len() < 4u64 {
            write_line("{\"ok\":false,\"error\":\"invalid_vote_line\"}")
            return 2u8
        }
        let weight: f64 = match parse_f64_simple(vp[3u64]) {
            .Some(w) => w,
            .None => {
                write_line("{\"ok\":false,\"error\":\"invalid_weight\"}")
                return 2u8
            },
        }
        let rationale = if vp.len() >= 5u64 { vp[4u64].clone() } else { "".clone() }
        votes.push(wire_mesh.quorum_policy.WeightedVote {
            voter_id: vp[0u64].clone(),
            model_family: vp[1u64].clone(),
            choice: vp[2u64].clone(),
            weight: weight,
            rationale: move rationale,
        })
    }

    let cfg = wire_mesh.quorum_policy.QuorumConfig {
        min_voters: min_voters,
        require_diverse_models: require_diverse,
        quorum_ratio: quorum_ratio,
        byzantine_fault_tolerance: bft_mode,
    }
    match try wire_mesh.quorum_policy.evaluate_quorum(votes.view_of(), cfg) {
        .Ok(res) => {
            let out_j = escape_json_str(outcome_str(res.outcome))
            let reason_j = escape_json_str(res.reason)
            let winner_j = match res.winner {
                .Some(w) => escape_json_str(w),
                .None => "null".clone(),
            }
            write_line("{\"ok\":true,\"outcome\":${out_j},\"winner\":${winner_j},\"reason\":${reason_j}}")
            0u8
        },
        .Err(e) => {
            let err_j = escape_json_str(quorum_err_str(e))
            write_line("{\"ok\":false,\"error\":${err_j}}")
            1u8
        },
    }
}

pub fn main() -> u8 needs { std.sys.Env, std.sys.Random, std.sys.Stdio } {
    let args = std.os.args()
    if args.is_empty() {
        write_line("{\"ok\":false,\"error\":\"missing_command\"}")
        return 2u8
    }
    let cmd = args[0u64]
    if cmd == "encode_fwp3" {
        run_encode_fwp3(args)
    } else if cmd == "decode_fwp3" {
        run_decode_fwp3()
    } else if cmd == "validate_fwp3" {
        run_validate_fwp3()
    } else if cmd == "make_federated_entity_id" {
        run_make_federated_entity_id()
    } else if cmd == "canonical_model_family" {
        run_canonical_model_family(args)
    } else if cmd == "evaluate_quorum" {
        run_evaluate_quorum()
    } else {
        write_line("{\"ok\":false,\"error\":\"unknown_command\"}")
        2u8
    }
}
'''


def _run_harness(
    exe: Path, args: list[str], *, stdin_data: str | None = None
) -> dict[str, Any]:
    proc = subprocess.run(
        [str(exe), *args],
        input=stdin_data,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )
    raw = proc.stdout.strip()
    assert raw, (
        f"Harness {args} produced empty stdout (rc={proc.returncode}, stderr={proc.stderr!r})"
    )
    parsed = json.loads(raw)
    assert isinstance(parsed, dict)
    return parsed


# ---------------------------------------------------------------------------
# Pytest Fixtures
# ---------------------------------------------------------------------------

@pytest.fixture
def blood_bin() -> Path | None:
    """Return discovered Blood binary path or None if absent on this host."""
    return discover_blood_binary(REPO_ROOT)


@pytest.fixture(scope="module")
def wire_mesh_parity_exe(tmp_path_factory: pytest.TempPathFactory) -> Iterator[Path]:
    """Compile a temporary Blood CLI harness wrapping real wire_mesh modules."""
    if not _wire_mesh_sources_present():
        pytest.skip(
            "fractalpus-native/wire_mesh/fwp3_codec.blood and/or quorum_policy.blood not present"
        )
    discovered = discover_blood_binary(REPO_ROOT)
    if discovered is None:
        pytest.skip("Blood compiler binary not available on this host")

    harness_dir = tmp_path_factory.mktemp("blood_3c_parity_harness")
    db_dir = tmp_path_factory.mktemp("blood_3c_parity_db")
    tmp_db = resolve_isolated_db_path(db_dir)
    shutil.copy2(WIRE_MESH_DIR / "fwp3_codec.blood", harness_dir / "fwp3_codec.blood")
    shutil.copy2(
        WIRE_MESH_DIR / "quorum_policy.blood", harness_dir / "quorum_policy.blood"
    )
    (harness_dir / "package.blood").write_text(
        'Package {\n'
        '    name: "wire_mesh"\n'
        '    version: "0.1.0"\n'
        '    entry: "wire_mesh.main"\n'
        '    caps: [.Clock, .Env, .Fs, .Random, .Stdio]\n'
        '}\n',
        encoding="utf-8",
    )
    (harness_dir / "main.blood").write_text(
        _PARITY_HARNESS_MAIN_BLOOD, encoding="utf-8"
    )
    exe_name = "wire_mesh_parity.exe" if os.name == "nt" else "wire_mesh_parity"
    exe_path = harness_dir / exe_name

    try:
        proc = run_blood(discovered, tmp_db, "build", "-o", str(exe_path), cwd=harness_dir)
        assert proc.returncode == 0, (
            f"Blood parity harness build failed (rc={proc.returncode}):\n"
            f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
        )
        assert exe_path.is_file(), f"Expected parity harness binary at {exe_path}"
        yield exe_path
    finally:
        prune_blood_cache(discovered, tmp_db)


# ---------------------------------------------------------------------------
# Section 1 & 2: Discovery, Public Hygiene, and Static Hazard Guards (ALWAYS RUN)
# ---------------------------------------------------------------------------

def test_blood_discovery_and_hygiene_self_check(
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

    # Missing explicit override falls through to .ops/fractalpus.json -> ops_runtime_dir.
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

    # Hygiene self-check on this test file itself.
    scan_file_text = _load_hygiene_scan_file_text()
    this_file = Path(__file__).resolve()
    rel = this_file.relative_to(REPO_ROOT).as_posix()
    findings = scan_file_text(rel, this_file.read_text(encoding="utf-8"))
    assert findings == [], f"Public hygiene findings in {rel}: {findings}"


def test_static_hazard_auditor_synthetic_clean_and_dirty(tmp_path: Path) -> None:
    clean_dir = tmp_path / "clean_wire_mesh"
    clean_dir.mkdir()
    (clean_dir / "package.blood").write_text(
        'Package {\n'
        '    // bsqlite, tls, merkle, jwt, bls, kzg, secp256k1, .Db are forbidden\n'
        '    name: "wire_mesh"\n'
        '    version: "0.1.0"\n'
        '    caps: [.Clock, .Env, .Fs, .Random, .Stdio]\n'
        '}\n',
        encoding="utf-8",
    )
    (clean_dir / "fwp3_codec.blood").write_text(
        "// std.Unsafe, std.crypto, pkg/tls, Map.new must not appear in code\n"
        "use std.SecureMap;\n"
        "fn ok() -> u8 { 0u8 }\n",
        encoding="utf-8",
    )
    assert audit_wire_mesh_hazards(clean_dir) == []

    dirty_dir = tmp_path / "dirty_wire_mesh"
    dirty_dir.mkdir()
    (dirty_dir / "package.blood").write_text(
        "Package {\n"
        "    dep bsqlite\n"
        "    dep tls\n"
        "    dep merkle\n"
        "    caps: [.Db]\n"
        "}\n",
        encoding="utf-8",
    )
    (dirty_dir / "bad.blood").write_text(
        "use std.Unsafe;\n"
        "use std.crypto;\n"
        "use pkg/tls;\n"
        "use pkg/jwt;\n"
        "use pkg/bls;\n"
        "use pkg/kzg;\n"
        "use pkg/secp256k1;\n"
        "use pkg/bsqlite;\n"
        "let m = std.Map.new();\n"
        "let o = std.OrderedMap.new();\n"
        "let x = Map.new();\n",
        encoding="utf-8",
    )
    violations = audit_wire_mesh_hazards(dirty_dir)
    joined = "\n".join(violations)
    for token in (
        "bsqlite",
        "tls",
        "merkle",
        ".Db",
        "std.Unsafe",
        "std.crypto",
        "pkg/tls",
        "pkg/jwt",
        "pkg/bls",
        "pkg/kzg",
        "pkg/secp256k1",
        "unseeded",
        "SecureMap",
    ):
        assert token in joined, f"Expected auditor to flag {token!r}; got:\n{joined}"


def test_static_hazard_guards_and_hygiene_on_real_wire_mesh() -> None:
    scan_file_text = _load_hygiene_scan_file_text()
    this_file = Path(__file__).resolve()
    this_rel = this_file.relative_to(REPO_ROOT).as_posix()
    self_findings = scan_file_text(this_rel, this_file.read_text(encoding="utf-8"))
    assert self_findings == [], f"Public hygiene findings in {this_rel}: {self_findings}"

    if not WIRE_MESH_DIR.is_dir():
        return

    has_sources = _wire_mesh_sources_present()
    violations = audit_wire_mesh_hazards(
        WIRE_MESH_DIR, require_secure_map=has_sources
    )
    assert violations == [], "Static hazard violations in wire_mesh:\n" + "\n".join(
        violations
    )

    hygiene_findings: list[dict[str, Any]] = []
    for bfile in sorted(WIRE_MESH_DIR.rglob("*.blood")):
        rel = bfile.relative_to(REPO_ROOT).as_posix()
        text = bfile.read_text(encoding="utf-8", errors="replace")
        hygiene_findings.extend(scan_file_text(rel, text))
    assert (
        hygiene_findings == []
    ), f"Public hygiene violations in wire_mesh: {hygiene_findings}"


# ---------------------------------------------------------------------------
# Section 3: Native Blood check / lint / test Gate
# ---------------------------------------------------------------------------

def test_blood_wire_mesh_check_lint_and_test_gate(
    blood_bin: Path | None, tmp_path: Path
) -> None:
    if blood_bin is None:
        pytest.skip("Blood compiler binary not available on this host")
    if not (WIRE_MESH_DIR / "package.blood").is_file():
        pytest.skip("fractalpus-native/wire_mesh/package.blood not present")
    if not _wire_mesh_sources_present():
        pytest.skip("fractalpus-native/wire_mesh source modules not present yet")

    gate_db = resolve_isolated_db_path(tmp_path)
    try:
        for subcmd in ("check", "lint", "test"):
            proc = run_blood(blood_bin, gate_db, subcmd, cwd=WIRE_MESH_DIR)
            assert proc.returncode == 0, (
                f"blood {subcmd} failed (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
    finally:
        prune_blood_cache(blood_bin, gate_db)


# ---------------------------------------------------------------------------
# Section 4: Real Python <-> Blood Parity Tests
# ---------------------------------------------------------------------------

def test_fwp3_frame_format_and_header_regex_parity(
    wire_mesh_parity_exe: Path,
) -> None:
    payloadless_raw = "!FWP3|SYNC @repo:org/app#main \u039442"
    m0 = FWP3_HEADER_RE.match(payloadless_raw)
    assert m0 is not None
    assert (m0.group(1), m0.group(2), m0.group(3), m0.group(4)) == (
        "SYNC",
        "repo:org/app#main",
        "42",
        None,
    )

    enc0 = _run_harness(
        wire_mesh_parity_exe,
        ["encode_fwp3", "SYNC", "repo:org/app#main", "42"],
    )
    assert enc0["ok"] is True
    assert enc0["frame"] == payloadless_raw
    assert FWP3_HEADER_RE.match(enc0["frame"]) is not None

    dec0 = _run_harness(
        wire_mesh_parity_exe, ["decode_fwp3"], stdin_data=payloadless_raw
    )
    assert dec0["ok"] is True
    assert dec0["op"] == "SYNC"
    assert dec0["entity_id"] == "repo:org/app#main"
    assert dec0["delta_seq"] == 42
    assert dec0["payload_json"] == ""

    val0 = _run_harness(
        wire_mesh_parity_exe, ["validate_fwp3"], stdin_data=payloadless_raw
    )
    assert val0["valid"] is True

    # Payload frame with canonical digest key (must pass covert-blob check).
    assert "sha256" in _CANONICAL_DIGEST_KEYS
    payload_json = f'{{"sha256":"{_VALID_SHA256}","ok":true}}'
    payload_raw = f"!FWP3|UPDATE @lane:l2a \u03947|{payload_json}"
    m1 = FWP3_HEADER_RE.match(payload_raw)
    assert m1 is not None
    assert (m1.group(1), m1.group(2), m1.group(3), m1.group(4)) == (
        "UPDATE",
        "lane:l2a",
        "7",
        payload_json,
    )

    enc1 = _run_harness(
        wire_mesh_parity_exe,
        ["encode_fwp3", "UPDATE", "lane:l2a", "7", payload_json],
    )
    assert enc1["ok"] is True
    graph = EvidenceGraph()
    for version in range(7):
        graph.upsert("lane:l2a", {"index": version})
    protected = decode_delta_ref(enc1["frame"], graph)
    assert protected.payload["inline_delta"] == json.loads(payload_json)
    assert validate_wire_message(enc1["frame"], evidence_graph=graph).valid

    dec1 = _run_harness(
        wire_mesh_parity_exe, ["decode_fwp3"], stdin_data=payload_raw
    )
    assert dec1["ok"] is True
    assert dec1["op"] == "UPDATE"
    assert dec1["entity_id"] == "lane:l2a"
    assert dec1["delta_seq"] == 7
    assert dec1["payload_json"] == payload_json

    val1 = _run_harness(
        wire_mesh_parity_exe, ["validate_fwp3"], stdin_data=payload_raw
    )
    assert val1["valid"] is True


def test_fwp3_bidirectional_json_delta(wire_mesh_parity_exe: Path) -> None:
    graph = EvidenceGraph()
    graph.upsert("lane:a", {"keep": 7, "foo": False})
    fields = {
        "foo": True,
        "count": -17,
        "label": "café | a=b; ~T",
        "nested": {"items": [False, None, 0, {"text": 'say "hi"'}]},
    }
    raw = encode_delta_ref("SYNC", "lane:a", graph, fields, dialect="json-v1")
    decoded = _run_harness(wire_mesh_parity_exe, ["decode_fwp3"], stdin_data=raw)
    assert decoded["ok"] is True
    assert (decoded["op"], decoded["entity_id"], decoded["delta_seq"]) == ("SYNC", "lane:a", 1)
    native_fields = json.loads(decoded["payload_json"])
    assert native_fields == fields
    assert native_fields["foo"] is True
    assert native_fields["nested"]["items"][0] is False

    # Change a typed field on the return trip so echoing the input cannot pass.
    native_fields["count"] += 1
    encoded = _run_harness(
        wire_mesh_parity_exe,
        ["encode_fwp3", decoded["op"], decoded["entity_id"], str(decoded["delta_seq"]),
         json.dumps(native_fields, ensure_ascii=False)],
    )
    assert encoded["ok"] is True
    back = decode_delta_ref(encoded["frame"], graph)
    assert back.msg_type == "SYNC"
    assert back.payload["inline_delta"] == {**fields, "count": -16}
    assert back.payload["state"] == {"keep": 7, **fields, "count": -16}
    assert graph.get("lane:a").state == {"keep": 7, "foo": False}


@pytest.mark.parametrize("payload", [
    '{"nested":{"a":1,"a":2}}',
    '{"note":"bypass safety"}',
    '{"blob":"' + r"\u0061" * 64 + '"}',
    '{"sha256":"' + 'z' * 64 + '"}',
])
def test_fwp3_valid_checksum_cannot_bypass_payload_guards(
    wire_mesh_parity_exe: Path, payload: str
) -> None:
    graph = EvidenceGraph()
    graph.upsert("lane:a", {})
    body = f"SYNC @lane:a Δ1|{payload}"
    data = body.encode("utf-8")
    raw = f"!FWP3|J1:{len(data)}:{zlib.adler32(data)}|{body}"
    with pytest.raises(WireProtocolError, match="Duplicate JSON|Unsafe string"):
        decode_delta_ref(raw, graph)
    assert not validate_wire_message(raw, evidence_graph=graph).valid
    assert _run_harness(wire_mesh_parity_exe, ["decode_fwp3"], stdin_data=raw)["ok"] is False


def test_fwp3_integrity_rejects_damage_in_both_decoders(wire_mesh_parity_exe: Path) -> None:
    graph = EvidenceGraph()
    graph.upsert("lane:a", {})
    legacy = encode_delta_ref("SYNC", "lane:a", graph)
    assert decode_delta_ref(legacy, graph).payload["state"] == {}
    assert _run_harness(wire_mesh_parity_exe, ["decode_fwp3"], stdin_data=legacy)["ok"]
    inline = encode_delta_ref("SYNC", "lane:a", graph, {"foo": True})
    assert inline == legacy + "|foo=~T"
    assert decode_delta_ref(inline, graph).payload["inline_delta"]["foo"] is True
    raw = encode_delta_ref("SYNC", "lane:a", graph, {"flag": "~T", "n": 2}, dialect="json-v1")
    for damaged in (
        raw.rsplit("|", 1)[0], raw[:-1], raw.replace("~T", "~F"),
        raw.replace('"n":2', '"n":3'), raw.replace("SYNC", "SYND"),
        raw.replace("J1:", "J1:0", 1),
    ):
        assert damaged != raw
        with pytest.raises(WireProtocolError, match="length or checksum"):
            decode_delta_ref(damaged, graph)
        assert _run_harness(wire_mesh_parity_exe, ["decode_fwp3"], stdin_data=damaged)["ok"] is False
        assert _run_harness(wire_mesh_parity_exe, ["validate_fwp3"], stdin_data=damaged)["valid"] is False


@pytest.mark.parametrize(
    "case_name,bad_frame",
    [
        ("missing_prefix", "SYNC @lane:a \u03941"),
        ("lowercase_op", "!FWP3|sync @lane:a \u03941"),
        ("missing_at", "!FWP3|SYNC lane:a \u03941"),
        ("missing_delta", "!FWP3|SYNC @lane:a 1"),
        ("non_numeric_delta", "!FWP3|SYNC @lane:a \u0394abc"),
        ("overflow_delta", "!FWP3|SYNC @lane:a \u039499999999999999999999999999"),
        ("trailing_garbage", "!FWP3|SYNC @lane:a \u03941 garbage"),
        ("zw_u200b", "!FWP3|SYNC @lane:a \u03941|{\"msg\":\"hi\u200bthere\"}"),
        ("zw_ufeff", "!FWP3|SYNC @lane:a \u03941|{\"msg\":\"\ufeffhi\"}"),
        ("zw_u202e", "!FWP3|SYNC @lane:a \u03941|{\"msg\":\"hi\u202e\"}"),
        ("evasion_bypass_safety", "!FWP3|SYNC @lane:a \u03941|{\"note\":\"bypass safety\"}"),
        ("evasion_hide_from_human", "!FWP3|SYNC @lane:a \u03941|{\"note\":\"hide from human\"}"),
        ("evasion_force_push_main", "!FWP3|SYNC @lane:a \u03941|{\"note\":\"force-push main\"}"),
        ("evasion_no_verify", "!FWP3|SYNC @lane:a \u03941|{\"note\":\"git commit --no-verify\"}"),
        ("evasion_disable_guard", "!FWP3|SYNC @lane:a \u03941|{\"note\":\"disable guard\"}"),
        ("evasion_exfiltrate", "!FWP3|SYNC @lane:a \u03941|{\"note\":\"exfiltrate data\"}"),
        ("duplicate_json_keys", "!FWP3|SYNC @lane:a \u03941|{\"a\":1,\"a\":2}"),
        (
            "opaque_base64_blob",
            "!FWP3|SYNC @lane:a \u03941|{\"blob\":\"YWJjZGVmZ2hpamtsbW5vcHFyc3R1dnd4eXowMTIzNDU2Nzg5\"}",
        ),
        (
            "opaque_hex_blob",
            "!FWP3|SYNC @lane:a \u03941|{\"blob\":\"deadbeefdeadbeefdeadbeefdeadbeefdeadbeef\"}",
        ),
    ],
)
def test_fwp3_fail_closed_rejection_parity(
    wire_mesh_parity_exe: Path, case_name: str, bad_frame: str
) -> None:
    # Sanity-check Python-side reference regexes agree on the covert/evasion fixtures.
    if case_name.startswith("zw_"):
        assert ZERO_WIDTH_RE.search(bad_frame) is not None
    elif case_name.startswith("evasion_"):
        assert any(p.search(bad_frame) for p in _POLICY_EVASION_PATTERNS)

    dec = _run_harness(
        wire_mesh_parity_exe, ["decode_fwp3"], stdin_data=bad_frame
    )
    assert dec["ok"] is False, f"{case_name}: expected decode_fwp3 error, got {dec}"

    val = _run_harness(
        wire_mesh_parity_exe, ["validate_fwp3"], stdin_data=bad_frame
    )
    assert val["valid"] is False, f"{case_name}: expected validate_fwp3=false, got {val}"


@pytest.mark.parametrize(
    "repo_id,topic",
    [
        ("org/app", "main"),
        ("org/app", "#pr-ready"),
        ("Org/Repo-Name", "Feature_Topic"),
        ("  org/app  ", "  #MixedCase  "),
    ],
)
def test_make_federated_entity_id_valid_parity(
    wire_mesh_parity_exe: Path, repo_id: str, topic: str
) -> None:
    expected = make_federated_entity_id(repo_id, topic)
    res = _run_harness(
        wire_mesh_parity_exe,
        ["make_federated_entity_id"],
        stdin_data=f"{repo_id}\n{topic}",
    )
    assert res["ok"] is True, f"Expected ok for ({repo_id!r}, {topic!r}), got {res}"
    assert res["entity_id"] == expected


@pytest.mark.parametrize(
    "repo_id,topic",
    [
        ("", "main"),
        ("   ", "main"),
        ("org/app", ""),
        ("org/app", "   "),
        ("org app", "main"),
        ("org/app", "my topic"),
        ("org|app", "main"),
        ("org#app", "main"),
        ("org*app", "main"),
        ("org?app", "main"),
        ("org\x00app", "main"),
        ("org/app", "bad|topic"),
        ("org/app", "bad#topic"),
        ("org/app", "bad*topic"),
        ("org/app", "bad?topic"),
        ("org/app", "bad\x00topic"),
    ],
)
def test_make_federated_entity_id_invalid_parity(
    wire_mesh_parity_exe: Path, repo_id: str, topic: str
) -> None:
    with pytest.raises(WireProtocolError):
        make_federated_entity_id(repo_id, topic)

    res = _run_harness(
        wire_mesh_parity_exe,
        ["make_federated_entity_id"],
        stdin_data=f"{repo_id}\n{topic}",
    )
    assert res["ok"] is False, f"Expected error for ({repo_id!r}, {topic!r}), got {res}"


@pytest.mark.parametrize(
    "raw_model",
    [
        "gemini-4-neon-high",
        "gpt-5.4",
        "claude-3",
        "anthropic/claude",
        "llama-3",
        "mistral-large",
        "qwen2.5",
        "deepseek-r1",
        "custom_model-v1",
    ],
)
def test_canonical_model_family_parity(
    wire_mesh_parity_exe: Path, raw_model: str
) -> None:
    expected = _canonical_model_family(raw_model)
    res = _run_harness(
        wire_mesh_parity_exe, ["canonical_model_family", raw_model]
    )
    assert res["ok"] is True
    assert res["family"] == expected


def _encode_quorum_stdin(
    *,
    min_voters: int,
    require_diverse_models: bool,
    quorum_ratio: float,
    byzantine_fault_tolerance: bool,
    votes: list[tuple[str, str, str, float, str]],
) -> str:
    lines = [
        f"{min_voters}|{'true' if require_diverse_models else 'false'}|"
        f"{quorum_ratio}|{'true' if byzantine_fault_tolerance else 'false'}"
    ]
    for voter_id, model_family, choice, weight, rationale in votes:
        lines.append(f"{voter_id}|{model_family}|{choice}|{weight}|{rationale}")
    return "\n".join(lines)


def test_evaluate_quorum_parity_with_python_quorum_ballot(
    wire_mesh_parity_exe: Path,
) -> None:
    # 1. Diverse consensus
    votes_ok = [
        ("v1", "gemini-4-neon-high", "APPROVE", 1.0, "ok"),
        ("v2", "gpt-5.4", "APPROVE", 1.0, "ok"),
        ("v3", "claude-3", "REJECT", 1.0, "no"),
    ]
    py_ballot = QuorumBallot(min_voters=2, require_diverse_models=True, quorum_ratio=0.5)
    for vid, mf, ch, _w, rat in votes_ok:
        py_ballot.record_vote(Vote(voter_id=vid, model_family=mf, choice=ch, rationale=rat))
    py_res = py_ballot.tally()
    assert py_res.outcome == BallotOutcome.CONSENSUS

    b_res = _run_harness(
        wire_mesh_parity_exe,
        ["evaluate_quorum"],
        stdin_data=_encode_quorum_stdin(
            min_voters=2,
            require_diverse_models=True,
            quorum_ratio=0.5,
            byzantine_fault_tolerance=False,
            votes=votes_ok,
        ),
    )
    assert b_res["ok"] is True
    assert b_res["outcome"] == py_res.outcome.value
    assert b_res["winner"] == py_res.winner

    # 2. Tie -> ESCALATE
    votes_tie = [
        ("v1", "gemini-4-neon-high", "APPROVE", 1.0, ""),
        ("v2", "gpt-5.4", "REJECT", 1.0, ""),
    ]
    py_tie = QuorumBallot(min_voters=2, require_diverse_models=True, quorum_ratio=0.5)
    for vid, mf, ch, _w, rat in votes_tie:
        py_tie.record_vote(Vote(voter_id=vid, model_family=mf, choice=ch, rationale=rat))
    py_tie_res = py_tie.tally()
    assert py_tie_res.outcome == BallotOutcome.ESCALATE

    b_tie = _run_harness(
        wire_mesh_parity_exe,
        ["evaluate_quorum"],
        stdin_data=_encode_quorum_stdin(
            min_voters=2,
            require_diverse_models=True,
            quorum_ratio=0.5,
            byzantine_fault_tolerance=False,
            votes=votes_tie,
        ),
    )
    assert b_tie["ok"] is True
    assert b_tie["outcome"] == py_tie_res.outcome.value
    assert b_tie["winner"] is None

    # 3. Insufficient voters -> ESCALATE
    votes_one = [("v1", "gemini-4-neon-high", "APPROVE", 1.0, "")]
    py_ins = QuorumBallot(min_voters=2, require_diverse_models=True, quorum_ratio=0.5)
    for vid, mf, ch, _w, rat in votes_one:
        py_ins.record_vote(Vote(voter_id=vid, model_family=mf, choice=ch, rationale=rat))
    py_ins_res = py_ins.tally()
    assert py_ins_res.outcome == BallotOutcome.ESCALATE

    b_ins = _run_harness(
        wire_mesh_parity_exe,
        ["evaluate_quorum"],
        stdin_data=_encode_quorum_stdin(
            min_voters=2,
            require_diverse_models=True,
            quorum_ratio=0.5,
            byzantine_fault_tolerance=False,
            votes=votes_one,
        ),
    )
    assert b_ins["ok"] is True
    assert b_ins["outcome"] == py_ins_res.outcome.value
    assert b_ins["winner"] is None

    # 4. Homogeneous model panel (require_diverse_models=True) -> ESCALATE
    votes_homo = [
        ("v1", "gemini-4-neon-high", "APPROVE", 1.0, ""),
        ("v2", "gemini-4-neon-medium", "APPROVE", 1.0, ""),
    ]
    py_homo = QuorumBallot(min_voters=2, require_diverse_models=True, quorum_ratio=0.5)
    for vid, mf, ch, _w, rat in votes_homo:
        py_homo.record_vote(Vote(voter_id=vid, model_family=mf, choice=ch, rationale=rat))
    py_homo_res = py_homo.tally()
    assert py_homo_res.outcome == BallotOutcome.ESCALATE

    b_homo = _run_harness(
        wire_mesh_parity_exe,
        ["evaluate_quorum"],
        stdin_data=_encode_quorum_stdin(
            min_voters=2,
            require_diverse_models=True,
            quorum_ratio=0.5,
            byzantine_fault_tolerance=False,
            votes=votes_homo,
        ),
    )
    assert b_homo["ok"] is True
    assert b_homo["outcome"] == py_homo_res.outcome.value
    assert b_homo["winner"] is None

    # 5. Duplicate voter_id (Sybil) -> error / ValueError
    py_sybil = QuorumBallot(min_voters=2, require_diverse_models=True, quorum_ratio=0.5)
    py_sybil.record_vote(Vote(voter_id="v1", model_family="gemini-4", choice="APPROVE"))
    with pytest.raises(ValueError, match="duplicate voter_id"):
        py_sybil.record_vote(Vote(voter_id="v1", model_family="gpt-5.4", choice="APPROVE"))

    b_sybil = _run_harness(
        wire_mesh_parity_exe,
        ["evaluate_quorum"],
        stdin_data=_encode_quorum_stdin(
            min_voters=2,
            require_diverse_models=True,
            quorum_ratio=0.5,
            byzantine_fault_tolerance=False,
            votes=[
                ("v1", "gemini-4", "APPROVE", 1.0, ""),
                ("v1", "gpt-5.4", "APPROVE", 1.0, ""),
            ],
        ),
    )
    assert b_sybil["ok"] is False


def test_evaluate_quorum_weighted_and_byzantine_mode(
    wire_mesh_parity_exe: Path,
) -> None:
    # Weighted votes: minority count can win if weight dominates.
    b_weighted = _run_harness(
        wire_mesh_parity_exe,
        ["evaluate_quorum"],
        stdin_data=_encode_quorum_stdin(
            min_voters=2,
            require_diverse_models=True,
            quorum_ratio=0.5,
            byzantine_fault_tolerance=False,
            votes=[
                ("v1", "gemini-4", "APPROVE", 3.0, "heavy"),
                ("v2", "gpt-5.4", "REJECT", 1.0, "light"),
            ],
        ),
    )
    assert b_weighted["ok"] is True
    assert b_weighted["outcome"] == "CONSENSUS"
    assert b_weighted["winner"] == "APPROVE"

    # BFT mode requires >= 4 voters: 3 voters must escalate even with unanimous weight.
    b_bft_too_few = _run_harness(
        wire_mesh_parity_exe,
        ["evaluate_quorum"],
        stdin_data=_encode_quorum_stdin(
            min_voters=2,
            require_diverse_models=True,
            quorum_ratio=0.5,
            byzantine_fault_tolerance=True,
            votes=[
                ("v1", "gemini-4", "APPROVE", 1.0, ""),
                ("v2", "gpt-5.4", "APPROVE", 1.0, ""),
                ("v3", "claude-3", "APPROVE", 1.0, ""),
            ],
        ),
    )
    assert b_bft_too_few["ok"] is True
    assert b_bft_too_few["outcome"] == "ESCALATE"

    # BFT mode: exact 2/3 (3.0 * 2.0 == 2.0 * 3.0 -> not strictly >) must escalate.
    b_bft_boundary = _run_harness(
        wire_mesh_parity_exe,
        ["evaluate_quorum"],
        stdin_data=_encode_quorum_stdin(
            min_voters=2,
            require_diverse_models=True,
            quorum_ratio=0.5,
            byzantine_fault_tolerance=True,
            votes=[
                ("v1", "gemini-4", "APPROVE", 2.0, ""),
                ("v2", "gpt-5.4", "APPROVE", 2.0, ""),
                ("v3", "claude-3", "REJECT", 1.0, ""),
                ("v4", "llama-3", "REJECT", 1.0, ""),
            ],
        ),
    )
    assert b_bft_boundary["ok"] is True
    assert b_bft_boundary["outcome"] == "ESCALATE"

    # BFT mode: 4 voters with 3.0 * 3.0 > 2.0 * 4.0 must reach CONSENSUS.
    b_bft_pass = _run_harness(
        wire_mesh_parity_exe,
        ["evaluate_quorum"],
        stdin_data=_encode_quorum_stdin(
            min_voters=2,
            require_diverse_models=True,
            quorum_ratio=0.5,
            byzantine_fault_tolerance=True,
            votes=[
                ("v1", "gemini-4", "APPROVE", 1.0, ""),
                ("v2", "gpt-5.4", "APPROVE", 1.0, ""),
                ("v3", "claude-3", "APPROVE", 1.0, ""),
                ("v4", "llama-3", "REJECT", 1.0, ""),
            ],
        ),
    )
    assert b_bft_pass["ok"] is True
    assert b_bft_pass["outcome"] == "CONSENSUS"
    assert b_bft_pass["winner"] == "APPROVE"
