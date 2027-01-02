# cli-only-intentional: reason=operator_and_agent_preflight_cli_invoked_before_push expiry=2027-06-30
"""Data-driven pre-push CI bounce preflight guards (RSI-6A #9692).

Checks changed files against common CI bounce failure modes using pure
Python 3.10+ stdlib:
  1. ``missing_init_py``: subpackages under Python package roots missing ``__init__.py``.
  2. ``json_utf8_bom``: changed ``.json`` files starting with a UTF-8 BOM.
  3. ``pytest_collect_failed``: fast ``pytest --collect-only -q`` on changed test files.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import time
from collections.abc import Sequence
from dataclasses import asdict, dataclass
from pathlib import Path
from typing import Any

_IGNORED_DIR_PARTS = frozenset({"__pycache__", ".worktrees", "tests", "scripts"})
_UTF8_BOM = b"\xef\xbb\xbf"


@dataclass(frozen=True)
class BounceFinding:
    """Single pre-push CI bounce guard finding."""

    rule_id: str
    path: str
    message: str
    byte_offset: int | None = None

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class PreflightResult:
    """Structured result from :func:`run_ci_bounce_preflight`."""

    ok: bool
    findings: list[BounceFinding]
    checked_files: list[str]
    elapsed_ms: float

    def to_dict(self) -> dict[str, Any]:
        return {
            "ok": self.ok,
            "findings": [finding.to_dict() for finding in self.findings],
            "checked_files": list(self.checked_files),
            "elapsed_ms": round(self.elapsed_ms, 2),
        }


def _git_lines(repo_root: Path, args: Sequence[str]) -> list[str] | None:
    try:
        proc = subprocess.run(
            ["git", *args],
            cwd=repo_root,
            capture_output=True,
            text=True,
            encoding="utf-8",
            errors="replace",
            check=False,
        )
    except OSError:
        return None
    if proc.returncode != 0:
        return None
    return [line.strip() for line in proc.stdout.splitlines() if line.strip()]


def _normalize_rel_paths(repo_root: Path, raw_paths: Sequence[Path | str]) -> list[str]:
    root = repo_root.resolve()
    seen: set[str] = set()
    normalized: list[str] = []
    for raw in raw_paths:
        p = Path(raw)
        if p.is_absolute():
            try:
                rel = p.resolve().relative_to(root).as_posix()
            except ValueError:
                rel = p.as_posix()
        else:
            rel = p.as_posix().lstrip("./")
        if rel and rel not in seen:
            seen.add(rel)
            normalized.append(rel)
    return normalized


def discover_changed_files(
    repo_root: Path,
    *,
    base_ref: str | None = None,
    paths: Sequence[Path | str] | None = None,
) -> list[str]:
    """Return deduplicated POSIX relative paths to inspect."""
    if paths is not None:
        return _normalize_rel_paths(repo_root, paths)

    candidates: list[str] = []
    target_base = base_ref or "origin/main"

    diff_base = _git_lines(repo_root, ["diff", "--name-only", f"{target_base}...HEAD"])
    if diff_base is not None:
        candidates.extend(diff_base)
    else:
        diff_head = _git_lines(repo_root, ["diff", "--name-only", "HEAD"])
        if diff_head is not None:
            candidates.extend(diff_head)

    for extra_args in (
        ["diff", "--name-only"],
        ["diff", "--name-only", "--cached"],
        ["ls-files", "--others", "--exclude-standard"],
    ):
        extra = _git_lines(repo_root, extra_args)
        if extra:
            candidates.extend(extra)

    return _normalize_rel_paths(repo_root, candidates)


def _check_missing_init_py(repo_root: Path, rel_paths: Sequence[str]) -> list[BounceFinding]:
    findings: list[BounceFinding] = []
    reported_missing: set[str] = set()

    for rel in rel_paths:
        rel_path = Path(rel)
        if rel_path.suffix != ".py":
            continue
        parts = rel_path.parts
        if len(parts) < 2:
            continue
        if any(part in _IGNORED_DIR_PARTS for part in parts[:-1]):
            continue

        top_dir = repo_root / parts[0]
        if not (top_dir / "__init__.py").is_file():
            continue

        # Walk from immediate parent up to top_dir (exclusive of repo_root).
        current = repo_root / rel_path.parent
        while current != repo_root and current != current.parent:
            if current == top_dir:
                break
            init_file = current / "__init__.py"
            if not init_file.is_file():
                missing_rel = init_file.relative_to(repo_root).as_posix()
                if missing_rel not in reported_missing:
                    reported_missing.add(missing_rel)
                    findings.append(
                        BounceFinding(
                            rule_id="missing_init_py",
                            path=missing_rel,
                            message=(
                                f"Missing {missing_rel} required by Python subpackage "
                                f"file {rel}"
                            ),
                        )
                    )
            current = current.parent

    return findings


def _check_json_utf8_bom(repo_root: Path, rel_paths: Sequence[str]) -> list[BounceFinding]:
    findings: list[BounceFinding] = []

    for rel in rel_paths:
        rel_path = Path(rel)
        if rel_path.suffix.lower() != ".json":
            continue
        full_path = repo_root / rel_path
        if not full_path.is_file():
            continue
        try:
            with full_path.open("rb") as fh:
                head = fh.read(3)
        except OSError as exc:
            findings.append(
                BounceFinding(
                    rule_id="json_utf8_bom",
                    path=rel,
                    message=f"Unable to read JSON file: {exc}",
                )
            )
            continue

        if head == _UTF8_BOM:
            findings.append(
                BounceFinding(
                    rule_id="json_utf8_bom",
                    path=rel,
                    message="JSON file starts with UTF-8 BOM (0xEF 0xBB 0xBF).",
                    byte_offset=0,
                )
            )

    return findings


def _is_test_file(rel: str) -> bool:
    p = Path(rel)
    if p.suffix != ".py":
        return False
    parts = p.parts
    if not parts or parts[0] != "tests":
        return False
    name = p.name
    return name.startswith("test_") or name.endswith("_test.py")


def _check_pytest_collect_only(repo_root: Path, rel_paths: Sequence[str]) -> list[BounceFinding]:
    test_files = [
        rel
        for rel in rel_paths
        if _is_test_file(rel) and (repo_root / rel).is_file()
    ]
    if not test_files:
        return []

    proc = subprocess.run(
        [sys.executable, "-m", "pytest", "--collect-only", "-q", *test_files],
        cwd=repo_root,
        capture_output=True,
        text=True,
        encoding="utf-8",
        errors="replace",
        check=False,
    )
    if proc.returncode == 0:
        return []

    output_lines = [
        line.strip()
        for line in (proc.stderr + "\n" + proc.stdout).splitlines()
        if line.strip()
    ]
    snippet = " | ".join(output_lines[-6:]) if output_lines else f"exit={proc.returncode}"
    joined_paths = ", ".join(test_files)
    return [
        BounceFinding(
            rule_id="pytest_collect_failed",
            path=joined_paths,
            message=f"pytest --collect-only failed (exit={proc.returncode}): {snippet}",
        )
    ]


def run_ci_bounce_preflight(
    repo_root: Path,
    *,
    base_ref: str | None = None,
    paths: Sequence[Path | str] | None = None,
) -> PreflightResult:
    """Run data-driven pre-push CI bounce guards on changed files."""
    t0 = time.perf_counter()
    root = Path(repo_root).resolve()
    checked = discover_changed_files(root, base_ref=base_ref, paths=paths)

    findings: list[BounceFinding] = []
    findings.extend(_check_missing_init_py(root, checked))
    findings.extend(_check_json_utf8_bom(root, checked))
    findings.extend(_check_pytest_collect_only(root, checked))

    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    return PreflightResult(
        ok=len(findings) == 0,
        findings=findings,
        checked_files=checked,
        elapsed_ms=elapsed_ms,
    )


def _build_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(
        prog="ci_bounce_preflight",
        description="Run fast data-driven pre-push CI bounce guards.",
    )
    parser.add_argument(
        "--repo-root",
        default=".",
        help="Repository root directory.",
    )
    parser.add_argument(
        "--base",
        default=None,
        help="Git base ref for changed-file discovery (default: origin/main).",
    )
    parser.add_argument(
        "--paths",
        nargs="+",
        default=None,
        help="Explicit file paths to check instead of git diff discovery.",
    )
    parser.add_argument(
        "--json",
        action="store_true",
        help="Emit deterministic JSON output.",
    )
    return parser


def main(argv: Sequence[str] | None = None) -> int:
    parser = _build_parser()
    args = parser.parse_args(list(argv) if argv is not None else None)
    result = run_ci_bounce_preflight(
        Path(args.repo_root),
        base_ref=args.base,
        paths=args.paths,
    )
    payload = result.to_dict()
    if args.json:
        print(json.dumps(payload, indent=2, sort_keys=True))
    else:
        status = "PASS" if result.ok else "FAIL"
        print(
            f"ci-bounce-preflight: {status} "
            f"({len(result.findings)} finding(s), "
            f"{len(result.checked_files)} file(s), "
            f"{result.elapsed_ms:.1f}ms)"
        )
        for finding in result.findings:
            offset_note = (
                f" [byte_offset={finding.byte_offset}]"
                if finding.byte_offset is not None
                else ""
            )
            print(f"  - [{finding.rule_id}] {finding.path}{offset_note}: {finding.message}")
    return 0 if result.ok else 1


if __name__ == "__main__":
    raise SystemExit(main())
