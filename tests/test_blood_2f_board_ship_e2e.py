"""Unified cross-crate E2E and static hazard-guard suite for fractalpus-native/board_ship."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
BOARD_SHIP_ROOT = REPO_ROOT / "fractalpus-native" / "board_ship"
CRATES = ("lease", "disjoint", "browser_mcp")

_FORBIDDEN_CRYPTO_PATTERN = re.compile(
    r"\bstd\.crypto\b|pkg/(?:tls|jwt|merkle|bls|kzg|secp256k1)\b"
)
_UNSEEDED_COLLECTION_PATTERN = re.compile(
    r"\b(?:std\.)?(?:Map|Set|OrderedMap)\.new\b"
)


def _find_blood_bin() -> Path | None:
    """Locate the Blood compiler binary via env vars or PATH."""
    for env_var in ("BLOOD_BIN", "FRACTALPUS_BLOOD_BIN"):
        env_val = os.environ.get(env_var)
        if env_val:
            cand = Path(env_val)
            if cand.is_file():
                return cand
    which_bin = shutil.which("blood")
    if which_bin:
        cand = Path(which_bin)
        if cand.is_file():
            return cand
    return None


def _strip_comments_and_strings(source: str) -> str:
    """Strip // line comments and double-quoted string literals from Blood source."""
    out: list[str] = []
    i = 0
    n = len(source)
    while i < n:
        ch = source[i]
        if ch == "/" and i + 1 < n and source[i + 1] == "/":
            while i < n and source[i] != "\n":
                i += 1
            continue
        if ch == '"':
            i += 1
            while i < n:
                if source[i] == "\\":
                    i += 2
                    continue
                if source[i] == '"':
                    i += 1
                    break
                i += 1
            out.append('""')
            continue
        out.append(ch)
        i += 1
    return "".join(out)


def _all_board_ship_blood_files() -> list[Path]:
    return sorted(BOARD_SHIP_ROOT.rglob("*.blood"))


def _build_release_binary(
    request: pytest.FixtureRequest,
    blood_bin: Path,
    crate_name: str,
    bin_name: str,
    tmp_path_factory: pytest.TempPathFactory,
) -> Path:
    pkg_dir = BOARD_SHIP_ROOT / crate_name
    assert (pkg_dir / "package.blood").is_file(), f"Missing package.blood in {pkg_dir}"
    db_dir = tmp_path_factory.mktemp(f"blood_db_{crate_name}")
    request.addfinalizer(
        lambda: subprocess.run(
            [str(blood_bin), "--db", str(db_dir), "cache", "prune"],
            cwd=pkg_dir,
            timeout=120,
            check=True,
        )
    )
    out_dir = tmp_path_factory.mktemp(f"blood_bin_{crate_name}")
    suffix = ".exe" if os.name == "nt" else ""
    out_bin = out_dir / f"{bin_name}{suffix}"
    proc = subprocess.run(
        [
            str(blood_bin),
            "build",
            "--release",
            "--db",
            str(db_dir),
            "-o",
            str(out_bin),
        ],
        cwd=str(pkg_dir),
        capture_output=True,
        text=True,
        timeout=300,
    )
    assert proc.returncode == 0, (
        f"blood build --release failed for {crate_name} (rc={proc.returncode}):\n"
        f"STDOUT:\n{proc.stdout}\nSTDERR:\n{proc.stderr}"
    )
    assert out_bin.is_file(), f"Expected compiled binary at {out_bin}"
    return out_bin


def _run_json_cli(
    exe: Path,
    args: list[str],
    *,
    stdin_text: str | None = None,
    timeout: float = 15.0,
) -> tuple[int, dict[str, Any]]:
    proc = subprocess.run(
        [str(exe), *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=timeout,
        check=False,
    )
    raw = (proc.stdout or "").strip()
    assert raw, f"Expected JSON stdout for {args} (rc={proc.returncode}, stderr={proc.stderr!r})"
    payload = json.loads(raw)
    assert isinstance(payload, dict), f"Expected JSON object, got {type(payload).__name__}: {raw}"
    return proc.returncode, payload


# ---------------------------------------------------------------------------
# 1. Static Hazard-Guard & Docs Verification (always runs)
# ---------------------------------------------------------------------------


def test_static_all_three_crates_have_blood_sources() -> None:
    """All 3 board_ship crates must contain non-empty sets of .blood source files."""
    for crate in CRATES:
        crate_files = sorted((BOARD_SHIP_ROOT / crate).glob("*.blood"))
        assert crate_files, f"Expected .blood files in {BOARD_SHIP_ROOT / crate}"


def test_static_zero_std_unsafe_across_board_ship() -> None:
    """ZERO occurrences of std.Unsafe across all board_ship .blood files."""
    offenders: list[str] = []
    for path in _all_board_ship_blood_files():
        cleaned = _strip_comments_and_strings(path.read_text(encoding="utf-8"))
        if re.search(r"\bstd\.Unsafe\b", cleaned):
            offenders.append(str(path.relative_to(REPO_ROOT)))
    assert not offenders, f"Forbidden std.Unsafe hits: {offenders}"


def test_static_zero_unaudited_crypto_tls_across_board_ship() -> None:
    """ZERO occurrences of unaudited crypto/TLS packages across all board_ship .blood files."""
    offenders: list[str] = []
    for path in _all_board_ship_blood_files():
        text = path.read_text(encoding="utf-8")
        hits = _FORBIDDEN_CRYPTO_PATTERN.findall(text)
        if hits:
            offenders.append(f"{path.relative_to(REPO_ROOT)}: {hits}")
    assert not offenders, f"Forbidden unaudited crypto/TLS hits: {offenders}"


def test_static_zero_unseeded_collections_across_board_ship() -> None:
    """ZERO unseeded std.Map / std.Set / std.OrderedMap constructors across all board_ship .blood files."""
    offenders: list[str] = []
    for path in _all_board_ship_blood_files():
        cleaned = _strip_comments_and_strings(path.read_text(encoding="utf-8"))
        hits = _UNSEEDED_COLLECTION_PATTERN.findall(cleaned)
        if hits:
            offenders.append(f"{path.relative_to(REPO_ROOT)}: {hits}")
    assert not offenders, f"Forbidden unseeded Map/Set/OrderedMap hits: {offenders}"


def test_static_unified_readme_documents_all_crates() -> None:
    """fractalpus-native/board_ship/README.md must exist and document all 3 crates."""
    readme = BOARD_SHIP_ROOT / "README.md"
    assert readme.is_file(), f"Missing unified README at {readme}"
    content = readme.read_text(encoding="utf-8")
    for crate in CRATES:
        assert crate in content, f"README.md must document crate '{crate}'"


# ---------------------------------------------------------------------------
# 2. Combined Real-Binary Cross-Crate E2E Workflow
# ---------------------------------------------------------------------------


@pytest.fixture(scope="module")
def board_ship_binaries(
    request: pytest.FixtureRequest, tmp_path_factory: pytest.TempPathFactory
) -> dict[str, Path]:
    """Compile all 3 board_ship release binaries once per module."""
    blood_bin = _find_blood_bin()
    if blood_bin is None:
        pytest.skip("Blood compiler (BLOOD_BIN / FRACTALPUS_BLOOD_BIN / blood on PATH) unavailable.")
    return {
        name: _build_release_binary(request, blood_bin, name, f"board_ship_{name}", tmp_path_factory)
        for name in CRATES
    }


def test_combined_cross_crate_board_ship_e2e_workflow(
    board_ship_binaries: dict[str, Path],
    tmp_path: Path,
) -> None:
    """Run disjoint -> lease -> browser_mcp in a single end-to-end board-ship workflow."""
    disjoint_exe = board_ship_binaries["disjoint"]
    lease_exe = board_ship_binaries["lease"]
    browser_exe = board_ship_binaries["browser_mcp"]

    # Step A: board_ship_disjoint validates a multi-epic wave plan with disjoint globs.
    wave_plan = {
        "epics": [
            {
                "key": "epic-lease",
                "title": "Lease Engine",
                "owned_globs": ["fractalpus-native/board_ship/lease/**"],
            },
            {
                "key": "epic-disjoint",
                "title": "Disjoint Checker",
                "owned_globs": ["fractalpus-native/board_ship/disjoint/**"],
            },
            {
                "key": "epic-browser",
                "title": "Browser MCP",
                "owned_globs": ["fractalpus-native/board_ship/browser_mcp/**"],
            },
        ]
    }
    plan_file = tmp_path / "wave_plan.json"
    plan_file.write_text(json.dumps(wave_plan), encoding="utf-8")

    t0 = time.perf_counter()
    rc_plan, plan_res = _run_json_cli(disjoint_exe, ["check-plan", "--file", str(plan_file)])
    elapsed_s = time.perf_counter() - t0
    assert rc_plan == 0, f"Expected disjoint wave plan to pass: {plan_res}"
    assert plan_res["ok"] is True
    assert plan_res["valid"] is True
    assert plan_res["overlaps"] == []
    assert elapsed_s < 5.0, f"Disjoint check took unexpectedly long: {elapsed_s:.3f}s"

    # Step B: board_ship_lease claims a PR lease, rejects a double-claim, and releases cleanly.
    lease_dir = tmp_path / "leases"
    rc_claim, claim_res = _run_json_cli(
        lease_exe,
        [
            "claim",
            "--lease-dir",
            str(lease_dir),
            "--pr",
            "2393",
            "--holder",
            "worker-a",
            "--ttl",
            "300",
        ],
    )
    assert rc_claim == 0, f"Initial claim failed: {claim_res}"
    assert claim_res["ok"] is True
    assert claim_res["claimed"] is True
    assert claim_res["holder"] == "worker-a"

    rc_double, double_res = _run_json_cli(
        lease_exe,
        [
            "claim",
            "--lease-dir",
            str(lease_dir),
            "--pr",
            "2393",
            "--holder",
            "worker-b",
            "--ttl",
            "300",
        ],
    )
    assert rc_double != 0, f"Double-claim should be rejected: {double_res}"
    assert double_res["claimed"] is False

    rc_release, release_res = _run_json_cli(
        lease_exe,
        [
            "release",
            "--lease-dir",
            str(lease_dir),
            "--pr",
            "2393",
            "--holder",
            "worker-a",
            "--lease-token",
            claim_res["lease_token"],
        ],
    )
    assert rc_release == 0, f"Release failed: {release_res}"
    assert release_res["ok"] is True
    assert release_res["released"] is True

    # Step C: board_ship_browser_mcp enforces SSRF URL policy and strips sensitive headers.
    rc_pub, pub_res = _run_json_cli(
        browser_exe, ["check-url", "--url", "https://8.8.8.8/docs"]
    )
    assert rc_pub == 0, f"Public HTTPS URL should be allowed: {pub_res}"
    assert pub_res["allowed"] is True

    for blocked_url in ("http://127.0.0.1/admin", "http://169.254.169.254/latest/meta-data/"):
        rc_blk, blk_res = _run_json_cli(browser_exe, ["check-url", "--url", blocked_url])
        assert rc_blk == 2, f"Blocked URL {blocked_url} should exit 2: {blk_res}"
        assert blk_res["allowed"] is False

    headers_payload = json.dumps(
        {
            "Authorization": "Bearer secret-token",
            "Cookie": "session=abc123",
            "Accept": "text/html",
        }
    )
    rc_strip, strip_res = _run_json_cli(
        browser_exe, ["strip-headers", "--headers-json", headers_payload]
    )
    assert rc_strip == 0, f"strip-headers failed: {strip_res}"
    stripped_str = json.dumps(strip_res)
    assert "secret-token" not in stripped_str
    assert "session=abc123" not in stripped_str
    assert "text/html" in stripped_str
