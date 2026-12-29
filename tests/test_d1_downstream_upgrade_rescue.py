"""Behavioral tests for Lane D-1 (#2644): Universal Downstream Upgrade & Split-Brain Healer."""
from __future__ import annotations

import hashlib
import json
import os
from pathlib import Path
import shlex
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus import doctor, local_self_upgrade as lsu  # noqa: E402

_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0) if os.name == "nt" else 0


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest().lower()


def _make_mini_repo(root: Path, *, version: str = "4.0.0") -> Path:
    """Create a repo containing canonical plugin entries + malformed root garbage."""
    for d in ("fractalpus", "hooks", "scripts", "pcp", "skills", "mcp_server"):
        (root / d).mkdir(parents=True, exist_ok=True)
        (root / d / "marker.py").write_text(f"# {d}\n", encoding="utf-8")
    (root / "pyproject.toml").write_text(f'[project]\nname = "fractalpus"\nversion = "{version}"\n', encoding="utf-8")
    (root / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": version}) + "\n", encoding="utf-8")
    (root / "hooks.json").write_text(
        json.dumps(
            {
                "hooks": {
                    "PreToolUse": [
                        {
                            "matcher": "*",
                            "hooks": [{"type": "command", "command": "python3 hooks/pre_tool_use_dispatcher.py"}],
                        }
                    ]
                }
            }
        )
        + "\n",
        encoding="utf-8",
    )
    (root / "fractalpus.config.json").write_text("{}\n", encoding="utf-8")
    (root / "fractalpus.config.schema.json").write_text("{}\n", encoding="utf-8")
    (root / "hooks.json").write_text(
        json.dumps(
            {
                "fractalpus-pre-tool-use": {
                    "enabled": True,
                    "PreToolUse": [
                        {
                            "type": "command",
                            "command": "python ./hooks/pre_tool_use_dispatcher.py",
                            "timeout": 5,
                        }
                    ],
                }
            },
            indent=2,
        )
        + "\n",
        encoding="utf-8",
    )
    (root / "README.md").write_text("# Fractalpus\n", encoding="utf-8")
    (root / "LICENSE").write_text("MITNC\n", encoding="utf-8")

    # Non-whitelisted repo directories and malformed untracked debris (spaces + Unicode PUA colon).
    for garbage in (
        "tmp test dir with spaces",
        "debris\uf03acolon_test",
        ".worktrees",
        "crates",
        "docs",
        "benchmarks",
    ):
        gdir = root / garbage
        gdir.mkdir(parents=True, exist_ok=True)
        (gdir / "junk.txt").write_text("must not be staged", encoding="utf-8")
    (root / "docs").mkdir(parents=True, exist_ok=True)
    (root / "docs" / "junk.txt").write_text("must not be staged", encoding="utf-8")
    (root / "docs" / "AGENT-SETUP.md").write_text("# Setup\n", encoding="utf-8")
    (root / "docs" / "ARCHITECTURE.md").write_text("# Arch\n", encoding="utf-8")
    (root / "untracked_debris.tmp").write_text("must not be staged", encoding="utf-8")

    # Also drop a malformed filename inside a whitelisted dir to prove _ignore filters it.
    (root / "hooks" / "bad\uf03aname.py").write_text("# junk\n", encoding="utf-8")
    return root


def test_copy_plugin_tree_whitelist_ignores_malformed_root_debris(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _make_mini_repo(tmp_path / "repo")
    staged = tmp_path / "staged"

    # Prove _copy_plugin_tree never calls source_root.iterdir()!
    real_iterdir = Path.iterdir

    def _forbid_root_iterdir(self: Path):  # type: ignore[no-untyped-def]
        if self == repo:
            raise AssertionError("_copy_plugin_tree must not call iterdir() on repo root")
        return real_iterdir(self)

    monkeypatch.setattr(Path, "iterdir", _forbid_root_iterdir)

    lsu._copy_plugin_tree(repo, staged, commit_sha="deadbeef" * 5, version="4.0.0", create_dir=True)

    # Every canonical package/plugin entry present at root IS staged.
    for rel in (
        "pyproject.toml",
        "plugin.json",
        "fractalpus.config.json",
        "fractalpus.config.schema.json",
        "hooks.json",
        "README.md",
        "LICENSE",
        "fractalpus/marker.py",
        "hooks/marker.py",
        "scripts/marker.py",
        "pcp/marker.py",
        "skills/marker.py",
        "mcp_server/marker.py",
        "docs/AGENT-SETUP.md",
        "docs/ARCHITECTURE.md",
        ".fractalpus-managed",
    ):
        assert (staged / rel).is_file(), f"Missing canonical staged file: {rel}"

    # hooks.json is stamped cleanly with the resolved absolute Python executable.
    stamped_hooks = json.loads((staged / "hooks.json").read_text(encoding="utf-8"))
    stamped_cmd = stamped_hooks["fractalpus-pre-tool-use"]["PreToolUse"][0]["command"]
    stamped_tokens = shlex.split(stamped_cmd, posix=(os.name != "nt"))
    assert stamped_tokens and stamped_tokens[0].strip('"') == sys.executable
    assert any("pre_tool_use_dispatcher.py" in tok for tok in stamped_tokens[1:])

    # Garbage & non-whitelisted entries are completely absent.
    for absent in (
        "tmp test dir with spaces",
        "debris\uf03acolon_test",
        ".worktrees",
        "crates",
        "docs/junk.txt",
        "benchmarks",
        "untracked_debris.tmp",
        "hooks/bad\uf03aname.py",
    ):
        assert not (staged / absent).exists(), f"Unexpected non-whitelist entry staged: {absent}"


def test_atomic_copy_file_skips_identical_locked_destination(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    src = tmp_path / "src.txt"
    dst = tmp_path / "dst.txt"
    src.write_bytes(b"same-bytes-v4")
    dst.write_bytes(b"same-bytes-v4")

    real_replace = lsu.os.replace

    def _locked_replace(_a: object, _b: object) -> None:
        err = PermissionError("sharing violation")
        err.winerror = 32  # type: ignore[attr-defined]
        raise err

    monkeypatch.setattr(lsu.os, "replace", _locked_replace)
    lsu._atomic_copy_file(src, dst)
    assert dst.read_bytes() == b"same-bytes-v4"
    monkeypatch.setattr(lsu.os, "replace", real_replace)


def test_doctor_split_brain_parity_healthy_vs_mismatches(tmp_path: Path) -> None:
    repo = tmp_path / "consumer"
    repo.mkdir()
    (repo / "pyproject.toml").write_text('[project]\nname = "fractalpus"\nversion = "4.0.0"\n', encoding="utf-8")

    plugins_dir = tmp_path / "plugins"
    (plugins_dir / "fractalpus").mkdir(parents=True)
    (plugins_dir / "fractalpus" / "plugin.json").write_text(json.dumps({"version": "4.0.0"}), encoding="utf-8")

    native_dir = tmp_path / "bin"
    native_dir.mkdir()
    native_bin = native_dir / ("fractalpus-native.exe" if os.name == "nt" else "fractalpus-native")
    native_bytes = b"MZ" + b"\x00" * 30
    native_bin.write_bytes(native_bytes)
    native_sha = _sha256_bytes(native_bytes)
    # Use SHA256SUMS.txt fallback (no prefixed manifest).
    (native_dir / "SHA256SUMS.txt").write_text(f"{native_sha}  {native_bin.name}\n", encoding="utf-8")

    healthy = doctor.audit_split_brain_parity(
        repo,
        plugins_dir=plugins_dir,
        python_versions=[
            {"interpreter": "miniconda3/python", "version": "4.0.0", "ok": True},
            {"interpreter": "Python311/python", "version": "4.0.0", "ok": True},
        ],
        native_binary=native_bin,
        mcp_status={"tool_count": 23, "repo_root": str(repo)},
    )
    assert healthy["ok"] is True, healthy
    assert healthy["native_binary"]["verified"] is True
    assert healthy["native_binary"]["sums_file"] == "SHA256SUMS.txt"
    assert "-S -B -m" not in healthy["hook_canary_command"]

    # Split-brain: Pythons disagree + failed import, plugin stale, MCP 14 tools & wrong repo_root, legacy ORG_CONFIG, degraded active v2 SmartScript.
    (plugins_dir / "fractalpus" / "plugin.json").write_text(json.dumps({"version": "3.9.4"}), encoding="utf-8")
    ss_demo = repo / ".ops" / "smartscripts" / "demo_ss"
    ss_demo.mkdir(parents=True)
    (ss_demo / "active.json").write_text(json.dumps({"active_version": 2}), encoding="utf-8")
    (ss_demo / "v1.manifest.json").write_text(json.dumps({"degraded": False}), encoding="utf-8")
    (ss_demo / "v2.manifest.json").write_text(json.dumps({"degraded": True}), encoding="utf-8")
    (repo / ".ops" / "ORG_CONFIG.json").write_text("{}\n", encoding="utf-8")

    broken = doctor.audit_split_brain_parity(
        repo,
        plugins_dir=plugins_dir,
        python_versions=[
            {"interpreter": "miniconda3/python", "version": "3.9.4", "ok": True},
            {"interpreter": "Python311/python", "version": "4.0.0", "ok": True},
            {"interpreter": "broken/python", "version": None, "ok": False},
        ],
        native_binary=native_bin,
        mcp_status={"tool_count": 14, "repo_root": str(plugins_dir)},
    )
    assert broken["ok"] is False
    codes = set(broken["mismatches"])
    assert "python_import_failed:1" in codes
    assert "python_version_split_brain:3.9.4,4.0.0" in codes
    assert "plugin_vs_python_mismatch:plugin=3.9.4,py=3.9.4,4.0.0" in codes
    assert "mcp_stale_tool_count:14<20" in codes
    assert any(c.startswith("mcp_repo_root_mismatch:") for c in codes)
    assert "smartscripts_degraded:demo_ss" in codes
    assert "legacy_org_config_present" in codes

    # Invalid UTF-8 checksum manifest fails cleanly (no crash) and missing checksum fails closed.
    (native_dir / "fractalpus-native-SHA256SUMS.txt").write_bytes(b"\xff\xfe\x00invalid")
    bad_utf8 = doctor.audit_split_brain_parity(
        repo,
        plugins_dir=plugins_dir,
        python_versions=[{"interpreter": "py", "version": "4.0.0", "ok": True}],
        native_binary=native_bin,
        mcp_status={"tool_count": 23, "repo_root": str(repo)},
    )
    assert bad_utf8["ok"] is False
    assert "native_binary_integrity:read_error:UnicodeDecodeError" in bad_utf8["mismatches"]

    (native_dir / "fractalpus-native-SHA256SUMS.txt").unlink()
    (native_dir / "SHA256SUMS.txt").unlink()
    no_sums = doctor.audit_split_brain_parity(
        repo,
        plugins_dir=plugins_dir,
        python_versions=[{"interpreter": "py", "version": "4.0.0", "ok": True}],
        native_binary=native_bin,
        mcp_status={"tool_count": 23, "repo_root": str(repo)},
    )
    assert no_sums["ok"] is False
    assert "native_binary_integrity:checksum_missing" in no_sums["mismatches"]
    (native_dir / "SHA256SUMS.txt").write_text(f"{native_sha}  {native_bin.name}\n", encoding="utf-8")

    # Checksums conflict between fractalpus-native-SHA256SUMS.txt and SHA256SUMS.txt fails closed.
    (native_dir / "fractalpus-native-SHA256SUMS.txt").write_text(
        f"{'0' * 64}  {native_bin.name}\n", encoding="utf-8"
    )
    conflict = doctor.audit_split_brain_parity(
        repo,
        plugins_dir=plugins_dir,
        python_versions=[{"interpreter": "py", "version": "4.0.0", "ok": True}],
        native_binary=native_bin,
        mcp_status={"tool_count": 23, "repo_root": str(repo)},
    )
    assert conflict["ok"] is False
    assert "native_binary_integrity:checksum_manifest_conflict" in conflict["mismatches"]

    # run_doctor exposes parity.split_brain and additive parity_receipt.
    report = doctor.run_doctor(
        repo,
        check="parity.split_brain",
        plugins_dir=plugins_dir,
        native_bin=native_bin,
        mcp_status={"tool_count": 14, "repo_root": str(plugins_dir)},
    )
    assert report["exit_code"] == 2
    assert report["parity_receipt"]["ok"] is False
    assert report["checks"][0]["id"] == "parity.split_brain"


def test_installers_and_docs_enforce_rescue_contracts_and_no_minus_m_with_S() -> None:
    ps1 = (REPO_ROOT / "install.ps1").read_text(encoding="utf-8")
    sh = (REPO_ROOT / "install.sh").read_text(encoding="utf-8")
    skill = (REPO_ROOT / "skills" / "upgrade" / "SKILL.md").read_text(encoding="utf-8")
    guide = (REPO_ROOT / "docs" / "reference" / "UPGRADE-AND-MIGRATION.md").read_text(encoding="utf-8")

    for name, text in (("install.ps1", ps1), ("install.sh", sh)):
        assert "fractalpus-native-SHA256SUMS.txt" in text, name
        assert "SHA256SUMS.txt" in text, name
        assert "ORG_CONFIG.json" in text, name
        assert "run_smartscript_canary" in text, name
        assert "PARITY_RECEIPT" in text, name
        assert "'-I', '-S', '-B', $canaryPath" in text or '-I -S -B "$canary_path"' in text, name
        assert "--plugin-root" in text, name
        assert "-I -S -B -m" not in text, name
    assert "[AllowEmptyCollection()][int[]]$RecycledMcpPids" in ps1
    assert "$pythons = @(Get-LocalPythonInterpreters)" in ps1

    assert "v3.5" in guide and "v4.0.0" in guide, "UPGRADE-AND-MIGRATION.md"
    for doc_name, doc_text in (("SKILL.md", skill), ("UPGRADE-AND-MIGRATION.md", guide)):
        assert "hook_isolation_canary.py" in doc_text, doc_name
        assert "-I -S -B -m" not in doc_text, doc_name
        assert "parity.split_brain" in doc_text, doc_name

    # PowerShell syntax parse check on Windows.
    if os.name == "nt" and shutil.which("powershell"):
        ps_check = subprocess.run(
            [
                "powershell",
                "-NoProfile",
                "-NonInteractive",
                "-Command",
                "$err=$null; [void][System.Management.Automation.Language.Parser]::ParseFile("
                f"'{(REPO_ROOT / 'install.ps1').as_posix()}', [ref]$null, [ref]$err); "
                "if ($err -and $err.Count -gt 0) { $err | ForEach-Object { $_.Message }; exit 1 }",
            ],
            capture_output=True,
            text=True,
            creationflags=_NO_WINDOW,
            check=False,
        )
        assert ps_check.returncode == 0, ps_check.stdout + ps_check.stderr

    # POSIX bash syntax check (prefer Git Bash on Windows, skip broken WSL stub).
    bash_candidates: list[str] = []
    if os.name == "nt":
        for p in (
            r"C:\Program Files\Git\bin\bash.exe",
            r"C:\Program Files (x86)\Git\bin\bash.exe",
        ):
            if Path(p).is_file():
                bash_candidates.append(p)
    which_bash = shutil.which("bash")
    if which_bash and not (os.name == "nt" and "system32\\bash" in which_bash.lower()):
        bash_candidates.append(which_bash)
    if bash_candidates:
        sh_check = subprocess.run(
            [bash_candidates[0], "-n", str(REPO_ROOT / "install.sh")],
            capture_output=True,
            text=True,
            creationflags=_NO_WINDOW,
            check=False,
        )
        assert sh_check.returncode == 0, sh_check.stdout + sh_check.stderr
