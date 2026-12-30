"""Behavioral acceptance tests for Issue #4839:
1. Diff-scoped per-file wiring gate (`scripts/check_organ_wiring.py --changed-files`)
   across `.py`, `.rs`, and `.blood` production modules.
2. Static hook channel linter (`hooks/channel_lint.py`) failing closed on
   dropped `PostToolUse` `additionalContext`-only advisory hooks.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
import time
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
WIRING_SCRIPT = REPO_ROOT / "scripts" / "check_organ_wiring.py"
CHANNEL_LINT_SCRIPT = REPO_ROOT / "hooks" / "channel_lint.py"


def _clean_env() -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    return env


def _run_wiring(repo_root: Path, changed_files: list[str]) -> tuple[subprocess.CompletedProcess[str], float]:
    t0 = time.monotonic()
    proc = subprocess.run(
        [
            sys.executable,
            "-I",
            "-B",
            str(WIRING_SCRIPT),
            "--repo-root",
            str(repo_root),
            "--changed-files",
            *changed_files,
            "--no-ledger",
            "--json",
        ],
        check=False,
        capture_output=True,
        text=True,
        env=_clean_env(),
        timeout=15,
    )
    elapsed = time.monotonic() - t0
    return proc, elapsed


def _run_channel_lint(args: list[str]) -> tuple[subprocess.CompletedProcess[str], float]:
    t0 = time.monotonic()
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(CHANNEL_LINT_SCRIPT), *args, "--json"],
        check=False,
        capture_output=True,
        text=True,
        env=_clean_env(),
        timeout=15,
    )
    elapsed = time.monotonic() - t0
    return proc, elapsed


def test_per_file_wiring_gate_python_orphan_then_wired(tmp_path: Path) -> None:
    pkg = tmp_path / "fractalpus" / "demo"
    pkg.mkdir(parents=True)
    (tmp_path / "fractalpus" / "__init__.py").write_text("", encoding="utf-8")
    (pkg / "__init__.py").write_text("", encoding="utf-8")
    orphan = pkg / "orphan_mod.py"
    orphan.write_text("def compute(x: int) -> int:\n    return x + 1\n", encoding="utf-8")

    proc, elapsed = _run_wiring(tmp_path, ["fractalpus/demo/orphan_mod.py"])
    assert elapsed < 5.0
    assert proc.returncode != 0
    report = json.loads(proc.stdout)
    assert report["passed"] is False

    # Wire the module into a live entrypoint and verify it passes.
    (tmp_path / "fractalpus" / "cli.py").write_text(
        "from fractalpus.demo.orphan_mod import compute\n\ndef main() -> int:\n    return compute(1)\n",
        encoding="utf-8",
    )
    proc_wired, elapsed_wired = _run_wiring(tmp_path, ["fractalpus/demo/orphan_mod.py"])
    assert elapsed_wired < 5.0
    assert proc_wired.returncode == 0
    report_wired = json.loads(proc_wired.stdout)
    assert report_wired["passed"] is True


def test_per_file_wiring_gate_rust_orphan_then_wired(tmp_path: Path) -> None:
    crate_src = tmp_path / "crate" / "src"
    crate_src.mkdir(parents=True)
    (tmp_path / "crate" / "Cargo.toml").write_text('[package]\nname = "demo"\nversion = "0.1.0"\n', encoding="utf-8")
    (crate_src / "orphan_rs.rs").write_text("pub fn run() -> i32 { 42 }\n", encoding="utf-8")
    (crate_src / "lib.rs").write_text("", encoding="utf-8")

    proc, elapsed = _run_wiring(tmp_path, ["crate/src/orphan_rs.rs"])
    assert elapsed < 5.0
    assert proc.returncode != 0
    report = json.loads(proc.stdout)
    assert report["passed"] is False

    # Declare and consume the Rust module in lib.rs.
    (crate_src / "lib.rs").write_text(
        "pub mod orphan_rs;\npub fn entry() -> i32 { orphan_rs::run() }\n",
        encoding="utf-8",
    )
    proc_wired, elapsed_wired = _run_wiring(tmp_path, ["crate/src/orphan_rs.rs"])
    assert elapsed_wired < 5.0
    assert proc_wired.returncode == 0
    report_wired = json.loads(proc_wired.stdout)
    assert report_wired["passed"] is True


def test_per_file_wiring_gate_blood_orphan_then_wired(tmp_path: Path) -> None:
    native = tmp_path / "fractalpus-native"
    native.mkdir(parents=True)
    (native / "orphan_b.blood").write_text("pub fn ping() -> i32 { 1 }\n", encoding="utf-8")
    (native / "main.blood").write_text("pub fn main() -> i32 { 0 }\n", encoding="utf-8")

    proc, elapsed = _run_wiring(tmp_path, ["fractalpus-native/orphan_b.blood"])
    assert elapsed < 5.0
    assert proc.returncode != 0
    report = json.loads(proc.stdout)
    assert report["passed"] is False

    # Import and consume the Blood module in main.blood.
    (native / "main.blood").write_text(
        "import orphan_b;\npub fn main() -> i32 { orphan_b::ping() }\n",
        encoding="utf-8",
    )
    proc_wired, elapsed_wired = _run_wiring(tmp_path, ["fractalpus-native/orphan_b.blood"])
    assert elapsed_wired < 5.0
    assert proc_wired.returncode == 0
    report_wired = json.loads(proc_wired.stdout)
    assert report_wired["passed"] is True


def test_blood_package_sibling_symbol_wiring_passes_without_filename_stem(tmp_path: Path) -> None:
    from scripts.check_organ_wiring import audit_organ_wiring

    pkg_dir = tmp_path / "demo_pkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.blood").write_text(
        'Package {\n    name: "demo_pkg"\n    version: "0.1.0"\n    entry: "demo_pkg.main"\n}\n',
        encoding="utf-8",
    )
    (pkg_dir / "helper_impl.blood").write_text(
        "namespace demo_pkg\n\npriv fn foo_helper() -> i32 {\n    42\n}\n",
        encoding="utf-8",
    )
    (pkg_dir / "main.blood").write_text(
        "namespace demo_pkg\n\npub fn main() -> i32 {\n    foo_helper()\n}\n",
        encoding="utf-8",
    )

    report = audit_organ_wiring(
        tmp_path,
        changed_files=["demo_pkg/helper_impl.blood"],
        emit_ledger=False,
    )
    assert report["passed"] is True
    assert report["findings"] == []


def test_blood_package_dead_unreferenced_module_fails_closed(tmp_path: Path) -> None:
    from scripts.check_organ_wiring import audit_organ_wiring

    pkg_dir = tmp_path / "demo_pkg"
    pkg_dir.mkdir(parents=True)
    (pkg_dir / "package.blood").write_text(
        'Package {\n    name: "demo_pkg"\n    version: "0.1.0"\n    entry: "demo_pkg.main"\n}\n',
        encoding="utf-8",
    )
    (pkg_dir / "dead_orphan.blood").write_text(
        "namespace demo_pkg\n\npub fn unused_dead_fn() -> i32 {\n    99\n}\n",
        encoding="utf-8",
    )
    # Comment-only mention in main.blood and test-only call in *_tests.blood must NOT satisfy wiring.
    (pkg_dir / "main.blood").write_text(
        "namespace demo_pkg\n\n// unused_dead_fn() is commented out\npub fn main() -> i32 {\n    0\n}\n",
        encoding="utf-8",
    )
    (pkg_dir / "dead_orphan_tests.blood").write_text(
        "namespace demo_pkg\n\npub fn test_unused_dead_fn() -> i32 {\n    unused_dead_fn()\n}\n",
        encoding="utf-8",
    )

    report = audit_organ_wiring(
        tmp_path,
        changed_files=["demo_pkg/dead_orphan.blood"],
        emit_ledger=False,
    )
    assert report["passed"] is False
    assert any(f["rule"] == "unwired_blood_module" for f in report["findings"])


def test_live_repo_staleness_guard_blood_passes_wiring_audit() -> None:
    from scripts.check_organ_wiring import audit_organ_wiring

    report = audit_organ_wiring(
        REPO_ROOT,
        changed_files=["fractalpus-native/hooks/staleness_guard.blood"],
        emit_ledger=False,
    )
    assert report["passed"] is True
    assert report["findings"] == []


def test_channel_lint_rejects_post_tool_use_additional_context_only(tmp_path: Path) -> None:
    bad_hook = tmp_path / "bad_advisory_hook.py"
    bad_hook.write_text(
        'import json\nprint(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "advisory"}}))\n',
        encoding="utf-8",
    )

    proc, elapsed = _run_channel_lint(["--repo-root", str(tmp_path), "--files", str(bad_hook)])
    assert elapsed < 5.0
    assert proc.returncode != 0
    report = json.loads(proc.stdout)
    assert report["passed"] is False
    assert report["violation_count"] >= 1
    first = report["violations"][0]
    assert first["line"] == 2
    assert "bad_advisory_hook.py" in first["file"]


def test_channel_lint_allows_pre_invocation_inject_steps_and_pending_notice(tmp_path: Path) -> None:
    good_inject = tmp_path / "good_inject_hook.py"
    good_inject.write_text(
        'import json\nprint(json.dumps({"hookSpecificOutput": {"hookEventName": "PreInvocation", "injectSteps": [{"text": "hi"}]}}))\n',
        encoding="utf-8",
    )
    good_notice = tmp_path / "good_notice_hook.py"
    good_notice.write_text(
        'import json\nfrom pathlib import Path\n'
        'Path(".ops/pending_notice.json").write_text(json.dumps({"msg": "note"}), encoding="utf-8")\n'
        'print(json.dumps({"hookSpecificOutput": {"hookEventName": "PostToolUse", "additionalContext": "note"}}))\n',
        encoding="utf-8",
    )

    proc, elapsed = _run_channel_lint(
        ["--repo-root", str(tmp_path), "--files", str(good_inject), str(good_notice)]
    )
    assert elapsed < 5.0
    assert proc.returncode == 0
    report = json.loads(proc.stdout)
    assert report["passed"] is True
    assert report["violation_count"] == 0


def test_channel_lint_live_hooks_directory_passes() -> None:
    proc, elapsed = _run_channel_lint(["--repo-root", str(REPO_ROOT)])
    assert elapsed < 5.0
    assert proc.returncode == 0
    report = json.loads(proc.stdout)
    assert report["passed"] is True
    assert report["violation_count"] == 0
