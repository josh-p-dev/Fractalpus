"""Tests for Blood Lane 3A: Octopus Brain Invention Synthesizer & Library Compressor.

Real pytest suite (ZERO TDD_THEATER, zero skips when blood.exe is present):
  1. Static hazard audit on `fractalpus-native/octopus_brain/*.blood` and `package.blood`:
     - 0 `std.Unsafe`
     - 0 unseeded `std.Map`, `std.Set`, `std.OrderedMap` (only `std.SecureMap`)
     - 0 unaudited `std.crypto.` (only `std.crypto.SipKey` allowed)
     - 0 `.Net` in `package.blood`
  2. Real `blood.exe check`, `blood.exe lint` (0 findings), and `blood.exe test`
     with an isolated `--db` and cache cleanup.
  3. Paired compiling controls and service-specific effect fence rejections.
  4. Live CLI approval decisions and replay of a verified candidate.
  5. Python reference parity invariants against `fractalpus/library_compressor.py`
     and `fractalpus/invention_synthesizer.py`.
"""
from __future__ import annotations

from collections.abc import Iterator
from contextlib import contextmanager
import json
import os
from pathlib import Path
import re
import shutil
import subprocess
from tempfile import TemporaryDirectory

import pytest

from fractalpus.invention_synthesizer import (
    ASTNode,
    MAX_AST_DEPTH,
    MAX_EVAL_STEPS,
    eval_ast,
)
from fractalpus.library_compressor import (
    LibraryCompressor,
    normalize_ast_op,
)

REPO_ROOT = Path(__file__).resolve().parent.parent
PKG_DIR = REPO_ROOT / "fractalpus-native" / "octopus_brain"
PKG_MANIFEST = PKG_DIR / "package.blood"
NEG_TEST_DIR = PKG_DIR / "neg_compile_test"
NEG_PACKAGES = {
    "neg_net": ("std.sys.Net", "_host.len() > 0"),
    "neg_secret": ("neg_secret.SecretRead", "_key.clone()"),
    "neg_destructive_fs": ("neg_destructive_fs.DestructiveFs", "_path.len() > 0"),
}


def _find_blood_bin() -> Path | None:
    """Locate blood.exe via env, PATH, or standard install paths."""
    for env_key in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        env_val = os.environ.get(env_key)
        if env_val:
            cand = Path(env_val)
            if cand.is_file():
                return cand

    for name in ("blood.exe", "blood"):
        which_val = shutil.which(name)
        if which_val:
            cand = Path(which_val)
            if cand.is_file():
                return cand

    candidates: list[Path] = []
    local_app_data = os.environ.get("LOCALAPPDATA")
    if local_app_data:
        candidates.append(Path(local_app_data) / "Programs" / "Blood" / "bin" / "blood.exe")
    home = Path.home()
    candidates.extend(
        [
            home / ".blood" / "bin" / "blood.exe",
            home / ".local" / "blood" / "blood.exe",
        ]
    )
    for cand in candidates:
        if cand.is_file():
            return cand
    return None


def _run_blood(blood_bin: Path, args: list[str], cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(blood_bin), *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        timeout=120,
        check=False,
    )


# ---------------------------------------------------------------------------
# 1. Static Hazard Audits
# ---------------------------------------------------------------------------


def _strip_comments(source: str) -> str:
    """Strip `//...` and `/*...*/` comments while preserving string literals."""
    out: list[str] = []
    i = 0
    n = len(source)
    in_str = False
    escaped = False
    in_line = False
    in_block = False
    while i < n:
        ch = source[i]
        nxt = source[i + 1] if i + 1 < n else ""
        if in_line:
            if ch == "\n":
                in_line = False
                out.append("\n")
            i += 1
            continue
        if in_block:
            if ch == "*" and nxt == "/":
                in_block = False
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
            in_line = True
            i += 2
            continue
        if ch == "/" and nxt == "*":
            in_block = True
            i += 2
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def test_octopus_brain_static_hazard_audit() -> None:
    assert PKG_MANIFEST.is_file(), f"Missing manifest: {PKG_MANIFEST}"
    manifest_text = _strip_comments(PKG_MANIFEST.read_text(encoding="utf-8"))
    assert ".Net" not in manifest_text, "package.blood must NOT declare .Net capability"

    blood_files = sorted(PKG_DIR.glob("*.blood"))
    assert blood_files, f"No .blood files found under {PKG_DIR}"

    unseeded_re = re.compile(r"\bstd\.(?:Map|Set|OrderedMap)\b")
    crypto_re = re.compile(r"\bstd\.crypto\.([A-Za-z0-9_]+)")

    for path in blood_files:
        text = _strip_comments(path.read_text(encoding="utf-8"))
        assert "std.Unsafe" not in text, f"Forbidden std.Unsafe in {path.name}"

        bad_collections = unseeded_re.findall(text)
        assert not bad_collections, (
            f"Unseeded std collection(s) {bad_collections} in {path.name}; "
            "use std.SecureMap / new_secure_map instead"
        )

        crypto_symbols = crypto_re.findall(text)
        unaudited = [sym for sym in crypto_symbols if sym != "SipKey"]
        assert not unaudited, (
            f"Unaudited std.crypto symbol(s) {unaudited} in {path.name}; "
            "only std.crypto.SipKey is permitted"
        )


def test_negative_compile_packages_exist() -> None:
    for neg_name in NEG_PACKAGES:
        neg_dir = NEG_TEST_DIR / neg_name
        assert (neg_dir / "package.blood").is_file(), f"Missing {neg_name}/package.blood"
        assert (neg_dir / "main.blood").is_file(), f"Missing {neg_name}/main.blood"


# ---------------------------------------------------------------------------
# 2. Real Blood Toolchain Checks (check, lint, test, negative compile tests)
# ---------------------------------------------------------------------------


@contextmanager
def _prune_on_exit(blood_bin: Path, package: Path, db: Path) -> Iterator[None]:
    try:
        yield
    finally:
        prune = _run_blood(blood_bin, ["cache", "prune", "--db", str(db)], cwd=package)
        assert prune.returncode == 0, f"cache prune failed:\n{prune.stdout}\n{prune.stderr}"


@pytest.fixture(scope="module")
def blood_toolchain(tmp_path_factory: pytest.TempPathFactory) -> Iterator[tuple[Path, Path]]:
    blood_bin = _find_blood_bin()
    if blood_bin is None:
        pytest.skip("blood.exe not found in BLOOD_BIN, PATH, or standard install dirs")

    override = os.environ.get("BLOOD_DB")
    db_dir = Path(override).resolve() if override else tmp_path_factory.mktemp("synth") / "blood_db"
    db_dir.mkdir(parents=True, exist_ok=True)
    with _prune_on_exit(blood_bin, PKG_DIR, db_dir):
        yield blood_bin, db_dir


def test_octopus_brain_blood_check_lint_and_test(blood_toolchain: tuple[Path, Path]) -> None:
    blood_bin, db_dir = blood_toolchain

    check_res = _run_blood(blood_bin, ["check", "--db", str(db_dir)], cwd=PKG_DIR)
    assert check_res.returncode == 0, (
        f"blood check failed (exit {check_res.returncode}):\n"
        f"STDOUT:\n{check_res.stdout}\nSTDERR:\n{check_res.stderr}"
    )

    lint_res = _run_blood(blood_bin, ["lint", "--db", str(db_dir)], cwd=PKG_DIR)
    assert lint_res.returncode == 0, (
        f"blood lint failed (exit {lint_res.returncode}):\n"
        f"STDOUT:\n{lint_res.stdout}\nSTDERR:\n{lint_res.stderr}"
    )
    combined_lint = f"{lint_res.stdout}\n{lint_res.stderr}"
    assert re.search(r"\b0 lint findings\b", combined_lint), (
        f"Expected 0 lint findings, got:\n{combined_lint}"
    )

    test_res = _run_blood(blood_bin, ["test", "--db", str(db_dir)], cwd=PKG_DIR)
    assert test_res.returncode == 0, (
        f"blood test failed (exit {test_res.returncode}):\n"
        f"STDOUT:\n{test_res.stdout}\nSTDERR:\n{test_res.stderr}"
    )


def _check_fixture(blood_bin: Path, package: Path, db_root: Path) -> subprocess.CompletedProcess[str]:
    # The compiler binds a DB to one package root. Never reuse the main package DB.
    with TemporaryDirectory(dir=db_root, prefix=package.name) as db:
        with _prune_on_exit(blood_bin, package, Path(db)):
            return _run_blood(blood_bin, ["check", "--db", db], cwd=package)


@pytest.mark.parametrize("neg_name", NEG_PACKAGES)
def test_negative_compile_effect_fence_rejected(
    neg_name: str, tmp_path: Path, blood_toolchain: tuple[Path, Path]
) -> None:
    blood_bin, db_dir = blood_toolchain
    service, local_expression = NEG_PACKAGES[neg_name]
    neg_dir = NEG_TEST_DIR / neg_name
    control_dir = shutil.copytree(neg_dir, tmp_path / neg_name)
    source = control_dir / "main.blood"
    # Keep the same pure function signature, service declarations, manifest and caller.
    prefix, body = source.read_text(encoding="utf-8").split("needs {} {")
    _, suffix = body.split("\n}", 1)
    source.write_text(
        prefix + "needs {} {\n    " + local_expression + "\n}" + suffix, encoding="utf-8"
    )
    control = _check_fixture(blood_bin, control_dir, db_dir)
    assert control.returncode == 0, f"{service} control failed:\n{control.stdout}\n{control.stderr}"

    res = _check_fixture(blood_bin, neg_dir, db_dir)
    assert res.returncode != 0, (
        f"Negative compile test {neg_name} unexpectedly PASSED blood check!\n"
        f"STDOUT:\n{res.stdout}\nSTDERR:\n{res.stderr}"
    )
    combined = f"{res.stdout}\n{res.stderr}"
    expected = f"rejected service_wiring: this call needs `{service}`"
    assert expected in combined and f"({neg_name}.evaluate_pure)" in combined, (
        f"Negative compile test {neg_name} failed for an unexpected reason:\n{combined}"
    )


@pytest.fixture(scope="module")
def synth_cli(
    blood_toolchain: tuple[Path, Path], tmp_path_factory: pytest.TempPathFactory
) -> Path:
    blood_bin, db_dir = blood_toolchain
    out = tmp_path_factory.mktemp("synth_cli") / ("brain.exe" if os.name == "nt" else "brain")
    build = _run_blood(blood_bin, ["build", "--db", str(db_dir), "-o", str(out)], cwd=PKG_DIR)
    assert build.returncode == 0, f"synth CLI build failed:\n{build.stdout}\n{build.stderr}"
    return out


def _synthesize(binary: Path, tmp_path: Path, payload: dict) -> dict:
    request = tmp_path / "request.json"
    request.write_text(json.dumps(payload), encoding="utf-8")
    result = _run_blood(binary, ["synthesize", str(request)], cwd=tmp_path)
    assert result.returncode == 0, result.stderr
    return json.loads(result.stdout)


@pytest.mark.parametrize(
    ("tool", "hint"),
    [("send_email", ""), ("unlisted_action", "local"), ("stripe_charge", ""), ("ast_eval", "network")],
)
def test_external_and_unknown_tools_denied(
    synth_cli: Path, tmp_path: Path, tool: str, hint: str
) -> None:
    decision = _synthesize(synth_cli, tmp_path, {"tool_name": tool, "target_hint": hint})
    assert decision["tier"] == "TierB_RequireHumanApproval"
    assert decision["allowed"] is False


def test_explicitly_local_tool_allowed(synth_cli: Path, tmp_path: Path) -> None:
    decision = _synthesize(synth_cli, tmp_path, {"tool_name": "ast_eval", "target_hint": "local"})
    assert decision["tier"] == "TierA_PureLocal"
    assert decision["allowed"] is True


def test_verified_identity_replays_with_bound_inputs(synth_cli: Path, tmp_path: Path) -> None:
    examples = [{"x": x, "y": 0, "expected": x} for x in (-3, 0, 7)]
    candidate = _synthesize(synth_cli, tmp_path, {"slug": "identity", "examples": examples})
    assert candidate["verified"] is True
    assert candidate["ast"] == {"op": "VAR", "args": ["x"]}
    for x in (-3, 0, 7, 41):
        request = {"ast": candidate["ast"], "env": {"x": x, "y": 0}}
        replay = _synthesize(synth_cli, tmp_path, request)
        assert replay["mode"] == "eval"
        assert replay["ast"] == candidate["ast"]
        assert replay["value"] == x

    missing = tmp_path / "missing.json"
    missing.write_text(json.dumps({"ast": candidate["ast"], "env": {"y": 3}}), encoding="utf-8")
    unbound = _run_blood(synth_cli, ["synthesize", str(missing)], cwd=tmp_path)
    assert unbound.returncode == 1
    assert "missing variable in env" in unbound.stderr


# ---------------------------------------------------------------------------
# Python Reference Parity Invariants
# ---------------------------------------------------------------------------


def test_python_reference_constants_and_parity_invariants() -> None:
    assert MAX_AST_DEPTH == 10
    assert MAX_EVAL_STEPS == 512

    # normalize_ast_op parity: trim + ASCII lowercase
    assert normalize_ast_op("  ADD  ") == "add"
    assert normalize_ast_op("Mul") == "mul"
    assert normalize_ast_op("if") == "if"

    # Anti-unification (Plotkin LGG) parity: _hole_0, _hole_1
    compressor = LibraryCompressor(min_utility=1.0, max_primitives=8, max_arity=4)
    a = ASTNode(
        "ADD",
        (
            ASTNode("MUL", (ASTNode("VAR", ("x",)), ASTNode("CONST", (2,)))),
            ASTNode("CONST", (1,)),
        ),
    )
    b = ASTNode(
        "ADD",
        (
            ASTNode("MUL", (ASTNode("VAR", ("y",)), ASTNode("CONST", (2,)))),
            ASTNode("CONST", (5,)),
        ),
    )
    pat, subst_a, subst_b = compressor.anti_unify(a, b)
    assert pat.op == "ADD"
    assert len(subst_a) == 2
    assert len(subst_b) == 2
    for hole_name in ("_hole_0", "_hole_1"):
        assert hole_name in subst_a
        assert hole_name in subst_b

    # eval_ast parity: arithmetic, boolean, IF, modulo-by-zero, max_steps
    expr = ASTNode(
        "IF",
        (
            ASTNode("GT", (ASTNode("VAR", ("x",)), ASTNode("CONST", (0,)))),
            ASTNode("ADD", (ASTNode("MUL", (ASTNode("VAR", ("x",)), ASTNode("CONST", (3,)))), ASTNode("CONST", (1,)))),
            ASTNode("SUB", (ASTNode("CONST", (0,)), ASTNode("VAR", ("x",)))),
        ),
    )
    assert eval_ast(expr, {"x": 4}) == 13
    assert eval_ast(expr, {"x": -2}) == 2

    with pytest.raises(ZeroDivisionError):
        eval_ast(ASTNode("MOD", (ASTNode("CONST", (7,)), ASTNode("CONST", (0,)))), {})

    with pytest.raises(RuntimeError):
        eval_ast(expr, {"x": 4}, max_steps=2)

    # Blood source constants must agree with Python reference
    synth_src = (PKG_DIR / "invention_synthesizer.blood").read_text(encoding="utf-8")
    assert "MAX_AST_DEPTH: u64 = 10" in synth_src
    assert "MAX_EVAL_STEPS: u64 = 512" in synth_src
