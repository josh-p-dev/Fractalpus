"""Release train status collector and CLI entrypoint cells."""

from __future__ import annotations

import json
import sys
from collections.abc import Callable
from pathlib import Path
from typing import Any


def collect_release_train_status_impl(
    repo_root: Path | str,
    *,
    base_ref: str = "HEAD",
    latest_tag: str | None = None,
    now_epoch: float | None = None,
    target_version: str | None = None,
    wheel_dir: Path | str | None = None,
    public_wheel_sha256: str | None = None,
    log_format: str,
    windows_bundle_asset: str,
    windows_standalone_assets: dict[str, str],
    expected_windows_binaries: tuple[str, ...],
    read_pyproject_version_fn: Callable[[Path], str | None],
    validate_semver_fn: Callable[[str], str],
    run_git_fn: Callable[..., Any],
    normalize_tag_version_fn: Callable[[str | None], str | None],
    parse_commits_fn: Callable[[str], list[dict[str, Any]]],
    compute_wheel_identity_fn: Callable[..., dict[str, Any]],
    verify_release_binary_manifest_fn: Any,
    compute_oldest_fix_fn: Callable[..., dict[str, Any] | None],
    compute_user_facing_age_fn: Callable[..., dict[str, Any]],
    compute_readiness_fn: Callable[..., dict[str, Any]],
    compute_artifact_identity_fn: Callable[..., dict[str, Any]],
) -> dict[str, Any]:
    """Collect a JSON-serializable release train status report for ``repo_root``."""
    root = Path(repo_root).resolve()
    extra_blockers: list[str] = []
    pyproject_version = read_pyproject_version_fn(root)
    version_error: str | None = None
    if pyproject_version is not None:
        try:
            validate_semver_fn(pyproject_version)
        except ValueError as exc:
            version_error = str(exc)

    head_proc = run_git_fn(root, ["rev-parse", f"{base_ref}^{{commit}}"])
    head_sha = head_proc.stdout.strip() if head_proc.returncode == 0 else None
    if not head_sha:
        err = head_proc.stderr.strip() or f"could not resolve {base_ref}^{{commit}}"
        extra_blockers.append(f"Failed to resolve base_ref '{base_ref}': {err}")

    branch_proc = run_git_fn(root, ["branch", "--show-current"])
    branch = branch_proc.stdout.strip() if branch_proc.returncode == 0 else None
    if branch == "":
        branch = None

    status_proc = run_git_fn(root, ["status", "--porcelain"])
    if status_proc.returncode != 0:
        is_dirty = False
        err = status_proc.stderr.strip() or "git status --porcelain failed"
        extra_blockers.append(f"Failed to check working tree status: {err}")
    else:
        is_dirty = bool(status_proc.stdout.strip())

    resolved_tag = latest_tag
    tag_error: str | None = None
    if resolved_tag is None:
        tag_proc = run_git_fn(
            root,
            [
                "describe",
                "--tags",
                "--match",
                "v[0-9]*.[0-9]*.[0-9]*",
                "--abbrev=0",
                base_ref,
            ],
        )
        if tag_proc.returncode == 0 and tag_proc.stdout.strip():
            resolved_tag = tag_proc.stdout.strip()
        else:
            tag_error = tag_proc.stderr.strip() or "no semver release tags reachable"

    tag_commit_sha: str | None = None
    ahead_by: int | None = None
    behind_by: int | None = None
    commits: list[dict[str, Any]] = []
    if resolved_tag:
        normalized_tag = normalize_tag_version_fn(resolved_tag)
        if normalized_tag:
            try:
                validate_semver_fn(normalized_tag)
            except ValueError as exc:
                tag_error = str(exc)

        tag_sha_proc = run_git_fn(root, ["rev-parse", f"{resolved_tag}^{{commit}}"])
        if tag_sha_proc.returncode == 0 and tag_sha_proc.stdout.strip():
            tag_commit_sha = tag_sha_proc.stdout.strip()
        elif tag_error is None:
            tag_error = tag_sha_proc.stderr.strip() or f"invalid tag {resolved_tag}"

        ahead_proc = run_git_fn(
            root, ["rev-list", "--count", f"{resolved_tag}..{base_ref}"]
        )
        if ahead_proc.returncode == 0 and ahead_proc.stdout.strip().isdigit():
            ahead_by = int(ahead_proc.stdout.strip())
        else:
            err = (
                ahead_proc.stderr.strip()
                or f"git rev-list failed for {resolved_tag}..{base_ref}"
            )
            extra_blockers.append(f"Failed to compute ahead_by count: {err}")

        behind_proc = run_git_fn(
            root, ["rev-list", "--count", f"{base_ref}..{resolved_tag}"]
        )
        if behind_proc.returncode == 0 and behind_proc.stdout.strip().isdigit():
            behind_by = int(behind_proc.stdout.strip())
        else:
            err = (
                behind_proc.stderr.strip()
                or f"git rev-list failed for {base_ref}..{resolved_tag}"
            )
            extra_blockers.append(f"Failed to compute behind_by count: {err}")

        log_proc = run_git_fn(
            root,
            ["log", f"--format={log_format}", f"{resolved_tag}..{base_ref}"],
        )
        if log_proc.returncode == 0:
            commits = parse_commits_fn(log_proc.stdout)
        else:
            err = (
                log_proc.stderr.strip()
                or f"git log failed for {resolved_tag}..{base_ref}"
            )
            extra_blockers.append(f"Failed to read commit log since tag: {err}")

    wheel_identity = compute_wheel_identity_fn(
        wheel_dir=wheel_dir,
        public_wheel_sha256=public_wheel_sha256,
    )
    if wheel_identity["matches_public"] is False:
        extra_blockers.append(
            f"Wheel artifact SHA-256 mismatch: expected {wheel_identity['public_wheel_sha256']}, "
            f"found {len(wheel_identity['internal_wheels'])} wheel(s)."
        )
    if wheel_dir is not None:
        binary_assets = verify_release_binary_manifest_fn(wheel_dir, required=False)
        if binary_assets["present"] and not binary_assets["ok"]:
            for err in binary_assets.get("errors") or [
                "Binary asset manifest verification failed."
            ]:
                extra_blockers.append(f"Binary asset verification failed: {err}")
    else:
        binary_assets = {
            "present": False,
            "expected_assets": [windows_bundle_asset, *windows_standalone_assets],
            "expected_binaries": list(expected_windows_binaries),
        }

    try:
        from fractalpus.rsi.immutable_rails import (
            IMMUTABLE_EXACT_FILES,
            build_sha256_manifest,
            verify_sha256_manifest,
        )
    except Exception as exc:  # noqa: BLE001 - fail-closed optional module import
        extra_blockers.append(
            f"Failed to import fractalpus.rsi.immutable_rails (fail-closed): {exc}"
        )
    else:
        manifest_path = root / ".ops" / "rsi" / "immutable_manifest.json"
        if manifest_path.exists():
            try:
                manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
            except (OSError, json.JSONDecodeError, ValueError) as exc:
                extra_blockers.append(
                    f"Corrupt or unreadable immutable rail manifest at {manifest_path}: {exc}"
                )
            else:
                if not isinstance(manifest, dict):
                    extra_blockers.append(
                        f"Invalid immutable rail manifest at {manifest_path}: expected JSON object."
                    )
                else:
                    try:
                        rails_ok, rails_reasons = verify_sha256_manifest(
                            root,
                            manifest,
                            ops_dir=root / ".ops",
                        )
                    except Exception as exc:  # noqa: BLE001 - fail-closed manifest verification
                        extra_blockers.append(
                            f"Immutable rail manifest verification failed: {exc}"
                        )
                    else:
                        if not rails_ok:
                            for reason in rails_reasons:
                                extra_blockers.append(
                                    f"Immutable rail violation: {reason}"
                                )
        elif (
            (root / "fractalpus" / "rsi" / "immutable_rails.py").exists()
            or (root / "hooks" / "guard_universal_safety.py").exists()
        ):
            missing_files: list[str] = []
            for rel_path in IMMUTABLE_EXACT_FILES:
                candidate = root / rel_path
                if not candidate.is_file():
                    missing_files.append(rel_path)
            if missing_files:
                extra_blockers.append(
                    "Missing core immutable rail file(s): "
                    + ", ".join(missing_files)
                )
            else:
                try:
                    build_sha256_manifest(root)
                except Exception as exc:  # noqa: BLE001 - fail-closed rail file read
                    extra_blockers.append(
                        f"Failed to read core immutable rail files: {exc}"
                    )

    oldest_fix_missing = compute_oldest_fix_fn(commits, now_epoch=now_epoch)
    user_facing_age = compute_user_facing_age_fn(commits, now_epoch=now_epoch)
    readiness = compute_readiness_fn(
        is_dirty=is_dirty,
        pyproject_version=pyproject_version,
        latest_tag=resolved_tag,
        ahead_by=ahead_by,
        oldest_fix_missing=oldest_fix_missing,
        tag_error=tag_error,
        behind_by=behind_by,
        version_error=version_error,
        extra_blockers=extra_blockers,
        target_version=target_version,
    )
    identity = compute_artifact_identity_fn(
        head_sha=head_sha,
        pyproject_version=pyproject_version,
        branch=branch,
        latest_tag=resolved_tag,
        tag_commit_sha=tag_commit_sha,
        ahead_by=ahead_by,
        behind_by=behind_by,
    )
    identity["wheel"] = wheel_identity

    report: dict[str, Any] = {
        "repo_root": str(root),
        "base_ref": base_ref,
        "latest_tag": resolved_tag,
        "oldest_verified_fix_missing": oldest_fix_missing,
        "unreleased_user_facing_age": user_facing_age,
        "readiness_and_blockers": readiness,
        "artifact_identity": identity,
        "binary_assets": binary_assets,
        "commits_since_tag_count": len(commits),
    }
    if target_version is not None:
        report["target_version"] = target_version
    return report


def run_status_main_impl(
    argv: list[str] | None,
    *,
    build_status_parser_fn: Callable[[], Any],
    collect_status_fn: Callable[..., dict[str, Any]],
    atomic_write_text_fn: Callable[[Path, str], None],
    format_summary_fn: Callable[[dict[str, Any]], str],
) -> int:
    """CLI entrypoint for release train status and readiness reporting."""
    args = build_status_parser_fn().parse_args(argv)
    report = collect_status_fn(
        args.repo_root,
        base_ref=args.base_ref,
        latest_tag=args.latest_tag,
        target_version=args.target_version,
        wheel_dir=args.wheel_dir,
        public_wheel_sha256=args.public_wheel_sha256,
    )
    rendered_json = json.dumps(report, indent=2) + "\n"
    if args.output:
        atomic_write_text_fn(Path(args.output), rendered_json)
    if args.json_output:
        print(rendered_json, end="")
    else:
        print(format_summary_fn(report))
    readiness = report.get("readiness_and_blockers") or report.get("readiness") or {}
    is_ready = bool(readiness.get("ready")) and readiness.get("verdict") == "ready"
    if is_ready or args.allow_not_ready or args.always_exit_zero:
        return 0
    return 1


def run_main_cli_impl(
    argv: list[str] | None,
    *,
    build_parser_fn: Callable[[], Any],
    verify_dist_cli_fn: Callable[[Any], int],
    config_cls: type[Any],
    build_dry_run_plan_fn: Callable[[Any], dict[str, Any]],
    validate_semver_fn: Callable[[str], str],
    controller_cls: type[Any],
) -> int:
    """CLI entrypoint emitting a dry-run plan, verifying a dist dir, or executing the release train."""
    args = build_parser_fn().parse_args(argv)
    if args.verify_dist is not None:
        return verify_dist_cli_fn(args)
    if not args.version:
        print(
            "error: --version is required unless --verify-dist is specified",
            file=sys.stderr,
        )
        return 2
    dry_run = not args.execute
    cfg = config_cls(
        version=args.version,
        base_ref=args.base_ref,
        repo_root=Path(args.repo_root),
        dist_dir=Path(args.dist_dir) if args.dist_dir else None,
        ops_dir=Path(args.ops_dir) if args.ops_dir else None,
        dry_run=dry_run,
        draft_notes=args.draft_notes,
        skip_canary=args.skip_canary,
        json_output=args.json,
        command_timeout=args.timeout,
    )
    if dry_run:
        try:
            plan = build_dry_run_plan_fn(cfg)
        except ValueError as exc:
            print(f"error: {exc}", file=sys.stderr)
            return 2
        if args.json:
            print(json.dumps(plan, separators=(",", ":"), sort_keys=True))
        else:
            print(f"Release plan for {plan['version']} ({plan['tag']})")
            print(f"Branch: {plan['release_branch']} from {plan['base_ref']}")
            print(f"Mutates state: {plan['mutates_state']}")
            print("Order: " + " -> ".join(plan["order"]))
        return 0

    try:
        validate_semver_fn(cfg.version)
    except ValueError as exc:
        print(f"error: {exc}", file=sys.stderr)
        return 2
    result = controller_cls(cfg).run()
    if args.json:
        print(json.dumps(result.to_dict(), separators=(",", ":"), sort_keys=True))
    else:
        print(f"Release {result.tag}: ok={result.ok} state={result.state}")
        if result.error:
            print(f"error: {result.error}", file=sys.stderr)
    return 0 if result.ok else (result.exit_code or 1)
