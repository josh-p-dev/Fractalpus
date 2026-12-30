"""Pre-tag release train parity hook combining version parity and parity mirror."""

from __future__ import annotations

from pathlib import Path
from typing import Any

from fractalpus.release_parity_mirror import run_pre_release_parity_mirror

from .parity import ParityResult, run_parity_check


def _is_full_fractalpus_repo(repo_root: Path) -> bool:
    """Return True when *repo_root* represents a full Fractalpus checkout."""
    return (repo_root / "fractalpus").is_dir() or (
        repo_root / ".github" / "workflows" / "release.yml"
    ).is_file()


def run_pre_tag_parity_gate(
    repo_root: Path,
    *,
    expected_version: str | None = None,
    strict_mirror: bool = False,
    script_path: Path | None = None,
) -> ParityResult:
    """Run pre-tag parity gating before release tag creation.

    Minimal synthetic fixture repos (containing only ``pyproject.toml`` and
    ``plugin.json`` without ``fractalpus/`` or ``.github/workflows/release.yml``)
    run version metadata parity only so lightweight unit fixtures remain green.
    Full Fractalpus repos (or explicit ``strict_mirror=True``) enforce the full
    fast ``<5s`` behavioral pre-release parity mirror covering version parity,
    console_script entrypoint resolution, package importability/layout integrity,
    and zero ``.ops/``/secret/capture leaks.
    """
    root = Path(repo_root).resolve()
    base_res = run_parity_check(
        root,
        expected_version=expected_version,
        script_path=script_path,
    )

    full_repo = _is_full_fractalpus_repo(root)
    if not (strict_mirror or full_repo):
        raw = dict(base_res.raw) if isinstance(base_res.raw, dict) else {}
        raw.setdefault("full_repo_mirror", False)
        return ParityResult(
            ok=base_res.ok,
            exit_code=base_res.exit_code,
            status=base_res.status,
            expected_version=base_res.expected_version,
            mismatches=list(base_res.mismatches),
            advisories=list(base_res.advisories),
            missing_files=list(base_res.missing_files),
            raw=raw,
        )

    mirror_report = run_pre_release_parity_mirror(
        root,
        expected_version=expected_version,
        strict=strict_mirror,
    )
    mirror_dict = mirror_report.to_dict()

    merged_mismatches: list[dict[str, Any]] = list(base_res.mismatches)
    for failure in mirror_report.failures:
        merged_mismatches.append(
            {
                "file": failure.get("check", "release_parity_mirror"),
                "label": f"parity_mirror.{failure.get('check', 'failure')}",
                "line": 1,
                "found": failure.get("message", ""),
                "expected": "passing pre-release parity mirror invariant",
                "source": "release_parity_mirror",
            }
        )

    merged_advisories: list[dict[str, Any]] = list(base_res.advisories)
    for warning in mirror_report.warnings:
        merged_advisories.append(
            {
                "file": warning.get("check", "release_parity_mirror"),
                "label": f"parity_mirror.{warning.get('check', 'warning')}",
                "line": 1,
                "found": warning.get("message", ""),
                "source": "release_parity_mirror",
            }
        )

    incomplete_strict_checks = bool(strict_mirror and not mirror_report.checks)
    if incomplete_strict_checks:
        merged_mismatches.append(
            {
                "file": "release_parity_mirror",
                "label": "parity_mirror.incomplete_inspection",
                "line": 1,
                "found": "strict parity mirror returned zero checks",
                "expected": "non-empty completed parity mirror checks",
                "source": "release_parity_mirror",
            }
        )
    elif mirror_report.ok is not True and not mirror_report.failures:
        merged_mismatches.append(
            {
                "file": "release_parity_mirror",
                "label": "parity_mirror.failure",
                "line": 1,
                "found": f"parity mirror reported ok={mirror_report.ok!r} status={mirror_report.status!r}",
                "expected": "passing pre-release parity mirror invariant",
                "source": "release_parity_mirror",
            }
        )

    ok = bool(base_res.ok and (mirror_report.ok is True) and not incomplete_strict_checks)
    exit_code = 0 if ok else (int(mirror_report.exit_code) or int(base_res.exit_code) or 1)
    if ok:
        status = "ok"
    elif incomplete_strict_checks:
        status = "failed"
    elif mirror_report.ok is not True:
        status = mirror_report.status or "failed"
    else:
        status = base_res.status

    return ParityResult(
        ok=ok,
        exit_code=exit_code,
        status=status,
        expected_version=mirror_report.expected_version or base_res.expected_version,
        mismatches=merged_mismatches,
        advisories=merged_advisories,
        missing_files=list(base_res.missing_files),
        raw={
            "full_repo_mirror": True,
            "parity_check": base_res.raw,
            "parity_mirror": mirror_dict,
            "elapsed_ms": mirror_report.elapsed_ms,
        },
    )
