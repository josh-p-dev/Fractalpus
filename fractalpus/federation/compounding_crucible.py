"""Live Downstream Multi-Repo Federation & Auto-Upgrade Compounding Crucible.

Proves end-to-end across clean-room Python, TypeScript, and Rust git repos:
1. Repo A learns an epistemic scar and promotes a verified SmartScript.
2. Fail-closed consent gating blocks publish before explicit grant.
3. Bucket-A airlock rejects synthetic secrets, machine-local paths, and
   private repo identifiers, while permitting clean payloads into the hub.
4. Peer downstream repos import, list, and execute the federated scar and
   SmartScript with real subprocess receipts.
5. Micro-release zip upgrade rejects tampered SHA-256 checksums, applies
   clean verified upgrades atomically, and auto-rolls back to byte-for-byte
   identical state on injected canary failure.
"""

from __future__ import annotations

import hashlib
import json
import os
import shutil
import subprocess
import sys
import tempfile
import time
import zipfile
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.federation.airlock import (
    AirlockRejectedError,
    scan_bucket_a_airlock,
)
from fractalpus.federation.bridge import (
    execute_imported_smartscript,
    list_imported_scars,
    list_imported_smartscripts,
    publish_scar,
    publish_smartscript,
    pull_federated,
)
from fractalpus.federation.consent import grant_repo_consent
from fractalpus.federation_v2.types import ConsentRequiredError
from fractalpus.upgrade_cells.canary_rollback import (
    apply_upgrade_with_canary_rollback,
    safe_extract_zip,
    verify_release_artifacts,
)

DEFAULT_BUDGET_SECONDS: float = 60.0
_EXPECTED_SCRIPT_MARKER = "SMARTSCRIPT_CRUCIBLE_OK"
_PRIVATE_REPO_NAME = "acme-stealth-billing-private"


@dataclass(frozen=True)
class CrucibleRepoSpec:
    """Metadata for a clean-room downstream git repository created by the crucible."""

    name: str
    language: str
    marker_file: str
    path: str

    def to_dict(self) -> dict[str, Any]:
        return {
            "name": self.name,
            "language": self.language,
            "marker_file": self.marker_file,
            "path": self.path,
        }


@dataclass(frozen=True)
class AirlockProofReceipt:
    """Receipt verifying consent gating and Bucket-A airlock fail-closed rejections."""

    passed: bool
    consent_blocked_before_grant: bool
    secret_rejected: bool
    local_path_rejected: bool
    private_repo_rejected: bool
    secret_codes: tuple[str, ...]
    local_path_codes: tuple[str, ...]
    private_repo_codes: tuple[str, ...]
    clean_scar_published: bool
    clean_smartscript_published: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "consent_blocked_before_grant": self.consent_blocked_before_grant,
            "secret_rejected": self.secret_rejected,
            "local_path_rejected": self.local_path_rejected,
            "private_repo_rejected": self.private_repo_rejected,
            "secret_codes": list(self.secret_codes),
            "local_path_codes": list(self.local_path_codes),
            "private_repo_codes": list(self.private_repo_codes),
            "clean_scar_published": self.clean_scar_published,
            "clean_smartscript_published": self.clean_smartscript_published,
        }


@dataclass(frozen=True)
class FederationTransferReceipt:
    """Receipt verifying scar and SmartScript import + execution across peer repos."""

    passed: bool
    source_repo: str
    target_repos: tuple[str, ...]
    imported_scar_counts: dict[str, int]
    imported_smartscript_counts: dict[str, int]
    smartscript_executions: dict[str, dict[str, Any]]

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "source_repo": self.source_repo,
            "target_repos": list(self.target_repos),
            "imported_scar_counts": dict(self.imported_scar_counts),
            "imported_smartscript_counts": dict(self.imported_smartscript_counts),
            "smartscript_executions": {
                k: dict(v) for k, v in self.smartscript_executions.items()
            },
        }


@dataclass(frozen=True)
class UpgradeRollbackReceipt:
    """Receipt verifying SHA-256 verification, atomic swap, and canary rollback."""

    passed: bool
    tampered_sha256_rejected: bool
    clean_sha256_verified: bool
    clean_upgrade_status: str
    clean_upgrade_version: str
    injected_failure_rolled_back: bool
    rollback_status: str
    pre_upgrade_digest: str
    post_rollback_digest: str
    bytes_identical_after_rollback: bool

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "tampered_sha256_rejected": self.tampered_sha256_rejected,
            "clean_sha256_verified": self.clean_sha256_verified,
            "clean_upgrade_status": self.clean_upgrade_status,
            "clean_upgrade_version": self.clean_upgrade_version,
            "injected_failure_rolled_back": self.injected_failure_rolled_back,
            "rollback_status": self.rollback_status,
            "pre_upgrade_digest": self.pre_upgrade_digest,
            "post_rollback_digest": self.post_rollback_digest,
            "bytes_identical_after_rollback": self.bytes_identical_after_rollback,
        }


@dataclass(frozen=True)
class CompoundingCrucibleReceipt:
    """Top-level receipt for the live downstream federation & upgrade crucible."""

    passed: bool
    elapsed_seconds: float
    budget_seconds: float
    repos: tuple[CrucibleRepoSpec, ...]
    airlock_proof: AirlockProofReceipt
    federation_transfer: FederationTransferReceipt
    upgrade_rollback: UpgradeRollbackReceipt
    error: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "passed": self.passed,
            "elapsed_seconds": self.elapsed_seconds,
            "budget_seconds": self.budget_seconds,
            "repos": [r.to_dict() for r in self.repos],
            "airlock_proof": self.airlock_proof.to_dict(),
            "federation_transfer": self.federation_transfer.to_dict(),
            "upgrade_rollback": self.upgrade_rollback.to_dict(),
            "error": self.error,
        }


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _directory_digest(root: Path) -> str:
    """Compute a deterministic SHA-256 digest over all relative file paths and contents."""
    h = hashlib.sha256()
    for path in sorted(p for p in root.rglob("*") if p.is_file()):
        rel = path.relative_to(root).as_posix()
        h.update(rel.encode("utf-8"))
        h.update(b"\0")
        h.update(_sha256_file(path).encode("ascii"))
        h.update(b"\n")
    return h.hexdigest().lower()


def _init_git_repo(repo_dir: Path, language: str, marker_file: str, marker_content: str) -> None:
    repo_dir.mkdir(parents=True, exist_ok=True)
    (repo_dir / marker_file).write_text(marker_content, encoding="utf-8")
    (repo_dir / "README.md").write_text(f"# {repo_dir.name} ({language})\n", encoding="utf-8")
    subprocess.run(
        ["git", "init", "-q"],
        cwd=str(repo_dir),
        check=True,
        capture_output=True,
        text=True,
    )


def _create_clean_room_repos(base_dir: Path) -> tuple[CrucibleRepoSpec, ...]:
    specs: list[tuple[str, str, str, str]] = [
        (
            "py-downstream",
            "python",
            "pyproject.toml",
            '[project]\nname = "py-downstream"\nversion = "0.1.0"\n',
        ),
        (
            "ts-downstream",
            "typescript",
            "package.json",
            json.dumps({"name": "ts-downstream", "version": "0.1.0", "private": True}, indent=2) + "\n",
        ),
        (
            "rs-downstream",
            "rust",
            "Cargo.toml",
            '[package]\nname = "rs-downstream"\nversion = "0.1.0"\nedition = "2021"\n',
        ),
    ]
    created: list[CrucibleRepoSpec] = []
    for name, language, marker_file, content in specs:
        repo_path = base_dir / name
        _init_git_repo(repo_path, language, marker_file, content)
        created.append(
            CrucibleRepoSpec(
                name=name,
                language=language,
                marker_file=marker_file,
                path=str(repo_path),
            )
        )
    return tuple(created)


def _run_airlock_and_publish_proof(
    source_repo: Path,
    hub_dir: Path,
    global_consent_path: Path,
) -> AirlockProofReceipt:
    scar_title = "Atomic lockfile swap prevents partial writes"
    scar_summary = "Always stage writes to a sibling temp file and replace atomically."
    scar_fix = "Use os.replace on a staged tempfile in the target directory."

    # 1. Fail-closed consent gate BEFORE granting consent.
    consent_blocked = False
    try:
        publish_scar(
            source_repo,
            title=scar_title,
            summary=scar_summary,
            fix=scar_fix,
            hub_dir=hub_dir,
            global_consent_path=global_consent_path,
        )
    except ConsentRequiredError:
        consent_blocked = True

    # 2. Grant explicit consent for Repo A.
    grant_repo_consent(
        source_repo,
        scope="all_local_repos",
        global_consent_path=global_consent_path,
    )

    # 3. Synthetic secrets must be rejected by Bucket-A airlock.
    fake_openai = "sk-" + "proj" + "1234567890abcdefghijklmnop"
    fake_ghp = "ghp_" + "1234567890abcdefghijklmnopqrstuvwxyz1234"
    secret_decision = scan_bucket_a_airlock(
        {
            "kind": "scar",
            "title": "Secret leak probe",
            "payload": {"summary": f"token {fake_openai} and {fake_ghp}"},
        },
        stage="publish",
        source_repo_path=source_repo,
    )
    secret_rejected = not secret_decision.allowed
    secret_codes = secret_decision.codes

    # 4. Machine-local paths must be rejected by Bucket-A airlock.
    fake_win_path = "C:" + "\\Users\\" + "alice" + "\\secret\\config.json"
    fake_linux_path = "/" + "home/" + "bob" + "/.env"
    local_path_decision = scan_bucket_a_airlock(
        {
            "kind": "scar",
            "title": "Local path leak probe",
            "payload": {
                "summary": f"Failed reading {fake_win_path} and {fake_linux_path}",
            },
        },
        stage="publish",
        source_repo_path=source_repo,
    )
    local_path_rejected = not local_path_decision.allowed
    local_path_codes = local_path_decision.codes

    # 5. Private repo name must be rejected by Bucket-A airlock via bridge publish.
    private_repo_rejected = False
    private_repo_codes: tuple[str, ...] = ()
    try:
        publish_scar(
            source_repo,
            title="Private repo leak probe",
            summary=f"Observed in {_PRIVATE_REPO_NAME} during build.",
            hub_dir=hub_dir,
            forbidden_identifiers=(_PRIVATE_REPO_NAME,),
            global_consent_path=global_consent_path,
        )
    except AirlockRejectedError as exc:
        private_repo_rejected = True
        private_repo_codes = exc.decision.codes

    # 6. Clean scar and SmartScript must pass airlock and publish to hub.
    scar_receipt = publish_scar(
        source_repo,
        title=scar_title,
        summary=scar_summary,
        fix=scar_fix,
        symptom="Truncated state JSON on crash",
        tags=("atomic-io", "reliability"),
        hub_dir=hub_dir,
        global_consent_path=global_consent_path,
    )
    clean_scar_published = bool(scar_receipt.content_hash)

    smartscript_body = (
        "import sys\n"
        f"print('{_EXPECTED_SCRIPT_MARKER}:' + ','.join(sys.argv[1:]))\n"
    )
    script_receipt = publish_smartscript(
        source_repo,
        smartscript_id="atomic-check-v1",
        title="Atomic Check SmartScript",
        script_body=smartscript_body,
        language="python",
        description="Verifies federated SmartScript execution across peer repos.",
        tags=("crucible", "atomic-io"),
        hub_dir=hub_dir,
        global_consent_path=global_consent_path,
    )
    clean_smartscript_published = bool(script_receipt.content_hash)

    passed = (
        consent_blocked
        and secret_rejected
        and local_path_rejected
        and private_repo_rejected
        and clean_scar_published
        and clean_smartscript_published
    )
    return AirlockProofReceipt(
        passed=passed,
        consent_blocked_before_grant=consent_blocked,
        secret_rejected=secret_rejected,
        local_path_rejected=local_path_rejected,
        private_repo_rejected=private_repo_rejected,
        secret_codes=secret_codes,
        local_path_codes=local_path_codes,
        private_repo_codes=private_repo_codes,
        clean_scar_published=clean_scar_published,
        clean_smartscript_published=clean_smartscript_published,
    )


def _run_federation_transfer_proof(
    source_spec: CrucibleRepoSpec,
    target_specs: tuple[CrucibleRepoSpec, ...],
    hub_dir: Path,
    global_consent_path: Path,
) -> FederationTransferReceipt:
    scar_counts: dict[str, int] = {}
    script_counts: dict[str, int] = {}
    executions: dict[str, dict[str, Any]] = {}

    for spec in target_specs:
        target_path = Path(spec.path)
        grant_repo_consent(
            target_path,
            scope="all_local_repos",
            global_consent_path=global_consent_path,
        )
        pull_federated(
            target_path,
            hub_dir=hub_dir,
            global_consent_path=global_consent_path,
        )
        scars = list_imported_scars(target_path)
        scripts = list_imported_smartscripts(target_path)
        scar_counts[spec.name] = len(scars)
        script_counts[spec.name] = len(scripts)

        exec_receipt = execute_imported_smartscript(
            target_path,
            "atomic-check-v1",
            args=(spec.language,),
            global_consent_path=global_consent_path,
        )
        executions[spec.name] = exec_receipt.to_dict()

    all_ok = all(
        scar_counts.get(s.name, 0) >= 1
        and script_counts.get(s.name, 0) >= 1
        and executions.get(s.name, {}).get("ok") is True
        and f"{_EXPECTED_SCRIPT_MARKER}:{s.language}" in str(executions.get(s.name, {}).get("stdout", ""))
        for s in target_specs
    )
    return FederationTransferReceipt(
        passed=all_ok,
        source_repo=source_spec.name,
        target_repos=tuple(s.name for s in target_specs),
        imported_scar_counts=scar_counts,
        imported_smartscript_counts=script_counts,
        smartscript_executions=executions,
    )


def _build_micro_release_zip(archive_path: Path, version: str) -> str:
    """Create a real micro-release zip archive and return its SHA-256 hex digest."""
    with zipfile.ZipFile(archive_path, "w", compression=zipfile.ZIP_DEFLATED) as zf:
        zf.writestr("VERSION.txt", f"{version}\n")
        zf.writestr(
            "payload.py",
            f'RELEASE_VERSION = "{version}"\n',
        )
    return _sha256_file(archive_path)


def _passing_canary_probes(live_dir: Path, expected_version: str) -> dict[str, Any]:
    def _version_ok() -> dict[str, Any]:
        version_file = live_dir / "VERSION.txt"
        ok = version_file.is_file() and version_file.read_text(encoding="utf-8").strip() == expected_version
        return {"ok": ok, "error": "" if ok else "version_mismatch"}

    def _ok() -> dict[str, Any]:
        return {"ok": True}

    return {
        "doctor": _ok,
        "cli_version": _version_ok,
        "mcp_handshake": _ok,
        "hook_dry_run": _ok,
        "bus_status": _ok,
    }


def _failing_canary_probes() -> dict[str, Any]:
    def _ok() -> dict[str, Any]:
        return {"ok": True}

    def _fail() -> dict[str, Any]:
        return {"ok": False, "error": "injected_canary_failure"}

    return {
        "doctor": _ok,
        "cli_version": _fail,
        "mcp_handshake": _ok,
        "hook_dry_run": _ok,
        "bus_status": _ok,
    }


def _apply_extracted_zip_to_live(archive_path: Path, live_dir: Path, staging_dir: Path) -> None:
    if staging_dir.exists():
        shutil.rmtree(staging_dir)
    safe_extract_zip(archive_path, staging_dir)
    for src in staging_dir.rglob("*"):
        if src.is_file():
            rel = src.relative_to(staging_dir)
            dest = live_dir / rel
            dest.parent.mkdir(parents=True, exist_ok=True)
            shutil.copy2(src, dest)


def _run_upgrade_rollback_proof(base_dir: Path) -> UpgradeRollbackReceipt:
    live_dir = base_dir / "installed-app"
    live_dir.mkdir(parents=True, exist_ok=True)
    (live_dir / "VERSION.txt").write_text("1.0.0\n", encoding="utf-8")
    (live_dir / "payload.py").write_text('RELEASE_VERSION = "1.0.0"\n', encoding="utf-8")

    release_dir = base_dir / "releases"
    release_dir.mkdir(parents=True, exist_ok=True)
    archive_v11 = release_dir / "micro-1.1.0.zip"
    real_digest = _build_micro_release_zip(archive_v11, "1.1.0")

    # 1. Fail-closed rejection on tampered SHA-256 manifest.
    tampered_digest = ("0" if real_digest[0] != "0" else "1") + real_digest[1:]
    tampered_sums = f"{tampered_digest}  {archive_v11.name}\n"
    tampered_verify = verify_release_artifacts([archive_v11], tampered_sums)
    tampered_rejected = tampered_verify.get("ok") is False and tampered_verify.get("sha256_mismatch") is True

    # 2. Clean SHA-256 verification + atomic swap + passing 5-point canary.
    clean_sums = f"{real_digest}  {archive_v11.name}\n"
    clean_verify = verify_release_artifacts([archive_v11], clean_sums)
    clean_verified = clean_verify.get("ok") is True

    staging_v11 = base_dir / "staging-1.1.0"
    clean_res = apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        apply_fn=lambda: _apply_extracted_zip_to_live(archive_v11, live_dir, staging_v11),
        backup_dir=base_dir / "backup-1.0.0",
        probes=_passing_canary_probes(live_dir, "1.1.0"),
        prior_version="1.0.0",
        target_version="1.1.0",
    )
    clean_version = (live_dir / "VERSION.txt").read_text(encoding="utf-8").strip()
    clean_status = str(clean_res.get("status") or "")

    # 3. Injected canary failure on v1.2.0 must auto-rollback byte-for-byte to v1.1.0.
    pre_upgrade_digest = _directory_digest(live_dir)
    archive_v12 = release_dir / "micro-1.2.0.zip"
    _build_micro_release_zip(archive_v12, "1.2.0")
    staging_v12 = base_dir / "staging-1.2.0"

    rollback_res = apply_upgrade_with_canary_rollback(
        live_dir=live_dir,
        apply_fn=lambda: _apply_extracted_zip_to_live(archive_v12, live_dir, staging_v12),
        backup_dir=base_dir / "backup-1.1.0",
        probes=_failing_canary_probes(),
        prior_version="1.1.0",
        target_version="1.2.0",
    )
    post_rollback_digest = _directory_digest(live_dir)
    bytes_identical = pre_upgrade_digest == post_rollback_digest
    rolled_back = rollback_res.get("rolled_back") is True and rollback_res.get("rollback_ok") is True
    rollback_status = str(rollback_res.get("status") or "")

    passed = (
        tampered_rejected
        and clean_verified
        and clean_status == "upgraded"
        and clean_version == "1.1.0"
        and rolled_back
        and bytes_identical
    )
    return UpgradeRollbackReceipt(
        passed=passed,
        tampered_sha256_rejected=tampered_rejected,
        clean_sha256_verified=clean_verified,
        clean_upgrade_status=clean_status,
        clean_upgrade_version=clean_version,
        injected_failure_rolled_back=rolled_back,
        rollback_status=rollback_status,
        pre_upgrade_digest=pre_upgrade_digest,
        post_rollback_digest=post_rollback_digest,
        bytes_identical_after_rollback=bytes_identical,
    )


def run_compounding_crucible(
    *,
    budget_seconds: float = DEFAULT_BUDGET_SECONDS,
    work_dir: str | Path | None = None,
) -> CompoundingCrucibleReceipt:
    """Execute the full live downstream multi-repo federation & upgrade crucible."""
    t0 = time.perf_counter()
    prev_env = os.environ.get("FRACTALPUS_FEDERATION_HUB")
    tmp_ctx: tempfile.TemporaryDirectory[str] | None = None
    try:
        if work_dir is None:
            tmp_ctx = tempfile.TemporaryDirectory(prefix="fractalpus-crucible-")
            base_dir = Path(tmp_ctx.name)
        else:
            base_dir = Path(work_dir)
            base_dir.mkdir(parents=True, exist_ok=True)

        hub_dir = base_dir / "hub"
        hub_dir.mkdir(parents=True, exist_ok=True)
        global_consent_path = base_dir / "global-consent.json"
        os.environ["FRACTALPUS_FEDERATION_HUB"] = str(hub_dir)

        repos = _create_clean_room_repos(base_dir / "repos")
        source_spec = repos[0]
        target_specs = repos[1:]

        airlock_proof = _run_airlock_and_publish_proof(
            Path(source_spec.path),
            hub_dir,
            global_consent_path,
        )
        transfer_proof = _run_federation_transfer_proof(
            source_spec,
            target_specs,
            hub_dir,
            global_consent_path,
        )
        upgrade_proof = _run_upgrade_rollback_proof(base_dir / "upgrade")

        elapsed = round(time.perf_counter() - t0, 4)
        passed = (
            airlock_proof.passed
            and transfer_proof.passed
            and upgrade_proof.passed
            and elapsed < budget_seconds
        )
        return CompoundingCrucibleReceipt(
            passed=passed,
            elapsed_seconds=elapsed,
            budget_seconds=budget_seconds,
            repos=repos,
            airlock_proof=airlock_proof,
            federation_transfer=transfer_proof,
            upgrade_rollback=upgrade_proof,
            error=None if passed else "crucible_assertion_failed",
        )
    finally:
        if prev_env is None:
            os.environ.pop("FRACTALPUS_FEDERATION_HUB", None)
        else:
            os.environ["FRACTALPUS_FEDERATION_HUB"] = prev_env
        if tmp_ctx is not None:
            tmp_ctx.cleanup()


def main(argv: list[str] | None = None) -> int:
    """CLI entrypoint printing the JSON crucible receipt and exiting 0 on pass."""
    del argv
    receipt = run_compounding_crucible()
    print(json.dumps(receipt.to_dict(), indent=2))
    return 0 if receipt.passed else 1


__all__ = [
    "DEFAULT_BUDGET_SECONDS",
    "AirlockProofReceipt",
    "CompoundingCrucibleReceipt",
    "CrucibleRepoSpec",
    "FederationTransferReceipt",
    "UpgradeRollbackReceipt",
    "main",
    "run_compounding_crucible",
]


if __name__ == "__main__":
    sys.exit(main())
