from __future__ import annotations

import hashlib
import json
import os
import re
import shutil
import subprocess
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "quality_gates"
NEG_EXFIL_DIR = CRATE_DIR / "neg_compile_test" / "neg_exfil"
DEFAULT_BLOOD_BIN = Path(r"D:\Fractalpus-ops\research\blood\l2_b\bin\bin\blood.exe")

FORBIDDEN_TOKENS = (
    "std.Unsafe",
    "std.crypto",
    "pkg/merkle",
    "pkg/tls",
    "pkg/jwt",
    "std.Map",
    "std.Set",
)

SECURE_MAP_REQUIRED_FILES = (
    "anti_sandbag.blood",
    "elegance_gate.blood",
    "oss_shield.blood",
    "conformal_holdout.blood",
    "proof_causal.blood",
    "main.blood",
)


def _resolve_blood_bin() -> Path:
    for env_var in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        env_override = os.environ.get(env_var)
        if env_override:
            candidate = Path(env_override)
            if candidate.is_file():
                return candidate
            pytest.skip(f"blood compiler binary unavailable ({env_var}={env_override} not found)")
    which_hit = shutil.which("blood")
    if which_hit:
        return Path(which_hit)
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    pytest.skip("blood compiler binary not available (set BLOOD_BIN or install blood)")


def _cleanup_blood_db(blood_bin: Path, db_dir: Path) -> None:
    if db_dir.exists():
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(db_dir)],
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
        shutil.rmtree(db_dir, ignore_errors=True)


def _strip_line_comments_preserving_strings(source: str) -> str:
    """Strip // line comments while preserving string literals and escapes."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_string = False
    escaped = False

    while i < n:
        ch = source[i]
        if in_string:
            out.append(ch)
            if escaped:
                escaped = False
            elif ch == "\\":
                escaped = True
            elif ch == '"':
                in_string = False
            i += 1
            continue

        if ch == '"':
            in_string = True
            out.append(ch)
            i += 1
            continue

        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            while i < n and source[i] != "\n":
                i += 1
            continue

        out.append(ch)
        i += 1

    return "".join(out)


def _sha256_hex(text: str) -> str:
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def _merkle_root_hex(leaves: list[str]) -> str:
    if not leaves:
        return _sha256_hex("")
    level = [_sha256_hex(leaf) for leaf in leaves]
    while len(level) > 1:
        next_level: list[str] = []
        for i in range(0, len(level), 2):
            left = level[i]
            right = level[i + 1] if i + 1 < len(level) else left
            next_level.append(_sha256_hex(left + right))
        level = next_level
    return level[0]


def _run_cli(
    exe_path: Path,
    args: list[str],
    payload: str | None = None,
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(exe_path), *args],
        input=payload,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=30,
        check=False,
    )


def _parse_json_stdout(proc: subprocess.CompletedProcess[str]) -> dict:
    raw = proc.stdout.strip()
    assert raw, f"expected JSON stdout, got empty (stderr={proc.stderr!r})"
    data = json.loads(raw)
    assert isinstance(data, dict), f"expected JSON object, got {type(data).__name__}"
    return data


def _build_valid_proof_causal_payload() -> dict:
    payload_text = "capsule-payload-alpha"
    expected_sha = _sha256_hex(payload_text)
    leaves = ["leaf-a", "leaf-b", "leaf-c"]
    expected_root = _merkle_root_hex(leaves)
    events = [
        {
            "seq": 1,
            "actor": "agent-a",
            "op": "verify",
            "payload_hash": expected_sha,
            "outcome": "ok",
        },
        {
            "seq": 2,
            "actor": "agent-b",
            "op": "commit",
            "payload_hash": expected_root,
            "outcome": "ok",
        },
    ]
    return {
        "capsule_id": "cap-001",
        "payload": payload_text,
        "expected_sha256": expected_sha,
        "leaves": leaves,
        "expected_merkle_root": expected_root,
        "left_events": events,
        "right_events": events,
    }


def _build_valid_conformal_payload() -> dict:
    return {
        "residuals": [0.1, 0.2, 0.4, 0.6, 0.8, 1.0, 1.2, 1.4, 1.6, 2.0],
        "alpha": 0.1,
        "point_pred": 10.0,
        "observed_y": 10.5,
        "holdout_ids": ["holdout-item-1", "holdout-item-2"],
        "train_ids": ["train-item-1", "train-item-2"],
    }


@pytest.fixture(scope="module")
def blood_bin() -> Path:
    return _resolve_blood_bin()


@pytest.fixture(scope="module")
def unified_db(
    blood_bin: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    db_dir = tmp_path_factory.mktemp("blood_db_e2e_bench")
    try:
        yield db_dir
    finally:
        _cleanup_blood_db(blood_bin, db_dir)


@pytest.fixture(scope="module")
def neg_exfil_db(
    blood_bin: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    db_dir = tmp_path_factory.mktemp("blood_db_e2e_bench_neg_exfil")
    try:
        yield db_dir
    finally:
        _cleanup_blood_db(blood_bin, db_dir)


@pytest.fixture(scope="module")
def release_binary(
    blood_bin: Path,
    unified_db: Path,
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    out_dir = tmp_path_factory.mktemp("qg_bin")
    exe_suffix = ".exe" if os.name == "nt" else ""
    exe_path = out_dir / f"fractalpus-quality-gates{exe_suffix}"
    proc = subprocess.run(
        [
            str(blood_bin),
            "--db",
            str(unified_db),
            "build",
            "--release",
            "-o",
            str(exe_path),
        ],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, (
        f"release build failed (exit {proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    assert exe_path.is_file(), f"expected compiled binary at {exe_path}"
    assert exe_path.stat().st_size > 0, "compiled release binary is empty"
    return exe_path


def test_package_manifest_entry_and_minimal_cli_caps() -> None:
    manifest_path = CRATE_DIR / "package.blood"
    assert manifest_path.is_file(), f"missing {manifest_path}"
    text = manifest_path.read_text(encoding="utf-8")
    assert 'name: "fractalpus_quality_gates"' in text
    assert 'entry: "fractalpus_quality_gates.main"' in text
    caps_match = re.search(r"\bcaps\s*:\s*\[([^\]]*)\]", text)
    assert caps_match is not None, f"expected explicit caps: [...] in {manifest_path}"
    assert caps_match.group(1).strip() == ".Clock, .Env, .Random, .Stdio"
    for forbidden in (".Fs", ".Net", ".Process", ".FFI"):
        assert forbidden not in caps_match.group(1), (
            f"forbidden runtime cap {forbidden} in {manifest_path}"
        )
    assert "test_caps: [.Clock, .Fs, .Env]" in text


def test_static_safety_all_crate_blood_files() -> None:
    blood_files = sorted(
        p for p in CRATE_DIR.glob("*.blood") if p.is_file()
    )
    assert blood_files, f"no *.blood files found in {CRATE_DIR}"

    forbidden_hits: list[str] = []
    for path in blood_files:
        raw = path.read_text(encoding="utf-8")
        stripped = _strip_line_comments_preserving_strings(raw)
        for token in FORBIDDEN_TOKENS:
            count = stripped.count(token)
            if count > 0:
                forbidden_hits.append(f"{path.name}: {token} ({count})")

    assert not forbidden_hits, (
        "forbidden tokens found in crate Blood files (comments stripped):\n"
        + "\n".join(forbidden_hits)
    )

    for rel_name in SECURE_MAP_REQUIRED_FILES:
        file_path = CRATE_DIR / rel_name
        assert file_path.is_file(), f"missing required module {file_path}"
        stripped = _strip_line_comments_preserving_strings(
            file_path.read_text(encoding="utf-8")
        )
        assert "std.SecureMap" in stripped, (
            f"expected std.SecureMap in {rel_name}"
        )


def test_blood_unified_check_lint_and_test(
    blood_bin: Path,
    unified_db: Path,
) -> None:
    check_proc = subprocess.run(
        [str(blood_bin), "--db", str(unified_db), "check"],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    assert check_proc.returncode == 0, (
        f"blood check failed (exit {check_proc.returncode}):\n"
        f"{check_proc.stdout}\n{check_proc.stderr}"
    )

    lint_proc = subprocess.run(
        [str(blood_bin), "--db", str(unified_db), "lint"],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    lint_combined = f"{lint_proc.stdout}\n{lint_proc.stderr}"
    assert lint_proc.returncode == 0, (
        f"blood lint failed (exit {lint_proc.returncode}):\n{lint_combined}"
    )
    assert "0 lint findings" in lint_combined, (
        f"expected '0 lint findings' in lint output:\n{lint_combined}"
    )

    test_proc = subprocess.run(
        [str(blood_bin), "--db", str(unified_db), "test"],
        cwd=str(CRATE_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=180,
        check=False,
    )
    test_combined = f"{test_proc.stdout}\n{test_proc.stderr}"
    assert test_proc.returncode == 0, (
        f"blood test failed (exit {test_proc.returncode}):\n{test_combined}"
    )
    assert "failed=0" in test_combined, (
        f"expected failed=0 in test output:\n{test_combined}"
    )
    assert "refused=0" in test_combined, (
        f"expected refused=0 in test output:\n{test_combined}"
    )
    passed_match = re.search(r"passed=(\d+)", test_combined)
    assert passed_match is not None, (
        f"could not find passed=<N> in test output:\n{test_combined}"
    )
    assert int(passed_match.group(1)) >= 35, (
        f"expected passed >= 35, got {passed_match.group(1)}"
    )


def test_neg_exfil_still_rejected_at_compile_time(
    blood_bin: Path,
    neg_exfil_db: Path,
) -> None:
    assert NEG_EXFIL_DIR.is_dir(), f"missing {NEG_EXFIL_DIR}"
    proc = subprocess.run(
        [str(blood_bin), "--db", str(neg_exfil_db), "check"],
        cwd=str(NEG_EXFIL_DIR),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )
    combined = f"{proc.stdout}\n{proc.stderr}"
    assert proc.returncode != 0, (
        f"expected neg_exfil check to fail at compile time, got exit 0:\n{combined}"
    )
    markers = ("service_wiring", "std.sys.Net", "needs")
    assert any(m in combined for m in markers), (
        f"expected one of {markers} in neg_exfil diagnostic:\n{combined}"
    )


def test_release_cli_version_and_unknown_subcommand(release_binary: Path) -> None:
    for flag in ("version", "--version"):
        proc = _run_cli(release_binary, [flag])
        assert proc.returncode == 0, f"{flag} failed: {proc.stderr}"
        data = _parse_json_stdout(proc)
        assert data["crate"] == "fractalpus_quality_gates"
        assert data["version"] == "0.1.0"
        assert data["blood"] == "0.0.23"

    for bad_args in (["nonexistent-cmd"], []):
        proc = _run_cli(release_binary, bad_args)
        assert proc.returncode == 1, (
            f"expected exit 1 for {bad_args}, got {proc.returncode}"
        )
        data = _parse_json_stdout(proc)
        assert data["ok"] is False
        assert data["error"] == "unknown_subcommand"


def test_release_cli_all_five_gates_positive_and_clean(release_binary: Path) -> None:
    # 1. anti-sandbag
    cap_name = "".join(["MAX_", "WORKERS"])
    sb_pos = _run_cli(
        release_binary,
        ["anti-sandbag"],
        json.dumps({"file_path": "cfg.py", "content": f"{cap_name} = 4\n"}),
    )
    assert sb_pos.returncode == 0
    sb_pos_data = _parse_json_stdout(sb_pos)
    assert sb_pos_data["passed"] is False
    assert sb_pos_data["finding_count"] >= 1
    assert any(
        f["detector"] == "INVENTED_PARALLEL_CAP"
        for f in sb_pos_data["findings"]
    )

    sb_clean = _run_cli(
        release_binary,
        ["anti-sandbag"],
        json.dumps({"file_path": "cfg.py", "content": "max_parallel_l1 = None\n"}),
    )
    assert sb_clean.returncode == 0
    sb_clean_data = _parse_json_stdout(sb_clean)
    assert sb_clean_data["passed"] is True
    assert sb_clean_data["finding_count"] == 0

    sb_bad = _run_cli(release_binary, ["anti-sandbag"], "{not valid json")
    sb_bad_data = _parse_json_stdout(sb_bad)
    assert "passed" in sb_bad_data and "findings" in sb_bad_data

    # 2. elegance
    el_clean = _run_cli(
        release_binary,
        ["elegance"],
        json.dumps(
            {
                "file_path": "clean.py",
                "content": "def add(a, b):\n    return a + b\n",
            }
        ),
    )
    assert el_clean.returncode == 0
    el_clean_data = _parse_json_stdout(el_clean)
    assert el_clean_data["passed"] is True
    assert el_clean_data["score"] == 100

    long_body = "\n".join(f"    x{i} = {i}" for i in range(95))
    long_fn_src = f"def very_long_fn():\n{long_body}\n    return x0\n"
    el_long = _run_cli(
        release_binary,
        ["elegance"],
        json.dumps({"file_path": "long.py", "content": long_fn_src}),
    )
    assert el_long.returncode == 0
    el_long_data = _parse_json_stdout(el_long)
    assert el_long_data["passed"] is False
    assert any(i["severity"] == "p1" for i in el_long_data["issues"])

    el_bad = _run_cli(release_binary, ["elegance"], "{not valid json")
    el_bad_data = _parse_json_stdout(el_bad)
    assert el_bad_data["passed"] is False

    # 3. oss-shield
    oss_clean = _run_cli(
        release_binary,
        ["oss-shield"],
        json.dumps(
            {
                "file_path": "src/ok.py",
                "content": "def ok():\n    return 1\n",
            }
        ),
    )
    assert oss_clean.returncode == 0
    oss_clean_data = _parse_json_stdout(oss_clean)
    assert oss_clean_data["passed"] is True
    assert oss_clean_data["verdict"] in ("ALLOW", "PASS")

    obf_fn = "".join(["ev", "al"])
    b64_mod = "".join(["base", "64"])
    hook_flag = "".join(["--no-", "verify"])
    oss_content = f"{obf_fn}({b64_mod}.b64decode('YWJj'))\n# {hook_flag}\n"
    oss_pos = _run_cli(
        release_binary,
        ["oss-shield"],
        json.dumps({"file_path": "src/risky.py", "content": oss_content}),
    )
    assert oss_pos.returncode == 0
    oss_pos_data = _parse_json_stdout(oss_pos)
    assert oss_pos_data["passed"] is False
    assert oss_pos_data["verdict"] == "BLOCK"

    oss_bad = _run_cli(release_binary, ["oss-shield"], "{not valid json")
    oss_bad_data = _parse_json_stdout(oss_bad)
    assert oss_bad_data["passed"] is False
    assert any(
        f["code"] == "OSS_INVALID_JSON" for f in oss_bad_data["findings"]
    )

    # 4. conformal-holdout
    ch_clean = _run_cli(
        release_binary,
        ["conformal-holdout"],
        json.dumps(_build_valid_conformal_payload()),
    )
    assert ch_clean.returncode == 0
    ch_clean_data = _parse_json_stdout(ch_clean)
    assert ch_clean_data["ok"] is True
    assert ch_clean_data["conformal"]["covered"] is True
    assert ch_clean_data["contamination"]["clean"] is True

    ch_leak_payload = _build_valid_conformal_payload()
    ch_leak_payload["holdout_ids"] = ["eval-case-01"]
    ch_leak_payload["train_ids"] = ["train-case-01", "eval-case-01"]
    ch_leak = _run_cli(
        release_binary,
        ["conformal-holdout"],
        json.dumps(ch_leak_payload),
    )
    assert ch_leak.returncode == 0
    ch_leak_data = _parse_json_stdout(ch_leak)
    assert ch_leak_data["contamination"]["clean"] is False
    assert ch_leak_data["contamination"]["leaked_count"] >= 1

    ch_bad = _run_cli(release_binary, ["conformal-holdout"], "{not valid json")
    ch_bad_data = _parse_json_stdout(ch_bad)
    assert ch_bad_data["ok"] is False
    assert ch_bad_data["error"] == "invalid_json_payload"

    # 5. proof-causal
    pc_valid_payload = _build_valid_proof_causal_payload()
    pc_clean = _run_cli(
        release_binary,
        ["proof-causal"],
        json.dumps(pc_valid_payload),
    )
    assert pc_clean.returncode == 0
    pc_clean_data = _parse_json_stdout(pc_clean)
    assert pc_clean_data["ok"] is True
    assert pc_clean_data["capsule"]["valid"] is True
    assert pc_clean_data["merkle"]["valid"] is True
    assert pc_clean_data["causal_diff"]["identical"] is True

    pc_tampered_payload = dict(pc_valid_payload)
    orig_sha = pc_valid_payload["expected_sha256"]
    tampered_char = "0" if orig_sha[-1] != "0" else "1"
    pc_tampered_payload["expected_sha256"] = orig_sha[:-1] + tampered_char
    pc_tampered = _run_cli(
        release_binary,
        ["proof-causal"],
        json.dumps(pc_tampered_payload),
    )
    assert pc_tampered.returncode == 0
    pc_tampered_data = _parse_json_stdout(pc_tampered)
    assert pc_tampered_data["ok"] is False
    assert pc_tampered_data["capsule"]["valid"] is False

    pc_bad = _run_cli(release_binary, ["proof-causal"], "{not valid json")
    pc_bad_data = _parse_json_stdout(pc_bad)
    assert pc_bad_data["ok"] is False
    assert pc_bad_data["error"] == "invalid_json"


def test_release_cli_all_combined_and_fail_closed(release_binary: Path) -> None:
    nested_pass = {
        "anti_sandbag": {
            "file_path": "cfg.py",
            "content": "max_parallel_l1 = None\n",
        },
        "elegance": {
            "file_path": "clean.py",
            "content": "def add(a, b):\n    return a + b\n",
        },
        "oss_shield": {
            "file_path": "src/ok.py",
            "content": "def ok():\n    return 1\n",
        },
        "conformal_holdout": _build_valid_conformal_payload(),
        "proof_causal": _build_valid_proof_causal_payload(),
    }
    proc_pass = _run_cli(release_binary, ["all"], json.dumps(nested_pass))
    assert proc_pass.returncode == 0
    data_pass = _parse_json_stdout(proc_pass)
    assert data_pass["ok"] is True
    for key in (
        "anti_sandbag",
        "elegance",
        "oss_shield",
        "conformal_holdout",
        "proof_causal",
    ):
        assert key in data_pass, f"missing gate key {key!r} in combined output"

    cap_name = "".join(["MAX_", "WORKERS"])
    nested_fail = dict(nested_pass)
    nested_fail["anti_sandbag"] = {
        "file_path": "cfg.py",
        "content": f"{cap_name} = 4\n",
    }
    proc_fail = _run_cli(release_binary, ["all"], json.dumps(nested_fail))
    assert proc_fail.returncode == 0
    data_fail = _parse_json_stdout(proc_fail)
    assert data_fail["ok"] is False

    flat_payload: dict = {
        "file_path": "flat.py",
        "content": "def add(a, b):\n    return a + b\n",
    }
    flat_payload.update(_build_valid_conformal_payload())
    flat_payload.update(_build_valid_proof_causal_payload())
    proc_flat = _run_cli(release_binary, ["all"], json.dumps(flat_payload))
    assert proc_flat.returncode == 0
    data_flat = _parse_json_stdout(proc_flat)
    assert data_flat["ok"] is True

    for bad_stdin in ("{not valid json", ""):
        proc_bad = _run_cli(release_binary, ["all"], bad_stdin)
        data_bad = _parse_json_stdout(proc_bad)
        assert data_bad["ok"] is False
        assert data_bad["error"] == "invalid_json"


def test_release_binary_latency_benchmark_under_5ms(release_binary: Path) -> None:
    proc = _run_cli(release_binary, ["bench"])
    assert proc.returncode == 0, f"bench failed: {proc.stderr}"
    data = _parse_json_stdout(proc)

    iterations = data["iterations"]
    assert iterations >= 50, f"expected iterations >= 50, got {iterations}"

    anti_ms = float(data["anti_sandbag_median_ms"])
    eleg_ms = float(data["elegance_median_ms"])
    oss_ms = float(data["oss_shield_median_ms"])
    conf_ms = float(data["conformal_holdout_median_ms"])
    proof_ms = float(data["proof_causal_median_ms"])
    all_ms = float(data["all_median_ms"])

    print(
        f"[bench] iterations={iterations} "
        f"anti_sandbag={anti_ms:.4f}ms "
        f"elegance={eleg_ms:.4f}ms "
        f"oss_shield={oss_ms:.4f}ms "
        f"conformal_holdout={conf_ms:.4f}ms "
        f"proof_causal={proof_ms:.4f}ms "
        f"all={all_ms:.4f}ms"
    )

    assert anti_ms < 3.0, f"anti_sandbag median {anti_ms:.4f}ms >= 3.0ms"
    assert eleg_ms < 5.0, f"elegance median {eleg_ms:.4f}ms >= 5.0ms"
    assert oss_ms < 5.0, f"oss_shield median {oss_ms:.4f}ms >= 5.0ms"
    assert conf_ms < 5.0, f"conformal_holdout median {conf_ms:.4f}ms >= 5.0ms"
    assert proof_ms < 5.0, f"proof_causal median {proof_ms:.4f}ms >= 5.0ms"
    assert all_ms < 25.0, f"all median {all_ms:.4f}ms >= 25.0ms"
