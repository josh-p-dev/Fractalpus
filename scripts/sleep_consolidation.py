#!/usr/bin/env python3
"""Standalone CLI wrapper for fractalpus.consolidation.sleep_engine + autophagy."""

from __future__ import annotations

import argparse
from collections.abc import Sequence
import contextlib
import hashlib
import importlib.util
import io
import json
import os
from pathlib import Path
import sys
import tempfile
from typing import Any


def _is_module_under(mod: Any, base_dir: Path) -> bool:
    """Return True when *mod* resolves inside *base_dir*."""
    base_resolved = base_dir.resolve()
    mod_file = getattr(mod, "__file__", None)
    if mod_file:
        try:
            Path(mod_file).resolve().relative_to(base_resolved)
            return True
        except (OSError, ValueError):
            return False
    mod_paths = getattr(mod, "__path__", None)
    if mod_paths:
        for entry in mod_paths:
            try:
                Path(entry).resolve().relative_to(base_resolved)
                return True
            except (OSError, ValueError):
                continue
    return False


def _load_checkout_module(
    module_name: str,
    file_path: Path,
    *,
    search_locations: list[str] | None = None,
) -> Any:
    """Load a checkout module or package via spec_from_file_location."""
    existing = sys.modules.get(module_name)
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file and Path(existing_file).resolve() == file_path.resolve():
            return existing
    spec = importlib.util.spec_from_file_location(
        module_name,
        str(file_path),
        submodule_search_locations=search_locations,
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Cannot load {module_name} from {file_path}")
    module = importlib.util.module_from_spec(spec)
    sys.modules[module_name] = module
    spec.loader.exec_module(module)
    return module


def _load_checkout_modules() -> tuple[Any, Any, Any]:
    """Prefer sibling checkout sleep_engine + autophagy without mutating sys.path."""
    repo_root = Path(__file__).resolve().parent.parent
    pkg_dir = repo_root / "fractalpus"
    consol_dir = pkg_dir / "consolidation"
    pkg_init = pkg_dir / "__init__.py"
    consol_init = consol_dir / "__init__.py"
    engine_name = "fractalpus.consolidation.sleep_engine"
    engine_path = consol_dir / "sleep_engine.py"
    autophagy_name = "fractalpus.consolidation.autophagy"
    autophagy_path = consol_dir / "autophagy.py"

    if not (engine_path.is_file() and pkg_init.is_file() and consol_init.is_file()):
        from fractalpus.consolidation import sleep_engine as installed_engine
        from fractalpus.consolidation.autophagy import (
            run_autophagy_sweep as installed_sweep,
        )

        return installed_engine, installed_engine.main, installed_sweep

    pkg_dir_resolved = pkg_dir.resolve()
    consol_dir_resolved = consol_dir.resolve()
    engine_path_resolved = engine_path.resolve()
    autophagy_path_resolved = autophagy_path.resolve()

    existing_pkg = sys.modules.get("fractalpus")
    existing_engine = sys.modules.get(engine_name)
    existing_autophagy = sys.modules.get(autophagy_name)
    if (
        existing_pkg is not None
        and _is_module_under(existing_pkg, pkg_dir_resolved)
        and existing_engine is not None
        and _is_module_under(existing_engine, consol_dir_resolved)
        and (
            not autophagy_path.is_file()
            or (
                existing_autophagy is not None
                and _is_module_under(existing_autophagy, consol_dir_resolved)
            )
        )
    ):
        engine_file = getattr(existing_engine, "__file__", None)
        autophagy_file = getattr(existing_autophagy, "__file__", None) if existing_autophagy else None
        if (
            engine_file
            and Path(engine_file).resolve() == engine_path_resolved
            and (
                not autophagy_path.is_file()
                or (autophagy_file and Path(autophagy_file).resolve() == autophagy_path_resolved)
            )
        ):
            sweep_fn = (
                existing_autophagy.run_autophagy_sweep
                if existing_autophagy is not None
                else None
            )
            return existing_engine, existing_engine.main, sweep_fn

    saved_modules: dict[str, Any] = {
        name: mod
        for name, mod in list(sys.modules.items())
        if name == "fractalpus" or name.startswith("fractalpus.")
    }
    try:
        if existing_pkg is None or not _is_module_under(existing_pkg, pkg_dir_resolved):
            for name in list(saved_modules.keys()):
                sys.modules.pop(name, None)

        if "fractalpus" not in sys.modules:
            _load_checkout_module(
                "fractalpus",
                pkg_init,
                search_locations=[str(pkg_dir)],
            )

        existing_consol = sys.modules.get("fractalpus.consolidation")
        if existing_consol is None or not _is_module_under(existing_consol, consol_dir_resolved):
            for name in list(sys.modules.keys()):
                if name == "fractalpus.consolidation" or name.startswith(
                    "fractalpus.consolidation."
                ):
                    sys.modules.pop(name, None)
            _load_checkout_module(
                "fractalpus.consolidation",
                consol_init,
                search_locations=[str(consol_dir)],
            )

        engine_mod = sys.modules.get(engine_name)
        engine_file = getattr(engine_mod, "__file__", None) if engine_mod is not None else None
        if not engine_file or Path(engine_file).resolve() != engine_path_resolved:
            engine_mod = _load_checkout_module(engine_name, engine_path)

        sweep_fn: Any = None
        if autophagy_path.is_file():
            autophagy_mod = sys.modules.get(autophagy_name)
            autophagy_file = (
                getattr(autophagy_mod, "__file__", None) if autophagy_mod is not None else None
            )
            if not autophagy_file or Path(autophagy_file).resolve() != autophagy_path_resolved:
                autophagy_mod = _load_checkout_module(autophagy_name, autophagy_path)
            sweep_fn = autophagy_mod.run_autophagy_sweep
        else:
            try:
                from fractalpus.consolidation.autophagy import (
                    run_autophagy_sweep as installed_sweep,
                )

                sweep_fn = installed_sweep
            except ImportError:
                sweep_fn = None

        return engine_mod, engine_mod.main, sweep_fn
    except Exception:
        for name in list(sys.modules.keys()):
            if name == "fractalpus" or name.startswith("fractalpus."):
                sys.modules.pop(name, None)
        sys.modules.update(saved_modules)
        raise


sleep_engine, sleep_engine_main, run_autophagy_sweep = _load_checkout_modules()


def _atomic_write_json(path: Path, data: Any) -> None:
    """Atomically write *data* as JSON using a sibling temp file + os.replace."""
    path.parent.mkdir(parents=True, exist_ok=True)
    payload = json.dumps(data, indent=2, sort_keys=False, default=str) + "\n"
    fd, tmp_name = tempfile.mkstemp(
        prefix=f".{path.name}.",
        suffix=".tmp",
        dir=str(path.parent),
    )
    try:
        with os.fdopen(fd, "w", encoding="utf-8", newline="\n") as handle:
            handle.write(payload)
            handle.flush()
            os.fsync(handle.fileno())
        os.replace(tmp_name, path)
    except Exception:
        try:
            os.unlink(tmp_name)
        except OSError:
            pass
        raise


def _add_autophagy_flags(parser: argparse.ArgumentParser) -> None:
    group = parser.add_argument_group("autophagy options")
    group.add_argument(
        "--skip-autophagy",
        action="store_true",
        default=False,
        help="Skip the autophagy consolidation sweep phase.",
    )
    group.add_argument(
        "--autophagy-max-commits",
        type=int,
        default=120,
        help="Maximum recent git commits scanned by autophagy (default: 120).",
    )
    group.add_argument(
        "--autophagy-churn-threshold",
        type=float,
        default=0.5,
        help="Churn ratio threshold for flagging unstable code (default: 0.5).",
    )
    group.add_argument(
        "--autophagy-min-commits",
        type=int,
        default=3,
        help="Minimum commits touching a file to evaluate churn (default: 3).",
    )
    group.add_argument(
        "--autophagy-min-literal-files",
        type=int,
        default=2,
        help="Minimum distinct files sharing a literal to flag drift (default: 2).",
    )
    group.add_argument(
        "--autophagy-entropy-threshold",
        type=float,
        default=1.0,
        help="Entropy score threshold for autophagy sweep alerts (default: 1.0).",
    )
    group.add_argument(
        "--autophagy-out",
        default=None,
        help="Optional output path to write autophagy_report.json atomically.",
    )
    group.add_argument(
        "--propose-pr",
        action="store_true",
        default=False,
        help="Allow autophagy to propose a safe consolidation PR.",
    )
    group.add_argument(
        "--auto-merge-safe",
        action="store_true",
        default=False,
        help="Allow autophagy to auto-merge verified safe PRs.",
    )


def _build_autophagy_parser() -> argparse.ArgumentParser:
    parser = argparse.ArgumentParser(add_help=False)
    _add_autophagy_flags(parser)
    return parser


def _build_unified_help_parser() -> argparse.ArgumentParser:
    engine_builder = getattr(sleep_engine, "_build_parser", None)
    if callable(engine_builder):
        parser = engine_builder()
    else:
        parser = argparse.ArgumentParser(
            description="Run Fractalpus Sleep Consolidation & Autophagy Engine."
        )
    _add_autophagy_flags(parser)
    return parser


def _extract_engine_flags(remaining_argv: Sequence[str]) -> dict[str, Any]:
    """Read relevant sleep_engine flags without mutating remaining_argv."""
    ops_dir = ".ops"
    repo_root = "."
    dry_run = True
    json_mode = False
    out_path: str | None = None

    i = 0
    n = len(remaining_argv)
    while i < n:
        tok = remaining_argv[i]
        if tok == "--ops-dir" and i + 1 < n:
            ops_dir = remaining_argv[i + 1]
            i += 2
            continue
        if tok.startswith("--ops-dir="):
            ops_dir = tok.split("=", 1)[1]
            i += 1
            continue
        if tok == "--repo-root" and i + 1 < n:
            repo_root = remaining_argv[i + 1]
            i += 2
            continue
        if tok.startswith("--repo-root="):
            repo_root = tok.split("=", 1)[1]
            i += 1
            continue
        if tok == "--out" and i + 1 < n:
            out_path = remaining_argv[i + 1]
            i += 2
            continue
        if tok.startswith("--out="):
            out_path = tok.split("=", 1)[1]
            i += 1
            continue
        if tok == "--apply":
            dry_run = False
        elif tok == "--dry-run":
            dry_run = True
        elif tok == "--json":
            json_mode = True
        i += 1

    return {
        "ops_dir": Path(ops_dir),
        "repo_root": Path(repo_root),
        "dry_run": dry_run,
        "json_mode": json_mode,
        "out_path": Path(out_path) if out_path else None,
    }


def _format_autophagy_summary(report: Any) -> str:
    if not isinstance(report, dict):
        return f"  autophagy: status=unknown"
    if report.get("skipped"):
        return "  autophagy: skipped=True"

    entropy = report.get("entropy_score", report.get("entropy", 0.0))
    cement = report.get("cement_count", report.get("cement_candidates", 0))
    if isinstance(cement, list):
        cement = len(cement)
    drifts = report.get("drifts_count", report.get("literal_drifts", report.get("drifts", 0)))
    if isinstance(drifts, list):
        drifts = len(drifts)
    graveyard = report.get(
        "graveyard_count", report.get("graveyard_candidates", report.get("graveyard", 0))
    )
    if isinstance(graveyard, list):
        graveyard = len(graveyard)
    pr_info = report.get("pr", report.get("pr_status", "none"))
    if isinstance(pr_info, dict):
        pr_status = pr_info.get("status", "none")
    else:
        pr_status = str(pr_info)

    return (
        f"  autophagy: entropy={entropy} cement={cement} "
        f"drifts={drifts} graveyard={graveyard} pr={pr_status}"
    )


def _autophagy_blocked_mutation(report: Any) -> bool:
    if not isinstance(report, dict):
        return False
    if report.get("rail_violation") or report.get("blocked_by_rail"):
        return True
    pr_info = report.get("pr")
    if isinstance(pr_info, dict) and pr_info.get("status") in {"blocked_rail", "rail_violation"}:
        return True
    return False


def main(argv: Sequence[str] | None = None) -> int:
    raw_argv = list(sys.argv[1:] if argv is None else argv)
    if "-h" in raw_argv or "--help" in raw_argv:
        _build_unified_help_parser().print_help()
        return 0

    args, remaining_argv = _build_autophagy_parser().parse_known_args(raw_argv)
    opts = _extract_engine_flags(remaining_argv)
    ops_dir: Path = opts["ops_dir"]
    repo_root: Path = opts["repo_root"]
    dry_run: bool = opts["dry_run"]
    json_mode: bool = opts["json_mode"]
    out_path: Path | None = opts["out_path"]

    if json_mode:
        buf = io.StringIO()
        with contextlib.redirect_stdout(buf):
            engine_rc = int(sleep_engine_main(remaining_argv))
        engine_stdout = buf.getvalue()
    else:
        engine_rc = int(sleep_engine_main(remaining_argv))
        engine_stdout = ""

    autophagy_rc = 0
    if args.skip_autophagy:
        autophagy_report: dict[str, Any] = {"skipped": True}
    else:
        if run_autophagy_sweep is None:
            raise ImportError(
                "fractalpus.consolidation.autophagy.run_autophagy_sweep is not available"
            )
        autophagy_report = run_autophagy_sweep(
            repo_root=repo_root,
            ops_dir=ops_dir,
            dry_run=dry_run,
            max_commits=args.autophagy_max_commits,
            churn_threshold=args.autophagy_churn_threshold,
            min_commits=args.autophagy_min_commits,
            min_literal_files=args.autophagy_min_literal_files,
            entropy_threshold=args.autophagy_entropy_threshold,
            propose_pr=args.propose_pr,
            auto_merge_safe=args.auto_merge_safe,
        )
        if not dry_run:
            _atomic_write_json(
                ops_dir / "consolidation" / "autophagy_report.json",
                autophagy_report,
            )
        if args.autophagy_out:
            _atomic_write_json(Path(args.autophagy_out), autophagy_report)
        if _autophagy_blocked_mutation(autophagy_report):
            autophagy_rc = 1

    if json_mode:
        parsed: Any = json.loads(engine_stdout) if engine_stdout.strip() else {}
        if isinstance(parsed, dict):
            parsed["autophagy"] = autophagy_report
            if "receipt_sha256" in parsed:
                body = {k: v for k, v in parsed.items() if k != "receipt_sha256"}
                sha_fn = getattr(sleep_engine, "_sha256_canonical", None)
                if callable(sha_fn):
                    parsed["receipt_sha256"] = sha_fn(body)
                else:
                    raw = json.dumps(
                        body,
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                        default=str,
                    )
                    parsed["receipt_sha256"] = hashlib.sha256(raw.encode("utf-8")).hexdigest()
        if out_path is not None:
            _atomic_write_json(out_path, parsed)
        print(json.dumps(parsed, indent=2))
    else:
        print(_format_autophagy_summary(autophagy_report))

    return engine_rc if autophagy_rc == 0 else autophagy_rc


if __name__ == "__main__":
    sys.exit(main())
