"""Behavioral and adversarial tests for ER-3 #8832 post-upgrade parity gate.

Covers:
1. Valid synthetic package tree + real isolated ``python -I`` import + matching
   SHA-384 manifest (dict, JSON file, line-based text file) -> pass.
2. Missing ``__init__.py`` in subpackage and nested subpackage dirs -> fail
   closed while ignoring ``__pycache__``, hidden dirs, ``*.egg-info``, and
   ``*.dist-info``.
3. Missing ``package_root`` -> fail closed with ``VIOLATION_PACKAGE_ROOT_MISSING``.
4. Broken isolated ``python -I`` import fails closed EVEN when caller CWD
   contains a valid shadowing package with the exact same name.
5. 1-byte tamper in an artifact fails SHA-384 manifest verification closed.
6. Missing manifest, malformed JSON manifest, ``enforce_manifest=True`` with
   ``manifest=None``, invalid digest length/chars, missing listed artifact, and
   path traversal (``../secret.py`` and synthetic absolute path) all fail closed
   with their exact violation codes.
7. ``discover_host_pythons()`` returns deduplicated existing interpreter paths
   including ``sys.executable``.
8. Live wiring in ``downstream_auto_upgrade.py``:
   - ``verify_post_upgrade_parity_gate(...)``
   - ``verify_live_install_health(..., check_parity_gate=True, ...)``
   - ``run_downstream_auto_upgrade(..., parity_manifest_path=...)``
"""

from __future__ import annotations

import hashlib
import json
import os
import sys
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

from fractalpus.upgrade_cells import downstream_auto_upgrade as dau
from fractalpus.upgrade_cells import post_upgrade_parity_gate as gate


def _sha384_bytes(data: bytes) -> str:
    return hashlib.sha384(data).hexdigest()


def _create_package_tree(
    base_dir: Path,
    package_name: str = "samplepkg",
    *,
    version: str = "1.2.3",
    broken_sub: bool = False,
) -> tuple[Path, dict[str, str]]:
    """Create a real importable synthetic package tree under *base_dir*."""
    pkg_root = base_dir / package_name
    sub_a = pkg_root / "alpha"
    sub_nested = sub_a / "nested"
    sub_nested.mkdir(parents=True)

    init_src = f'__version__ = "{version}"\n'
    alpha_init = "VALUE = 42\n"
    if broken_sub:
        alpha_init = "raise RuntimeError('broken_subpackage_import')\n"
    nested_init = "NESTED = True\n"
    mod_src = "def greet() -> str:\n    return 'ok'\n"

    files = {
        "__init__.py": init_src,
        "alpha/__init__.py": alpha_init,
        "alpha/helper.py": mod_src,
        "alpha/nested/__init__.py": nested_init,
        "alpha/nested/leaf.py": "LEAF = 7\n",
    }
    manifest: dict[str, str] = {}
    for rel, content in files.items():
        fpath = pkg_root / rel
        fpath.write_text(content, encoding="utf-8")
        manifest[rel] = _sha384_bytes(fpath.read_bytes())
    return pkg_root, manifest


def _assert_utc_iso(ts: Any) -> None:
    assert isinstance(ts, str)
    assert ts.endswith("Z"), f"Expected UTC Z-suffixed timestamp, got {ts!r}"
    parsed = datetime.fromisoformat(ts[:-1] + "+00:00")
    assert parsed.tzinfo == timezone.utc


def _synthetic_abs_path() -> str:
    """Build a synthetic absolute path without hardcoding host drive/home literals."""
    return os.path.join(os.sep, "etc", "passwd")


def test_valid_package_and_manifests_pass(tmp_path: Path) -> None:
    pkg_name = "er3validpkg"
    pkg_root, manifest_dict = _create_package_tree(tmp_path, pkg_name)

    # 1a. Dict manifest
    res_dict = gate.run_post_upgrade_parity_gate(
        pkg_root,
        package_name=pkg_name,
        subpackages=[f"{pkg_name}.alpha", f"{pkg_name}.alpha.nested"],
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        manifest=manifest_dict,
        artifact_root=pkg_root,
    )
    assert res_dict["schema"] == gate.SCHEMA_VERSION
    assert res_dict["passed"] is True
    assert res_dict["violation_codes"] == []
    assert res_dict["missing_init_dirs"] == []
    assert res_dict["manifest_mismatches"] == []
    _assert_utc_iso(res_dict["timestamp_utc"])

    # 1b. JSON manifest file
    json_manifest = tmp_path / "manifest.json"
    json_manifest.write_text(json.dumps(manifest_dict, indent=2), encoding="utf-8")
    res_json = gate.run_post_upgrade_parity_gate(
        pkg_root,
        package_name=pkg_name,
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        manifest=json_manifest,
        artifact_root=pkg_root,
    )
    assert res_json["passed"] is True
    assert res_json["violation_codes"] == []
    assert res_json["manifest_mismatches"] == []
    _assert_utc_iso(res_json["timestamp_utc"])

    # 1c. Line-based text manifest file (sha384sum style)
    txt_manifest = tmp_path / "SHA384SUMS.txt"
    lines = [f"{digest}  {rel}" for rel, digest in sorted(manifest_dict.items())]
    txt_manifest.write_text("\n".join(lines) + "\n", encoding="utf-8")
    res_txt = gate.run_post_upgrade_parity_gate(
        pkg_root,
        package_name=pkg_name,
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        manifest=txt_manifest,
        artifact_root=pkg_root,
    )
    assert res_txt["passed"] is True
    assert res_txt["violation_codes"] == []
    assert res_txt["manifest_mismatches"] == []
    _assert_utc_iso(res_txt["timestamp_utc"])


def test_missing_subpackage_init_detected_and_non_packages_ignored(tmp_path: Path) -> None:
    pkg_name = "er3missinginit"
    pkg_root, _ = _create_package_tree(tmp_path, pkg_name)

    # Create subpackage and nested subpackage missing __init__.py
    (pkg_root / "orphan").mkdir()
    (pkg_root / "orphan" / "mod.py").write_text("X = 1\n", encoding="utf-8")
    (pkg_root / "alpha" / "deep_orphan").mkdir()
    (pkg_root / "alpha" / "deep_orphan" / "sub.py").write_text("Y = 2\n", encoding="utf-8")

    # Non-package directories that MUST be ignored
    for ignored in (
        "__pycache__",
        ".hidden",
        "pkg.egg-info",
        "pkg.dist-info",
        "alpha/__pycache__",
        "alpha/.cache",
    ):
        d = pkg_root / ignored
        d.mkdir(parents=True, exist_ok=True)
        (d / "ignored.py").write_text("Z = 3\n", encoding="utf-8")

    missing = gate.check_subpackage_init_parity(pkg_root)
    assert "orphan" in missing
    assert "alpha/deep_orphan" in missing
    assert all("__pycache__" not in m for m in missing)
    assert all(".hidden" not in m and ".cache" not in m for m in missing)
    assert all("egg-info" not in m and "dist-info" not in m for m in missing)

    res = gate.run_post_upgrade_parity_gate(
        pkg_root,
        package_name=pkg_name,
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
    )
    assert res["passed"] is False
    assert gate.VIOLATION_MISSING_INIT in res["violation_codes"]
    assert "orphan" in res["missing_init_dirs"]
    assert "alpha/deep_orphan" in res["missing_init_dirs"]


def test_missing_package_root_fails_closed(tmp_path: Path) -> None:
    missing_root = tmp_path / "does_not_exist"
    res = gate.run_post_upgrade_parity_gate(
        missing_root,
        package_name="er3nonexistent",
        python_executables=[sys.executable],
    )
    assert res["passed"] is False
    assert gate.VIOLATION_PACKAGE_ROOT_MISSING in res["violation_codes"]


def test_broken_isolated_import_fails_even_with_cwd_shadow_package(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    pkg_name = "er3shadowprobe"
    shadow_dir = tmp_path / "shadow_cwd"
    broken_dir = tmp_path / "real_target"
    shadow_dir.mkdir()
    broken_dir.mkdir()

    # Valid shadowing package in caller's CWD
    _create_package_tree(shadow_dir, pkg_name, broken_sub=False)
    # Broken real package targeted by sys_path_entries
    broken_root, _ = _create_package_tree(broken_dir, pkg_name, broken_sub=True)

    monkeypatch.chdir(shadow_dir)

    res = gate.run_post_upgrade_parity_gate(
        broken_root,
        package_name=pkg_name,
        subpackages=[f"{pkg_name}.alpha"],
        python_executables=[sys.executable],
        sys_path_entries=[broken_dir],
    )
    assert res["passed"] is False
    assert gate.VIOLATION_IMPORT_FAILED in res["violation_codes"]


def test_isolated_import_fails_when_only_cwd_has_package(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    pkg_name = "er3cwdonlyunique"
    shadow_dir = tmp_path / "cwd_only"
    empty_dir = tmp_path / "empty_sys_path"
    shadow_dir.mkdir()
    empty_dir.mkdir()
    shadow_root, _ = _create_package_tree(shadow_dir, pkg_name, broken_sub=False)

    monkeypatch.chdir(shadow_dir)

    # Do NOT pass shadow_dir in sys_path_entries; -I + temp cwd must not find it.
    failures = gate.check_isolated_multi_python_imports(
        pkg_name,
        subpackages=[f"{pkg_name}.alpha"],
        python_executables=[sys.executable],
        sys_path_entries=[empty_dir],
    )
    assert failures, "Expected isolated import to fail when package only exists in CWD"
    assert any(not f.get("ok") and f.get("returncode", 0) != 0 for f in failures)
    assert shadow_root.is_dir()


def test_one_byte_tamper_fails_sha384_manifest(tmp_path: Path) -> None:
    pkg_name = "er3tamperpkg"
    pkg_root, manifest_dict = _create_package_tree(tmp_path, pkg_name)

    target = pkg_root / "alpha" / "helper.py"
    raw = bytearray(target.read_bytes())
    raw[-1] ^= 0x01
    target.write_bytes(bytes(raw))

    mismatches = gate.check_sha384_manifest(pkg_root, manifest_dict)
    assert any(m.get("reason") == gate.VIOLATION_MANIFEST_DIGEST_MISMATCH for m in mismatches)

    res = gate.run_post_upgrade_parity_gate(
        pkg_root,
        package_name=pkg_name,
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        manifest=manifest_dict,
        artifact_root=pkg_root,
    )
    assert res["passed"] is False
    assert gate.VIOLATION_MANIFEST_DIGEST_MISMATCH in res["violation_codes"]
    assert res["manifest_mismatches"]


def test_manifest_error_modes_fail_closed(tmp_path: Path) -> None:
    pkg_name = "er3manifesterrs"
    pkg_root, valid_manifest = _create_package_tree(tmp_path, pkg_name)

    # 6a. Missing manifest file
    res_missing = gate.run_post_upgrade_parity_gate(
        pkg_root,
        package_name=pkg_name,
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        manifest=tmp_path / "missing_manifest.json",
        artifact_root=pkg_root,
    )
    assert res_missing["passed"] is False
    assert gate.VIOLATION_MANIFEST_MISSING in res_missing["violation_codes"]

    # 6b. enforce_manifest=True with manifest=None
    res_enforced_none = gate.run_post_upgrade_parity_gate(
        pkg_root,
        package_name=pkg_name,
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        manifest=None,
        enforce_manifest=True,
        artifact_root=pkg_root,
    )
    assert res_enforced_none["passed"] is False
    assert gate.VIOLATION_MANIFEST_MISSING in res_enforced_none["violation_codes"]

    # 6c. Malformed manifest JSON
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not-valid-json", encoding="utf-8")
    _, bad_errs = gate.load_sha384_manifest(bad_json)
    assert any(e.get("reason") == gate.VIOLATION_MANIFEST_MALFORMED for e in bad_errs)

    # 6d. Invalid digest length and non-hex characters
    bad_len = dict(valid_manifest)
    bad_len["__init__.py"] = "abcd1234"
    errs_len = gate.check_sha384_manifest(pkg_root, bad_len)
    assert any(e.get("reason") == gate.VIOLATION_MANIFEST_INVALID_DIGEST for e in errs_len)

    bad_hex = dict(valid_manifest)
    bad_hex["__init__.py"] = "z" * 96
    errs_hex = gate.check_sha384_manifest(pkg_root, bad_hex)
    assert any(e.get("reason") == gate.VIOLATION_MANIFEST_INVALID_DIGEST for e in errs_hex)

    # 6e. Missing listed artifact
    missing_art = dict(valid_manifest)
    missing_art["alpha/ghost.py"] = _sha384_bytes(b"ghost")
    errs_art = gate.check_sha384_manifest(pkg_root, missing_art)
    assert any(e.get("reason") == gate.VIOLATION_MANIFEST_FILE_MISSING for e in errs_art)

    # 6f. Path traversal (relative ../ and synthetic absolute path)
    trav_rel = {"../secret.py": _sha384_bytes(b"secret")}
    errs_trav_rel = gate.check_sha384_manifest(pkg_root, trav_rel)
    assert any(e.get("reason") == gate.VIOLATION_MANIFEST_PATH_TRAVERSAL for e in errs_trav_rel)

    trav_abs = {_synthetic_abs_path(): _sha384_bytes(b"abs")}
    errs_trav_abs = gate.check_sha384_manifest(pkg_root, trav_abs)
    assert any(e.get("reason") == gate.VIOLATION_MANIFEST_PATH_TRAVERSAL for e in errs_trav_abs)


def test_discover_host_pythons_deduplicated_and_includes_current() -> None:
    found = gate.discover_host_pythons([sys.executable, sys.executable])
    assert found
    norm_found = [os.path.normcase(os.path.realpath(p)) for p in found]
    assert len(norm_found) == len(set(norm_found))
    current_norm = os.path.normcase(os.path.realpath(sys.executable))
    assert current_norm in norm_found
    assert all(Path(p).is_file() for p in found)


def test_compute_file_sha384_matches_hashlib(tmp_path: Path) -> None:
    sample = tmp_path / "sample.bin"
    payload = b"er3-sha384-digest-payload\x00\xff"
    sample.write_bytes(payload)
    assert gate.compute_file_sha384(sample) == _sha384_bytes(payload)


def test_downstream_auto_upgrade_verify_post_upgrade_parity_gate_wiring(tmp_path: Path) -> None:
    pkg_name = "er3dauwiring"
    pkg_root, manifest = _create_package_tree(tmp_path, pkg_name)

    ok_res = dau.verify_post_upgrade_parity_gate(
        package_root=pkg_root,
        package_name=pkg_name,
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
        manifest=manifest,
        artifact_root=pkg_root,
    )
    assert ok_res["passed"] is True

    # Break subpackage __init__.py parity
    (pkg_root / "missing_init_sub").mkdir()
    (pkg_root / "missing_init_sub" / "m.py").write_text("X = 1\n", encoding="utf-8")

    fail_res = dau.verify_post_upgrade_parity_gate(
        package_root=pkg_root,
        package_name=pkg_name,
        python_executables=[sys.executable],
        sys_path_entries=[tmp_path],
    )
    assert fail_res["passed"] is False
    assert gate.VIOLATION_MISSING_INIT in fail_res["violation_codes"]


def test_verify_live_install_health_fails_closed_on_parity_gate_failure(tmp_path: Path) -> None:
    pkg_name = "er3healthparity"
    pkg_root, _ = _create_package_tree(tmp_path, pkg_name)
    (pkg_root / "orphan").mkdir()
    (pkg_root / "orphan" / "bad.py").write_text("X = 1\n", encoding="utf-8")

    health = dau.verify_live_install_health(
        python_executable=sys.executable,
        check_parity_gate=True,
        parity_package_root=pkg_root,
        parity_package_name=pkg_name,
    )
    assert health["ok"] is False
    assert health.get("error")


def test_run_downstream_auto_upgrade_fails_on_tampered_parity_manifest(tmp_path: Path) -> None:
    repo_root = tmp_path / "downstream_repo"
    ops_dir = repo_root / ".ops"
    ops_dir.mkdir(parents=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "auto_upgrade": {
                    "enabled": True,
                    "channel": "latest",
                    "check_interval_minutes": 15,
                    "allow_major": False,
                    "verify_canary": True,
                    "rollback_on_failure": False,
                }
            }
        ),
        encoding="utf-8",
    )

    state_dir = tmp_path / "state"
    state_dir.mkdir()
    tampered_manifest = tmp_path / "tampered_manifest.json"
    tampered_manifest.write_text(
        json.dumps({"__init__.py": "0" * 96}),
        encoding="utf-8",
    )

    def _fake_fetch(**_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "not_modified": False,
            "tag": "v1.2.4",
            "version": "1.2.4",
            "etag": '"etag-er3"',
            "wheel_sha256_verified": True,
        }

    def _fake_upgrade(_target_ref: str, **_kwargs: Any) -> dict[str, Any]:
        return {
            "ok": True,
            "changed": True,
            "status": "upgraded",
            "from_version": "1.2.3",
            "to_version": "1.2.4",
            "installed_version": "1.2.4",
            "wheel_sha256_verified": True,
            "canary_ok": True,
            "rolled_back": False,
        }

    receipt = dau.run_downstream_auto_upgrade(
        repo_root,
        force=True,
        state_dir=state_dir,
        installed_version="1.2.3",
        fetch_fn=_fake_fetch,
        upgrade_runner=_fake_upgrade,
        pre_swap_canary=lambda: {"ok": True, "canary_ok": True},
        parity_manifest_path=tampered_manifest,
        check_parity_gate=True,
        now=datetime(2027, 1, 1, 16, 0, 0, tzinfo=timezone.utc),
    )
    assert receipt["status"] == "failed"
    assert receipt["canary_ok"] is False
    assert "post_upgrade_parity_gate_failed:" in receipt.get("error", "")
    assert receipt.get("parity_gate", {}).get("passed") is False
