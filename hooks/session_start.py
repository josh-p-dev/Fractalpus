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

    print("PASS: all 9 hardened session_start checks verified (missing-mission fail-closed, exact scope equality, typed supersession, containment, GitHub board mandate, offline SemVer update banner).")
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
