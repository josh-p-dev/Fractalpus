"""Permanent CI & runtime S0 static/AST guard for SmartScript share consent.

Exits 0 on pass, 1 on any violation. Pure stdlib, zero subprocesses.
"""

from __future__ import annotations

import argparse
import ast
import sys
from pathlib import Path

REQUIRED_CANONICAL_EXPORTS: frozenset[str] = frozenset(
    {
        "SmartScriptShareConsentError",
        "build_required_consent_phrase",
        "detect_bucket_a_leaks",
        "verify_verbatim_smartscript_share_consent",
        "require_verbatim_smartscript_share_consent",
    }
)

WIRED_MODULES: tuple[str, ...] = (
    "fractalpus/federation_consent/federation_gate.py",
    "fractalpus/federation/consent.py",
)


def _check_canonical_module(repo_root: Path) -> list[str]:
    target = repo_root / "fractalpus/security/smartscript_share_consent.py"
    if not target.is_file():
        return [f"missing canonical gate module: {target}"]
    tree = ast.parse(target.read_text(encoding="utf-8"), filename=str(target))
    defined: set[str] = set()
    for node in tree.body:
        if isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            defined.add(node.name)
    missing = sorted(REQUIRED_CANONICAL_EXPORTS - defined)
    if missing:
        return [f"canonical gate missing exports: {', '.join(missing)}"]
    return []


def _check_wired_module(repo_root: Path, rel_path: str) -> list[str]:
    errors: list[str] = []
    target = repo_root / rel_path
    if not target.is_file():
        return [f"missing wired module: {target}"]
    source = target.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(target))

    imports_canonical = False
    calls_verify = False
    for node in ast.walk(tree):
        if (
            isinstance(node, ast.ImportFrom)
            and node.module == "fractalpus.security.smartscript_share_consent"
        ):
            imports_canonical = True
        if isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and (
            node.func.id
            in {
                "verify_verbatim_smartscript_share_consent",
                "require_verbatim_smartscript_share_consent",
            }
        ):
            calls_verify = True

    if not imports_canonical:
        errors.append(
            f"{rel_path}: must import from fractalpus.security.smartscript_share_consent"
        )
    if not calls_verify:
        errors.append(
            f"{rel_path}: must invoke verify_verbatim_smartscript_share_consent"
        )
    if 'return True, "opted_in_v2"' in source:
        errors.append(f"{rel_path}: boolean-only opted_in_v2 bypass is forbidden")
    return errors


def run_guard(repo_root: Path) -> list[str]:
    errors: list[str] = []
    errors.extend(_check_canonical_module(repo_root))
    for rel_path in WIRED_MODULES:
        errors.extend(_check_wired_module(repo_root, rel_path))
    return errors


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument(
        "--repo-root",
        type=Path,
        default=Path(__file__).resolve().parent.parent,
        help="Repository root to audit.",
    )
    args = parser.parse_args(argv)
    errors = run_guard(args.repo_root.resolve())
    if errors:
        for err in errors:
            print(f"FAIL: {err}", file=sys.stderr)
        return 1
    print("PASS: smartscript_share_consent_gate S0 checks satisfied.")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
