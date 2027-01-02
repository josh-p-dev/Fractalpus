"""Adversarial tests for HT-3 #9381: clean-room wheel-install parity gate."""

from __future__ import annotations

import hashlib
import json
import zipfile
from pathlib import Path

from fractalpus.upgrade_cells.provenance_clean_room_parity_verifier import (
    verify_clean_room_wheel_parity,
    verify_parity_receipt,
)


def _make_wheel(path: Path, *, name: str = "fractalpus", version: str = "5.21.99") -> tuple[str, str]:
    with zipfile.ZipFile(path, "w") as zf:
        zf.writestr(
            f"{name}-{version}.dist-info/METADATA",
            f"Metadata-Version: 2.1\nName: {name}\nVersion: {version}\n",
        )
        zf.writestr(f"{name}/__init__.py", f'__version__ = "{version}"\n')
    data = path.read_bytes()
    return hashlib.sha256(data).hexdigest().lower(), hashlib.sha384(data).hexdigest().lower()


def _make_clean_room_paths(tmp_path: Path) -> tuple[Path, Path, Path]:
    prefix = tmp_path / "clean_room"
    imp_path = prefix / "lib" / "site-packages" / "fractalpus" / "__init__.py"
    cli_path = prefix / "bin" / "fractalpus"
    imp_path.parent.mkdir(parents=True, exist_ok=True)
    cli_path.parent.mkdir(parents=True, exist_ok=True)
    imp_path.write_text("# clean-room\n", encoding="utf-8")
    cli_path.write_text("#!/bin/sh\n", encoding="utf-8")
    return prefix, imp_path, cli_path


def test_verified_clean_room_wheel_and_receipt(tmp_path: Path) -> None:
    wheel = tmp_path / "fractalpus-5.21.99-py3-none-any.whl"
    sha256, sha384 = _make_wheel(wheel, version="5.21.99")
    prov = tmp_path / "provenance.json"
    prov.write_text(json.dumps({"algorithm": "sha384", "sha384": sha384}), encoding="utf-8")
    prefix, imp_path, cli_path = _make_clean_room_paths(tmp_path)

    res = verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=sha256,
        provenance_record_path=prov,
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=imp_path,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    assert res["ok"] is True
    assert res["reason"] == "verified"
    assert res["artifact_sha384"] == sha384
    receipt = res["parity_receipt"]
    assert receipt is not None
    assert verify_parity_receipt(receipt)["ok"] is True


def test_rejects_tampered_sha256(tmp_path: Path) -> None:
    wheel = tmp_path / "fractalpus-5.21.99-py3-none-any.whl"
    sha256, sha384 = _make_wheel(wheel, version="5.21.99")
    bad_sha256 = ("0" if sha256[0] != "0" else "f") + sha256[1:]
    prefix, imp_path, cli_path = _make_clean_room_paths(tmp_path)

    res = verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=bad_sha256,
        expected_sha384=sha384,
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=imp_path,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    assert res["ok"] is False
    assert res["reason"] == "digest_mismatch"
    assert res["parity_receipt"] is None


def test_rejects_tampered_sha384(tmp_path: Path) -> None:
    wheel = tmp_path / "fractalpus-5.21.99-py3-none-any.whl"
    sha256, sha384 = _make_wheel(wheel, version="5.21.99")
    bad_sha384 = ("0" if sha384[0] != "0" else "f") + sha384[1:]
    prefix, imp_path, cli_path = _make_clean_room_paths(tmp_path)

    res = verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=sha256,
        expected_sha384=bad_sha384,
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=imp_path,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    assert res["ok"] is False
    assert res["reason"] == "sha384_digest_mismatch"


def test_rejects_missing_or_malformed_provenance(tmp_path: Path) -> None:
    wheel = tmp_path / "fractalpus-5.21.99-py3-none-any.whl"
    sha256, _sha384 = _make_wheel(wheel, version="5.21.99")
    prefix, imp_path, cli_path = _make_clean_room_paths(tmp_path)

    # Missing SHA-256 (unsigned/unhashed wheel)
    res_no_256 = verify_clean_room_wheel_parity(
        wheel,
        expected_sha256="",
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=imp_path,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    assert res_no_256["ok"] is False
    assert res_no_256["reason"] == "missing_sha256_digest"

    # Missing SHA-384 provenance
    res_no_384 = verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=sha256,
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=imp_path,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    assert res_no_384["ok"] is False
    assert res_no_384["reason"] == "missing_sha384_provenance"

    # Malformed non-finite JSON provenance
    bad_prov = tmp_path / "bad_prov.json"
    bad_prov.write_text('{"sha384": NaN}', encoding="utf-8")
    res_nan = verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=sha256,
        provenance_record_path=bad_prov,
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=imp_path,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    assert res_nan["ok"] is False
    assert res_nan["reason"] == "malformed_sha384_provenance"

    # Wrong-length SHA-384
    res_short = verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=sha256,
        expected_sha384="abcd1234",
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=imp_path,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    assert res_short["ok"] is False
    assert res_short["reason"] == "malformed_sha384_provenance"


def test_rejects_version_mismatch(tmp_path: Path) -> None:
    wheel = tmp_path / "fractalpus-5.21.99-py3-none-any.whl"
    sha256, sha384 = _make_wheel(wheel, version="5.21.99")
    prefix, imp_path, cli_path = _make_clean_room_paths(tmp_path)

    res = verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=sha256,
        expected_sha384=sha384,
        expected_version="5.21.99",
        installed_version="5.21.98",
        clean_room_prefix=prefix,
        resolved_import_path=imp_path,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    assert res["ok"] is False
    assert res["reason"] == "version_mismatch"


def test_rejects_shadowed_import_and_cli_paths(tmp_path: Path) -> None:
    wheel = tmp_path / "fractalpus-5.21.99-py3-none-any.whl"
    sha256, sha384 = _make_wheel(wheel, version="5.21.99")
    prefix, imp_path, cli_path = _make_clean_room_paths(tmp_path)
    shadow_imp = tmp_path / "editable_checkout" / "fractalpus" / "__init__.py"
    shadow_cli = tmp_path / "stale_bin" / "fractalpus"
    shadow_imp.parent.mkdir(parents=True, exist_ok=True)
    shadow_cli.parent.mkdir(parents=True, exist_ok=True)
    shadow_imp.write_text("# shadow\n", encoding="utf-8")
    shadow_cli.write_text("#!/bin/sh\n", encoding="utf-8")

    res_imp = verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=sha256,
        expected_sha384=sha384,
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=shadow_imp,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    assert res_imp["ok"] is False
    assert res_imp["reason"] == "import_path_shadow_drift"

    res_cli = verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=sha256,
        expected_sha384=sha384,
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=imp_path,
        resolved_cli_path=shadow_cli,
        which_fn=lambda _name: None,
    )
    assert res_cli["ok"] is False
    assert res_cli["reason"] == "cli_path_shadow_drift"


def test_rejects_tampered_parity_receipt(tmp_path: Path) -> None:
    wheel = tmp_path / "fractalpus-5.21.99-py3-none-any.whl"
    sha256, sha384 = _make_wheel(wheel, version="5.21.99")
    prefix, imp_path, cli_path = _make_clean_room_paths(tmp_path)

    res = verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=sha256,
        expected_sha384=sha384,
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=imp_path,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    receipt = dict(res["parity_receipt"])
    receipt["installed_version"] = "5.21.00"
    checked = verify_parity_receipt(receipt)
    assert checked["ok"] is False
    assert checked["reason"] == "receipt_invalid"


def test_live_entrypoint_provenance_verifier_delegation(tmp_path: Path) -> None:
    from fractalpus.upgrade_cells import provenance_verifier

    wheel = tmp_path / "fractalpus-5.21.99-py3-none-any.whl"
    sha256, sha384 = _make_wheel(wheel, version="5.21.99")
    prov = tmp_path / "provenance.json"
    prov.write_text(json.dumps({"algorithm": "sha384", "sha384": sha384}), encoding="utf-8")
    prefix, imp_path, cli_path = _make_clean_room_paths(tmp_path)

    # Approved clean-room wheel parity via live provenance_verifier entrypoint.
    ok_res = provenance_verifier.verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=sha256,
        provenance_record_path=prov,
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=imp_path,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    assert ok_res["ok"] is True
    assert ok_res["reason"] == "verified"
    assert ok_res["artifact_sha384"] == sha384
    receipt = ok_res["parity_receipt"]
    assert receipt is not None
    assert verify_parity_receipt(receipt)["ok"] is True

    # Fail-closed rejection on tampered SHA-256 digest via live entrypoint.
    bad_sha256 = ("0" if sha256[0] != "0" else "f") + sha256[1:]
    bad_digest_res = provenance_verifier.verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=bad_sha256,
        expected_sha384=sha384,
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=imp_path,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    assert bad_digest_res["ok"] is False
    assert bad_digest_res["reason"] == "digest_mismatch"
    assert bad_digest_res["parity_receipt"] is None

    # Fail-closed rejection on shadowed import path via live entrypoint.
    shadow_imp = tmp_path / "editable_checkout" / "fractalpus" / "__init__.py"
    shadow_imp.parent.mkdir(parents=True, exist_ok=True)
    shadow_imp.write_text("# shadow\n", encoding="utf-8")
    shadow_res = provenance_verifier.verify_clean_room_wheel_parity(
        wheel,
        expected_sha256=sha256,
        expected_sha384=sha384,
        expected_version="5.21.99",
        installed_version="5.21.99",
        clean_room_prefix=prefix,
        resolved_import_path=shadow_imp,
        resolved_cli_path=cli_path,
        which_fn=lambda _name: None,
    )
    assert shadow_res["ok"] is False
    assert shadow_res["reason"] == "import_path_shadow_drift"
    assert shadow_res["parity_receipt"] is None
