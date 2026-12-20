"""Antigravity SessionStart hook: injects verified live project mission from `.ops/CURRENT.md`.

Fail-closed, scope-checked, pure Python stdlib:
  1. Resolves workspace root from `cwd` / `workspacePaths` in stdin payload.
  2. REQUIRES `.ops/MISSION.json` to exist and pass `pcp_engine.validate_mission_authority`:
       - `status == "active"` (strict string)
       - `scope_repo` equals canonical workspace root (exact equality — never parent/child spoof!)
       - `superseded_by` is null/empty string (non-string fails closed)
  3. Uses the single canonical `pcp_engine.resolve_validated_board_path` (containment-checked
     for BOTH default `.ops/CURRENT.md` and custom `ORG_CONFIG.json -> current_state_path`).
  4. Injects compact header + live board (clamped <= 4,096 chars) via strict Antigravity
     protojson `{"injectSteps": [{"systemMessage": {"systemMessage": ...}}]}`.
  5. Silent (`{}`) on non-initialized repositories (no `.ops/` dir).
"""
from __future__ import annotations

import json
import os
import re
import sys
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from typing import Any

_SCRIPTS_DIR = Path(__file__).resolve().parent.parent / "scripts"
if str(_SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(_SCRIPTS_DIR))

import config_loader  # noqa: E402
import pcp_engine  # noqa: E402

try:
    import org_vitals  # noqa: E402
except Exception:  # noqa: BLE001
    org_vitals = None  # type: ignore[assignment]

MAX_CURRENT_CHARS = 4096
PORTFOLIO_CACHE_SCHEMA = "mega_epic_portfolio.v1"
PORTFOLIO_CACHE_REFRESH_SEC = 1800
PORTFOLIO_CACHE_STALE_SEC = 3600
PORTFOLIO_REFRESH_TIMEOUT_SEC = 2.5
PORTFOLIO_GH_LIMIT = 200
MAX_PORTFOLIO_DIGEST_CHARS = 1200
MATURITY_LADDER = (
    "PROPOSED -> IMPLEMENTED -> UNIT_VERIFIED -> INTEGRATION_VERIFIED -> "
    "LIVE_VERIFIED -> ADOPTED -> MEASURED_BENEFIT"
)
_SEMVER_RE = re.compile(
    r"^(0|[1-9]\d*)\.(0|[1-9]\d*)\.(0|[1-9]\d*)"
    r"(?:-((?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*)"
    r"(?:\.(?:0|[1-9]\d*|\d*[A-Za-z-][0-9A-Za-z-]*))*))?"
    r"(?:\+[0-9A-Za-z-]+(?:\.[0-9A-Za-z-]+)*)?$"
)
_AUTONOMIC_REFLEX = (
    "Autonomic Fractalpus Reflex: (1) L0->L1->L2->worker via `fractalpus bus` — zero native `/swarm` or direct code edits at L0/L1; "
    "(2) offload ops/bookkeeping to `chief_of_staff`; (3) run `/research-plan` before non-trivial builds; "
    "(4) live-sync GitHub Issues (`fractalpus board`); (5) update docs in every code PR."
)


def _parse_semver(raw: Any) -> tuple[int, int, int, tuple[str, ...]] | None:
    """Parse strict SemVer 2.0.0 `MAJOR.MINOR.PATCH[-PRERELEASE][+BUILD]`; ignore build metadata."""
    if not isinstance(raw, str):
        return None
    text = raw.strip()
    if not text:
        return None
    m = _SEMVER_RE.match(text)
    if m is None:
        return None
    major, minor, patch = int(m.group(1)), int(m.group(2)), int(m.group(3))
    pre_raw = m.group(4)
    prerelease = tuple(pre_raw.split(".")) if pre_raw is not None else ()
    return (major, minor, patch, prerelease)


def _compare_semver(
    a: tuple[int, int, int, tuple[str, ...]],
    b: tuple[int, int, int, tuple[str, ...]],
) -> int:
    """Compare two parsed SemVer 2.0.0 tuples; return -1, 0, or 1."""
    core_a = (a[0], a[1], a[2])
    core_b = (b[0], b[1], b[2])
    if core_a < core_b:
        return -1
    if core_a > core_b:
        return 1
    pre_a, pre_b = a[3], b[3]
    if not pre_a and not pre_b:
        return 0
    if not pre_a:
        return 1
    if not pre_b:
        return -1
    for id_a, id_b in zip(pre_a, pre_b):
        if id_a == id_b:
            continue
        a_num = id_a.isascii() and id_a.isdigit()
        b_num = id_b.isascii() and id_b.isdigit()
        if a_num and b_num:
            ia, ib = int(id_a), int(id_b)
            return -1 if ia < ib else 1
        if a_num != b_num:
            return -1 if a_num else 1
        return -1 if id_a < id_b else 1
    if len(pre_a) < len(pre_b):
        return -1
    if len(pre_a) > len(pre_b):
        return 1
    return 0


def _format_semver(parsed: tuple[int, int, int, tuple[str, ...]]) -> str:
    base = f"{parsed[0]}.{parsed[1]}.{parsed[2]}"
    if parsed[3]:
        return f"{base}-{'.'.join(parsed[3])}"
    return base


def read_cached_update_banner(ws_root: Path, *, plugin_root: Path | None = None) -> str:
    """Read `<ws_root>/.ops/fractalpus.lock.json` offline and return update banner or empty string."""
    lock_path = Path(ws_root) / ".ops" / "fractalpus.lock.json"
    try:
        if not lock_path.is_file():
            return ""
        data = json.loads(lock_path.read_text(encoding="utf-8-sig"))
    except Exception:
        return ""
    if not isinstance(data, dict):
        return ""

    latest_parsed = _parse_semver(data.get("latest_version"))
    if latest_parsed is None:
        return ""

    if "installed_version" in data and data.get("installed_version") not in (None, ""):
        installed_raw = data.get("installed_version")
    elif "version" in data and data.get("version") not in (None, ""):
        installed_raw = data.get("version")
    elif plugin_root is not None:
        plugin_json = Path(plugin_root) / "plugin.json"
        try:
            if not plugin_json.is_file():
                return ""
            p_data = json.loads(plugin_json.read_text(encoding="utf-8-sig"))
            installed_raw = p_data.get("version") if isinstance(p_data, dict) else None
        except Exception:
            return ""
    else:
        return ""

    installed_parsed = _parse_semver(installed_raw)
    if installed_parsed is None:
        return ""
    if _compare_semver(latest_parsed, installed_parsed) > 0:
        return f"[FRACTALPUS UPDATE AVAILABLE: {_format_semver(installed_parsed)} -> {_format_semver(latest_parsed)}]"
    return ""


def _parse_portfolio_epoch(cache_data: dict[str, Any]) -> float | None:
    """Parse UTC epoch seconds from ISO-8601 `fetched_at` or numeric `fetched_at_epoch`."""
    raw_iso = cache_data.get("fetched_at")
    if isinstance(raw_iso, str) and raw_iso.strip():
        text = raw_iso.strip()
        if text.endswith("Z"):
            text = text[:-1] + "+00:00"
        try:
            dt = datetime.fromisoformat(text)
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return dt.timestamp()
        except ValueError:
            pass
    raw_epoch = cache_data.get("fetched_at_epoch")
    if isinstance(raw_epoch, (int, float)) and not isinstance(raw_epoch, bool):
        return float(raw_epoch)
    return None


def _normalize_labels(raw_labels: Any) -> list[str]:
    """Normalize labels from list[str] or list[{'name': str}] into lowercase strings."""
    if not isinstance(raw_labels, list):
        return []
    out: list[str] = []
    for entry in raw_labels:
        name: Any = None
        if isinstance(entry, str):
            name = entry
        elif isinstance(entry, dict):
            name = entry.get("name")
        if isinstance(name, str):
            cleaned = name.strip().lower()
            if cleaned:
                out.append(cleaned)
    return out


def _extract_maturity(item: dict[str, Any], labels: list[str]) -> str:
    """Extract maturity stage from explicit field or `maturity:*` label; default PROPOSED."""
    explicit = item.get("maturity")
    if isinstance(explicit, str) and explicit.strip():
        return explicit.strip().upper()
    for lbl in labels:
        if lbl.startswith("maturity:"):
            stage = lbl.split(":", 1)[1].strip().upper()
            if stage:
                return stage
    return "PROPOSED"


def _normalize_mega_epic(raw: Any) -> dict[str, Any] | None:
    """Normalize a single Mega-Epic entry from cache or `gh issue list` output."""
    if not isinstance(raw, dict):
        return None
    number = raw.get("number")
    if type(number) is not int:
        return None
    title = raw.get("title")
    title_str = title.strip() if isinstance(title, str) else ""
    updated = raw.get("updatedAt")
    updated_str = updated.strip() if isinstance(updated, str) else ""
    labels = _normalize_labels(raw.get("labels"))
    maturity = _extract_maturity(raw, labels)
    entry: dict[str, Any] = {
        "number": number,
        "title": title_str,
        "updatedAt": updated_str,
        "labels": labels,
        "maturity": maturity,
    }
    ac = raw.get("active_children")
    if type(ac) is int:
        entry["active_children"] = ac
    return entry


def _is_mega_epic_starved(item: dict[str, Any]) -> bool:
    """An open Mega-Epic is starved iff active_children is explicitly int 0 or `status:starved`."""
    ac = item.get("active_children")
    if type(ac) is int and ac == 0:
        return True
    if "status:starved" in _normalize_labels(item.get("labels")):
        return True
    return False


def _read_portfolio_cache(cache_path: Path, gh_repo: str) -> dict[str, Any] | None:
    """Read `<ws_root>/.ops/mega_epics_cache.json` safely; return None if missing/corrupt/mismatched."""
    try:
        if not cache_path.is_file():
            return None
        raw = json.loads(cache_path.read_text(encoding="utf-8-sig"))
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(raw, dict):
        return None
    cache_repo = raw.get("repo")
    if isinstance(cache_repo, str) and cache_repo.strip():
        if cache_repo.strip().lower() != gh_repo.strip().lower():
            return None
    raw_epics = raw.get("mega_epics")
    if not isinstance(raw_epics, list):
        return None
    epics: list[dict[str, Any]] = []
    for entry in raw_epics:
        norm = _normalize_mega_epic(entry)
        if norm is not None:
            epics.append(norm)
    return {
        "schema": raw.get("schema") or PORTFOLIO_CACHE_SCHEMA,
        "fetched_at": raw.get("fetched_at"),
        "fetched_at_epoch": raw.get("fetched_at_epoch"),
        "repo": gh_repo,
        "truncated": bool(raw.get("truncated")),
        "mega_epics": epics,
    }


def _write_portfolio_cache_atomic(cache_path: Path, payload: dict[str, Any]) -> None:
    """Atomically write cache JSON via temp file in `.ops/` + `os.replace`."""
    cache_path.parent.mkdir(parents=True, exist_ok=True)
    tmp_path: str | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=str(cache_path.parent),
            prefix=".mega_epics_cache.",
            suffix=".tmp",
            delete=False,
        ) as fh:
            tmp_path = fh.name
            json.dump(payload, fh, indent=2)
            fh.write("\n")
            fh.flush()
        os.replace(tmp_path, str(cache_path))
        tmp_path = None
    finally:
        if tmp_path is not None:
            try:
                os.unlink(tmp_path)
            except OSError:
                pass


def _refresh_mega_epics_from_gh(
    gh_repo: str,
    *,
    timeout: float = PORTFOLIO_REFRESH_TIMEOUT_SEC,
) -> dict[str, Any] | None:
    """Bounded `gh issue list` refresh for open `type:mega-epic` issues; fails open to None."""
    _ = timeout
    args = [
        "issue", "list",
        "--repo", gh_repo,
        "--label", "type:mega-epic",
        "--state", "open",
        "--limit", str(PORTFOLIO_GH_LIMIT),
        "--json", "number,title,updatedAt,labels",
    ]
    try:
        import gh_board  # noqa: E402

        raw_stdout = gh_board.run_gh(args)
    except Exception:  # noqa: BLE001
        return None
    try:
        parsed = json.loads(raw_stdout)
    except Exception:  # noqa: BLE001
        return None
    if not isinstance(parsed, list):
        return None
    epics: list[dict[str, Any]] = []
    for entry in parsed:
        norm = _normalize_mega_epic(entry)
        if norm is not None:
            epics.append(norm)
    now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    return {
        "schema": PORTFOLIO_CACHE_SCHEMA,
        "fetched_at": now_iso,
        "repo": gh_repo,
        "truncated": len(parsed) >= PORTFOLIO_GH_LIMIT,
        "mega_epics": epics,
    }


def _format_portfolio_digest(
    epics: list[dict[str, Any]],
    *,
    cache_age_sec: float | None,
) -> str:
    """Format `[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]` digest strictly <= 1200 chars."""
    is_stale = cache_age_sec is None or cache_age_sec > PORTFOLIO_CACHE_STALE_SEC
    starved_nums = [e["number"] for e in epics if _is_mega_epic_starved(e)]

    head_lines = ["[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]"]
    if is_stale:
        age_txt = f"{int(cache_age_sec // 60)}m" if cache_age_sec is not None else "unknown"
        head_lines.append(
            f"[STARVATION ALARM] PORTFOLIO_CACHE_STALE (age={age_txt}; refresh failed or offline)."
        )
    if starved_nums:
        nums_str = ", ".join(f"#{n}" for n in starved_nums[:12])
        head_lines.append(
            f"[STARVATION ALARM] Open Mega-Epic(s) starved (no active children or status:starved): {nums_str}"
        )

    tail_lines: list[str] = []
    if epics:
        tail_lines.append(f"Maturity Ladder: {MATURITY_LADDER}")

    body_lines: list[str] = []
    if not epics:
        body_lines.append("- (none open)")
    else:
        for idx, epic in enumerate(epics):
            num = epic["number"]
            title = epic.get("title") or "(untitled)"
            if len(title) > 72:
                title = title[:69].rstrip() + "..."
            mat = epic.get("maturity") or "PROPOSED"
            if _is_mega_epic_starved(epic):
                status = "STARVED"
            elif type(epic.get("active_children")) is int:
                status = f"active={epic['active_children']}"
            else:
                status = "open"
            candidate = f"- #{num} {title} [{mat}] ({status})"
            remaining = len(epics) - (idx + 1)
            overflow_note = f"- ...(+{remaining} more)" if remaining > 0 else ""
            # Check total length with head + body_lines + candidate + optional overflow + tail
            trial_lines = head_lines + body_lines + [candidate]
            if overflow_note:
                trial_lines.append(overflow_note)
            trial_lines.extend(tail_lines)
            if len("\n".join(trial_lines)) <= MAX_PORTFOLIO_DIGEST_CHARS:
                body_lines.append(candidate)
            else:
                more_cnt = len(epics) - idx
                body_lines.append(f"- ...(+{more_cnt} more)")
                break

    result = "\n".join(head_lines + body_lines + tail_lines)
    if len(result) > MAX_PORTFOLIO_DIGEST_CHARS:
        result = result[: MAX_PORTFOLIO_DIGEST_CHARS - 3].rstrip() + "..."
    return result


def build_strategic_portfolio_digest(
    ws_root: Path,
    cfg: dict[str, Any] | None = None,
    *,
    now_epoch: float | None = None,
) -> str:
    """Load/refresh `.ops/mega_epics_cache.json` and return portfolio digest ('' on external repos)."""
    if cfg is None:
        cfg = config_loader.load_config(ws_root)
    gh_repo = config_loader.resolve_github_repo(cfg=cfg)
    if not gh_repo:
        return ""

    cache_path = Path(ws_root) / ".ops" / "mega_epics_cache.json"
    now_ts = time.time() if now_epoch is None else float(now_epoch)

    cache_data = _read_portfolio_cache(cache_path, gh_repo)
    cache_age_sec: float | None = None
    if cache_data is not None:
        fetched_ts = _parse_portfolio_epoch(cache_data)
        if fetched_ts is not None:
            cache_age_sec = max(0.0, now_ts - fetched_ts)

    if cache_data is None or cache_age_sec is None or cache_age_sec > PORTFOLIO_CACHE_REFRESH_SEC:
        refreshed = _refresh_mega_epics_from_gh(gh_repo)
        if refreshed is not None:
            try:
                _write_portfolio_cache_atomic(cache_path, refreshed)
            except Exception:  # noqa: BLE001
                pass
            cache_data = refreshed
            cache_age_sec = 0.0

    if cache_data is None:
        return ""

    return _format_portfolio_digest(cache_data.get("mega_epics") or [], cache_age_sec=cache_age_sec)


def validate_mission_authority(mission: Any, workspace_root: Path) -> tuple[bool, str]:
    return pcp_engine.validate_mission_authority(mission, workspace_root)


def build_session_injection(payload: dict[str, Any]) -> dict[str, Any]:
    ws_paths = payload.get("workspacePaths") if isinstance(payload.get("workspacePaths"), list) else None
    cwd = payload.get("cwd") if isinstance(payload.get("cwd"), str) else None
    ws_root = pcp_engine.resolve_workspace_root(cwd, ws_paths)
    if ws_root is None:
        return {}
    ops_dir = ws_root / ".ops"
    if not ops_dir.is_dir():
        return {}

    plugin_root = os.environ.get("PLUGIN_ROOT") or str(Path(__file__).resolve().parent.parent)
    cfg = config_loader.load_config(ws_root)
    org_name = str(cfg.get("org_name") or "Fractalpus").upper()
    header_bits = [f"[{org_name} LIVE MISSION BRIEF | workspace={ws_root} | plugin={plugin_root}]"]
    update_banner = read_cached_update_banner(ws_root, plugin_root=Path(plugin_root))
    if update_banner:
        header_bits.append(update_banner)
    if org_vitals is not None:
        try:
            vitals_report = org_vitals.run_vitals(repo_root=ws_root, fast_local_only=True)
            vitals_banner = org_vitals.format_vitals_banner(vitals_report)
            if vitals_banner:
                header_bits.append(vitals_banner)
        except Exception:  # noqa: BLE001
            pass
    header_prefix = "\n".join(header_bits)

    # Fail closed if `.ops/MISSION.json` is missing or unreadable!
    mission_path = ops_dir / "MISSION.json"
    if not mission_path.is_file():
        msg = (
            f"{header_prefix}\n"
            "Notice: `.ops/MISSION.json` is missing — live board NOT auto-injected (fail-closed authority). "
            "Run `/init-org` or create a valid `.ops/MISSION.json` before relying on `.ops/CURRENT.md`.\n"
            f"{_AUTONOMIC_REFLEX}"
        )
        return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}

    try:
        mission = json.loads(mission_path.read_text(encoding="utf-8-sig"))
    except Exception:
        msg = (
            f"{header_prefix}\n"
            "Notice: `.ops/MISSION.json` is invalid JSON — live board NOT injected.\n"
            f"{_AUTONOMIC_REFLEX}"
        )
        return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}

    ok, reason = validate_mission_authority(mission, ws_root)
    if not ok:
        msg = (
            f"{header_prefix}\n"
            f"Notice: `.ops/MISSION.json` does NOT govern this session ({reason}). "
            "Verify live git/PR state and run `/init-org` or update `.ops/MISSION.json` if starting a new campaign.\n"
            f"{_AUTONOMIC_REFLEX}"
        )
        return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}

    rev = mission.get("revision", "?")
    auth = mission.get("authorized_by", "unknown")
    updated = mission.get("updated_utc", "unknown")
    header_bits.append(f"Authority: status=active rev={rev} authorized_by={auth} updated_utc={updated}")

    l0_m = config_loader.resolve_model("l0", cfg=cfg)
    l1_m = config_loader.resolve_model("l1", cfg=cfg)
    l2_m = config_loader.resolve_model("l2", cfg=cfg)
    sub_m = config_loader.resolve_model("subagent", cfg=cfg)
    worker_m = config_loader.resolve_model("worker", cfg=cfg)
    bm = cfg.get("banned_models") or {}
    univ_banned = ", ".join(str(x) for x in (bm.get("universal_substrings") or []))
    banned_clause = f" (banned: {univ_banned})" if univ_banned else ""
    sw_label = f"worker={worker_m}, subagent={sub_m}" if worker_m != sub_m else f"default subagent/worker={sub_m}"
    header_bits.append(
        f"Model Routing Mandate: L0={l0_m} | default L1={l1_m} | default L2={l2_m} | {sw_label}{banned_clause}."
    )
    if hasattr(config_loader, "resolve_topology"):
        topo = config_loader.resolve_topology(cfg=cfg)
    else:
        raw_topo = cfg.get("topology") if isinstance(cfg.get("topology"), dict) else {}
        topo = {
            "max_parallel_l1": raw_topo.get("max_parallel_l1", 8),
            "max_parallel_l2_per_l1": raw_topo.get("max_parallel_l2_per_l1", 6),
            "max_workers_per_l2": raw_topo.get("max_workers_per_l2", 5),
            "forbid_direct_code_edits_at": raw_topo.get("forbid_direct_code_edits_at", ["L0", "L1"]),
        }
    max_l1 = topo.get("max_parallel_l1", 8)
    max_l2 = topo.get("max_parallel_l2_per_l1", 6)
    max_wk = topo.get("max_workers_per_l2", 5)
    no_edit = ",".join(str(x).upper() for x in (topo.get("forbid_direct_code_edits_at") or ["l0", "l1"]))
    header_bits.append(
        f"Fractal Topology Mandate (limits: {max_l1} L1 | {max_l2} L2/L1 | {max_wk} workers/L2; no direct code edits at {no_edit}): "
        "Spawn L1/L2 via `fractalpus bus launch-one --level <L1|L2> --slot <slot> --title \"<title>\" --epic <N> --issue <M> --brief-file <brief.md> --output-dir <dir>` "
        "and L2 workers via `swarm{action:\"add\", workspace:\"inherit\"}`. WHY Fractalpus Parallelism Works:\n"
        "- Isolated context windows & zero context rot across independent conversations.\n"
        "- Independent `/swarm` boards at every level (zero cross-talk, reactive wakeup).\n"
        f"- True massive parallel fan-out across `L0 -> L1 -> L2 -> worker` ({max_l1} x {max_l2} x {max_wk})."
    )
    peer_swarms = config_loader.resolve_peer_swarms(cfg=cfg)
    for peer in peer_swarms:
        if isinstance(peer, dict) and str(peer.get("owner_label") or "").strip():
            pname = str(peer.get("name") or peer["owner_label"])
            proles = ",".join(str(r) for r in (peer.get("roles") or []))
            olb = str(peer["owner_label"]).strip()
            min_ft = int(peer.get("min_ready_feature_tickets") or 2)
            r_iss = peer.get("relay_issue")
            relay_txt = f" | relay=#{r_iss}" if r_iss else ""
            header_bits.append(
                f"Peer-Swarm Co-Ownership Mandate ({pname} | roles={proles} | label={olb} | min_feature_lanes={min_ft}{relay_txt}): "
                f"NEVER hog the backlog or relegate {pname} to docs/hygiene grunt work! Keep >= {min_ft} unblocked, first-class "
                f"feature tickets (`{olb}`, non-hygiene) curated on GitHub Issues (`fractalpus bus` mechanically blocks "
                f"local L1/L2 launches if peer feature lanes drop below {min_ft} or if you poach `{olb}`!), and post crisp SHA + lane updates on the relay at every wave."
            )
    gh_repo = config_loader.resolve_github_repo(cfg=cfg)
    if gh_repo:
        header_bits.append(
            f"GitHub Board Mandate (repo={gh_repo}): Plan on GitHub Epics & Sub-Issues (`fractalpus board`) BEFORE spawning waves; "
            f"run `fractalpus board` on wake-up, bind every L1/L2 to a distinct "
            "`--epic <N> --issue <M>` + disjoint file boundary (`fractalpus bus` enforces this!), and sync status & receipts "
            "on claim (`in-progress`), PR open (`in-review`, required with `gh_issue_updated: true` before `DONE.json` validates!), "
            "and merge (`close`/SHA)."
        )
    else:
        header_bits.append(
            "GitHub Issues Planning Law: Plan on GitHub Epics & Sub-Issues (`fractalpus board`) BEFORE spawning waves; "
            "bind every L1/L2 to a distinct `--epic <N> --issue <M>` + disjoint file boundary; "
            "sync status & receipts on claim (`in-progress`), PR open (`in-review`), and merge (`close`/SHA). "
            "(Set `github.repo` in `.ops/fractalpus.json` to enable hard pre-launch enforcement.)"
        )
    header_bits.append(
        "Research-First & RSI Mandate: For non-trivial epics, run Phase 1 read-only scouts "
        "(researcher+architect+skeptic -> disjoint plan.md) via `/research-plan` BEFORE editing code; "
        "keep coordinators razor-thin (<30 steps/wave) via `chief_of_staff` (`/ops-delegate`); "
        "capture wave lessons in `/rsi-loop`."
    )
    portfolio_digest = build_strategic_portfolio_digest(ws_root, cfg=cfg)
    if portfolio_digest:
        header_bits.append(portfolio_digest)
    header_bits.append(_AUTONOMIC_REFLEX)

    current_path, board_status = pcp_engine.resolve_validated_board_path(ws_root)
    if board_status != "ok" or current_path is None:
        return {}

    body = current_path.read_text(encoding="utf-8", errors="replace").strip()
    if not body:
        return {}
    max_chars = int(config_loader.resolve_shift_budgets(cfg=cfg).get("max_current_chars", MAX_CURRENT_CHARS))
    if len(body) > max_chars:
        body = body[:max_chars].rstrip() + f"\n...[truncated at {max_chars} chars; read `{current_path.name}` directly]"

    msg = "\n".join(header_bits) + "\n\n" + body
    return {"injectSteps": [{"systemMessage": {"systemMessage": msg}}]}


def _run_self_test() -> int:
    global _refresh_mega_epics_from_gh
    orig_refresh = _refresh_mega_epics_from_gh
    gh_calls: list[str] = []
    mock_result: dict[str, Any] | None = None

    def _mock_refresh(gh_repo: str, *, timeout: float = PORTFOLIO_REFRESH_TIMEOUT_SEC) -> dict[str, Any] | None:
        _ = timeout
        gh_calls.append(gh_repo)
        return mock_result

    _refresh_mega_epics_from_gh = _mock_refresh
    with tempfile.TemporaryDirectory() as td:
        root = Path(td) / "demo_repo"
        ops = root / ".ops"
        ops.mkdir(parents=True)
        (ops / "CURRENT.md").write_text("# Current Mission\nShip v1 cleanly.", encoding="utf-8")

        # 1. Missing MISSION.json -> fails closed (NEVER injects CURRENT.md!), still injects reflex
        r_nomiss = build_session_injection({"cwd": str(root)})
        txt_nm = r_nomiss["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "missing" in txt_nm.lower() and "Ship v1 cleanly." not in txt_nm, r_nomiss
        assert _AUTONOMIC_REFLEX in txt_nm and "Research-First & RSI Mandate" not in txt_nm, r_nomiss

        # 1b. Invalid JSON MISSION.json -> fails closed, still injects reflex
        (ops / "MISSION.json").write_text("{not valid json", encoding="utf-8")
        r_badjson = build_session_injection({"cwd": str(root)})
        txt_bj = r_badjson["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "invalid json" in txt_bj.lower() and "Ship v1 cleanly." not in txt_bj, r_badjson
        assert _AUTONOMIC_REFLEX in txt_bj and "Research-First & RSI Mandate" not in txt_bj, r_badjson

        # 2. Active exact matching scope -> injects .ops/CURRENT.md
        (ops / "MISSION.json").write_text(
            json.dumps({
                "status": "active", "scope_repo": ".", "revision": 3,
                "authorized_by": "human", "superseded_by": None, "updated_utc": "2026-12-17T22:00:00Z",
            }),
            encoding="utf-8",
        )
        r_ok = build_session_injection({"cwd": str(root)})
        assert "Ship v1 cleanly." in r_ok["injectSteps"][0]["systemMessage"]["systemMessage"], r_ok

        # 3. Custom `current_state_path` inside workspace works; escaping workspace fails closed
        (root / "ops").mkdir()
        (root / "ops" / "CURRENT-STATE.md").write_text("# Custom Board\nAlt path works.", encoding="utf-8")
        (ops / "ORG_CONFIG.json").write_text(json.dumps({"current_state_path": "ops/CURRENT-STATE.md"}), encoding="utf-8")
        r_alt = build_session_injection({"cwd": str(root)})
        assert "Alt path works." in r_alt["injectSteps"][0]["systemMessage"]["systemMessage"], r_alt

        (ops / "ORG_CONFIG.json").write_text(json.dumps({"current_state_path": "../outside.md"}), encoding="utf-8")
        assert build_session_injection({"cwd": str(root)}) == {}
        (ops / "ORG_CONFIG.json").unlink()

        # 4. Superseded (string OR malformed non-string) -> fails closed
        for bad_sup in ("mission-v2", 42, True):
            (ops / "MISSION.json").write_text(
                json.dumps({"status": "active", "scope_repo": ".", "superseded_by": bad_sup}),
                encoding="utf-8",
            )
            r_sup = build_session_injection({"cwd": str(root)})
            txt_sup = r_sup["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "Ship v1 cleanly." not in txt_sup, (bad_sup, r_sup)
            assert _AUTONOMIC_REFLEX in txt_sup and "Research-First & RSI Mandate" not in txt_sup, (bad_sup, r_sup)

        # 5. Parent or child scope_repo spoofing -> fails closed (exact equality!)
        for bad_scope in (str(Path(td)), str(root / "subdir")):
            (ops / "MISSION.json").write_text(
                json.dumps({"status": "active", "scope_repo": bad_scope, "superseded_by": None}),
                encoding="utf-8",
            )
            r_mis = build_session_injection({"cwd": str(root)})
            assert "scope_mismatch" in r_mis["injectSteps"][0]["systemMessage"]["systemMessage"], (bad_scope, r_mis)

        # 6. .ops/fractalpus.json `github` block injects mandatory GitHub Board banner
        (ops / "MISSION.json").write_text(
            json.dumps({"status": "active", "scope_repo": ".", "revision": 4, "authorized_by": "human", "superseded_by": None}),
            encoding="utf-8",
        )
        (ops / "fractalpus.json").write_text(
            json.dumps({
                "github": {
                    "repo": "owner/repo",
                    "peer_swarms": [{"name": "Partner Swarm", "roles": ["build", "qa"], "owner_label": "owner:partner-swarm", "min_ready_feature_tickets": 2, "relay_issue": 1}],
                },
            }),
            encoding="utf-8",
        )
        r_gh = build_session_injection({"cwd": str(root)})
        msg_gh = r_gh["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "GitHub Board Mandate (repo=owner/repo)" in msg_gh, r_gh
        assert "Epics & Sub-Issues" in msg_gh and "fractalpus board" in msg_gh, r_gh
        assert "Model Routing Mandate: L0=gemini-4-neon-xhigh | default L1=gemini-4-neon-medium | default L2=gemini-helium-high | default subagent/worker=gemini-helium-medium" in msg_gh, r_gh
        assert "Fractal Topology Mandate" in msg_gh, r_gh
        assert "fractalpus bus launch-one" in msg_gh, r_gh
        assert "org_bus.py" not in msg_gh and "gh_board.py" not in msg_gh, r_gh
        assert "Peer-Swarm Co-Ownership Mandate (Partner Swarm" in msg_gh, r_gh
        assert _AUTONOMIC_REFLEX in msg_gh, r_gh
        assert "Research-First & RSI Mandate" in msg_gh, r_gh

        # 7. Uninitialized repo -> silent {}
        plain = Path(td) / "plain_repo"
        plain.mkdir()
        assert build_session_injection({"cwd": str(plain)}) == {}

        # 8. Offline SemVer 2.0.0 update banner (.ops/fractalpus.lock.json)
        p_chain = [
            "1.0.0-alpha",
            "1.0.0-alpha.1",
            "1.0.0-alpha.beta",
            "1.0.0-beta",
            "1.0.0-beta.2",
            "1.0.0-beta.11",
            "1.0.0-rc.1",
            "1.0.0",
        ]
        for idx in range(len(p_chain) - 1):
            a_sv = _parse_semver(p_chain[idx])
            b_sv = _parse_semver(p_chain[idx + 1])
            assert a_sv is not None and b_sv is not None
            assert _compare_semver(a_sv, b_sv) == -1, (p_chain[idx], p_chain[idx + 1])
            assert _compare_semver(b_sv, a_sv) == 1, (p_chain[idx + 1], p_chain[idx])
        assert _compare_semver(_parse_semver("1.2.0+build.1"), _parse_semver("1.2.0+build.2")) == 0  # type: ignore[arg-type]

        lock_path = ops / "fractalpus.lock.json"
        lock_path.write_text(
            "\ufeff" + json.dumps({"installed_version": "1.1.0", "latest_version": "1.2.0"}),
            encoding="utf-8",
        )
        assert read_cached_update_banner(root) == "[FRACTALPUS UPDATE AVAILABLE: 1.1.0 -> 1.2.0]"

        # Prerelease < release shows banner; release > prerelease suppresses
        lock_path.write_text(json.dumps({"installed_version": "1.2.0-rc.1", "latest_version": "1.2.0"}), encoding="utf-8")
        assert read_cached_update_banner(root) == "[FRACTALPUS UPDATE AVAILABLE: 1.2.0-rc.1 -> 1.2.0]"
        lock_path.write_text(json.dumps({"installed_version": "1.2.0", "latest_version": "1.2.0-rc.1"}), encoding="utf-8")
        assert read_cached_update_banner(root) == ""

        # Equal, downgrade, stale update_available flag, build metadata only, invalid, non-dict -> silent
        for bad_lock in (
            json.dumps({"installed_version": "1.2.0", "latest_version": "1.2.0", "update_available": True}),
            json.dumps({"installed_version": "1.3.0", "latest_version": "1.2.0", "update_available": True}),
            json.dumps({"installed_version": "1.2.0+b1", "latest_version": "1.2.0+b2"}),
            json.dumps({"installed_version": "dev", "latest_version": "1.2.0"}),
            json.dumps({"installed_version": "1.1.0", "latest_version": "latest"}),
            json.dumps({"installed_version": "1.1.0", "latest_version": 200}),
            json.dumps(["not", "a", "dict"]),
            "{corrupt",
        ):
            lock_path.write_text(bad_lock, encoding="utf-8")
            assert read_cached_update_banner(root) == "", bad_lock

        # Fallback to plugin.json version when installed_version/version absent
        fake_plugin = Path(td) / "fake_plugin"
        fake_plugin.mkdir()
        (fake_plugin / "plugin.json").write_text(json.dumps({"version": "1.0.5"}), encoding="utf-8")
        lock_path.write_text(json.dumps({"latest_version": "1.2.0"}), encoding="utf-8")
        assert read_cached_update_banner(root, plugin_root=fake_plugin) == "[FRACTALPUS UPDATE AVAILABLE: 1.0.5 -> 1.2.0]"

        # Banner placed before body so max_current_chars truncation NEVER clips it
        (ops / "CURRENT.md").write_text("X" * 6000, encoding="utf-8")
        lock_path.write_text(json.dumps({"installed_version": "1.1.0", "latest_version": "1.2.0"}), encoding="utf-8")
        r_upd = build_session_injection({"cwd": str(root)})
        msg_upd = r_upd["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert msg_upd.splitlines()[1] == "[FRACTALPUS UPDATE AVAILABLE: 1.1.0 -> 1.2.0]", msg_upd[:300]
        assert "truncated at" in msg_upd, msg_upd[-200:]

        # 9. Strategic Portfolio digest & starvation alarms (mocked offline)
        if True:
            # 9a. External Cold Day-1 Repo (github.repo == "") -> silent skip, zero gh calls
            (ops / "CURRENT.md").write_text("# Current Mission\nShip v1 cleanly.", encoding="utf-8")
            (ops / "fractalpus.json").write_text(json.dumps({"github": {"repo": ""}}), encoding="utf-8")
            cache_path = ops / "mega_epics_cache.json"
            if cache_path.exists():
                cache_path.unlink()
            gh_calls.clear()
            r_ext = build_session_injection({"cwd": str(root)})
            msg_ext = r_ext["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "[STRATEGIC PORTFOLIO" not in msg_ext, msg_ext
            assert "[STARVATION ALARM]" not in msg_ext, msg_ext
            assert gh_calls == [], gh_calls

            # Restore configured github.repo for remaining portfolio tests
            (ops / "fractalpus.json").write_text(json.dumps({"github": {"repo": "owner/repo"}}), encoding="utf-8")
            now_iso = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")

            # 9b. Fresh cache with non-starved mega-epic -> digest injected, no alarm, <= 1200 chars
            cache_path.write_text(
                json.dumps({
                    "schema": "mega_epic_portfolio.v1",
                    "fetched_at": now_iso,
                    "repo": "owner/repo",
                    "mega_epics": [
                        {
                            "number": 317,
                            "title": "Mega-Epic D: Strategic Continuity & RSI",
                            "updatedAt": now_iso,
                            "labels": ["type:mega-epic", "maturity:implemented"],
                            "maturity": "IMPLEMENTED",
                            "active_children": 1,
                        }
                    ],
                }),
                encoding="utf-8",
            )
            gh_calls.clear()
            r_pf = build_session_injection({"cwd": str(root)})
            msg_pf = r_pf["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]" in msg_pf, msg_pf
            assert "#317" in msg_pf and "IMPLEMENTED" in msg_pf, msg_pf
            assert MATURITY_LADDER in msg_pf, msg_pf
            assert "[STARVATION ALARM]" not in msg_pf, msg_pf
            assert gh_calls == [], gh_calls
            pf_digest = build_strategic_portfolio_digest(root)
            assert len(pf_digest) <= MAX_PORTFOLIO_DIGEST_CHARS, len(pf_digest)

            # 9c. Starved mega-epic via active_children == 0 -> [STARVATION ALARM]
            cache_path.write_text(
                json.dumps({
                    "schema": "mega_epic_portfolio.v1",
                    "fetched_at": now_iso,
                    "repo": "owner/repo",
                    "mega_epics": [
                        {
                            "number": 318,
                            "title": "Orphan Mega-Epic",
                            "labels": ["type:mega-epic"],
                            "active_children": 0,
                        }
                    ],
                }),
                encoding="utf-8",
            )
            d_starved0 = build_strategic_portfolio_digest(root)
            assert "[STARVATION ALARM]" in d_starved0 and "#318" in d_starved0 and "STARVED" in d_starved0, d_starved0

            # 9c2. Starved mega-epic via status:starved label; active_children=None is NOT starved
            cache_path.write_text(
                json.dumps({
                    "schema": "mega_epic_portfolio.v1",
                    "fetched_at": now_iso,
                    "repo": "owner/repo",
                    "mega_epics": [
                        {
                            "number": 319,
                            "title": "Labeled Starved Epic",
                            "labels": [{"name": "type:mega-epic"}, {"name": "status:starved"}],
                            "active_children": None,
                        },
                        {
                            "number": 320,
                            "title": "Unknown Children Not Starved",
                            "labels": [{"name": "type:mega-epic"}, {"name": "maturity:unit_verified"}],
                            "active_children": None,
                        },
                    ],
                }),
                encoding="utf-8",
            )
            d_starved_lbl = build_strategic_portfolio_digest(root)
            assert "[STARVATION ALARM]" in d_starved_lbl and "#319" in d_starved_lbl, d_starved_lbl
            assert "#320" in d_starved_lbl and "UNIT_VERIFIED" in d_starved_lbl and "(open)" in d_starved_lbl, d_starved_lbl
            assert "#320" not in d_starved_lbl.splitlines()[1], d_starved_lbl

            # 9d. Stale cache (> 3600s) with failed refresh -> PORTFOLIO_CACHE_STALE alarm
            stale_epoch = time.time() - 7200
            cache_path.write_text(
                json.dumps({
                    "schema": "mega_epic_portfolio.v1",
                    "fetched_at_epoch": stale_epoch,
                    "repo": "owner/repo",
                    "mega_epics": [
                        {
                            "number": 317,
                            "title": "Mega-Epic D",
                            "labels": ["type:mega-epic"],
                            "active_children": 2,
                        }
                    ],
                }),
                encoding="utf-8",
            )
            gh_calls.clear()
            d_stale = build_strategic_portfolio_digest(root)
            assert len(gh_calls) == 1, gh_calls
            assert "[STARVATION ALARM]" in d_stale and "PORTFOLIO_CACHE_STALE" in d_stale, d_stale

            # 9e. Corrupt cache JSON or malformed mega_epics -> fails open gracefully without crashing
            cache_path.write_text("{corrupt json!!!", encoding="utf-8")
            assert build_strategic_portfolio_digest(root) == ""
            cache_path.write_text(json.dumps({"schema": "mega_epic_portfolio.v1", "fetched_at": now_iso, "repo": "owner/repo", "mega_epics": {}}), encoding="utf-8")
            assert _read_portfolio_cache(cache_path, "owner/repo") is None

            # 9f. Successful refresh writes cache atomically with gh label dicts & does not false-starve
            mock_result = {
                "schema": PORTFOLIO_CACHE_SCHEMA,
                "fetched_at": now_iso,
                "repo": "owner/repo",
                "truncated": False,
                "mega_epics": [
                    _normalize_mega_epic({
                        "number": 401,
                        "title": "Freshly Fetched Epic",
                        "updatedAt": now_iso,
                        "labels": [{"name": "type:mega-epic"}, {"name": "maturity:implemented"}],
                    })
                ],
            }
            d_refreshed = build_strategic_portfolio_digest(root)
            assert "#401" in d_refreshed and "IMPLEMENTED" in d_refreshed, d_refreshed
            assert "[STARVATION ALARM]" not in d_refreshed, d_refreshed
            saved = json.loads(cache_path.read_text(encoding="utf-8"))
            assert saved["schema"] == "mega_epic_portfolio.v1" and saved["repo"] == "owner/repo", saved
            assert "active_children" not in saved["mega_epics"][0], saved

            # 9g. Huge CURRENT.md (> 6000 chars) -> portfolio digest survives outside 4096 clamp
            (ops / "CURRENT.md").write_text("Y" * 6500, encoding="utf-8")
            r_huge = build_session_injection({"cwd": str(root)})
            msg_huge = r_huge["injectSteps"][0]["systemMessage"]["systemMessage"]
            assert "[STRATEGIC PORTFOLIO — OPEN MEGA-EPICS]" in msg_huge, msg_huge
            assert "#401" in msg_huge and MATURITY_LADDER in msg_huge, msg_huge
            assert "truncated at" in msg_huge, msg_huge[-200:]

            # 9h. Many long Mega-Epics -> strictly <= 1200 chars
            many = [
                {
                    "number": 500 + i,
                    "title": f"Very Long Strategic Mega-Epic Title Number {i} " + ("Z" * 80),
                    "labels": ["type:mega-epic", "maturity:proposed"],
                    "active_children": 1,
                }
                for i in range(40)
            ]
            d_many = _format_portfolio_digest(many, cache_age_sec=10.0)
            assert len(d_many) <= MAX_PORTFOLIO_DIGEST_CHARS, len(d_many)
            assert MATURITY_LADDER in d_many, d_many
    _refresh_mega_epics_from_gh = orig_refresh

    print("PASS: all session_start checks verified (missing-mission fail-closed, exact scope equality, typed supersession, containment, GitHub board mandate, offline SemVer update banner, strategic portfolio digest & starvation alarms).")
    return 0


def main() -> None:
    if len(sys.argv) == 2 and sys.argv[1] == "--self-test":
        raise SystemExit(_run_self_test())
    try:
        stdin_buf = getattr(sys.stdin, "buffer", None)
        if stdin_buf is not None:
            raw = stdin_buf.read().decode("utf-8-sig", errors="replace")
        else:
            raw = sys.stdin.read().lstrip("\ufeff")
        if not raw.strip():
            sys.stdout.write("{}")
            return
        payload = json.loads(raw)
        sys.stdout.write(json.dumps(build_session_injection(payload)))
    except Exception:
        sys.stdout.write("{}")


if __name__ == "__main__":
    main()
