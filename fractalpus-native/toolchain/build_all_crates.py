"""Repeatable workspace builder for Pure-Blood (.blood) crates.

Discovers crates under ``fractalpus-native/`` and ``native/``, resolves the
``blood`` compiler via ``blood_locator.py``, and builds every compilable crate
(crates declaring an ``entry:`` and not under ``neg_compile_test`` /
``negative_compile``) into its expected ``target/release/<crate_name>.exe``
path matching ``_find_crate_binary`` in
``fractalpus/telemetry/blood_conversion_audit.py``.
"""

from __future__ import annotations

import argparse
import json
import re
import subprocess
import sys
import tempfile
from pathlib import Path

_ENTRY_RE = re.compile(r'\bentry\s*:\s*"([^"]+)"')
_NEG_DIR_PARTS = frozenset({"neg_compile_test", "negative_compile"})


def _repo_root() -> Path:
    return Path(__file__).resolve().parents[2]


def _locate_blood(repo_root: Path) -> str:
    locator = repo_root / "fractalpus-native" / "toolchain" / "blood_locator.py"
    proc = subprocess.run(
        [sys.executable, "-B", str(locator), "--tool", "blood"],
        capture_output=True,
        text=True,
        check=True,
    )
    blood_exe = proc.stdout.strip()
    if not blood_exe:
        raise RuntimeError("blood_locator.py returned an empty path")
    return blood_exe


def _is_negative_fixture(rel_path: str) -> bool:
    parts = set(Path(rel_path).parts)
    return bool(parts & _NEG_DIR_PARTS)


def _has_entry(crate_dir: Path) -> str | None:
    pkg = crate_dir / "package.blood"
    if not pkg.is_file():
        return None
    text = pkg.read_text(encoding="utf-8", errors="replace")
    match = _ENTRY_RE.search(text)
    return match.group(1).strip() if match else None


def _is_workspace_crate(repo_root: Path, crate_dir: Path) -> bool:
    ws_root = repo_root / "fractalpus-native"
    try:
        crate_dir.resolve().relative_to(ws_root.resolve())
        return True
    except ValueError:
        return False


def _output_path(repo_root: Path, crate_dir: Path, crate_name: str) -> Path:
    ws_root = repo_root / "fractalpus-native"
    exe_name = f"{crate_name}.exe" if sys.platform == "win32" else crate_name
    if _is_workspace_crate(repo_root, crate_dir):
        return ws_root / "target" / "release" / exe_name
    return crate_dir / "target" / "release" / exe_name


def build_all(
    repo_root: Path,
    db_path: Path | None = None,
    *,
    dry_run: bool = False,
    skip_existing: bool = False,
    only: set[str] | None = None,
) -> dict[str, object]:
    sys.path.insert(0, str(repo_root))
    from fractalpus.telemetry.blood_conversion_audit import discover_blood_crates

    blood_exe = _locate_blood(repo_root)
    crates = discover_blood_crates(repo_root)

    built: list[dict[str, str]] = []
    skipped_existing: list[str] = []
    skipped_lib: list[str] = []
    skipped_neg: list[str] = []
    failed: list[dict[str, str]] = []

    with tempfile.TemporaryDirectory(prefix="blood-build-") as tmp_dir:
        tmp_root = Path(tmp_dir)
        ws_db = db_path.resolve() if db_path is not None else (tmp_root / "workspace")

        for crate in crates:
            name = str(crate["name"])
            rel_path = str(crate["relative_path"])
            if only and name not in only and rel_path not in only:
                continue
            crate_dir = repo_root / rel_path
            if _is_negative_fixture(rel_path):
                skipped_neg.append(rel_path)
                continue
            entry = _has_entry(crate_dir)
            if not entry:
                skipped_lib.append(rel_path)
                continue

            out_path = _output_path(repo_root, crate_dir, name)
            if skip_existing and out_path.is_file():
                skipped_existing.append(rel_path)
                continue

            if dry_run:
                built.append(
                    {"name": name, "path": rel_path, "out": str(out_path), "entry": entry}
                )
                continue

            out_path.parent.mkdir(parents=True, exist_ok=True)
            crate_db = (
                ws_db
                if _is_workspace_crate(repo_root, crate_dir)
                else (tmp_root / f"standalone-{name}")
            )
            cmd = [
                blood_exe,
                "--db",
                str(crate_db),
                "build",
                "--release",
                "-o",
                str(out_path),
                entry,
            ]
            proc = subprocess.run(
                cmd,
                cwd=str(crate_dir),
                capture_output=True,
                text=True,
                check=False,
            )
            if proc.returncode == 0 and out_path.is_file():
                print(f"[ok]   {name:32s} -> {out_path}", flush=True)
                built.append(
                    {"name": name, "path": rel_path, "out": str(out_path), "entry": entry}
                )
            else:
                err = (proc.stderr or proc.stdout).strip().splitlines()
                short_err = " | ".join(err[-3:]) if err else f"exit {proc.returncode}"
                print(f"[fail] {name:32s} ({rel_path}): {short_err}", flush=True)
                failed.append(
                    {
                        "name": name,
                        "path": rel_path,
                        "returncode": str(proc.returncode),
                        "error": short_err,
                    }
                )

    return {
        "blood_exe": blood_exe,
        "db_path": str(db_path.resolve()) if db_path is not None else "temp",
        "built_count": len(built),
        "skipped_existing_count": len(skipped_existing),
        "skipped_lib_count": len(skipped_lib),
        "skipped_neg_count": len(skipped_neg),
        "failed_count": len(failed),
        "built": built,
        "skipped_existing": skipped_existing,
        "skipped_lib": skipped_lib,
        "skipped_neg": skipped_neg,
        "failed": failed,
    }


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Build all compilable Pure-Blood crates.")
    parser.add_argument("--repo-root", type=Path, default=_repo_root())
    parser.add_argument("--db", type=Path, default=None)
    parser.add_argument("--dry-run", action="store_true")
    parser.add_argument("--skip-existing", action="store_true")
    parser.add_argument("--only", nargs="*", default=None)
    parser.add_argument("--json", action="store_true")
    args = parser.parse_args(argv)

    repo_root = args.repo_root.resolve()
    db_path = args.db.resolve() if args.db else None
    only = set(args.only) if args.only else None

    result = build_all(
        repo_root,
        db_path,
        dry_run=args.dry_run,
        skip_existing=args.skip_existing,
        only=only,
    )
    if args.json:
        print(json.dumps(result, indent=2))
    else:
        print(
            f"\nSummary: built={result['built_count']} "
            f"skipped_existing={result['skipped_existing_count']} "
            f"skipped_lib={result['skipped_lib_count']} "
            f"skipped_neg={result['skipped_neg_count']} "
            f"failed={result['failed_count']}"
        )
    return 1 if result["failed_count"] else 0


if __name__ == "__main__":
    raise SystemExit(main())
