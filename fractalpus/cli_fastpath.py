"""Zero-heavy-import cold-start fast-path & lazy dispatcher for ``fractalpus``.

Keeps ``fractalpus/cli.py`` ultra-thin so core inspection commands
(``--version``, ``--help``, ``status --help``, ``vitals --help``,
``bus --help``, ``bus status --help``, ``board --help``) never pay the import
cost of ``argparse``, ``dataclasses``, ``ast``, ``uuid``, ``hashlib``,
URL-parser modules, ``sqlite3``, ``matplotlib``, ``PIL``, ``cli_cells``,
``board_cells``, or ``scripts/fractalpus_cli.py``.

Also coordinates fail-closed native Blood S0 binary fast-dispatch by reusing
``fractalpus.cli_native_portal`` with transparent Python fallback whenever the
binary is absent, disabled, unverified, fails to spawn, or does not handle the
requested command.
"""

from __future__ import annotations

import os
import sys
from typing import TYPE_CHECKING, Any

if TYPE_CHECKING:
    import argparse
    from pathlib import Path

NATIVE_HOTPATH_VERBS: frozenset[str] = frozenset(
    {
        "--native-version",
        "status",
        "bus",
        "hooks",
        "architect",
        "mcp",
        "quality-gates",
        "intel",
        "quality",
    }
)

_BUS_MONKEYPATCH_MODULES: tuple[str, ...] = (
    "scripts.org_bus",
    "org_bus",
    "scripts.fractalpus_cli",
    "fractalpus_cli",
)
_BOARD_MONKEYPATCH_MODULES: tuple[str, ...] = (
    "scripts.gh_board",
    "gh_board",
    "scripts.fractalpus_cli",
    "fractalpus_cli",
)
_VITALS_MONKEYPATCH_MODULES: tuple[str, ...] = (
    "scripts.org_vitals",
    "org_vitals",
    "scripts.fractalpus_cli",
    "fractalpus_cli",
)
_CLI_MONKEYPATCH_MODULES: tuple[str, ...] = (
    "scripts.fractalpus_cli",
    "fractalpus_cli",
)

_DIRECT_CELL_FAST_MODULES: dict[str, str] = {
    "autopilot": "fractalpus.commands.autopilot_cmd",
    "do": "fractalpus.commands.do_cmd",
    "projects": "fractalpus.commands.projects_cmd",
    "shift": "fractalpus.commands.shift_cmd",
    "upgrade": "fractalpus.commands.upgrade_cmd",
}

_ROOT_HELP_TEXT: str = (
    "usage: fractalpus [-h] [-V] <command> ...\n"
    "\n"
    "Fractalpus — Universal multi-level agent org OS & living CLI.\n"
    "\n"
    "Core Workflow:\n"
    "  init          Stack-aware onboarding, install & fleet setup\n"
    "  status        Live organism status, agent tree, metrics & spend profile\n"
    "  doctor        Health diagnostics, vitals, capabilities & security shield\n"
    "  ship          Ship PRs, merge train, CI, crosscheck, peer-review & worktrees\n"
    "\n"
    "Actuation, Memory & Autonomy:\n"
    "  hands         Ghost Hands desktop & parallel browser actuation\n"
    "  memory        Provenance memory, graveyard, scars, blackboard & capsules\n"
    "  evolve        Self-evolution, RSI, SmartScripts, cartridges & portals\n"
    "  config        Model tiers, gears, presets, routing & topology\n"
    "\n"
    "Operations & Lab:\n"
    "  ops           Agent bus, GitHub board, autopilot, architect, exorcise & upgrade\n"
    "  lab           Benchmarks, evals, diagnostics & experimental commands\n"
    "\n"
    "options:\n"
    "  -h, --help    show this help message and exit\n"
    "  -V, --version show program's version number and exit\n"
    "  --all         with --help, list all nested and backward-compatible legacy commands\n"
    "\n"
    "Run 'fractalpus lab --help' to explore experimental, diagnostic & legacy commands.\n"
    "Run 'fractalpus --help --all' to inspect all legacy and nested commands.\n"
)

_STATUS_HELP_TEXT: str = (
    "usage: fractalpus status [-h] [--repo REPO] [--plugins-dir PLUGINS_DIR] "
    "[--json]\n"
    "                         [--tree] [--swarm] [--verbose] [--summary] "
    "[--watch]\n"
    "                         [--interval INTERVAL] [--shifts-dir SHIFTS_DIR]\n"
    "                         [--native] [--fast]\n"
    "\n"
    "Inspect plugin version, install mode/target, repo schema, and legacy conflicts.\n"
    "\n"
    "options:\n"
    "  -h, --help            show this help message and exit\n"
    "  --repo REPO           Repository directory to inspect (defaults to cwd).\n"
    "  --plugins-dir PLUGINS_DIR\n"
    "                        Plugins parent directory (defaults to\n"
    "                        ~/.gemini/config/plugins).\n"
    "  --json                Output JSON.\n"
    "  --tree                Show hierarchical mission and live lane tree.\n"
    "  --swarm               Show compact swarm summary.\n"
    "  --verbose             Show source health and schema warnings.\n"
    "  --summary             Show compact <=2047-byte summary.\n"
    "  --watch               Poll status until interrupted (TTY only).\n"
    "  --interval INTERVAL   Watch refresh interval in seconds.\n"
    "  --shifts-dir SHIFTS_DIR\n"
    "                        Override shifts directory path.\n"
    "  --native              Route through the native Blood CLI binary when\n"
    "                        available.\n"
    "  --fast                Alias for --native fast-path status.\n"
    "\n"
    "nested 'status' subcommands:\n"
    "  v3-status, top, metrics, profile\n"
    "Run 'fractalpus status <subcommand> --help' for details.\n"
)

_VITALS_HELP_TEXT: str = (
    "usage: org_vitals.py [-h] [--assert-live] [--fail-on-alarm]\n"
    "                     [--strict-advisory] [--json] [--json-summary]\n"
    "                     [--summary] [--format {text,json,markdown,table,oneline}]\n"
    "                     [--repo-root REPO_ROOT] [--config CONFIG_PATH]\n"
    "                     [--plugins-dir PLUGINS_DIR] [--only-warnings]\n"
    "                     [--step-summary [PATH]] [--baseline-diff PATH]\n"
    "                     [--check-board] [--friction-radar] [--prs-json PATH]\n"
    "                     [--friction-live] [--no-emit-alerts]\n"
    "                     [--red-pr-threshold RED_PR_THRESHOLD]\n"
    "                     [--green-pr-threshold GREEN_PR_THRESHOLD]\n"
    "                     [--lane-stall-threshold LANE_STALL_THRESHOLD]\n"
    "                     [--family-threshold FAMILY_THRESHOLD]\n"
    "                     [--publish-scoreboard] [--scoreboard-out PATH]\n"
    "                     [--compile-foom-receipt] [--foom-md-out PATH]\n"
    "                     [--foom-html-out PATH] [--foom-receipt PATH]\n"
    "                     [--expected-head-sha SHA]\n"
    "\n"
    "Meta-RSI organizational vitals and anti-dormancy checker.\n"
    "\n"
    "options:\n"
    "  -h, --help            show this help message and exit\n"
    "  --assert-live         Exit 1 if any non-advisory vitals alarm is present.\n"
    "  --fail-on-alarm       Exit 2 if any vitals alarm is present (0 when healthy).\n"
    "  --strict-advisory     With --assert-live, also treat advisory findings as failures.\n"
    "  --json                Emit the full structured JSON report to stdout.\n"
    "  --json-summary        Emit a compact deterministic JSON KPI summary for shift handoffs.\n"
    "  --summary             Emit compact single-line summary output.\n"
    "  --format {text,json,markdown,table,oneline}\n"
    "                        Output format (text, json, markdown, table, or oneline).\n"
    "  --repo-root REPO_ROOT\n"
    "                        Target repository root to inspect (defaults to cwd).\n"
    "  --config CONFIG_PATH  Explicit JSON config file path (overrides default overlay search).\n"
    "  --plugins-dir PLUGINS_DIR\n"
    "                        Explicit plugins directory.\n"
    "  --only-warnings       Filter displayed output to warning/alarm/error/critical/degraded entries only.\n"
    "  --step-summary [PATH] Append Markdown vitals summary to PATH.\n"
    "  --baseline-diff PATH  Compare current vitals against a baseline JSON report at PATH.\n"
    "  --check-board         Run board audit and report stale/starved drift alarms.\n"
    "  --friction-radar      Run the 4-class Friction Radar.\n"
    "  --prs-json PATH       Load open PR fixtures from a JSON file for --friction-radar.\n"
    "  --friction-live       Fetch open PRs live via `gh pr list` during --friction-radar.\n"
    "  --no-emit-alerts      Suppress durable bus inbox alert emission during --friction-radar.\n"
    "  --red-pr-threshold RED_PR_THRESHOLD\n"
    "                        Age threshold in seconds for RED_PR_STALLED (default: 120.0).\n"
    "  --green-pr-threshold GREEN_PR_THRESHOLD\n"
    "                        Age threshold in seconds for GREEN_PR_STARVED (default: 300.0).\n"
    "  --lane-stall-threshold LANE_STALL_THRESHOLD\n"
    "                        Idle threshold in seconds for STALLED_LANE_OR_SNIPER (default: 300.0).\n"
    "  --family-threshold FAMILY_THRESHOLD\n"
    "                        Minimum recurrence count for REPEATED_FAILURE_FAMILY (default: 2).\n"
    "  --publish-scoreboard  Regenerate live .ops/SCOREBOARD.md from real .ops/ ledgers.\n"
    "  --scoreboard-out PATH Override output path for --publish-scoreboard.\n"
    "  --compile-foom-receipt\n"
    "                        Compile honest FOOM_RECEIPT.md and foom_scorecard.html.\n"
    "  --foom-md-out PATH    Override output path for FOOM_RECEIPT.md.\n"
    "  --foom-html-out PATH  Override output path for foom_scorecard.html.\n"
    "  --foom-receipt PATH   Sealed receipt JSON path to verify fail-closed (repeatable).\n"
    "  --expected-head-sha SHA\n"
    "                        Expected HEAD SHA for scoreboard metadata and receipt verification.\n"
)

_BUS_STATUS_HELP_TEXT: str = (
    "usage: fractalpus bus status [-h] [--manifest MANIFEST] [--all-active]\n"
    "                             [--tree] [--ascii] [--json] [--summary]\n"
    "                             [--format {json,table}] [--shifts-dir SHIFTS_DIR]\n"
    "                             [--repo-root REPO_ROOT]\n"
    "                             [--max-age-hours MAX_AGE_HOURS]\n"
    "                             [--include-retired] [--only-active] [--all]\n"
    "\n"
    "options:\n"
    "  -h, --help            show this help message and exit\n"
    "  --manifest, --registry-json MANIFEST\n"
    "                        Optional manifest/registry JSON path (repeatable; omit\n"
    "                        to scan shifts_dir)\n"
    "  --all-active          Include all active shift cards (including standalone\n"
    "                        launch-sniper chats)\n"
    "  --tree                Render hierarchical parent-child depth tree (L0 -> L1\n"
    "                        -> L2 -> L3); compact ASCII by default, JSON with\n"
    "                        --json\n"
    "  --ascii               Force compact 1-line-per-node ASCII tree output when\n"
    "                        used with --tree\n"
    "  --json                Emit full JSON tree when used with --tree (default\n"
    "                        flat status is always JSON)\n"
    "  --summary             Emit compact JSON summary counts (<2KB) with by_level\n"
    "                        and elapsed_ms\n"
    "  --format {json,table}\n"
    "                        Output format for flat status (json default, or\n"
    "                        compact aligned table)\n"
    "  --shifts-dir SHIFTS_DIR\n"
    "                        Override shifts index directory for --tree / bare\n"
    "                        status lookup\n"
    "  --repo-root REPO_ROOT\n"
    "                        Workspace root hint for --tree / bare status shift\n"
    "                        card lookup\n"
    "  --max-age-hours MAX_AGE_HOURS\n"
    "                        Skip cards older than this many hours in active-only\n"
    "                        --tree mode (0 disables age filtering)\n"
    "  --include-retired     Include retired/archived shift cards in output\n"
    "  --only-active, --active-only\n"
    "                        Hide retired/archived entries in both JSON and table\n"
    "                        status modes\n"
    "  --all                 Show full history (retired, [SHIFT-ENDED], and stale-\n"
    "                        age cards)\n"
)

_BOARD_HELP_TEXT: str = (
    "usage: fractalpus board [-h] [--self-test]\n"
    "                        {bootstrap,bootstrap-labels,create,create-issue,link,"
    "transition,comment,close,relate,board,audit,apply-plan,milestone,"
    "project-sync,roadmap-export,pr-closes,plan-epic,replenish} ...\n"
    "\n"
    "Fractalpus Jira-Grade GitHub Epic & Ticket CLI\n"
    "\n"
    "positional arguments:\n"
    "  {bootstrap,bootstrap-labels,create,create-issue,link,transition,comment,"
    "close,relate,board,audit,apply-plan,milestone,project-sync,roadmap-export,"
    "pr-closes,plan-epic,replenish}\n"
    "    bootstrap (bootstrap-labels)\n"
    "                        Idempotently stamp Jira-style labels on GitHub repo\n"
    "    create (create-issue)\n"
    "                        Create Epic or Ticket and optionally link as native\n"
    "                        sub-issue\n"
    "    link                Link existing issue as native sub-issue of an Epic\n"
    "    transition          Atomically transition status:* label and optional\n"
    "                        shift comment\n"
    "    comment             Post a receipt or status comment on a GitHub issue\n"
    "    close               Strip status:* labels, post merged SHA receipt\n"
    "                        comment, and close issue\n"
    "    relate              Record a cross-issue relation comment and optional\n"
    "                        native sub-issue link\n"
    "    board               Render high-SNR Epic/Decision/Queue summary\n"
    "    audit               Audit board drift & orphans with actionable\n"
    "                        remediation\n"
    "    apply-plan          Declaratively batch-create Epics, native Sub-Issues,\n"
    "                        labels, and status transitions\n"
    "    milestone           Manage GitHub milestones (list, create, close, assign)\n"
    "    project-sync        Synchronize milestones and issues into a GitHub\n"
    "                        Project v2\n"
    "    roadmap-export      Export deterministic Mermaid roadmap Markdown or check\n"
    "                        drift\n"
    "    pr-closes           Emit PR closing-keyword lines for an issue and its\n"
    "                        sub-issues\n"
    "    plan-epic           Plan (and optionally mint) a schema-valid\n"
    "                        MegaEpicPlanV1\n"
    "    replenish           Autonomous roadmap track-layer: compute runway,\n"
    "                        harvest signals, deduplicate, Bucket-A scrub, and\n"
    "                        plan/mint Epics & Sub-Issues\n"
    "\n"
    "options:\n"
    "  -h, --help            show this help message and exit\n"
    "  --self-test\n"
)


# ---------------------------------------------------------------------------
# Zero-heavy-import root/version/help helpers
# ---------------------------------------------------------------------------


def _strangler_helpers() -> Any:
    """Lazy-load ``cli_and_fastpath_helpers`` to preserve zero-heavy-import cold start."""
    from fractalpus.strangler_cells import cli_and_fastpath_helpers

    return cli_and_fastpath_helpers


def _has_plugin_markers(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "fractalpus.config.json")) or os.path.isdir(
        os.path.join(path, "pcp")
    )


def _has_full_plugin_markers(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "fractalpus.config.json")) and os.path.isdir(
        os.path.join(path, "scripts")
    )


def _read_version_from_plugin_json_fast(plugin_root: str) -> str | None:
    meta_path = os.path.join(plugin_root, "plugin.json")
    if not os.path.isfile(meta_path):
        return None
    import json

    try:
        with open(meta_path, encoding="utf-8-sig") as fh:
            data = json.load(fh)
    except (OSError, ValueError):
        return None
    if isinstance(data, dict):
        ver = data.get("version")
        if isinstance(ver, str) and ver.strip():
            return ver.strip()
    return None


def _read_version_from_pyproject_fast(plugin_root: str) -> str | None:
    pyproject_path = os.path.join(plugin_root, "pyproject.toml")
    if not os.path.isfile(pyproject_path):
        return None
    try:
        with open(pyproject_path, encoding="utf-8") as fh:
            raw = fh.read()
    except OSError:
        return None
    in_project = False
    for line in raw.splitlines():
        stripped = line.strip()
        if stripped.startswith("[") and stripped.endswith("]"):
            in_project = stripped == "[project]"
            continue
        if in_project and stripped.startswith("version"):
            key, sep, val = stripped.partition("=")
            if sep and key.strip() == "version":
                cand = val.strip()
                if len(cand) >= 2 and cand[0] == cand[-1] and cand[0] in ("'", '"'):
                    inner = cand[1:-1].strip()
                    if inner:
                        return inner
    return None


def _write_stdout_safe(text: str) -> int:
    try:
        sys.stdout.write(text)
        sys.stdout.flush()
    except BrokenPipeError:
        return 0
    return 0


def is_root_help_fast(argv: list[str]) -> tuple[bool, bool]:
    """Return ``(is_root_help, show_all)`` without importing ``domain_router``."""
    if not argv:
        return (False, False)
    for tok in argv:
        if tok not in ("-h", "--help", "--all"):
            return (False, False)
    has_help = any(tok in ("-h", "--help") for tok in argv)
    return (has_help, "--all" in argv) if has_help else (False, False)


def _fast_deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    return _strangler_helpers().fast_deep_merge(base, override)


def _fast_read_json_dict(path: Path) -> dict[str, Any] | None:
    return _strangler_helpers().fast_read_json_dict(path)


def _normalize_fast_exit_code(code: Any) -> int:
    return int(_strangler_helpers().normalize_fast_exit_code(code))


def _to_jsonable(obj: Any) -> Any:
    return _strangler_helpers().to_jsonable(obj)


def resolve_plugin_root_fast() -> str:
    """Resolve active plugin root using pure ``os.path`` (avoids ``pathlib`` / URL parser imports)."""
    for env_key in ("FRACTALPUS_ROOT", "PLUGIN_ROOT"):
        env_root = os.environ.get(env_key, "").strip()
        if env_root:
            cand = os.path.expanduser(env_root)
            if _has_plugin_markers(cand):
                return os.path.realpath(cand)

    pkg_dir = os.path.dirname(os.path.realpath(__file__))
    bundled = os.path.join(pkg_dir, "_plugin_root")
    if _has_full_plugin_markers(bundled):
        return bundled

    checkout = os.path.dirname(pkg_dir)
    if _has_full_plugin_markers(checkout):
        return checkout

    legacy_share = os.path.join(sys.prefix, "share", "fractalpus")
    if _has_plugin_markers(legacy_share):
        return os.path.realpath(legacy_share)

    return checkout


def resolve_version_fast(plugin_root: str | None = None) -> str:
    """Resolve Fractalpus version without importing ``pathlib``, ``re``, or ``importlib.metadata``."""
    root = plugin_root if plugin_root is not None else resolve_plugin_root_fast()
    ver = _read_version_from_plugin_json_fast(root)
    if ver:
        return ver
    ver = _read_version_from_pyproject_fast(root)
    if ver:
        return ver
    return "0.0.0"


def format_root_help_fast() -> str:
    """Return the unified root ``--help`` text with zero extra imports."""
    return _ROOT_HELP_TEXT


def _discover_bus_subcommands_fast() -> list[tuple[str, str]]:
    """Zero-import scan of ``fractalpus/bus/*.py`` and ``fractalpus/bus_cells/*.py``."""
    import re

    add_parser_re = re.compile(
        r"""\.add_parser\(\s*["']([a-zA-Z0-9][a-zA-Z0-9_\-]*)["'](?:[^)]*?\bhelp\s*=\s*["']([^"']*)["'])?""",
        re.DOTALL,
    )
    pkg_dir = os.path.dirname(os.path.realpath(__file__))
    seen: dict[str, str] = {}
    for subdir in ("bus", "bus_cells"):
        target_dir = os.path.join(pkg_dir, subdir)
        if not os.path.isdir(target_dir):
            continue
        try:
            entries = sorted(os.listdir(target_dir))
        except OSError:
            continue
        for name in entries:
            if not name.endswith(".py") or name.startswith("_"):
                continue
            fpath = os.path.join(target_dir, name)
            try:
                with open(fpath, encoding="utf-8", errors="ignore") as fh:
                    text = fh.read()
            except OSError:
                continue
            if "add_parser(" not in text:
                continue
            for match in add_parser_re.finditer(text):
                cmd = match.group(1).strip()
                help_txt = " ".join((match.group(2) or "").split())
                if not cmd or cmd.startswith("_"):
                    continue
                if cmd not in seen or (help_txt and not seen[cmd]):
                    seen[cmd] = help_txt
    if not seen:
        return []
    seen.setdefault("shatter", "AST-disjoint wave shattering over fractalpus.bus.shatter.")
    return sorted(seen.items(), key=lambda kv: kv[0])


def format_bus_root_help_fast() -> str | None:
    """Render concise ``fractalpus bus --help`` output without importing ``fractalpus.bus``."""
    subcmds = _discover_bus_subcommands_fast()
    if not subcmds:
        return None
    lines = [
        "usage: fractalpus bus [-h] [--self-test] <command> ...",
        "",
        "Portable Fractalpus Multi-Level Full-Conversation Bus.",
        "",
        "commands:",
    ]
    for name, help_txt in subcmds:
        if help_txt:
            lines.append(f"  {name:24s}{help_txt}")
        else:
            lines.append(f"  {name}")
    lines.extend(
        [
            "",
            "options:",
            "  -h, --help              show this help message and exit",
            "  --self-test             run org_bus self-test",
            "",
            "Run 'fractalpus bus <command> --help' for command-specific options.",
        ]
    )
    return "\n".join(lines) + "\n"


def _any_loaded(module_names: tuple[str, ...]) -> bool:
    return any(name in sys.modules for name in module_names)


def try_fast_version_or_help(argv: list[str]) -> int | None:
    """Short-circuit ``--version``, ``--help``, and core inspection ``--help`` flags.

    Returns an integer exit code when handled without heavy imports, or ``None``
    to continue normal routing.
    """
    if not argv:
        return None

    # 1. --version / -V
    if argv == ["--version"] or argv == ["-V"]:
        ver = resolve_version_fast()
        return _write_stdout_safe(f"fractalpus {ver}\n")

    # 2. Root -h / --help (leave `--help --all` to domain_router for dynamic catalog)
    is_help, show_all = is_root_help_fast(argv)
    if is_help and not show_all:
        return _write_stdout_safe(_ROOT_HELP_TEXT)

    # 3. Core inspection subcommand --help (respect monkeypatched facades)
    # Normalize `ops bus ...`, `ops board ...`, `doctor vitals ...` without importing domain_router.
    norm = argv
    if len(argv) >= 2 and (
        (argv[0] == "ops" and argv[1] in ("bus", "board"))
        or (argv[0] == "doctor" and argv[1] == "vitals")
    ):
        norm = argv[1:]

    head = norm[0]
    rest = norm[1:]

    if head == "status" and rest in (["-h"], ["--help"]):
        if not _any_loaded(_CLI_MONKEYPATCH_MODULES):
            return _write_stdout_safe(_STATUS_HELP_TEXT)
        return None

    if head == "vitals" and rest in (["-h"], ["--help"]):
        if not _any_loaded(_VITALS_MONKEYPATCH_MODULES):
            return _write_stdout_safe(_VITALS_HELP_TEXT)
        return None

    if head == "bus":
        if rest in (["-h"], ["--help"]):
            if not _any_loaded(_BUS_MONKEYPATCH_MODULES):
                fast_bus_help = format_bus_root_help_fast()
                if fast_bus_help is not None:
                    return _write_stdout_safe(fast_bus_help)
            return None
        if len(rest) >= 2 and rest[0] == "status" and any(t in ("-h", "--help") for t in rest[1:]):
            if not _any_loaded(_BUS_MONKEYPATCH_MODULES):
                return _write_stdout_safe(_BUS_STATUS_HELP_TEXT)
            return None

    if head == "board" and rest in (["-h"], ["--help"]):
        if not _any_loaded(_BOARD_MONKEYPATCH_MODULES):
            return _write_stdout_safe(_BOARD_HELP_TEXT)
        return None

    return None


# ---------------------------------------------------------------------------
# Native Blood S0 binary fast-dispatch (SSOT: fractalpus.cli_native_portal)
# ---------------------------------------------------------------------------


def should_probe_native_s0(argv: list[str]) -> bool:
    """Return True only when ``argv`` is eligible for native Blood S0 fast-dispatch."""
    if not argv:
        return False
    if argv[0] in NATIVE_HOTPATH_VERBS:
        return True
    return any(tok in ("--native", "--fast") for tok in argv[1:])


def is_native_blood_disabled() -> bool:
    """Return True when native Blood S0 dispatch is disabled via environment."""
    from .cli_native_portal import is_native_disabled

    return bool(is_native_disabled())


def locate_native_blood_binary(repo_root: Path | None = None) -> tuple[Path | None, str, str]:
    """Locate and SHA-256 verify the native Blood S0 binary via repo SSOT."""
    from .cli_native_portal import resolve_native_binary

    return resolve_native_binary(repo_root)


def try_native_s0_fast_dispatch(
    argv: list[str],
    *,
    repo_root: Path | None = None,
    ledger_path: Path | None = None,
) -> int | None:
    """Attempt native Blood S0 fast-dispatch with transparent Python fallback.

    Returns an ``int`` exit code when executed by a verified native binary,
    or ``None`` when absent, disabled, unverified, unsupported, or spawn fails.
    """
    if not should_probe_native_s0(argv):
        return None
    try:
        from .cli_native_portal import try_native_cli_hotpath
    except ImportError:
        return None
    native_rc = try_native_cli_hotpath(argv, repo_root=repo_root, ledger_path=ledger_path)
    return int(native_rc) if native_rc is not None else None


# ---------------------------------------------------------------------------
# Lazy fast-path implementations (moved from cli.py to shrink cold import)
# ---------------------------------------------------------------------------


def _parse_status_fast_args(*args: Any, **kwargs: Any) -> Any:
    """Parse ``fractalpus status`` flags without importing ``argparse``."""
    from . import cli_fastpath_cells as _cells

    return _cells._parse_status_fast_args(*args, **kwargs)


def _fast_is_junction(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._fast_is_junction``."""
    from . import cli_fastpath_cells as _cells

    return _cells._fast_is_junction(*args, **kwargs)


def _fast_detect_install_mode(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._fast_detect_install_mode``."""
    from . import cli_fastpath_cells as _cells

    return _cells._fast_detect_install_mode(*args, **kwargs)


def _fast_read_link_target(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._fast_read_link_target``."""
    from . import cli_fastpath_cells as _cells

    return _cells._fast_read_link_target(*args, **kwargs)


def _fast_get_plugin_version(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._fast_get_plugin_version``."""
    from . import cli_fastpath_cells as _cells

    return _cells._fast_get_plugin_version(*args, **kwargs)


def _fast_resolve_role_overrides(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._fast_resolve_role_overrides``."""
    from . import cli_fastpath_cells as _cells

    return _cells._fast_resolve_role_overrides(*args, **kwargs)


def _fast_detect_legacy_plugins(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._fast_detect_legacy_plugins``."""
    from . import cli_fastpath_cells as _cells

    return _cells._fast_detect_legacy_plugins(*args, **kwargs)


def _handle_status_fast(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._handle_status_fast``."""
    from . import cli_fastpath_cells as _cells

    return _cells._handle_status_fast(*args, **kwargs)


def _dispatch_vitals_fast(forwarded: list[str]) -> int | None:
    """Lazy direct fast-path for ``fractalpus vitals`` without loading ``fractalpus_cli``."""
    if _any_loaded(_VITALS_MONKEYPATCH_MODULES):
        return None
    try:
        from ._paths import load_plugin_script

        mod = load_plugin_script("org_vitals")
    except ImportError:
        return None
    main_fn = getattr(mod, "main", None)
    if not callable(main_fn):
        return None
    prev_argv = sys.argv
    sys.argv = ["fractalpus vitals", *forwarded]
    try:
        return _normalize_fast_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return _normalize_fast_exit_code(exc.code)
    finally:
        sys.argv = prev_argv


def _dispatch_bus_fast(bus_args: list[str]) -> int | None:
    """Lazy fast-path for lightweight ``fractalpus bus`` help, validation, and dry-run."""
    if not bus_args:
        return None
    subcmd = bus_args[0]
    if subcmd not in ("retire", "status"):
        return None
    if _any_loaded(_BUS_MONKEYPATCH_MODULES):
        return None

    has_help = any(tok in ("-h", "--help") for tok in bus_args)
    if subcmd == "status":
        if not has_help:
            return None
        return _write_stdout_safe(_BUS_STATUS_HELP_TEXT)

    # subcmd == "retire"
    import argparse
    import json

    from fractalpus.bus.retire import (
        _should_skip_auto_reap,
        execute_batch_retire,
        register_retire_commands,
        resolve_retire_targets,
    )

    ap = argparse.ArgumentParser(prog="fractalpus bus", allow_abbrev=False)
    sub = ap.add_subparsers(dest="cmd")
    register_retire_commands(sub)
    try:
        parsed = ap.parse_args(bus_args)
    except SystemExit as exc:
        return int(exc.code) if isinstance(exc.code, int) else (0 if not exc.code else 2)

    target = resolve_retire_targets(parsed)
    if not target.get("ok"):
        err_payload: dict[str, Any] = {"error": target["error"]}
        if target.get("conflicting_flags"):
            err_payload["conflicting_flags"] = target["conflicting_flags"]
        print(json.dumps(err_payload), file=sys.stderr, flush=True)
        return 2

    if not bool(getattr(parsed, "dry_run", False)):
        return None

    mode = target["mode"]
    archive_flag = bool(getattr(parsed, "archive", True))
    raw_recursive = getattr(parsed, "recursive", None)
    recursive_flag = True if raw_recursive is None else bool(raw_recursive)

    if mode == "single":
        print(
            json.dumps(
                {
                    "conversation_id": target["conversation_id"],
                    "dry_run": True,
                    "planned_archive": archive_flag,
                    "planned_recursive": recursive_flag,
                }
            ),
            flush=True,
        )
        return 0

    if mode == "batch":
        payload, rc = execute_batch_retire(
            target["cids"],
            retire_one_fn=lambda _cid: {},
            archive=archive_flag,
            recursive=recursive_flag,
            dry_run=True,
            skip_auto_reap=_should_skip_auto_reap(parsed),
            skip_worktree_cleanup=bool(getattr(parsed, "no_worktree_cleanup", False)),
        )
        print(json.dumps(payload), flush=True)
        return rc

    return None


def _dispatch_board_fast(forwarded: list[str]) -> int | None:
    """Lazy direct fast-path for ``fractalpus board`` without loading ``fractalpus_cli``."""
    if _any_loaded(_CLI_MONKEYPATCH_MODULES):
        return None
    if forwarded in (["-h"], ["--help"]) and not _any_loaded(_BOARD_MONKEYPATCH_MODULES):
        return _write_stdout_safe(_BOARD_HELP_TEXT)
    try:
        from ._paths import load_plugin_script

        mod = load_plugin_script("gh_board")
    except ImportError:
        return None
    main_fn = getattr(mod, "main", None)
    if not callable(main_fn):
        return None
    prev_argv = sys.argv
    sys.argv = ["fractalpus board", *forwarded]
    try:
        return _normalize_fast_exit_code(main_fn(forwarded))
    except SystemExit as exc:
        return _normalize_fast_exit_code(exc.code)
    finally:
        sys.argv = prev_argv


def _dispatch_command_cell_fast(
    module_name: str,
    effective_argv: list[str],
    enrich_domain_subparsers: Any,
) -> int | None:
    """Lazy direct fast-path for cellular commands exposing ``register_parser``."""
    import argparse
    import importlib

    try:
        mod = importlib.import_module(module_name)
    except ImportError:
        return None
    register_fn = getattr(mod, "register_parser", None)
    if not callable(register_fn):
        return None
    root = argparse.ArgumentParser(prog="fractalpus")
    sub = root.add_subparsers(dest="command")
    register_fn(sub)
    if callable(enrich_domain_subparsers):
        enrich_domain_subparsers(root)
    args = root.parse_args(effective_argv)
    func = getattr(args, "func", None)
    if not callable(func):
        return None
    return int(func(args))


def _ensure_subparsers(parser: argparse.ArgumentParser) -> Any:
    import argparse

    for action in parser._actions:
        if isinstance(action, argparse._SubParsersAction):
            return action
    return parser.add_subparsers(dest="command")


def _add_evolve_subparser(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._add_evolve_subparser``."""
    from . import cli_fastpath_cells as _cells

    return _cells._add_evolve_subparser(*args, **kwargs)


def _add_ci_local_subparser(parser: argparse.ArgumentParser) -> None:
    subparsers = _ensure_subparsers(parser)
    if "ci-local" not in subparsers.choices:
        subparsers.add_parser("ci-local", help="Run local CI verification gates.")


def _add_elegance_subparser(parser: argparse.ArgumentParser) -> None:
    subparsers = _ensure_subparsers(parser)
    if "elegance" not in subparsers.choices:
        subparsers.add_parser("elegance", help="Run AST elegance gate checks.")


def _add_exorcise_subparser(parser: argparse.ArgumentParser) -> None:
    subparsers = _ensure_subparsers(parser)
    if "exorcise" not in subparsers.choices:
        subparsers.add_parser("exorcise", help="Run the AI-native brownfield repo exorcism engine.")


def _add_portals_subparser(parser: argparse.ArgumentParser) -> None:
    subparsers = _ensure_subparsers(parser)
    if "portals" in subparsers.choices:
        return
    portals_parser = subparsers.add_parser(
        "portals",
        help="Think With Portals: live organ graph, dormancy detector, combo synthesizer & skill reflex engine.",
    )
    portals_parser.add_argument("--repo", default=".", help="Repository root path (default: .)")
    portals_parser.add_argument("--ops-dir", default=None, help="Explicit .ops directory path")
    portals_parser.add_argument("--goal", default="", help="Goal context for portal combo synthesis")
    portals_parser.add_argument("--task", default="", help="Task context for autonomic skill reflex selection")
    portals_parser.add_argument("--reflex", action="store_true", help="Emit autonomic skill reflex capsule")
    portals_parser.add_argument("--json", action="store_true", dest="as_json", help="Emit machine-readable JSON")
    portals_parser.add_argument("--max-combos", type=int, default=8, help="Maximum combos to return")
    portals_parser.add_argument("--stale-hours", type=float, default=72.0, help="Staleness threshold in hours")
    portals_parser.add_argument("--max-chars", type=int, default=1800, help="Max chars for hook_injection_text")
    portals_parser.add_argument(
        "--use-jev",
        action="store_true",
        help="Opt into hosted jev-1.16.0 semantic ranking if configured",
    )


def _add_research_swarm_subparser(parser: argparse.ArgumentParser) -> None:
    subparsers = _ensure_subparsers(parser)
    if "research-swarm" not in subparsers.choices:
        subparsers.add_parser(
            "research-swarm",
            help="Run a parallel Ghost Hands browser research swarm to synthesize a Prior-Art Pyramid.",
        )


def _add_hands_subparser(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._add_hands_subparser``."""
    from . import cli_fastpath_cells as _cells

    return _cells._add_hands_subparser(*args, **kwargs)


class _HandsBootstrapAdapter:
    """Lazy Strangler-Fig proxy to ``cli_fastpath_cells._HandsBootstrapAdapter``."""

    def __new__(cls, *args: Any, **kwargs: Any) -> Any:
        from . import cli_fastpath_cells as _cells

        return _cells._HandsBootstrapAdapter(*args, **kwargs)


def _load_hands_bootstrap(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._load_hands_bootstrap``."""
    from . import cli_fastpath_cells as _cells

    return _cells._load_hands_bootstrap(*args, **kwargs)


def _parse_hands_status_fast_args(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._parse_hands_status_fast_args``."""
    from . import cli_fastpath_cells as _cells

    return _cells._parse_hands_status_fast_args(*args, **kwargs)


def _hands_is_policy_paused_or_blocked(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._hands_is_policy_paused_or_blocked``."""
    from . import cli_fastpath_cells as _cells

    return _cells._hands_is_policy_paused_or_blocked(*args, **kwargs)


def _hands_exit_code(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._hands_exit_code``."""
    from . import cli_fastpath_cells as _cells

    return _cells._hands_exit_code(*args, **kwargs)


_HANDS_STATUS_VALID_FLAGS: tuple[str, ...] = (
    "--repo",
    "--port",
    "--host",
    "--no-cache",
    "--no-cdp-probe",
    "--json",
    "-h",
    "--help",
)


def _probe_ghost_hands_cli_version(*args: Any, **kwargs: Any) -> Any:
    """Probe ``ghost-hands-cli --version`` lazily without crashing if absent."""
    from . import cli_fastpath_cells as _cells

    return _cells._probe_ghost_hands_cli_version(*args, **kwargs)


def _attach_version_metadata(*args: Any, **kwargs: Any) -> Any:
    """Return a shallow copy enriched with ``package_version`` and ``ghost_hands_cli_version``."""
    from . import cli_fastpath_cells as _cells

    return _cells._attach_version_metadata(*args, **kwargs)


def _collect_parser_flags(*args: Any, **kwargs: Any) -> Any:
    """Collect valid CLI flags from an ``argparse.ArgumentParser`` (optionally for a subcommand)."""
    from . import cli_fastpath_cells as _cells

    return _cells._collect_parser_flags(*args, **kwargs)


def _build_json_error_envelope(*args: Any, **kwargs: Any) -> Any:
    """Build a structured JSON error envelope for ``--json`` CLI failures."""
    from . import cli_fastpath_cells as _cells

    return _cells._build_json_error_envelope(*args, **kwargs)


def _handle_hands_status_fast(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._handle_hands_status_fast``."""
    from . import cli_fastpath_cells as _cells

    return _cells._handle_hands_status_fast(*args, **kwargs)


def _handle_hands(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._handle_hands``."""
    from . import cli_fastpath_cells as _cells

    return _cells._handle_hands(*args, **kwargs)


def _emit_json(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._emit_json``."""
    from . import cli_fastpath_cells as _cells

    return _cells._emit_json(*args, **kwargs)


def _load_json(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._load_json``."""
    from . import cli_fastpath_cells as _cells

    return _cells._load_json(*args, **kwargs)


def _count_json_or_jsonl(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._count_json_or_jsonl``."""
    from . import cli_fastpath_cells as _cells

    return _cells._count_json_or_jsonl(*args, **kwargs)


def _build_proposal_dict(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._build_proposal_dict``."""
    from . import cli_fastpath_cells as _cells

    return _cells._build_proposal_dict(*args, **kwargs)


def _handle_evolve(*args: Any, **kwargs: Any) -> Any:
    """Lazy wrapper for ``cli_fastpath_cells._handle_evolve``."""
    from . import cli_fastpath_cells as _cells

    return _cells._handle_evolve(*args, **kwargs)


def build_parser_full(*, get_cli_mod: Any) -> argparse.ArgumentParser:
    """Build the full argparse parser lazily via ``fractalpus_cli``."""
    parser = get_cli_mod().build_parser()
    _add_evolve_subparser(parser)
    _add_ci_local_subparser(parser)
    _add_elegance_subparser(parser)
    _add_hands_subparser(parser)
    _add_portals_subparser(parser)
    _add_research_swarm_subparser(parser)
    try:
        from fractalpus.commands.domain_router import enrich_domain_subparsers

        enrich_domain_subparsers(parser)
    except ImportError:
        pass
    return parser


def dispatch_lazy_cli(effective_argv: list[str], *, get_cli_mod: Any) -> int:
    """Dispatch remaining CLI commands lazily after version/help/native checks."""
    domain_resolved = False
    try:
        from fractalpus.commands.domain_router import (
            dispatch_stack_profile,
            enrich_domain_subparsers,
            format_root_help,
            is_root_help_request,
            maybe_emit_deprecation_hint,
            resolve_domain_argv,
        )
    except ImportError:
        dispatch_stack_profile = None
        enrich_domain_subparsers = None
        format_root_help = None
        is_root_help_request = None
        maybe_emit_deprecation_hint = None
        resolve_domain_argv = None

    if callable(is_root_help_request) and callable(format_root_help):
        is_help, show_all = is_root_help_request(effective_argv)
        if is_help:
            return _write_stdout_safe(format_root_help(show_all=show_all))

    if callable(resolve_domain_argv):
        effective_argv, legacy_hint = resolve_domain_argv(effective_argv)
        domain_resolved = True
        if callable(maybe_emit_deprecation_hint):
            maybe_emit_deprecation_hint(legacy_hint)

    head = effective_argv[0] if effective_argv else ""
    if head == "stack-profile" and callable(dispatch_stack_profile):
        return int(dispatch_stack_profile(effective_argv[1:]))

    if head == "status":
        parsed_status = _parse_status_fast_args(effective_argv[1:])
        if parsed_status is not None:
            return _handle_status_fast(*parsed_status)
    if head == "vitals":
        fast_vitals_rc = _dispatch_vitals_fast(effective_argv[1:])
        if fast_vitals_rc is not None:
            return int(fast_vitals_rc)
    if head == "bus":
        fast_bus_rc = _dispatch_bus_fast(effective_argv[1:])
        if fast_bus_rc is not None:
            return int(fast_bus_rc)
        from fractalpus.commands.bus_cmd import _dispatch_bus

        return int(_dispatch_bus(effective_argv[1:]))
    if head == "board":
        fast_board_rc = _dispatch_board_fast(effective_argv[1:])
        if fast_board_rc is not None:
            return int(fast_board_rc)
    if head in _DIRECT_CELL_FAST_MODULES:
        fast_cell_rc = _dispatch_command_cell_fast(
            _DIRECT_CELL_FAST_MODULES[head],
            effective_argv,
            enrich_domain_subparsers,
        )
        if fast_cell_rc is not None:
            return int(fast_cell_rc)
    if head == "gh-browser-farm":
        import argparse

        hands_root = argparse.ArgumentParser(prog="fractalpus")
        _add_hands_subparser(hands_root)
        args = hands_root.parse_args(["hands", "browser-farm", *effective_argv[1:]])
        return _handle_hands(args, get_cli_mod=get_cli_mod)
    if head in ("hands", "ghost-hands"):
        _fast_hands_subcmds = {
            "status",
            "desktop",
            "act",
            "windows",
            "capture",
            "browse",
            "attach",
            "policy",
            "browser-farm",
            "-h",
            "--help",
        }
        if len(effective_argv) == 1 or effective_argv[1] in _fast_hands_subcmds:
            if len(effective_argv) >= 2 and effective_argv[1] == "status":
                parsed_hands_status = _parse_hands_status_fast_args(effective_argv[2:])
                if parsed_hands_status is not None:
                    return _handle_hands_status_fast(*parsed_hands_status, get_cli_mod=get_cli_mod)
            import argparse

            hands_root = argparse.ArgumentParser(prog="fractalpus")
            _add_hands_subparser(hands_root)
            if callable(enrich_domain_subparsers):
                enrich_domain_subparsers(hands_root)
            parse_argv = ["hands", *effective_argv[1:]] if head == "ghost-hands" else effective_argv
            want_json = "--json" in parse_argv and not any(t in ("-h", "--help") for t in parse_argv)
            try:
                args = hands_root.parse_args(parse_argv)
            except SystemExit as exc:
                code = int(exc.code) if isinstance(exc.code, int) else (0 if not exc.code else 2)
                if want_json and code != 0:
                    import json

                    sub_name = parse_argv[1] if len(parse_argv) >= 2 and not parse_argv[1].startswith("-") else ""
                    valid_flags = _collect_parser_flags(hands_root, sub_name)
                    print(
                        json.dumps(
                            _build_json_error_envelope(
                                "invalid_arguments",
                                hint=(
                                    f"Check flags for 'fractalpus hands {sub_name}'. "
                                    "Run 'fractalpus hands --help' for valid subcommands and flags."
                                ).strip(),
                                valid_flags=valid_flags,
                                message="Invalid or missing arguments for hands command.",
                            ),
                            indent=2,
                        )
                    )
                    return code
                raise
            return _handle_hands(args, get_cli_mod=get_cli_mod)
        elif "--json" in effective_argv and not any(t in ("-h", "--help") for t in effective_argv):
            import json

            print(
                json.dumps(
                    _build_json_error_envelope(
                        "unknown_hands_command",
                        hint=(
                            "Run 'fractalpus hands --help' to list valid subcommands: "
                            + ", ".join(sorted(c for c in _fast_hands_subcmds if not c.startswith("-")))
                        ),
                        valid_flags=("-h", "--help", "--json"),
                        message=f"Unknown hands subcommand: {effective_argv[1]}",
                    ),
                    indent=2,
                )
            )
            return 2
    if head == "doctor":
        import argparse

        from fractalpus.commands.doctor_cmd import (
            register_parser as _register_doctor_parser,
        )

        doc_root = argparse.ArgumentParser(prog="fractalpus")
        doc_sub = doc_root.add_subparsers(dest="command")
        _register_doctor_parser(doc_sub)
        if callable(enrich_domain_subparsers):
            enrich_domain_subparsers(doc_root)
        args = doc_root.parse_args(effective_argv)
        return int(args.func(args))
    if head == "capabilities":
        import argparse

        from fractalpus.commands.cli_cells.doctor_caps_cell import (
            register_parser as _register_caps_parser,
        )

        caps_root = argparse.ArgumentParser(prog="fractalpus")
        caps_sub = caps_root.add_subparsers(dest="command")
        _register_caps_parser(caps_sub)
        if callable(enrich_domain_subparsers):
            enrich_domain_subparsers(caps_root)
        args = caps_root.parse_args(effective_argv)
        return int(args.func(args))
    if head == "doctrine":
        import argparse

        from fractalpus.commands.doctrine_cmd import (
            register_parser as _register_doctrine_parser,
        )

        doctrine_root = argparse.ArgumentParser(prog="fractalpus")
        doctrine_sub = doctrine_root.add_subparsers(dest="command")
        _register_doctrine_parser(doctrine_sub)
        if callable(enrich_domain_subparsers):
            enrich_domain_subparsers(doctrine_root)
        args = doctrine_root.parse_args(effective_argv)
        return int(args.func(args))
    if head == "evolve":
        import argparse

        evolve_root = argparse.ArgumentParser(prog="fractalpus")
        _add_evolve_subparser(evolve_root)
        if callable(enrich_domain_subparsers):
            enrich_domain_subparsers(evolve_root)
        args = evolve_root.parse_args(effective_argv)
        return _handle_evolve(args)
    if head == "ci-local":
        from fractalpus import ci_local

        return int(ci_local.main(effective_argv[1:]))
    if head == "git-status":
        from fractalpus import git_fast_status

        return int(git_fast_status.main(effective_argv[1:]))
    if head == "elegance":
        from fractalpus import elegance_gate

        return int(elegance_gate.main(effective_argv[1:]))
    if head == "exorcise":
        from fractalpus import exorcist

        return int(exorcist.main(effective_argv[1:]))
    if head == "portals":
        import importlib

        portal_composer = importlib.import_module("fractalpus.portal_composer")
        return int(portal_composer.main(effective_argv[1:]))
    if head == "research-swarm":
        from fractalpus import research_swarm

        return int(research_swarm.main(effective_argv[1:]))
    if head == "capsules":
        import argparse

        from .invention_synthesizer import CapsuleArchive

        cap_parser = argparse.ArgumentParser(prog="fractalpus capsules")
        cap_parser.add_argument("--store-dir", default=".ops/capsules")
        cap_parser.add_argument("--repo-id", default="Fractalpus")
        args = cap_parser.parse_args(effective_argv[1:])
        archive = CapsuleArchive(args.store_dir, args.repo_id)
        for cap in archive.list_capsules():
            print(f"{cap.capsule_id} {cap.name} {cap.sha256[:12]}")
        return 0

    if head and not head.startswith("-"):
        from fractalpus.commands import dispatch_passthrough, scan_command_manifest

        matched_stem = scan_command_manifest().get(head)
        if matched_stem is not None:
            fast_cell_rc = _dispatch_command_cell_fast(
                f"fractalpus.commands.{matched_stem}",
                effective_argv,
                enrich_domain_subparsers,
            )
            if fast_cell_rc is not None:
                return int(fast_cell_rc)
            passthrough_rc = dispatch_passthrough(head, effective_argv[1:])
            if passthrough_rc is not None:
                return int(passthrough_rc)

    cli_mod = get_cli_mod()
    if domain_resolved:
        try:
            return int(cli_mod.main(effective_argv, _domain_resolved=True))
        except TypeError:
            return int(cli_mod.main(effective_argv))
    return int(cli_mod.main(effective_argv))


_FASTPATH_EXPORTED_ATTRS: frozenset[str] = frozenset(
    {
        "_parse_status_fast_args",
        "_fast_deep_merge",
        "_fast_read_json_dict",
        "_fast_is_junction",
        "_fast_detect_install_mode",
        "_fast_read_link_target",
        "_fast_get_plugin_version",
        "_fast_resolve_role_overrides",
        "_fast_detect_legacy_plugins",
        "_handle_status_fast",
        "_add_evolve_subparser",
        "_add_ci_local_subparser",
        "_add_elegance_subparser",
        "_add_exorcise_subparser",
        "_add_portals_subparser",
        "_add_research_swarm_subparser",
        "_add_hands_subparser",
        "_load_hands_bootstrap",
        "_parse_hands_status_fast_args",
        "_hands_is_policy_paused_or_blocked",
        "_hands_exit_code",
        "_handle_hands_status_fast",
        "_handle_hands",
        "_to_jsonable",
        "_emit_json",
        "_load_json",
        "_count_json_or_jsonl",
        "_build_proposal_dict",
        "_handle_evolve",
        "_dispatch_bus_fast",
        "_normalize_fast_exit_code",
        "_dispatch_board_fast",
        "_dispatch_vitals_fast",
        "_DIRECT_CELL_FAST_MODULES",
        "_dispatch_command_cell_fast",
    }
)


def resolve_fastpath_attr(name: str) -> Any:
    """Resolve backward-compatible ``fractalpus.cli`` helper attributes lazily."""
    if name in _FASTPATH_EXPORTED_ATTRS:
        return globals()[name]
    raise AttributeError(name)
