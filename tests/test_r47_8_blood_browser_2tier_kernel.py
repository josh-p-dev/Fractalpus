"""R47-8 L2-A Kernel Verification Suite: Blood v0.0.23 2-Tier Browser Firewall Kernel.

Four verification pillars (zero mock tautologies, zero @pytest.mark.skip decorator stubs):
  1. Static Safety & Contract Audit of `fractalpus-native/kernel/browser_firewall.blood`
     and `fractalpus-native/kernel/package.blood` (`caps: []`, zero unsafe/unseeded maps/
     invented caps, `std.SecureMap` + `new_secure_map`, required public API symbols).
  2. Live Blood v0.0.23 Compiler Check, Lint (0 findings), and Test Gate with isolated
     per-PID/per-test `--db` directory and guaranteed `cache prune` teardown.
  3. 4 Real Automated Negative-Compile Proofs (Neg-1..Neg-4) via staged `workspace.blood`
     depending on `fractalpus_kernel`:
       - Neg-1: Double-use / reuse of consumed linear `SignedLoopbackGrant`.
       - Neg-2: Dropping linear `SignedLoopbackGrant` without consuming (`linear_not_consumed`).
       - Neg-3: Calling `TierB_Confirm.authorize` inside `needs { TierA_HeadlessBrowse }` (`service_wiring`).
       - Neg-4: Referencing `std.Unsafe` inside a `caps: []` package.
"""

from __future__ import annotations

import os
import re
import shutil
import subprocess
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
KERNEL_DIR = REPO_ROOT / "fractalpus-native" / "kernel"
BROWSER_FIREWALL_PATH = KERNEL_DIR / "browser_firewall.blood"
PACKAGE_MANIFEST_PATH = KERNEL_DIR / "package.blood"
DEFAULT_BLOOD_BIN = Path("D:/Fractalpus-ops/research/blood/l2_b/bin/bin/blood.exe")
ISOLATED_DB_ROOT = Path(f"C:/Fractalpus-ops-fast/blood_dbs/r47_8_kernel_test_{os.getpid()}")

REQUIRED_PUBLIC_SYMBOLS: tuple[str, ...] = (
    "SsrfBlocked",
    "AuthCredentialRejected",
    "BackpressureDefer",
    "UntrustedContentEscalation",
    "pub linear struct SignedLoopbackGrant",
    "InjectionTelemetry",
    "FencedWebContent",
    "scan_injection_telemetry",
    "fence_web_content_strict",
    "DnsResolve",
    "ResourceProbe",
    "BloodBrowserHop",
    "TierA_HeadlessBrowse",
    "BloodBrowserSwarm",
    "TierA_HeadlessBrowse.Guarded",
    "BloodBrowserSwarm.Dynamic",
    "TierA_Actuate.WithHeadlessBrowse",
)


# ---------------------------------------------------------------------------
# Helpers & Blood Binary Discovery
# ---------------------------------------------------------------------------


def _find_blood_bin() -> Path | None:
    """Locate the Blood v0.0.23 compiler binary in canonical precedence order."""
    for env_var in ("FRACTALPUS_BLOOD_BIN", "BLOOD_BIN"):
        env_bin = os.environ.get(env_var)
        if env_bin:
            candidate = Path(env_bin)
            if candidate.is_file():
                return candidate
    which_bin = shutil.which("blood")
    if which_bin:
        candidate = Path(which_bin)
        if candidate.is_file():
            return candidate
    if DEFAULT_BLOOD_BIN.is_file():
        return DEFAULT_BLOOD_BIN
    return None


def _require_blood_bin() -> Path:
    """Return the Blood binary path or skip at runtime when unavailable."""
    blood_bin = _find_blood_bin()
    if blood_bin is None:
        pytest.skip("blood binary not installed in this environment")
    return blood_bin


def _prune_blood_cache(blood_bin: Path, db_dir: Path) -> None:
    """Prune Blood's compiler cache for an isolated DB directory and clean empty/stale dirs."""
    try:
        subprocess.run(
            [str(blood_bin), "cache", "prune", "--db", str(db_dir)],
            capture_output=True,
            text=True,
            timeout=60,
            check=False,
        )
    except Exception:
        pass
    try:
        if db_dir.exists():
            shutil.rmtree(db_dir, ignore_errors=True)
    except Exception:
        pass
    try:
        if ISOLATED_DB_ROOT.exists() and not any(ISOLATED_DB_ROOT.iterdir()):
            ISOLATED_DB_ROOT.rmdir()
    except OSError:
        pass


def _make_isolated_db_dir(label: str) -> Path:
    """Create a unique per-test DB directory under the per-PID isolated root."""
    safe_label = re.sub(r"[^a-zA-Z0-9_-]+", "_", label).strip("_") or "run"
    db_dir = ISOLATED_DB_ROOT / f"{safe_label}_{uuid.uuid4().hex[:8]}"
    db_dir.mkdir(parents=True, exist_ok=True)
    return db_dir


def _run_blood(
    blood_bin: Path,
    args: list[str],
    cwd: Path,
    db_dir: Path,
    timeout: int = 120,
) -> subprocess.CompletedProcess[str]:
    """Execute a Blood CLI command with guaranteed `cache prune` in `finally:`."""
    db_dir.mkdir(parents=True, exist_ok=True)
    try:
        return subprocess.run(
            [str(blood_bin), *args],
            cwd=str(cwd),
            capture_output=True,
            text=True,
            timeout=timeout,
            check=False,
        )
    finally:
        _prune_blood_cache(blood_bin, db_dir)


def _strip_line_comments(text: str) -> str:
    """Strip `//` line comments while preserving `//` inside double-quoted string literals."""
    out_lines: list[str] = []
    for line in text.splitlines():
        in_string = False
        escaped = False
        cut_idx: int | None = None
        i = 0
        n = len(line)
        while i < n:
            ch = line[i]
            if in_string:
                if escaped:
                    escaped = False
                elif ch == "\\":
                    escaped = True
                elif ch == '"':
                    in_string = False
            else:
                if ch == '"':
                    in_string = True
                elif ch == "/" and i + 1 < n and line[i + 1] == "/":
                    cut_idx = i
                    break
            i += 1
        out_lines.append(line if cut_idx is None else line[:cut_idx])
    return "\n".join(out_lines)


def _stage_workspace_consumer(
    tmp_path: Path,
    name: str,
    main_source: str,
    caps: list[str],
) -> Path:
    """Stage a temporary Blood workspace containing a copy of `fractalpus_kernel` and a consumer package."""
    ws_dir = tmp_path / "ws"
    ws_kernel = ws_dir / "kernel"
    ws_consumer = ws_dir / name

    if ws_kernel.exists():
        shutil.rmtree(ws_kernel)
    if ws_consumer.exists():
        shutil.rmtree(ws_consumer)

    ws_dir.mkdir(parents=True, exist_ok=True)
    shutil.copytree(KERNEL_DIR, ws_kernel)
    ws_consumer.mkdir(parents=True, exist_ok=True)

    (ws_dir / "workspace.blood").write_text(
        f'Workspace {{\n    members: ["kernel", "{name}"]\n}}\n',
        encoding="utf-8",
    )

    caps_literal = ", ".join(caps)
    (ws_consumer / "package.blood").write_text(
        (
            "Package {\n"
            f'    name: "{name}"\n'
            '    version: "0.1.0"\n'
            f'    entry: "{name}.main"\n'
            f"    caps: [{caps_literal}]\n"
            '    deps: [Dep { name: "fractalpus_kernel", source: .Path { path: "../kernel" } }]\n'
            "}\n"
        ),
        encoding="utf-8",
    )
    (ws_consumer / "main.blood").write_text(main_source, encoding="utf-8")
    return ws_consumer


def _run_negative_compile(
    tmp_path: Path,
    name: str,
    main_source: str,
    caps: list[str],
) -> tuple[int, str]:
    blood_bin = _require_blood_bin()
    assert KERNEL_DIR.is_dir(), f"Missing kernel directory: {KERNEL_DIR}"
    consumer_dir = _stage_workspace_consumer(tmp_path, name, main_source, caps)
    db_dir = _make_isolated_db_dir(f"neg_{name}")
    proc = _run_blood(
        blood_bin,
        ["check", "--db", str(db_dir), "."],
        cwd=consumer_dir,
        db_dir=db_dir,
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return proc.returncode, combined


# ---------------------------------------------------------------------------
# Pillar 1: Static Safety & Contract Audit of `browser_firewall.blood`
# ---------------------------------------------------------------------------


def test_browser_firewall_exists_and_kernel_caps_empty() -> None:
    """`browser_firewall.blood` must exist and `package.blood` must still declare `caps: []`."""
    assert BROWSER_FIREWALL_PATH.is_file(), (
        f"Missing browser firewall module: {BROWSER_FIREWALL_PATH}"
    )
    assert PACKAGE_MANIFEST_PATH.is_file(), (
        f"Missing kernel manifest: {PACKAGE_MANIFEST_PATH}"
    )
    manifest_stripped = _strip_line_comments(
        PACKAGE_MANIFEST_PATH.read_text(encoding="utf-8")
    )
    assert re.search(r"caps\s*:\s*\[\s*\]", manifest_stripped), (
        "fractalpus-native/kernel/package.blood must declare `caps: []`"
    )


def test_browser_firewall_static_safety_and_zero_invented_caps() -> None:
    """Audit `browser_firewall.blood` for forbidden tokens, HashDoS-safe maps, and zero invented caps."""
    assert BROWSER_FIREWALL_PATH.is_file(), (
        f"Missing browser firewall module: {BROWSER_FIREWALL_PATH}"
    )
    code = _strip_line_comments(BROWSER_FIREWALL_PATH.read_text(encoding="utf-8"))

    forbidden_patterns: list[tuple[str, str]] = [
        (r"\bstd\.Unsafe\b", "std.Unsafe"),
        (r"\bunsafe\s*\{", "unsafe {"),
        (r"\bstd\.Map\b", "std.Map"),
        (r"\bstd\.Set\b", "std.Set"),
        (r"\bMap\.new\b", "Map.new"),
        (r"\bSet\.new\b", "Set.new"),
        (r"\bOrderedMap\b", "OrderedMap"),
        (r"\bbsqlite\b", "bsqlite"),
        (r"pkg/tls", "pkg/tls"),
    ]
    violations = [
        label for pattern, label in forbidden_patterns if re.search(pattern, code)
    ]
    assert not violations, (
        f"Forbidden hazard tokens in {BROWSER_FIREWALL_PATH.name}: {violations}"
    )

    assert "std.SecureMap" in code, (
        "browser_firewall.blood must use `std.SecureMap` for HashDoS-safe maps"
    )
    assert "new_secure_map" in code, (
        "browser_firewall.blood must use `new_secure_map`"
    )

    invented_cap_patterns: list[tuple[str, str]] = [
        (r"HARD_CAP_", "HARD_CAP_"),
        (r"\bMAX_TABS\b", "MAX_TABS"),
        (r"\bMAX_WORKERS\b", "MAX_WORKERS"),
        (r"\bclamp_", "clamp_"),
    ]
    cap_violations = [
        label for pattern, label in invented_cap_patterns if re.search(pattern, code)
    ]
    assert not cap_violations, (
        f"INVENTED_CAP patterns found in {BROWSER_FIREWALL_PATH.name}: {cap_violations}"
    )


def test_browser_firewall_required_public_symbols() -> None:
    """Verify all frozen public API symbols exist in `browser_firewall.blood`."""
    assert BROWSER_FIREWALL_PATH.is_file(), (
        f"Missing browser firewall module: {BROWSER_FIREWALL_PATH}"
    )
    code = _strip_line_comments(BROWSER_FIREWALL_PATH.read_text(encoding="utf-8"))

    missing = [symbol for symbol in REQUIRED_PUBLIC_SYMBOLS if symbol not in code]
    assert not missing, (
        f"Missing required public API symbols in {BROWSER_FIREWALL_PATH.name}: {missing}"
    )


# ---------------------------------------------------------------------------
# Pillar 2: Live Blood v0.0.23 Check, Lint (0 Findings), and Test Gate
# ---------------------------------------------------------------------------


def test_blood_kernel_check_lint_and_test() -> None:
    """Run live `blood check`, `blood lint` (0 findings), and `blood test` on `fractalpus-native/kernel/`."""
    blood_bin = _require_blood_bin()
    assert KERNEL_DIR.is_dir(), f"Missing kernel directory: {KERNEL_DIR}"

    check_db = _make_isolated_db_dir("kernel_check")
    check_proc = _run_blood(
        blood_bin,
        ["check", "--db", str(check_db), "."],
        cwd=KERNEL_DIR,
        db_dir=check_db,
    )
    assert check_proc.returncode == 0, (
        f"blood check failed (rc={check_proc.returncode}):\n"
        f"STDOUT:\n{check_proc.stdout}\nSTDERR:\n{check_proc.stderr}"
    )

    lint_db = _make_isolated_db_dir("kernel_lint")
    lint_proc = _run_blood(
        blood_bin,
        ["lint", "--db", str(lint_db), "."],
        cwd=KERNEL_DIR,
        db_dir=lint_db,
    )
    lint_out = (lint_proc.stdout or "") + "\n" + (lint_proc.stderr or "")
    assert lint_proc.returncode == 0, (
        f"blood lint failed (rc={lint_proc.returncode}):\n{lint_out}"
    )
    assert "warning[" not in lint_out.lower() and "error[" not in lint_out.lower(), (
        f"blood lint reported findings:\n{lint_out}"
    )

    test_db = _make_isolated_db_dir("kernel_test")
    test_proc = _run_blood(
        blood_bin,
        ["test", "--db", str(test_db), "."],
        cwd=KERNEL_DIR,
        db_dir=test_db,
    )
    assert test_proc.returncode == 0, (
        f"blood test failed (rc={test_proc.returncode}):\n"
        f"STDOUT:\n{test_proc.stdout}\nSTDERR:\n{test_proc.stderr}"
    )


# ---------------------------------------------------------------------------
# Pillar 3: 4 Real Automated Negative-Compile Proofs (Neg-1..Neg-4)
# ---------------------------------------------------------------------------


def test_neg1_reuse_consumed_signed_loopback_grant_fails_compile(
    tmp_path: Path,
) -> None:
    """Neg-1: Moving a linear `SignedLoopbackGrant` twice into `consume_loopback_grant` must fail compilation."""
    source = (
        "namespace neg1_reuse_grant\n\n"
        "priv fn reuse_grant(move grant: fractalpus.kernel.SignedLoopbackGrant) -> str {\n"
        "    let _first: str = fractalpus.kernel.consume_loopback_grant(move grant)\n"
        "    fractalpus.kernel.consume_loopback_grant(move grant)\n"
        "}\n\n"
        "pub fn main() -> i32 {\n"
        "    0\n"
        "}\n"
    )
    rc, output = _run_negative_compile(tmp_path, "neg1_reuse_grant", source, caps=[])
    assert rc != 0, f"Expected Neg-1 to fail compilation, but exited 0:\n{output}"
    assert "privacy_violation" not in output, (
        f"Neg-1 failed with unexpected privacy_violation instead of move/linear error:\n{output}"
    )
    lower = output.lower()
    assert any(
        tok in lower for tok in ("moved", "linear", "use_after_move", "error[")
    ), f"Expected move/linear/error diagnostic in Neg-1, got:\n{output}"


def test_neg2_drop_signed_loopback_grant_without_consuming_fails_compile(
    tmp_path: Path,
) -> None:
    """Neg-2: Returning without consuming a linear `SignedLoopbackGrant` must fail with `linear_not_consumed`."""
    source = (
        "namespace neg2_drop_grant\n\n"
        "priv fn drop_grant(move grant: fractalpus.kernel.SignedLoopbackGrant) -> () {\n"
        "    ()\n"
        "}\n\n"
        "pub fn main() -> i32 {\n"
        "    0\n"
        "}\n"
    )
    rc, output = _run_negative_compile(tmp_path, "neg2_drop_grant", source, caps=[])
    assert rc != 0, f"Expected Neg-2 to fail compilation, but exited 0:\n{output}"
    assert "linear_not_consumed" in output, (
        f"Expected `linear_not_consumed` diagnostic in Neg-2, got:\n{output}"
    )


def test_neg3_tier_b_confirm_inside_tier_a_headless_browse_fails_compile(
    tmp_path: Path,
) -> None:
    """Neg-3: Calling `TierB_Confirm.authorize` inside `needs { TierA_HeadlessBrowse }` must fail with `service_wiring`."""
    source = (
        "namespace neg3_tier_b_in_browse\n\n"
        "priv fn bad_browse_escalate() -> str\n"
        "    needs { fractalpus.kernel.TierA_HeadlessBrowse }\n"
        "    fails { fractalpus.kernel.HumanDenied, fractalpus.kernel.PrivacyViolation }\n"
        "{\n"
        "    let req: fractalpus.kernel.TierBRequest = fractalpus.kernel.TierBRequest {\n"
        '        action: "checkout",\n'
        '        target: "https://shop.example/pay",\n'
        '        surface: "browser",\n'
        '        reason: "bypass",\n'
        '        desktop_tier: "isolated_hdesk",\n'
        '        capture_path: "",\n'
        "        human_approved: true,\n"
        "        ttl_ms: 5000,\n"
        '        challenge_type: ""\n'
        "    }\n"
        "    let tok: fractalpus.kernel.TierBToken = fractalpus.kernel.TierB_Confirm.authorize(req)?\n"
        "    fractalpus.kernel.consume_tier_b_token(move tok)\n"
        "}\n\n"
        "pub fn main() -> i32 {\n"
        "    0\n"
        "}\n"
    )
    rc, output = _run_negative_compile(
        tmp_path, "neg3_tier_b_in_browse", source, caps=[]
    )
    assert rc != 0, f"Expected Neg-3 to fail compilation, but exited 0:\n{output}"
    assert "service_wiring" in output, (
        f"Expected `service_wiring` diagnostic in Neg-3, got:\n{output}"
    )


def test_neg4_std_unsafe_in_caps_empty_package_fails_compile(
    tmp_path: Path,
) -> None:
    """Neg-4: Referencing `std.Unsafe` inside a `caps: []` package must fail compilation."""
    source = (
        "namespace neg4_std_unsafe\n\n"
        "priv fn try_unsafe() -> i32 needs { std.Unsafe } {\n"
        "    0\n"
        "}\n\n"
        "pub fn main() -> i32 {\n"
        "    try_unsafe()\n"
        "}\n"
    )
    rc, output = _run_negative_compile(tmp_path, "neg4_std_unsafe", source, caps=[])
    assert rc != 0, f"Expected Neg-4 to fail compilation, but exited 0:\n{output}"
    assert output.strip(), "Expected non-empty compiler error diagnostic in Neg-4"
