"""Tests for DD-3 #8471 clean-room cross-OS crucible, rollback, and Bucket-A scorecard."""

from __future__ import annotations

import base64
import hashlib
import json
import zipfile
from pathlib import Path

from fractalpus.release_train.cross_os_cleanroom_release import (
    build_public_reliability_scorecard,
    check_tracked_asset_completeness,
    scrub_bucket_a_scorecard,
    verify_cleanroom_venv_wheel_install,
    verify_upgrade_with_rollback,
)
from fractalpus.upgrade_cells.clean_room_upgrade_parity_crucible import (
    build_parity_scorecard,
    verify_clean_room_wheel_parity,
    verify_upgrade_rollback_parity,
)


def _sha256_b64_nopad(data: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(data).digest()).rstrip(b"=").decode("ascii")


def _build_synthetic_wheel(
    dest_dir: Path,
    *,
    pkg_name: str = "demo_pkg",
    version: str = "1.0.0",
    include_skill: bool = True,
    include_pcp: bool = True,
    include_smartscript: bool = True,
    tamper_record: bool = False,
) -> Path:
    wheel_path = dest_dir / f"{pkg_name}-{version}-py3-none-any.whl"
    dist_info = f"{pkg_name}-{version}.dist-info"

    init_src = f'__version__ = "{version}"\n'
    main_src = (
        "import json, sys\n"
        f'VERSION = "{version}"\n'
        "def main() -> int:\n"
        "    args = sys.argv[1:]\n"
        "    if args == ['--version']:\n"
        "        print(f'{__package__} {VERSION}')\n"
        "        return 0\n"
        "    if args == ['doctor', '--json']:\n"
        "        print(json.dumps({'ok': True, 'version': VERSION}))\n"
        "        return 0\n"
        "    print('usage error', file=sys.stderr)\n"
        "    return 2\n"
        "if __name__ == '__main__':\n"
        "    raise SystemExit(main())\n"
    )
    metadata = (
        "Metadata-Version: 2.1\n"
        f"Name: {pkg_name}\n"
        f"Version: {version}\n"
    )
    entry_points = f"[console_scripts]\n{pkg_name} = {pkg_name}.__main__:main\n"

    files: dict[str, bytes] = {
        f"{pkg_name}/__init__.py": init_src.encode("utf-8"),
        f"{pkg_name}/__main__.py": main_src.encode("utf-8"),
        f"{dist_info}/METADATA": metadata.encode("utf-8"),
        f"{dist_info}/entry_points.txt": entry_points.encode("utf-8"),
    }
    if include_skill:
        files["skills/demo/SKILL.md"] = b"# Demo Skill\n"
    if include_pcp:
        files["pcp/base.md"] = b"# Base PCP\n"
    if include_smartscript:
        files["smartscripts/demo.pack.json"] = b'{"name":"demo"}\n'

    record_lines: list[str] = []
    for member, data in sorted(files.items()):
        digest = _sha256_b64_nopad(data)
        if tamper_record and member.endswith("__init__.py"):
            digest = "A" * len(digest)
        record_lines.append(f"{member},sha256={digest},{len(data)}")
    record_member = f"{dist_info}/RECORD"
    record_lines.append(f"{record_member},,")
    files[record_member] = ("\n".join(record_lines) + "\n").encode("utf-8")

    with zipfile.ZipFile(wheel_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        for member, data in sorted(files.items()):
            zf.writestr(member, data)
    return wheel_path


def test_cleanroom_venv_wheel_install_pass(tmp_path: Path) -> None:
    whl = _build_synthetic_wheel(tmp_path, version="1.0.0")
    res = verify_cleanroom_venv_wheel_install(
        whl,
        package_name="demo_pkg",
        required_skills=("skills/demo/SKILL.md",),
        required_pcp_templates=("pcp/base.md",),
        required_smartscripts=("smartscripts/demo.pack.json",),
    )
    assert res["ok"] is True
    assert res["doctor_ok"] is True
    assert res["missing_assets"] == []
    assert res["no_deps"] is True
    assert res["version_returncode"] == 0
    assert res["doctor_returncode"] == 0
    assert "1.0.0" in res["version_stdout"]


def test_missing_skill_fails_closed(tmp_path: Path) -> None:
    whl = _build_synthetic_wheel(tmp_path, version="1.0.0", include_skill=False)
    check = check_tracked_asset_completeness(whl, required_skills=("skills/demo/SKILL.md",))
    assert check["ok"] is False
    assert check["missing_assets"] == ["skills/demo/SKILL.md"]

    res = verify_cleanroom_venv_wheel_install(
        whl,
        package_name="demo_pkg",
        required_skills=("skills/demo/SKILL.md",),
    )
    assert res["ok"] is False
    assert res["missing_assets"] == ["skills/demo/SKILL.md"]


def test_missing_pcp_and_smartscript_fail_closed(tmp_path: Path) -> None:
    whl = _build_synthetic_wheel(
        tmp_path,
        version="1.0.0",
        include_pcp=False,
        include_smartscript=False,
    )
    res = check_tracked_asset_completeness(
        whl,
        required_pcp_templates=("pcp/base.md",),
        required_smartscripts=("smartscripts/demo.pack.json",),
    )
    assert res["ok"] is False
    assert res["missing_assets"] == ["pcp/base.md", "smartscripts/demo.pack.json"]


def test_rollback_on_bad_zip(tmp_path: Path) -> None:
    whl_old = _build_synthetic_wheel(tmp_path, version="1.0.0")
    bad_whl = tmp_path / "demo_pkg-1.1.0-py3-none-any.whl"
    bad_whl.write_bytes(b"not a valid zip file")

    res = verify_upgrade_with_rollback(whl_old, bad_whl, package_name="demo_pkg")
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert res["active_version"] == "1.0.0"
    assert res["post_rollback_version_rc"] == 0
    assert res["post_rollback_doctor_rc"] == 0


def test_rollback_on_tampered_record(tmp_path: Path) -> None:
    whl_old = _build_synthetic_wheel(tmp_path, version="1.0.0")
    whl_bad = _build_synthetic_wheel(tmp_path, version="1.1.0", tamper_record=True)

    res = verify_upgrade_with_rollback(whl_old, whl_bad, package_name="demo_pkg")
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert res["active_version"] == "1.0.0"
    assert res["post_rollback_version_rc"] == 0
    assert res["post_rollback_doctor_rc"] == 0


def test_rollback_on_missing_asset(tmp_path: Path) -> None:
    whl_old = _build_synthetic_wheel(tmp_path, version="1.0.0")
    whl_bad = _build_synthetic_wheel(tmp_path, version="1.1.0", include_skill=False)

    res = verify_upgrade_with_rollback(
        whl_old,
        whl_bad,
        package_name="demo_pkg",
        required_skills=("skills/demo/SKILL.md",),
    )
    assert res["ok"] is False
    assert res["rolled_back"] is True
    assert res["active_version"] == "1.0.0"
    assert res["post_rollback_version_rc"] == 0
    assert res["post_rollback_doctor_rc"] == 0


def test_bucket_a_scorecard_redacts_paths_and_emits_digest() -> None:
    win_path = "C:" + "\\Users" + "\\alice\\repo"
    mac_path = "/Users" + "/bob/project"
    lin_path = "/home" + "/carol/work"
    fake_tok = "ghp_" + "AbCdEfGhIjKlMnOpQrSt"

    scrubbed = scrub_bucket_a_scorecard(
        {"win": win_path, "mac": mac_path, "lin": lin_path, "tok": fake_tok}
    )
    assert "alice" not in scrubbed["win"]
    assert "bob" not in scrubbed["mac"]
    assert "carol" not in scrubbed["lin"]
    assert fake_tok not in scrubbed["tok"]

    card = build_public_reliability_scorecard(
        package_name="demo_pkg",
        package_version="1.0.0",
        cleanroom_venv={"ok": True, "doctor_ok": True, "missing_assets": [], "no_deps": True},
        os_profiles={"windows": {"ok": True, "note": win_path}},
    )
    assert card["ok"] is True
    assert "alice" not in json.dumps(card)
    assert isinstance(card["sha256_digest"], str) and len(card["sha256_digest"]) == 64

    without_digest = {k: v for k, v in card.items() if k != "sha256_digest"}
    canonical = json.dumps(without_digest, sort_keys=True, separators=(",", ":")).encode("utf-8")
    assert card["sha256_digest"] == hashlib.sha256(canonical).hexdigest()


def test_upgrade_parity_crucible_wrappers(tmp_path: Path) -> None:
    whl_old = _build_synthetic_wheel(tmp_path, version="1.0.0")
    whl_new = _build_synthetic_wheel(tmp_path, version="1.1.0")

    parity = verify_clean_room_wheel_parity(
        whl_new,
        package_name="demo_pkg",
        required_skills=("skills/demo/SKILL.md",),
    )
    assert parity["ok"] is True

    rollback = verify_upgrade_rollback_parity(
        whl_old,
        whl_new,
        package_name="demo_pkg",
        required_skills=("skills/demo/SKILL.md",),
    )
    assert rollback["ok"] is True
    assert rollback["rolled_back"] is False
    assert rollback["active_version"] == "1.1.0"

    card = build_parity_scorecard(
        package_name="demo_pkg",
        package_version="1.1.0",
        cleanroom_venv=parity,
        upgrade_rollback=rollback,
    )
    assert card["ok"] is True
    assert card["sha256_digest"] and all(c in "0123456789abcdef" for c in card["sha256_digest"])
