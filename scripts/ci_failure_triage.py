"""3-Gear Composable CI failure triage facade and sniper-brief generator.

Thin compatibility facade over ``scripts/ci_triage_cells/`` (SING-44C):
- **Gear 0 (S0, deterministic):** ``ci_triage_cells.s0_parser`` — exact formal
  invariants only (nodeids, section headers, ``E `` lines, error headers,
  ``file:line`` anchors, and SHA-256 fingerprint normalization).
- **Gear 1 (S1, hosted Jev):** ``ci_triage_cells.s1_jev`` — calibrated
  ``choice`` + ``score`` CI failure-family classification.
- **Gear 2 (S2, OpenRouter ``:floor``):** ``ci_triage_cells.s2_explorer`` —
  root-cause synthesis with architectural neighborhood context and path-jailed
  read-only exploration tools (``read_file``, ``search_code``, ``list_files``,
  ``git_log``).

All public CLI flags, Python APIs, and internal helper symbols are preserved
verbatim over ``smartscripts/ci_failure_triage.smartscript.json``.
"""

from __future__ import annotations

import importlib.util
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
from typing import Any


def _load_cell_package() -> dict[str, ModuleType]:
    """Load ``ci_triage_cells`` submodules without mutating ``sys.path``."""
    try:
        from scripts.ci_triage_cells import cli as _cli
        from scripts.ci_triage_cells import constants as _constants
        from scripts.ci_triage_cells import graveyard_store as _graveyard_store
        from scripts.ci_triage_cells import pipeline as _pipeline
        from scripts.ci_triage_cells import s0_parser as _s0_parser
        from scripts.ci_triage_cells import s1_jev as _s1_jev
        from scripts.ci_triage_cells import s2_explorer as _s2_explorer

        return {
            "constants": _constants,
            "s0_parser": _s0_parser,
            "graveyard_store": _graveyard_store,
            "s1_jev": _s1_jev,
            "s2_explorer": _s2_explorer,
            "pipeline": _pipeline,
            "cli": _cli,
        }
    except ImportError:
        pass

    pkg_dir = Path(__file__).resolve().parent / "ci_triage_cells"
    pkg_name = "_ci_triage_cells_local"
    if pkg_name not in sys.modules:
        init_path = pkg_dir / "__init__.py"
        spec = importlib.util.spec_from_file_location(
            pkg_name,
            init_path,
            submodule_search_locations=[str(pkg_dir)],
        )
        if spec is None or spec.loader is None:
            raise ImportError(f"Could not load ci_triage_cells package from {init_path}")
        pkg_mod = importlib.util.module_from_spec(spec)
        sys.modules[pkg_name] = pkg_mod
        spec.loader.exec_module(pkg_mod)

    loaded: dict[str, ModuleType] = {}
    for name in (
        "constants",
        "s0_parser",
        "graveyard_store",
        "s1_jev",
        "s2_explorer",
        "pipeline",
        "cli",
    ):
        full_name = f"{pkg_name}.{name}"
        mod = sys.modules.get(full_name)
        if mod is None:
            mod_path = pkg_dir / f"{name}.py"
            spec = importlib.util.spec_from_file_location(full_name, mod_path)
            if spec is None or spec.loader is None:
                raise ImportError(f"Could not load cell module {full_name} from {mod_path}")
            mod = importlib.util.module_from_spec(spec)
            sys.modules[full_name] = mod
            spec.loader.exec_module(mod)
        loaded[name] = mod
    return loaded


_CELLS = _load_cell_package()
_constants = _CELLS["constants"]
_s0_parser = _CELLS["s0_parser"]
_graveyard_store = _CELLS["graveyard_store"]
_s1_jev = _CELLS["s1_jev"]
_s2_explorer = _CELLS["s2_explorer"]
_pipeline = _CELLS["pipeline"]
_cli = _CELLS["cli"]

# ---------------------------------------------------------------------------
# Constants & catalogs
# ---------------------------------------------------------------------------

SCHEMA_VERSION = _constants.SCHEMA_VERSION
SMARTSCRIPT_SCHEMA_VERSION = _constants.SMARTSCRIPT_SCHEMA_VERSION
SMARTSCRIPT_RELPATH = _constants.SMARTSCRIPT_RELPATH
GRAVEYARD_SCHEMA_VERSION = _constants.GRAVEYARD_SCHEMA_VERSION
GRAVEYARD_JSONL_RELPATH = _constants.GRAVEYARD_JSONL_RELPATH
GRAVEYARD_INDEX_RELPATH = _constants.GRAVEYARD_INDEX_RELPATH
MAX_HINTS_PER_FAILURE = _constants.MAX_HINTS_PER_FAILURE
MAX_ACTIVE_SCARS_CAP = _constants.MAX_ACTIVE_SCARS_CAP
MAX_ADVICE_CHARS = _constants.MAX_ADVICE_CHARS

FAILURE_CLASSES = _constants.FAILURE_CLASSES
SEVERITY_BY_FAILURE_CLASS = _constants.SEVERITY_BY_FAILURE_CLASS
_GRAVEYARD_LOCK = _constants._GRAVEYARD_LOCK
_FRICTION_FAMILIES_LOCK = _constants._FRICTION_FAMILIES_LOCK
FRICTION_FAMILIES_RELPATH = _constants.FRICTION_FAMILIES_RELPATH
FAILURE_FAMILY_CATALOG = _constants.FAILURE_FAMILY_CATALOG
_FAMILY_TO_LEGACY_CLASS = _constants._FAMILY_TO_LEGACY_CLASS
_FAILING_CHECK_STATES = _constants._FAILING_CHECK_STATES

_TRACEBACK_ANCHOR_RE = _constants._TRACEBACK_ANCHOR_RE
_PATH_LINE_ANCHOR_RE = _constants._PATH_LINE_ANCHOR_RE
_TEST_ANCHOR_RE = _constants._TEST_ANCHOR_RE
_FAILED_RE = _constants._FAILED_RE
_SECTION_HEADER_RE = _constants._SECTION_HEADER_RE
_BANNER_RE = _constants._BANNER_RE
_E_LINE_RE = _constants._E_LINE_RE
_ERROR_LINE_RE = _constants._ERROR_LINE_RE
_HEX_ADDR_RE = _constants._HEX_ADDR_RE
_LONG_HEX_RE = _constants._LONG_HEX_RE
_LINE_NUM_WORD_RE = _constants._LINE_NUM_WORD_RE
_COLON_LINE_RE = _constants._COLON_LINE_RE
_FOUR_PLUS_DIGITS_RE = _constants._FOUR_PLUS_DIGITS_RE
_SYMBOL_TOKEN_RE = _constants._SYMBOL_TOKEN_RE
_INDEX_TOKEN_RE = _constants._INDEX_TOKEN_RE

_SKIP_DIRS = _constants._SKIP_DIRS
_FORBIDDEN_PATH_TOKENS = _constants._FORBIDDEN_PATH_TOKENS
_S2_TOOL_MANIFEST = _constants._S2_TOOL_MANIFEST

_resolve_jev_model = _constants._resolve_jev_model
_resolve_openrouter_floor_model = _constants._resolve_openrouter_floor_model
load_smartscript_spec = _constants.load_smartscript_spec

# ---------------------------------------------------------------------------
# Gear 0 (S0) deterministic parser re-exports
# ---------------------------------------------------------------------------

_normalize_path = _s0_parser._normalize_path
_flatten_json_strings = _s0_parser._flatten_json_strings
_prepare_searchable_text = _s0_parser._prepare_searchable_text
extract_anchors = _s0_parser.extract_anchors
_extract_pytest_sections = _s0_parser._extract_pytest_sections
_match_pytest_hints = _s0_parser._match_pytest_hints
parse_pytest_failures = _s0_parser.parse_pytest_failures
_utc_now_iso = _s0_parser._utc_now_iso
_normalize_symptom_text = _s0_parser._normalize_symptom_text
_load_graveyard_graph_module = _s0_parser._load_graveyard_graph_module
compute_falsifying_receipt = _s0_parser.compute_falsifying_receipt
_extract_file_globs = _s0_parser._extract_file_globs
_extract_symbols = _s0_parser._extract_symbols
_extract_error_lines = _s0_parser._extract_error_lines
_build_trigger_matcher = _s0_parser._build_trigger_matcher


def compute_fingerprint(
    symptom: str,
    file_globs: list[str] | tuple[str, ...] = (),
    tools: list[str] | tuple[str, ...] = (),
    symbols: list[str] | tuple[str, ...] = (),
    *,
    source: str = "ci_failure",
) -> str:
    """Compute a deterministic sha256:<hex64> scar fingerprint."""
    return _s0_parser.compute_fingerprint(
        symptom,
        file_globs=file_globs,
        tools=tools,
        symbols=symbols,
        source=source,
        graveyard_graph_loader=_load_graveyard_graph_module,
    )


def _extract_s0_facts(raw_text: str, *, check_name: str = "") -> dict[str, Any]:
    """Gear 0: extract exact deterministic CI failure facts with zero semantic regexes."""
    return _s0_parser._extract_s0_facts(
        raw_text,
        check_name=check_name,
        graveyard_graph_loader=_load_graveyard_graph_module,
    )


# ---------------------------------------------------------------------------
# Graveyard & friction-family store re-exports
# ---------------------------------------------------------------------------

_atomic_write_json = _graveyard_store._atomic_write_json
_append_jsonl_line = _graveyard_store._append_jsonl_line
_load_graveyard_records_stdlib = _graveyard_store._load_graveyard_records_stdlib
_materialize_graveyard_v2_stdlib = _graveyard_store._materialize_graveyard_v2_stdlib
_compile_graveyard_index_stdlib = _graveyard_store._compile_graveyard_index_stdlib
_copy_cure_template = _graveyard_store._copy_cure_template
_coerce_pr_number = _graveyard_store._coerce_pr_number
_parse_occurrence_timestamp = _graveyard_store._parse_occurrence_timestamp
record_friction_family_occurrence = _graveyard_store.record_friction_family_occurrence
synthesize_systemic_cure_proposals = _graveyard_store.synthesize_systemic_cure_proposals


def ingest_failure_to_graveyard(
    result: dict[str, Any],
    raw_text: str,
    repo_root: str | Path,
) -> dict[str, Any]:
    """Ingest a classified CI failure into `.ops/graveyard.jsonl` v2.0 and compile the scar index."""
    return _graveyard_store.ingest_failure_to_graveyard(
        result,
        raw_text,
        repo_root,
        graveyard_graph_loader=_load_graveyard_graph_module,
    )


# ---------------------------------------------------------------------------
# Gear 1 (S1) & Gear 2 (S2) re-exports
# ---------------------------------------------------------------------------

_default_s1_jev_client = _s1_jev._default_s1_jev_client
_is_forbidden_readonly_path = _s2_explorer._is_forbidden_readonly_path
_safe_resolve_under_root = _s2_explorer._safe_resolve_under_root
_safe_git_log = _s2_explorer._safe_git_log
_run_readonly_s2_tool = _s2_explorer._run_readonly_s2_tool
_collect_architectural_context = _s2_explorer._collect_architectural_context
_try_run_smartscript_agentic_engine = _s2_explorer._try_run_smartscript_agentic_engine
_default_s2_openrouter_client = _s2_explorer._default_s2_openrouter_client

# ---------------------------------------------------------------------------
# 3-Gear orchestrator & public classification facades
# ---------------------------------------------------------------------------

_build_verification_command = _pipeline._build_verification_command
_build_sniper_brief = _pipeline._build_sniper_brief
_extract_failing_checks = _pipeline._extract_failing_checks


def _run_3gear_triage(
    raw_text: str,
    *,
    check_name: str = "",
    mode: str = "auto",
    offline: bool = False,
    repo_root: str | Path | None = None,
    max_exploration_turns: int | None = None,
    s1_classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_synthesizer: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Execute the 3-Gear CI failure triage DAG (S0 -> S1 -> S2 -> S0 report)."""
    return _pipeline._run_3gear_triage(
        raw_text,
        check_name=check_name,
        mode=mode,
        offline=offline,
        repo_root=repo_root,
        max_exploration_turns=max_exploration_turns,
        s1_classifier=s1_classifier,
        s2_synthesizer=s2_synthesizer,
        graveyard_graph_loader=_load_graveyard_graph_module,
    )


def classify_failure(
    text: str,
    *,
    mode: str = "auto",
    offline: bool = False,
    check_name: str = "",
    repo_root: str | Path | None = None,
    max_exploration_turns: int | None = None,
    s1_classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_synthesizer: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Classify a CI failure log or JSON report into a structured triage dict."""
    return _pipeline.classify_failure(
        text,
        mode=mode,
        offline=offline,
        check_name=check_name,
        repo_root=repo_root,
        max_exploration_turns=max_exploration_turns,
        s1_classifier=s1_classifier,
        s2_synthesizer=s2_synthesizer,
        graveyard_graph_loader=_load_graveyard_graph_module,
    )


def classify_failure_family(
    text: str,
    *,
    check_name: str = "",
    mode: str = "auto",
    offline: bool = False,
    repo_root: str | Path | None = None,
    max_exploration_turns: int | None = None,
    s1_classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_synthesizer: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Classify a CI failure into a canonical friction family with cure template."""
    return _pipeline.classify_failure_family(
        text,
        check_name=check_name,
        mode=mode,
        offline=offline,
        repo_root=repo_root,
        max_exploration_turns=max_exploration_turns,
        s1_classifier=s1_classifier,
        s2_synthesizer=s2_synthesizer,
        graveyard_graph_loader=_load_graveyard_graph_module,
    )


def triage_pr_failure(
    pr_data: dict[str, Any],
    *,
    failed_log_text: str = "",
    mode: str = "auto",
    offline: bool = False,
    repo_root: str | Path | None = None,
    max_exploration_turns: int | None = None,
    s1_classifier: Callable[[Mapping[str, Any]], Mapping[str, Any]] | None = None,
    s2_synthesizer: Callable[..., Mapping[str, Any]] | None = None,
) -> dict[str, Any]:
    """Triage a failing PR payload and optional check log into a friction-family report."""
    return _pipeline.triage_pr_failure(
        pr_data,
        failed_log_text=failed_log_text,
        mode=mode,
        offline=offline,
        repo_root=repo_root,
        max_exploration_turns=max_exploration_turns,
        s1_classifier=s1_classifier,
        s2_synthesizer=s2_synthesizer,
        graveyard_graph_loader=_load_graveyard_graph_module,
    )


# ---------------------------------------------------------------------------
# CLI & Markdown formatting re-exports
# ---------------------------------------------------------------------------

format_markdown = _cli.format_markdown
_build_parser = _cli._build_parser


def main(argv: list[str] | None = None) -> int:
    return _cli.main(
        argv,
        classify_fn=classify_failure,
        ingest_fn=ingest_failure_to_graveyard,
    )


if __name__ == "__main__":
    raise SystemExit(main())
