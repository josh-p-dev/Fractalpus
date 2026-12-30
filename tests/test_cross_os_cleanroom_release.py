"""Behavioral tests for the cross-OS cleanroom release crucible and CLI command."""

from __future__ import annotations

import base64
import hashlib
import json
import zipfile
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import get_command_spec
from fractalpus.release_train.cross_os_cleanroom_release import (
    audit_ast_import_isolation,
    evaluate_os_profiles,
    inspect_wheel,
    run_cross_os_cleanroom_crucible,
    verify_sterile_subprocess_import,
    verify_upgrade_convergence,
)


def _field(obj: Any, key: str, default: Any = None) -> Any:
    if isinstance(obj, dict):
        return obj.get(key, default)
    return getattr(obj, key, default)


def _sha256_record_digest(data: bytes) -> str:
    digest = hashlib.sha256(data).digest()
    encoded = base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")
    return f"sha256={encoded}"


def _build_synthetic_wheel(
    tmp_path: Path,
    *,
    pkg_name: str = "cleanpkg",
    version: str = "0.1.0",
    modules: dict[str, str] | None = None,
    entry_points: dict[str, str] | None = None,
    filename: str | None = None,
) -> Path:
    """Build a real, PEP-427-compliant synthetic .whl archive in *tmp_path*."""
    dist_info = f"{pkg_name}-{version}.dist-info"
    wheel_name = filename or f"{pkg_name}-{version}-py3-none-any.whl"
    wheel_path = tmp_path / wheel_name

    files: dict[str, bytes] = {}
    default_modules = {
        "__init__.py": f'__version__ = "{version}"\n',
        "cli.py": (
            "def main() -> int:\n"
            "    return 0\n"
        ),
    }
    if modules is not None:
        default_modules.update(modules)

    for rel_mod, source in default_modules.items():
        files[f"{pkg_name}/{rel_mod}"] = source.encode("utf-8")

    metadata_text = (
        "Metadata-Version: 2.1\n"
        f"Name: {pkg_name}\n"
        f"Version: {version}\n"
        "Summary: Synthetic cleanroom test wheel\n"
    )
    files[f"{dist_info}/METADATA"] = metadata_text.encode("utf-8")

    wheel_meta = (
        "Wheel-Version: 1.0\n"
        "Generator: synthetic-cleanroom-builder\n"
        "Root-Is-Purelib: true\n"
        "Tag: py3-none-any\n"
    )
    files[f"{dist_info}/WHEEL"] = wheel_meta.encode("utf-8")

    ep_map = entry_points if entry_points is not None else {f"{pkg_name}-cli": f"{pkg_name}.cli:main"}
    ep_lines = ["[console_scripts]"]
    for script_name, target in sorted(ep_map.items()):
        ep_lines.append(f"{script_name} = {target}")
    files[f"{dist_info}/entry_points.txt"] = ("\n".join(ep_lines) + "\n").encode("utf-8")

    record_lines: list[str] = []
    for member in sorted(files.keys()):
        raw = files[member]
        record_lines.append(f"{member},{_sha256_record_digest(raw)},{len(raw)}")
    record_member = f"{dist_info}/RECORD"
    record_lines.append(f"{record_member},,")
    files[record_member] = ("\n".join(record_lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for member in sorted(files.keys()):
            zf.writestr(member, files[member])

    return wheel_path


def test_clean_synthetic_wheel_passes_all_crucible_gates(tmp_path: Path) -> None:
    wheel_path = _build_synthetic_wheel(tmp_path, pkg_name="cleanpkg", version="0.1.0")

    wheel_res = inspect_wheel(wheel_path, strict_integrity=True)
    assert _field(wheel_res, "ok") is True

    ast_res = audit_ast_import_isolation(wheel_path)
    assert _field(ast_res, "ok") is True

    subproc_res = verify_sterile_subprocess_import(
        wheel_path,
        package_name="cleanpkg",
        entry_points={"cleanpkg-cli": "cleanpkg.cli:main"},
        timeout_seconds=30,
    )
    assert _field(subproc_res, "ok") is True

    profile_res = evaluate_os_profiles(
        wheel_path,
        profiles=("windows", "linux", "macos"),
        entry_points={"cleanpkg-cli": "cleanpkg.cli:main"},
    )
    assert set(profile_res.keys()) == {"windows", "linux", "macos"}
    assert all(p["ok"] is True for p in profile_res.values())

    receipt_a = run_cross_os_cleanroom_crucible(
        wheel_path=wheel_path,
        profiles=("windows", "linux", "macos"),
    )
    receipt_b = run_cross_os_cleanroom_crucible(
        wheel_path=wheel_path,
        profiles=("windows", "linux", "macos"),
    )
    assert receipt_a.ok is True
    assert isinstance(receipt_a.sha256_digest, str)
    assert len(receipt_a.sha256_digest) == 64
    assert receipt_a.sha256_digest == receipt_b.sha256_digest


def test_ast_import_isolation_catches_top_level_and_allows_guarded_imports(tmp_path: Path) -> None:
    wheel_top_import = _build_synthetic_wheel(
        tmp_path,
        pkg_name="badtop",
        version="0.1.0",
        modules={
            "leaky.py": "import scripts.secret_helper\n\ndef run() -> int:\n    return 1\n",
        },
    )
    res_top = audit_ast_import_isolation(wheel_top_import)
    assert _field(res_top, "ok") is False

    wheel_from_import = _build_synthetic_wheel(
        tmp_path,
        pkg_name="badfrom",
        version="0.1.0",
        modules={
            "leaky.py": "from scripts.foo import bar\n\ndef run() -> int:\n    return 1\n",
        },
    )
    res_from = audit_ast_import_isolation(wheel_from_import)
    assert _field(res_from, "ok") is False

    wheel_guarded = _build_synthetic_wheel(
        tmp_path,
        pkg_name="goodguard",
        version="0.1.0",
        modules={
            "optional.py": (
                "try:\n"
                "    import scripts.optional_helper\n"
                "except ImportError:\n"
                "    optional_helper = None\n"
            ),
        },
    )
    res_guarded = audit_ast_import_isolation(wheel_guarded)
    assert _field(res_guarded, "ok") is True


def test_zero_drift_upgrade_convergence_and_drift_detection(tmp_path: Path) -> None:
    wheel_v1 = _build_synthetic_wheel(
        tmp_path,
        pkg_name="convpkg",
        version="0.1.0",
        modules={
            "legacy_mod.py": "LEGACY = True\n",
        },
    )
    wheel_v2 = _build_synthetic_wheel(
        tmp_path,
        pkg_name="convpkg",
        version="0.2.0",
        modules={
            "new_mod.py": "NEW = True\n",
        },
    )

    clean_conv = verify_upgrade_convergence(wheel_v1, wheel_v2)
    assert _field(clean_conv, "ok") is True
    assert _field(clean_conv, "drift_count") == 0

    stale_conv = verify_upgrade_convergence(
        wheel_v1,
        wheel_v2,
        inject_stale_file="convpkg/leftover_stale.py",
    )
    assert _field(stale_conv, "ok") is False
    assert _field(stale_conv, "drift_count", 0) > 0

    tampered_conv = verify_upgrade_convergence(
        wheel_v1,
        wheel_v2,
        tamper_record_member="convpkg/new_mod.py",
    )
    assert _field(tampered_conv, "ok") is False
    assert _field(tampered_conv, "drift_count", 0) > 0


def test_cross_os_profiles_catch_machine_local_path_leaks(tmp_path: Path) -> None:
    win_leak = "C:" + "\\Users\\alice\\project"
    mac_leak = "/Users/" + "alice/project"

    wheel_win_leak = _build_synthetic_wheel(
        tmp_path,
        pkg_name="winleak",
        version="0.1.0",
        modules={
            "config.py": f'DEFAULT_DIR = r"{win_leak}"\n',
        },
    )
    res_win = evaluate_os_profiles(
        wheel_win_leak,
        profiles=("windows", "linux", "macos"),
    )
    assert any(p["ok"] is False for p in res_win.values())

    wheel_mac_leak = _build_synthetic_wheel(
        tmp_path,
        pkg_name="macleak",
        version="0.1.0",
        modules={
            "config.py": f'DEFAULT_DIR = "{mac_leak}"\n',
        },
    )
    res_mac = evaluate_os_profiles(
        wheel_mac_leak,
        profiles=("windows", "linux", "macos"),
    )
    assert any(p["ok"] is False for p in res_mac.values())


def test_cleanroom_release_cli_command_entrypoint(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    spec = get_command_spec("cleanroom-release")
    assert spec is not None
    assert spec.passthrough is True
    assert spec.dispatch is not None

    # Missing required args -> exit code 2
    rc_missing = spec.dispatch(["--json"])
    assert rc_missing == 2
    capsys.readouterr()

    # Clean wheel + upgrade wheel -> exit code 0 and receipt written to --out
    wheel_v1 = _build_synthetic_wheel(
        tmp_path,
        pkg_name="clipkg",
        version="0.1.0",
        modules={"legacy_mod.py": "VAL = 1\n"},
    )
    wheel_v2 = _build_synthetic_wheel(
        tmp_path,
        pkg_name="clipkg",
        version="0.2.0",
        modules={"new_mod.py": "VAL = 2\n"},
    )
    out_receipt = tmp_path / "receipts" / "cleanroom.json"
    rc_ok = spec.dispatch(
        [
            "--wheel",
            str(wheel_v1),
            "--upgrade-wheel",
            str(wheel_v2),
            "--profiles",
            "windows,linux,macos",
            "--out",
            str(out_receipt),
            "--json",
        ]
    )
    captured_ok = capsys.readouterr()
    assert rc_ok == 0
    assert out_receipt.is_file()

    stdout_payload = json.loads(captured_ok.out)
    file_payload = json.loads(out_receipt.read_text(encoding="utf-8"))
    assert stdout_payload["ok"] is True
    assert file_payload["ok"] is True
    assert stdout_payload["sha256_digest"] == file_payload["sha256_digest"]

    # Failing/leaking wheel -> exit code 1
    mac_leak = "/Users/" + "alice/project"
    wheel_bad = _build_synthetic_wheel(
        tmp_path,
        pkg_name="badcli",
        version="0.1.0",
        modules={"leaky.py": f'LEAK = "{mac_leak}"\n'},
    )
    rc_fail = spec.dispatch(
        [
            "--wheel",
            str(wheel_bad),
            "--profiles",
            "windows,linux,macos",
            "--json",
        ]
    )
    captured_fail = capsys.readouterr()
    assert rc_fail == 1
    fail_payload = json.loads(captured_fail.out)
    assert fail_payload["ok"] is False
