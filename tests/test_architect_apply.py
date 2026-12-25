"""End-to-end behavioral tests for ``fractalpus architect apply`` (#2080)."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path
import subprocess
import sys

import pytest

from fractalpus.architect.contention_radar import scan_contention
from fractalpus.architect.strangler_applier import apply_strangler_split

REPO_ROOT = Path(__file__).resolve().parents[1]


def _sha256(path: Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _build_large_python_monolith() -> str:
    """Build a realistic 600+ LOC Python monolith with 4 domains, a class, constants, and cross-calls."""
    lines: list[str] = [
        '"""Realistic multi-domain service monolith for Strangler-Fig E2E proof."""',
        "",
        "from __future__ import annotations",
        "",
        "import hashlib",
        "import math",
        "",
        'SERVICE_VERSION = "2.4.0"',
        "DEFAULT_TAX_RATE = 0.08",
        "MAX_RETRIES = 3",
        "",
    ]

    # Domain 1: auth_* (4 functions, ~140 LOC)
    for idx in range(1, 5):
        lines.extend(
            [
                f"def auth_step_{idx}(user: str, salt: str = SERVICE_VERSION) -> str:",
                f'    """Compute deterministic auth token step {idx}."""',
                f"    digest = hashlib.sha256(f'{{user}}:{{salt}}:{idx}'.encode('utf-8')).hexdigest()",
                "    parts = [",
            ]
        )
        for j in range(32):
            lines.append(f"        f'a{idx}_{j}:{{digest[{j % 16}:{(j % 16) + 4}]}}',")
        lines.extend(
            [
                "    ]",
                "    return f'{user}:' + str(len(parts)) + ':' + digest[:8]",
                "",
            ]
        )

    # Domain 2: billing_* (4 functions, ~140 LOC, cross-calls auth_step_1)
    for idx in range(1, 5):
        lines.extend(
            [
                f"def billing_calc_{idx}(amount: float, user: str = 'anon') -> dict[str, object]:",
                f'    """Compute billing ledger entry {idx} with cross-domain auth tag."""',
                "    tag = auth_step_1(user)",
                "    tax = round(amount * DEFAULT_TAX_RATE, 4)",
                "    brackets = [",
            ]
        )
        for j in range(32):
            lines.append(f"        round(amount * (1.0 + 0.001 * {j + idx}), 4),")
        lines.extend(
            [
                "    ]",
                "    return {'total': round(amount + tax, 4), 'tag': tag, 'count': len(brackets)}",
                "",
            ]
        )

    # Domain 3: notify_* (4 functions, ~140 LOC, cross-calls billing_calc_1)
    for idx in range(1, 5):
        lines.extend(
            [
                f"def notify_dispatch_{idx}(user: str, amount: float) -> str:",
                f'    """Format notification payload {idx}."""',
                "    bill = billing_calc_1(amount, user=user)",
                "    channels = [",
            ]
        )
        for j in range(32):
            lines.append(f"        f'ch_{idx}_{j}',")
        lines.extend(
            [
                "    ]",
                "    return f\"{user}|total={bill['total']}|channels={len(channels)}|retries={MAX_RETRIES}\"",
                "",
            ]
        )

    # Domain 4: report_* (4 functions, ~140 LOC, cross-calls notify_dispatch_1)
    for idx in range(1, 5):
        lines.extend(
            [
                f"def report_build_{idx}(user: str, amount: float) -> dict[str, object]:",
                f'    """Build analytical report {idx}."""',
                "    note = notify_dispatch_1(user, amount)",
                "    metrics = [",
            ]
        )
        for j in range(32):
            lines.append(f"        math.floor(amount + {j + idx}),")
        lines.extend(
            [
                "    ]",
                "    return {'summary': note, 'metric_sum': sum(metrics), 'version': SERVICE_VERSION}",
                "",
            ]
        )

    # Class + __all__
    lines.extend(
        [
            "class ServiceRegistry:",
            '    """Registry coordinating auth, billing, and reporting."""',
            "",
            "    def __init__(self, name: str) -> None:",
            "        self.name = name",
            "",
            "    def run_pipeline(self, user: str, amount: float) -> dict[str, object]:",
            "        rep = report_build_1(user, amount)",
            "        return {'registry': self.name, 'report': rep}",
            "",
            "__all__ = [",
            "    'SERVICE_VERSION',",
            "    'DEFAULT_TAX_RATE',",
            "    'MAX_RETRIES',",
            "    'auth_step_1',",
            "    'billing_calc_1',",
            "    'notify_dispatch_1',",
            "    'report_build_1',",
            "    'ServiceRegistry',",
            "]",
            "",
        ]
    )
    return "\n".join(lines)


def _run_fractalpus_cli(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-B", "-m", "fractalpus", *args],
        cwd=str(cwd),
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


def test_python_monolith_e2e_apply_and_parallelism_gain(tmp_path: Path) -> None:
    """600+ LOC Python monolith: dry-run, real CLI apply, caller intact, Parallelism Score rises."""
    monolith = tmp_path / "service_monolith.py"
    monolith_src = _build_large_python_monolith()
    assert len(monolith_src.splitlines()) >= 600
    monolith.write_text(monolith_src, encoding="utf-8")
    orig_sha = _sha256(monolith)

    caller = tmp_path / "caller.py"
    caller.write_text(
        "\n".join(
            [
                "import service_monolith as sm",
                "assert sm.SERVICE_VERSION == '2.4.0'",
                "assert sm.DEFAULT_TAX_RATE == 0.08",
                "tok = sm.auth_step_1('alice')",
                "assert tok.startswith('alice:32:')",
                "bill = sm.billing_calc_1(100.0, user='alice')",
                "assert bill['total'] == 108.0",
                "reg = sm.ServiceRegistry('prod')",
                "out = reg.run_pipeline('alice', 50.0)",
                "assert out['registry'] == 'prod'",
                "assert out['report']['version'] == '2.4.0'",
                "print('CALLER_OK')",
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    # Measure Parallelism Score BEFORE apply.
    before_scan = scan_contention(tmp_path, top_n=5)
    before_score = float(before_scan["swarm_parallelism_score"])
    before_lock = next(
        (x for x in before_scan["top_locks"] if x["path"] == "service_monolith.py"),
        None,
    )
    assert before_lock is not None

    # 1. Dry-run must not mutate disk.
    dry_res = apply_strangler_split("service_monolith.py", repo_path=tmp_path, dry_run=True)
    assert dry_res["ok"] is True
    assert dry_res["dry_run"] is True
    assert not (tmp_path / "service_monolith_cells").exists()
    assert _sha256(monolith) == orig_sha

    # 2. Real apply via CLI with external caller verification command.
    verify_cmd = f'"{sys.executable}" caller.py'
    proc = _run_fractalpus_cli(
        "architect",
        "apply",
        "service_monolith.py",
        "--repo",
        str(tmp_path),
        "--apply",
        "--verify-cmd",
        verify_cmd,
        "--json",
        cwd=REPO_ROOT,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr}\nstdout={proc.stdout}"
    receipt = json.loads(proc.stdout)
    assert receipt["ok"] is True
    assert receipt["dry_run"] is False
    assert receipt["rolled_back"] is False
    assert receipt["facade_lines"] < receipt["original_lines"] // 4
    assert (tmp_path / "service_monolith_cells" / "__init__.py").exists()
    assert (tmp_path / "service_monolith_cells" / "_shared.py").exists()
    assert len(receipt["created_files"]) >= 4

    # 3. External caller still passes unchanged.
    caller_proc = subprocess.run(
        [sys.executable, "-B", "caller.py"],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert caller_proc.returncode == 0, caller_proc.stderr
    assert "CALLER_OK" in caller_proc.stdout

    # 4. Parallelism Score AFTER apply is strictly higher & monolith contention drops.
    after_scan = scan_contention(tmp_path, top_n=10)
    after_score = float(after_scan["swarm_parallelism_score"])
    assert after_score > before_score, f"Expected score gain: {before_score} -> {after_score}"
    after_lock = next(
        (x for x in after_scan["top_locks"] if x["path"] == "service_monolith.py"),
        None,
    )
    if after_lock is not None:
        assert float(after_lock["contention_score"]) < float(before_lock["contention_score"])


def test_atomic_rollback_byte_for_byte_sha256_on_failed_verify_cmd(tmp_path: Path) -> None:
    """Deliberately failing verify_cmd must atomically roll back and match original SHA-256."""
    monolith = tmp_path / "rollback_target.py"
    monolith.write_text(_build_large_python_monolith(), encoding="utf-8")
    orig_sha = _sha256(monolith)

    fail_cmd = f'"{sys.executable}" -c "import sys; sys.exit(1)"'

    # Direct API check.
    res = apply_strangler_split(
        "rollback_target.py",
        repo_path=tmp_path,
        dry_run=False,
        verify_cmd=fail_cmd,
    )
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert res["rollback_verified_sha256"] is True
    assert res["original_sha256"] == orig_sha
    assert res["restored_sha256"] == orig_sha
    assert not (tmp_path / "rollback_target_cells").exists()
    assert _sha256(monolith) == orig_sha

    # CLI exit code check.
    proc = _run_fractalpus_cli(
        "architect",
        "apply",
        "rollback_target.py",
        "--repo",
        str(tmp_path),
        "--apply",
        "--verify-cmd",
        fail_cmd,
        "--json",
        cwd=REPO_ROOT,
    )
    assert proc.returncode == 2
    payload = json.loads(proc.stdout)
    assert payload["ok"] is False
    assert payload["rolled_back"] is True
    assert payload["rollback_verified_sha256"] is True
    assert not (tmp_path / "rollback_target_cells").exists()
    assert _sha256(monolith) == orig_sha


def test_single_class_monolith_mixin_split_preserves_behavior(tmp_path: Path) -> None:
    """Single-class monolith splits into mixins while preserving base class and attributes."""
    lines = [
        '"""Single-class monolith test."""',
        "",
        "SCALE = 10",
        "",
        "class BaseEngine:",
        "    base_flag = True",
        "",
        "class MegaEngine(BaseEngine):",
        "    engine_kind = 'mega'",
        "",
        "    def __init__(self, seed: int) -> None:",
        "        self.seed = seed",
        "",
    ]
    for i in range(1, 9):
        lines.extend(
            [
                f"    def compute_{i}(self, x: int) -> int:",
                f"        return (self.seed + x + {i}) * SCALE",
                "",
            ]
        )
    target = tmp_path / "mega_engine.py"
    target.write_text("\n".join(lines), encoding="utf-8")

    # Need a single top-level class with >=6 methods so planner emits MegaEngine.<method>.
    # Move BaseEngine into a sibling module so mega_engine.py has strictly 1 top-level class.
    (tmp_path / "base_mod.py").write_text("class BaseEngine:\n    base_flag = True\n", encoding="utf-8")
    target.write_text(
        "\n".join(
            [
                '"""Single-class monolith test."""',
                "from base_mod import BaseEngine",
                "SCALE = 10",
                "",
                "class MegaEngine(BaseEngine):",
                "    engine_kind = 'mega'",
                "",
                "    def __init__(self, seed: int) -> None:",
                "        self.seed = seed",
                "",
                *[
                    f"    def compute_{i}(self, x: int) -> int:\n        return (self.seed + x + {i}) * SCALE\n"
                    for i in range(1, 9)
                ],
            ]
        ),
        encoding="utf-8",
    )

    res = apply_strangler_split("mega_engine.py", repo_path=tmp_path, dry_run=False)
    assert res["ok"] is True, res
    assert res["rolled_back"] is False

    check = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            (
                "import mega_engine as m; "
                "e = m.MegaEngine(2); "
                "assert e.base_flag is True; "
                "assert e.engine_kind == 'mega'; "
                "assert e.compute_1(3) == 60; "
                "assert e.compute_8(1) == 110; "
                "print('MIXIN_OK')"
            ),
        ],
        cwd=str(tmp_path),
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert check.returncode == 0, check.stderr
    assert "MIXIN_OK" in check.stdout


@pytest.mark.parametrize(
    ("filename", "content", "expected_entry"),
    [
        (
            "widget.ts",
            "export function alpha(x: number): number { return x + 1; }\n"
            "export function beta(x: number): number { return x + 2; }\n"
            "export function gamma(x: number): number { return x + 3; }\n",
            "widget_cells/index.ts",
        ),
        (
            "engine.rs",
            "pub fn alpha(x: i32) -> i32 { x + 1 }\n"
            "pub fn beta(x: i32) -> i32 { x + 2 }\n"
            "pub fn gamma(x: i32) -> i32 { x + 3 }\n",
            "engine_cells/mod.rs",
        ),
        (
            "router.go",
            "package router\n\n"
            "func Alpha(x int) int { return x + 1 }\n"
            "func Beta(x int) int { return x + 2 }\n"
            "func Gamma(x int) int { return x + 3 }\n",
            "router_cells/doc.go",
        ),
    ],
)
def test_polyglot_scaffolding_apply_and_rollback(
    tmp_path: Path,
    filename: str,
    content: str,
    expected_entry: str,
) -> None:
    """TS, Rust, and Go support dry-run, apply scaffolding, and atomic rollback."""
    target = tmp_path / filename
    target.write_text(content, encoding="utf-8")
    orig_sha = _sha256(target)

    dry = apply_strangler_split(filename, repo_path=tmp_path, dry_run=True)
    assert dry["ok"] is True
    assert expected_entry in dry["planned_files"]

    applied = apply_strangler_split(filename, repo_path=tmp_path, dry_run=False)
    assert applied["ok"] is True
    assert (tmp_path / expected_entry).exists()

    # Rollback test on a fresh copy.
    target.write_text(content, encoding="utf-8")
    rb_dir = tmp_path / "rb_case"
    rb_dir.mkdir()
    rb_target = rb_dir / filename
    rb_target.write_text(content, encoding="utf-8")
    fail_cmd = f'"{sys.executable}" -c "import sys; sys.exit(1)"'
    rb = apply_strangler_split(filename, repo_path=rb_dir, dry_run=False, verify_cmd=fail_cmd)
    assert rb["ok"] is False
    assert rb["rolled_back"] is True
    assert rb["rollback_verified_sha256"] is True
    assert _sha256(rb_target) == orig_sha


def test_cli_help_and_wiring_smoke() -> None:
    """Verify `fractalpus architect --help` lists all 5 subcommands and `apply --help` exits 0."""
    help_proc = _run_fractalpus_cli("architect", "--help", cwd=REPO_ROOT)
    assert help_proc.returncode == 0
    for subcmd in ("scan", "plan", "modularize", "cones", "apply"):
        assert subcmd in help_proc.stdout

    apply_help = _run_fractalpus_cli("architect", "apply", "--help", cwd=REPO_ROOT)
    assert apply_help.returncode == 0
    assert "--apply" in apply_help.stdout
    assert "--verify-cmd" in apply_help.stdout
