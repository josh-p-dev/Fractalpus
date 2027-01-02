"""Shared constants, path/module loaders, facade binding, and GitHub CLI helpers."""
from __future__ import annotations

import contextlib
import importlib
import importlib.util
import json
import pathlib
import subprocess
import sys
from typing import Any

try:
    from fractalpus.subprocess_utils import windows_silent_subprocess_kwargs
except ImportError:
    def windows_silent_subprocess_kwargs() -> dict[str, Any]:
        return {}


def _resolve_scripts_dir() -> pathlib.Path:
    """Resolve the repository or wheel-bundled ``scripts/`` directory."""
    with contextlib.suppress(ImportError, OSError, RuntimeError, ValueError):
        from fractalpus._paths import get_plugin_root

        root = get_plugin_root()
        if (root / "scripts").is_dir():
            return root / "scripts"
    pkg_dir = pathlib.Path(__file__).resolve().parents[1]
    bundled = pkg_dir / "_plugin_root" / "scripts"
    if bundled.is_dir():
        return bundled
    return pkg_dir.parent / "scripts"


_THIS_DIR = _resolve_scripts_dir()
_REPO_ROOT = _THIS_DIR.parent


def _load_sibling_loader() -> Any:
    """Load ``scripts/_sibling_loader.py`` without mutating ``sys.path``."""
    try:
        import _sibling_loader as _sl  # type: ignore[import-not-found]
        return _sl
    except ImportError:
        existing = sys.modules.get("_sibling_loader")
        if existing is not None:
            return existing
        loader_path = _THIS_DIR / "_sibling_loader.py"
        spec = importlib.util.spec_from_file_location("_sibling_loader", str(loader_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load _sibling_loader from {loader_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules["_sibling_loader"] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop("_sibling_loader", None)
            raise
        return module


_load_sibling_module = _load_sibling_loader().load_sibling_module


def _load_local_module(mod_name: str, file_path: pathlib.Path) -> Any:
    """Load a module from an explicit file path without mutating ``sys.path``."""
    return _load_sibling_module(file_path.stem, base_dir=file_path.parent, cache_name=mod_name)


config_loader = _load_local_module("config_loader", _THIS_DIR / "config_loader.py")

try:
    from fractalpus import roadmap_sync
except ImportError:
    roadmap_sync = None
    for _cand in (
        pathlib.Path(__file__).resolve().parents[1] / "roadmap_sync.py",
        _REPO_ROOT / "fractalpus" / "roadmap_sync.py",
    ):
        if _cand.is_file():
            roadmap_sync = _load_local_module("fractalpus.roadmap_sync", _cand)
            break


_FACADE_MOD: Any = None


def set_facade_module(mod: Any) -> None:
    """Bind the active ``scripts.gh_board`` facade module."""
    global _FACADE_MOD
    _FACADE_MOD = mod


def get_facade_module() -> Any | None:
    """Return the bound facade module, falling back to package or ``sys.modules``."""
    if _FACADE_MOD is not None:
        return _FACADE_MOD
    pkg = sys.modules.get("fractalpus.board_cells")
    if pkg is None:
        try:
            pkg = importlib.import_module("fractalpus.board_cells")
        except ImportError:
            pkg = None
    if pkg is not None and hasattr(pkg, "get_facade_module"):
        mod = pkg.get_facade_module()
        if mod is not None:
            return mod
    return sys.modules.get("scripts.gh_board") or sys.modules.get("gh_board")


def _facade_attr(name: str, default: Any) -> Any:
    """Resolve ``name`` from the active facade module if bound, else ``default``."""
    mod = get_facade_module()
    return getattr(mod, name, default) if mod is not None else default


STANDARD_LABELS: tuple[tuple[str, str, str], ...] = (
    ("type:mega-epic", "3B0086", "Multi-wave portfolio Mega-Epic grouping child Epics and cross-epic relationships"),
    ("type:epic", "5319E7", "L1-owned multi-ticket Epic with native GitHub sub-issues"),
    ("type:decision", "FBCA04", "Board / human architectural or spend decision gate"),
    ("type:bug", "D73A4A", "Verified defect or broken seam with file:line receipt"),
    ("type:feature", "0E8A16", "New capability or architectural wiring"),
    ("type:hygiene", "BFD4F2", "Dead-code deletion, doc sync, or worktree/CI cleanup"),
    ("type:spike", "C5DEF5", "Time-boxed empirical investigation or A/B experiment"),
    ("priority:P0", "B60205", "Critical blocker"),
    ("priority:P1", "D93F0B", "High-leverage velocity or quality work"),
    ("priority:P2", "FBCA04", "Follow-up work after P0/P1 clear"),
    ("level:L0", "000000", "L0 Executive Coordinator / Board scope"),
    ("level:L1", "1D76DB", "L1 Mission Coordinator conversation (/swarm)"),
    ("level:L2", "0052CC", "L2 Scoped Execution / Investigation conversation (/swarm)"),
    ("level:L3", "0E8A16", "L3 Scoped Execution Conversation (Mode A)"),
    ("harness:gemini", "4285F4", "Executed or verified by Antigravity Gemini"),
    ("harness:astra", "10A37F", "Executed or red-teamed by OpenAI Codex GPT-6.3 Astra"),
    ("status:ready", "0E8A16", "Unblocked, scoped, and ready for swarm pickup"),
    ("status:in-progress", "1D76DB", "Actively claimed by a live shift"),
    ("status:in-review", "5319E7", "PR open and undergoing @skeptic / Astra audit"),
    ("status:blocked", "D93F0B", "Blocked on external dependency or decision"),
    ("status:blocked-decision", "E99695", "Awaiting explicit human / Board decision"),
    ("status:blocked-compute", "F9D0C4", "Awaiting external compute / GPU allocation"),
    ("good-first-swarm", "0e8a16", "Safe starter scope for external contributor swarms"),
)

CONTAINER_ISSUE_LABELS: frozenset[str] = frozenset({
    "type:epic",
    "type:mega-epic",
})


def is_container_issue(labels: Any) -> bool:
    """Return True if labels (iterable of str or GitHub label dicts) mark a container issue."""
    if not labels:
        return False
    for lb in labels:
        name = lb.get("name") if isinstance(lb, dict) else lb
        if isinstance(name, str) and name.strip().lower() in CONTAINER_ISSUE_LABELS:
            return True
    return False


VALID_STATUSES = frozenset({
    "ready",
    "in-progress",
    "in-review",
    "blocked",
    "blocked-decision",
    "blocked-compute",
    "blocked-gpu",
})


def _load_org_config(cwd: pathlib.Path | None = None) -> dict[str, Any]:
    cl = _facade_attr("config_loader", config_loader)
    return cl.load_config(cwd)


def run_gh(args: list[str], stdin_text: str | None = None) -> str:
    proc = subprocess.run(
        ["gh", *args],
        input=stdin_text,
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
        **windows_silent_subprocess_kwargs(),
    )
    if proc.returncode != 0:
        raise RuntimeError(
            f"gh {' '.join(args)} failed (rc={proc.returncode}): "
            f"{proc.stderr.strip() or proc.stdout.strip()}"
        )
    return proc.stdout.strip()


def graphql(query: str, variables: dict[str, Any] | None = None) -> dict[str, Any]:
    payload = json.dumps({"query": query, "variables": variables or {}})
    run = _facade_attr("run_gh", run_gh)
    out = run(["api", "graphql", "--input", "-"], stdin_text=payload)
    data = json.loads(out)
    if "errors" in data:
        msgs = "; ".join(str(e.get("message", "")) for e in data["errors"])
        raise RuntimeError(f"GraphQL error: {msgs}")
    return data


def resolve_repo(explicit: str = "", cwd: pathlib.Path | None = None) -> str:
    if explicit and explicit.strip():
        return explicit.strip()
    load_cfg = _facade_attr("_load_org_config", _load_org_config)
    if load_cfg is not _load_org_config:
        cfg = load_cfg(cwd) if cwd is not None else load_cfg()
        if isinstance(cfg, dict):
            gh_cfg = cfg.get("github")
            if isinstance(gh_cfg, dict) and gh_cfg.get("repo"):
                return str(gh_cfg["repo"]).strip()
    cl = _facade_attr("config_loader", config_loader)
    resolved = cl.resolve_github_repo(explicit=explicit, cwd=cwd)
    if resolved:
        return resolved
    run = _facade_attr("run_gh", run_gh)
    data = json.loads(run(["repo", "view", "--json", "nameWithOwner"]))
    return str(data["nameWithOwner"])


def _split_repo_owner_name(repo: str) -> tuple[str, str]:
    parts = [p.strip() for p in str(repo or "").split("/")]
    if len(parts) != 2 or not parts[0] or not parts[1]:
        raise ValueError(f"Expected repo in 'owner/name' format, got {repo!r}")
    return parts[0], parts[1]


def _flatten_gh_pages(raw: str) -> list[dict[str, Any]]:
    """Decode a gh api --paginate --slurp (or flat list) JSON response into dict items."""
    if not raw or not raw.strip():
        return []
    data = json.loads(raw)
    if not isinstance(data, list):
        return []
    items: list[dict[str, Any]] = []
    for entry in data:
        if isinstance(entry, list):
            for sub in entry:
                if isinstance(sub, dict):
                    items.append(sub)
        elif isinstance(entry, dict):
            items.append(entry)
    return items


def _parse_paginated_json_list(raw: str) -> list[dict[str, Any]]:
    """Parse a JSON array or concatenated JSON arrays from ``gh api --paginate``."""
    text = (raw or "").strip()
    if not text:
        return []
    decoder = json.JSONDecoder()
    idx = 0
    items: list[dict[str, Any]] = []
    while idx < len(text):
        while idx < len(text) and text[idx].isspace():
            idx += 1
        if idx >= len(text):
            break
        obj, next_idx = decoder.raw_decode(text, idx)
        if isinstance(obj, list):
            items.extend(x for x in obj if isinstance(x, dict))
        elif isinstance(obj, dict):
            items.append(obj)
        idx = next_idx
    return items


_VALID_DECISION_PROVENANCES = frozenset({"live_execution", "dry_run", "synthetic_test"})


def emit_board_decision_receipt(
    *,
    producer_id: str,
    consumer_id: str,
    activation_mechanism: str,
    behavioral_delta: dict[str, Any],
    provenance: str = "live_execution",
    phase: str = "runtime",
    detail: dict[str, Any] | None = None,
    ops_dir: str | pathlib.Path | None = None,
    default_on: bool = True,
    flag_gated: bool = False,
    event_type: str | None = None,
    crashed: bool = False,
) -> dict[str, Any] | None:
    """Evaluate 4-Gate DecisionContractV1/DecisionEffectV1 credit and emit a ledger receipt."""
    if not isinstance(provenance, str) or provenance.strip() not in _VALID_DECISION_PROVENANCES:
        raise ValueError(
            f"Invalid provenance {provenance!r}; expected one of {sorted(_VALID_DECISION_PROVENANCES)}"
        )
    canonical_prov = provenance.strip()
    is_flag_gated = bool(flag_gated) or not bool(default_on)
    activation_mode = "flag_gated" if is_flag_gated else "default_on"
    effective_default_on = bool(default_on) and not is_flag_gated
    norm_event_type = str(event_type or "").strip().lower() or None
    try:
        from fractalpus.effective_work import (
            DECISION_CONTRACT_SCHEMA,
            DECISION_EFFECT_SCHEMA,
            evaluate_decision_effect_gates,
        )
        from fractalpus.octopus_ledger.emitter import record_organ_activation
    except ImportError:
        return None
    try:
        contract: dict[str, Any] = {
            "schema_version": DECISION_CONTRACT_SCHEMA,
            "producer_id": producer_id,
            "consumer_id": consumer_id,
            "identified_consumer": consumer_id,
            "default_on": effective_default_on,
            "activation_mode": activation_mode,
            "activation_mechanism": activation_mechanism,
            "provenance": canonical_prov,
        }
        effect: dict[str, Any] = {
            "schema_version": DECISION_EFFECT_SCHEMA,
            "producer_id": producer_id,
            "consumer_id": consumer_id,
            "identified_consumer": consumer_id,
            "default_on": effective_default_on,
            "activation_mode": activation_mode,
            "activation_mechanism": activation_mechanism,
            "provenance": canonical_prov,
            "behavioral_delta": (
                dict(behavioral_delta) if isinstance(behavioral_delta, dict) else behavioral_delta
            ),
            "crashed": bool(crashed),
            "invoked": True,
        }
        if is_flag_gated:
            contract["flag_gated"] = True
            effect["flag_gated"] = True
        clean_detail = dict(detail) if isinstance(detail, dict) else {}
        is_invoked_only = norm_event_type == "invoked"
        probe_record: dict[str, Any] = {
            "organ_id": producer_id,
            "capability_id": producer_id,
            "event_type": "invoked" if is_invoked_only else "effective",
            "state": "invoked" if is_invoked_only else "effective",
            "claimed_state": "INVOKED" if is_invoked_only else "EFFECTIVE",
            "provenance": canonical_prov,
            "invoked": True,
            "detail": clean_detail,
        }
        gate_result = evaluate_decision_effect_gates(
            probe_record,
            contract=contract,
            effect=effect,
        )
        if is_invoked_only:
            ledger_record = record_organ_activation(
                producer_id,
                phase=phase,
                event_type="invoked",
                invoked=True,
                effective=False,
                detail=clean_detail,
                ops_dir=ops_dir,
                kind="board_cell",
                provenance=canonical_prov,
                decision_contract=contract,
                decision_effect=effect,
            )
        else:
            ledger_record = record_organ_activation(
                producer_id,
                phase=phase,
                invoked=True,
                effective=(gate_result.get("effective_state") == "EFFECTIVE"),
                detail=clean_detail,
                ops_dir=ops_dir,
                kind="board_cell",
                provenance=canonical_prov,
                decision_contract=contract,
                decision_effect=effect,
            )
        return {
            "decision_contract": contract,
            "decision_effect": effect,
            "gate_result": {
                "effective_state": gate_result.get("effective_state"),
                "operational_credit": gate_result.get("operational_credit"),
                "gates": gate_result.get("gates"),
                "gate_failures": gate_result.get("gate_failures"),
                "downgraded": gate_result.get("downgraded"),
            },
            "provenance": canonical_prov,
            "emitted": ledger_record is not None,
            "ledger_record": ledger_record,
        }
    except (OSError, RuntimeError, ValueError):
        return None


def verify_common_hygiene(
    *,
    paths: Any = (),
    texts: Any = (),
    repo_root: str | pathlib.Path | None = None,
) -> dict[str, Any]:
    """Lazy hook delegating path normalization and hygiene checks to the verifier module."""
    from fractalpus.board_cells.board_common_hygiene_verifier import (
        verify_board_common_hygiene,
    )

    return verify_board_common_hygiene(paths=paths, texts=texts, repo_root=repo_root)

