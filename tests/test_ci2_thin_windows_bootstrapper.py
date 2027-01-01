from __future__ import annotations

import hashlib
import pathlib
import shutil
import subprocess
import sys

import pytest

REPO_ROOT = pathlib.Path(__file__).resolve().parent.parent
INSTALL_PS1 = REPO_ROOT / "install.ps1"


def _powershell_exe() -> str:
    exe = shutil.which("powershell.exe") or shutil.which("powershell")
    if not exe:
        pytest.skip("Windows PowerShell 5.1 not available")
    return exe


def _run_ps(args: list[str], *, env: dict[str, str] | None = None) -> subprocess.CompletedProcess[str]:
    cmd = [_powershell_exe(), "-NoProfile", "-ExecutionPolicy", "Bypass", *args]
    return subprocess.run(cmd, capture_output=True, text=True, env=env, timeout=60, check=False)


def _sha256_hex(path: pathlib.Path) -> str:
    return hashlib.sha256(path.read_bytes()).hexdigest()


def _file_url(directory: pathlib.Path) -> str:
    return directory.resolve().as_uri()


def _build_echo_exe(out_path: pathlib.Path) -> None:
    cs = (
        "using System; "
        "public static class P { "
        "public static int Main(string[] args) { "
        'Console.WriteLine("ARGS:" + string.Join("|", args)); '
        "return 0; "
        "} }"
    )
    script = (
        f"Add-Type -TypeDefinition @'\n{cs}\n'@ "
        f"-OutputAssembly '{out_path}' -OutputType ConsoleApplication"
    )
    proc = _run_ps(["-Command", script])
    assert proc.returncode == 0, f"failed to compile test exe: {proc.stderr}\n{proc.stdout}"


def test_install_ps1_line_count_under_150() -> None:
    lines = INSTALL_PS1.read_text(encoding="utf-8").splitlines()
    assert len(lines) < 150, f"install.ps1 has {len(lines)} lines (must be < 150)"


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1 AST test")
def test_install_ps1_ps51_ast_parse_clean() -> None:
    script = (
        "$tokens = $null; $errors = $null; "
        f"$null = [System.Management.Automation.Language.Parser]::ParseFile('{INSTALL_PS1}', [ref]$tokens, [ref]$errors); "
        "if ($errors -and $errors.Count -gt 0) { "
        "foreach ($e in $errors) { Write-Error $e.ToString() }; exit 1 "
        "}"
    )
    proc = _run_ps(["-Command", script])
    assert proc.returncode == 0, f"PS 5.1 parse errors: {proc.stderr}\n{proc.stdout}"


def test_install_ps1_no_pwsh_only_operators() -> None:
    content = INSTALL_PS1.read_text(encoding="utf-8")
    assert "??" not in content
    assert "?." not in content
    assert "&&" not in content
    assert "||" not in content


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1 execution test")
def test_install_ps1_dry_run_file_url(tmp_path: pathlib.Path) -> None:
    asset_name = "fractalpus-native-windows-x86_64.exe"
    fake_bin = tmp_path / asset_name
    fake_bin.write_bytes(b"dry-run-payload")
    digest = _sha256_hex(fake_bin)
    (tmp_path / "SHA256SUMS.txt").write_text(f"{digest}  {asset_name}\n", encoding="utf-8")

    proc = _run_ps(["-File", str(INSTALL_PS1), "-BaseUrl", _file_url(tmp_path), "-DryRun"])
    assert proc.returncode == 0, f"dry run failed: {proc.stderr}\n{proc.stdout}"
    assert "DRY_RUN:" in proc.stdout
    assert asset_name in proc.stdout
    assert digest in proc.stdout


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1 execution test")
def test_install_ps1_tampered_sha256_fails_closed(tmp_path: pathlib.Path) -> None:
    asset_name = "fractalpus-native-windows-x86_64.exe"
    (tmp_path / asset_name).write_bytes(b"tampered-bytes")
    bad_digest = "0" * 64
    (tmp_path / "fractalpus-native-SHA256SUMS.txt").write_text(
        f"{bad_digest}  {asset_name}\n",
        encoding="utf-8",
    )

    proc = _run_ps(["-File", str(INSTALL_PS1), "-BaseUrl", _file_url(tmp_path)])
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "SHA-256 mismatch" in combined


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1 execution test")
def test_install_ps1_missing_manifest_entry_fails_closed(tmp_path: pathlib.Path) -> None:
    (tmp_path / "SHA256SUMS.txt").write_text(
        f"{'a' * 64}  fractalpus-native-linux-x86_64\n",
        encoding="utf-8",
    )

    proc = _run_ps(["-File", str(INSTALL_PS1), "-BaseUrl", _file_url(tmp_path)])
    assert proc.returncode != 0
    combined = proc.stdout + proc.stderr
    assert "missing from SHA256SUMS" in combined


@pytest.mark.skipif(sys.platform != "win32", reason="Windows PowerShell 5.1 execution test")
def test_install_ps1_delegates_self_install_and_forwards_args(tmp_path: pathlib.Path) -> None:
    asset_name = "fractalpus-native-windows-x86_64.exe"
    echo_exe = tmp_path / asset_name
    _build_echo_exe(echo_exe)
    digest = _sha256_hex(echo_exe)
    (tmp_path / "fractalpus-native-SHA256SUMS.txt").write_text(
        f"{digest}  {asset_name}\n",
        encoding="utf-8",
    )

    proc = _run_ps(
        ["-File", str(INSTALL_PS1), "-BaseUrl", _file_url(tmp_path), "--flag", "value"],
    )
    assert proc.returncode == 0, f"delegation failed: {proc.stderr}\n{proc.stdout}"
    assert "ARGS:self-install|--flag|value" in proc.stdout
