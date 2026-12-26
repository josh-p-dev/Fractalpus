"""R47-8 L2-A Kernel Verification Suite: Blood v0.0.23 2-Tier Browser Firewall Kernel.

Three verification pillars:
  1. Static Safety & Contract Audit of `fractalpus-native/kernel/browser_firewall.blood`
     and `fractalpus-native/kernel/package.blood` (`caps: []`, zero unsafe/unseeded maps/
     invented caps, `std.SecureMap.new` with live entropy, required public API symbols).
  2. Live Blood v0.0.23 Compiler Check, Lint (0 findings), and Test Gate with isolated
     per-PID/per-test `--db` directory and guaranteed `cache prune` teardown.
  3. 4 paired positive and negative compile proofs (Neg-1..Neg-4) via staged `workspace.blood`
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
import sys
import tempfile
import uuid
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
KERNEL_DIR = REPO_ROOT / "fractalpus-native" / "kernel"
BROWSER_FIREWALL_PATH = KERNEL_DIR / "browser_firewall.blood"
PACKAGE_MANIFEST_PATH = KERNEL_DIR / "package.blood"
DEFAULT_BLOOD_BIN = Path("D:/Fractalpus-ops/research/blood/l2_b/bin/bin/blood.exe")
ISOLATED_DB_ROOT = (
    Path(os.environ.get("BLOOD_DB") or tempfile.gettempdir()).resolve()
    / f"r47_8_kernel_test_{os.getpid()}"
)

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
    """The kernel gates require a live compiler, including during teardown."""
    blood_bin = _find_blood_bin()
    if blood_bin is None:
        pytest.skip("blood binary not installed in this environment")
    return blood_bin


def _prune_blood_cache(blood_bin: Path, db_dir: Path) -> None:
    """Prune Blood's compiler cache for an isolated DB directory and clean empty/stale dirs."""
    subprocess.run(
        [str(blood_bin), "cache", "prune", "--db", str(db_dir)],
        timeout=60,
        check=True,
    )
    if db_dir.exists():
        shutil.rmtree(db_dir)
    if ISOLATED_DB_ROOT.exists() and not any(ISOLATED_DB_ROOT.iterdir()):
        ISOLATED_DB_ROOT.rmdir()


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

    ws_dir.mkdir(parents=True)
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


def _check_consumer(
    tmp_path: Path,
    name: str,
    main_source: str,
) -> tuple[int, str]:
    blood_bin = _require_blood_bin()
    assert KERNEL_DIR.is_dir(), f"Missing kernel directory: {KERNEL_DIR}"
    consumer_dir = _stage_workspace_consumer(tmp_path, name, main_source, caps=[])
    db_dir = _make_isolated_db_dir(name)
    proc = _run_blood(
        blood_bin,
        ["check", "--db", str(db_dir), "."],
        cwd=consumer_dir,
        db_dir=db_dir,
    )
    combined = (proc.stdout or "") + "\n" + (proc.stderr or "")
    return proc.returncode, combined.strip().replace("\\", "/")


def _assert_forbidden_effect(
    tmp_path: Path,
    name: str,
    source: str,
    *,
    control: str,
    diagnostic: str,
    line: int,
    column: int,
) -> None:
    """Only accept the expected Blood 0.0.23 refusal at the offending expression."""
    rc, output = _check_consumer(tmp_path / "positive", name, control)
    assert rc == 0 and output == "ok: check", f"{name} control failed ({rc}):\n{output}"

    rc, output = _check_consumer(tmp_path / "negative", name, source)
    location = f"{name}/main.blood:{line}:{column}"
    assert rc == 1, f"{name} unexpected compiler status {rc}:\n{output}"
    assert output.count("] rejected ") == 1 and "error[" not in output, output
    assert output.endswith("error: 1 definition(s) refused"), output
    primary, arrow, _, excerpt, *_ = output.splitlines()
    assert primary.startswith(diagnostic) and f" at {location} (expr " in primary, output
    assert arrow.strip() == f"--> {location}", output
    assert excerpt.strip() == f"{line} | {source.splitlines()[line - 1]}", output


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

    assert "std.SecureMap.new<str, u64>()" in code
    assert "std.sys.Random.Live" in code
    assert not re.search(r"\b(?:new_secure_map|Random\.Fixed|SipKey)\b", code)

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


def test_prune_failure_cannot_pass_teardown(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Exercise both process launch and nonzero exit failures without touching the real cache."""
    monkeypatch.chdir(tmp_path)
    db = _make_isolated_db_dir("prune_failure")
    try:
        with pytest.raises(FileNotFoundError):
            _prune_blood_cache(tmp_path / "missing-blood.exe", db)
        # Python treats the first argument ("cache") as the script to execute.
        (tmp_path / "cache").write_text("raise SystemExit(19)\n", encoding="utf-8")
        with pytest.raises(subprocess.CalledProcessError) as failed:
            _prune_blood_cache(Path(sys.executable), db)
        assert failed.value.returncode == 19
        assert db.is_dir()
    finally:
        _prune_blood_cache(_require_blood_bin(), db)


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
    assert lint_out.strip() == "ok: 0 lint findings", (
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
    _assert_forbidden_effect(
        tmp_path,
        "neg1_reuse_grant",
        source,
        control=source.replace(
            "    fractalpus.kernel.consume_loopback_grant(move grant)", "    _first"
        ),
        diagnostic="[access] rejected use_after_move: use of moved value `grant`",
        line=5,
        column=51,
    )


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
    _assert_forbidden_effect(
        tmp_path,
        "neg2_drop_grant",
        source,
        control=source.replace(
            "    ()", "    let _ = fractalpus.kernel.consume_loopback_grant(move grant)"
        ),
        diagnostic="[access] rejected linear_not_consumed: linear value `grant` must be consumed",
        line=4,
        column=5,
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
    _assert_forbidden_effect(
        tmp_path,
        "neg3_tier_b_in_browse",
        source,
        control=source.replace(
            "TierA_HeadlessBrowse }", "TierA_HeadlessBrowse, fractalpus.kernel.TierB_Confirm }"
        ),
        diagnostic="[check] rejected service_wiring: this call needs `fractalpus.kernel.TierB_Confirm`",
        line=18,
        column=45,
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
        "    0\n"
        "}\n"
    )
    _assert_forbidden_effect(
        tmp_path,
        "neg4_std_unsafe",
        source,
        control=source.replace(" needs { std.Unsafe }", ""),
        diagnostic="[check] rejected service_wiring: `neg4_std_unsafe.try_unsafe` needs `std.Unsafe` (`.Unsafe`)",
        line=4,
        column=5,
    )
