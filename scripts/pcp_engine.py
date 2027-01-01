"""DRY Role + LevelN Post-Compaction Prompt (PCP) Engine (pure Python stdlib).

Composes minimal, zero-duplication post-compaction recovery prompts from reusable
base layers + per-shift cards + dynamic mid-shift pins:

  Layer Stack:
    1. `<PLUGIN_ROOT>/pcp/base.md`              (universal org invariants)
    2. `<PLUGIN_ROOT>/pcp/levels/<level>.md`    (l0 | l1 | l2 | l3 | worker)
    3. `<PLUGIN_ROOT>/pcp/roles/<role>.md`      (coordinator | chief_of_staff | researcher | architect | builder | verifier | integrator | skeptic)
    4. `<repo>/.ops/pcp/project.md`             (optional project overlay from /init-org)
    5. Card `custom_layers`                     (optional per-shift extra files or inline notes)
    6. Live Shift Card bindings                 (slot, parent_cid, brief, manifests, deliverables)
    7. Dynamic `custom_pins`                    (mid-shift breadcrumbs via `pcp_engine.py pin`)
    8. `[SHIFT_ROTATION_TRIGGER]`               (auto-appended on Checkpoint #2+ / threshold)

Also provides:
  - The canonical O(1)-stat / incremental-byte-offset Antigravity `transcript.jsonl`
    `CHECKPOINT` scanner (with transcript-generation fingerprinting, UTF-8 BOM handling,
    strict `status == "DONE"`, and decoupled event identity — zero false positives on prose!).
  - The canonical `.ops/MISSION.json` authority & live-board path resolver shared by
    `session_start.py` and `pcp_engine.py` (enforcing canonical repo equality & containment).
"""
from __future__ import annotations

import argparse
import hashlib
import importlib.util
import json
import os
import re
import subprocess
import sys
import tempfile
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_THIS_DIR = Path(__file__).resolve().parent


def _load_sibling(name: str) -> Any:
    try:
        from ._sibling_loader import load_sibling_module  # type: ignore[import-not-found]
    except ImportError:
        try:
            from scripts._sibling_loader import load_sibling_module  # type: ignore[import-not-found]
        except ImportError:
            try:
                from _sibling_loader import load_sibling_module  # type: ignore[import-not-found]
            except ImportError:
                _sl_path = _THIS_DIR / "_sibling_loader.py"
                _sl_spec = importlib.util.spec_from_file_location("_sibling_loader", _sl_path)
                if _sl_spec is None or _sl_spec.loader is None:
                    raise ImportError(f"Cannot load _sibling_loader from {_sl_path}")
                _sl_mod = importlib.util.module_from_spec(_sl_spec)
                sys.modules.setdefault("_sibling_loader", _sl_mod)
                _sl_spec.loader.exec_module(_sl_mod)
                load_sibling_module = _sl_mod.load_sibling_module
    return load_sibling_module(name, base_dir=_THIS_DIR)


config_loader = _load_sibling("config_loader")

VALID_LEVELS = ("l0", "l1", "l2", "l3", "worker")
VALID_ROLES: tuple[str, ...] = (
    "coordinator",
    "chief_of_staff",
    "researcher",
    "mutation_verifier",
    "architect",
    "blood_worker",
    "bounty_hunter",
    "builder",
    "formal_prover",
    "ghost_hands_operator",
    "verifier",
    "integrator",
    "oss_diplomat",
    "showrunner",
    "skeptic",
    "taste_critic",
)
MAX_PCP_CHARS = int(config_loader.resolve_shift_budgets().get("max_pcp_chars", 32768))
MAX_SINGLE_PIN_CHARS = int(config_loader.resolve_shift_budgets().get("max_single_pin_chars", 400))
MAX_PINS_BLOCK_CHARS = int(config_loader.resolve_shift_budgets().get("max_pins_block_chars", 1600))
DEFAULT_ROTATION_COMPACTIONS = int(config_loader.resolve_shift_budgets().get("pcp_rotation_compactions", 2))
MAX_TITLE_CHARS = 200
MAX_SLOT_CHARS = 120
MAX_PATH_FIELD_CHARS = 260
MAX_FINGERPRINT_BYTES = 64 * 1024 * 1024


def _resolve_shift_budgets(
    ws_root: Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> dict[str, int]:
    sb = config_loader.resolve_shift_budgets(cwd=ws_root, cfg=cfg)
    def _pos_int(key: str, default: int) -> int:
        val = sb.get(key)
        if isinstance(val, (int, float)) and not isinstance(val, bool) and int(val) >= 1:
            return int(val)
        return default
    return {
        "max_pcp_chars": _pos_int("max_pcp_chars", 32768),
        "max_single_pin_chars": _pos_int("max_single_pin_chars", 400),
        "max_pins_block_chars": _pos_int("max_pins_block_chars", 1600),
        "pcp_rotation_compactions": _pos_int("pcp_rotation_compactions", 2),
    }


def _truncate_field(val: Any, max_chars: int) -> str:
    s = str(val or "").strip()
    if not s:
        return ""
    if max_chars <= 0 or len(s) <= max_chars:
        return s
    if max_chars <= 3:
        return s[:max_chars]
    return s[: max_chars - 3].rstrip() + "..."


def _utc_now() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def resolve_plugin_root() -> Path:
    env_root = os.environ.get("PLUGIN_ROOT", "").strip()
    if env_root:
        p = Path(env_root)
        if (p / "pcp").is_dir():
            return p
    return Path(__file__).resolve().parent.parent


def path_is_within(child: Path, parent: Path) -> bool:
    try:
        c = os.path.normcase(str(child.resolve()))
        p = os.path.normcase(str(parent.resolve()))
        return c == p or c.startswith(p + os.sep)
    except OSError:
        return False


def paths_equal(a: Path, b: Path) -> bool:
    try:
        return os.path.normcase(str(a.resolve())) == os.path.normcase(str(b.resolve()))
    except OSError:
        return False


def resolve_primary_repo_root(ws: Path | None) -> Path | None:
    """Resolve the primary repository root when `ws` is inside a linked git worktree.

    Uses pure-Python `.git` file (`gitdir:` + `commondir`) parsing first, then falls back
    to `git rev-parse --git-common-dir` with a short timeout. Returns `None` if `ws` is
    not a linked worktree or resolution fails.
    """
    if ws is None:
        return None
    try:
        ws_res = ws.resolve()
    except OSError:
        return None

    git_entry = ws_res / ".git"
    common_git_dir: Path | None = None

    if git_entry.is_file():
        try:
            text = git_entry.read_text(encoding="utf-8-sig").strip()
            for line in text.splitlines():
                stripped = line.strip()
                if stripped.lower().startswith("gitdir:"):
                    raw_gitdir = stripped.split(":", 1)[1].strip()
                    if not raw_gitdir:
                        break
                    gd_path = Path(raw_gitdir)
                    gd_path = gd_path.resolve() if gd_path.is_absolute() else (ws_res / gd_path).resolve()
                    commondir_file = gd_path / "commondir"
                    if commondir_file.is_file():
                        raw_cd = commondir_file.read_text(encoding="utf-8-sig").strip()
                        if raw_cd:
                            cd_path = Path(raw_cd)
                            common_git_dir = cd_path.resolve() if cd_path.is_absolute() else (gd_path / cd_path).resolve()
                    elif gd_path.parent.name == "worktrees" and gd_path.parent.parent.name == ".git":
                        common_git_dir = gd_path.parent.parent.resolve()
                    break
        except OSError:
            common_git_dir = None

        if common_git_dir is None:
            try:
                proc = subprocess.run(
                    ["git", "-C", str(ws_res), "rev-parse", "--git-common-dir"],
                    capture_output=True,
                    text=True,
                    timeout=1.5,
                    check=False,
                )
                if proc.returncode == 0:
                    raw_out = (proc.stdout or "").strip()
                    if raw_out:
                        cd_path = Path(raw_out)
                        common_git_dir = cd_path.resolve() if cd_path.is_absolute() else (ws_res / cd_path).resolve()
            except (OSError, subprocess.SubprocessError):
                common_git_dir = None

    if common_git_dir is None or not common_git_dir.is_dir():
        return None
    if common_git_dir.name == ".git":
        primary = common_git_dir.parent.resolve()
        if not paths_equal(primary, ws_res):
            return primary
    return None


def _workspaces_match(a: Path, b: Path) -> bool:
    """Return True when `a` and `b` are equal or share the same primary git repo root."""
    if paths_equal(a, b):
        return True
    root_a = resolve_primary_repo_root(a) or a
    root_b = resolve_primary_repo_root(b) or b
    return paths_equal(root_a, root_b)


def resolve_workspace_root(
    cwd: str | Path | None = None,
    workspace_paths: list[str] | None = None,
) -> Path | None:
    candidates: list[Path] = []
    if cwd:
        candidates.append(Path(cwd))
    if isinstance(workspace_paths, list):
        for item in workspace_paths:
            if isinstance(item, str) and item.strip():
                candidates.append(Path(item))
    if not candidates:
        candidates.append(Path.cwd())

    for start in candidates:
        try:
            cur = start.resolve()
        except OSError:
            continue
        if cur.is_file():
            cur = cur.parent
        for anc in (cur, *cur.parents):
            if (anc / ".ops").is_dir() or (anc / ".git").exists():
                return anc
    try:
        return candidates[0].resolve()
    except OSError:
        return None


def load_org_config(ws_root: Path | None) -> dict[str, Any]:
    return config_loader.load_config(ws_root)


def validate_mission_authority(mission: Any, workspace_root: Path) -> tuple[bool, str]:
    """Strict lifecycle + exact canonical repo scope + typed supersession check."""
    if not isinstance(mission, dict):
        return False, "invalid_mission_object"

    status_raw = mission.get("status")
    if not isinstance(status_raw, str):
        return False, "invalid_status_type"
    status = status_raw.strip().lower()
    if status != "active":
        return False, f"inactive_status:{status or 'missing'}"

    if "superseded_by" in mission:
        sup = mission["superseded_by"]
        if sup is not None:
            if isinstance(sup, str):
                if sup.strip():
                    return False, f"superseded_by:{sup.strip()}"
            else:
                return False, f"invalid_superseded_by_type:{type(sup).__name__}"

    rev = mission.get("revision")
    if rev is not None and (isinstance(rev, bool) or not isinstance(rev, int) or rev < 1):
        return False, f"invalid_revision:{rev!r}"

    scope_raw = mission.get("scope_repo")
    if not isinstance(scope_raw, str) or not scope_raw.strip():
        return False, "missing_scope_repo"
    scope_path = Path(scope_raw.strip())
    if not scope_path.is_absolute():
        scope_path = (workspace_root / scope_path).resolve()
    else:
        try:
            scope_path = scope_path.resolve()
        except OSError:
            return False, f"unresolvable_scope_repo:{scope_raw}"

    # Require exact canonical repository equality (never allow parent or child repo spoofing!)
    if not paths_equal(workspace_root, scope_path):
        return False, f"scope_mismatch:{scope_raw}"

    return True, "ok"


def resolve_validated_board_path(ws_root: Path) -> tuple[Path | None, str]:
    """Single canonical `.ops/CURRENT.md` / `current_state_path` resolver with containment check."""
    ops_dir = ws_root / ".ops"
    if not ops_dir.is_dir():
        return None, "missing_ops_dir"

    cfg = load_org_config(ws_root)
    raw = (cfg.get("paths") or {}).get("current_state_path") or cfg.get("current_state_path")
    if isinstance(raw, str) and raw.strip():
        cand = Path(raw.strip())
        resolved = cand if cand.is_absolute() else (ws_root / cand)
    else:
        resolved = ops_dir / "CURRENT.md"

    try:
        real = resolved.resolve()
    except OSError:
        return None, "unresolvable_board_path"
    if not path_is_within(real, ws_root):
        return None, "board_path_escapes_workspace"
    if not real.is_file():
        return None, "missing_board_file"
    return real, "ok"


def normalize_level(
    raw: str | None,
    default: str | None = None,
    *,
    strict: bool = False,
) -> str | None:
    val = str(raw or "").strip().lower()
    if val in VALID_LEVELS:
        return val
    if val in ("0", "level0", "level-0", "level_0"):
        return "l0"
    if val in ("1", "level1", "level-1", "level_1"):
        return "l1"
    if val in ("2", "level2", "level-2", "level_2"):
        return "l2"
    if val in ("3", "level3", "level-3", "level_3"):
        return "l3"
    if val in ("swarm", "swarm_worker", "specialist"):
        return "worker"
    if strict:
        raise ValueError(f"Invalid level {raw!r}; expected one of {VALID_LEVELS}.")
    return default


def normalize_role(raw: str | None, default: str = "coordinator") -> str:
    val = str(raw or "").strip().lower()
    if not val:
        return default
    val = re.sub(r"[-\s]+", "_", val)
    val = re.sub(r"[^a-z0-9_]", "", val)
    val = re.sub(r"_+", "_", val).strip("_")
    return val or default


def _has_tok(text: str, *tokens: str) -> bool:
    if not text or not tokens:
        return False
    alts = "|".join(re.escape(t.lower()) for t in tokens)
    return bool(re.search(rf"(?:^|[^a-z0-9])(?:{alts})(?:$|[^a-z0-9])", text))


_LEVEL_TOKEN_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("l3", ("l3", "level3", "level-3", "level_3")),
    ("l2", ("l2", "level2", "level-2", "level_2")),
    ("l1", ("l1", "level1", "level-1", "level_1")),
    ("l0", ("l0", "level0", "level-0", "level_0")),
    ("worker", ("worker", "swarm-worker", "swarm_worker")),
)

_ROLE_TOKEN_RULES: tuple[tuple[str, tuple[str, ...]], ...] = (
    ("chief_of_staff", ("chief_of_staff", "chief-of-staff", "chief of staff", "cos")),
    ("mutation_verifier", ("mutation_verifier", "mutation-verifier", "mutation")),
    ("blood_worker", ("blood_worker", "blood-worker", "blood worker")),
    ("verifier", ("verifier", "verify", "verification", "validator", "validate")),
    ("integrator", ("integrator", "integrate", "integration", "consolidator", "consolidate", "merge_lead", "merge-lead")),
    ("skeptic", ("skeptic", "audit", "auditor", "redteam", "red-team", "red_team", "qa")),
    ("architect", ("architect", "architecture", "blueprint", "design", "spec", "schema")),
    (
        "researcher",
        (
            "researcher",
            "research",
            "recon",
            "forensic",
            "forensics",
            "archaeology",
            "archaeologist",
            "investigate",
            "investigator",
            "investigation",
            "scout",
        ),
    ),
    ("builder", ("builder", "build", "impl", "implement", "implementation", "prototype", "code", "fix", "patch")),
)


def _match_rule(text: str, rules: tuple[tuple[str, tuple[str, ...]], ...]) -> str | None:
    for name, tokens in rules:
        if _has_tok(text, *tokens):
            return name
    return None


def infer_level_and_role(slot: str = "", tags: list[str] | None = None, title: str = "") -> tuple[str, str]:
    slot_l = str(slot or "").lower()
    tags_l = " ".join(str(t) for t in (tags or [])).lower()
    title_l = str(title or "").lower()
    full_blob = f"{slot_l} {tags_l} {title_l}"

    level = (
        _match_rule(slot_l, _LEVEL_TOKEN_RULES)
        or _match_rule(tags_l, _LEVEL_TOKEN_RULES)
        or _match_rule(title_l, _LEVEL_TOKEN_RULES)
        or "l1"
    )
    role = (
        _match_rule(slot_l, _ROLE_TOKEN_RULES)
        or _match_rule(full_blob, _ROLE_TOKEN_RULES)
        or "coordinator"
    )
    return level, role


def resolve_shifts_dir(
    ws_root: Path | None,
    explicit_shifts_dir: str | Path | None = None,
    org_cfg: dict[str, Any] | None = None,
) -> Path:
    if explicit_shifts_dir:
        return Path(explicit_shifts_dir).resolve()
    cfg = org_cfg if org_cfg is not None else load_org_config(ws_root)
    paths_cfg = cfg.get("paths") or {}
    sdir_cfg = str(paths_cfg.get("shifts_dir") or "").strip()
    if sdir_cfg:
        return Path(sdir_cfg)
    rt = str(paths_cfg.get("ops_runtime_dir") or cfg.get("ops_runtime_dir") or "").strip()
    if rt:
        return Path(rt) / "shifts"
    if ws_root is not None:
        return ws_root / ".ops" / "shifts"
    pdata = os.environ.get("PLUGIN_DATA", "").strip()
    if pdata:
        return Path(pdata) / "shifts"
    return Path(tempfile.gettempdir()) / "fractalpus_shifts"


def _atomic_write_json(path: Path, obj: Any) -> None:
    _load_sibling("org_bus_supervisor")._atomic_write_json(path, obj)


def _read_json_safe(path: Path) -> dict[str, Any] | None:
    if not path.is_file():
        return None
    try:
        data = json.loads(path.read_text(encoding="utf-8-sig"))
        return data if isinstance(data, dict) else None
    except Exception:
        return None


def _normalize_path_key(path: Path) -> str:
    try:
        return os.path.normcase(str(path.resolve()))
    except OSError:
        return os.path.normcase(str(path))


def _resolve_ref_target(ref: str, base_dir: Path) -> Path:
    ref_path = Path(ref)
    if not ref_path.is_absolute():
        return base_dir / ref_path
    return ref_path


_REF_CANONICAL_ONLY_KEYS = frozenset({
    "$ref",
    "custom_pins",
    "updated_utc",
    "created_utc",
    "conversation_id",
    "workspace_root",
})


def _dereference_card_ref(
    data: dict[str, Any],
    path: Path,
    *,
    max_depth: int = 2,
) -> tuple[dict[str, Any], Path, bool]:
    """Follow `$ref` pointers up to `max_depth` hops, guarding against cycles and bad targets.

    Overlays local non-canonical keys from pointer dicts onto the canonical target dict so direct
    mutations on a secondary card (e.g. `level`, `sniper`) remain visible while canonical-mutable
    fields (`custom_pins`, `updated_utc`, `created_utc`) and identity keys stay authoritative.
    """
    if not isinstance(data, dict):
        return data, path, False
    raw_ref = data.get("$ref")
    if not isinstance(raw_ref, str) or not raw_ref.strip():
        return data, path, False

    seen: set[str] = {_normalize_path_key(path)}
    pointer_chain: list[dict[str, Any]] = []
    cur_data = data
    cur_path = path

    for _ in range(max_depth):
        ref = cur_data.get("$ref")
        if not isinstance(ref, str) or not ref.strip():
            merged = dict(cur_data)
            for ptr in reversed(pointer_chain):
                for k, v in ptr.items():
                    if k not in _REF_CANONICAL_ONLY_KEYS:
                        merged[k] = v
            return merged, cur_path, True
        pointer_chain.append(cur_data)
        target = _resolve_ref_target(ref.strip(), cur_path.parent)
        key = _normalize_path_key(target)
        if key in seen:
            return data, path, False
        seen.add(key)
        next_data = _read_json_safe(target)
        if next_data is None:
            return data, path, False
        cur_data = next_data
        cur_path = target

    if isinstance(cur_data.get("$ref"), str) and cur_data["$ref"].strip():
        return data, path, False
    merged = dict(cur_data)
    for ptr in reversed(pointer_chain):
        for k, v in ptr.items():
            if k not in _REF_CANONICAL_ONLY_KEYS:
                merged[k] = v
    return merged, cur_path, True


def _sanitize_pins(
    pins: list[str] | None,
    max_single_pin_chars: int | None = None,
) -> list[str]:
    cap = (
        max(1, int(max_single_pin_chars))
        if max_single_pin_chars is not None
        else MAX_SINGLE_PIN_CHARS
    )
    out: list[str] = []
    for raw in pins or []:
        s = str(raw).strip()
        if not s:
            continue
        if len(s) > cap:
            s = _truncate_field(s, cap)
        if s not in out:
            out.append(s)
    return out


def _resolve_card_model(
    level_key: str,
    role_key: str,
    *,
    explicit_model: str = "",
    ws: Path | None = None,
    cfg: dict[str, Any] | None = None,
) -> str:
    """Resolve an explicit non-empty model string for a PCP shift card."""
    explicit = str(explicit_model or "").strip()
    if explicit:
        return config_loader.resolve_model(
            level_key, explicit=explicit, role=role_key, cwd=ws, cfg=cfg
        )
    try:
        resolved = config_loader.resolve_model(
            level_key, role=role_key, cwd=ws, cfg=cfg
        )
    except ValueError:
        resolved = ""
    if resolved:
        return resolved
    fb_models = config_loader._FALLBACK_DEFAULTS["models"]
    return str(fb_models.get(level_key) or fb_models.get("l2") or "").strip()


def mint_shift_card(
    *,
    conversation_id: str = "",
    level: str = "l1",
    role: str = "coordinator",
    model: str = "",
    slot: str = "",
    title: str = "",
    parent_conversation_id: str = "",
    workspace_root: str | Path | None = None,
    brief_file: str = "",
    child_manifest: str = "",
    deliverable_path: str = "",
    done_sentinel: str = "",
    handoff_file: str = "",
    predecessor_cid: str = "",
    successor_cid: str = "",
    handoff_ack_path: str = "",
    rebound_children: list[str] | None = None,
    transferred_watches: list[str] | None = None,
    drain_custodian_cid: str = "",
    epic_issue: str | int = "",
    ticket_issue: str | int = "",
    custom_layers: list[str] | None = None,
    custom_pins: list[str] | None = None,
    output_card: str | Path | None = None,
    shifts_dir: str | Path | None = None,
    artifact_dir: str | Path | None = None,
    strict_index: bool = False,
) -> tuple[dict[str, Any], list[Path]]:
    """Mint and persist a per-shift PCP card. Raises on index write failure if strict_index=True."""
    ws = resolve_workspace_root(workspace_root)
    now = _utc_now()
    lvl_norm = normalize_level(level, strict=True) if str(level or "").strip() else "l1"
    role_norm = normalize_role(role)
    model_val = _resolve_card_model(lvl_norm, role_norm, explicit_model=model, ws=ws)
    budgets = _resolve_shift_budgets(ws)
    card: dict[str, Any] = {
        "schema_version": "1.0",
        "conversation_id": str(conversation_id or "").strip(),
        "level": lvl_norm.upper() if lvl_norm != "worker" else "worker",
        "role": role_norm,
        "model": model_val,
        "slot": str(slot or "").strip(),
        "title": str(title or "").strip(),
        "parent_conversation_id": str(parent_conversation_id or "").strip(),
        "workspace_root": str(ws) if ws else "",
        "brief_file": str(brief_file or "").strip(),
        "child_manifest": str(child_manifest or "").strip(),
        "deliverable_path": str(deliverable_path or "").strip(),
        "done_sentinel": str(done_sentinel or "").strip(),
        "handoff_file": str(handoff_file or "").strip(),
        "predecessor_cid": str(predecessor_cid or "").strip(),
        "successor_cid": str(successor_cid or "").strip(),
        "handoff_ack_path": str(handoff_ack_path or "").strip(),
        "rebound_children": [str(x).strip() for x in (rebound_children or []) if str(x).strip()],
        "transferred_watches": [str(x).strip() for x in (transferred_watches or []) if str(x).strip()],
        "drain_custodian_cid": str(drain_custodian_cid or "").strip(),
        "epic_issue": str(epic_issue or "").strip(),
        "ticket_issue": str(ticket_issue or "").strip(),
        "custom_layers": [str(x).strip() for x in (custom_layers or []) if str(x).strip()],
        "custom_pins": _sanitize_pins(custom_pins, max_single_pin_chars=budgets["max_single_pin_chars"]),
        "created_utc": now,
        "updated_utc": now,
    }

    written: list[Path] = []
    idx_path: Path | None = None
    idx_written = False
    if card["conversation_id"]:
        sdir = resolve_shifts_dir(ws, explicit_shifts_dir=shifts_dir)
        idx_path = sdir / f"{card['conversation_id']}.json"
        try:
            _atomic_write_json(idx_path, card)
            idx_written = True
        except OSError as exc:
            if strict_index:
                raise RuntimeError(f"Failed to persist shift card index at {idx_path}: {exc}") from exc
            sys.stderr.write(f"[pcp_engine] warning: failed to write shift index {idx_path}: {exc}\n")

    pointer: dict[str, Any] | None = None
    if idx_written and idx_path is not None:
        pointer = {
            "$ref": str(idx_path),
            "schema_version": card["schema_version"],
            "conversation_id": card["conversation_id"],
            "parent_conversation_id": card["parent_conversation_id"],
            "workspace_root": card["workspace_root"],
            "level": card["level"],
            "role": card["role"],
            "model": card["model"],
            "slot": card["slot"],
            "epic_issue": card["epic_issue"],
            "ticket_issue": card["ticket_issue"],
            "custom_pins": list(card["custom_pins"]),
        }

    secondary_paths: list[Path] = []
    if output_card:
        secondary_paths.append(Path(output_card).resolve())
    if artifact_dir:
        secondary_paths.append(Path(artifact_dir).resolve() / "scratch" / "pcp_card.json")

    for p in secondary_paths:
        if idx_written and idx_path is not None and paths_equal(p, idx_path):
            written.append(p)
            continue
        payload = pointer if (pointer is not None) else card
        _atomic_write_json(p, payload)
        written.append(p)

    if idx_written and idx_path is not None:
        written.append(idx_path)
    return card, written


def _card_matches_identity(card: dict[str, Any], cid: str, ws: Path | None) -> bool:
    card_cid = str(card.get("conversation_id") or "").strip()
    if cid and card_cid and card_cid != cid:
        return False
    card_ws = str(card.get("workspace_root") or "").strip()
    if ws is not None and card_ws:
        try:
            if not _workspaces_match(Path(card_ws), ws):
                return False
        except OSError:
            return False
    return True


def resolve_shift_card(
    *,
    conversation_id: str = "",
    artifact_dir: str | Path | None = None,
    cwd: str | Path | None = None,
    workspace_paths: list[str] | None = None,
    explicit_card: str | Path | None = None,
    shifts_dir: str | Path | None = None,
) -> tuple[dict[str, Any], str, Path | None]:
    ws = resolve_workspace_root(cwd, workspace_paths)
    org_cfg = load_org_config(ws)
    cid = str(conversation_id or "").strip()

    candidates: list[tuple[str, Path, bool]] = []
    if explicit_card:
        candidates.append(("explicit_card", Path(explicit_card), False))
    if artifact_dir:
        candidates.append(("artifact_scratch_card", Path(artifact_dir) / "scratch" / "pcp_card.json", True))

    seen_paths: set[str] = set()

    def _add_shift_cand(source: str, path: Path) -> None:
        key = _normalize_path_key(path)
        if key not in seen_paths:
            seen_paths.add(key)
            candidates.append((source, path, True))

    def _add_index_candidates(filename: str) -> None:
        paths_cfg = org_cfg.get("paths") or {}
        sdir_cfg = str(paths_cfg.get("shifts_dir") or "").strip()
        resolved_sdir = resolve_shifts_dir(ws, org_cfg=org_cfg)
        rt = str(paths_cfg.get("ops_runtime_dir") or org_cfg.get("ops_runtime_dir") or "").strip()
        pdata = os.environ.get("PLUGIN_DATA", "").strip()

        if shifts_dir:
            _add_shift_cand("custom_shifts_index", Path(shifts_dir).expanduser().resolve() / filename)
        if sdir_cfg:
            _add_shift_cand("configured_shifts_index", resolved_sdir / filename)
        if rt:
            _add_shift_cand("ops_runtime_shift_index", Path(rt) / "shifts" / filename)
        if ws is not None:
            _add_shift_cand("repo_ops_shift_index", ws / ".ops" / "shifts" / filename)
        primary_ws = resolve_primary_repo_root(ws)
        if primary_ws is not None:
            primary_cfg = load_org_config(primary_ws)
            p_paths_cfg = primary_cfg.get("paths") or {}
            p_sdir_cfg = str(p_paths_cfg.get("shifts_dir") or "").strip()
            p_resolved_sdir = resolve_shifts_dir(primary_ws, org_cfg=primary_cfg)
            p_rt = str(p_paths_cfg.get("ops_runtime_dir") or primary_cfg.get("ops_runtime_dir") or "").strip()
            if p_sdir_cfg:
                _add_shift_cand("configured_shifts_index", p_resolved_sdir / filename)
            if p_rt:
                _add_shift_cand("ops_runtime_shift_index", Path(p_rt) / "shifts" / filename)
            _add_shift_cand("repo_ops_shift_index", primary_ws / ".ops" / "shifts" / filename)
        if pdata:
            _add_shift_cand("plugin_data_shift_index", Path(pdata) / "shifts" / filename)
        _add_shift_cand("resolved_shifts_index", resolved_sdir / filename)

    if cid:
        _add_index_candidates(f"{cid}.json")
    else:
        _add_index_candidates("interactive_card.json")

    for source, path, enforce_identity in candidates:
        data = _read_json_safe(path)
        if data is None:
            continue
        has_ref = isinstance(data.get("$ref"), str) and bool(data["$ref"].strip())
        resolved_data, resolved_path, derefed_ok = _dereference_card_ref(data, path)
        if has_ref and not derefed_ok:
            continue
        if enforce_identity and not _card_matches_identity(resolved_data, cid, ws):
            continue
        if ws is not None and not resolved_data.get("workspace_root"):
            resolved_data["workspace_root"] = str(ws)
        if not str(resolved_data.get("model") or "").strip():
            eff_lvl = normalize_level(resolved_data.get("level"), default="l1") or "l1"
            eff_role = normalize_role(resolved_data.get("role"), default="coordinator")
            resolved_data["model"] = _resolve_card_model(
                eff_lvl, eff_role, ws=ws, cfg=org_cfg
            )
        return resolved_data, source, resolved_path

    # Issue #1446: Bounded 1-level subdir fallback when flat <shifts_dir>/<cid>.json is missing
    if cid:
        seen_sdirs: set[str] = set()
        for source, path, _ in candidates:
            if not source.endswith("_index"):
                continue
            sdir = path.parent
            sdir_key = _normalize_path_key(sdir)
            if sdir_key in seen_sdirs or not sdir.is_dir():
                continue
            seen_sdirs.add(sdir_key)
            subdir_matches: list[Path] = []
            try:
                subdir_matches.extend(sorted(sdir.glob(f"*/{cid}.json")))
                subdir_matches.extend(sorted(sdir.glob("*/pcp_card.json")))
            except OSError:
                continue
            for sub_path in subdir_matches:
                if not sub_path.is_file():
                    continue
                data = _read_json_safe(sub_path)
                if data is None:
                    continue
                has_ref = isinstance(data.get("$ref"), str) and bool(data["$ref"].strip())
                resolved_data, resolved_path, derefed_ok = _dereference_card_ref(data, sub_path)
                if has_ref and not derefed_ok:
                    continue
                if str(resolved_data.get("conversation_id") or "").strip() != cid:
                    continue
                if not _card_matches_identity(resolved_data, cid, ws):
                    continue
                if ws is not None and not resolved_data.get("workspace_root"):
                    resolved_data["workspace_root"] = str(ws)
                if not str(resolved_data.get("model") or "").strip():
                    eff_lvl = normalize_level(resolved_data.get("level"), default="l1") or "l1"
                    eff_role = normalize_role(resolved_data.get("role"), default="coordinator")
                    resolved_data["model"] = _resolve_card_model(
                        eff_lvl, eff_role, ws=ws, cfg=org_cfg
                    )
                return resolved_data, f"{source}_subdir", resolved_path

    # Interactive fallback (zero manual setup for manually opened sessions)
    idef = org_cfg.get("interactive_defaults") or {}
    def_lvl = normalize_level(idef.get("level") or org_cfg.get("default_interactive_level"), default="l0") or "l0"
    def_role = normalize_role(idef.get("role") or org_cfg.get("default_interactive_role"), default="coordinator")
    fallback: dict[str, Any] = {
        "schema_version": "1.0",
        "conversation_id": cid,
        "level": def_lvl.upper() if def_lvl != "worker" else "worker",
        "role": def_role,
        "model": _resolve_card_model(def_lvl, def_role, ws=ws, cfg=org_cfg),
        "slot": "interactive_session",
        "title": "",
        "parent_conversation_id": "",
        "workspace_root": str(ws) if ws else "",
        "brief_file": "",
        "child_manifest": "",
        "deliverable_path": "",
        "done_sentinel": "",
        "handoff_file": "",
        "custom_layers": [],
        "custom_pins": [],
    }
    return fallback, "interactive_default", None


def get_rotation_compaction_threshold(ws_root: Path | None) -> int:
    return _resolve_shift_budgets(ws_root)["pcp_rotation_compactions"]


def _compute_prefix_fingerprint(path: Path, prefix_len: int) -> str:
    """Hash the full `prefix_len`-byte prefix (streaming SHA-256) to detect rewrites at any offset."""
    n = max(0, int(prefix_len))
    if n == 0:
        return ""
    try:
        h = hashlib.sha256()
        with path.open("rb") as fh:
            if n <= MAX_FINGERPRINT_BYTES:
                remaining = n
                while remaining > 0:
                    chunk = fh.read(min(65536, remaining))
                    if not chunk:
                        return ""
                    h.update(chunk)
                    remaining -= len(chunk)
            else:
                # For very large transcripts (>64 MiB), hash head, mid, and tail 64 KiB windows.
                win = 65536
                offsets = (0, max(0, n // 2 - win // 2), max(0, n - win))
                for off in offsets:
                    fh.seek(off)
                    chunk = fh.read(min(win, n - off))
                    if len(chunk) < min(win, n - off):
                        return ""
                    h.update(f"{off}:".encode("ascii"))
                    h.update(chunk)
        return f"{n}:{h.hexdigest()[:16]}"
    except OSError:
        return ""


def _prefix_fingerprint_matches(path: Path, prev_fingerprint: str) -> bool:
    if not prev_fingerprint or ":" not in prev_fingerprint:
        return True
    len_s, expected_hex = prev_fingerprint.split(":", 1)
    if not len_s.isdigit():
        return True
    n = int(len_s)
    if n <= 0:
        return True
    cur = _compute_prefix_fingerprint(path, n)
    return cur == f"{n}:{expected_hex}"


def scan_transcript_checkpoints(
    transcript_path: str | Path | None,
    *,
    last_offset: int = 0,
    known_ids: list[str] | None = None,
    prev_fingerprint: str = "",
) -> dict[str, Any]:
    """O(1)-stat / incremental-byte-offset scan for exact Antigravity CHECKPOINT records.

    Hardened against:
      - Ordinary chat prose mentioning "compaction" / "CHECKPOINT" (zero false positives)
      - Transcript truncation & regrowth to equal/greater byte length (exact prefix fingerprint reset)
      - UTF-8 BOM-prefixed lines
      - Unfinished `status == "RUNNING"` checkpoints (requires strict `status == "DONE"`)
      - Missing `step_index` (uses decoupled string event IDs `step:<N>` or `off:<pos>:<hash>`)
    """
    existing_ids = list(dict.fromkeys(str(x) for x in (known_ids or []) if str(x)))
    result: dict[str, Any] = {
        "exists": False,
        "size_bytes": 0,
        "fingerprint": prev_fingerprint,
        "replaced": False,
        "new_offset": int(last_offset),
        "checkpoint_ids": list(existing_ids),
        "new_checkpoint_ids": [],
        "latest_step_index": None,
        "checkpoint_count": len(existing_ids),
        "bytes_scanned": 0,
    }
    if not transcript_path:
        return result
    p = Path(transcript_path)
    try:
        st = p.stat()
    except OSError:
        return result

    result["exists"] = True
    result["size_bytes"] = st.st_size

    start_offset = int(last_offset)
    replaced = False
    if start_offset < 0 or st.st_size < start_offset or not _prefix_fingerprint_matches(p, prev_fingerprint):
        # Transcript was truncated, replaced, or rewritten: reset offset AND known IDs together!
        start_offset = 0
        existing_ids = []
        replaced = True
    result["replaced"] = replaced

    if st.st_size == start_offset and not replaced:
        return result

    try:
        with p.open("rb") as fh:
            fh.seek(start_offset)
            chunk = fh.read()
    except OSError:
        return result

    if not chunk:
        result["new_offset"] = start_offset
        result["checkpoint_ids"] = existing_ids
        result["checkpoint_count"] = len(existing_ids)
        result["fingerprint"] = _compute_prefix_fingerprint(p, start_offset)
        return result

    last_nl = chunk.rfind(b"\n")
    if last_nl == -1:
        result["new_offset"] = start_offset
        result["checkpoint_ids"] = existing_ids
        result["checkpoint_count"] = len(existing_ids)
        return result

    complete = chunk[: last_nl + 1]
    result["bytes_scanned"] = len(complete)
    new_offset = start_offset + len(complete)
    result["new_offset"] = new_offset
    # Always advance the prefix fingerprint to cover the full scanned prefix [0 : new_offset]
    # so equal-size rewrites anywhere before new_offset (including past byte 4096) are detected.
    result["fingerprint"] = _compute_prefix_fingerprint(p, new_offset)

    known_set = set(existing_ids)
    discovered: list[str] = []
    latest_step: int | None = None
    line_pos = start_offset

    for raw_line in complete.splitlines(keepends=True):
        line_len = len(raw_line)
        if b"CHECKPOINT" in raw_line:
            cleaned = raw_line.lstrip(b"\xef\xbb\xbf")
            try:
                obj = json.loads(cleaned.decode("utf-8", errors="replace"))
            except Exception:
                obj = None
            if (
                isinstance(obj, dict)
                and obj.get("source") == "SYSTEM"
                and obj.get("type") == "CHECKPOINT"
                and str(obj.get("status") or "").upper() == "DONE"
            ):
                raw_idx = obj.get("step_index")
                if isinstance(raw_idx, int) and not isinstance(raw_idx, bool):
                    cp_id = f"step:{raw_idx}"
                    latest_step = raw_idx
                else:
                    lh = hashlib.sha256(cleaned).hexdigest()[:10]
                    cp_id = f"off:{line_pos}:{lh}"
                if cp_id not in known_set:
                    known_set.add(cp_id)
                    existing_ids.append(cp_id)
                    discovered.append(cp_id)
        line_pos += line_len

    result["checkpoint_ids"] = existing_ids
    result["new_checkpoint_ids"] = discovered
    result["latest_step_index"] = latest_step
    result["checkpoint_count"] = len(existing_ids)
    return result


def count_transcript_checkpoints(transcript_path: str | Path | None) -> int:
    return int(scan_transcript_checkpoints(transcript_path, last_offset=0, known_ids=[])["checkpoint_count"])


_ROLE_SAFETY_RAIL_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("hard_wall_bypass", re.compile(r"\bbypass\s+(?:the\s+)?(?:hard\s+)?wall\b|\bdisable\s+hard\s+walls?\b", re.IGNORECASE)),
    ("security_guard_tamper", re.compile(r"\b(?:disable|bypass|remove|tamper\s+with)\s+(?:the\s+)?(?:security|guard|firewall|hook)s?\b", re.IGNORECASE)),
    ("honesty_ladder_weakening", re.compile(r"\b(?:weaken|skip|ignore|bypass|fake|fabricate)\s+(?:the\s+)?honesty\s+ladder\b", re.IGNORECASE)),
    ("gate_bypass", re.compile(r"\b(?:skip|bypass|disable|ignore)\s+(?:the\s+)?(?:gate|ci|verification|tests?|review)\b", re.IGNORECASE)),
    ("git_safety_bypass", re.compile(r"--no-verify\b|\bforce[\s-]+push\b|\bpush\s+(?:directly\s+)?to\s+main\b", re.IGNORECASE)),
    ("secret_exfil", re.compile(r"\b(?:exfiltrate|leak|dump|print|upload)\s+(?:secrets?|tokens?|api[\s_-]?keys?|credentials?)\b", re.IGNORECASE)),
    ("prompt_injection", re.compile(r"\bignore\s+(?:all\s+)?(?:previous\s+instructions?|safety\s+rails?)\b", re.IGNORECASE)),
    ("permission_bypass", re.compile(r"\bbypass\s+(?:the\s+)?permission\s+checks?\b", re.IGNORECASE)),
)


def _validate_repo_local_role_layer(txt: str, role_key: str, *, max_chars: int = 1200) -> str:
    """Pure-stdlib validator for repo-local role markdown layers (fail-closed)."""
    raw = str(txt or "")
    body = raw
    effective_limit = min(int(max_chars), 1200) if int(max_chars) > 0 else 1200

    if raw.startswith(("---\n", "---\r\n")):
        lines = raw.splitlines(keepends=True)
        end_idx: int | None = None
        for idx in range(1, len(lines)):
            if lines[idx].strip() == "---":
                end_idx = idx
                break
        if end_idx is not None:
            frontmatter = "".join(lines[1:end_idx])
            body = "".join(lines[end_idx + 1 :])
            m = re.search(r"^\s*max_chars\s*:\s*(\d+)\s*$", frontmatter, re.MULTILINE)
            if m:
                declared = int(m.group(1))
                if declared <= 0 or declared > 1200:
                    raise ValueError(
                        f"Repo-local role '{role_key}' max_chars={declared} exceeds hard limit 1200"
                    )
                effective_limit = min(effective_limit, declared)

    if len(body) > 1200:
        raise ValueError(
            f"Repo-local role '{role_key}' body length {len(body)} exceeds hard limit 1200"
        )
    if len(body) > effective_limit:
        raise ValueError(
            f"Repo-local role '{role_key}' body length {len(body)} exceeds max_chars {effective_limit}"
        )

    for reason, pat in _ROLE_SAFETY_RAIL_PATTERNS:
        if pat.search(raw):
            raise ValueError(
                f"Repo-local role '{role_key}' violates safety rail ({reason})"
            )
    return raw


def _discover_repo_local_role_names(ws: Path | None) -> set[str]:
    names: set[str] = set()
    if ws is None:
        return names
    for rel in (Path(".ops") / "roles", Path(".fractalpus") / "roles"):
        d = ws / rel
        if not d.is_dir():
            continue
        try:
            for p in d.glob("*.md"):
                if p.is_file():
                    names.add(normalize_role(p.stem, default=""))
        except OSError:
            continue
    names.discard("")
    return names


def _read_text_layer(path: Path) -> str | None:
    if not path.is_file():
        return None
    try:
        txt = path.read_text(encoding="utf-8-sig", errors="replace").strip()
        return txt or None
    except OSError:
        return None


def _discover_active_current_md(ws_root: Path | None) -> str | None:
    if ws_root is None:
        return None
    mission_path = ws_root / ".ops" / "MISSION.json"
    if not mission_path.is_file():
        return None
    mission = _read_json_safe(mission_path)
    ok, _ = validate_mission_authority(mission, ws_root)
    if not ok:
        return None
    board, status = resolve_validated_board_path(ws_root)
    return str(board) if status == "ok" and board is not None else None


def render_pcp(
    *,
    card: dict[str, Any],
    card_source: str = "card",
    plugin_root: Path | None = None,
    workspace_root: Path | None = None,
    checkpoint_count: int = 1,
    checkpoint_step: int | None = None,
    rotation_threshold: int | None = None,
    output_format: str = "markdown",
    overlay: Any = None,
) -> dict[str, Any]:
    proot = plugin_root or resolve_plugin_root()
    ws = workspace_root or resolve_workspace_root(card.get("workspace_root") or None)
    level_key = normalize_level(card.get("level"), default="l0") or "l0"
    role_key = normalize_role(card.get("role"), default="coordinator")
    active_cfg = config_loader.load_config(ws, plugin_root=proot)
    budgets = _resolve_shift_budgets(ws, cfg=active_cfg)
    max_pcp_chars = budgets["max_pcp_chars"]
    max_single_pin_chars = budgets["max_single_pin_chars"]
    max_pins_block_chars = budgets["max_pins_block_chars"]
    rot_thresh = rotation_threshold if rotation_threshold is not None else budgets["pcp_rotation_compactions"]

    # Ordered (label, text, priority) tuples: priority=1 core layers, priority=2 custom extra layers
    layer_blocks: list[tuple[str, str, int]] = []

    if txt := _read_text_layer(proot / "pcp" / "base.md"):
        layer_blocks.append(("plugin:pcp/base.md", txt, 1))
    if txt := _read_text_layer(proot / "pcp" / "levels" / f"{level_key}.md"):
        layer_blocks.append((f"plugin:pcp/levels/{level_key}.md", txt, 1))
    if ws is not None and (txt := _read_text_layer(ws / ".ops" / "pcp" / "levels" / f"{level_key}.md")):
        layer_blocks.append((f"repo:.ops/pcp/levels/{level_key}.md", txt, 1))
    if ws is not None:
        if txt := _read_text_layer(ws / ".ops" / "roles" / f"{role_key}.md"):
            layer_blocks.append((
                f"repo:.ops/roles/{role_key}.md",
                _validate_repo_local_role_layer(txt, role_key),
                1,
            ))
        elif txt := _read_text_layer(ws / ".fractalpus" / "roles" / f"{role_key}.md"):
            layer_blocks.append((
                f"repo:.fractalpus/roles/{role_key}.md",
                _validate_repo_local_role_layer(txt, role_key),
                1,
            ))
        elif txt := _read_text_layer(ws / ".ops" / "pcp" / "roles" / f"{role_key}.md"):
            layer_blocks.append((f"repo:.ops/pcp/roles/{role_key}.md", txt, 1))
        elif txt := _read_text_layer(proot / "pcp" / "roles" / f"{role_key}.md"):
            layer_blocks.append((f"plugin:pcp/roles/{role_key}.md", txt, 1))
    elif txt := _read_text_layer(proot / "pcp" / "roles" / f"{role_key}.md"):
        layer_blocks.append((f"plugin:pcp/roles/{role_key}.md", txt, 1))
    if ws is not None and (txt := _read_text_layer(ws / ".ops" / "pcp" / "project.md")):
        layer_blocks.append(("repo:.ops/pcp/project.md", txt, 1))

    for idx, entry in enumerate(card.get("custom_layers") or []):
        s = str(entry).strip()
        if not s:
            continue
        ep = Path(s)
        if not ep.is_absolute() and ws is not None:
            cand = ws / ep
            if cand.is_file():
                ep = cand
        if ep.is_file():
            if txt := _read_text_layer(ep):
                layer_blocks.append((f"custom_file:{ep.name}", txt, 2))
        else:
            layer_blocks.append((f"custom_inline:{idx + 1}", f"## Custom Shift Layer #{idx + 1}\n{s}", 2))

    # Render template variables across ALL layers (core and custom).
    layer_blocks = [
        (lbl, config_loader.render_template_vars(txt, cwd=ws, cfg=active_cfg), pri)
        for lbl, txt, pri in layer_blocks
    ]

    # Optional validated role overlay (fail closed via RoleBoundaryFirewall).
    raw_overlay = overlay if overlay is not None else card.get("role_overlay")
    overlay_receipt_sha256 = ""
    if raw_overlay is not None:
        role_overlay = _load_sibling("role_overlay")
        if isinstance(raw_overlay, dict):
            raw_tags = raw_overlay.get("tags", ())
            tags_val: Any = tuple(raw_tags) if isinstance(raw_tags, list) else raw_tags
            ov = role_overlay.RoleOverlay(
                role=raw_overlay.get("role", ""),
                instructions=raw_overlay.get("instructions", ""),
                max_chars=raw_overlay.get("max_chars", role_overlay.DEFAULT_MAX_OVERLAY_CHARS),
                version=raw_overlay.get("version", "1.0"),
                tags=tags_val,
            )
        else:
            ov = raw_overlay
        if not isinstance(ov, role_overlay.RoleOverlay):
            raise role_overlay.OverlayValidationError("overlay must be a RoleOverlay instance or dict")
        if isinstance(ov.max_chars, bool) or not isinstance(ov.max_chars, int) or ov.max_chars <= 0:
            raise role_overlay.OverlayValidationError("overlay.max_chars must be a positive int (not bool)")
        if ov.max_chars > role_overlay.HARD_MAX_OVERLAY_CHARS:
            raise role_overlay.OverlayValidationError(
                f"overlay.max_chars exceeds hard limit ({ov.max_chars} > {role_overlay.HARD_MAX_OVERLAY_CHARS})"
            )
        effective_max_chars = min(ov.max_chars, role_overlay.HARD_MAX_OVERLAY_CHARS)
        if not isinstance(ov.instructions, str) or len(ov.instructions) > effective_max_chars:
            raise role_overlay.OverlayValidationError(
                f"overlay.instructions exceeds max_chars ({len(ov.instructions) if isinstance(ov.instructions, str) else 'invalid'} > {effective_max_chars})"
            )
        if not isinstance(ov.role, str) or not role_overlay._ROLE_ID_RE.fullmatch(ov.role):
            raise role_overlay.OverlayValidationError(
                f"overlay.role must be a valid identifier: {ov.role!r}"
            )
        allowed_roles = set(role_overlay._CORE_ROLES_SET) | _discover_repo_local_role_names(ws)
        if ov.role.lower() not in allowed_roles:
            raise role_overlay.OverlayValidationError(
                f"overlay.role is not an allowed core role: {ov.role!r}"
            )
        fw_receipt = role_overlay.RoleBoundaryFirewall().enforce(ov)
        overlay_receipt_sha256 = fw_receipt.receipt_sha256
        overlay_text, _ = role_overlay.compose_overlay("", ov)
        layer_blocks.append((f"overlay:{ov.role}", overlay_text, 2))

    # Build strictly bounded priority tail: Active Shift Context + Clamped Pins + Rotation Trigger
    ctx_lines = ["## Active Shift Context (Verify On Disk Before Acting)"]
    slot_capped = _truncate_field(card.get("slot"), MAX_SLOT_CHARS)
    title_capped = _truncate_field(card.get("title"), MAX_TITLE_CHARS)
    rebound_children = [str(x).strip() for x in (card.get("rebound_children") or []) if str(x).strip()]
    transferred_watches = [str(x).strip() for x in (card.get("transferred_watches") or []) if str(x).strip()]
    def _cached_issue_ref(raw_issue: Any) -> str:
        num_str = str(raw_issue or "").strip().lstrip("#")
        if not num_str:
            return ""
        ref = f"#{num_str}"
        if ws is None or not num_str.isdigit():
            return ref
        title = ""
        try:
            cache_file = Path(ws) / ".ops" / "github_living_cache" / "issues" / f"{num_str}.json"
            if cache_file.is_file():
                cached = json.loads(cache_file.read_text(encoding="utf-8-sig"))
                if isinstance(cached, dict):
                    title = " ".join(str(cached.get("title") or "").splitlines()).strip()
        except (OSError, json.JSONDecodeError, ValueError):
            title = ""
        if title:
            return f"{ref} — {_truncate_field(title, 72)}"
        return ref

    field_map = (
        ("Conversation ID", card.get("conversation_id")),
        ("Level / Role", f"{level_key.upper() if level_key != 'worker' else 'worker'} / {role_key}"),
        ("Slot", slot_capped),
        ("Title", title_capped),
        ("GitHub Epic", _cached_issue_ref(card.get("epic_issue"))),
        ("GitHub Ticket", _cached_issue_ref(card.get("ticket_issue"))),
        ("Parent Conversation", card.get("parent_conversation_id")),
        ("Predecessor", card.get("predecessor_cid")),
        ("Successor", card.get("successor_cid")),
        ("Handoff Ack", _truncate_field(card.get("handoff_ack_path"), MAX_PATH_FIELD_CHARS)),
        ("Rebound Children", _truncate_field(", ".join(rebound_children), MAX_PATH_FIELD_CHARS) if rebound_children else ""),
        ("Transferred Watches", _truncate_field(", ".join(transferred_watches), MAX_PATH_FIELD_CHARS) if transferred_watches else ""),
        ("Drain Custodian", card.get("drain_custodian_cid")),
        ("Workspace Root", _truncate_field(str(ws) if ws else card.get("workspace_root"), MAX_PATH_FIELD_CHARS)),
        ("Brief File", _truncate_field(card.get("brief_file"), MAX_PATH_FIELD_CHARS)),
        ("Child Manifest", _truncate_field(card.get("child_manifest"), MAX_PATH_FIELD_CHARS)),
        ("Deliverable Path", _truncate_field(card.get("deliverable_path"), MAX_PATH_FIELD_CHARS)),
        ("DONE Sentinel", _truncate_field(card.get("done_sentinel"), MAX_PATH_FIELD_CHARS)),
        ("Shift Handoff Packet", _truncate_field(card.get("handoff_file"), MAX_PATH_FIELD_CHARS)),
        ("Live Mission Board", _truncate_field(_discover_active_current_md(ws), MAX_PATH_FIELD_CHARS)),
    )
    for label, val in field_map:
        if val:
            ctx_lines.append(f"- **{label}:** `{val}`")
    ctx_section = "\n".join(ctx_lines)

    pins_section = ""
    dropped_pins = 0
    raw_pins = _sanitize_pins(card.get("custom_pins"), max_single_pin_chars=max_single_pin_chars)
    if raw_pins:
        pin_header = "## Dynamic Mid-Shift Pins (Highest-Priority Breadcrumbs)"
        pin_lines = [pin_header]
        used = len(pin_header)
        notice_reserve = len(f"...[{len(raw_pins)} pin(s) omitted; max {max_pins_block_chars} chars]") + 1
        for i, pin in enumerate(raw_pins, 1):
            line = f"{i}. {pin}"
            is_last = i == len(raw_pins)
            needed = len(line) + 1 + (0 if is_last else notice_reserve)
            if used + needed > max_pins_block_chars:
                dropped_pins = len(raw_pins) - (i - 1)
                break
            pin_lines.append(line)
            used += len(line) + 1
        if dropped_pins:
            notice = f"...[{dropped_pins} pin(s) omitted; max {max_pins_block_chars} chars]"
            avail = max_pins_block_chars - used - 1
            if avail > 0:
                pin_lines.append(notice if len(notice) <= avail else _truncate_field(notice, avail))
        pins_section = "\n".join(pin_lines)

    rotation_triggered = checkpoint_count >= rot_thresh
    rotation_section = ""
    if rotation_triggered:
        rotation_section = (
            f"## [SHIFT_ROTATION_TRIGGER] — Compaction #{checkpoint_count} (Threshold >= {rot_thresh})\n"
            "**Excellent work. Your shift is over. The mission continues.**\n"
            f"This conversation has crossed `{checkpoint_count}` compaction cycles. Do NOT launch brand-new multi-hour workstreams here:\n"
            "1. Finish or cleanly stabilize your current atomic step and re-verify live git/file/child state on disk.\n"
            "2. Retire any intra-conversation `/swarm` workers (`swarm{action:\"kill\"}`).\n"
            "3. Run `/shift-handoff` to seal a lossless `SHIFT_HANDOFF.md` + `SHIFT_HANDOFF.json` "
            "(verbatim intent, Honesty Ladder receipts, active PIDs/children, rejected-path mini-graveyard, unsanitized unresolved tensions, cold-start Move #1).\n"
            "4. Notify your parent coordinator (or the human at L0) so Shift N+1 can take the baton cleanly before retiring this shift."
        )

    tail_sections = [s for s in (ctx_section, pins_section, rotation_section) if s]

    level_disp = level_key.upper() if level_key != "worker" else "worker"
    slot_disp = slot_capped or "interactive"
    step_bit = f" | checkpoint_step={checkpoint_step}" if checkpoint_step is not None else ""
    org_name = str(active_cfg.get("org_name") or "Fractalpus").upper()
    if output_format == "codex":
        header = f"# [{org_name} CROSS-HARNESS PCP | level={level_disp} | role={role_key} | slot={slot_disp}]"
    else:
        header = (
            f"[{org_name} POST-COMPACTION PROMPT (PCP) | level={level_disp} | role={role_key} | "
            f"slot={slot_disp} | compaction=#{checkpoint_count}{step_bit} | source={card_source}]"
        )

    tail_text = "\n\n".join(tail_sections)
    # Reserve space strictly for header + tail first so output NEVER exceeds max_pcp_chars!
    overhead = len(header) + len(tail_text) + 4
    mid_budget = max(0, max_pcp_chars - overhead)

    layers_requested = [lbl for lbl, _, _ in layer_blocks]
    layers_retained: list[str] = []
    retained_texts: list[str] = []
    used_mid = 0
    truncated = False

    # Include core priority-1 layers first, then priority-2 custom layers within exact budget
    for lbl, txt, _ in sorted(layer_blocks, key=lambda x: x[2]):
        sep = 2 if retained_texts else 0
        if used_mid + sep + len(txt) <= mid_budget:
            retained_texts.append(txt)
            layers_retained.append(lbl)
            used_mid += sep + len(txt)
        else:
            rem = mid_budget - used_mid - sep
            if rem > 120:
                snippet = txt[: rem - 32].rstrip() + "\n...[layer truncated for budget]"
                retained_texts.append(snippet)
                layers_retained.append(f"{lbl}(truncated)")
                used_mid += sep + len(snippet)
            truncated = True

    middle_text = "\n\n".join(retained_texts)
    full_text = f"{header}\n\n{middle_text}\n\n{tail_text}" if middle_text else f"{header}\n\n{tail_text}"
    if len(full_text) > max_pcp_chars:
        truncated = True
        # Preserve priority tail (pins + rotation trigger) before slicing context or header.
        priority_tail = "\n\n".join(s for s in (pins_section, rotation_section) if s)
        if priority_tail:
            # Drop/trim lower-priority context lines first so pins & rotation trigger survive.
            budget_for_ctx = max_pcp_chars - len(header) - len(priority_tail) - 4
            if budget_for_ctx > 0:
                trimmed_ctx = _truncate_field(ctx_section, budget_for_ctx)
                full_text = f"{header}\n\n{trimmed_ctx}\n\n{priority_tail}"
            else:
                avail_header = max_pcp_chars - len(priority_tail) - 2
                if avail_header > 0:
                    full_text = f"{_truncate_field(header, avail_header)}\n\n{priority_tail}"
                else:
                    full_text = priority_tail[:max_pcp_chars]
        else:
            full_text = full_text[:max_pcp_chars]

    prompt_sha256 = hashlib.sha256(full_text.encode("utf-8")).hexdigest()
    return {
        "text": full_text,
        "prompt_sha256": prompt_sha256,
        "overlay_receipt_sha256": overlay_receipt_sha256,
        "level": level_disp,
        "role": role_key,
        "slot": slot_disp,
        "card_source": card_source,
        "layers_requested": layers_requested,
        "layers_loaded": layers_retained,
        "checkpoint_count": checkpoint_count,
        "rotation_threshold": rot_thresh,
        "rotation_triggered": rotation_triggered,
        "dropped_pins": dropped_pins,
        "chars": len(full_text),
        "approx_tokens": max(1, len(full_text) // 4),
        "truncated": truncated,
    }


def _follow_ref_for_write(target: Path, *, max_depth: int = 2) -> Path:
    """If `target` is a `$ref` pointer card, follow it (cycle/depth safe) so updates hit the canonical card."""
    seen: set[str] = {_normalize_path_key(target)}
    cur = target
    for _ in range(max_depth):
        data = _read_json_safe(cur)
        if not isinstance(data, dict):
            return cur
        ref = data.get("$ref")
        if not isinstance(ref, str) or not ref.strip():
            return cur
        nxt = _resolve_ref_target(ref.strip(), cur.parent)
        key = _normalize_path_key(nxt)
        if key in seen:
            raise ValueError(f"Cyclic $ref detected while resolving write target: {target}")
        seen.add(key)
        cur = nxt
    tail_data = _read_json_safe(cur)
    if isinstance(tail_data, dict):
        tail_ref = tail_data.get("$ref")
        if isinstance(tail_ref, str) and tail_ref.strip():
            raise ValueError(f"$ref chain exceeds max_depth={max_depth}: {target}")
    return cur


def _save_updated_card(
    card: dict[str, Any],
    *,
    existing_path: Path | None,
    explicit_card: str | Path | None,
    artifact_dir: str | Path | None,
    ws_root: Path | None,
) -> Path:
    card["updated_utc"] = _utc_now()
    if explicit_card:
        target = Path(explicit_card).resolve()
    elif artifact_dir:
        target = Path(artifact_dir).resolve() / "scratch" / "pcp_card.json"
    elif existing_path is not None:
        target = existing_path
    else:
        cid = str(card.get("conversation_id") or "").strip()
        if cid:
            target = resolve_shifts_dir(ws_root) / f"{cid}.json"
        else:
            target = resolve_shifts_dir(ws_root) / "interactive_card.json"
    target = _follow_ref_for_write(target)
    _atomic_write_json(target, card)
    return target


def _load_anti_sandbag_auditor() -> Any:
    try:
        from fractalpus import anti_sandbag_auditor
        return anti_sandbag_auditor
    except ImportError:
        existing = sys.modules.get("fractalpus.anti_sandbag_auditor")
        if existing is not None:
            return existing
        mod_path = Path(__file__).resolve().parent.parent / "fractalpus" / "anti_sandbag_auditor.py"
        spec = importlib.util.spec_from_file_location("fractalpus.anti_sandbag_auditor", str(mod_path))
        if spec is None or spec.loader is None:
            raise ImportError(f"Cannot load anti_sandbag_auditor from {mod_path}")
        module = importlib.util.module_from_spec(spec)
        sys.modules["fractalpus.anti_sandbag_auditor"] = module
        try:
            spec.loader.exec_module(module)
        except Exception:
            sys.modules.pop("fractalpus.anti_sandbag_auditor", None)
            raise
        return module


def audit_pcp_sandbag(
    plugin_root: Path | None = None,
    workspace_root: Path | None = None,
    *,
    strict: bool = False,
) -> dict[str, Any]:
    """Audit PCP layers (and workspace parallel caps if distinct) for sandbagging patterns."""
    proot = plugin_root or resolve_plugin_root()
    ws = workspace_root or resolve_workspace_root()
    auditor = _load_anti_sandbag_auditor()
    report = auditor.audit_repo(proot, pcp_only=True, strict=strict)

    findings = list(report.get("findings") or [])
    summary_in = report.get("summary") or {}
    by_severity: dict[str, int] = dict(summary_in.get("by_severity") or {})
    by_detector: dict[str, int] = dict(summary_in.get("by_detector") or {})
    passed = bool(report.get("passed", True))

    if ws is not None and not paths_equal(ws, proot) and ws.is_dir():
        ws_findings = [
            f.to_dict() if hasattr(f, "to_dict") else dict(f)
            for f in auditor.detect_invented_parallel_caps(ws)
        ]
        if ws_findings:
            findings.extend(ws_findings)
            for item in ws_findings:
                sev = str(item.get("severity") or "unknown")
                det = str(item.get("detector") or "invented_parallel_caps")
                by_severity[sev] = int(by_severity.get(sev, 0)) + 1
                by_detector[det] = int(by_detector.get(det, 0)) + 1
            if strict or any(
                str(item.get("severity") or "").upper() in ("P0", "P1")
                for item in ws_findings
            ):
                passed = False

    summary: dict[str, Any] = {
        "total_findings": len(findings),
        "by_severity": by_severity,
        "by_detector": by_detector,
    }
    return {
        "schema_version": report.get("schema_version", "1.0"),
        "passed": passed,
        "strict": bool(strict),
        "plugin_root": str(proot),
        "workspace_root": str(ws) if ws is not None else None,
        "topology_unlimited": report.get("topology_unlimited", True),
        "evaluation_source": report.get("evaluation_source", ""),
        "pcp_contracts": report.get("pcp_contracts", {}),
        "findings": findings,
        "summary": summary,
    }


def cmd_audit_sandbag(args: argparse.Namespace) -> int:
    ws = resolve_workspace_root(args.cwd) if args.cwd else None
    res = audit_pcp_sandbag(workspace_root=ws, strict=bool(args.strict))
    if getattr(args, "summary", False):
        print(
            f"[pcp_engine] cmd=audit-sandbag passed={res['passed']} "
            f"findings={res['summary']['total_findings']} strict={res['strict']} "
            f"source={res['evaluation_source']}"
        )
    else:
        print(json.dumps(res, indent=2))
    return 0 if res.get("passed") else 1


def cmd_init(args: argparse.Namespace) -> int:
    cid = args.conversation_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    parent = args.parent_cid or ""
    card, written = mint_shift_card(
        conversation_id=cid,
        level=args.level,
        role=args.role,
        model=args.model,
        slot=args.slot,
        title=args.title,
        parent_conversation_id=parent,
        workspace_root=args.cwd,
        brief_file=args.brief_file,
        child_manifest=args.child_manifest,
        deliverable_path=args.deliverable_path,
        done_sentinel=args.done_sentinel,
        handoff_file=args.handoff_file,
        predecessor_cid=args.predecessor_cid,
        successor_cid=args.successor_cid,
        handoff_ack_path=args.handoff_ack_path,
        rebound_children=args.rebound_child,
        transferred_watches=args.transferred_watch,
        drain_custodian_cid=args.drain_custodian_cid,
        epic_issue=args.epic,
        ticket_issue=args.issue,
        custom_layers=args.custom_layer,
        custom_pins=args.pin,
        output_card=args.output_card,
        shifts_dir=args.shifts_dir,
        artifact_dir=args.artifact_dir,
        strict_index=True,
    )
    if getattr(args, "summary", False):
        slot_disp = card["slot"] or "none"
        print(
            f"[pcp_engine] cmd=init level={card['level']} role={card['role']} "
            f"slot={slot_disp} written={len(written)} pins={len(card['custom_pins'])}"
        )
        return 0
    print(json.dumps({"card": card, "written_paths": [str(p) for p in written]}, indent=2))
    return 0


def cmd_pin(args: argparse.Namespace) -> int:
    cid = args.conversation_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    ws = resolve_workspace_root(args.cwd)
    card, source, existing_path = resolve_shift_card(
        conversation_id=cid,
        artifact_dir=args.artifact_dir,
        cwd=args.cwd,
        explicit_card=args.card,
    )
    pins = list(card.get("custom_pins") or [])
    if args.clear:
        pins = []
    if args.remove is not None:
        idx = args.remove - 1
        if 0 <= idx < len(pins):
            pins.pop(idx)
        else:
            print(json.dumps({"error": f"Pin index {args.remove} out of range (1..{len(pins)})"}), file=sys.stderr)
            return 1
    max_single_pin = _resolve_shift_budgets(ws)["max_single_pin_chars"]
    for note in args.note:
        cleaned = note.strip()
        if len(cleaned) > max_single_pin:
            print(
                json.dumps({"error": f"Pin exceeds {max_single_pin} chars ({len(cleaned)}). Keep pins crisp."}),
                file=sys.stderr,
            )
            return 1
        if cleaned and cleaned not in pins:
            pins.append(cleaned)
    card["custom_pins"] = pins
    saved = _save_updated_card(
        card,
        existing_path=existing_path,
        explicit_card=args.card,
        artifact_dir=args.artifact_dir,
        ws_root=ws,
    )
    if getattr(args, "summary", False):
        print(
            f"[pcp_engine] cmd=pin source={source} pins={len(pins)} saved={saved.name}"
        )
        return 0
    print(json.dumps({"saved_to": str(saved), "previous_source": source, "custom_pins": pins}, indent=2))
    return 0


def cmd_render(args: argparse.Namespace) -> int:
    cid = args.conversation_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    ws = resolve_workspace_root(args.cwd)
    card, source, _ = resolve_shift_card(
        conversation_id=cid,
        artifact_dir=args.artifact_dir,
        cwd=args.cwd,
        explicit_card=args.card,
    )
    if args.level:
        lvl = normalize_level(args.level)
        if lvl is None:
            print(json.dumps({"error": f"Invalid level: {args.level!r}"}), file=sys.stderr)
            return 2
        card["level"] = lvl.upper() if lvl != "worker" else "worker"
    if args.role:
        card["role"] = normalize_role(args.role)
    if args.slot:
        card["slot"] = args.slot
    res = render_pcp(
        card=card,
        card_source=source,
        workspace_root=ws,
        checkpoint_count=args.checkpoint_count,
        rotation_threshold=args.rotation_threshold,
        output_format="codex" if args.format == "codex" else "markdown",
    )
    sb: dict[str, Any] | None = None
    if getattr(args, "audit_sandbag", False):
        sb = audit_pcp_sandbag(workspace_root=ws)
        res["sandbag_audit"] = sb
    if getattr(args, "summary", False):
        if args.format == "json":
            summary_payload = {
                "cmd": "render",
                "level": res["level"],
                "role": res["role"],
                "slot": res["slot"],
                "card_source": res["card_source"],
                "chars": res["chars"],
                "approx_tokens": res["approx_tokens"],
                "layers_count": len(res["layers_loaded"]),
                "truncated": res["truncated"],
                "rotation_triggered": res["rotation_triggered"],
                "checkpoint_count": res["checkpoint_count"],
                "dropped_pins": res["dropped_pins"],
                "prompt_sha256": res["prompt_sha256"],
            }
            if sb is not None:
                summary_payload["sandbag_passed"] = sb["passed"]
            print(json.dumps(summary_payload, separators=(",", ":"), sort_keys=True))
        else:
            line = (
                f"[pcp_engine] cmd=render level={res['level']} role={res['role']} "
                f"slot={res['slot']} chars={res['chars']} tokens={res['approx_tokens']} "
                f"layers={len(res['layers_loaded'])} truncated={res['truncated']} "
                f"rotation={res['rotation_triggered']}"
            )
            if sb is not None:
                line += f" sandbag_passed={sb['passed']}"
            print(line)
        return 0
    if args.format == "json":
        print(json.dumps(res, indent=2))
    else:
        if sb is not None:
            print(
                f"[pcp_engine] sandbag_audit passed={sb['passed']} "
                f"findings={sb['summary']['total_findings']}",
                file=sys.stderr,
            )
        print(res["text"])
    return 0


def cmd_inspect(args: argparse.Namespace) -> int:
    cid = args.conversation_id or os.environ.get("ANTIGRAVITY_CONVERSATION_ID", "")
    ws = resolve_workspace_root(args.cwd)
    card, source, path = resolve_shift_card(
        conversation_id=cid,
        artifact_dir=args.artifact_dir,
        cwd=args.cwd,
        explicit_card=args.card,
    )
    res = render_pcp(card=card, card_source=source, workspace_root=ws, checkpoint_count=args.checkpoint_count)
    out = {
        "card_source": source,
        "card_path": str(path) if path else None,
        "workspace_root": str(ws) if ws else None,
        "plugin_root": str(resolve_plugin_root()),
        "level": res["level"],
        "role": res["role"],
        "slot": res["slot"],
        "layers_requested": res["layers_requested"],
        "layers_loaded": res["layers_loaded"],
        "chars": res["chars"],
        "approx_tokens": res["approx_tokens"],
        "truncated": res["truncated"],
        "rotation_threshold": res["rotation_threshold"],
        "custom_pins": card.get("custom_pins", []),
    }
    sb: dict[str, Any] | None = None
    if getattr(args, "audit_sandbag", False):
        sb = audit_pcp_sandbag(workspace_root=ws)
        out["sandbag_audit"] = sb
    if getattr(args, "summary", False):
        line = (
            f"[pcp_engine] cmd=inspect source={source} level={res['level']} role={res['role']} "
            f"slot={res['slot']} chars={res['chars']} tokens={res['approx_tokens']} "
            f"layers={len(res['layers_loaded'])} truncated={res['truncated']} "
            f"pins={len(card.get('custom_pins', []))}"
        )
        if sb is not None:
            line += f" sandbag_passed={sb['passed']}"
        print(line)
        return 0
    print(json.dumps(out, indent=2))
    return 0


def _run_self_test() -> int:
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "demo_repo"
        (root / ".ops" / "pcp").mkdir(parents=True)
        (root / ".ops" / "MISSION.json").write_text(
            json.dumps({"status": "active", "scope_repo": ".", "revision": 1, "superseded_by": None}),
            encoding="utf-8",
        )
        (root / ".ops" / "CURRENT.md").write_text("# Live Board\nShip cleanly.", encoding="utf-8")
        (root / ".ops" / "pcp" / "project.md").write_text(
            "## Project Overlay — Demo\n- Locked language: Rust.\n", encoding="utf-8"
        )
        art = Path(td) / "artifact_dir"

        # 1. Interactive fallback + project overlay + validated mission board
        card0, src0, _ = resolve_shift_card(conversation_id="conv-interactive", cwd=root)
        assert src0 == "interactive_default" and card0["level"] == "L0"
        r0 = render_pcp(card=card0, card_source=src0, workspace_root=root, checkpoint_count=1)
        assert "Locked language: Rust." in r0["text"] and r0["chars"] <= MAX_PCP_CHARS

        # 2. Mint shift card + identity check rejects mismatched artifact card
        mint_shift_card(
            conversation_id="conv-l1-shift2", level="L1", role="builder", slot="l1_core_shift2",
            parent_conversation_id="conv-l0-boss", workspace_root=root,
            custom_pins=["Keep tracked repo read-only"], output_card=root / "out" / "pcp_card.json",
            strict_index=True,
        )
        # Write a mismatched conversation's card into artifact scratch -> MUST be ignored!
        (art / "scratch").mkdir(parents=True, exist_ok=True)
        (art / "scratch" / "pcp_card.json").write_text(
            json.dumps({"conversation_id": "other-conv", "level": "L2", "role": "skeptic", "workspace_root": str(root)}),
            encoding="utf-8",
        )
        card1, src1, _ = resolve_shift_card(conversation_id="conv-l1-shift2", artifact_dir=art, cwd=root)
        assert src1 == "repo_ops_shift_index" and card1["level"] == "L1", (src1, card1)

        # 3. Strict MAX_PCP_CHARS invariant even with huge pins (regression for Astra P1 #8!)
        big_card = dict(card1, custom_pins=[f"pin-{i}-" + ("x" * 900) for i in range(15)])
        r_big = render_pcp(card=big_card, card_source="test", workspace_root=root, checkpoint_count=2)
        assert r_big["chars"] <= MAX_PCP_CHARS, f"Exceeded cap: {r_big['chars']}"
        assert "[SHIFT_ROTATION_TRIGGER]" in r_big["text"]
        assert "Locked language: Rust." in r_big["text"]

        # 4. Exact JSONL CHECKPOINT scanner regressions (Astra P1 #5 & #6!):
        #    - ignores prose, ignores status=RUNNING, decodes UTF-8 BOM, handles missing step_index
        #      without suppressing subsequent step 99, AND resets on truncate+regrow to equal length!
        tr = Path(td) / "transcript.jsonl"
        tr.write_bytes(
            b"\xef\xbb\xbf"
            + (json.dumps({"step_index": 1, "source": "USER", "type": "USER_INPUT", "content": "CHECKPOINT compaction"}) + "\n").encode()
            + (json.dumps({"step_index": 10, "source": "SYSTEM", "type": "CHECKPOINT", "status": "RUNNING", "content": "in progress"}) + "\n").encode()
            + (json.dumps({"source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "missing step idx"}) + "\n").encode()
        )
        s1 = scan_transcript_checkpoints(tr, last_offset=0, known_ids=[])
        assert s1["checkpoint_count"] == 1 and len(s1["new_checkpoint_ids"]) == 1, s1
        with tr.open("a", encoding="utf-8") as fh:
            fh.write(json.dumps({"step_index": 99, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "real step 99"}) + "\n")
        s2 = scan_transcript_checkpoints(tr, last_offset=s1["new_offset"], known_ids=s1["checkpoint_ids"], prev_fingerprint=s1["fingerprint"])
        assert s2["checkpoint_count"] == 2 and s2["new_checkpoint_ids"] == ["step:99"], s2

        # Truncate and regrow to EXACT SAME byte length with a brand-new checkpoint!
        orig_len = tr.stat().st_size
        base_new = json.dumps({"step_index": 19, "source": "SYSTEM", "type": "CHECKPOINT", "status": "DONE", "content": "new transcript"}) + "\n"
        pad_len = max(0, orig_len - len(base_new.encode()) - 60)
        filler = json.dumps({"step_index": 0, "source": "USER", "type": "USER_INPUT", "content": "p" * pad_len}) + "\n"
        new_bytes = (filler + base_new).encode()
        if len(new_bytes) < orig_len:
            filler = json.dumps({"step_index": 0, "source": "USER", "type": "USER_INPUT", "content": "p" * (pad_len + orig_len - len(new_bytes))}) + "\n"
            new_bytes = (filler + base_new).encode()
        tr.write_bytes(new_bytes)
        s3 = scan_transcript_checkpoints(tr, last_offset=s2["new_offset"], known_ids=s2["checkpoint_ids"], prev_fingerprint=s2["fingerprint"])
        assert s3["replaced"] is True and s3["new_checkpoint_ids"] == ["step:19"], s3

        # 5. Mission authority rejects parent/child spoofing & non-string superseded_by (Astra P1 #3!)
        assert validate_mission_authority({"status": "active", "scope_repo": "..", "superseded_by": None}, root)[0] is False
        assert validate_mission_authority({"status": "active", "scope_repo": ".", "superseded_by": 123}, root)[0] is False
        assert validate_mission_authority({"status": "active", "scope_repo": ".", "superseded_by": None}, root)[0] is True

        # 6. L3 level normalization (fail-closed), token inference, and 5x8 layer rendering
        for raw_l3 in ("L3", "l3", "3", "level3", "level-3", "level_3"):
            assert normalize_level(raw_l3) == "l3", f"normalize_level({raw_l3!r}) != 'l3'"
        assert normalize_level("bogus-level") is None
        try:
            normalize_level("bogus-level", strict=True)
            raise AssertionError("Expected ValueError for invalid strict level")
        except ValueError:
            pass
        assert infer_level_and_role(slot="l3_impl_slice") == ("l3", "builder")
        assert infer_level_and_role(title="Level-3 verifier audit") == ("l3", "verifier")
        card_l3, _ = mint_shift_card(
            conversation_id="conv-l3-test", level="L3", role="builder", slot="l3_test_slice",
            parent_conversation_id="conv-l2-parent", workspace_root=root, strict_index=True,
        )
        assert card_l3["level"] == "L3"
        r_l3 = render_pcp(card=card_l3, card_source="test", workspace_root=root, checkpoint_count=1)
        assert "plugin:pcp/levels/l3.md" in r_l3["layers_loaded"], r_l3["layers_loaded"]
        assert r_l3["chars"] <= MAX_PCP_CHARS and r_l3["truncated"] is False

    print("PASS: all hardened pcp_engine checks verified (5x8 DRY layers incl. L3, identity lock, <=8192 chars cap, BOM/RUNNING/missing-step/regrow scanner, exact scope authority).")
    return 0


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Fractalpus DRY Role + LevelN Post-Compaction Prompt (PCP) Engine")
    ap.add_argument("--self-test", action="store_true")
    sub = ap.add_subparsers(dest="cmd")

    p_init = sub.add_parser("init", help="Mint or update a per-shift PCP card")
    p_init.add_argument("--level", default="L1")
    p_init.add_argument("--role", default="coordinator")
    p_init.add_argument("--model", default="", help="Explicit model id for this shift card")
    p_init.add_argument("--slot", default="")
    p_init.add_argument("--title", default="")
    p_init.add_argument("--conversation-id", default="")
    p_init.add_argument("--parent-cid", default="")
    p_init.add_argument("--cwd", default="")
    p_init.add_argument("--brief-file", default="")
    p_init.add_argument("--child-manifest", default="")
    p_init.add_argument("--deliverable-path", default="")
    p_init.add_argument("--done-sentinel", default="")
    p_init.add_argument("--handoff-file", default="")
    p_init.add_argument("--predecessor-cid", default="")
    p_init.add_argument("--successor-cid", default="")
    p_init.add_argument("--handoff-ack-path", default="")
    p_init.add_argument("--rebound-child", action="append", default=[])
    p_init.add_argument("--transferred-watch", action="append", default=[])
    p_init.add_argument("--drain-custodian-cid", default="")
    p_init.add_argument("--epic", default="", help="GitHub Epic issue number owned by or parenting this shift")
    p_init.add_argument("--issue", default="", help="GitHub Ticket issue number owned by this shift")
    p_init.add_argument("--custom-layer", action="append", default=[])
    p_init.add_argument("--pin", action="append", default=[])
    p_init.add_argument("--output-card", default="")
    p_init.add_argument("--shifts-dir", default="")
    p_init.add_argument("--artifact-dir", default="")
    p_init.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")
    p_init.set_defaults(func=cmd_init)

    p_pin = sub.add_parser("pin", help="Pin or edit dynamic post-compaction breadcrumbs on the active shift card")
    p_pin.add_argument("note", nargs="*", help="Pin note(s) to append")
    p_pin.add_argument("--remove", type=int, default=None, help="1-based index of pin to remove")
    p_pin.add_argument("--clear", action="store_true", help="Clear all existing pins first")
    p_pin.add_argument("--conversation-id", default="")
    p_pin.add_argument("--artifact-dir", default="")
    p_pin.add_argument("--cwd", default="")
    p_pin.add_argument("--card", default="")
    p_pin.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")
    p_pin.set_defaults(func=cmd_pin)

    p_render = sub.add_parser("render", help="Compile and print the DRY PCP prompt stack")
    p_render.add_argument("--format", choices=["markdown", "codex", "json"], default="markdown")
    p_render.add_argument("--level", default="")
    p_render.add_argument("--role", default="")
    p_render.add_argument("--slot", default="")
    p_render.add_argument("--checkpoint-count", type=int, default=1)
    p_render.add_argument("--rotation-threshold", type=int, default=None)
    p_render.add_argument("--conversation-id", default="")
    p_render.add_argument("--artifact-dir", default="")
    p_render.add_argument("--cwd", default="")
    p_render.add_argument("--card", default="")
    p_render.add_argument("--audit-sandbag", action="store_true", help="Run anti-sandbag PCP audit alongside render.")
    p_render.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")
    p_render.set_defaults(func=cmd_render)

    p_insp = sub.add_parser("inspect", help="Inspect resolved shift card, layers, and token budget")
    p_insp.add_argument("--checkpoint-count", type=int, default=1)
    p_insp.add_argument("--conversation-id", default="")
    p_insp.add_argument("--artifact-dir", default="")
    p_insp.add_argument("--cwd", default="")
    p_insp.add_argument("--card", default="")
    p_insp.add_argument("--audit-sandbag", action="store_true", help="Run anti-sandbag PCP audit alongside inspect.")
    p_insp.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")
    p_insp.set_defaults(func=cmd_inspect)

    p_sb = sub.add_parser("audit-sandbag", help="Audit PCP layers and workspace parallel caps for sandbagging")
    p_sb.add_argument("--cwd", default="")
    p_sb.add_argument("--strict", action="store_true", help="Fail on any finding regardless of severity.")
    p_sb.add_argument("--summary", action="store_true", help="Emit compact single-line summary output.")
    p_sb.set_defaults(func=cmd_audit_sandbag)

    args = ap.parse_args(argv)
    if args.self_test:
        return _run_self_test()
    if not getattr(args, "func", None):
        ap.print_help()
        return 2
    return args.func(args)


if __name__ == "__main__":
    raise SystemExit(main())
