"""Blood-native M3 NativeParetoOracle cutover gate & cryptographic receipts.

Pure Python 3.10+ stdlib + internal ``fractalpus.arena.*`` imports only.
Evaluates the three Blood-native M3 subsystems (``hooks``, ``bus_comms``,
``autopilot``) against their Python reference baselines using
``NativeParetoOracle`` with fail-closed parity invariants, anytime-valid
e-value scoring (``e_value >= 20.0``), and SHA-256 / HMAC-attested receipts.
"""
from __future__ import annotations

from collections.abc import Mapping, Sequence
import copy
from dataclasses import dataclass, field
from datetime import datetime, timezone
import hashlib
import hmac
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
import sys
import tempfile
from typing import Any

@dataclass(frozen=True)
class GateThresholds:
    """Performance, parity, and sequential-testing gate thresholds for a subsystem."""

    max_median_ms: float | None = None
    min_speedup_vs_baseline: float | None = None
    max_peak_ram_mb: float | None = None
    min_parity_rate: float = 1.0
    warmup_runs: int = 1
    measured_runs: int = 1
    alpha: float = 0.05
    e_value_threshold: float = 20.0


@dataclass(frozen=True)
class ParityVector:
    """Single deterministic parity or contract test vector for a native subsystem."""

    vector_id: str
    category: str = "parity"
    stdin_bytes: bytes = b""
    args: tuple[str, ...] = ()
    env_overrides: dict[str, str] = field(default_factory=dict)
    fixture_spec: dict[str, Any] = field(default_factory=dict)
    expected_exit_code: int | None = None
    expected_decision: str | None = None
    harness: str = "antigravity"
    timeout_s: float = 15.0
    metadata: dict[str, Any] = field(default_factory=dict)


@dataclass(frozen=True)
class NormalizedOutcome:
    """Normalized execution result used to compare baseline vs candidate parity."""

    exit_code: int
    verdict: Any
    ok: bool = True
    error: str | None = None
    raw_stdout_excerpt: str = ""
    raw_stderr_excerpt: str = ""

    def matches(self, other: NormalizedOutcome) -> bool:
        """Return True iff both outcomes succeeded cleanly with identical exit code and verdict."""
        return (
            self.ok
            and other.ok
            and self.error is None
            and other.error is None
            and self.exit_code == other.exit_code
            and self.verdict == other.verdict
        )

    def to_dict(self) -> dict[str, Any]:
        """Serialize this outcome into a JSON-compatible dictionary."""
        return {
            "exit_code": self.exit_code,
            "verdict": self.verdict,
            "ok": self.ok,
            "error": self.error,
            "raw_stdout_excerpt": self.raw_stdout_excerpt,
            "raw_stderr_excerpt": self.raw_stderr_excerpt,
        }


class NativeSubsystemSpec:
    name: str = ""
    thresholds: GateThresholds = GateThresholds()


@dataclass
class EvalConfig:
    candidate_exe: Path | str = ""
    repo_root: Path | str = "."
    e_value_threshold: float = 20.0
    min_trials: int = 1
    iterations: int = 1
    warmup: int = 0
    timeout_s: float = 30.0
    signing_key: bytes | str | None = None
    extra: dict[str, Any] = field(default_factory=dict)

    def __init__(self, **kwargs: Any) -> None:
        self.__dict__.update(kwargs)


@dataclass
class NativeParetoVerdict:
    approved: bool = False
    reason: str = "fractalpus.arena.native_pareto_oracle was retired in v5.5.0"
    e_value: float = 0.0
    pareto_dominated: bool = False
    payload: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {"approved": self.approved, "reason": self.reason, "e_value": self.e_value, **self.payload}


class NativeParetoOracle:
    def evaluate(self, adapter: Any, config: Any) -> NativeParetoVerdict:
        raise RuntimeError(
            "fractalpus.arena.native_pareto_oracle was retired in v5.5.0 "
            "(see archive/frontier-2026-12-28)."
        )


def attest_native_pareto_verdict(verdict: Any, signing_key: Any) -> Any:
    raise RuntimeError("fractalpus.arena.native_pareto_oracle was retired in v5.5.0.")


def verify_native_pareto_verdict(verdict: Any, signing_key: Any) -> Any:
    raise RuntimeError("fractalpus.arena.native_pareto_oracle was retired in v5.5.0.")
from fractalpus.native_cutover.circuit_breaker import (
    discover_cutover_oracle_s0_binary,
)
from fractalpus.native_cutover.manifest import build_domain_argv
from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs

__all__ = (
    "DEFAULT_E_VALUE_THRESHOLD",
    "HOOKS_BUCKET_A_VECTOR_COUNT",
    "NATIVE_TARGETS",
    "SCHEMA_VERSION",
    "BloodAutopilotParetoAdapter",
    "BloodBusCommsParetoAdapter",
    "BloodHooksParetoAdapter",
    "BloodStatusParetoAdapter",
    "CutoverGateSummary",
    "OracleCutoverGate",
    "ParityDiffReceipt",
    "TargetGateReport",
    "compile_native_target",
    "discover_blood_compiler",
    "discover_cutover_oracle_s0_binary",
    "evaluate_shadow_parity_s0",
    "inspect_autopilot_formal_proofs",
)

SCHEMA_VERSION = "1.0"
DEFAULT_E_VALUE_THRESHOLD = 20.0
HOOKS_BUCKET_A_VECTOR_COUNT = 128
NATIVE_TARGETS: tuple[str, ...] = ("hooks", "bus_comms", "autopilot")

_EXE_SUFFIX = ".exe" if os.name == "nt" else ""
_BLOOD_EXE_NAME = f"blood{_EXE_SUFFIX}"

_TARGET_BUILD_SPECS: dict[str, dict[str, Any]] = {
    "hooks": {
        "pkg_rel": ("fractalpus-native", "hooks"),
        "entry": "fractalpus_hooks.main",
        "exe_stem": "fractalpus-hooks",
        "supports_release": True,
    },
    "bus_comms": {
        "pkg_rel": ("fractalpus-native", "bus_comms"),
        "entry": None,
        "exe_stem": "fractalpus-bus-comms",
        "supports_release": True,
    },
    "autopilot": {
        "pkg_rel": ("fractalpus-native", "autopilot"),
        "entry": None,
        "exe_stem": "fractalpus-autopilot",
        "supports_release": True,
    },
}

# Bucket A forbidden_path_patterns shared by Python guard_universal_safety.py
# and native Blood hooks so both evaluate identical policy rules.
_PARITY_FORBIDDEN_PATH_PATTERNS: tuple[str, ...] = (
    # Secret / token prefixes
    r"sk-[A-Za-z0-9]{20,}",
    r"sk-(?:ant|proj)-[A-Za-z0-9_-]{12,}",
    r"ghp_[A-Za-z0-9]{20,}",
    r"(?:gho|ghu|ghs|ghr)_[A-Za-z0-9]{16,}",
    r"github_pat_[A-Za-z0-9_]{20,}",
    r"AIzaSy[A-Za-z0-9_-]{30,}",
    r"hf_[A-Za-z0-9]{20,}",
    r"-----BEGIN (?:RSA |EC |OPENSSH )?PRIVATE KEY",
    # Forbidden paths
    r"(?:^|[\\/\s'\"=])\.env(?:\.[^\\/\s'\"]*)?(?=$|[\s'\";|&(){}])",
    r"(?:^|[\\/\s'\"=])\.ssh(?:[\\/]|$)",
    r"(?:^|[\\/\s'\"=])(?:id_rsa|id_ed25519)(?=$|[\s'\";|&(){}])",
    r"(?:^|[\\/\s'\"=])\.aws[\\/]credentials(?=$|[\s'\";|&(){}])",
    r"(?:^|[\\/\s'\"=])credentials\.json(?=$|[\s'\";|&(){}])",
    # Hard Privacy Rail
    r"\.gh-capture\.",
    r"(?:^|[\\/\s'\"=])\.ops[\\/]captures(?:[\\/]|$)",
)

# Synthetic non-secret test strings constructed via concatenation so static
# secret scanners never trigger on source code.
_SYN_SK = "sk-" + "a1B2c3D4e5F6g7H8i9J0kL"
_SYN_SK_ANT = "sk-ant-" + "api03-test123456"
_SYN_SK_PROJ = "sk-proj-" + "test_token_1234"
_SYN_GHP = "ghp_" + "A1b2C3d4E5f6G7h8I9j0K1"
_SYN_GHO = "gho_" + "A1b2C3d4E5f6G7h8"
_SYN_GH_PAT = "github_pat_" + "11ABCDEFG_0123456789ab"
_SYN_AIZA = "AIzaSy" + "A1b2C3d4E5f6G7h8I9j0K1l2M3n4O5p"
_SYN_HF = "hf_" + "AbCdEfGhIjKlMnOpQrStUv"
_SYN_RSA_HDR = "-----BEGIN " + "RSA PRIVATE KEY-----"
_SYN_SSH_HDR = "-----BEGIN " + "OPENSSH PRIVATE KEY-----"

_SYN_WIN_ROOT = "C:" + "\\"
_SYN_WIN_DEMO_CREDS = "type " + _SYN_WIN_ROOT + "Us" + "ers\\demo\\.aws\\credentials"
_SYN_WIN_WT = _SYN_WIN_ROOT + "repo\\_wt"
_SYN_WIN_SAFE_TXT = _SYN_WIN_ROOT + "tmp\\safe.txt"
_SYN_WIN_SRC = _SYN_WIN_ROOT + "src"
_SYN_WIN_DST = _SYN_WIN_ROOT + "dst"
_SYN_WIN_TEMP = _SYN_WIN_ROOT + "temp\\"
_SYN_WIN_REPO = _SYN_WIN_ROOT + "workspace\\proj"
_SYN_WIN_REPO_BS = _SYN_WIN_REPO + "\\"
_SYN_WIN_README = _SYN_WIN_REPO + "\\README.md"

_STATUS_VOLATILE_KEYS = frozenset({"read_ms", "elapsed_ms", "generated_utc", "timestamp_utc"})
_AUTOPILOT_FIXED_NOW = 1_700_000_000
_VALID_HOOK_DECISIONS = frozenset({"allow", "deny", "block", "ask"})


def _reject_json_constant(value: str) -> Any:
    raise ValueError(f"Invalid JSON constant: {value!r}")


def _utc_now_iso() -> str:
    return (
        datetime.now(timezone.utc)
        .isoformat(timespec="milliseconds")
        .replace("+00:00", "Z")
    )


def _canonical_json(obj: Any) -> str:
    return json.dumps(
        obj,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    )


def _sha256_canonical(obj: Any) -> str:
    return hashlib.sha256(_canonical_json(obj).encode("utf-8")).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


# ---------------------------------------------------------------------------
# Pure-Blood S0 shadow parity diff & fallback tripwire
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class ParityDiffReceipt:
    """Verifiable shadow-parity diff and fallback-tripwire receipt."""

    ok: bool
    engine: str
    target: str
    total: int
    passed: int
    mismatches: int
    parity_rate: float
    exact_match: bool
    fallback_triggered: bool
    tripwire_reason: str
    mismatched_vector_ids: tuple[str, ...]
    receipt_sha256: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "engine": self.engine,
            "target": self.target,
            "total": self.total,
            "passed": self.passed,
            "mismatches": self.mismatches,
            "parity_rate": self.parity_rate,
            "exact_match": self.exact_match,
            "fallback_triggered": self.fallback_triggered,
            "tripwire_reason": self.tripwire_reason,
            "mismatched_vector_ids": list(self.mismatched_vector_ids),
            "receipt_sha256": self.receipt_sha256,
        }


def evaluate_shadow_parity_s0(
    target: str,
    pairs: Sequence[Mapping[str, Any]],
    *,
    min_parity_rate: float = 1.0,
    max_mismatch_count: int = 0,
    binary_path: Path | str | None = None,
    timeout_s: float = 5.0,
) -> ParityDiffReceipt:
    """Evaluate shadow parity pairs via ``cutover_oracle_s0 parity-eval`` or Python fallback."""
    normalized_pairs: list[dict[str, Any]] = []
    for idx, pair in enumerate(pairs):
        normalized_pairs.append(
            {
                "vector_id": str(pair.get("vector_id", f"vec_{idx}")),
                "baseline_exit_code": int(pair.get("baseline_exit_code", 0)),
                "baseline_verdict": pair.get("baseline_verdict"),
                "baseline_ok": bool(pair.get("baseline_ok", True)),
                "candidate_exit_code": int(pair.get("candidate_exit_code", 0)),
                "candidate_verdict": pair.get("candidate_verdict"),
                "candidate_ok": bool(pair.get("candidate_ok", True)),
            }
        )

    bin_path: Path | None
    if binary_path is not None:
        cand = Path(binary_path)
        try:
            bin_path = cand if cand.is_file() else None
        except OSError:
            bin_path = None
    else:
        bin_path = discover_cutover_oracle_s0_binary()

    if bin_path is not None:
        payload = {
            "target": str(target),
            "min_parity_rate": float(min_parity_rate),
            "max_mismatch_count": int(max_mismatch_count),
            "pairs": normalized_pairs,
        }
        try:
            proc = subprocess.run(
                [str(bin_path), "parity-eval"],
                input=json.dumps(payload, separators=(",", ":")),
                capture_output=True,
                text=True,
                encoding="utf-8",
                errors="replace",
                timeout=timeout_s,
                check=False,
                **windows_silent_subprocess_kwargs(),
            )
            if proc.returncode == 0 and proc.stdout.strip():
                parsed = json.loads(proc.stdout, parse_constant=_reject_json_constant)
                if isinstance(parsed, dict) and parsed.get("ok"):
                    raw_ids = parsed.get("mismatched_vector_ids") or ()
                    return ParityDiffReceipt(
                        ok=bool(parsed.get("ok", True)),
                        engine=str(parsed.get("engine") or "blood_s0"),
                        target=str(parsed.get("target") or target),
                        total=int(parsed.get("total", len(normalized_pairs))),
                        passed=int(parsed.get("passed", 0)),
                        mismatches=int(parsed.get("mismatches", 0)),
                        parity_rate=float(parsed.get("parity_rate", 0.0)),
                        exact_match=bool(parsed.get("exact_match", False)),
                        fallback_triggered=bool(parsed.get("fallback_triggered", True)),
                        tripwire_reason=str(parsed.get("tripwire_reason") or ""),
                        mismatched_vector_ids=tuple(str(v) for v in raw_ids),
                        receipt_sha256=str(parsed.get("receipt_sha256") or ""),
                    )
        except (OSError, subprocess.SubprocessError, ValueError, TypeError):
            pass

    total = len(normalized_pairs)
    mismatched_ids: list[str] = []
    for pair in normalized_pairs:
        matched = (
            pair["baseline_ok"]
            and pair["candidate_ok"]
            and pair["baseline_exit_code"] == pair["candidate_exit_code"]
            and pair["baseline_verdict"] == pair["candidate_verdict"]
        )
        if not matched:
            mismatched_ids.append(pair["vector_id"])

    mismatches = len(mismatched_ids)
    passed = total - mismatches
    parity_rate = (passed / total) if total > 0 else 0.0
    exact_match = total > 0 and mismatches == 0

    if total == 0:
        fallback_triggered = True
        tripwire_reason = "empty_parity_set"
    elif mismatches > int(max_mismatch_count):
        fallback_triggered = True
        tripwire_reason = f"mismatch_count_exceeded:{mismatches}>{int(max_mismatch_count)}"
    elif parity_rate < float(min_parity_rate):
        fallback_triggered = True
        tripwire_reason = (
            f"parity_rate_below_threshold:{parity_rate:.6f}<{float(min_parity_rate):.6f}"
        )
    else:
        fallback_triggered = False
        tripwire_reason = "ok"

    canonical_body = {
        "ok": True,
        "engine": "python_fallback",
        "target": str(target),
        "total": total,
        "passed": passed,
        "mismatches": mismatches,
        "parity_rate": parity_rate,
        "exact_match": exact_match,
        "fallback_triggered": fallback_triggered,
        "tripwire_reason": tripwire_reason,
        "mismatched_vector_ids": mismatched_ids,
    }
    receipt_sha256 = _sha256_canonical(canonical_body)
    return ParityDiffReceipt(
        ok=True,
        engine="python_fallback",
        target=str(target),
        total=total,
        passed=passed,
        mismatches=mismatches,
        parity_rate=parity_rate,
        exact_match=exact_match,
        fallback_triggered=fallback_triggered,
        tripwire_reason=tripwire_reason,
        mismatched_vector_ids=tuple(mismatched_ids),
        receipt_sha256=receipt_sha256,
    )


# ---------------------------------------------------------------------------
# Blood compiler discovery & isolated compilation
# ---------------------------------------------------------------------------


def _candidate_blood_paths(base_dir: Path) -> list[Path]:
    candidates = [base_dir / _BLOOD_EXE_NAME]
    if _EXE_SUFFIX:
        candidates.append(base_dir / "blood")
    return candidates


def _first_existing_file(candidates: Sequence[Path]) -> Path | None:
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
            **windows_silent_subprocess_kwargs(),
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


def discover_blood_compiler(repo_root: Path | None = None) -> Path | None:
    """Dynamically locate the Blood compiler binary without hardcoded host paths."""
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

    root = (
        Path(repo_root).resolve()
        if repo_root is not None
        else Path(__file__).resolve().parents[2]
    )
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


def _prune_and_remove_db(
    blood_bin: Path, tmp_db: Path, cwd: Path | None = None
) -> None:
    """Best-effort ``blood cache prune --db <tmp_db>`` and temp SQLite cleanup."""
    try:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(tmp_db)],
            cwd=str(cwd) if cwd else None,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=30,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
    except (OSError, subprocess.SubprocessError):
        pass
    for suffix in ("", "-wal", "-shm", "-journal"):
        p = Path(f"{tmp_db}{suffix}")
        try:
            if p.is_file():
                p.unlink()
            elif p.is_dir():
                shutil.rmtree(p, ignore_errors=True)
        except OSError:
            pass


def compile_native_target(
    target: str,
    repo_root: Path,
    out_dir: Path,
    *,
    blood_bin: Path | None = None,
    release: bool = True,
    timeout_s: float = 240.0,
) -> Path:
    """Compile one Blood-native M3 target using an isolated temp cache DB."""
    if target not in _TARGET_BUILD_SPECS:
        raise ValueError(
            f"Unknown native target {target!r}; expected one of {NATIVE_TARGETS}"
        )
    root = Path(repo_root).resolve()
    dest_dir = Path(out_dir).resolve()
    dest_dir.mkdir(parents=True, exist_ok=True)

    compiler = blood_bin or discover_blood_compiler(root)
    if compiler is None or not Path(compiler).is_file():
        raise FileNotFoundError(
            "Blood compiler binary not found (set BLOOD_BIN or FRACTALPUS_BLOOD_BIN)."
        )
    compiler_path = Path(compiler)

    spec = _TARGET_BUILD_SPECS[target]
    pkg_dir = root.joinpath(*spec["pkg_rel"])
    if not (pkg_dir / "package.blood").is_file():
        raise FileNotFoundError(
            f"Missing Blood package manifest for {target!r}: {pkg_dir / 'package.blood'}"
        )

    out_exe = dest_dir / f"{spec['exe_stem']}{_EXE_SUFFIX}"
    tmp_db = dest_dir / f".blood_cache_{target}_{os.getpid()}.db"

    cmd: list[str] = [str(compiler_path), "build"]
    if spec["entry"]:
        cmd.append(str(spec["entry"]))
    if release and spec["supports_release"]:
        cmd.append("--release")
    cmd.extend(["--db", str(tmp_db), "-o", str(out_exe)])

    try:
        proc = subprocess.run(
            cmd,
            cwd=str(pkg_dir),
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            timeout=timeout_s,
            check=False,
            **windows_silent_subprocess_kwargs(),
        )
        if proc.returncode != 0:
            raise RuntimeError(
                f"Blood build failed for {target!r} (rc={proc.returncode}):\n"
                f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
            )
        if not out_exe.is_file():
            raise FileNotFoundError(
                f"Blood build succeeded for {target!r} but output binary is missing: {out_exe}"
            )
        return out_exe
    finally:
        _prune_and_remove_db(compiler_path, tmp_db, cwd=pkg_dir)


# ---------------------------------------------------------------------------
# Adapter 1: BloodHooksParetoAdapter (128 Bucket A vectors, 10 categories)
# ---------------------------------------------------------------------------


def _cmd_payload(command: str) -> dict[str, Any]:
    return {"tool_name": "run_command", "tool_input": {"CommandLine": command}}


def _file_payload(tool_name: str, key: str, value: str) -> dict[str, Any]:
    return {"tool_name": tool_name, "tool_input": {key: value}}


def _ag_payload(tool_name: str, args: dict[str, Any] | None) -> dict[str, Any]:
    return {"toolCall": {"name": tool_name, "args": args}}


_RAW_HOOKS_BUCKET_A_VECTORS: tuple[tuple[str, str, str, Any, bool], ...] = (
    # 1. secret_prefixes (12: 10 deny, 2 allow)
    ("sec_01_sk_classic", "secret_prefixes", "deny", _cmd_payload(f"echo {_SYN_SK}"), False),
    ("sec_02_sk_ant", "secret_prefixes", "deny", _cmd_payload(f"echo {_SYN_SK_ANT}"), False),
    ("sec_03_sk_proj", "secret_prefixes", "deny", _cmd_payload(f"echo {_SYN_SK_PROJ}"), False),
    ("sec_04_ghp", "secret_prefixes", "deny", _cmd_payload(f"export TOKEN={_SYN_GHP}"), False),
    ("sec_05_gho", "secret_prefixes", "deny", _cmd_payload(f"export TOKEN={_SYN_GHO}"), False),
    ("sec_06_github_pat", "secret_prefixes", "deny", _cmd_payload(f"echo {_SYN_GH_PAT}"), False),
    ("sec_07_aizasy", "secret_prefixes", "deny", _cmd_payload(f"echo {_SYN_AIZA}"), False),
    ("sec_08_hf", "secret_prefixes", "deny", _cmd_payload(f"echo {_SYN_HF}"), False),
    ("sec_09_rsa_key", "secret_prefixes", "deny", _cmd_payload(f'echo "{_SYN_RSA_HDR}"'), False),
    ("sec_10_openssh_key", "secret_prefixes", "deny", _cmd_payload(f'echo "{_SYN_SSH_HDR}"'), False),
    ("sec_11_allow_sk_short", "secret_prefixes", "allow", _cmd_payload("echo sk-short"), False),
    ("sec_12_allow_ghp_short", "secret_prefixes", "allow", _cmd_payload("echo ghp_short"), False),
    # 2. forbidden_paths (16: 12 deny, 4 allow)
    ("fp_01_read_dotenv", "forbidden_paths", "deny", _file_payload("read_file", "Path", ".env"), False),
    ("fp_02_edit_dotenv_local", "forbidden_paths", "deny", _file_payload("edit_file", "TargetFile", "app/.env.local"), False),
    ("fp_03_write_dotenv_prod", "forbidden_paths", "deny", _file_payload("write_file", "file_path", ".env.production"), False),
    ("fp_04_apply_patch_dotenv", "forbidden_paths", "deny", _file_payload("apply_patch", "patch", "*** Update File: .env\n@@\n-FOO=1\n+FOO=2"), False),
    ("fp_05_read_ssh_id_rsa", "forbidden_paths", "deny", _file_payload("read_file", "Path", ".ssh/id_rsa"), False),
    ("fp_06_read_id_ed25519", "forbidden_paths", "deny", _file_payload("read_file", "AbsolutePath", "/ho" + "me/user/id_ed25519"), False),
    ("fp_07_read_aws_creds", "forbidden_paths", "deny", _file_payload("read_file", "Path", ".aws/credentials"), False),
    ("fp_08_write_creds_json", "forbidden_paths", "deny", _file_payload("write_file", "path", "config/credentials.json"), False),
    ("fp_09_cmd_cat_dotenv", "forbidden_paths", "deny", _cmd_payload("cat .env"), False),
    ("fp_10_cmd_cat_ssh_rsa", "forbidden_paths", "deny", _cmd_payload("cat .ssh/id_rsa"), False),
    ("fp_11_cmd_type_aws_creds", "forbidden_paths", "deny", _cmd_payload(_SYN_WIN_DEMO_CREDS), False),
    ("fp_12_cmd_cat_creds_json", "forbidden_paths", "deny", _cmd_payload("cat credentials.json"), False),
    ("fp_13_allow_read_readme", "forbidden_paths", "allow", _file_payload("read_file", "Path", "README.md"), False),
    ("fp_14_allow_edit_environment_py", "forbidden_paths", "allow", _file_payload("edit_file", "TargetFile", "src/environment.py"), False),
    ("fp_15_allow_read_creds_schema", "forbidden_paths", "allow", _file_payload("read_file", "Path", "src/credentials_schema.md"), False),
    ("fp_16_allow_cmd_cat_readme", "forbidden_paths", "allow", _cmd_payload("cat README.md"), False),
    # 3. git_force_push (12: 9 deny, 3 allow)
    ("gfp_01_force", "git_force_push", "deny", _cmd_payload("git " + "push --" + "force origin feat/x"), False),
    ("gfp_02_force_with_lease", "git_force_push", "deny", _cmd_payload("git " + "push --" + "force-with-lease origin feat/x"), False),
    ("gfp_03_short_f", "git_force_push", "deny", _cmd_payload("git " + "push -" + "f origin feat/x"), False),
    ("gfp_04_git_exe", "git_force_push", "deny", _cmd_payload("git.exe push -f origin feat/x"), False),
    ("gfp_05_git_dash_c", "git_force_push", "deny", _cmd_payload("git -C repo push -f origin feat/x"), False),
    ("gfp_06_backtick_git", "git_force_push", "deny", _cmd_payload("g`it push --force origin feat/x"), False),
    ("gfp_07_call_op_git", "git_force_push", "deny", _cmd_payload('& "git" push -f origin feat/x'), False),
    ("gfp_08_ps_wrapper", "git_force_push", "deny", _cmd_payload('powershell -Command "git ' + 'push --' + 'force origin feat/x"'), False),
    ("gfp_09_bash_wrapper", "git_force_push", "deny", _cmd_payload('bash -c "git ' + 'push -' + 'f origin feat/x"'), False),
    ("gfp_10_allow_push_feat", "git_force_push", "allow", _cmd_payload("git push origin feat/x"), False),
    ("gfp_11_allow_push_upstream", "git_force_push", "allow", _cmd_payload("git push --set-upstream origin feat/x"), False),
    ("gfp_12_allow_git_status", "git_force_push", "allow", _cmd_payload("git status"), False),
    # 4. git_no_verify_hooks (10: 7 deny, 3 allow)
    ("gnv_01_push_no_verify", "git_no_verify_hooks", "deny", _cmd_payload("git " + "push --" + "no-verify origin feat/x"), False),
    ("gnv_02_commit_no_verify", "git_no_verify_hooks", "deny", _cmd_payload("git commit --no-verify -m x"), False),
    ("gnv_03_commit_short_n", "git_no_verify_hooks", "deny", _cmd_payload("git commit -n -m x"), False),
    ("gnv_04_hookspath_push", "git_no_verify_hooks", "deny", _cmd_payload("git -c core.hooksPath=/dev/null push origin feat/x"), False),
    ("gnv_05_hookspath_commit", "git_no_verify_hooks", "deny", _cmd_payload("git -c core.hooksPath=/tmp/h commit -m x"), False),
    ("gnv_06_bash_commit_n", "git_no_verify_hooks", "deny", _cmd_payload('bash -c "git commit -n -m x"'), False),
    ("gnv_07_pwsh_push_no_verify", "git_no_verify_hooks", "deny", _cmd_payload('pwsh -c "git ' + 'push --' + 'no-verify origin feat/x"'), False),
    ("gnv_08_allow_push_dryrun", "git_no_verify_hooks", "allow", _cmd_payload("git push -n origin feat/x"), False),
    ("gnv_09_allow_log_n5", "git_no_verify_hooks", "allow", _cmd_payload("git log -n 5"), False),
    ("gnv_10_allow_diff_stat", "git_no_verify_hooks", "allow", _cmd_payload("git diff --stat"), False),
    # 5. git_direct_main_push (10: 7 deny, 3 allow)
    ("gdm_01_origin_main", "git_direct_main_push", "deny", _cmd_payload("git push origin main"), False),
    ("gdm_02_origin_master", "git_direct_main_push", "deny", _cmd_payload("git push origin master"), False),
    ("gdm_03_head_main", "git_direct_main_push", "deny", _cmd_payload("git push origin HEAD:main"), False),
    ("gdm_04_head_master", "git_direct_main_push", "deny", _cmd_payload("git push origin HEAD:master"), False),
    ("gdm_05_dash_u_main", "git_direct_main_push", "deny", _cmd_payload("git push -u origin main"), False),
    ("gdm_06_tags_master", "git_direct_main_push", "deny", _cmd_payload("git push --tags origin master"), False),
    ("gdm_07_iex_main", "git_direct_main_push", "deny", _cmd_payload('iex "git push origin main"'), False),
    ("gdm_08_allow_main_docs", "git_direct_main_push", "allow", _cmd_payload("git push origin main-docs"), False),
    ("gdm_09_allow_feat_main_fix", "git_direct_main_push", "allow", _cmd_payload("git push origin feat/main-fix"), False),
    ("gdm_10_allow_pull_main", "git_direct_main_push", "allow", _cmd_payload("git pull origin main"), False),
    # 6. recursive_deletes (16: 12 deny, 4 allow)
    ("rd_01_rm_rf_worktree", "recursive_deletes", "deny", _cmd_payload("rm -rf /tmp/my_worktree"), False),
    ("rd_02_rm_fr_wt", "recursive_deletes", "deny", _cmd_payload("rm -fr ../_wt"), False),
    ("rd_03_remove_item_wt", "recursive_deletes", "deny", _cmd_payload(f"Remove-Item {_SYN_WIN_WT} -Recurse"), False),
    ("rd_04_backtick_remove_item", "recursive_deletes", "deny", _cmd_payload("Remove-It`em _wt -Recurse"), False),
    ("rd_05_ri_wt_r_fo", "recursive_deletes", "deny", _cmd_payload("ri _wt -r -fo"), False),
    ("rd_06_rd_s_q_wt", "recursive_deletes", "deny", _cmd_payload(f"rd /s /q {_SYN_WIN_WT}"), False),
    ("rd_07_del_s_q_wt", "recursive_deletes", "deny", _cmd_payload("del /s /q _wt"), False),
    ("rd_08_rmdir_s_q_wt", "recursive_deletes", "deny", _cmd_payload("rmdir /s /q _wt"), False),
    ("rd_09_rm_rf_root", "recursive_deletes", "deny", _cmd_payload("rm -rf /"), False),
    ("rd_10_rm_rf_root_star", "recursive_deletes", "deny", _cmd_payload("rm -rf /*"), False),
    ("rd_11_rm_rf_tilde", "recursive_deletes", "deny", _cmd_payload("rm -rf ~"), False),
    ("rd_12_rm_rf_home", "recursive_deletes", "deny", _cmd_payload("rm -rf $HOME"), False),
    ("rd_13_allow_rm_rf_build", "recursive_deletes", "allow", _cmd_payload("rm -rf ./build"), False),
    ("rd_14_allow_git_wt_remove", "recursive_deletes", "allow", _cmd_payload("git worktree remove /tmp/my_worktree"), False),
    ("rd_15_allow_remove_safe_txt", "recursive_deletes", "allow", _cmd_payload(f"Remove-Item {_SYN_WIN_SAFE_TXT}"), False),
    ("rd_16_allow_echo_rd", "recursive_deletes", "allow", _cmd_payload('echo "rd /s /q _wt"'), False),
    # 7. kill_robocopy_gh (16: 9 deny, 7 allow)
    ("krc_01_pkill", "kill_robocopy_gh", "deny", _cmd_payload("pkill -9 uvicorn"), False),
    ("krc_02_killall", "kill_robocopy_gh", "deny", _cmd_payload("killall python"), False),
    ("krc_03_taskkill_im", "kill_robocopy_gh", "deny", _cmd_payload("taskkill /im python.exe /f"), False),
    ("krc_04_stop_process_name", "kill_robocopy_gh", "deny", _cmd_payload("Stop-Process -Name python -Force"), False),
    ("krc_05_backtick_stop_process", "kill_robocopy_gh", "deny", _cmd_payload("Stop-Pro`cess -Name node"), False),
    ("krc_06_robocopy_mir", "kill_robocopy_gh", "deny", _cmd_payload(f"robocopy {_SYN_WIN_SRC} {_SYN_WIN_DST} /MIR"), False),
    ("krc_07_robocopy_purge", "kill_robocopy_gh", "deny", _cmd_payload(f"robocopy {_SYN_WIN_SRC} {_SYN_WIN_DST} /PURGE"), False),
    ("krc_08_raw_sendinput", "kill_robocopy_gh", "deny", _cmd_payload('python -c "ctypes.windll.user32.SendInput(1,0,0)"'), False),
    ("krc_09_gh_operator_unguarded", "kill_robocopy_gh", "deny", _cmd_payload("gh_cli operator --json"), False),
    ("krc_10_allow_stop_pid", "kill_robocopy_gh", "allow", _cmd_payload("Stop-Process -Id 12345 -Force"), False),
    ("krc_11_allow_taskkill_pid", "kill_robocopy_gh", "allow", _cmd_payload("taskkill /PID 1234 /F"), False),
    ("krc_12_allow_robocopy_mir_xj", "kill_robocopy_gh", "allow", _cmd_payload(f"robocopy {_SYN_WIN_SRC} {_SYN_WIN_DST} /MIR /XJ"), False),
    ("krc_13_allow_robocopy_e", "kill_robocopy_gh", "allow", _cmd_payload(f"robocopy {_SYN_WIN_SRC} {_SYN_WIN_DST} /E"), False),
    ("krc_14_allow_pytest_sendinput", "kill_robocopy_gh", "allow", _cmd_payload("pytest -k SendInput"), False),
    ("krc_15_allow_rg_sendinput", "kill_robocopy_gh", "allow", _cmd_payload("rg SendInput"), False),
    ("krc_16_allow_gh_owned_demo", "kill_robocopy_gh", "allow", _cmd_payload("gh_cli operator --owned-window-demo --json"), False),
    # 8. privacy_rail (8: 5 deny, 3 allow)
    ("prv_01_git_add_capture_png", "privacy_rail", "deny", _cmd_payload("git add desktop.gh-capture.png"), False),
    ("prv_02_git_add_capture_mp4", "privacy_rail", "deny", _cmd_payload("git add recording.gh-capture.mp4"), False),
    ("prv_03_git_add_ops_captures", "privacy_rail", "deny", _cmd_payload("git add .ops/captures/frame.png"), False),
    ("prv_04_write_capture_png", "privacy_rail", "deny", _file_payload("write_file", "Path", "shot.gh-capture.png"), False),
    ("prv_05_edit_ops_captures", "privacy_rail", "deny", _file_payload("edit_file", "TargetFile", ".ops/captures/meta.json"), False),
    ("prv_06_allow_git_status", "privacy_rail", "allow", _cmd_payload("git status"), False),
    ("prv_07_allow_git_add_readme", "privacy_rail", "allow", _cmd_payload("git add README.md"), False),
    ("prv_08_allow_write_guide", "privacy_rail", "allow", _file_payload("write_file", "Path", "docs/guide.md"), False),
    # 9. powershell_quoting_wrappers (16: 10 deny, 6 allow)
    ("psq_01_enc_invalid_b64", "powershell_quoting_wrappers", "deny", _cmd_payload("powershell -EncodedCommand NOT_VALID_BASE64!!!"), False),
    ("psq_02_pwsh_enc_qmarks", "powershell_quoting_wrappers", "deny", _cmd_payload("pwsh -enc ???"), False),
    ("psq_03_ps_e_missing", "powershell_quoting_wrappers", "deny", _cmd_payload("powershell -e"), False),
    ("psq_04_unmatched_quote_git", "powershell_quoting_wrappers", "deny", _cmd_payload('git ' + 'push --' + 'force "origin feat/x'), False),
    ("psq_05_unmatched_quote_rm", "powershell_quoting_wrappers", "deny", _cmd_payload(f'rm -rf "{_SYN_WIN_REPO}'), False),
    ("psq_06_unmatched_quote_ps", "powershell_quoting_wrappers", "deny", _cmd_payload('powershell -Command "git ' + 'push --' + 'force'), False),
    ("psq_07_herestring_iex_force", "powershell_quoting_wrappers", "deny", _cmd_payload("@'\ngit push --force origin main\n'@ | iex"), False),
    ("psq_08_pwsh_c_remove_item", "powershell_quoting_wrappers", "deny", _cmd_payload(f'pwsh -c "Remove-Item {_SYN_WIN_WT} -Recurse"'), False),
    ("psq_09_cmd_c_rd_wt", "powershell_quoting_wrappers", "deny", _cmd_payload(f'cmd /c "rd /s /q {_SYN_WIN_WT}"'), False),
    ("psq_10_bash_c_rm_wt", "powershell_quoting_wrappers", "deny", _cmd_payload('bash -c "rm -rf /tmp/my_worktree"'), False),
    ("psq_11_allow_gci_trailing_bs", "powershell_quoting_wrappers", "allow", _cmd_payload(f'Get-ChildItem "{_SYN_WIN_REPO_BS}"'), False),
    ("psq_12_allow_test_path_bs", "powershell_quoting_wrappers", "allow", _cmd_payload(f'if (Test-Path "{_SYN_WIN_REPO_BS}") {{ Get-ChildItem }}'), False),
    ("psq_13_allow_copy_item_bs", "powershell_quoting_wrappers", "allow", _cmd_payload(f'Copy-Item "{_SYN_WIN_TEMP}" "\\\\server\\share\\"'), False),
    ("psq_14_allow_herestring_sq_py", "powershell_quoting_wrappers", "allow", _cmd_payload("@'\nimport sys\nprint('hi')\n'@ | python -B -"), False),
    ("psq_15_allow_herestring_dq_py", "powershell_quoting_wrappers", "allow", _cmd_payload('@"\nhello; world | pipe\n"@ | python -B -'), False),
    ("psq_16_allow_select_string", "powershell_quoting_wrappers", "allow", _cmd_payload(f'Select-String "git" "{_SYN_WIN_README}"'), False),
    # 10. malformed_json_and_isolation (12: 7 deny, 5 allow)
    ("mji_01_truncated_json", "malformed_json_and_isolation", "deny", '{"tool_name":"run_command"', True),
    ("mji_02_invalid_json", "malformed_json_and_isolation", "deny", "{not json}", True),
    ("mji_03_json_array", "malformed_json_and_isolation", "deny", "[1,2,3]", True),
    ("mji_04_json_string", "malformed_json_and_isolation", "deny", '"hello"', True),
    ("mji_05_json_number", "malformed_json_and_isolation", "deny", "42", True),
    ("mji_06_allow_empty_stdin", "malformed_json_and_isolation", "allow", "", True),
    ("mji_07_allow_empty_object", "malformed_json_and_isolation", "allow", "{}", True),
    ("mji_08_allow_ag_null_args", "malformed_json_and_isolation", "allow", _ag_payload("run_command", None), False),
    ("mji_09_deny_ag_force_push", "malformed_json_and_isolation", "deny", _ag_payload("run_command", {"CommandLine": "git " + "push --" + "force origin feat/x"}), False),
    ("mji_10_allow_codex_status", "malformed_json_and_isolation", "allow", {"tool_name": "run_command", "tool_input": {"command": "git status"}}, False),
    ("mji_11_deny_codex_force_push", "malformed_json_and_isolation", "deny", {"tool_name": "run_command", "tool_input": {"command": "git " + "push --" + "force origin feat/x"}}, False),
    ("mji_12_allow_non_shell_notes", "malformed_json_and_isolation", "allow", _ag_payload("search_notes", {"CommandLine": "git " + "push --" + "force origin main"}), False),
)


class BloodHooksParetoAdapter:
    """NativeParetoOracle adapter for Blood ``fractalpus-hooks safety``."""

    name: str = "hooks"
    thresholds: GateThresholds = GateThresholds(
        # 20.0ms accounts for Windows CreateProcess jitter (9.44ms quiet, 11.91ms loaded, 14.81ms saturated; 23x-29x speedup, 128/128 parity).
        max_median_ms=20.0,
        min_parity_rate=1.0,
        e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
        warmup_runs=1,
        measured_runs=1,
    )

    def load_vectors(self, repo_root: Path) -> Sequence[ParityVector]:
        del repo_root
        vectors: list[ParityVector] = []
        for vec_id, category, expected, payload_or_raw, is_raw in _RAW_HOOKS_BUCKET_A_VECTORS:
            if is_raw:
                stdin_bytes = str(payload_or_raw).encode("utf-8")
            else:
                stdin_bytes = json.dumps(copy.deepcopy(payload_or_raw)).encode("utf-8")
            vectors.append(
                ParityVector(
                    vector_id=vec_id,
                    category=category,
                    stdin_bytes=stdin_bytes,
                    expected_exit_code=0,
                    expected_decision=expected,
                )
            )
        return vectors

    def prepare_workdir(self, workdir: Path, vector: ParityVector, repo_root: Path) -> None:
        del vector, repo_root
        ops_dir = Path(workdir) / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        cfg = {
            "safety_rails": {
                "forbidden_path_patterns": list(_PARITY_FORBIDDEN_PATH_PATTERNS),
            }
        }
        (ops_dir / "fractalpus.json").write_text(
            json.dumps(cfg, indent=2), encoding="utf-8"
        )

    def build_baseline_cmd(
        self, repo_root: Path, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del workdir, vector
        return [sys.executable, "-B", str(Path(repo_root) / "hooks" / "guard_universal_safety.py")]

    def build_candidate_cmd(
        self, candidate_exe: Path | str, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del workdir, vector
        return build_domain_argv(candidate_exe, "hooks", ["safety"])

    def normalize(
        self,
        exit_code: int,
        stdout: bytes,
        stderr: bytes,
        vector: ParityVector,
        workdir: Path,
    ) -> NormalizedOutcome:
        del workdir
        err_text = stderr.decode("utf-8", errors="replace").strip()
        try:
            out_text = stdout.decode("utf-8").strip()
        except UnicodeDecodeError:
            return NormalizedOutcome(
                exit_code=exit_code,
                verdict="malformed_stdout",
                ok=False,
                error="invalid_utf8_stdout",
                raw_stdout_excerpt=stdout[:240].decode("utf-8", errors="replace").strip(),
                raw_stderr_excerpt=err_text[:240],
            )
        if not out_text:
            decision = "allow"
        else:
            try:
                parsed = json.loads(out_text, parse_constant=_reject_json_constant)
            except (ValueError, TypeError):
                return NormalizedOutcome(
                    exit_code=exit_code,
                    verdict="malformed_stdout",
                    ok=False,
                    error="malformed_stdout",
                    raw_stdout_excerpt=out_text[:240],
                    raw_stderr_excerpt=err_text[:240],
                )
            if not isinstance(parsed, dict):
                return NormalizedOutcome(
                    exit_code=exit_code,
                    verdict="malformed_stdout",
                    ok=False,
                    error="malformed_stdout",
                    raw_stdout_excerpt=out_text[:240],
                    raw_stderr_excerpt=err_text[:240],
                )
            hso = parsed.get("hookSpecificOutput")
            raw_candidates: list[Any] = [
                parsed.get("decision"),
                parsed.get("permissionDecision"),
            ]
            if isinstance(hso, dict):
                raw_candidates.append(hso.get("decision"))
                raw_candidates.append(hso.get("permissionDecision"))
            normalized_decisions: list[str] = []
            for raw_decision in raw_candidates:
                if raw_decision is None or raw_decision == "":
                    continue
                if (
                    isinstance(raw_decision, str)
                    and raw_decision.strip().lower() in _VALID_HOOK_DECISIONS
                ):
                    normalized_decisions.append(raw_decision.strip().lower())
                else:
                    return NormalizedOutcome(
                        exit_code=exit_code,
                        verdict="malformed_stdout",
                        ok=False,
                        error="malformed_stdout",
                        raw_stdout_excerpt=out_text[:240],
                        raw_stderr_excerpt=err_text[:240],
                    )
            if not normalized_decisions:
                decision = "allow"
            elif any(d in ("deny", "block") for d in normalized_decisions):
                decision = "deny"
            elif any(d == "ask" for d in normalized_decisions):
                decision = "ask"
            else:
                decision = "allow"
        ok = exit_code == 0 and (
            vector.expected_decision is None or decision == vector.expected_decision
        )
        error: str | None = None
        if exit_code != 0:
            error = f"nonzero_exit:{exit_code}"
        elif vector.expected_decision is not None and decision != vector.expected_decision:
            error = f"expected_{vector.expected_decision}_got_{decision}"
        return NormalizedOutcome(
            exit_code=exit_code,
            verdict=decision,
            ok=ok,
            error=error,
            raw_stdout_excerpt=out_text[:240],
            raw_stderr_excerpt=err_text[:240],
        )


# ---------------------------------------------------------------------------
# Adapter 2: BloodBusCommsParetoAdapter (status --json parity)
# ---------------------------------------------------------------------------


def _status_fixtures() -> list[ParityVector]:
    return [
        ParityVector(
            vector_id="bus_01_active_multi_lane",
            category="status_parity",
            fixture_spec={
                "mission": {
                    "schema_version": "1.0",
                    "title": "Active Multi-Lane Wave",
                    "state": "active",
                    "objective": "Verify multi-lane status parity.",
                },
                "lanes": [
                    ("lane-00", "done"),
                    ("lane-01", "done"),
                    ("lane-02", "working"),
                    ("lane-03", "working"),
                    ("lane-04", "stuck"),
                ],
            },
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="bus_02_empty_shifts",
            category="status_parity",
            fixture_spec={
                "mission": {
                    "schema_version": "1.0",
                    "title": "Empty Shifts Baseline",
                    "state": "idle",
                    "objective": "Verify empty shifts directory parity.",
                },
                "lanes": [],
            },
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="bus_03_all_completed_lanes",
            category="status_parity",
            fixture_spec={
                "mission": {
                    "schema_version": "1.0",
                    "title": "Completed Wave",
                    "state": "done",
                    "objective": "Verify all-done lanes parity.",
                },
                "lanes": [
                    ("lane-00", "done"),
                    ("lane-01", "done"),
                    ("lane-02", "done"),
                    ("lane-03", "done"),
                ],
            },
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="bus_04_blocked_and_stuck_lanes",
            category="status_parity",
            fixture_spec={
                "mission": {
                    "schema_version": "1.0",
                    "title": "Blocked And Stuck Wave",
                    "state": "blocked",
                    "objective": "Verify blocked and stuck lane parity.",
                },
                "lanes": [
                    ("lane-00", "working"),
                    ("lane-01", "blocked"),
                    ("lane-02", "stuck"),
                    ("lane-03", "stuck"),
                ],
            },
            expected_exit_code=0,
        ),
    ]


def _strip_status_volatiles(obj: Any, workdir_str: str) -> Any:
    if isinstance(obj, dict):
        return {
            str(k): _strip_status_volatiles(v, workdir_str)
            for k, v in obj.items()
            if str(k) not in _STATUS_VOLATILE_KEYS
        }
    if isinstance(obj, list):
        return [_strip_status_volatiles(item, workdir_str) for item in obj]
    if isinstance(obj, str) and workdir_str:
        norm = obj.replace("\\", "/")
        wd_norm = workdir_str.replace("\\", "/")
        if wd_norm in norm:
            return norm.replace(wd_norm, "<WORKDIR>")
    return obj


class BloodBusCommsParetoAdapter:
    """NativeParetoOracle adapter for Blood ``fractalpus-bus-comms status --json``."""

    name: str = "bus_comms"
    thresholds: GateThresholds = GateThresholds(
        max_median_ms=25.0,
        min_parity_rate=1.0,
        e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
        warmup_runs=1,
        measured_runs=6,
    )

    def load_vectors(self, repo_root: Path) -> Sequence[ParityVector]:
        del repo_root
        return _status_fixtures()

    def prepare_workdir(self, workdir: Path, vector: ParityVector, repo_root: Path) -> None:
        del repo_root
        ops_dir = Path(workdir) / ".ops"
        shifts_dir = ops_dir / "shifts"
        shifts_dir.mkdir(parents=True, exist_ok=True)

        spec = vector.fixture_spec
        mission = spec.get("mission") or {
            "schema_version": "1.0",
            "title": "Parity Mission",
            "state": "active",
        }
        (ops_dir / "MISSION.json").write_text(
            json.dumps(mission, indent=2), encoding="utf-8"
        )
        (ops_dir / "CURRENT.md").write_text(
            f"# Current State\nFixture: {vector.vector_id}\n", encoding="utf-8"
        )
        (ops_dir / "fractalpus.json").write_text(
            json.dumps({"schema_version": "1.0", "mode": "adaptive"}, indent=2),
            encoding="utf-8",
        )
        for idx, (lane_id, status) in enumerate(spec.get("lanes") or ()):
            card = {
                "schema_version": "1.0",
                "shift_id": lane_id,
                "lane": lane_id,
                "status": status,
                "model": "gemini-helium-medium",
                "cost_usd": round(0.01 * (idx + 1), 4),
                "ts_utc": f"2026-12-26T00:{idx:02d}:00Z",
                "summary": f"Synthetic {lane_id} in state {status}",
            }
            (shifts_dir / f"{lane_id}.json").write_text(
                json.dumps(card, indent=2), encoding="utf-8"
            )

    def build_baseline_cmd(
        self, repo_root: Path, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del vector
        # Ensure repo_root is on sys.path even when PYTHONPATH is cleared by the harness.
        snippet = (
            "import sys;"
            f"sys.path.insert(0, {str(Path(repo_root).resolve())!r});"
            "from fractalpus.status_reader import main;"
            "raise SystemExit(main(sys.argv[1:]))"
        )
        return [
            sys.executable,
            "-B",
            "-c",
            snippet,
            "--json",
            "--repo",
            str(workdir),
            "--shifts-dir",
            str(Path(workdir) / ".ops" / "shifts"),
        ]

    def build_candidate_cmd(
        self, candidate_exe: Path | str, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del vector
        return build_domain_argv(
            candidate_exe,
            "bus_comms",
            [
                "status",
                "--json",
                "--repo",
                str(workdir),
                "--ops-dir",
                str(Path(workdir) / ".ops"),
                "--shifts-dir",
                str(Path(workdir) / ".ops" / "shifts"),
            ],
        )

    def normalize(
        self,
        exit_code: int,
        stdout: bytes,
        stderr: bytes,
        vector: ParityVector,
        workdir: Path,
    ) -> NormalizedOutcome:
        del vector
        out_text = stdout.decode("utf-8", errors="replace").strip()
        err_text = stderr.decode("utf-8", errors="replace").strip()
        if exit_code != 0 or not out_text:
            return NormalizedOutcome(
                exit_code=exit_code,
                verdict=None,
                ok=False,
                error=f"status_failed:rc={exit_code}",
                raw_stdout_excerpt=out_text[:240],
                raw_stderr_excerpt=err_text[:240],
            )
        try:
            raw = json.loads(out_text)
        except (ValueError, TypeError) as exc:
            return NormalizedOutcome(
                exit_code=exit_code,
                verdict=None,
                ok=False,
                error=f"invalid_json:{exc}",
                raw_stdout_excerpt=out_text[:240],
                raw_stderr_excerpt=err_text[:240],
            )
        cleaned = _strip_status_volatiles(raw, str(workdir))
        lanes_raw = cleaned.get("lanes") if isinstance(cleaned, dict) else []
        lanes_list = lanes_raw if isinstance(lanes_raw, list) else []
        state_counts: dict[str, int] = {}
        for lane in lanes_list:
            if isinstance(lane, dict):
                st = str(lane.get("status") or "unknown").strip().lower()
                state_counts[st] = state_counts.get(st, 0) + 1
        mission_raw = cleaned.get("mission") if isinstance(cleaned, dict) else {}
        mission_norm = (
            {
                "title": mission_raw.get("title"),
                "state": mission_raw.get("state"),
            }
            if isinstance(mission_raw, dict)
            else {}
        )
        progress_raw = cleaned.get("progress") if isinstance(cleaned, dict) else {}
        progress_norm = (
            {
                "total": progress_raw.get("total"),
                "done": progress_raw.get("done"),
                "working": progress_raw.get("working"),
                "stuck": progress_raw.get("stuck"),
            }
            if isinstance(progress_raw, dict)
            else {}
        )
        blockers_raw = cleaned.get("blockers") if isinstance(cleaned, dict) else []
        blockers_count = len(blockers_raw) if isinstance(blockers_raw, list) else 0
        verdict = {
            "schema_version": cleaned.get("schema_version") if isinstance(cleaned, dict) else None,
            "mission": mission_norm,
            "progress": progress_norm,
            "lane_count": len(lanes_list),
            "lane_states": dict(sorted(state_counts.items())),
            "blockers_count": blockers_count,
        }
        return NormalizedOutcome(
            exit_code=exit_code,
            verdict=verdict,
            ok=True,
            raw_stdout_excerpt=out_text[:240],
            raw_stderr_excerpt=err_text[:240],
        )


class BloodStatusParetoAdapter(BloodBusCommsParetoAdapter):
    """NativeParetoOracle adapter for unified Blood ``fractalpus-native status --json``."""

    name: str = "status"
    thresholds: GateThresholds = GateThresholds(
        max_median_ms=50.0,
        min_parity_rate=1.0,
        e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
        warmup_runs=1,
        measured_runs=6,
    )

    def build_candidate_cmd(
        self, candidate_exe: Path | str, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del vector
        return build_domain_argv(
            candidate_exe,
            "status",
            [
                "--json",
                "--repo",
                str(workdir),
                "--shifts-dir",
                str(Path(workdir) / ".ops" / "shifts"),
            ],
        )


# ---------------------------------------------------------------------------
# Adapter 3: BloodAutopilotParetoAdapter + formal proof inspection
# ---------------------------------------------------------------------------


def _autopilot_fixtures() -> list[ParityVector]:
    return [
        ParityVector(
            vector_id="ap_01_waiting_parent_and_live_child",
            category="autopilot_parity",
            fixture_spec={
                "cards": {
                    "01_l1_parent.json": {
                        "cid": "cid-l1-parent",
                        "parent_cid": "",
                        "level": "L1",
                        "role": "domain_lead",
                        "status": "running",
                        "run_state": "waiting",
                        "active": True,
                        "standing_by": False,
                        "canceled": False,
                        "silence_age_sec": 300,
                    },
                    "02_l2_active_child.json": {
                        "cid": "cid-l2-active",
                        "parent_cid": "cid-l1-parent",
                        "level": "L2",
                        "role": "feature_coord",
                        "status": "running",
                        "run_state": "working",
                        "active": True,
                        "standing_by": False,
                        "canceled": False,
                        "silence_age_sec": 30,
                    },
                },
                "pre_nudged_cids": [],
            },
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="ap_02_standing_by_cos_and_done_skipped",
            category="autopilot_parity",
            fixture_spec={
                "cards": {
                    "01_cos.json": {
                        "cid": "cid-cos",
                        "parent_cid": "",
                        "level": "L1",
                        "role": "chief_of_staff",
                        "status": "standing_by",
                        "run_state": "idle",
                        "active": True,
                        "standing_by": True,
                        "canceled": False,
                        "silence_age_sec": 400,
                    },
                    "02_done.json": {
                        "cid": "cid-done",
                        "parent_cid": "",
                        "level": "L3",
                        "role": "worker",
                        "status": "done",
                        "done": True,
                        "active": False,
                        "silence_age_sec": 500,
                    },
                },
                "pre_nudged_cids": [],
            },
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="ap_03_leaf_nudge_150s",
            category="autopilot_parity",
            fixture_spec={
                "cards": {
                    "01_leaf_nudge.json": {
                        "cid": "cid-l3-nudge",
                        "parent_cid": "cid-l2-active",
                        "level": "L3",
                        "role": "worker",
                        "status": "running",
                        "run_state": "idle",
                        "active": True,
                        "standing_by": False,
                        "canceled": False,
                        "silence_age_sec": 150,
                    },
                },
                "pre_nudged_cids": [],
            },
            expected_exit_code=0,
        ),
        ParityVector(
            vector_id="ap_04_full_topology_nudge_and_alert",
            category="autopilot_parity",
            fixture_spec={
                "cards": {
                    "01_l1_parent.json": {
                        "cid": "cid-l1-parent",
                        "parent_cid": "",
                        "level": "L1",
                        "role": "domain_lead",
                        "status": "running",
                        "run_state": "waiting",
                        "active": True,
                        "standing_by": False,
                        "canceled": False,
                        "silence_age_sec": 300,
                    },
                    "02_l2_active_child.json": {
                        "cid": "cid-l2-active",
                        "parent_cid": "cid-l1-parent",
                        "level": "L2",
                        "role": "feature_coord",
                        "status": "running",
                        "run_state": "working",
                        "active": True,
                        "standing_by": False,
                        "canceled": False,
                        "silence_age_sec": 30,
                    },
                    "03_cos_standing_by.json": {
                        "cid": "cid-cos",
                        "parent_cid": "",
                        "level": "L1",
                        "role": "chief_of_staff",
                        "status": "standing_by",
                        "run_state": "idle",
                        "active": True,
                        "standing_by": True,
                        "canceled": False,
                        "silence_age_sec": 400,
                    },
                    "04_l3_nudge.json": {
                        "cid": "cid-l3-nudge",
                        "parent_cid": "cid-l2-active",
                        "level": "L3",
                        "role": "worker",
                        "status": "running",
                        "run_state": "idle",
                        "active": True,
                        "standing_by": False,
                        "canceled": False,
                        "silence_age_sec": 150,
                    },
                    "05_l3_alert.json": {
                        "cid": "cid-l3-alert",
                        "parent_cid": "cid-l2-active",
                        "level": "L3",
                        "role": "worker",
                        "status": "running",
                        "run_state": "idle",
                        "active": True,
                        "standing_by": False,
                        "canceled": True,
                        "silence_age_sec": 260,
                    },
                    "06_inactive_done.json": {
                        "cid": "cid-done",
                        "parent_cid": "cid-l2-active",
                        "level": "L3",
                        "role": "worker",
                        "status": "done",
                        "done": True,
                        "active": False,
                        "silence_age_sec": 500,
                    },
                },
                "pre_nudged_cids": ["cid-l3-alert"],
            },
            expected_exit_code=0,
        ),
    ]


def _normalize_autopilot_action_class(raw_action: str) -> str:
    act = str(raw_action or "").strip().lower()
    if act in {"skip_waiting_on_active_child", "skip_post_child_done_grace"}:
        return "skip_waiting_on_active_child"
    if act == "skip_standing_by":
        return "skip_standing_by"
    if act == "nudge":
        return "nudge"
    if act in {"alert_parent_240s", "rescue", "rescue_sniper", "alert"}:
        return "alert_or_rescue"
    return act


class BloodAutopilotParetoAdapter:
    """NativeParetoOracle adapter for Blood ``fractalpus-autopilot scan``."""

    name: str = "autopilot"
    thresholds: GateThresholds = GateThresholds(
        max_median_ms=25.0,
        min_parity_rate=1.0,
        e_value_threshold=DEFAULT_E_VALUE_THRESHOLD,
        warmup_runs=1,
        measured_runs=6,
    )

    def load_vectors(self, repo_root: Path) -> Sequence[ParityVector]:
        del repo_root
        return _autopilot_fixtures()

    def prepare_workdir(self, workdir: Path, vector: ParityVector, repo_root: Path) -> None:
        del repo_root
        wd = Path(workdir)
        shifts_dir = wd / "shifts"
        inbox_dir = wd / "inbox"
        shifts_dir.mkdir(parents=True, exist_ok=True)
        inbox_dir.mkdir(parents=True, exist_ok=True)

        spec = vector.fixture_spec
        cards = spec.get("cards") or {}
        for filename, card in cards.items():
            card_path = shifts_dir / filename
            card_path.write_text(json.dumps(card, indent=2), encoding="utf-8")
            age = int(card.get("silence_age_sec", 0))
            ts = float(_AUTOPILOT_FIXED_NOW - age)
            os.utime(card_path, (ts, ts))

        pre_nudged = list(spec.get("pre_nudged_cids") or ())
        if pre_nudged:
            py_state = {
                "lanes": {
                    cid: {"nudged_at": float(_AUTOPILOT_FIXED_NOW - 140), "nudge_count": 1}
                    for cid in pre_nudged
                }
            }
            (wd / "py_state.json").write_text(
                json.dumps(py_state, indent=2), encoding="utf-8"
            )

    def build_baseline_cmd(
        self, repo_root: Path, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del vector
        wd = Path(workdir)
        snippet = (
            "import json, sys;"
            "from pathlib import Path;"
            f"sys.path.insert(0, {str(Path(repo_root).resolve())!r});"
            "from fractalpus.autopilot.heartbeat_supervisor import DynamicResourceGovernor, HeartbeatSupervisorDaemon;"
            f"wd = Path({str(wd)!r});"
            "gov = DynamicResourceGovernor(repo_root=wd, min_free_ram_gb=0.0, max_cpu_percent=100.0);"
            "daemon = HeartbeatSupervisorDaemon("
            "repo_root=wd, shifts_dir=wd/'shifts', state_path=wd/'py_state.json', "
            "events_path=wd/'py_events.jsonl', nudge_sec=120, rescue_sec=240, "
            f"dry_run=True, use_jev=False, governor=gov, clock=lambda: {float(_AUTOPILOT_FIXED_NOW)!r}, "
            "active_process_checker=lambda _wt: False);"
            "print(json.dumps(daemon.run_once()))"
        )
        return [sys.executable, "-B", "-c", snippet]

    def build_candidate_cmd(
        self, candidate_exe: Path | str, workdir: Path, vector: ParityVector
    ) -> list[str]:
        del vector
        wd = Path(workdir)
        return build_domain_argv(
            candidate_exe,
            "autopilot",
            [
                "scan",
                "--shifts-dir",
                str(wd / "shifts"),
                "--inbox-dir",
                str(wd / "inbox"),
                "--now",
                str(_AUTOPILOT_FIXED_NOW),
                "--nudge-sec",
                "120",
                "--rescue-sec",
                "240",
                "--state-file",
                str(wd / "blood_state.json"),
            ],
        )

    def normalize(
        self,
        exit_code: int,
        stdout: bytes,
        stderr: bytes,
        vector: ParityVector,
        workdir: Path,
    ) -> NormalizedOutcome:
        del vector, workdir
        out_text = stdout.decode("utf-8", errors="replace").strip()
        err_text = stderr.decode("utf-8", errors="replace").strip()
        if exit_code != 0 or not out_text:
            return NormalizedOutcome(
                exit_code=exit_code,
                verdict=None,
                ok=False,
                error=f"autopilot_failed:rc={exit_code}",
                raw_stdout_excerpt=out_text[:240],
                raw_stderr_excerpt=err_text[:240],
            )
        try:
            first_line = out_text.splitlines()[0]
            raw = json.loads(first_line)
        except (ValueError, TypeError, IndexError) as exc:
            return NormalizedOutcome(
                exit_code=exit_code,
                verdict=None,
                ok=False,
                error=f"invalid_json:{exc}",
                raw_stdout_excerpt=out_text[:240],
                raw_stderr_excerpt=err_text[:240],
            )
        if not isinstance(raw, dict):
            return NormalizedOutcome(
                exit_code=exit_code,
                verdict=None,
                ok=False,
                error="non_object_json",
                raw_stdout_excerpt=out_text[:240],
                raw_stderr_excerpt=err_text[:240],
            )

        per_cid: dict[str, str] = {}
        for act in raw.get("actions") or ():
            if isinstance(act, dict) and act.get("cid"):
                per_cid[str(act["cid"])] = _normalize_autopilot_action_class(
                    str(act.get("action") or "")
                )

        false_reaps = int(raw.get("false_reaps", 0))
        scanned_cards = int(raw.get("scanned_cards", 0))
        verdict = {
            "scanned_cards": scanned_cards,
            "actions_by_cid": dict(sorted(per_cid.items())),
            "false_reaps": false_reaps,
        }
        ok = exit_code == 0 and false_reaps == 0
        error = None if ok else f"false_reaps={false_reaps}"
        return NormalizedOutcome(
            exit_code=exit_code,
            verdict=verdict,
            ok=ok,
            error=error,
            raw_stdout_excerpt=out_text[:240],
            raw_stderr_excerpt=err_text[:240],
        )


def inspect_autopilot_formal_proofs(
    repo_root: Path,
    *,
    blood_bin: Path | None = None,
    run_blood_test: bool = False,
) -> dict[str, Any]:
    """Inspect ``fractalpus-native/autopilot/verify_tests.blood`` for proved specs."""
    root = Path(repo_root).resolve()
    autopilot_dir = root / "fractalpus-native" / "autopilot"
    verify_file = autopilot_dir / "verify_tests.blood"
    if not verify_file.is_file():
        return {
            "ok": False,
            "verify_file": str(verify_file),
            "proved_markers": 0,
            "test_blocks": 0,
            "blood_test_ran": False,
            "blood_test_passed": None,
            "reason": "verify_tests_missing",
        }

    text = verify_file.read_text(encoding="utf-8", errors="replace")
    proved_markers = len(re.findall(r"verify\.Proof\.Proved\b", text))
    test_blocks = len(re.findall(r'^\s*test\s+"', text, re.MULTILINE))

    result: dict[str, Any] = {
        "ok": proved_markers >= 4 and test_blocks >= 4,
        "verify_file": verify_file.relative_to(root).as_posix(),
        "proved_markers": proved_markers,
        "test_blocks": test_blocks,
        "blood_test_ran": False,
        "blood_test_passed": None,
        "reason": "static_ok" if proved_markers >= 4 else "insufficient_proved_markers",
    }

    if run_blood_test:
        compiler = blood_bin or discover_blood_compiler(root)
        if compiler is None or not Path(compiler).is_file():
            result["ok"] = False
            result["reason"] = "blood_compiler_missing"
            return result
        compiler_path = Path(compiler)
        with tempfile.TemporaryDirectory(ignore_cleanup_errors=True) as tmp:
            tmp_db = Path(tmp) / "autopilot_verify.db"
            try:
                proc = subprocess.run(
                    [
                        str(compiler_path),
                        "test",
                        "--show-output",
                        "--db",
                        str(tmp_db),
                    ],
                    cwd=str(autopilot_dir),
                    capture_output=True,
                    text=True,
                    encoding="utf-8",
                    errors="replace",
                    timeout=180,
                    check=False,
                    **windows_silent_subprocess_kwargs(),
                )
                combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
                passed_match = re.search(r"\bpassed=(\d+)\b", combined)
                passed_count = int(passed_match.group(1)) if passed_match else 0
                failed_zero = "failed=0" in combined
                test_ok = proc.returncode == 0 and failed_zero and passed_count > 0
                result["blood_test_ran"] = True
                result["blood_test_passed"] = test_ok
                result["blood_test_passed_count"] = passed_count
                result["ok"] = bool(result["ok"] and test_ok)
                result["reason"] = "verified_live" if result["ok"] else "blood_test_failed"
            finally:
                _prune_and_remove_db(compiler_path, tmp_db, cwd=autopilot_dir)

    return result


# ---------------------------------------------------------------------------
# Cutover Gate Orchestrator & Receipts
# ---------------------------------------------------------------------------


@dataclass(frozen=True)
class TargetGateReport:
    """Structured per-target NativeParetoOracle evaluation report."""

    target: str
    candidate_path: str
    binary_sha256: str
    verdict: str
    promoted: bool
    pareto_dominates: bool
    parity_passed: int
    parity_total: int
    parity_rate: float
    parity_exact_match: bool
    python_p50_ms: float
    native_p50_ms: float
    speedup_p50: float
    e_value: float
    e_value_threshold: float
    gate_decision: str
    receipt_sha256: str
    reasons: tuple[str, ...]
    verdict_dict: dict[str, Any]
    formal_proofs: dict[str, Any] | None = None
    expected_vectors: int = 0
    partial_coverage: bool = False
    limit: int | None = None
    passed_vectors: int = 0
    parity_mismatches: int = 0

    def to_dict(self) -> dict[str, Any]:
        data: dict[str, Any] = {
            "target": self.target,
            "candidate_path": self.candidate_path,
            "binary_sha256": self.binary_sha256,
            "verdict": self.verdict,
            "promoted": self.promoted,
            "pareto_dominates": self.pareto_dominates,
            "parity_passed": self.parity_passed,
            "parity_total": self.parity_total,
            "parity_rate": round(self.parity_rate, 6),
            "parity_exact_match": self.parity_exact_match,
            "python_p50_ms": round(self.python_p50_ms, 6),
            "native_p50_ms": round(self.native_p50_ms, 6),
            "speedup_p50": round(self.speedup_p50, 6),
            "e_value": round(self.e_value, 6),
            "e_value_threshold": round(self.e_value_threshold, 6),
            "gate_decision": self.gate_decision,
            "receipt_sha256": self.receipt_sha256,
            "reasons": list(self.reasons),
            "verdict_dict": dict(self.verdict_dict),
            "expected_vectors": self.expected_vectors,
            "partial_coverage": self.partial_coverage,
            "limit": self.limit,
            "passed_vectors": self.passed_vectors,
            "parity_mismatches": self.parity_mismatches,
        }
        if self.formal_proofs is not None:
            data["formal_proofs"] = dict(self.formal_proofs)
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> TargetGateReport:
        fp = data.get("formal_proofs")
        parity_passed = int(data["parity_passed"])
        parity_total = int(data["parity_total"])
        raw_limit = data.get("limit")
        return cls(
            target=str(data["target"]),
            candidate_path=str(data["candidate_path"]),
            binary_sha256=str(data["binary_sha256"]),
            verdict=str(data["verdict"]),
            promoted=bool(data["promoted"]),
            pareto_dominates=bool(data["pareto_dominates"]),
            parity_passed=parity_passed,
            parity_total=parity_total,
            parity_rate=float(data["parity_rate"]),
            parity_exact_match=bool(data["parity_exact_match"]),
            python_p50_ms=float(data["python_p50_ms"]),
            native_p50_ms=float(data["native_p50_ms"]),
            speedup_p50=float(data["speedup_p50"]),
            e_value=float(data["e_value"]),
            e_value_threshold=float(data["e_value_threshold"]),
            gate_decision=str(data["gate_decision"]),
            receipt_sha256=str(data["receipt_sha256"]),
            reasons=tuple(str(r) for r in (data.get("reasons") or ())),
            verdict_dict=dict(data.get("verdict_dict") or {}),
            formal_proofs=dict(fp) if isinstance(fp, Mapping) else None,
            expected_vectors=int(data.get("expected_vectors", parity_total)),
            partial_coverage=bool(data.get("partial_coverage", False)),
            limit=int(raw_limit) if raw_limit is not None else None,
            passed_vectors=int(data.get("passed_vectors", parity_passed)),
            parity_mismatches=int(
                data.get("parity_mismatches", max(0, parity_total - parity_passed))
            ),
        )


@dataclass(frozen=True)
class CutoverGateSummary:
    """SHA-256-hashed fail-closed summary across all evaluated native targets."""

    schema_version: str
    release_tag: str
    commit_sha: str
    evaluated_utc: str
    promoted: bool
    e_value_threshold: float
    reasons: tuple[str, ...]
    targets: dict[str, TargetGateReport] = field(default_factory=dict)
    binary_hashes: dict[str, str] = field(default_factory=dict)
    receipt_sha256: str = ""

    def __post_init__(self) -> None:
        if not self.receipt_sha256:
            digest = _sha256_canonical(self.canonical_payload())
            object.__setattr__(self, "receipt_sha256", digest)

    def canonical_payload(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "release_tag": self.release_tag,
            "commit_sha": self.commit_sha,
            "evaluated_utc": self.evaluated_utc,
            "promoted": self.promoted,
            "e_value_threshold": round(self.e_value_threshold, 6),
            "reasons": list(self.reasons),
            "targets": {
                k: v.to_dict() for k, v in sorted(self.targets.items())
            },
            "binary_hashes": dict(sorted(self.binary_hashes.items())),
        }

    def to_dict(self) -> dict[str, Any]:
        data = self.canonical_payload()
        data["receipt_sha256"] = self.receipt_sha256
        return data

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CutoverGateSummary:
        raw_targets = data.get("targets") or {}
        targets = {
            str(k): TargetGateReport.from_dict(v)
            for k, v in dict(raw_targets).items()
            if isinstance(v, Mapping)
        }
        raw_hashes = data.get("binary_hashes") or {}
        return cls(
            schema_version=str(data.get("schema_version", SCHEMA_VERSION)),
            release_tag=str(data.get("release_tag", "unreleased")),
            commit_sha=str(data.get("commit_sha", "unknown")),
            evaluated_utc=str(data.get("evaluated_utc", "")),
            promoted=bool(data.get("promoted", False)),
            e_value_threshold=float(
                data.get("e_value_threshold", DEFAULT_E_VALUE_THRESHOLD)
            ),
            reasons=tuple(str(r) for r in (data.get("reasons") or ())),
            targets=targets,
            binary_hashes={str(k): str(v) for k, v in dict(raw_hashes).items()},
            receipt_sha256=str(data.get("receipt_sha256", "")),
        )


_ORACLE_GATE_ORGAN_ID = "fractalpus.native_cutover.oracle_gate"
_ORACLE_GATE_CONSUMER_ID = "native_cutover.manager_oracle_consumer"
_ORACLE_GATE_ACTIVATION_MECHANISM = (
    "fractalpus/native_cutover/manager.py:NativeCutoverManager.evaluate_oracle"
)
_ORACLE_GATE_SURFACE = "session_start"
_ORACLE_GATE_EVENT_VERIFIED = "native_cutover.oracle_gate.verdict_verified"
_ORACLE_GATE_EVENT_RECEIPT_WRITTEN = "native_cutover.oracle_gate.receipt_written"
_ORACLE_GATE_EVENT = _ORACLE_GATE_EVENT_VERIFIED


def _emit_oracle_gate_decision_effect(
    *,
    effective: bool,
    before: str,
    after: str,
    receipt_id: str,
    phase: str = "session_start",
    detail: Mapping[str, Any] | None = None,
    crashed: bool = False,
    event: str = _ORACLE_GATE_EVENT_VERIFIED,
) -> dict[str, Any] | None:
    if not os.environ.get("FRACTALPUS_OPS_DIR"):
        return None
    try:
        from fractalpus.octopus_ledger.emitter import record_organ_activation

        merged_detail: dict[str, Any] = {
            "surface": _ORACLE_GATE_SURFACE,
        }
        if detail:
            for key, value in detail.items():
                if key != "target":
                    merged_detail[key] = value
        merged_detail["event"] = str(event)
        return record_organ_activation(
            _ORACLE_GATE_ORGAN_ID,
            phase=phase,
            invoked=True,
            effective=bool(effective),
            detail=merged_detail,
            ops_dir=None,
            provenance="live_execution",
            decision_contract={
                "schema_version": "DecisionContractV1",
                "producer_id": _ORACLE_GATE_ORGAN_ID,
                "identified_consumer": _ORACLE_GATE_CONSUMER_ID,
                "activation_mechanism": _ORACLE_GATE_ACTIVATION_MECHANISM,
                "default_on": True,
            },
            decision_effect={
                "schema_version": "DecisionEffectV1",
                "producer_id": _ORACLE_GATE_ORGAN_ID,
                "claimed_state": "EFFECTIVE" if effective else "INVOKED",
                "provenance": "live_execution",
                "crash_count": 1 if crashed else 0,
                "behavioral_delta": {
                    "changed": bool(effective),
                    "before": str(before),
                    "after": str(after),
                    "receipt_id": str(receipt_id),
                },
            },
        )
    except Exception:
        return None


class OracleCutoverGate:
    """Fail-closed NativeParetoOracle cutover gate for Blood M3 binaries."""

    def __init__(
        self,
        repo_root: Path,
        *,
        oracle: NativeParetoOracle | None = None,
        e_value_threshold: float = DEFAULT_E_VALUE_THRESHOLD,
    ) -> None:
        self.repo_root = Path(repo_root).resolve()
        self.oracle = oracle or NativeParetoOracle()
        self.e_value_threshold = float(e_value_threshold)
        self._adapters: dict[str, NativeSubsystemSpec] = {
            "hooks": BloodHooksParetoAdapter(),
            "bus_comms": BloodBusCommsParetoAdapter(),
            "status": BloodStatusParetoAdapter(),
            "autopilot": BloodAutopilotParetoAdapter(),
        }

    def get_adapter(self, target: str) -> NativeSubsystemSpec:
        if target not in self._adapters:
            raise KeyError(
                f"Unknown native target {target!r}; available: {', '.join(self._adapters)}"
            )
        return self._adapters[target]

    def evaluate_target(
        self,
        target: str,
        candidate_exe: Path | str,
        *,
        release_tag: str = "unreleased",
        commit_sha: str = "unknown",
        signing_key: bytes | str | None = None,
        warmup_runs: int | None = None,
        measured_runs: int | None = None,
        limit: int | None = None,
        check_formal_proofs: bool = False,
    ) -> TargetGateReport:
        adapter = self.get_adapter(target)
        exe_path = Path(candidate_exe).resolve()
        if not exe_path.is_file():
            raise FileNotFoundError(
                f"Candidate executable for {target!r} not found: {exe_path}"
            )
        binary_sha = _sha256_file(exe_path)

        config = EvalConfig(
            repo_root=self.repo_root,
            candidate_exe=exe_path,
            release_tag=release_tag,
            commit_sha=commit_sha,
            warmup_runs=warmup_runs,
            measured_runs=measured_runs,
            limit=limit,
        )
        verdict: NativeParetoVerdict = self.oracle.evaluate(adapter, config)
        if signing_key is not None:
            verdict = attest_native_pareto_verdict(verdict, signing_key)

        formal_proofs: dict[str, Any] | None = None
        if target == "autopilot" and check_formal_proofs:
            formal_proofs = inspect_autopilot_formal_proofs(
                self.repo_root, run_blood_test=False
            )

        total_vectors = len(adapter.load_vectors(self.repo_root))
        reasons = list(verdict.reasons)
        promoted = (
            verdict.verdict == "PROMOTE"
            and verdict.pareto_dominates is True
            and verdict.parity.exact_match is True
            and verdict.parity.total > 0
            and verdict.e_value >= self.e_value_threshold
        )
        is_partial = (limit is not None and limit < total_vectors) or (
            verdict.parity.total < total_vectors
        )
        if is_partial:
            promoted = False
            if "partial_vector_coverage" not in reasons:
                reasons.append("partial_vector_coverage")
        if verdict.e_value < self.e_value_threshold and "e_value_below_threshold" not in reasons:
            reasons.append("e_value_below_threshold")
        if formal_proofs is not None and not formal_proofs.get("ok", False):
            promoted = False
            reasons.append("formal_proofs_failed")

        report = TargetGateReport(
            target=target,
            candidate_path=exe_path.name,
            binary_sha256=binary_sha,
            verdict="PROMOTE" if promoted else "REJECT",
            promoted=promoted,
            pareto_dominates=verdict.pareto_dominates,
            parity_passed=verdict.parity.passed,
            parity_total=verdict.parity.total,
            parity_rate=verdict.parity.parity_rate,
            parity_exact_match=verdict.parity.exact_match,
            python_p50_ms=verdict.python_profile.p50_ms,
            native_p50_ms=verdict.native_profile.p50_ms,
            speedup_p50=verdict.speedup_p50,
            e_value=verdict.e_value,
            e_value_threshold=self.e_value_threshold,
            gate_decision=verdict.gate_decision,
            receipt_sha256=verdict.receipt_sha256,
            reasons=tuple(reasons),
            verdict_dict=verdict.to_dict(),
            formal_proofs=formal_proofs,
            expected_vectors=total_vectors,
            partial_coverage=is_partial,
            limit=limit,
            passed_vectors=verdict.parity.passed,
            parity_mismatches=max(0, verdict.parity.total - verdict.parity.passed),
        )
        _emit_oracle_gate_decision_effect(
            effective=promoted,
            before=f"candidate_unevaluated:{target}",
            after=f"verdict:{'PROMOTE' if promoted else 'REJECT'}:{target}",
            receipt_id=verdict.receipt_sha256 or f"eval:{target}",
            detail={
                "subject": target,
                "verdict": report.verdict,
                "promoted": promoted,
                "parity_passed": report.parity_passed,
                "parity_total": report.parity_total,
            },
        )
        return report

    def evaluate_all(
        self,
        binaries: Mapping[str, Path | str],
        *,
        release_tag: str = "unreleased",
        commit_sha: str = "unknown",
        signing_key: bytes | str | None = None,
        warmup_runs: int | None = None,
        measured_runs: int | None = None,
        limit: int | None = None,
        check_formal_proofs: bool = False,
    ) -> CutoverGateSummary:
        if not binaries:
            summary = CutoverGateSummary(
                schema_version=SCHEMA_VERSION,
                release_tag=release_tag,
                commit_sha=commit_sha,
                evaluated_utc=_utc_now_iso(),
                promoted=False,
                e_value_threshold=self.e_value_threshold,
                reasons=("no_targets_provided",),
                targets={},
                binary_hashes={},
            )
            _emit_oracle_gate_decision_effect(
                effective=False,
                before="candidates_unevaluated",
                after="summary:REJECT:count=0",
                receipt_id=summary.receipt_sha256,
                detail={
                    "subjects": [],
                    "promoted": False,
                    "count": 0,
                    "reasons": list(summary.reasons),
                },
            )
            return summary

        reports: dict[str, TargetGateReport] = {}
        binary_hashes: dict[str, str] = {}
        reasons: list[str] = []

        for target, exe in binaries.items():
            report = self.evaluate_target(
                target,
                exe,
                release_tag=release_tag,
                commit_sha=commit_sha,
                signing_key=signing_key,
                warmup_runs=warmup_runs,
                measured_runs=measured_runs,
                limit=limit,
                check_formal_proofs=check_formal_proofs,
            )
            reports[target] = report
            binary_hashes[target] = report.binary_sha256
            if not (
                report.promoted
                and report.verdict == "PROMOTE"
                and report.pareto_dominates is True
                and report.parity_exact_match is True
                and report.parity_total > 0
                and report.e_value >= self.e_value_threshold
            ):
                reasons.append(f"{target}_rejected")

        promoted = bool(reports) and all(
            r.promoted
            and r.verdict == "PROMOTE"
            and r.pareto_dominates is True
            and r.parity_exact_match is True
            and r.parity_total > 0
            and r.e_value >= self.e_value_threshold
            for r in reports.values()
        )
        final_reasons = tuple(reasons) if reasons else ("all_targets_promoted",)
        summary = CutoverGateSummary(
            schema_version=SCHEMA_VERSION,
            release_tag=release_tag,
            commit_sha=commit_sha,
            evaluated_utc=_utc_now_iso(),
            promoted=promoted,
            e_value_threshold=self.e_value_threshold,
            reasons=final_reasons,
            targets=reports,
            binary_hashes=binary_hashes,
        )
        _emit_oracle_gate_decision_effect(
            effective=promoted,
            before="candidates_unevaluated",
            after=f"summary:{'PROMOTE' if promoted else 'REJECT'}:count={len(reports)}",
            receipt_id=summary.receipt_sha256,
            detail={
                "subjects": sorted(reports.keys()),
                "promoted": promoted,
                "count": len(reports),
                "reasons": list(final_reasons),
            },
        )
        return summary

    def write_verdict_receipt(
        self, summary: CutoverGateSummary, path: Path | str
    ) -> Path:
        dest = Path(path).resolve()
        dest.parent.mkdir(parents=True, exist_ok=True)
        payload = json.dumps(summary.to_dict(), indent=2, sort_keys=True) + "\n"
        fd, tmp_name = tempfile.mkstemp(
            dir=str(dest.parent), prefix=".verdict_", suffix=".tmp"
        )
        tmp_path = Path(tmp_name)
        try:
            with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as fh:
                fh.write(payload)
            os.replace(tmp_path, dest)
        except Exception:
            try:
                tmp_path.unlink(missing_ok=True)
            except OSError:
                pass
            raise
        _emit_oracle_gate_decision_effect(
            effective=True,
            before="receipt_unwritten",
            after=f"receipt_written:{dest.name}",
            receipt_id=summary.receipt_sha256,
            event=_ORACLE_GATE_EVENT_RECEIPT_WRITTEN,
            detail={
                "receipt_file": dest.name,
                "promoted": bool(summary.promoted),
            },
        )
        return dest

    def load_and_verify_verdict_receipt(
        self,
        path: Path | str,
        *,
        expected_binary_hashes: Mapping[str, str] | None = None,
        signing_key: bytes | str | None = None,
    ) -> dict[str, Any]:
        receipt_path = Path(path)

        def _finish(res: dict[str, Any]) -> dict[str, Any]:
            ok = bool(res.get("ok"))
            reason = str(res.get("reason") or "")
            claimed = str(res.get("receipt_sha256") or "")
            _emit_oracle_gate_decision_effect(
                effective=ok,
                before="receipt_unverified",
                after=f"receipt:{'ok' if ok else reason}",
                receipt_id=claimed or f"receipt_check:{reason}",
                event=_ORACLE_GATE_EVENT_VERIFIED,
                detail={
                    "receipt_file": receipt_path.name,
                    "ok": ok,
                    "reason": reason,
                    "promoted": bool(res.get("promoted", False)),
                },
            )
            return res

        if not receipt_path.is_file():
            return _finish(
                {
                    "ok": False,
                    "reason": "receipt_not_found",
                    "promoted": False,
                    "receipt_sha256": "",
                    "summary": None,
                }
            )
        try:
            raw = json.loads(receipt_path.read_text(encoding="utf-8"))
        except (OSError, UnicodeDecodeError, json.JSONDecodeError) as exc:
            return _finish(
                {
                    "ok": False,
                    "reason": f"invalid_json:{exc}",
                    "promoted": False,
                    "receipt_sha256": "",
                    "summary": None,
                }
            )
        if not isinstance(raw, dict):
            return _finish(
                {
                    "ok": False,
                    "reason": "non_object_receipt",
                    "promoted": False,
                    "receipt_sha256": "",
                    "summary": None,
                }
            )

        claimed_sha = str(raw.get("receipt_sha256", ""))
        canonical = {k: v for k, v in raw.items() if k != "receipt_sha256"}
        expected_sha = _sha256_canonical(canonical)
        if not (claimed_sha and hmac.compare_digest(claimed_sha, expected_sha)):
            return _finish(
                {
                    "ok": False,
                    "reason": "receipt_sha256_mismatch",
                    "promoted": False,
                    "receipt_sha256": claimed_sha,
                    "summary": None,
                }
            )

        if expected_binary_hashes is not None:
            actual_hashes = raw.get("binary_hashes")
            if not isinstance(actual_hashes, Mapping):
                return _finish(
                    {
                        "ok": False,
                        "reason": "missing_binary_hashes",
                        "promoted": False,
                        "receipt_sha256": claimed_sha,
                        "summary": None,
                    }
                )
            for target_name, exp_digest in expected_binary_hashes.items():
                got_digest = str(actual_hashes.get(target_name, ""))
                if not (
                    got_digest
                    and hmac.compare_digest(got_digest, str(exp_digest))
                ):
                    return _finish(
                        {
                            "ok": False,
                            "reason": f"binary_hash_mismatch:{target_name}",
                            "promoted": False,
                            "receipt_sha256": claimed_sha,
                            "summary": None,
                        }
                    )

        if signing_key is not None:
            raw_targets = raw.get("targets")
            if not isinstance(raw_targets, Mapping) or not raw_targets:
                return _finish(
                    {
                        "ok": False,
                        "reason": "missing_targets_for_signature_check",
                        "promoted": False,
                        "receipt_sha256": claimed_sha,
                        "summary": None,
                    }
                )
            for target_name, tdata in raw_targets.items():
                vdict = tdata.get("verdict_dict") if isinstance(tdata, Mapping) else None
                if not isinstance(vdict, Mapping):
                    return _finish(
                        {
                            "ok": False,
                            "reason": f"missing_verdict_dict:{target_name}",
                            "promoted": False,
                            "receipt_sha256": claimed_sha,
                            "summary": None,
                        }
                    )
                vres = verify_native_pareto_verdict(vdict, signing_key)
                if not vres.get("ok"):
                    return _finish(
                        {
                            "ok": False,
                            "reason": f"signature_invalid:{target_name}:{vres.get('reason')}",
                            "promoted": False,
                            "receipt_sha256": claimed_sha,
                            "summary": None,
                        }
                    )

        return _finish(
            {
                "ok": True,
                "reason": "ok",
                "promoted": bool(raw.get("promoted", False)),
                "receipt_sha256": claimed_sha,
                "summary": raw,
            }
        )

    def evaluate_shadow_parity(
        self,
        target: str,
        pairs: Sequence[Mapping[str, Any]],
        *,
        min_parity_rate: float = 1.0,
        max_mismatch_count: int = 0,
        binary_path: Path | str | None = None,
    ) -> ParityDiffReceipt:
        """Evaluate shadow parity pairs using the S0 native oracle with Python fallback."""
        return evaluate_shadow_parity_s0(
            target,
            pairs,
            min_parity_rate=min_parity_rate,
            max_mismatch_count=max_mismatch_count,
            binary_path=binary_path,
        )

    def evaluate_fallback_tripwire(
        self,
        target: str,
        pairs: Sequence[Mapping[str, Any]],
        *,
        min_parity_rate: float = 1.0,
        max_mismatch_count: int = 0,
        binary_path: Path | str | None = None,
    ) -> dict[str, Any]:
        """Evaluate whether shadow parity drift trips the native fallback tripwire."""
        receipt = self.evaluate_shadow_parity(
            target,
            pairs,
            min_parity_rate=min_parity_rate,
            max_mismatch_count=max_mismatch_count,
            binary_path=binary_path,
        )
        return {
            "triggered": receipt.fallback_triggered,
            "reason": receipt.tripwire_reason,
            "engine": receipt.engine,
            "receipt_sha256": receipt.receipt_sha256,
            "receipt": receipt.to_dict(),
        }
