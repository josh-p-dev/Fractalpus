# cli-only-intentional: reason=pre-tag-parity-hook-invoked-by-release-train-cli expiry=2027-06-30
"""Pre-tag release train parity hook combining version parity and parity mirror."""

from __future__ import annotations

import math
from pathlib import Path
from typing import Any

from fractalpus.release_parity_mirror import run_pre_release_parity_mirror

from .parity import ParityResult, run_parity_check


def _is_strict_int(value: Any) -> bool:
    return isinstance(value, int) and not isinstance(value, bool)


def _safe_nonzero_exit_code(value: Any) -> int:
    if _is_strict_int(value) and value != 0:
        return value
    return 0


def _is_finite_number(value: Any) -> bool:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return False
    return math.isfinite(float(value))


def _is_full_fractalpus_repo(repo_root: Path) -> bool:
    """Return True when *repo_root* represents a full Fractalpus checkout."""
    return (repo_root / "fractalpus").is_dir() or (
        repo_root / ".github" / "workflows" / "release.yml"
    ).is_file()


def _fail_closed_result(
    *,
    expected_version: str | None,
    label: str,
    found: str,
    expected: str,
    source: str = "parity_hook",
    raw: dict[str, Any] | None = None,
) -> ParityResult:
    return ParityResult(
        ok=False,
        exit_code=1,
        status="failed",
        expected_version=expected_version if isinstance(expected_version, str) else None,
        mismatches=[
            {
                "file": source,
                "label": label,
                "line": 1,
                "found": found,
                "expected": expected,
                "source": source,
            }
        ],
        advisories=[],
        missing_files=[],
        raw=raw if raw is not None else {},
    )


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
    if not isinstance(strict_mirror, bool):
        return _fail_closed_result(
            expected_version=expected_version,
            label="parity_hook.invalid_strict_mirror",
            found=f"strict_mirror={strict_mirror!r}",
            expected="bool",
        )
    if expected_version is not None and (
        not isinstance(expected_version, str) or not expected_version.strip()
    ):
        return _fail_closed_result(
            expected_version=None,
            label="parity_hook.invalid_expected_version",
            found=f"expected_version={expected_version!r}",
            expected="non-empty version string or None",
        )

    root = Path(repo_root).resolve()
    try:
        base_res = run_parity_check(
            root,
            expected_version=expected_version,
            script_path=script_path,
        )
    except Exception as exc:  # noqa: BLE001 — fail-closed structured capture
        return _fail_closed_result(
            expected_version=expected_version,
            label="parity_hook.parity_check_exception",
            found=f"{type(exc).__name__}: {exc}",
            expected="successful run_parity_check execution",
        )

    base_ok = (
        base_res.ok is True
        and _is_strict_int(base_res.exit_code)
        and base_res.exit_code == 0
    )

    full_repo = _is_full_fractalpus_repo(root)
    if not (strict_mirror or full_repo):
        raw = dict(base_res.raw) if isinstance(base_res.raw, dict) else {}
        raw.setdefault("full_repo_mirror", False)
        mismatches = list(base_res.mismatches)
        if base_res.ok is True and not base_ok:
            mismatches.append(
                {
                    "file": "parity_hook",
                    "label": "parity_hook.invalid_base_exit_code",
                    "line": 1,
                    "found": f"ok={base_res.ok!r} exit_code={base_res.exit_code!r}",
                    "expected": "ok=True and exit_code=0",
                    "source": "parity_hook",
                }
            )
        exit_code = 0 if base_ok else (_safe_nonzero_exit_code(base_res.exit_code) or 1)
        return ParityResult(
            ok=base_ok,
            exit_code=exit_code,
            status="ok" if base_ok else (base_res.status or "failed"),
            expected_version=base_res.expected_version,
            mismatches=mismatches,
            advisories=list(base_res.advisories),
            missing_files=list(base_res.missing_files),
            raw=raw,
        )

    try:
        mirror_report = run_pre_release_parity_mirror(
            root,
            expected_version=expected_version,
            strict=strict_mirror,
        )
        mirror_dict = mirror_report.to_dict()
    except Exception as exc:  # noqa: BLE001 — fail-closed structured capture
        return _fail_closed_result(
            expected_version=base_res.expected_version or expected_version,
            label="parity_mirror.exception",
            found=f"{type(exc).__name__}: {exc}",
            expected="successful run_pre_release_parity_mirror execution",
            source="release_parity_mirror",
            raw={"full_repo_mirror": True, "parity_check": base_res.raw},
        )

    merged_mismatches: list[dict[str, Any]] = list(base_res.mismatches)
    if base_res.ok is True and not base_ok:
        merged_mismatches.append(
            {
                "file": "parity_hook",
                "label": "parity_hook.invalid_base_exit_code",
                "line": 1,
                "found": f"ok={base_res.ok!r} exit_code={base_res.exit_code!r}",
                "expected": "ok=True and exit_code=0",
                "source": "parity_hook",
            }
        )

    raw_failures = mirror_report.failures if isinstance(mirror_report.failures, list) else []
    for failure in raw_failures:
        if isinstance(failure, dict):
            check_name = failure.get("check", "release_parity_mirror")
            msg = failure.get("message", "")
        else:
            check_name = "release_parity_mirror"
            msg = str(failure)
        merged_mismatches.append(
            {
                "file": check_name,
                "label": f"parity_mirror.{check_name}",
                "line": 1,
                "found": msg,
                "expected": "passing pre-release parity mirror invariant",
                "source": "release_parity_mirror",
            }
        )

    merged_advisories: list[dict[str, Any]] = list(base_res.advisories)
    raw_warnings = mirror_report.warnings if isinstance(mirror_report.warnings, list) else []
    for warning in raw_warnings:
        if isinstance(warning, dict):
            check_name = warning.get("check", "release_parity_mirror")
            msg = warning.get("message", "")
        else:
            check_name = "release_parity_mirror"
            msg = str(warning)
        merged_advisories.append(
            {
                "file": check_name,
                "label": f"parity_mirror.{check_name}",
                "line": 1,
                "found": msg,
                "source": "release_parity_mirror",
            }
        )

    elapsed_ms = getattr(mirror_report, "elapsed_ms", 0)
    elapsed_ok = _is_finite_number(elapsed_ms) and float(elapsed_ms) >= 0.0
    if not elapsed_ok:
        merged_mismatches.append(
            {
                "file": "release_parity_mirror",
                "label": "parity_mirror.invalid_elapsed_ms",
                "line": 1,
                "found": f"elapsed_ms={elapsed_ms!r}",
                "expected": "finite non-negative number",
                "source": "release_parity_mirror",
            }
        )

    incomplete_strict_checks = bool(strict_mirror and not mirror_report.checks)
    mirror_ok = (
        mirror_report.ok is True
        and _is_strict_int(mirror_report.exit_code)
        and mirror_report.exit_code == 0
    )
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
    elif not mirror_ok and not raw_failures:
        merged_mismatches.append(
            {
                "file": "release_parity_mirror",
                "label": "parity_mirror.failure",
                "line": 1,
                "found": (
                    f"parity mirror reported ok={mirror_report.ok!r} "
                    f"exit_code={mirror_report.exit_code!r} "
                    f"status={mirror_report.status!r}"
                ),
                "expected": "passing pre-release parity mirror invariant",
                "source": "release_parity_mirror",
            }
        )

    ok = bool(base_ok and mirror_ok and not incomplete_strict_checks and elapsed_ok)
    exit_code = (
        0
        if ok
        else (
            _safe_nonzero_exit_code(mirror_report.exit_code)
            or _safe_nonzero_exit_code(base_res.exit_code)
            or 1
        )
    )
    if ok:
        status = "ok"
    elif incomplete_strict_checks or not elapsed_ok:
        status = "failed"
    elif not mirror_ok:
        status = mirror_report.status or "failed"
    else:
        status = base_res.status or "failed"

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
            "elapsed_ms": elapsed_ms if elapsed_ok else None,
        },
    )
