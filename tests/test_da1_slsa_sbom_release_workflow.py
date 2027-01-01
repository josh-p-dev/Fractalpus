"""DA-1 (#8508) tests for SLSA Level 3 attestation, CycloneDX 1.5 SBOM, and keyless Cosign release workflow."""

from __future__ import annotations

import hashlib
import json
from pathlib import Path

from fractalpus.release_train.end_user_proof_pack import (
    generate_cyclonedx_sbom,
    validate_supply_chain_companions,
)

_REPO_ROOT = Path(__file__).resolve().parent.parent
_RELEASE_YML = _REPO_ROOT / ".github" / "workflows" / "release.yml"


def _parse_workflow_permissions(text: str) -> tuple[dict[str, str], dict[str, dict[str, str]]]:
    """Pure-stdlib line parser extracting top-level and per-job ``permissions:`` blocks."""
    top_perms: dict[str, str] = {}
    job_perms: dict[str, dict[str, str]] = {}

    section: str | None = None
    in_top_perms = False
    current_job: str | None = None
    in_job_perms = False

    for raw_line in text.splitlines():
        stripped = raw_line.strip()
        if not stripped or stripped.startswith("#"):
            continue

        indent = len(raw_line) - len(raw_line.lstrip(" "))

        if indent == 0:
            in_top_perms = False
            in_job_perms = False
            current_job = None
            if stripped == "permissions:":
                section = "permissions"
                in_top_perms = True
            elif stripped == "jobs:":
                section = "jobs"
            else:
                section = stripped.rstrip(":")
            continue

        if section == "permissions" and in_top_perms and indent == 2:
            if ":" in stripped:
                key, value = stripped.split(":", 1)
                top_perms[key.strip()] = value.strip()
            continue

        if section == "jobs":
            if indent == 2 and stripped.endswith(":"):
                current_job = stripped[:-1].strip()
                in_job_perms = False
                job_perms.setdefault(current_job, {})
                continue
            if current_job is not None:
                if indent == 4:
                    in_job_perms = stripped == "permissions:"
                    continue
                if in_job_perms and indent == 6 and ":" in stripped:
                    key, value = stripped.split(":", 1)
                    job_perms[current_job][key.strip()] = value.strip()

    return top_perms, job_perms


def test_release_workflow_permissions_scoped_strictly() -> None:
    text = _RELEASE_YML.read_text(encoding="utf-8")
    top_perms, job_perms = _parse_workflow_permissions(text)

    assert "id-token" not in top_perms
    assert "attestations" not in top_perms

    assert "attest-and-sign" in job_perms
    attest_perms = job_perms["attest-and-sign"]
    assert attest_perms.get("id-token") == "write"
    assert attest_perms.get("attestations") == "write"

    for job_name, perms in job_perms.items():
        if job_name == "attest-and-sign":
            continue
        assert perms.get("attestations") != "write", (
            f"attestations: write must be scoped to attest-and-sign, found in {job_name}"
        )
        if perms.get("id-token") == "write":
            assert job_name == "publish-pypi", (
                f"id-token: write only permitted in attest-and-sign and publish-pypi, found in {job_name}"
            )


def test_release_workflow_references_slsa_sbom_cosign_and_sha384sums() -> None:
    text = _RELEASE_YML.read_text(encoding="utf-8")

    assert "actions/attest-build-provenance" in text
    assert "fractalpus-{version}.cdx.json" in text
    assert "cosign sign-blob" in text
    assert "--bundle" in text
    assert ".sigstore.json" in text
    assert "SHA384SUMS" in text
    assert "SHA256SUMS.txt" in text


def test_generate_cyclonedx_sbom_deterministic_with_hashes(tmp_path: Path) -> None:
    wheel = tmp_path / "fractalpus-1.2.3-py3-none-any.whl"
    wheel_bytes = b"wheel-content-123"
    wheel.write_bytes(wheel_bytes)

    sdist = tmp_path / "fractalpus-1.2.3.tar.gz"
    sdist_bytes = b"sdist-content-456"
    sdist.write_bytes(sdist_bytes)

    sbom_a = generate_cyclonedx_sbom(
        "1.2.3",
        artifacts=[sdist, wheel],
        toolchain_versions={"rust": "1.80.0", "blood": "0.1.0"},
        repo="josh-p-dev/Fractalpus",
    )
    sbom_b = generate_cyclonedx_sbom(
        "1.2.3",
        artifacts=[wheel, sdist],
        toolchain_versions={"blood": "0.1.0", "rust": "1.80.0"},
        repo="josh-p-dev/Fractalpus",
    )

    assert json.dumps(sbom_a, sort_keys=True) == json.dumps(sbom_b, sort_keys=True)
    assert sbom_a["bomFormat"] == "CycloneDX"
    assert sbom_a["specVersion"] == "1.5"
    assert sbom_a["dependencies"] == [{"dependsOn": [], "ref": "fractalpus@1.2.3"}]

    components = {c["name"]: c for c in sbom_a["components"]}
    assert set(components) == {wheel.name, sdist.name}

    for path, content in ((wheel, wheel_bytes), (sdist, sdist_bytes)):
        hashes = {h["alg"]: h["content"] for h in components[path.name]["hashes"]}
        assert hashes["SHA-256"] == hashlib.sha256(content).hexdigest().lower()
        assert hashes["SHA-384"] == hashlib.sha384(content).hexdigest().lower()


def test_validate_supply_chain_companions_fail_closed_and_pass(tmp_path: Path) -> None:
    artifact_name = "fractalpus-1.2.3-py3-none-any.whl"
    sbom_name = "fractalpus-1.2.3.cdx.json"
    (tmp_path / artifact_name).write_bytes(b"pkg")

    # Missing both .cdx.json and .sigstore.json
    res_missing_both = validate_supply_chain_companions(tmp_path, version="1.2.3")
    assert res_missing_both["passed"] is False
    assert sbom_name in res_missing_both["missing"]
    assert f"{artifact_name}.sigstore.json" in res_missing_both["missing"]

    # Add SBOM, still missing .sigstore.json
    (tmp_path / sbom_name).write_text("{}", encoding="utf-8")
    res_missing_sig = validate_supply_chain_companions(tmp_path, version="1.2.3")
    assert res_missing_sig["passed"] is False
    assert f"{artifact_name}.sigstore.json" in res_missing_sig["missing"]
    assert f"{sbom_name}.sigstore.json" in res_missing_sig["missing"]

    # Add signature bundles and optional SHA384SUMS
    (tmp_path / f"{artifact_name}.sigstore.json").write_text("{}", encoding="utf-8")
    (tmp_path / f"{sbom_name}.sigstore.json").write_text("{}", encoding="utf-8")
    (tmp_path / "SHA384SUMS").write_text("abc  file\n", encoding="utf-8")

    res_ok = validate_supply_chain_companions(tmp_path, version="1.2.3")
    assert res_ok["passed"] is True
    assert res_ok["missing"] == []
    assert res_ok["sha384sums_present"] is True
