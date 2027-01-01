"""Portable Jira-grade GitHub Issues, Native Sub-Issues (Epics) & Projects v2 CLI for Fractalpus.

Thin compatibility facade over dynamically discovered cells in
``fractalpus.board_cells``. Preserves 100% of public and private symbol
exports, monkeypatch propagation, CLI behavior, and zero-``PYTHONPATH``
execution (both in-repo and inside an isolated installed wheel).
"""
from __future__ import annotations

# ruff: noqa: F822

import argparse
import contextvars
import dataclasses
import importlib.util
import json
import pathlib
import sys
from typing import Any

_NO_DEDUP_ACTIVE: contextvars.ContextVar[bool] = contextvars.ContextVar("_NO_DEDUP_ACTIVE", default=False)

_THIS_DIR = pathlib.Path(__file__).resolve().parent


def _unify_gh_board_module_aliases() -> None:
    """Keep ``scripts.gh_board`` and ``gh_board`` bound to one module object."""
    if __name__ not in ("scripts.gh_board", "gh_board"):
        return
    current_mod = sys.modules.get(__name__)
    if current_mod is None:
        return
    sys.modules.setdefault("scripts.gh_board", current_mod)
    sys.modules.setdefault("gh_board", current_mod)
    # A cached dotted alias bypasses Python's normal parent binding.
    try:
        import scripts
    except ModuleNotFoundError as exc:
        if exc.name != "scripts":
            raise
        # Standalone wheel with only the scripts directory on sys.path.
        return
    scripts.gh_board = current_mod


_unify_gh_board_module_aliases()


def _load_pkg_init(pkg_name: str, init_path: pathlib.Path) -> Any:
    """Load a ``fractalpus.*`` package by file path when ``PYTHONPATH=""``."""
    existing = sys.modules.get(pkg_name)
    if existing is not None:
        existing_file = getattr(existing, "__file__", None)
        if existing_file and pathlib.Path(existing_file).resolve() == init_path.resolve():
            return existing
    spec = importlib.util.spec_from_file_location(
        pkg_name,
        str(init_path),
        submodule_search_locations=[str(init_path.parent)],
    )
    if spec is None or spec.loader is None:
        raise ImportError(f"Could not create module spec for {init_path}")
    mod = importlib.util.module_from_spec(spec)
    sys.modules[pkg_name] = mod
    try:
        spec.loader.exec_module(mod)
    except BaseException:
        sys.modules.pop(pkg_name, None)
        raise
    return mod


def _bootstrap_board_cells() -> Any:
    """Bootstrap ``fractalpus.board_cells`` with active facade binding."""
    repo_root = _THIS_DIR.parent
    fp_init = repo_root / "fractalpus" / "__init__.py"
    try:
        if fp_init.is_file() and "fractalpus" not in sys.modules:
            _load_pkg_init("fractalpus", fp_init)
        import fractalpus.board_cells as cells_mod
    except ModuleNotFoundError as exc:
        if exc.name != "fractalpus._paths":
            raise
        # A partial wheel can still load the cells beside its _plugin_root.
        pkg_dir = fp_init.parent if fp_init.is_file() else repo_root.parent
        cells_mod = _load_pkg_init("fractalpus.board_cells", pkg_dir / "board_cells" / "__init__.py")

    cells_mod.set_facade_module(sys.modules.get(__name__))
    try:
        cells_mod.load_cell("_common")
    except (ImportError, ModuleNotFoundError) as exc:
        if exc.name not in {"fractalpus.subprocess_utils", "fractalpus._paths"}:
            raise
        import os
        from types import ModuleType

        def windows_silent_subprocess_kwargs() -> dict[str, int]:
            return {"creationflags": 0x08000000} if os.name == "nt" else {}

        # Only _common needs the optional helper. Keep its fallback local to this import.
        name = "fractalpus.subprocess_utils"
        fallback = ModuleType(name)
        fallback.windows_silent_subprocess_kwargs = windows_silent_subprocess_kwargs
        if sys.modules.setdefault(name, fallback) is not fallback:
            raise
        try:
            cells_mod.load_cell("_common")
        finally:
            if sys.modules.get(name) is fallback:
                del sys.modules[name]
    return cells_mod


_CELLS_MOD = _bootstrap_board_cells()

# Re-export all discovered cell symbols onto the facade namespace so direct
# attribute access, ``from gh_board import ...``, ``dir(gh_board)``, and
# monkeypatching behave identically to the pre-split monolith.
_SKIP_EXPORTS = frozenset({
    "__name__",
    "__doc__",
    "__package__",
    "__loader__",
    "__spec__",
    "__file__",
    "__cached__",
    "__builtins__",
    "__all__",
})
for _cell_stem in [
    s for s in _CELLS_MOD.discover_cell_names(include_private=True) if s.startswith("_")
] + _CELLS_MOD.discover_cell_names(include_private=False):
    _cell_mod = _CELLS_MOD.load_cell(_cell_stem)
    for _sym_name, _sym_val in vars(_cell_mod).items():
        if _sym_name in _SKIP_EXPORTS:
            continue
        globals().setdefault(_sym_name, _sym_val)


def __getattr__(name: str) -> Any:
    return _CELLS_MOD.resolve_symbol(name)


def __dir__() -> list[str]:
    return sorted(set(globals().keys()) | set(_CELLS_MOD.list_exported_symbols()))


_cli_cell = _CELLS_MOD.load_cell("cli")
_lifecycle_cell = _CELLS_MOD.load_cell("lifecycle")
if not hasattr(_cli_cell, "_fractalpus_orig_build_parser"):
    _cli_cell._fractalpus_orig_build_parser = _CELLS_MOD.resolve_symbol("_build_parser")
if not hasattr(_lifecycle_cell, "_fractalpus_orig_cmd_create"):
    _lifecycle_cell._fractalpus_orig_cmd_create = _CELLS_MOD.resolve_symbol("cmd_create")
_BASE_BUILD_PARSER = _cli_cell._fractalpus_orig_build_parser
_BASE_CMD_CREATE = _lifecycle_cell._fractalpus_orig_cmd_create


def _scrub_mega_epic_plan(plan: Any, gh_portal: Any) -> Any:
    """Scrub epic and sub-issue titles/bodies before validation, output, or mutation."""
    epic_title = getattr(plan, "epic_title", None)
    epic_body = getattr(plan, "epic_body", None)
    if isinstance(epic_title, str) and isinstance(epic_body, str):
        scrubbed_epic = gh_portal.scrub_issue_payload(epic_title, epic_body)
        clean_epic_title = scrubbed_epic.title
        clean_epic_body = scrubbed_epic.body
    else:
        clean_epic_title = (
            gh_portal.scrub_issue_payload(epic_title, "").title
            if isinstance(epic_title, str)
            else epic_title
        )
        clean_epic_body = (
            gh_portal.scrub_issue_payload("", epic_body).body
            if isinstance(epic_body, str)
            else epic_body
        )

    raw_subs = getattr(plan, "sub_issues", None)
    scrubbed_subs: list[Any] = []
    if isinstance(raw_subs, (list, tuple)):
        for sub in raw_subs:
            sub_title = getattr(sub, "title", None)
            sub_body = getattr(sub, "body", None)
            if isinstance(sub_title, str) and isinstance(sub_body, str):
                scrubbed_sub = gh_portal.scrub_issue_payload(sub_title, sub_body)
                clean_sub_title = scrubbed_sub.title
                clean_sub_body = scrubbed_sub.body
            else:
                clean_sub_title = (
                    gh_portal.scrub_issue_payload(sub_title, "").title
                    if isinstance(sub_title, str)
                    else sub_title
                )
                clean_sub_body = (
                    gh_portal.scrub_issue_payload("", sub_body).body
                    if isinstance(sub_body, str)
                    else sub_body
                )
            if dataclasses.is_dataclass(sub) and not isinstance(sub, type):
                scrubbed_subs.append(
                    dataclasses.replace(sub, title=clean_sub_title, body=clean_sub_body)
                )
            else:
                try:
                    sub.title = clean_sub_title
                    sub.body = clean_sub_body
                except (TypeError, ValueError, RuntimeError) as exc:
                    spec_errors.append(
                        gh_portal.scrub_issue_payload(
                            f"{label}: spec_quality_guard error: {exc}", ""
                        ).title
                    )
                scrubbed_subs.append(sub)

    if dataclasses.is_dataclass(plan) and not isinstance(plan, type):
        replace_kwargs: dict[str, Any] = {
            "epic_title": clean_epic_title,
            "epic_body": clean_epic_body,
        }
        if isinstance(raw_subs, (list, tuple)):
            replace_kwargs["sub_issues"] = tuple(scrubbed_subs)
        return dataclasses.replace(plan, **replace_kwargs)

    try:
        plan.epic_title = clean_epic_title
        plan.epic_body = clean_epic_body
        if isinstance(raw_subs, (list, tuple)):
            plan.sub_issues = tuple(scrubbed_subs)
    except Exception:
        pass
    return plan


def cmd_plan_epic(args: argparse.Namespace) -> int:
    """Plan (and optionally mint) a Mega-Epic via ``fractalpus.board.gh_portal``."""
    from fractalpus.board import gh_portal

    prompt = getattr(args, "prompt", None)
    input_ref = getattr(args, "input", None)
    if prompt is not None:
        raw_intent = str(prompt)
    elif input_ref == "-":
        raw_intent = sys.stdin.read()
    elif input_ref:
        raw_intent = pathlib.Path(str(input_ref)).read_text(encoding="utf-8")
    else:
        raw_intent = ""

    if not raw_intent.strip():
        print(json.dumps({"ok": False, "error": "empty_intent"}))
        return 2

    dry_run = bool(getattr(args, "dry_run", False))
    repo = (getattr(args, "repo", "") or "").strip()
    existing: list[Any] = []
    if repo and not dry_run:
        try:
            existing = gh_portal.gh_list_open_issues(repo)
        except Exception:
            existing = []

    plan = gh_portal.plan_mega_epic(raw_intent, existing_issues=existing)
    plan = _scrub_mega_epic_plan(plan, gh_portal)
    errors = gh_portal.validate_mega_epic_plan(plan)
    if errors:
        clean_errors = [gh_portal.scrub_issue_payload(str(err), "").title for err in errors]
        print(
            json.dumps(
                {
                    "ok": False,
                    "validation_errors": clean_errors,
                    "suggested_flags": ["--auto-enrich", "--hotfix"],
                    "hint": (
                        "Spec quality or schema validation failed. Re-run with --auto-enrich "
                        "to enrich the plan or --hotfix for urgent minimal hotfixes."
                    ),
                },
                indent=2,
                sort_keys=True,
            )
        )
        return 2

    if bool(getattr(args, "mint", False)) and not dry_run:
        # Parallel-CI compatible BT-1 airlock & spec-quality guard imports.
        try:
            from fractalpus.security.github_airlock_gate import (
                AirlockBlockedError as _AirlockBlockedError,
            )
            from fractalpus.security.github_airlock_gate import (
                check_github_egress_airlock as _check_airlock,
            )
        except ImportError:
            _AirlockBlockedError = gh_portal.AirlockBlockedError  # type: ignore[misc,assignment]
            _check_airlock = gh_portal.check_github_egress_airlock
        try:
            from fractalpus.board_cells.spec_quality_guard import (
                evaluate_spec_quality_s0 as _eval_spec_s0,
            )
        except ImportError:
            _eval_spec_s0 = None

        bypass_hotfix = bool(getattr(args, "hotfix", False))
        airlock_errors: list[str] = []
        spec_errors: list[str] = []
        items_to_check: list[tuple[str, str, str]] = [
            ("epic", str(plan.epic_title), str(plan.epic_body))
        ]
        for idx, sub_issue in enumerate(getattr(plan, "sub_issues", []) or []):
            items_to_check.append((f"sub_issues[{idx}]", str(sub_issue.title), str(sub_issue.body)))
        for label, item_title, item_body in items_to_check:
            try:
                _check_airlock(f"{item_title}\n{item_body}", context=f"plan_epic:{label}")
            except _AirlockBlockedError as exc:
                airlock_errors.append(
                    gh_portal.scrub_issue_payload(f"{label}: {exc}", "").title
                )
            if _eval_spec_s0 is not None and not bypass_hotfix:
                try:
                    spec_res = _eval_spec_s0(item_title, item_body)
                    if isinstance(spec_res, dict) and not spec_res.get("ok", True):
                        for err in spec_res.get("errors", ()):
                            spec_errors.append(
                                gh_portal.scrub_issue_payload(f"{label}: {err}", "").title
                            )
                except (TypeError, ValueError, RuntimeError) as exc:
                    spec_errors.append(
                        gh_portal.scrub_issue_payload(
                            f"{label}: spec_quality_guard error: {exc}", ""
                        ).title
                    )
        if airlock_errors:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "blocked_by": "github_airlock_gate",
                        "airlock_errors": airlock_errors,
                        "suggested_flags": ["--auto-enrich", "--hotfix"],
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 2
        if spec_errors and not bypass_hotfix:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "blocked_by": "spec_quality_guard",
                        "validation_errors": spec_errors,
                        "suggested_flags": ["--auto-enrich", "--hotfix"],
                        "hint": (
                            "Spec quality guard rejected one or more planned issues. "
                            "Re-run with --auto-enrich or --hotfix."
                        ),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 2

        bypass_atomicity = bool(
            getattr(args, "force", False) or getattr(args, "allow_non_atomic", False)
        )
        atomicity_blocked: list[dict[str, Any]] = []
        for idx, sub_issue in enumerate(getattr(plan, "sub_issues", []) or []):
            quality = gh_portal.score_atomicity_and_priority_jev(
                sub_issue.title,
                sub_issue.body,
                disjoint_files=getattr(sub_issue, "disjoint_files", None),
            )
            if quality.split_recommended:
                atomicity_blocked.append(
                    {
                        "index": idx,
                        "title": sub_issue.title,
                        "split_recommendation": quality.split_recommendation,
                    }
                )
        if atomicity_blocked and not bypass_atomicity:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "blocked_by": "atomicity_gate",
                        "atomicity_blocked": atomicity_blocked,
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 2

        effective_repo = (repo or "").strip()
        if not effective_repo:
            try:
                effective_repo = str(_CELLS_MOD.load_cell("_common").resolve_repo("") or "").strip()
            except Exception as exc:
                print(
                    json.dumps(
                        {
                            "ok": False,
                            "error": "repo_resolution_failed",
                            "detail": gh_portal.scrub_issue_payload(str(exc), "").title,
                            "plan": plan.to_dict(),
                        },
                        indent=2,
                        sort_keys=True,
                    )
                )
                return 1
        if not effective_repo:
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "repo_resolution_failed",
                        "detail": "could not resolve target GitHub repository; pass --repo owner/name",
                        "plan": plan.to_dict(),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1
        epic_res = gh_portal.gh_create_issue(
            plan.epic_title,
            plan.epic_body,
            labels=plan.labels,
            repo=effective_repo,
            dry_run=False,
        )
        epic_num = epic_res.get("number")
        if not (epic_res.get("ok") and isinstance(epic_num, int) and epic_num > 0):
            print(
                json.dumps(
                    {
                        "ok": False,
                        "error": "parent_epic_creation_failed",
                        "epic": epic_res,
                        "sub_issues": [],
                        "plan": plan.to_dict(),
                    },
                    indent=2,
                    sort_keys=True,
                )
            )
            return 1

        sub_results: list[dict[str, Any]] = []
        all_ok = True
        for sub_issue in getattr(plan, "sub_issues", []) or []:
            sub_res = gh_portal.gh_create_issue(
                sub_issue.title,
                sub_issue.body,
                labels=getattr(sub_issue, "labels", ()),
                repo=effective_repo or None,
                dry_run=False,
            )
            sub_num = sub_res.get("number")
            sub_valid = bool(sub_res.get("ok")) and isinstance(sub_num, int) and sub_num > 0
            if not sub_valid:
                all_ok = False
            link_res = None
            if sub_valid:
                link_res = gh_portal.gh_link_sub_issue(
                    epic_num,
                    sub_num,
                    repo=effective_repo or None,
                    dry_run=False,
                )
                if not link_res.get("ok"):
                    all_ok = False
            sub_results.append({
                "issue": sub_res,
                "link": link_res,
            })
        print(json.dumps({
            "ok": all_ok,
            "epic": epic_res,
            "sub_issues": sub_results,
            "plan": plan.to_dict(),
        }, indent=2, sort_keys=True))
        return 0 if all_ok else 1

    print(json.dumps(plan.to_dict(), indent=2, sort_keys=True))
    return 0


def _wrap_dedup_guard(fn: Any) -> Any:
    """Wrap a dedup guard so ``--no-dedup`` is scoped via ContextVar (concurrency-safe)."""
    if getattr(fn, "_fractalpus_contextvar_dedup_wrapper", False):
        return fn

    def _guarded_check_duplicate(*args: Any, **kwargs: Any) -> Any:
        if _NO_DEDUP_ACTIVE.get():
            return {"is_duplicate": False, "bypassed": True, "gear_used": "S0_skipped"}
        return fn(*args, **kwargs)

    _guarded_check_duplicate._fractalpus_contextvar_dedup_wrapper = True  # type: ignore[attr-defined]
    _guarded_check_duplicate.__wrapped__ = fn  # type: ignore[attr-defined]
    return _guarded_check_duplicate


def _ensure_contextvar_dedup_wrapper() -> None:
    lifecycle_cell = _CELLS_MOD.load_cell("lifecycle")
    if hasattr(lifecycle_cell, "check_duplicate_before_create"):
        lifecycle_cell.check_duplicate_before_create = _wrap_dedup_guard(
            lifecycle_cell.check_duplicate_before_create
        )
    facade_mod = sys.modules.get(__name__)
    if facade_mod is not None and hasattr(facade_mod, "check_duplicate_before_create"):
        current_facade_fn = getattr(facade_mod, "check_duplicate_before_create")
        if callable(current_facade_fn):
            setattr(facade_mod, "check_duplicate_before_create", _wrap_dedup_guard(current_facade_fn))


def cmd_create(args: argparse.Namespace) -> int:
    """Create issue with optional ``--no-dedup`` and ``--force`` bypasses (concurrency-safe)."""
    if getattr(args, "force", False):
        args.allow_duplicate = True
    if not getattr(args, "no_dedup", False):
        return _BASE_CMD_CREATE(args)

    _ensure_contextvar_dedup_wrapper()
    token = _NO_DEDUP_ACTIVE.set(True)
    try:
        return _BASE_CMD_CREATE(args)
    finally:
        _NO_DEDUP_ACTIVE.reset(token)


def _build_parser(prog: str | None = None) -> argparse.ArgumentParser:
    ap = _BASE_BUILD_PARSER(prog=prog)
    sub_action = None
    if ap._subparsers is not None:
        for act in ap._subparsers._group_actions:
            if isinstance(act, argparse._SubParsersAction) and "create" in act.choices:
                sub_action = act
                break
    if sub_action is not None:
        p_create = sub_action.choices["create"]
        existing_opts = set(p_create._option_string_actions.keys())
        if "--no-dedup" not in existing_opts:
            p_create.add_argument(
                "--no-dedup",
                action="store_true",
                default=False,
                help="Skip Gear-0/Gear-1 semantic deduplication",
            )
        if "--force" not in existing_opts:
            p_create.add_argument(
                "--force",
                action="store_true",
                default=False,
                help="Bypass duplicate-issue block",
            )
        if "--allow-duplicate" not in existing_opts:
            p_create.add_argument(
                "--allow-duplicate",
                action="store_true",
                default=False,
                help="Alias for --force to bypass duplicate-issue block",
            )
        if "--json" not in existing_opts:
            p_create.add_argument(
                "--json",
                action="store_true",
                default=False,
                help="Emit machine-readable JSON output",
            )
        if "plan-epic" not in sub_action.choices:
            p_pe = sub_action.add_parser(
                "plan-epic",
                help="Plan (and optionally mint) a schema-valid MegaEpicPlanV1",
            )
            p_pe.add_argument(
                "--prompt",
                default=None,
                help="Inline architectural proposal / intent text",
            )
            p_pe.add_argument(
                "--input",
                default=None,
                help="Path to intent file or '-' for stdin",
            )
            p_pe.add_argument(
                "-R",
                "--repo",
                default="",
                help="Optional owner/repo slug",
            )
            p_pe.add_argument(
                "--dry-run",
                action="store_true",
                default=False,
                help="Produce schema-valid MegaEpicPlanV1 JSON with zero GitHub mutations",
            )
            p_pe.add_argument(
                "--mint",
                action="store_true",
                default=False,
                help="Mint the planned epic and link native sub-issues via gh_portal; ignored when --dry-run is set",
            )
            p_pe.add_argument(
                "--force",
                action="store_true",
                default=False,
                help="Bypass atomicity gate when minting",
            )
            p_pe.add_argument(
                "--allow-non-atomic",
                action="store_true",
                default=False,
                help="Bypass atomicity gate when minting",
            )
            p_pe.add_argument(
                "--auto-enrich",
                action="store_true",
                default=False,
                help="Signal automatic S2 enrichment when plan validation fails",
            )
            p_pe.add_argument(
                "--hotfix",
                action="store_true",
                default=False,
                help="Bypass non-airlock spec quality checks for urgent hotfixes",
            )
            p_pe.add_argument(
                "--json",
                action="store_true",
                default=False,
                help="Emit schema-valid MegaEpicPlanV1 JSON on stdout",
            )
            p_pe.set_defaults(func=cmd_plan_epic)
    return ap


def main(argv: list[str] | None = None) -> int:
    ap = _build_parser()
    args = ap.parse_args(argv)
    if args.self_test:
        runner = _CELLS_MOD.resolve_symbol("_run_self_test")
        return runner()
    func = getattr(args, "func", None)
    if not func:
        ap.print_help()
        return 2
    _common = _CELLS_MOD.load_cell("_common")
    handler = _common._facade_attr(func.__name__, func)
    rc = handler(args)
    emit_fn = getattr(_common, "emit_board_decision_receipt", None)
    if callable(emit_fn):
        cmd_name = str(getattr(args, "cmd", "") or "")
        producer_id = str(getattr(handler, "__module__", "") or "fractalpus.board_cells.cli")
        if producer_id == "fractalpus.board_cells.cli":
            producer_id = f"fractalpus.board_cells.{cmd_name or 'command'}"
        rc_int = int(rc) if rc is not None else 0
        ops_dir_arg = str(getattr(args, "ops_dir", "") or "").strip() or None
        is_crashed = (
            rc_int not in (0, 1)
            if cmd_name in {"audit", "apply-plan", "roadmap-export"}
            else rc_int != 0
        )
        emit_fn(
            producer_id=producer_id,
            consumer_id="fractalpus.board_cells.cli",
            activation_mechanism="fractalpus.board_cells.cli:main",
            provenance="dry_run" if bool(getattr(args, "dry_run", False)) else "live_execution",
            ops_dir=ops_dir_arg,
            event_type="invoked",
            behavioral_delta={
                "changed": False,
                "before": {"cmd": cmd_name, "dispatched": False},
                "after": {"cmd": cmd_name, "dispatched": True, "exit_code": rc_int},
                "receipt_id": f"board-cli:{cmd_name}:{rc_int}",
            },
            crashed=is_crashed,
        )
    return rc


_cli_cell = _CELLS_MOD.load_cell("cli")
if hasattr(_cli_cell, "_build_parser"):
    _cli_cell._build_parser = _build_parser
if hasattr(_cli_cell, "main"):
    _cli_cell.main = main
_lifecycle_cell = _CELLS_MOD.load_cell("lifecycle")
if hasattr(_lifecycle_cell, "cmd_create"):
    _lifecycle_cell.cmd_create = cmd_create


# Preserve the monolith's wildcard surface, excluding new cell/bootstrap helpers.
__all__ = sorted(
    name for name in globals()
    if not name.startswith("_")
    and name not in {"Callable", "Iterator", "get_facade_module", "set_facade_module"}
)

if __name__ == "__main__":
    raise SystemExit(main())
