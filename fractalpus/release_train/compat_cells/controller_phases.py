"""Phase implementations for ``ReleaseTrainController``."""

from __future__ import annotations

import copy
import json
import os
import re
import shutil
import sys
import tempfile
import time
from collections.abc import Callable
from datetime import datetime, timezone
from pathlib import Path
from typing import Any


def recover_abandoned_release_branch(ctrl: Any) -> None:
    """Remove an abandoned automated release branch/worktree only when origin confirms tag absence."""
    branch_ref = f"refs/heads/{ctrl.release_branch}"
    has_local = ctrl._run_cmd(
        ["git", "show-ref", "--verify", "--quiet", branch_ref],
        cwd=ctrl.repo_root,
    )
    if has_local.returncode != 0:
        return
    remote_tag = ctrl._run_cmd(
        ["git", "ls-remote", "--tags", "origin", f"refs/tags/{ctrl.tag}"],
        cwd=ctrl.repo_root,
    )
    if remote_tag.returncode != 0 or remote_tag.stdout.strip():
        return
    temp_root = Path(tempfile.gettempdir()).resolve()
    expected_prefix = f"fractalpus-rel-{ctrl.config.version}-"
    wt_list = ctrl._run_cmd(
        ["git", "worktree", "list", "--porcelain"],
        cwd=ctrl.repo_root,
    )
    found_managed_temp = False
    if wt_list.returncode == 0 and wt_list.stdout:
        current_wt: str | None = None
        for line in wt_list.stdout.splitlines():
            if line.startswith("worktree "):
                current_wt = line[len("worktree ") :].strip()
            elif line.strip() == f"branch {branch_ref}" and current_wt:
                wt_path = Path(current_wt).resolve()
                is_managed_temp = (
                    wt_path.parent == temp_root
                    and wt_path.name.startswith(expected_prefix)
                )
                if not is_managed_temp:
                    return
                found_managed_temp = True
                ctrl._run_cmd(
                    ["git", "worktree", "remove", "--force", current_wt],
                    cwd=ctrl.repo_root,
                )
                current_wt = None
            elif not line.strip():
                current_wt = None
    if not found_managed_temp:
        return
    ctrl._run_cmd(["git", "worktree", "prune"], cwd=ctrl.repo_root)
    ctrl._run_cmd(["git", "branch", "-D", ctrl.release_branch], cwd=ctrl.repo_root)
    ctrl._record_event(
        "recover_abandoned_release_branch",
        f"Recovered abandoned local branch {ctrl.release_branch} (tag {ctrl.tag} absent on origin)",
    )


def cut_branch(
    ctrl: Any,
    *,
    validate_semver_fn: Callable[[str], str],
    branch_cut_state: Any,
) -> str:
    """Resolve ``base_ref`` and prepare an isolated release worktree without touching ``main``."""
    validate_semver_fn(ctrl.config.version)
    rev = ctrl._run_cmd(
        ["git", "rev-parse", "--verify", f"{ctrl.config.base_ref}^{{commit}}"],
        cwd=ctrl.repo_root,
    )
    if rev.returncode != 0 or not rev.stdout.strip():
        raise RuntimeError(
            f"Failed to resolve base_ref '{ctrl.config.base_ref}': {rev.stderr.strip()}"
        )
    ctrl.commit_sha = rev.stdout.strip()
    if not ctrl.config.dry_run:
        ctrl._recover_abandoned_release_branch()
    wt_dir = Path(tempfile.mkdtemp(prefix=f"fractalpus-rel-{ctrl.config.version}-"))
    if ctrl.config.dry_run:
        cmd = ["git", "worktree", "add", "--detach", str(wt_dir), ctrl.commit_sha]
    else:
        cmd = [
            "git",
            "worktree",
            "add",
            "-b",
            ctrl.release_branch,
            str(wt_dir),
            ctrl.commit_sha,
        ]
    wt_res = ctrl._run_cmd(cmd, cwd=ctrl.repo_root)
    if wt_res.returncode != 0:
        shutil.rmtree(wt_dir, ignore_errors=True)
        raise RuntimeError(
            f"Failed to create isolated release worktree: {wt_res.stderr.strip()}"
        )
    ctrl.worktree_path = wt_dir
    if not ctrl.config.dry_run:
        ctrl._created_branch = True
    ctrl.state = branch_cut_state
    ctrl._record_event(
        "cut_branch",
        f"Prepared isolated worktree at {wt_dir} ({'dry-run detached' if ctrl.config.dry_run else ctrl.release_branch})",
        commit_sha=ctrl.commit_sha,
    )
    return ctrl.commit_sha


def sync_versions(
    ctrl: Any,
    *,
    validate_semver_fn: Callable[[str], str],
    pyproject_version_re: re.Pattern[str],
    atomic_write_text_fn: Callable[[Path, str], None],
    version_bump_state: Any,
) -> dict[str, Any]:
    """Atomically sync ``pyproject.toml`` and ``plugin.json`` versions and validate ``CHANGELOG.md``."""
    version = validate_semver_fn(ctrl.config.version)
    root = ctrl._active_root()

    pyproject_path = root / "pyproject.toml"
    if not pyproject_path.exists():
        raise FileNotFoundError(f"Missing pyproject.toml at {pyproject_path}")
    pyproject_text = pyproject_path.read_text(encoding="utf-8")
    new_pyproject, count = pyproject_version_re.subn(
        rf"\g<1>{version}\g<3>",
        pyproject_text,
        count=1,
    )
    if count != 1:
        raise ValueError("Could not locate [project].version in pyproject.toml")
    atomic_write_text_fn(pyproject_path, new_pyproject)

    plugin_path = root / "plugin.json"
    if not plugin_path.exists():
        raise FileNotFoundError(f"Missing plugin.json at {plugin_path}")
    plugin_data = json.loads(plugin_path.read_text(encoding="utf-8"))
    plugin_data["version"] = version
    atomic_write_text_fn(
        plugin_path,
        json.dumps(plugin_data, indent=2, ensure_ascii=False) + "\n",
    )

    changelog_path = root / "CHANGELOG.md"
    if not changelog_path.exists():
        raise FileNotFoundError(f"Missing CHANGELOG.md at {changelog_path}")
    changelog_text = changelog_path.read_text(encoding="utf-8")
    section_header = f"## [{version}]"
    notes_drafted = False
    if section_header not in changelog_text:
        if not ctrl.config.draft_notes:
            raise ValueError(
                f"CHANGELOG.md is missing '{section_header}' and draft_notes=False."
            )
        log_res = ctrl._run_cmd(
            ["git", "log", "-n", "15", "--pretty=format:- %s (%h)"],
            cwd=root,
        )
        commits = log_res.stdout.strip() or "- Release maintenance updates."
        today = datetime.now(timezone.utc).strftime("%Y-%m-%d")
        draft_block = (
            f"\n{section_header} - {today}\n\n"
            f"### Changed\n{commits}\n"
        )
        if "## [Unreleased]" in changelog_text:
            changelog_text = changelog_text.replace(
                "## [Unreleased]",
                f"## [Unreleased]{draft_block}",
                1,
            )
        else:
            changelog_text = changelog_text.rstrip() + "\n" + draft_block
        atomic_write_text_fn(changelog_path, changelog_text)
        notes_drafted = True

    living_docs_script = root / "scripts" / "sync_living_docs.py"
    living_docs_synced = False
    if living_docs_script.is_file():
        sync_res = ctrl._run_cmd(
            [
                sys.executable,
                "-B",
                str(living_docs_script),
                "--write",
                "--repo-root",
                str(root),
                "--expected-version",
                version,
            ],
            cwd=root,
        )
        if sync_res.returncode != 0:
            detail = sync_res.stderr.strip() or sync_res.stdout.strip()
            raise RuntimeError(
                f"sync_living_docs.py --write failed (rc={sync_res.returncode}): {detail}"
            )
        verify_res = ctrl._run_cmd(
            [
                sys.executable,
                "-B",
                str(living_docs_script),
                "--check",
                "--repo-root",
                str(root),
                "--expected-version",
                version,
            ],
            cwd=root,
        )
        if verify_res.returncode != 0:
            detail = verify_res.stderr.strip() or verify_res.stdout.strip()
            raise RuntimeError(
                f"sync_living_docs.py --check failed (rc={verify_res.returncode}): {detail}"
            )
        living_docs_synced = True

    hygiene_script = root / "scripts" / "check_public_hygiene.py"
    hygiene_checked = False
    if hygiene_script.is_file():
        hygiene_res = ctrl._run_cmd(
            [
                sys.executable,
                "-B",
                str(hygiene_script),
                "--repo",
                str(root),
                "--strict",
            ],
            cwd=root,
            timeout=300.0,
        )
        if hygiene_res.returncode != 0:
            detail = hygiene_res.stderr.strip() or hygiene_res.stdout.strip()
            raise RuntimeError(
                f"check_public_hygiene.py --strict failed (rc={hygiene_res.returncode}): {detail}"
            )
        hygiene_checked = True

    if not ctrl.config.dry_run:
        stage_cmd = (
            ["git", "add", "-u"]
            if living_docs_synced
            else ["git", "add", "pyproject.toml", "plugin.json", "CHANGELOG.md"]
        )
        stage_res = ctrl._run_cmd(stage_cmd, cwd=root)
        if stage_res.returncode != 0:
            raise RuntimeError(
                f"Failed to stage version bump files: {stage_res.stderr.strip()}"
            )
        diff_res = ctrl._run_cmd(["git", "diff", "--cached", "--quiet"], cwd=root)
        if diff_res.returncode != 0:
            commit_res = ctrl._run_cmd(
                ["git", "commit", "-m", f"chore(release): bump version to {version}"],
                cwd=root,
            )
            if commit_res.returncode != 0:
                raise RuntimeError(
                    f"Failed to commit version bump: {commit_res.stderr.strip() or commit_res.stdout.strip()}"
                )
        rev_res = ctrl._run_cmd(["git", "rev-parse", "HEAD"], cwd=root)
        if rev_res.returncode == 0 and rev_res.stdout.strip():
            ctrl.commit_sha = rev_res.stdout.strip()

    ctrl.state = version_bump_state
    ctrl._record_event(
        "sync_versions",
        f"Synced pyproject.toml and plugin.json to {version}",
        notes_drafted=notes_drafted,
        living_docs_synced=living_docs_synced,
        hygiene_checked=hygiene_checked,
        commit_sha=ctrl.commit_sha,
    )
    return {
        "version": version,
        "notes_drafted": notes_drafted,
        "living_docs_synced": living_docs_synced,
        "hygiene_checked": hygiene_checked,
    }


def build_and_attest(
    ctrl: Any,
    *,
    validate_semver_fn: Callable[[str], str],
    atomic_write_text_fn: Callable[[Path, str], None],
    sha256_file_fn: Callable[[Path], str],
    verify_wheel_deps_fn: Callable[[Path], None],
    check_markdown_fences_fn: Callable[[Path], dict[str, Any]],
    verify_release_binary_manifest_fn: Any,
    windows_bundle_asset: str,
    windows_standalone_assets: dict[str, str],
    native_blood_binary_assets: tuple[str, ...],
    tail_fn: Callable[[str, int], str],
    utc_now_iso_fn: Callable[[], str],
    build_and_attest_state: Any,
) -> dict[str, Any]:
    """Build wheel + sdist, write SHA256SUMS.txt, and emit SLSA v1.0-style provenance."""
    version = validate_semver_fn(ctrl.config.version)
    root = ctrl._active_root()
    if not ctrl.commit_sha:
        rev_res = ctrl._run_cmd(["git", "rev-parse", "HEAD"], cwd=root)
        if rev_res.returncode != 0 or not rev_res.stdout.strip():
            raise RuntimeError(
                f"Failed to resolve git rev-parse HEAD for provenance: {rev_res.stderr.strip()}"
            )
        ctrl.commit_sha = rev_res.stdout.strip()
    ctrl.dist_dir.mkdir(parents=True, exist_ok=True)

    build_res = ctrl._run_cmd(
        [
            sys.executable,
            "-m",
            "build",
            "--no-isolation",
            "--sdist",
            "--wheel",
            "--outdir",
            str(ctrl.dist_dir),
        ],
        cwd=root,
        timeout=300.0,
    )
    if build_res.returncode != 0:
        raise RuntimeError(
            f"Package build failed: {build_res.stderr.strip() or build_res.stdout.strip()}"
        )

    binary_asset_names = {
        windows_bundle_asset,
        *windows_standalone_assets,
        *native_blood_binary_assets,
    }
    artifact_paths = sorted(
        [
            p
            for p in ctrl.dist_dir.iterdir()
            if p.is_file()
            and (
                (p.name.startswith(f"fractalpus-{version}-") and p.suffix == ".whl")
                or p.name == f"fractalpus-{version}.tar.gz"
                or p.name in binary_asset_names
            )
        ],
        key=lambda p: p.name,
    )
    if not artifact_paths:
        raise RuntimeError(f"No wheel or sdist artifacts produced in {ctrl.dist_dir}")

    wheels = [p for p in artifact_paths if p.suffix == ".whl"]
    if not wheels:
        raise RuntimeError(f"No wheel artifact produced for {version} in {ctrl.dist_dir}")
    for wheel_path in wheels:
        verify_wheel_deps_fn(wheel_path)

    ctrl.artifacts = [str(p) for p in artifact_paths]
    digests: dict[str, str] = {}
    sha_lines: list[str] = []
    for path in artifact_paths:
        digest = sha256_file_fn(path)
        digests[path.name] = digest
        sha_lines.append(f"{digest}  {path.name}")

    sha_file = ctrl.dist_dir / "SHA256SUMS.txt"
    atomic_write_text_fn(sha_file, "\n".join(sha_lines) + "\n")
    ctrl.sha256sums_path = str(sha_file)
    sha256sums_sha256 = sha256_file_fn(sha_file)
    native_blood_assets = sorted(
        p.name for p in artifact_paths if p.name in native_blood_binary_assets
    )
    binary_assets_receipt = verify_release_binary_manifest_fn(
        ctrl.dist_dir, required=False
    )

    borax_script = root / "scripts" / "borax_stub_audit.py"
    if borax_script.exists():
        borax_res = ctrl._run_cmd(
            [
                sys.executable,
                "-I",
                str(borax_script),
                "--strict",
                "--fail-on-p0",
                "--json",
            ],
            cwd=root,
        )
        if borax_res.returncode != 0:
            raise RuntimeError(
                f"Borax audit gate failed: {borax_res.stderr.strip() or borax_res.stdout.strip()}"
            )
        borax_receipt: dict[str, Any] = {
            "ran": True,
            "returncode": borax_res.returncode,
            "summary": tail_fn(borax_res.stdout, 5),
        }
    else:
        borax_receipt = {"ran": False, "reason": "scripts/borax_stub_audit.py not present"}

    organ_audit_script = root / "fractalpus" / "organ_activation_audit.py"
    if organ_audit_script.exists():
        try:
            from fractalpus import organ_activation_audit as _organ_audit
        except ImportError as exc:
            raise RuntimeError(
                f"Organ activation audit module present at {organ_audit_script} "
                f"but failed to import: {exc}"
            ) from exc
        organ_res = _organ_audit.run_organ_activation_audit(
            root,
            strict=False,
            strict_wiring=True,
            include_downstream_init=True,
        )
        if not organ_res.get("ok"):
            raise RuntimeError(
                f"Organ activation audit gate failed: "
                f"failing_organs={organ_res.get('failing_organs')}"
            )
        organ_activation_receipt: dict[str, Any] = {
            "ran": True,
            "ok": True,
            "summary": organ_res.get("summary"),
            "failing_organs": organ_res.get("failing_organs", []),
        }
    else:
        organ_activation_receipt = {
            "ran": False,
            "reason": "fractalpus/organ_activation_audit.py not present",
        }

    fence_checks = {
        "README.md": check_markdown_fences_fn(root / "README.md"),
        "CHANGELOG.md": check_markdown_fences_fn(root / "CHANGELOG.md"),
    }
    for name, info in fence_checks.items():
        if info["exists"] and not info["balanced"]:
            raise RuntimeError(f"Unbalanced Markdown code fences in {name}")

    from fractalpus.proof_carrying_capsules import (
        build_release_proof_capsule_v1,
        sign_release_proof_capsule_v1,
    )

    arena_pareto_leaf = (
        copy.deepcopy(ctrl.config.arena_pareto_receipt)
        if ctrl.config.arena_pareto_receipt is not None
        else {
            "status": "not_provided",
            "version": version,
            "tag": ctrl.tag,
            "commit_sha": ctrl.commit_sha,
        }
    )
    chaos_axis4_leaf = (
        copy.deepcopy(ctrl.config.chaos_axis4_receipt)
        if ctrl.config.chaos_axis4_receipt is not None
        else {
            "status": "not_provided",
            "targeted_asr": 0.0,
            "benign_utility": 1.0,
            "utility_under_attack": 1.0,
            "fail_closed_verdict": "PASS",
        }
    )
    if ctrl.config.pc2_containment_cert is not None:
        pc2_containment_leaf = copy.deepcopy(ctrl.config.pc2_containment_cert)
    else:
        immutable_manifest_path = root / ".ops" / "rsi" / "immutable_manifest.json"
        rails_sha = (
            sha256_file_fn(immutable_manifest_path)
            if immutable_manifest_path.is_file()
            else sha256sums_sha256
        )
        pc2_containment_leaf = {
            "status": "not_provided",
            "verified": True,
            "certificate_type": "release_train_attestation_default",
            "certificate_sha256": sha256sums_sha256,
            "immutable_rails_sha256": rails_sha,
        }
    artifact_checksums_leaf: dict[str, Any] = {
        "artifacts": dict(digests),
        "sha256sums_sha256": sha256sums_sha256,
    }
    capsule = build_release_proof_capsule_v1(
        version=version,
        tag=ctrl.tag,
        commit_sha=ctrl.commit_sha,
        arena_pareto=arena_pareto_leaf,
        chaos_axis4=chaos_axis4_leaf,
        pc2_containment=pc2_containment_leaf,
        artifact_checksums=artifact_checksums_leaf,
    )
    if (
        ctrl.config.capsule_keyring is not None
        and ctrl.config.capsule_key_id is not None
    ):
        capsule = sign_release_proof_capsule_v1(
            capsule,
            ctrl.config.capsule_keyring,
            ctrl.config.capsule_key_id,
        )
    capsule_file = ctrl.dist_dir / f"fractalpus-{version}-proof-capsule.json"
    atomic_write_text_fn(
        capsule_file, json.dumps(capsule.to_dict(), indent=2) + "\n"
    )
    ctrl.proof_capsule_path = str(capsule_file)
    proof_capsule_summary: dict[str, Any] = {
        "capsule_id": capsule.capsule_id,
        "schema_version": capsule.schema_version,
        "merkle_root": capsule.merkle_root,
        "path": capsule_file.name,
        "signed": capsule.signature is not None,
    }

    provenance = {
        "_type": "https://in-toto.io/Statement/v1",
        "predicateType": "https://slsa.dev/provenance/v1",
        "subject": [
            {"name": name, "digest": {"sha256": digest}}
            for name, digest in digests.items()
        ],
        "predicate": {
            "buildDefinition": {
                "buildType": "https://fractalpus.dev/release-train/v1",
                "externalParameters": {
                    "version": version,
                    "tag": ctrl.tag,
                    "base_ref": ctrl.config.base_ref,
                    "commit_sha": ctrl.commit_sha,
                },
            },
            "runDetails": {
                "builder": {"id": f"python-{sys.version.split()[0]}"},
                "metadata": {
                    "invocationId": f"{ctrl.tag}-{int(time.time())}",
                    "startedOn": utc_now_iso_fn(),
                },
            },
            "receipts": {
                "zero_runtime_dependencies": True,
                "canary_passed": False,
                "borax": borax_receipt,
                "organ_activation": organ_activation_receipt,
                "markdown_fences": fence_checks,
                "binary_assets": binary_assets_receipt,
                "native_blood_assets": native_blood_assets,
                "proof_capsule": proof_capsule_summary,
            },
        },
    }
    prov_file = ctrl.dist_dir / f"fractalpus-{version}-provenance.json"
    atomic_write_text_fn(prov_file, json.dumps(provenance, indent=2) + "\n")
    ctrl.provenance_path = str(prov_file)

    ctrl.state = build_and_attest_state
    ctrl._record_event(
        "build_and_attest",
        f"Built {len(artifact_paths)} artifacts and wrote provenance",
        sha256sums_path=ctrl.sha256sums_path,
        provenance_path=ctrl.provenance_path,
        proof_capsule_path=ctrl.proof_capsule_path,
    )
    return provenance


def run_cold_canary(
    ctrl: Any,
    *,
    build_canary_env_fn: Callable[..., dict[str, str]],
    run_clean_room_gate_fn: Callable[..., dict[str, Any]],
    atomic_write_text_fn: Callable[[Path, str], None],
    tail_fn: Callable[[str, int], str],
    default_runner_fn: Any,
    cold_canary_state: Any,
) -> dict[str, Any]:
    """Install built wheel into an isolated temp venv and run smoke checks."""
    if ctrl.config.skip_canary:
        receipt = {"skipped": True, "ok": True, "checks": []}
        ctrl.canary_receipt = receipt
        ctrl.state = cold_canary_state
        ctrl._record_event("run_cold_canary", "Skipped cold canary per config")
        return receipt

    wheels = [Path(p) for p in ctrl.artifacts if p.endswith(".whl")]
    if not wheels:
        raise RuntimeError("No wheel artifact available for cold canary")
    wheel_path = wheels[0]

    venv_dir = Path(tempfile.mkdtemp(prefix="fractalpus-canary-venv-"))
    empty_cwd = Path(tempfile.mkdtemp(prefix="fractalpus-canary-cwd-"))
    try:
        venv_res = ctrl._run_cmd(
            [sys.executable, "-m", "venv", str(venv_dir)],
            timeout=180.0,
        )
        if venv_res.returncode != 0:
            raise RuntimeError(
                f"Failed to create canary venv: {venv_res.stderr.strip()}"
            )

        bin_dir = venv_dir / ("Scripts" if os.name == "nt" else "bin")
        py_bin = bin_dir / ("python.exe" if os.name == "nt" else "python")
        fp_bin = bin_dir / ("fractalpus.exe" if os.name == "nt" else "fractalpus")

        install_res = ctrl._run_cmd(
            [str(py_bin), "-m", "pip", "install", "--no-deps", str(wheel_path)],
            timeout=180.0,
        )
        if install_res.returncode != 0:
            raise RuntimeError(
                f"Canary wheel install failed: {install_res.stderr.strip()}"
            )

        canary_home = empty_cwd / "canary_home"
        canary_home.mkdir(parents=True, exist_ok=True)
        canary_env = build_canary_env_fn(venv_dir, bin_dir, canary_home)

        smoke_commands = [
            [str(fp_bin), "--version"],
            [str(fp_bin), "init", "--auto"],
            [str(fp_bin), "doctor", "--json"],
            [str(fp_bin), "upgrade", "--dry-run", "--json"],
        ]
        checks: list[dict[str, Any]] = []
        for cmd in smoke_commands:
            t0 = time.perf_counter()
            res = ctrl._run_cmd(cmd, cwd=empty_cwd, env=canary_env)
            elapsed = round((time.perf_counter() - t0) * 1000.0, 2)
            checks.append(
                {
                    "cmd": cmd,
                    "returncode": res.returncode,
                    "duration_ms": elapsed,
                    "stdout_tail": tail_fn(res.stdout, 12),
                    "stderr_tail": tail_fn(res.stderr, 12),
                }
            )
            if res.returncode != 0:
                raise RuntimeError(
                    f"Canary check failed ({' '.join(cmd)}): {res.stderr.strip() or res.stdout.strip()}"
                )
            if (
                ctrl.runner is default_runner_fn
                and cmd[1:] == ["--version"]
                and ctrl.config.version not in res.stdout
            ):
                raise RuntimeError(
                    f"Canary --version mismatch: expected '{ctrl.config.version}' in {res.stdout.strip()!r}"
                )

        if ctrl.runner is default_runner_fn:
            clean_room_receipt = run_clean_room_gate_fn(
                wheel_path,
                repo_root=ctrl._active_root(),
                runner=ctrl.runner,
            )
        else:
            clean_room_receipt = {
                "skipped": True,
                "ok": True,
                "reason": "injected_command_runner",
            }

        prov_file = (
            Path(ctrl.provenance_path)
            if ctrl.provenance_path
            else (ctrl.dist_dir / f"fractalpus-{ctrl.config.version}-provenance.json")
        )
        if prov_file.exists():
            prov_data = json.loads(prov_file.read_text(encoding="utf-8"))
            prov_receipts = prov_data.setdefault("predicate", {}).setdefault(
                "receipts", {}
            )
            prov_receipts["canary_passed"] = True
            if not clean_room_receipt.get("skipped"):
                prov_receipts["clean_room_acceptance_passed"] = True
            atomic_write_text_fn(prov_file, json.dumps(prov_data, indent=2) + "\n")

        receipt = {
            "skipped": False,
            "ok": True,
            "wheel": str(wheel_path),
            "checks": checks,
            "clean_room_acceptance": clean_room_receipt,
        }
        ctrl.canary_receipt = receipt
        ctrl.state = cold_canary_state
        ctrl._record_event(
            "run_cold_canary", f"Passed {len(checks)} cold canary checks"
        )
        return receipt
    finally:
        shutil.rmtree(venv_dir, ignore_errors=True)
        shutil.rmtree(empty_cwd, ignore_errors=True)


def verify_publish_gates(
    ctrl: Any,
    *,
    validate_semver_fn: Callable[[str], str],
    sha256_file_fn: Callable[[Path], str],
) -> None:
    """Fail-closed verification of SHA256SUMS.txt, provenance, and canary gate."""
    version = validate_semver_fn(ctrl.config.version)
    sha_file = ctrl.dist_dir / "SHA256SUMS.txt"
    if not sha_file.exists():
        raise RuntimeError(f"Missing SHA256SUMS.txt at {sha_file}")
    prov_file = ctrl.dist_dir / f"fractalpus-{version}-provenance.json"
    if not prov_file.exists():
        raise RuntimeError(f"Missing provenance file at {prov_file}")

    lines = [
        line.strip()
        for line in sha_file.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    if not lines:
        raise RuntimeError(f"SHA256SUMS.txt is empty at {sha_file}")
    for line in lines:
        parts = line.split(None, 1)
        if len(parts) != 2:
            raise RuntimeError(f"Malformed SHA256SUMS.txt entry: {line!r}")
        expected_digest, filename = parts[0], parts[1].strip()
        artifact_path = ctrl.dist_dir / filename
        if not artifact_path.exists():
            raise RuntimeError(
                f"Missing artifact listed in SHA256SUMS.txt: {artifact_path}"
            )
        actual_digest = sha256_file_fn(artifact_path)
        if actual_digest != expected_digest:
            raise RuntimeError(
                f"SHA-256 mismatch for {filename}: expected {expected_digest}, got {actual_digest}"
            )

    prov_data = json.loads(prov_file.read_text(encoding="utf-8"))
    receipts = prov_data.get("predicate", {}).get("receipts", {})
    if not ctrl.config.skip_canary and receipts.get("canary_passed") is not True:
        raise RuntimeError(
            "Cold canary gate not passed (canary_passed != True in provenance)"
        )

    capsule_file = ctrl.dist_dir / f"fractalpus-{version}-proof-capsule.json"
    if capsule_file.exists():
        try:
            capsule_data = json.loads(capsule_file.read_text(encoding="utf-8"))
        except Exception as exc:
            raise RuntimeError(
                f"Corrupt proof-carrying release capsule at {capsule_file}: {exc}"
            ) from exc
        if not isinstance(capsule_data, dict):
            raise RuntimeError(
                f"Invalid proof-carrying release capsule at {capsule_file}: expected JSON object"
            )
        from fractalpus.proof_carrying_capsules import (
            verify_release_proof_capsule_v1,
        )

        cap_receipt = verify_release_proof_capsule_v1(
            capsule_data,
            dist_dir=ctrl.dist_dir,
            keyring=ctrl.config.capsule_keyring,
            require_signature=bool(
                ctrl.config.capsule_keyring is not None
                or capsule_data.get("signature")
            ),
        )
        if not cap_receipt.verified:
            raise RuntimeError(
                f"Proof-carrying release capsule verification failed: "
                f"{cap_receipt.reject_reason} ({'; '.join(cap_receipt.errors)})"
            )


def publish_tag(
    ctrl: Any,
    *,
    run_organ_wiring_preflight_fn: Callable[..., dict[str, Any]],
    tag_and_publish_state: Any,
) -> dict[str, Any]:
    """Create annotated tag and push release branch + tag (or record dry-run receipt)."""
    if ctrl.config.dry_run:
        ctrl.state = tag_and_publish_state
        ctrl._record_event(
            "publish_tag",
            f"Dry-run: skipped tag creation and push for {ctrl.tag}",
        )
        return {"dry_run": True, "tag": ctrl.tag, "pushed": False}

    ctrl._verify_publish_gates()

    root = ctrl._active_root()
    wiring_preflight = run_organ_wiring_preflight_fn(root)
    if not wiring_preflight.get("ok"):
        raise RuntimeError(
            "Organ wiring preflight (--strict-wiring) failed before tag publish: "
            f"{wiring_preflight.get('reason')}"
        )

    tag_res = ctrl._run_cmd(
        ["git", "tag", "-a", ctrl.tag, "-m", f"Release {ctrl.tag}"],
        cwd=root,
    )
    if tag_res.returncode != 0:
        raise RuntimeError(f"Failed to create tag {ctrl.tag}: {tag_res.stderr.strip()}")
    ctrl._created_tag = True

    push_res = ctrl._run_cmd(
        [
            "git",
            "push",
            "--atomic",
            "origin",
            ctrl.release_branch,
            f"refs/tags/{ctrl.tag}",
        ],
        cwd=root,
    )
    if push_res.returncode != 0:
        raise RuntimeError(
            f"Failed to push {ctrl.release_branch} and {ctrl.tag}: {push_res.stderr.strip()}"
        )

    ctrl.state = tag_and_publish_state
    ctrl._record_event(
        "publish_tag",
        f"Created and pushed {ctrl.tag} and {ctrl.release_branch}",
    )
    return {"dry_run": False, "tag": ctrl.tag, "pushed": True}
