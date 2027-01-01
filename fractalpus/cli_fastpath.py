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


def _has_plugin_markers(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "fractalpus.config.json")) or os.path.isdir(
        os.path.join(path, "pcp")
    )


def _has_full_plugin_markers(path: str) -> bool:
    return os.path.isfile(os.path.join(path, "fractalpus.config.json")) and os.path.isdir(
        os.path.join(path, "scripts")
    )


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


def _parse_status_fast_args(rest: list[str]) -> tuple[str | None, str | None, bool] | None:
    """Parse ``fractalpus status`` flags without importing ``argparse``."""
    repo_arg: str | None = None
    plugins_dir_arg: str | None = None
    as_json = False
    i = 0
    n = len(rest)
    while i < n:
        tok = rest[i]
        if tok == "--json":
            as_json = True
            i += 1
        elif tok == "--repo":
            if i + 1 >= n:
                return None
            repo_arg = rest[i + 1]
            i += 2
        elif tok.startswith("--repo="):
            repo_arg = tok[len("--repo=") :]
            i += 1
        elif tok == "--plugins-dir":
            if i + 1 >= n:
                return None
            plugins_dir_arg = rest[i + 1]
            i += 2
        elif tok.startswith("--plugins-dir="):
            plugins_dir_arg = tok[len("--plugins-dir=") :]
            i += 1
        else:
            return None
    return (repo_arg, plugins_dir_arg, as_json)


def _fast_deep_merge(base: dict[str, Any], override: dict[str, Any]) -> dict[str, Any]:
    out = dict(base)
    for k, v in override.items():
        if isinstance(v, dict) and isinstance(out.get(k), dict):
            out[k] = _fast_deep_merge(out[k], v)
        else:
            out[k] = v
    return out


def _fast_read_json_dict(path: Path) -> dict[str, Any] | None:
    import json

    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
    except (OSError, ValueError):
        return None
    return data if isinstance(data, dict) else None


def _fast_is_junction(path: Path) -> bool:
    import stat

    if hasattr(os.path, "isjunction"):
        try:
            if os.path.isjunction(path):
                return True
        except OSError:
            pass
    if os.name != "nt":
        return False
    try:
        st = os.lstat(path)
    except OSError:
        return False
    file_attrs = getattr(st, "st_file_attributes", 0)
    reparse_flag = getattr(stat, "FILE_ATTRIBUTE_REPARSE_POINT", 0x0400)
    if not (file_attrs & reparse_flag):
        return False
    reparse_tag = getattr(st, "st_reparse_tag", None)
    mount_point_tag = getattr(stat, "IO_REPARSE_TAG_MOUNT_POINT", 0xA0000003)
    if reparse_tag is not None:
        return reparse_tag == mount_point_tag
    if stat.S_ISLNK(st.st_mode):
        return False
    try:
        os.readlink(path)
        return True
    except OSError:
        return False


def _fast_detect_install_mode(path: Path) -> str:
    if _fast_is_junction(path):
        return "junction"
    if path.is_symlink():
        return "symlink"
    if path.exists():
        return "copy"
    return "not_installed"


def _fast_read_link_target(path: Path) -> str | None:
    try:
        raw = os.readlink(path)
    except OSError:
        return None
    if os.name == "nt":
        if raw.startswith("\\\\?\\UNC\\"):
            return "\\\\" + raw[len("\\\\?\\UNC\\") :]
        if raw.startswith("\\\\?\\"):
            return raw[len("\\\\?\\") :]
    return raw


def _fast_get_plugin_version(plugin_root: Path) -> str:
    return resolve_version_fast(str(plugin_root))


def _fast_resolve_role_overrides(plugin_root: Path, repo_dir: Path) -> dict[str, str]:
    from pathlib import Path

    cfg: dict[str, Any] = _fast_read_json_dict(plugin_root / "fractalpus.config.json") or {}
    home = Path.home()
    user_env = os.environ.get("FRACTALPUS_USER_CONFIG", "").strip()
    if user_env:
        user_paths = [Path(user_env).expanduser()]
    else:
        xdg_env = os.environ.get("XDG_CONFIG_HOME", "").strip()
        if xdg_env:
            user_paths = [
                Path(xdg_env) / "fractalpus" / "config.json",
                home / ".fractalpus" / "config.json",
            ]
        else:
            user_paths = [
                home / ".config" / "fractalpus" / "config.json",
                home / ".fractalpus" / "config.json",
            ]
    for p in user_paths:
        if p.is_file():
            loaded = _fast_read_json_dict(p)
            if loaded:
                cfg = _fast_deep_merge(cfg, loaded)
    for rel in (".ops/ORG_CONFIG.json", ".ops/fractalpus.json", ".ops/fractalpus.local.json"):
        p = repo_dir / rel
        if p.is_file():
            loaded = _fast_read_json_dict(p)
            if loaded:
                cfg = _fast_deep_merge(cfg, loaded)
    explicit_env = os.environ.get("FRACTALPUS_CONFIG", "").strip()
    if explicit_env:
        p = Path(explicit_env).expanduser()
        if p.is_file():
            loaded = _fast_read_json_dict(p)
            if loaded:
                cfg = _fast_deep_merge(cfg, loaded)

    raw_models = cfg.get("models")
    if not isinstance(raw_models, dict):
        return {}
    raw_overrides = raw_models.get("role_overrides")
    if not isinstance(raw_overrides, dict):
        return {}
    aliases = raw_models.get("aliases") if isinstance(raw_models.get("aliases"), dict) else {}
    effective_models = {
        k: v.strip()
        for k, v in raw_models.items()
        if isinstance(k, str) and isinstance(v, str)
    }
    if not effective_models.get("l3", "").strip():
        fb = (effective_models.get("worker") or effective_models.get("l2") or "").strip()
        if fb:
            effective_models["l3"] = fb
    if not effective_models.get("l3_subagent", "").strip():
        fb = (
            effective_models.get("subagent")
            or effective_models.get("worker")
            or effective_models.get("l3")
            or ""
        ).strip()
        if fb:
            effective_models["l3_subagent"] = fb

    def _apply_alias(model_id: str) -> str:
        val = aliases.get(model_id)
        if isinstance(val, str) and val.strip():
            return val.strip()
        return model_id

    tier_keys = ("l0", "l1", "l2", "l3", "l3_subagent", "worker", "subagent", "peer_sniper")
    resolved: dict[str, str] = {}
    for role, target in raw_overrides.items():
        if not isinstance(role, str) or not isinstance(target, str):
            continue
        role_clean = role.strip()
        target_clean = target.strip()
        if not role_clean or not target_clean:
            continue
        target_lower = target_clean.lower()
        if target_lower in tier_keys:
            tier_val = effective_models.get(target_lower, "").strip()
            resolved[role_clean] = _apply_alias(tier_val) if tier_val else target_clean
        else:
            resolved[role_clean] = _apply_alias(target_clean)
    return resolved


def _fast_detect_legacy_plugins(plugins_dir: Path) -> list[dict[str, Any]]:
    import json

    found: list[dict[str, Any]] = []
    if not plugins_dir.is_dir():
        return found
    manifest_relpaths = (
        ("plugin.json",),
        (".claude-plugin", "plugin.json"),
        (".codex-plugin", "plugin.json"),
    )
    entries = sorted(plugins_dir.iterdir(), key=lambda p: p.name.lower())
    for entry in entries:
        if entry.name.lower() == "fractalpus" or entry.name.startswith((".", "~-")):
            continue
        if not (entry.is_dir() or entry.is_symlink() or _fast_is_junction(entry)):
            continue
        meta = _fast_read_json_dict(entry / "plugin.json")
        plugin_name = str(meta.get("name") or "").strip() if meta else ""
        display_name = str(meta.get("displayName") or "").strip() if meta else ""
        plugin_version = (
            str(meta.get("version") or "").strip()
            if meta and meta.get("version") is not None
            else None
        )
        reasons: list[str] = []
        if "megaultraswarm" in entry.name.lower():
            reasons.append("legacy directory name matches 'megaultraswarm'")
        if "megaultraswarm" in plugin_name.lower():
            reasons.append("plugin.json name mentions 'megaultraswarm'")
        if "megaultraswarm" in display_name.lower():
            reasons.append("plugin.json displayName mentions 'megaultraswarm'")
        if plugin_name.lower() == "fractalpus":
            reasons.append("duplicates plugin.json name 'fractalpus'")
        if reasons:
            found.append(
                {
                    "name": entry.name,
                    "path": str(entry),
                    "plugin_name": plugin_name or None,
                    "version": plugin_version,
                    "install_mode": _fast_detect_install_mode(entry),
                    "reason": "; ".join(reasons),
                }
            )
    for entry in entries:
        if entry.name.lower() == "fractalpus" or entry.name.startswith((".", "~-")):
            continue
        if not (entry.is_dir() or entry.is_symlink() or _fast_is_junction(entry)):
            continue
        for rel_parts in manifest_relpaths:
            manifest_path = entry.joinpath(*rel_parts)
            if not (manifest_path.is_file() or manifest_path.is_symlink()):
                continue
            try:
                raw = manifest_path.read_text(encoding="utf-8")
            except (OSError, UnicodeDecodeError) as exc:
                found.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "manifest_path": str(manifest_path),
                        "plugin_name": None,
                        "version": None,
                        "install_mode": _fast_detect_install_mode(entry),
                        "reason": f"unreadable plugin.json ({manifest_path}): {exc}",
                        "corrupt": True,
                    }
                )
                continue
            try:
                data = json.loads(raw)
            except json.JSONDecodeError as exc:
                found.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "manifest_path": str(manifest_path),
                        "plugin_name": None,
                        "version": None,
                        "install_mode": _fast_detect_install_mode(entry),
                        "reason": f"malformed JSON in {manifest_path}: {exc}",
                        "corrupt": True,
                    }
                )
                continue
            if not isinstance(data, dict):
                found.append(
                    {
                        "name": entry.name,
                        "path": str(entry),
                        "manifest_path": str(manifest_path),
                        "plugin_name": None,
                        "version": None,
                        "install_mode": _fast_detect_install_mode(entry),
                        "reason": (
                            f"invalid plugin.json root (expected object, got {type(data).__name__}) "
                            f"in {manifest_path}"
                        ),
                        "corrupt": True,
                    }
                )
    return found


def _handle_status_fast(
    repo_arg: str | None,
    plugins_dir_arg: str | None,
    as_json: bool,
) -> int:
    import json
    from pathlib import Path

    if not as_json and not plugins_dir_arg:
        from fractalpus.mission_control.tui import run_snapshot

        repo_dir = Path(repo_arg).expanduser().resolve() if repo_arg else Path.cwd().resolve()
        return int(run_snapshot(repo_dir))

    from ._paths import get_plugin_root
    from .status_reader import format_dad, read_status

    repo_dir = Path(repo_arg).expanduser().resolve() if repo_arg else Path.cwd().resolve()
    plugins_dir = (
        Path(plugins_dir_arg).expanduser().resolve()
        if plugins_dir_arg
        else (Path.home() / ".gemini" / "config" / "plugins")
    )
    plugin_root = get_plugin_root().resolve()
    upstream_version = _fast_get_plugin_version(plugin_root)
    installed_path = plugins_dir / "fractalpus"
    install_mode = _fast_detect_install_mode(installed_path)
    install_target = (
        _fast_read_link_target(installed_path)
        if install_mode in ("junction", "symlink")
        else None
    )
    installed_meta = (
        _fast_read_json_dict(installed_path / "plugin.json")
        if install_mode != "not_installed"
        else None
    )
    raw_iv = installed_meta.get("version") if installed_meta else None
    installed_version = raw_iv.strip() if isinstance(raw_iv, str) and raw_iv.strip() else None

    up_to_date = False
    if install_mode in ("junction", "symlink") and install_target:
        target_path = Path(install_target)
        if not target_path.is_absolute():
            target_path = installed_path.parent / target_path
        try:
            same = os.path.normcase(os.path.normpath(str(target_path.resolve()))) == os.path.normcase(
                os.path.normpath(str(plugin_root.resolve()))
            )
        except OSError:
            same = False
        up_to_date = same or (installed_version is not None and installed_version == upstream_version)
    elif install_mode == "copy":
        up_to_date = installed_version is not None and installed_version == upstream_version

    repo_cfg_path: Path | None = None
    for rel in (".ops/fractalpus.json", ".ops/ORG_CONFIG.json"):
        cand = repo_dir / rel
        if cand.is_file():
            repo_cfg_path = cand
            break
    repo_schema_version: str | None = None
    if repo_cfg_path is not None:
        rcfg = _fast_read_json_dict(repo_cfg_path)
        if rcfg is not None:
            raw_sv = rcfg.get("schema_version")
            if raw_sv is not None and str(raw_sv).strip():
                repo_schema_version = str(raw_sv).strip()

    has_legacy_org_config = (repo_dir / ".ops" / "ORG_CONFIG.json").is_file()
    has_local_override = (repo_dir / ".ops" / "fractalpus.local.json").is_file()
    legacy_plugins = _fast_detect_legacy_plugins(plugins_dir)
    role_overrides = _fast_resolve_role_overrides(plugin_root, repo_dir)
    v3_status = read_status(repo_dir)

    info: dict[str, Any] = {
        "plugin_root": str(plugin_root),
        "upstream_version": upstream_version,
        "installed_path": str(installed_path),
        "install_mode": install_mode,
        "install_target": install_target,
        "installed_version": installed_version,
        "up_to_date": up_to_date,
        "role_overrides": role_overrides,
        "repo": {
            "path": str(repo_dir),
            "repo_config_path": str(repo_cfg_path) if repo_cfg_path else None,
            "repo_schema_version": repo_schema_version,
            "has_legacy_org_config": has_legacy_org_config,
            "has_local_override": has_local_override,
        },
        "legacy_plugins": legacy_plugins,
        "status_reader": v3_status,
        "read_ms": v3_status.get("read_ms"),
        "schema_version": v3_status.get("schema_version"),
    }
    if as_json:
        print(json.dumps(info, indent=2))
        return 0

    print(format_dad(v3_status))
    print("Fractalpus Status:")
    print(f"  plugin_root       : {info['plugin_root']}")
    print(f"  upstream_version  : {info['upstream_version']}")
    print(f"  installed_path    : {info['installed_path']}")
    print(f"  install_mode      : {info['install_mode']}")
    if info["install_target"]:
        print(f"  install_target    : {info['install_target']}")
    print(f"  installed_version : {info['installed_version'] or '(none)'}")
    print(f"  up_to_date        : {'yes' if info['up_to_date'] else 'no'}")
    repo = info["repo"]
    print("Repo:")
    print(f"  path              : {repo['path']}")
    print(f"  config_path       : {repo['repo_config_path'] or '(none)'}")
    print(f"  schema_version    : {repo['repo_schema_version'] or '(unspecified)'}")
    print(f"  legacy_org_config : {'yes' if repo['has_legacy_org_config'] else 'no'}")
    print(f"  local_override    : {'yes' if repo['has_local_override'] else 'no'}")
    if legacy_plugins:
        print(f"Legacy / Conflicting Plugins ({len(legacy_plugins)}):")
        for item in legacy_plugins:
            print(f"  - {item['name']} ({item['install_mode']}) - {item['reason']}")
    else:
        print("Legacy / Conflicting Plugins: (none)")
    if role_overrides:
        print("Role overrides:")
        for role, model in role_overrides.items():
            print(f"  {role:18s}-> {model}")
    else:
        print("Role overrides: (none)")
    return 0


def _normalize_fast_exit_code(code: Any) -> int:
    if code is None:
        return 0
    if isinstance(code, bool):
        return 0 if code else 1
    if isinstance(code, int):
        return code
    return 1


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


def _add_evolve_subparser(parser: argparse.ArgumentParser) -> None:
    subparsers = _ensure_subparsers(parser)
    if "evolve" in subparsers.choices:
        return

    evolve_parser = subparsers.add_parser(
        "evolve",
        help="Governed self-evolution (propose, shadow-run, prune, status).",
    )
    evolve_sub = evolve_parser.add_subparsers(dest="evolve_command", required=True)

    p_propose = evolve_sub.add_parser("propose", help="Validate and optionally persist a mutation proposal.")
    p_propose.add_argument("--proposal-file", default=None)
    p_propose.add_argument("--proposal-id", default=None)
    p_propose.add_argument("--target-surface", default=None)
    p_propose.add_argument("--reason", default=None)
    p_propose.add_argument("--expiry-utc", default=None)
    p_propose.add_argument("--max-waves", type=int, default=None)
    p_propose.add_argument("--patch-json", default=None)
    p_propose.add_argument("--rollback-pointer", default=None)
    p_propose.add_argument("--risk-tier", default=None)
    p_propose.add_argument("--created-utc", default=None)
    p_propose.add_argument("--created-wave", type=int, default=0)
    p_propose.add_argument("--tokens-delta", type=int, default=0)
    p_propose.add_argument("--state-dir", default=None)
    p_propose.add_argument("--dry-run", action="store_true")
    p_propose.add_argument("--json", action="store_true")

    p_shadow = evolve_sub.add_parser("shadow-run", help="Run a paired shadow trial for a mutation proposal.")
    p_shadow.add_argument("--proposal-file", required=True)
    p_shadow.add_argument("--outcomes-file", required=True)
    p_shadow.add_argument("--splits-file", default=None)
    p_shadow.add_argument("--manifest-file", default=None)
    p_shadow.add_argument(
        "--receipt",
        default=None,
        help="Path to verified EvaluationReceipt JSON file required for live promotion.",
    )
    p_shadow.add_argument(
        "--holdout-receipt",
        type=str,
        default=None,
        help="Path to verified HoldoutGateReceipt JSON for live promotion.",
    )
    p_shadow.add_argument(
        "--current-wave",
        type=int,
        default=None,
        help="Authoritative current wave number for wave-expiry checks.",
    )
    p_shadow.add_argument("--alpha", type=float, default=0.05)
    p_shadow.add_argument("--p1", type=float, default=0.75)
    p_shadow.add_argument("--state-dir", default=None)
    p_shadow.add_argument("--dry-run", action="store_true")
    p_shadow.add_argument("--json", action="store_true")

    p_prune = evolve_sub.add_parser("prune", help="Prune expired or dominated active rules.")
    p_prune.add_argument("--rules-file", default=None)
    p_prune.add_argument("--rule-evals-file", default=None)
    p_prune.add_argument("--full-loss", type=float, default=0.0)
    p_prune.add_argument("--lambda-tokens", type=float, default=0.001)
    p_prune.add_argument("--current-wave", type=int, default=0)
    p_prune.add_argument("--now-utc", default=None)
    p_prune.add_argument("--protected-rule-id", action="append", default=[])
    p_prune.add_argument("--state-dir", default=None)
    p_prune.add_argument("--dry-run", action="store_true")
    p_prune.add_argument("--json", action="store_true")

    p_status = evolve_sub.add_parser("status", help="Read-only status summary of self-evolution state.")
    p_status.add_argument("--state-dir", default=None)
    p_status.add_argument("--current-wave", type=int, default=0)
    p_status.add_argument("--now-utc", default=None)
    p_status.add_argument("--dry-run", action="store_true")
    p_status.add_argument("--json", action="store_true")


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


def _add_hands_subparser(parser: argparse.ArgumentParser) -> None:
    subparsers = _ensure_subparsers(parser)
    if "hands" in subparsers.choices:
        return
    tier_choices = ["isolated_hdesk", "watchable_os_desktop", "watchable_vd", "foreground_copilot"]
    hands_parser = subparsers.add_parser(
        "hands",
        help=(
            "Universal Ghost Hands actuation: ANY native OS desktop app/GUI "
            "(mouse+keyboard across Isolated HDESKs, Virtual Desktops 2..N, Co-Pilot) "
            "+ parallel real browsers."
        ),
    )
    hands_sub = hands_parser.add_subparsers(dest="hands_command", required=True)

    p_status = hands_sub.add_parser("status", help="Probe Universal Desktop and browser readiness.")
    p_status.add_argument("--repo", default=".")
    p_status.add_argument("--port", type=int, default=9222)
    p_status.add_argument("--host", default="127.0.0.1")
    p_status.add_argument("--no-cache", action="store_true")
    p_status.add_argument("--no-cdp-probe", action="store_true")
    p_status.add_argument("--json", action="store_true")

    p_desktop = hands_sub.add_parser("desktop", help="Actuate native OS desktop app/GUI/canvas/IDE.")
    p_desktop.add_argument("--app", required=True)
    p_desktop.add_argument("--action", action="append", default=[])
    p_desktop.add_argument("--tier", choices=tier_choices, default="isolated_hdesk")
    p_desktop.add_argument("--copilot-armed", action="store_true")
    p_desktop.add_argument("--dry-run", action="store_true")
    p_desktop.add_argument("--repo", default=".")
    p_desktop.add_argument("--json", action="store_true")

    p_act = hands_sub.add_parser("act", help="Execute a universal goal across desktop and/or browser.")
    p_act.add_argument("--goal", required=True)
    p_act.add_argument("--surface", choices=["auto", "desktop", "browser"], default="auto")
    p_act.add_argument("--app", default="")
    p_act.add_argument("--urls", nargs="+", default=None)
    p_act.add_argument("--tier", choices=tier_choices, default="isolated_hdesk")
    p_act.add_argument("--mode", choices=["auto", "attach", "swarm"], default="auto")
    p_act.add_argument("--max-tabs", type=int, default=16)
    p_act.add_argument("--copilot-armed", action="store_true")
    p_act.add_argument("--dry-run", action="store_true")
    p_act.add_argument("--repo", default=".")
    p_act.add_argument("--json", action="store_true")

    p_windows = hands_sub.add_parser("windows", help="Discover open native OS desktop windows.")
    p_windows.add_argument("--tier", choices=tier_choices, default="isolated_hdesk")
    p_windows.add_argument("--query", default="")
    p_windows.add_argument("--repo", default=".")
    p_windows.add_argument("--json", action="store_true")

    p_capture = hands_sub.add_parser("capture", help="Capture a native OS desktop window or surface.")
    p_capture.add_argument("--app", default="")
    p_capture.add_argument("--hwnd", default="")
    p_capture.add_argument("--tier", choices=tier_choices, default="isolated_hdesk")
    p_capture.add_argument("--out", default="")
    p_capture.add_argument("--repo", default=".")
    p_capture.add_argument("--json", action="store_true")

    p_browse = hands_sub.add_parser("browse", help="Drive hyper-parallel real browser tabs.")
    p_browse.add_argument("--urls", nargs="+", default=None)
    p_browse.add_argument("--query", default="")
    p_browse.add_argument("--max-tabs", type=int, default=16)
    p_browse.add_argument("--mode", choices=["auto", "attach", "swarm"], default="auto")
    p_browse.add_argument("--dry-run", action="store_true")
    p_browse.add_argument("--repo", default=".")
    p_browse.add_argument("--json", action="store_true")

    p_attach = hands_sub.add_parser("attach", help="Probe or guide live Chrome/Edge CDP browser attachment.")
    p_attach.add_argument("--port", type=int, default=9222)
    p_attach.add_argument("--host", default="127.0.0.1")
    p_attach.add_argument("--repo", default=".")
    p_attach.add_argument("--json", action="store_true")

    p_policy = hands_sub.add_parser("policy", help="Evaluate universal Ghost Hands Tier A/B policy.")
    p_policy.add_argument("--action", required=True)
    p_policy.add_argument("--target", default="")
    p_policy.add_argument("--surface", choices=["universal", "desktop", "browser"], default="universal")
    p_policy.add_argument("--tier", choices=tier_choices, default="isolated_hdesk")
    p_policy.add_argument("--copilot-armed", action="store_true")
    p_policy.add_argument("--repo", default=".")
    p_policy.add_argument("--json", action="store_true")

    p_browser_farm = hands_sub.add_parser("browser-farm", help="Inspect Ghost Hands BrowserFarm status.")
    p_browser_farm.add_argument("--repo", default=".")
    p_browser_farm.add_argument("--json", action="store_true")


class _HandsBootstrapAdapter:
    """Adapter bridging cli_fastpath hands commands to the core ghost_hands_tools bootstrap."""

    def __init__(self, core: Any) -> None:
        self._core = core

    def probe_ghost_hands_readiness(
        self,
        repo_root: str | Any,
        *,
        use_cache: bool = True,
        cdp_host: str = "127.0.0.1",
        cdp_port: int = 9222,
        probe_cdp_socket: bool = True,
        write_cache: bool = True,
    ) -> dict[str, Any]:
        return self._core.probe_ghost_hands_readiness(
            repo_root,
            use_cache=use_cache,
            cdp_host=cdp_host,
            cdp_port=cdp_port,
            probe_cdp_socket=probe_cdp_socket,
            write_cache=write_cache,
        )

    def evaluate_hands_policy(
        self,
        action: str,
        target: str = "",
        *,
        surface: str = "universal",
        desktop_tier: str = "isolated_hdesk",
        arm_foreground_copilot: bool = False,
        repo_root: Any = None,
        context: dict[str, Any] | None = None,
    ) -> dict[str, Any]:
        copilot = bool(arm_foreground_copilot or (isinstance(context, dict) and context.get("copilot_armed")))
        return self._core.evaluate_hands_policy(
            action,
            target,
            surface=surface,
            desktop_tier=desktop_tier,
            arm_foreground_copilot=copilot,
            repo_root=repo_root,
        )

    def dispatch_hands_act(
        self,
        *,
        goal: str,
        surface: str = "auto",
        app: str = "",
        urls: list[str] | None = None,
        desktop_tier: str = "isolated_hdesk",
        mode: str = "auto_dual",
        max_tabs: int | None = None,
        repo_root: Any = None,
        dry_run: bool = False,
        copilot_armed: bool = False,
    ) -> dict[str, Any]:
        _ = max_tabs
        return self._core.dispatch_hands_act(
            goal=goal,
            surface=surface,
            app=app,
            urls=urls,
            desktop_tier=desktop_tier,
            mode=mode,
            repo_root=repo_root,
            dry_run=dry_run,
            copilot_armed=copilot_armed,
        )

    def discover_desktop_windows(
        self,
        repo_root: str | Any,
        *,
        desktop_tier: str = "isolated_hdesk",
        query: str = "",
    ) -> dict[str, Any]:
        return self._core.discover_desktop_windows(
            repo_root,
            desktop_tier=desktop_tier,
            query=query,
        )

    def capture_desktop_surface(
        self,
        repo_root: str | Any,
        *,
        app: str = "",
        hwnd: str = "",
        desktop_tier: str = "isolated_hdesk",
        out_path: str = "",
    ) -> dict[str, Any]:
        return self._core.capture_desktop_surface(
            repo_root,
            app=app,
            hwnd=hwnd,
            desktop_tier=desktop_tier,
            out_path=out_path,
        )

    def dispatch_hands_desktop(
        self,
        *,
        app: str,
        actions: list[str] | None = None,
        desktop_tier: str = "isolated_hdesk",
        repo_root: Any = None,
        dry_run: bool = False,
        copilot_armed: bool = False,
        **kwargs: Any,
    ) -> dict[str, Any]:
        return self._core.dispatch_hands_desktop(
            app=app,
            actions=list(actions or []),
            desktop_tier=desktop_tier,
            repo_root=repo_root,
            dry_run=dry_run,
            copilot_armed=copilot_armed,
            **kwargs,
        )

    def dispatch_hands_browse(
        self,
        *,
        urls: list[str] | None = None,
        query: str = "",
        max_tabs: int = 16,
        mode: str = "auto",
        repo_root: Any = ".",
        dry_run: bool = False,
    ) -> dict[str, Any]:
        return self.dispatch_hands_act(
            goal=query or "browse",
            surface="browser",
            urls=urls,
            mode=mode,
            max_tabs=max_tabs,
            repo_root=repo_root,
            dry_run=dry_run,
        )

    def dispatch_hands_attach(
        self,
        *,
        port: int = 9222,
        host: str = "127.0.0.1",
        repo_root: Any = ".",
    ) -> dict[str, Any]:
        readiness = self.probe_ghost_hands_readiness(
            repo_root=repo_root,
            use_cache=False,
            cdp_host=host,
            cdp_port=port,
            probe_cdp_socket=True,
        )
        browser = readiness.get("browser", {}) if isinstance(readiness, dict) else {}
        cdp_live = bool(browser.get("cdp_live", False))
        return {
            "ok": True,
            "cdp_live": cdp_live,
            "cdp_host": host,
            "cdp_port": port,
            "cdp_endpoint": browser.get("cdp_endpoint", f"http://{host}:{port}"),
            "mode": "attached" if cdp_live else "probe_only",
        }


def _load_hands_bootstrap(get_cli_mod: Any = None) -> Any:
    try:
        from fractalpus.mcp_server.ghost_hands_tools import _lazy_bootstrap

        core = _lazy_bootstrap()
        if core is not None and callable(getattr(core, "probe_ghost_hands_readiness", None)):
            return _HandsBootstrapAdapter(core)
    except (ImportError, OSError, RuntimeError, AttributeError):
        core = None
    try:
        from fractalpus.ghost_hands import orchestrator

        if callable(getattr(orchestrator, "probe_ghost_hands_readiness", None)):
            return orchestrator
    except (ImportError, OSError, RuntimeError, AttributeError):
        orchestrator = None
    if callable(get_cli_mod):
        try:
            cli_mod = get_cli_mod()
            loader = getattr(cli_mod, "_load_autonomic_bootstrap", None)
            return loader() if callable(loader) else None
        except (AttributeError, ImportError, OSError, RuntimeError):
            return None
    return None


def _parse_hands_status_fast_args(
    rest: list[str],
) -> tuple[str, int, str, bool, bool, bool] | None:
    repo_arg = "."
    port = 9222
    host = "127.0.0.1"
    no_cache = False
    no_cdp_probe = False
    as_json = False
    i = 0
    n = len(rest)
    while i < n:
        tok = rest[i]
        if tok in ("-h", "--help"):
            return None
        if tok == "--no-cache":
            no_cache = True
            i += 1
        elif tok == "--no-cdp-probe":
            no_cdp_probe = True
            i += 1
        elif tok == "--json":
            as_json = True
            i += 1
        elif tok == "--repo":
            if i + 1 >= n:
                return None
            repo_arg = rest[i + 1]
            i += 2
        elif tok.startswith("--repo="):
            repo_arg = tok[len("--repo=") :]
            i += 1
        elif tok == "--host":
            if i + 1 >= n:
                return None
            host = rest[i + 1]
            i += 2
        elif tok.startswith("--host="):
            host = tok[len("--host=") :]
            i += 1
        elif tok == "--port":
            if i + 1 >= n:
                return None
            try:
                port = int(rest[i + 1])
            except ValueError:
                return None
            i += 2
        elif tok.startswith("--port="):
            try:
                port = int(tok[len("--port=") :])
            except ValueError:
                return None
            i += 1
        else:
            return None
    return (repo_arg, port, host, no_cache, no_cdp_probe, as_json)


def _hands_is_policy_paused_or_blocked(payload: dict[str, Any]) -> bool:
    if not isinstance(payload, dict):
        return False
    if payload.get("kill_switch_engaged") or payload.get("paused_tier_b") or payload.get("requires_human_handoff"):
        return True
    paused_count = payload.get("paused_tier_b_count")
    if isinstance(paused_count, int) and not isinstance(paused_count, bool) and paused_count > 0:
        return True
    if payload.get("handoffs"):
        return True
    policy = payload.get("policy")
    return isinstance(policy, dict) and bool(
        policy.get("kill_switch_engaged")
        or policy.get("requires_human_handoff")
        or str(policy.get("tier") or "").upper() in ("BLOCKED", "TIER_B")
        or policy.get("allowed") is False
    )


def _hands_exit_code(subcmd: str, payload: dict[str, Any]) -> int:
    if subcmd in ("status", "policy", "attach"):
        return 0
    if subcmd == "capture":
        if isinstance(payload, dict):
            if (
                not payload.get("error")
                and payload.get("ok") is not False
                and (
                    payload.get("ok") is True
                    or (payload.get("captured") is True and payload.get("task_success") is True)
                )
            ):
                return 0
            if _hands_is_policy_paused_or_blocked(payload):
                return 2
        return 1
    if subcmd in ("desktop", "act", "windows", "browse"):
        if isinstance(payload, dict) and payload.get("ok") is True:
            return 0
        if isinstance(payload, dict) and _hands_is_policy_paused_or_blocked(payload):
            return 2
        return 1
    return 0 if (isinstance(payload, dict) and payload.get("ok") is True) else 1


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


def _probe_ghost_hands_cli_version() -> str | None:
    """Probe ``ghost-hands-cli --version`` lazily without crashing if absent."""
    import shutil
    import subprocess

    bin_path = shutil.which("ghost-hands-cli")
    if not bin_path:
        return None
    try:
        proc = subprocess.run(
            [bin_path, "--version"],
            capture_output=True,
            text=True,
            timeout=3,
            check=False,
        )
    except (OSError, subprocess.SubprocessError):
        return None
    if proc.returncode != 0:
        return None
    raw = (proc.stdout or proc.stderr or "").strip()
    if not raw:
        return None
    return raw.splitlines()[0].strip() or None


def _attach_version_metadata(payload: dict[str, Any]) -> dict[str, Any]:
    """Return a shallow copy enriched with ``package_version`` and ``ghost_hands_cli_version``."""
    out = dict(payload)
    out.setdefault("package_version", resolve_version_fast())
    if "ghost_hands_cli_version" not in out:
        out["ghost_hands_cli_version"] = _probe_ghost_hands_cli_version()
    return out


def _collect_parser_flags(parser: Any, subcmd: str = "") -> list[str]:
    """Collect valid CLI flags from an ``argparse.ArgumentParser`` (optionally for a subcommand)."""
    import argparse

    target = parser
    if subcmd:
        for action in getattr(parser, "_actions", ()):
            if isinstance(action, argparse._SubParsersAction):
                choices = getattr(action, "choices", {}) or {}
                if subcmd in choices:
                    target = choices[subcmd]
                    break
                for sub_parser in choices.values():
                    for sub_action in getattr(sub_parser, "_actions", ()):
                        if isinstance(sub_action, argparse._SubParsersAction):
                            sub_choices = getattr(sub_action, "choices", {}) or {}
                            if subcmd in sub_choices:
                                target = sub_choices[subcmd]
                                break
    flags: list[str] = []
    seen: set[str] = set()
    for action in getattr(target, "_actions", ()):
        for opt in getattr(action, "option_strings", ()):
            if opt not in seen:
                seen.add(opt)
                flags.append(opt)
    return flags


def _build_json_error_envelope(
    error_code: str,
    *,
    hint: str,
    valid_flags: list[str] | tuple[str, ...],
    message: str | None = None,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a structured JSON error envelope for ``--json`` CLI failures."""
    payload: dict[str, Any] = {
        "ok": False,
        "error": error_code,
        "error_code": error_code,
        "message": message or hint,
        "hint": hint,
        "valid_flags": list(valid_flags),
        "package_version": resolve_version_fast(),
        "ghost_hands_cli_version": _probe_ghost_hands_cli_version(),
    }
    if extra:
        payload.update(extra)
    return payload


def _handle_hands_status_fast(
    repo_arg: str,
    port: int,
    host: str,
    no_cache: bool,
    no_cdp_probe: bool,
    as_json: bool,
    *,
    get_cli_mod: Any = None,
) -> int:
    import json

    ab = _load_hands_bootstrap(get_cli_mod=get_cli_mod)
    if ab is None:
        if as_json:
            print(
                json.dumps(
                    _build_json_error_envelope(
                        "autonomic_bootstrap_unavailable",
                        hint=(
                            "Ensure fractalpus.mcp_server.ghost_hands_tools or "
                            "fractalpus.ghost_hands.orchestrator is available, "
                            "then re-run 'fractalpus hands status --json'."
                        ),
                        valid_flags=_HANDS_STATUS_VALID_FLAGS,
                        message="Ghost Hands autonomic_bootstrap module is unavailable.",
                    ),
                    indent=2,
                )
            )
        else:
            print("error: Ghost Hands autonomic_bootstrap module is unavailable.", file=sys.stderr)
        return 1
    payload = ab.probe_ghost_hands_readiness(
        repo_root=repo_arg,
        use_cache=not no_cache,
        cdp_host=host,
        cdp_port=port,
        probe_cdp_socket=not no_cdp_probe,
    )
    if as_json:
        if isinstance(payload, dict):
            payload = _attach_version_metadata(payload)
        print(json.dumps(payload, indent=2, default=str))
    else:
        from fractalpus.commands.hands_cmd import _format_hands_human as _fmt

        print(_fmt("status", payload))
    return 0


def _handle_hands(args: argparse.Namespace, *, get_cli_mod: Any = None) -> int:
    import json

    as_json = bool(getattr(args, "json", False))
    subcmd = str(getattr(args, "hands_command", "") or "")
    ab = _load_hands_bootstrap(get_cli_mod=get_cli_mod)
    if ab is None:
        if as_json:
            print(
                json.dumps(
                    _build_json_error_envelope(
                        "autonomic_bootstrap_unavailable",
                        hint=(
                            "Ensure fractalpus.mcp_server.ghost_hands_tools or "
                            "fractalpus.ghost_hands.orchestrator is available, "
                            "then re-run 'fractalpus hands status --json'."
                        ),
                        valid_flags=_HANDS_STATUS_VALID_FLAGS,
                        message="Ghost Hands autonomic_bootstrap module is unavailable.",
                    ),
                    indent=2,
                )
            )
        else:
            print("error: Ghost Hands autonomic_bootstrap module is unavailable.", file=sys.stderr)
        return 1

    if subcmd == "status":
        payload = ab.probe_ghost_hands_readiness(
            repo_root=args.repo,
            use_cache=not args.no_cache,
            cdp_host=args.host,
            cdp_port=args.port,
            probe_cdp_socket=not args.no_cdp_probe,
        )
    elif subcmd == "desktop":
        payload = ab.dispatch_hands_desktop(
            app=args.app,
            actions=args.action or None,
            desktop_tier=args.tier,
            repo_root=args.repo,
            dry_run=args.dry_run,
            copilot_armed=args.copilot_armed,
        )
    elif subcmd == "act":
        payload = ab.dispatch_hands_act(
            goal=args.goal,
            surface=args.surface,
            app=args.app,
            urls=args.urls,
            desktop_tier=args.tier,
            mode=args.mode,
            max_tabs=args.max_tabs,
            repo_root=args.repo,
            dry_run=args.dry_run,
            copilot_armed=args.copilot_armed,
        )
    elif subcmd == "windows":
        payload = ab.discover_desktop_windows(
            repo_root=args.repo,
            desktop_tier=args.tier,
            query=args.query,
        )
    elif subcmd == "capture":
        payload = ab.capture_desktop_surface(
            repo_root=args.repo,
            app=args.app,
            hwnd=args.hwnd,
            desktop_tier=args.tier,
            out_path=args.out,
        )
        if (
            isinstance(payload, dict)
            and payload.get("captured") is True
            and payload.get("task_success") is True
            and not payload.get("error")
            and payload.get("ok") is not False
        ):
            payload.setdefault("ok", True)
    elif subcmd == "browse":
        payload = ab.dispatch_hands_browse(
            urls=args.urls,
            query=args.query,
            max_tabs=args.max_tabs,
            mode=args.mode,
            repo_root=args.repo,
            dry_run=args.dry_run,
        )
    elif subcmd == "attach":
        payload = ab.dispatch_hands_attach(port=args.port, host=args.host, repo_root=args.repo)
    elif subcmd == "policy":
        payload = ab.evaluate_hands_policy(
            action=args.action,
            target=args.target,
            surface=args.surface,
            desktop_tier=args.tier,
            repo_root=args.repo,
            context={"copilot_armed": bool(args.copilot_armed)},
        )
    elif subcmd == "browser-farm":
        from fractalpus.ghost_hands import browser_farm

        payload = {
            "ok": True,
            "module": "fractalpus.ghost_hands.browser_farm",
            "manager": browser_farm.BrowserFarm.__name__,
        }
    else:
        err_payload = _build_json_error_envelope(
            "unknown_hands_command",
            hint="Run 'fractalpus hands --help' to list valid subcommands.",
            valid_flags=("-h", "--help", "--json"),
            message=f"Unknown hands subcommand: {subcmd}",
        )
        if as_json:
            print(json.dumps(err_payload, indent=2))
        else:
            print(f"error: Unknown hands subcommand: {subcmd}", file=sys.stderr)
        return 1

    if as_json:
        if subcmd == "status" and isinstance(payload, dict):
            payload = _attach_version_metadata(payload)
        print(json.dumps(payload, indent=2, default=str))
    else:
        from fractalpus.commands.hands_cmd import _format_hands_human as _fmt

        print(_fmt(subcmd, payload))
    return _hands_exit_code(subcmd, payload)


def _to_jsonable(obj: Any) -> Any:
    from dataclasses import asdict, is_dataclass
    from pathlib import Path

    if obj is None or isinstance(obj, (bool, int, float, str)):
        return obj
    if isinstance(obj, Path):
        return str(obj)
    if is_dataclass(obj) and not isinstance(obj, type):
        return _to_jsonable(asdict(obj))
    if hasattr(obj, "to_dict") and callable(obj.to_dict):
        return _to_jsonable(obj.to_dict())
    if isinstance(obj, dict):
        return {str(k): _to_jsonable(v) for k, v in obj.items()}
    if isinstance(obj, (list, tuple, set, frozenset)):
        return [_to_jsonable(v) for v in obj]
    return str(obj)


def _emit_json(payload: dict[str, Any]) -> None:
    import json

    print(json.dumps(_to_jsonable(payload), indent=2, sort_keys=True))


def _load_json(path_str: str) -> Any:
    import json
    from pathlib import Path

    return json.loads(Path(path_str).read_text(encoding="utf-8"))


def _count_json_or_jsonl(path: Path) -> int:
    import json

    if not path.exists() or not path.is_file():
        return 0
    text = path.read_text(encoding="utf-8").strip()
    if not text:
        return 0
    if path.suffix == ".jsonl":
        return sum(1 for line in text.splitlines() if line.strip())
    data = json.loads(text)
    if isinstance(data, (list, dict)):
        return len(data)
    return 0


def _build_proposal_dict(args: argparse.Namespace) -> dict[str, Any]:
    proposal: dict[str, Any] = {}
    if args.proposal_file:
        loaded = _load_json(args.proposal_file)
        if not isinstance(loaded, dict):
            raise ValueError("Proposal file must contain a JSON object.")
        proposal.update(loaded)
    field_map = {
        "proposal_id": args.proposal_id,
        "target_surface": args.target_surface,
        "reason": args.reason,
        "expiry_utc": args.expiry_utc,
        "max_waves": args.max_waves,
        "rollback_pointer": args.rollback_pointer,
        "risk_tier": args.risk_tier,
        "created_utc": args.created_utc,
    }
    for key, val in field_map.items():
        if val is not None:
            proposal[key] = val
    if args.patch_json is not None:
        import json

        proposal["diff_or_patch"] = json.loads(args.patch_json)
    if args.created_wave != 0 or "created_wave" not in proposal:
        proposal["created_wave"] = args.created_wave
    if args.tokens_delta != 0 or "tokens_delta" not in proposal:
        proposal["tokens_delta"] = args.tokens_delta
    return proposal


def _handle_evolve(args: argparse.Namespace) -> int:
    import json
    from dataclasses import asdict, is_dataclass
    from pathlib import Path

    as_json = bool(getattr(args, "json", False))
    dry_run = bool(getattr(args, "dry_run", False))
    cmd = getattr(args, "evolve_command", None)
    try:
        from fractalpus.rsi import lineage as ee

        if cmd == "propose":
            proposal = _build_proposal_dict(args)
            validated = ee.validate_mutation_proposal(proposal)
            proposal_dict = (
                validated.to_dict()
                if hasattr(validated, "to_dict")
                else asdict(validated)
                if is_dataclass(validated) and not isinstance(validated, type)
                else dict(validated)
                if isinstance(validated, dict)
                else proposal
            )
            proposal_id = str(
                proposal_dict.get("proposal_id")
                or getattr(validated, "proposal_id", "")
                or args.proposal_id
                or ""
            )
            saved_path: str | None = None
            if not dry_run and args.state_dir:
                proposals_dir = Path(args.state_dir) / "proposals"
                proposals_dir.mkdir(parents=True, exist_ok=True)
                out_path = proposals_dir / f"{proposal_id}.json"
                out_path.write_text(
                    json.dumps(_to_jsonable(proposal_dict), indent=2, sort_keys=True) + "\n",
                    encoding="utf-8",
                )
                saved_path = str(out_path)
            payload = {
                "ok": True,
                "command": "evolve propose",
                "dry_run": dry_run,
                "proposal_id": proposal_id,
                "saved_path": saved_path,
                "proposal": proposal_dict,
            }
            if as_json:
                _emit_json(payload)
            else:
                state_msg = f" saved={saved_path}" if saved_path else ""
                print(f"propose ok proposal_id={proposal_id} dry_run={dry_run}{state_msg}")
            return 0

        if cmd == "shadow-run":
            proposal = _load_json(args.proposal_file)
            raw_outcomes = _load_json(args.outcomes_file)
            if not isinstance(raw_outcomes, list):
                raise ValueError("Outcomes file must contain a JSON list.")
            outcomes = [
                ee.PairedTaskOutcome.from_dict(item) if isinstance(item, dict) else item
                for item in raw_outcomes
            ]
            if not args.splits_file:
                raise ValueError("--splits-file is required for shadow-run.")
            split_spec = ee.HeldOutSplitSpec.from_dict(_load_json(args.splits_file))
            evaluator_manifest = (
                ee.EvaluatorManifest.load_json(args.manifest_file) if args.manifest_file else None
            )
            eval_receipt = ee.load_evaluation_receipt(args.receipt) if args.receipt else None
            current_wave: int | None = args.current_wave
            if current_wave is None and args.state_dir:
                active_rules_path = Path(args.state_dir) / "active_rules.json"
                if active_rules_path.exists() and active_rules_path.is_file():
                    active_rules_data = _load_json(str(active_rules_path))
                    if isinstance(active_rules_data, dict):
                        raw_wave = active_rules_data.get("current_wave")
                        if isinstance(raw_wave, int) and not isinstance(raw_wave, bool):
                            current_wave = raw_wave
            result = ee.run_paired_shadow_trial(
                proposal=proposal,
                outcomes=outcomes,
                split_spec=split_spec,
                evaluator_manifest=evaluator_manifest,
                eval_receipt=eval_receipt,
                current_wave=current_wave,
                negative_ledger=ee.NegativeResultLedger(args.state_dir) if args.state_dir else None,
                alpha=args.alpha,
                p1=args.p1,
            )
            verdict = result.verdict
            action_taken: str | None = None
            if not dry_run and args.state_dir:
                if verdict == "promote":
                    if evaluator_manifest is None or eval_receipt is None:
                        raise ValueError("Live promotion requires --manifest-file and verified --receipt.")
                    if not args.holdout_receipt:
                        raise ValueError("Live promotion requires --holdout-receipt.")
                    ee.promote_winner(
                        state_dir=args.state_dir,
                        proposal=proposal,
                        trial_receipt=result,
                        current_wave=current_wave,
                        holdout_receipt=_load_json(args.holdout_receipt),
                    )
                    action_taken = "promote"
                elif verdict == "reject":
                    ee.NegativeResultLedger(args.state_dir).record_negative(
                        proposal_id=result.proposal_id,
                        proposal_digest=result.proposal_digest,
                        reasons=result.reasons,
                        trial_id=result.trial_id,
                        trial_digest=result.trial_digest,
                        behavioral_digest=ee.compute_behavioral_digest(proposal),
                    )
                    action_taken = "record_negative"
            payload = {
                "ok": True,
                "command": "evolve shadow-run",
                "dry_run": dry_run,
                "verdict": verdict,
                "decision": verdict,
                "action_taken": action_taken,
                "result": _to_jsonable(result),
            }
            if as_json:
                _emit_json(payload)
            else:
                print(f"shadow-run verdict={verdict} dry_run={dry_run} action={action_taken}")
            return 0

        if cmd == "prune":
            rules: dict[str, Any] = {}
            if args.rules_file:
                loaded_rules = _load_json(args.rules_file)
                if not isinstance(loaded_rules, dict):
                    raise ValueError("Rules file must contain a JSON object.")
                rules = loaded_rules
            elif args.state_dir:
                active_path = Path(args.state_dir) / "active_rules.json"
                if active_path.exists():
                    loaded_rules = _load_json(str(active_path))
                    if isinstance(loaded_rules, dict):
                        inner = loaded_rules.get("rules")
                        rules = inner if isinstance(inner, dict) else loaded_rules
            rule_evals: list[Any] = []
            if args.rule_evals_file:
                raw_evals = _load_json(args.rule_evals_file)
                if not isinstance(raw_evals, list):
                    raise ValueError("Rule evals file must contain a JSON list.")
                rule_evals = [
                    ee.RuleEval(**item) if isinstance(item, dict) else item for item in raw_evals
                ]
            prune_result = ee.run_auto_prune(
                active_rules=rules,
                rule_evals=rule_evals,
                full_loss=args.full_loss,
                lambda_tokens=args.lambda_tokens,
                current_wave=args.current_wave,
                now_utc=args.now_utc,
                protected_rule_ids=set(args.protected_rule_id or []),
                dry_run=dry_run,
                state_dir=args.state_dir,
            )
            payload = {
                "ok": True,
                "command": "evolve prune",
                "dry_run": dry_run,
                "result": _to_jsonable(prune_result),
            }
            if as_json:
                _emit_json(payload)
            else:
                print(f"prune ok dry_run={dry_run}")
            return 0

        if cmd == "status":
            state_dir_str = args.state_dir
            active_rules_count = 0
            expired_count = 0
            negative_ledger_count = 0
            promotion_count = 0
            quarantined_count = 0
            if state_dir_str:
                sdir = Path(state_dir_str)
                if sdir.exists() and sdir.is_dir():
                    active_path = sdir / "active_rules.json"
                    has_quarantined_key = False
                    if active_path.exists():
                        active_data = _load_json(str(active_path))
                        if isinstance(active_data, dict):
                            inner_rules = active_data.get("rules")
                            if isinstance(inner_rules, dict):
                                rules_map = inner_rules
                                inner_q = active_data.get("quarantined")
                                if isinstance(inner_q, (dict, list)):
                                    quarantined_count = len(inner_q)
                                    has_quarantined_key = True
                            else:
                                rules_map = active_data
                            active_rules_count = len(rules_map)
                            for rule in rules_map.values():
                                if not isinstance(rule, dict):
                                    continue
                                is_exp = False
                                if args.now_utc:
                                    expiry = rule.get("expiry_utc")
                                    if isinstance(expiry, str) and expiry and expiry <= args.now_utc:
                                        is_exp = True
                                if not is_exp and args.current_wave:
                                    max_w = rule.get("max_waves")
                                    created_w = rule.get("created_wave", 0)
                                    if (
                                        isinstance(max_w, int)
                                        and isinstance(created_w, int)
                                        and args.current_wave >= created_w + max_w
                                    ):
                                        is_exp = True
                                if is_exp:
                                    expired_count += 1
                        elif isinstance(active_data, list):
                            active_rules_count = len(active_data)
                    negative_ledger_count = _count_json_or_jsonl(sdir / "negative_ledger.jsonl")
                    if negative_ledger_count == 0:
                        negative_ledger_count = _count_json_or_jsonl(sdir / "negative_ledger.json")
                    promo_jsonl = sdir / "promotions.jsonl"
                    if promo_jsonl.exists() and promo_jsonl.is_file():
                        promo_lines = [
                            ln.strip()
                            for ln in promo_jsonl.read_text(encoding="utf-8").splitlines()
                            if ln.strip()
                        ]
                        tagged = 0
                        promote_hits = 0
                        for ln in promo_lines:
                            rec = json.loads(ln)
                            if isinstance(rec, dict) and "event_type" in rec:
                                tagged += 1
                                if rec.get("event_type") == "promote":
                                    promote_hits += 1
                        promotion_count = promote_hits if tagged > 0 else len(promo_lines)
                    else:
                        promotion_count = _count_json_or_jsonl(sdir / "promotions.json")
                    if not has_quarantined_key:
                        quarantined_count = _count_json_or_jsonl(sdir / "prune_receipts.jsonl")
                        if quarantined_count == 0:
                            quarantined_count = _count_json_or_jsonl(sdir / "quarantine.jsonl")
                        if quarantined_count == 0:
                            quarantined_count = _count_json_or_jsonl(sdir / "quarantine.json")
            payload = {
                "active_rules_count": active_rules_count,
                "expired_count": expired_count,
                "negative_ledger_count": negative_ledger_count,
                "promotion_count": promotion_count,
                "quarantined_count": quarantined_count,
                "state_dir": state_dir_str,
                "dry_run": dry_run,
            }
            if as_json:
                _emit_json(payload)
            else:
                print(
                    f"status active={active_rules_count} expired={expired_count} "
                    f"negative={negative_ledger_count} promoted={promotion_count} "
                    f"quarantined={quarantined_count} dry_run={dry_run}"
                )
            return 0

        raise ValueError(f"Unknown evolve command: {cmd}")
    except (OSError, ValueError, KeyError, TypeError, ImportError, RuntimeError) as exc:
        err_payload = {"ok": False, "error": type(exc).__name__, "message": str(exc)}
        if as_json:
            _emit_json(err_payload)
        else:
            print(f"error: {exc}", file=sys.stderr)
        return 1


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
