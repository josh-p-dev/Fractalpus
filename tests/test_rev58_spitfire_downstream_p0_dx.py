"""Behavioral E2E tests for Rev 58 P0 Spitfire-Video downstream field-report cures (#2588).

Proves all 6 real-world downstream cures with real filesystem, git repos, CLI parsers,
and isolated subprocess checks (zero mock-tautologies, zero cement pins):
1. Downstream `check_public_hygiene` + `impulse_gate` pre-PR gate allows clean downstream
   repos (including creative media & UI files) while still hard-blocking secrets and Hard
   Privacy Rail artifacts (`.ops/captures/**`, `*.cul-capture.*`, `DevToolsActivePort`,
   `browser-profile/`).
2. `cards.rebind_children` follows Shift 1 -> Shift 2 rotation chains cleanly with 0
   mismatch warnings, skips retired Shift 2 successors, and still rejects unrelated CIDs.
3. `cards._stamp_retired_shift_cards` & `lifecycle.retire_conversation_tree` reliably
   stamp both `<shifts_dir>/<cid>.json` and `<repo_root>/.ops/shifts/<cid>.json`.
4. `shift_staleness_guard` on RED allows safe atomic closeout git commands
   (`git add -- <explicit>`, `git commit -m ...`, `fractalpus board transition`) while
   still hard-blocking wildcard `git add`, `--no-verify`/`--amend`/`-a`, force-push,
   new non-rotation launches, and source edits.
5. `board_cells.cli` `create-issue` alias parses identically to `create`.
6. `adhoc_interceptor` allows read-only `Get-ChildItem`/`gci .ops/shifts` and read-only
   `rglob('*.py')` regex searches while still intercepting status JSON parsers and AST/LOC
   architecture scans.
7. `init_cell.cmd_init` idempotently generates/updates `.ops/.gitignore` with all v3.5-v3.9
   runtime artifact patterns without duplicating entries.
"""
from __future__ import annotations

import argparse
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

from fractalpus.board_cells import cli as board_cli
from fractalpus.commands.cli_cells import init_cell
from fractalpus.smartscripts.adhoc_interceptor import (
    clear_health_cache,
    evaluate_shell_command,
)
from fractalpus.supervisor import cards as sup_cards
from fractalpus.supervisor import lifecycle as sup_lifecycle
from hooks import pre_tool_use_dispatcher as disp
from hooks import shift_staleness_guard as ssg
from hooks.guards import impulse_gate

REPO_ROOT = Path(__file__).resolve().parent.parent
HYGIENE_SCRIPT = REPO_ROOT / "scripts" / "check_public_hygiene.py"


def _load_hygiene_module() -> ModuleType:
    mod_name = "check_public_hygiene_rev58"
    existing = sys.modules.get(mod_name)
    if existing is not None:
        return existing
    spec = importlib.util.spec_from_file_location(mod_name, str(HYGIENE_SCRIPT))
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    sys.modules[mod_name] = module
    spec.loader.exec_module(module)
    return module


check_public_hygiene = _load_hygiene_module()


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=True,
    )


def _init_downstream_git_repo(repo: Path, *, is_self_flag: bool | None = False) -> Path:
    repo.mkdir(parents=True, exist_ok=True)
    _git(repo, "init")
    _git(repo, "config", "user.name", "Downstream Tester")
    _git(repo, "config", "user.email", "tester@spitfire.example")
    if is_self_flag is not None:
        ops_dir = repo / ".ops"
        ops_dir.mkdir(parents=True, exist_ok=True)
        (ops_dir / "fractalpus.json").write_text(
            json.dumps(
                {
                    "schema_version": "1.0",
                    "repo_profile": {
                        "primary_stack": "TypeScript",
                        "pre_pr_verify": {
                            "is_fractalpus_self": is_self_flag,
                        },
                    },
                },
                indent=2,
            )
            + "\n",
            encoding="utf-8",
        )
    (repo / "src").mkdir(parents=True, exist_ok=True)
    (repo / "src" / "renderer.py").write_text(
        "def render_frame(frame_idx: int) -> int:\n    return frame_idx * 2\n",
        encoding="utf-8",
    )
    (repo / "ui").mkdir(parents=True, exist_ok=True)
    (repo / "ui" / "timeline.tsx").write_text(
        "export function Timeline() { return null; }\n",
        encoding="utf-8",
    )
    (repo / "demo.png").write_bytes(b"\x89PNG\r\n\x1a\n\x00\x00\x00\rIHDRdownstream-media")
    _git(repo, "add", "src/renderer.py", "ui/timeline.tsx", "demo.png")
    _git(repo, "commit", "-m", "initial downstream commit")
    return repo


# ---------------------------------------------------------------------------
# 1. P0 #1 — Downstream check_public_hygiene & impulse_gate pre-PR gate
# ---------------------------------------------------------------------------


def test_downstream_repo_passes_hygiene_and_impulse_gate_with_creative_media_and_ui(
    tmp_path: Path,
) -> None:
    repo = _init_downstream_git_repo(tmp_path / "spitfire_clean", is_self_flag=False)
    # Stage a clean edit so _run_fail_closed_pre_pr_gate actively runs both gates.
    (repo / "src" / "renderer.py").write_text(
        "def render_frame(frame_idx: int) -> int:\n    return frame_idx * 3\n",
        encoding="utf-8",
    )
    _git(repo, "add", "src/renderer.py")

    report = check_public_hygiene.scan_repo(repo)
    assert report["downstream"] is True
    assert report["ok"] is True, report["findings"]
    assert report["findings"] == []
    assert report["parity"]["checked"] is False
    assert report["doc_sync"]["checked"] is False

    # CLI --downstream and auto-detection both exit 0 cleanly.
    proc = subprocess.run(
        [sys.executable, "-I", "-B", str(HYGIENE_SCRIPT), "--repo", str(repo), "--only-violations"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc.returncode == 0, proc.stdout + proc.stderr
    assert proc.stdout == ""

    proc_flag = subprocess.run(
        [sys.executable, "-I", "-B", str(HYGIENE_SCRIPT), "--repo", str(repo), "--downstream", "--json"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        check=False,
    )
    assert proc_flag.returncode == 0, proc_flag.stdout + proc_flag.stderr
    assert json.loads(proc_flag.stdout)["downstream"] is True

    # Real impulse_gate pre-PR gate must NOT hard-block this clean downstream repo.
    block_msg = impulse_gate._run_fail_closed_pre_pr_gate(repo)
    assert block_msg is None, block_msg


def test_downstream_repo_still_hard_blocks_leaked_secret_and_privacy_rail_artifacts(
    tmp_path: Path,
) -> None:
    # 1a. Leaked secret in downstream repo -> HARD BLOCKED by scan_repo AND impulse_gate.
    secret_repo = _init_downstream_git_repo(tmp_path / "spitfire_secret", is_self_flag=False)
    leaked_token = "sk-" + "AbCdEfGhIjKlMnOpQrStUvWxYz123456"
    (secret_repo / "src" / "config.py").write_text(
        f'API_KEY = "{leaked_token}"\n',
        encoding="utf-8",
    )
    _git(secret_repo, "add", "src/config.py")

    secret_report = check_public_hygiene.scan_repo(secret_repo)
    assert secret_report["downstream"] is True
    assert secret_report["ok"] is False
    assert any(f["rule"] == "openai_api_key" for f in secret_report["findings"]), secret_report["findings"]

    block_secret = impulse_gate._run_fail_closed_pre_pr_gate(secret_repo)
    assert block_secret is not None
    assert "PRE-PR GATE" in block_secret
    assert "openai_api_key" in block_secret

    # 1b. Hard Privacy Rail `.ops/captures/leak.png` in downstream repo -> HARD BLOCKED.
    cap_repo = _init_downstream_git_repo(tmp_path / "spitfire_capture", is_self_flag=False)
    cap_file = cap_repo / ".ops" / "captures" / "leak.png"
    cap_file.parent.mkdir(parents=True, exist_ok=True)
    cap_file.write_bytes(b"\x89PNG\r\n\x1a\nprivate-desktop-capture")
    _git(cap_repo, "add", "-f", ".ops/captures/leak.png")

    cap_report = check_public_hygiene.scan_repo(cap_repo)
    assert cap_report["downstream"] is True
    assert cap_report["ok"] is False
    assert any(
        f["kind"] == "privacy_media" and f["path"] == ".ops/captures/leak.png"
        for f in cap_report["findings"]
    ), cap_report["findings"]

    block_cap = impulse_gate._run_fail_closed_pre_pr_gate(cap_repo)
    assert block_cap is not None
    assert "PRE-PR GATE" in block_cap
    assert ".ops/captures/leak.png" in block_cap

    # 1c. DevToolsActivePort & browser-profile/ & *.cul-capture.* also blocked in downstream repos.
    rail_repo = _init_downstream_git_repo(tmp_path / "spitfire_rail", is_self_flag=False)
    for rel in (
        "tmp/DevToolsActivePort",
        "browser-profile/Cookies",
        "assets/frame.cul-capture.png",
    ):
        p = rail_repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"leak")
    rail_report = check_public_hygiene.scan_repo(rail_repo)
    assert rail_report["ok"] is False
    flagged_paths = {f["path"] for f in rail_report["findings"]}
    assert {
        "tmp/DevToolsActivePort",
        "browser-profile/Cookies",
        "assets/frame.cul-capture.png",
    }.issubset(flagged_paths), rail_report["findings"]


# ---------------------------------------------------------------------------
# 2. P1 #3 — bus rebind follows rotated Shift 2 children & stamps retired cards
# ---------------------------------------------------------------------------


def test_rebind_follows_rotated_shift2_child_and_rejects_unrelated_mismatch(
    tmp_path: Path,
) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    lane_dir = tmp_path / "lane_video"
    lane_dir.mkdir(parents=True, exist_ok=True)

    old_parent = "l0-shift-1"
    new_parent = "l0-shift-2"
    cid_s1 = "l1-video-shift-1"
    cid_s2 = "l1-video-shift-2"

    # Retired Shift 1 index card points via successor_cid to live Shift 2.
    s1_index = shifts_dir / f"{cid_s1}.json"
    s1_index.write_text(
        json.dumps(
            {
                "conversation_id": cid_s1,
                "parent_conversation_id": old_parent,
                "slot": "l1-video",
                "level": "L1",
                "status": "retired",
                "retired": True,
                "active": False,
                "successor_cid": cid_s2,
            }
        ),
        encoding="utf-8",
    )

    # Live Shift 2 overwrote output_dir/pcp_card.json and has its own shifts_dir/<cid_s2>.json.
    s2_card_payload = {
        "conversation_id": cid_s2,
        "previous_shift_cid": cid_s1,
        "parent_conversation_id": old_parent,
        "slot": "l1-video",
        "level": "L1",
        "status": "active",
        "active": True,
        "retired": False,
        "output_dir": str(lane_dir),
    }
    shared_pcp_card = lane_dir / "pcp_card.json"
    shared_pcp_card.write_text(json.dumps(s2_card_payload), encoding="utf-8")
    s2_index = shifts_dir / f"{cid_s2}.json"
    s2_index.write_text(json.dumps(s2_card_payload), encoding="utf-8")

    # Also include a second slot whose shared pcp_card.json has a TRULY unrelated CID mismatch.
    bad_lane = tmp_path / "lane_unrelated"
    bad_lane.mkdir(parents=True, exist_ok=True)
    bad_pcp = bad_lane / "pcp_card.json"
    bad_pcp.write_text(
        json.dumps(
            {
                "conversation_id": "totally-unrelated-cid-999",
                "parent_conversation_id": old_parent,
                "slot": "l1-other",
                "level": "L1",
                "status": "active",
            }
        ),
        encoding="utf-8",
    )

    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "parent_conversation_id": old_parent,
                "conversations": [
                    {
                        "slot": "l1-video",
                        "conversation_id": cid_s1,
                        "parent_conversation_id": old_parent,
                        "output_dir": str(lane_dir),
                        "pcp_card_path": str(shared_pcp_card),
                        "pcp_card_indices": [str(s1_index)],
                        "status": "active",
                    },
                    {
                        "slot": "l1-mismatch",
                        "conversation_id": "l1-expected-cid",
                        "parent_conversation_id": old_parent,
                        "output_dir": str(bad_lane),
                        "pcp_card_path": str(bad_pcp),
                        "status": "active",
                    },
                ],
            }
        ),
        encoding="utf-8",
    )

    notified: list[str] = []
    res, rc = sup_cards.rebind_children(
        manifest_path=manifest_path,
        new_parent_cid=new_parent,
        shifts_dir=str(shifts_dir),
        send_msg_fn=lambda target_cid, _msg: (notified.append(target_cid) or {"ok": True}),
    )
    assert rc == 0, res

    # Slot 1 rotated Shift 1 -> Shift 2 was cleanly rebound with ZERO mismatch warnings.
    video_rebound = [r for r in res["rebound"] if r["slot"] == "l1-video"]
    assert len(video_rebound) == 1, res
    assert video_rebound[0]["conversation_id"] == cid_s2
    assert video_rebound[0]["previous_shift_cid"] == cid_s1
    assert cid_s2 in notified
    assert cid_s1 not in notified
    assert not any(cid_s2 in w for w in res["warnings"]), res["warnings"]

    # Both Shift 2 cards and the manifest entry now point to new_parent & cid_s2.
    assert json.loads(shared_pcp_card.read_text(encoding="utf-8"))["parent_conversation_id"] == new_parent
    assert json.loads(s2_index.read_text(encoding="utf-8"))["parent_conversation_id"] == new_parent
    updated_manifest = json.loads(manifest_path.read_text(encoding="utf-8"))
    video_entry = next(e for e in updated_manifest["conversations"] if e["slot"] == "l1-video")
    assert video_entry["conversation_id"] == cid_s2
    assert video_entry["parent_conversation_id"] == new_parent

    # Unrelated CID mismatch MUST still emit a skip warning and NOT overwrite bad_pcp.
    assert any(
        "mismatched conversation_id" in w and "totally-unrelated-cid-999" in w
        for w in res["warnings"]
    ), res["warnings"]
    assert json.loads(bad_pcp.read_text(encoding="utf-8"))["parent_conversation_id"] == old_parent


def test_rebind_skips_rotated_shift2_when_shift2_is_retired(tmp_path: Path) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    lane_dir = tmp_path / "lane_done"
    lane_dir.mkdir(parents=True, exist_ok=True)

    cid_s1 = "l1-done-s1"
    cid_s2 = "l1-done-s2"
    shared_card = lane_dir / "pcp_card.json"
    shared_card.write_text(
        json.dumps(
            {
                "conversation_id": cid_s2,
                "previous_shift_cid": cid_s1,
                "parent_conversation_id": "l0-old",
                "slot": "l1-done",
                "status": "retired",
                "retired": True,
                "active": False,
            }
        ),
        encoding="utf-8",
    )
    manifest_path = tmp_path / "manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "parent_conversation_id": "l0-old",
                "conversations": [
                    {
                        "slot": "l1-done",
                        "conversation_id": cid_s1,
                        "output_dir": str(lane_dir),
                        "pcp_card_path": str(shared_card),
                        "status": "active",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    res, rc = sup_cards.rebind_children(
        manifest_path=manifest_path,
        new_parent_cid="l0-new",
        shifts_dir=str(shifts_dir),
        no_notify=True,
    )
    assert rc == 0
    assert res["rebound"] == []
    assert any(
        s["conversation_id"] == cid_s2 and s["reason"] == "card_retired"
        for s in res["skipped"]
    ), res["skipped"]


def test_stamp_retired_shift_cards_guarantees_canonical_and_repo_ops_cards(
    tmp_path: Path,
) -> None:
    custom_shifts = tmp_path / "external_shifts"
    custom_shifts.mkdir(parents=True, exist_ok=True)
    repo_root = tmp_path / "downstream_repo"
    ops_shifts = repo_root / ".ops" / "shifts"
    ops_shifts.mkdir(parents=True, exist_ok=True)

    cid = "cid-retire-stamp-2588"
    card_ext = custom_shifts / f"{cid}.json"
    card_ops = ops_shifts / f"{cid}.json"
    for path in (card_ext, card_ops):
        path.write_text(
            json.dumps(
                {
                    "conversation_id": cid,
                    "status": "active",
                    "active": True,
                    "retired": False,
                }
            ),
            encoding="utf-8",
        )

    # Even if resolve_shifts_dir_fn returns an unrelated empty dir, both canonical cards are stamped!
    empty_dir = tmp_path / "empty_shifts"
    empty_dir.mkdir(parents=True, exist_ok=True)
    updated = sup_lifecycle._stamp_retired_shift_cards(
        cid,
        archived=True,
        shifts_dir=str(custom_shifts),
        repo_root=str(repo_root),
        now_utc="2026-12-26T22:00:00Z",
        resolve_shifts_dir_fn=lambda *_a, **_kw: empty_dir,
    )
    updated_resolved = {Path(p).resolve() for p in updated}
    assert card_ext.resolve() in updated_resolved
    assert card_ops.resolve() in updated_resolved
    for path in (card_ext, card_ops):
        stamped = json.loads(path.read_text(encoding="utf-8"))
        assert stamped["status"] == "retired"
        assert stamped["retired"] is True
        assert stamped["active"] is False
        assert stamped["archived"] is True


# ---------------------------------------------------------------------------
# 3. P1 #4 — RED shift-staleness watchdog graceful closeout window
# ---------------------------------------------------------------------------


def test_red_shift_staleness_allows_safe_closeout_git_and_blocks_unsafe_mutations(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_DISABLE_SHIFT_STALENESS_BLOCK", raising=False)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"shift_budgets": {"yellow_steps": 100, "red_steps": 200}}),
        encoding="utf-8",
    )
    transcript = tmp_path / "transcript.jsonl"
    transcript.write_text(
        json.dumps({"source": "MODEL", "type": "PLANNER_RESPONSE", "content": "ok"}) + "\n",
        encoding="utf-8",
    )
    red_base: dict[str, Any] = {
        "conversationId": "red-closeout-2588",
        "level": "L2",
        "initialNumSteps": 500,
        "cwd": str(tmp_path),
        "artifactDirectoryPath": str(tmp_path / "art"),
        "transcriptPath": str(transcript),
    }

    def run_cmd_decision(cmd: str) -> dict[str, Any]:
        return ssg.handle_pre_tool_use(
            {**red_base, "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}}}
        )

    # Safe atomic closeout commands MUST be allowed on RED:
    for allowed_cmd in (
        "git add -- src/a.py",
        "git add src/a.py tests/test_a.py",
        'git commit -m "done"',
        'git add -- src/a.py && git commit -m "done" && fractalpus board transition --issue 2588 --status in-review',
        'git -C C:/wt/lane add -- src/a.py && git -C C:/wt/lane commit -m "closeout"',
        'git commit -m "keep --no-verify blocked"',
    ):
        assert run_cmd_decision(allowed_cmd) == {}, f"Expected ALLOW on RED for: {allowed_cmd}"

    # Unsafe git commands, wildcards, quoted flags, normalized-dot paths, bypass flags,
    # and non-rotation launches MUST stay HARD-BLOCKED:
    for blocked_cmd in (
        "git add -A",
        "git add --all",
        'git add "--all"',
        'git add "-A"',
        "git add .",
        "git add ./",
        "git add ././",
        "git add src/..",
        "git add foo/../bar",
        "git add C:.",
        "git add C:./",
        "git add -- .",
        "git add -u",
        "git add -f .env",
        "git add *",
        "git add src/*.py",
        "git add",
        'git commit --no-verify -m "done"',
        'git commit "--no-verify" -m "done"',
        'git commit -n -m "done"',
        'git commit -nm "done"',
        'git commit --amend -m "done"',
        'git commit "--amend" -m "done"',
        'git commit -a -m "done"',
        'git commit -am "done"',
        'git commit -m "done" .',
        'git -c core.hooksPath=/dev/null commit -m "done"',
        "git push --force origin main",
        "fractalpus bus launch-sniper --role builder",
        "fractalpus bus launch --manifest plan.json",
    ):
        resp = run_cmd_decision(blocked_cmd)
        assert disp._is_deny_response(resp), f"Expected HARD BLOCK on RED for: {blocked_cmd} -> {resp}"

    # Source file edits MUST remain 100% HARD-BLOCKED on RED:
    for tool_name in ("write_file", "edit_file"):
        edit_resp = ssg.handle_pre_tool_use(
            {
                **red_base,
                "toolCall": {
                    "name": tool_name,
                    "args": {"Path": str(tmp_path / "src" / "a.py"), "Content": "x = 1\n"},
                },
            }
        )
        assert disp._is_deny_response(edit_resp), f"Expected HARD BLOCK on RED for {tool_name}: {edit_resp}"


# ---------------------------------------------------------------------------
# 4. P1 #5 (Part A) — fractalpus board create-issue alias
# ---------------------------------------------------------------------------


def test_board_create_issue_alias_parses_identically_to_create() -> None:
    parser = board_cli._build_parser("fractalpus board")
    common_flags = [
        "--repo",
        "josh-p-dev/Spitfire-Video",
        "--title",
        "Fix render pipeline",
        "--body",
        "Details",
        "--label",
        "priority:p1",
        "--epic",
        "42",
        "--dry-run",
    ]
    ns_create = parser.parse_args(["create", *common_flags])
    ns_alias = parser.parse_args(["create-issue", *common_flags])

    assert ns_alias.func is ns_create.func
    for attr in ("repo", "title", "body", "label", "epic", "dry_run"):
        assert getattr(ns_alias, attr) == getattr(ns_create, attr), attr


# ---------------------------------------------------------------------------
# 5. P2 #7 — Narrow adhoc_interceptor false positives
# ---------------------------------------------------------------------------


def test_adhoc_interceptor_allows_readonly_dir_and_grep_but_blocks_parsers_and_ast(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    clear_health_cache()
    for var in (
        "FRACTALPUS_ADHOC_INTERCEPTOR_MODE",
        "FRACTALPUS_ALLOW_ADHOC",
        "FRACTALPUS_EMERGENCY_DEBUG",
    ):
        monkeypatch.delenv(var, raising=False)

    ws = tmp_path / "repo"
    (ws / ".ops").mkdir(parents=True, exist_ok=True)

    # Plain read-only listings of .ops/shifts and read-only rglob('*.py') grep MUST be allowed:
    for benign_cmd in (
        "Get-ChildItem .ops/shifts",
        r"Get-ChildItem .ops\shifts",
        "gci .ops/shifts",
        "python -c \"import pathlib, re; [print(p) for p in pathlib.Path('.').rglob('*.py') if re.search('render', p.read_text())]\"",
        "python -c \"from pathlib import Path; [print(p) for p in Path('src').rglob('*.py') if 'TODO' in p.read_text()]\"",
    ):
        dec = evaluate_shell_command(benign_cmd, ws_root=ws)
        assert dec.action == "allow", f"Unexpected intercept on {benign_cmd!r}: {dec}"

    # Status JSON parsers (including `gc` alias), polling loops, AST monolith scans,
    # and LOC / `splitlines()` scans MUST still be blocked:
    for intercepted_cmd, expected_rule in (
        ("Get-Content .ops/shifts/x.json | ConvertFrom-Json", "fractalpus-status"),
        ("gc .ops/shifts/x.json | ConvertFrom-Json", "fractalpus-status"),
        ("Get-ChildItem .ops/shifts | Get-Content | ConvertFrom-Json", "fractalpus-status"),
        ("gci .ops/shifts | gc | ConvertFrom-Json", "fractalpus-status"),
        ("while ($true) { Get-ChildItem .ops/shifts; Start-Sleep 5 }", "fractalpus-status"),
        (
            "python -c \"import ast, pathlib; [ast.parse(p.read_text()) for p in pathlib.Path('.').rglob('*.py')]\"",
            "fractalpus-architect-scan",
        ),
        (
            "python -c \"from pathlib import Path; [print(len(p.read_text().splitlines()), p) for p in Path('.').rglob('*.py')]\"",
            "fractalpus-architect-scan",
        ),
        ("wc -l src/*.py", "fractalpus-architect-scan"),
    ):
        dec = evaluate_shell_command(intercepted_cmd, ws_root=ws)
        assert dec.action == "deny", f"Expected deny on {intercepted_cmd!r}: {dec}"
        assert dec.rule_id == expected_rule, (intercepted_cmd, dec)
    clear_health_cache()


# ---------------------------------------------------------------------------
# 6. P2 #6 — .ops/.gitignore runtime entries via init
# ---------------------------------------------------------------------------


def test_init_writes_and_idempotently_updates_ops_gitignore(tmp_path: Path) -> None:
    repo = tmp_path / "fresh_downstream"
    repo.mkdir(parents=True, exist_ok=True)

    # Pre-seed a custom user entry in .ops/.gitignore to prove non-destructive append & idempotency.
    ops_gi = repo / ".ops" / ".gitignore"
    ops_gi.parent.mkdir(parents=True, exist_ok=True)
    ops_gi.write_text("# custom user rule\nmy_custom_scratch/\n", encoding="utf-8")

    args = argparse.Namespace(
        repo_dir=str(repo),
        project="Spitfire-Video",
        mission="Ship video engine",
        github_repo="",
        worktree_root="",
        ops_runtime_dir="",
        interactive=False,
        auto=False,
        no_profile=True,
        preset="",
        airgap=False,
        codex_hooks=False,
        bootstrap_main=False,
        force=False,
    )
    rc1 = init_cell.cmd_init(args)
    assert rc1 == 0
    assert ops_gi.is_file()

    lines_first = [ln.strip() for ln in ops_gi.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert "my_custom_scratch/" in lines_first
    for expected in (
        "shifts/",
        "worktrees/",
        "captures/",
        "bus_inbox/",
        "tool_spools/",
        "leases/",
        "pre_pr_receipts/",
        "comms_push_receipts/",
        "routing/",
        "runtime/",
        "specialization/",
        "cache/",
        "capsules/",
        "memory_rollups/",
        "pheromones/",
        "worktree_pool_registry.json",
        "budget_ledger.db",
        "memory_rollup.json",
        "ghost_hands_probe.json",
        "federation_onboarding_state.json",
        "board_audit_cache.json",
        "day0_awakening.json",
        "fleet_registry.json",
        "*.local.json",
        "*.jsonl",
        "*.lock",
        "*.db",
        "*.db-shm",
        "*.db-wal",
    ):
        assert expected in lines_first, f"Missing {expected!r} in .ops/.gitignore"

    # Re-running init MUST be idempotent (zero duplicate entries).
    first_content = ops_gi.read_text(encoding="utf-8")
    rc2 = init_cell.cmd_init(args)
    assert rc2 == 0
    assert ops_gi.read_text(encoding="utf-8") == first_content


# ---------------------------------------------------------------------------
# 7. Shift-2 Astra Regression Suite (P1 #1-#4 & P2 #6)
# ---------------------------------------------------------------------------


def test_rebind_never_steals_already_adopted_successor_and_deduplicates_notifications(
    tmp_path: Path,
) -> None:
    # 7a. Already-adopted successor B under `other` must NOT be stolen by rebinding `old` -> `new`.
    shifts_a = tmp_path / "shifts_adopted"
    shifts_a.mkdir(parents=True, exist_ok=True)
    (shifts_a / "child-a.json").write_text(
        json.dumps(
            {
                "conversation_id": "child-a",
                "parent_conversation_id": "parent-old",
                "slot": "l1-video",
                "status": "retired",
                "retired": True,
                "active": False,
                "successor_cid": "child-b",
            }
        ),
        encoding="utf-8",
    )
    b_card = shifts_a / "child-b.json"
    b_card.write_text(
        json.dumps(
            {
                "conversation_id": "child-b",
                "predecessor_cid": "child-a",
                "parent_conversation_id": "parent-other",
                "slot": "l1-video",
                "status": "active",
                "active": True,
                "retired": False,
            }
        ),
        encoding="utf-8",
    )
    notified_a: list[str] = []
    res_a, rc_a = sup_cards.rebind_children(
        from_parent_cid="parent-old",
        new_parent_cid="parent-new",
        shifts_dir=str(shifts_a),
        send_msg_fn=lambda cid, _msg: (notified_a.append(cid) or {"ok": True}),
    )
    assert rc_a == 0, res_a
    assert res_a["rebound"] == []
    assert notified_a == []
    assert any(
        s["conversation_id"] == "child-b" and s["reason"] == "already_adopted"
        for s in res_a["skipped"]
    ), res_a["skipped"]
    assert json.loads(b_card.read_text(encoding="utf-8"))["parent_conversation_id"] == "parent-other"

    # 7b. Both retired A->B and live B under `parent-old` -> deduplicated to 1 notification.
    shifts_dup = tmp_path / "shifts_dup"
    shifts_dup.mkdir(parents=True, exist_ok=True)
    (shifts_dup / "child-a.json").write_text(
        json.dumps(
            {
                "conversation_id": "child-a",
                "parent_conversation_id": "parent-old",
                "slot": "l1-video",
                "status": "retired",
                "retired": True,
                "active": False,
                "successor_cid": "child-b",
            }
        ),
        encoding="utf-8",
    )
    dup_b_card = shifts_dup / "child-b.json"
    dup_b_card.write_text(
        json.dumps(
            {
                "conversation_id": "child-b",
                "predecessor_cid": "child-a",
                "parent_conversation_id": "parent-old",
                "slot": "l1-video",
                "status": "active",
                "active": True,
                "retired": False,
            }
        ),
        encoding="utf-8",
    )
    dry_res, dry_rc = sup_cards.rebind_children(
        from_parent_cid="parent-old",
        new_parent_cid="parent-new",
        shifts_dir=str(shifts_dup),
        dry_run=True,
    )
    assert dry_rc == 0, dry_res
    assert dry_res["would_notify"] == ["child-b"]
    assert len(dry_res["rebound"]) == 1

    notified_dup: list[str] = []
    live_res, live_rc = sup_cards.rebind_children(
        from_parent_cid="parent-old",
        new_parent_cid="parent-new",
        shifts_dir=str(shifts_dup),
        send_msg_fn=lambda cid, _msg: (notified_dup.append(cid) or {"ok": True}),
    )
    assert live_rc == 0, live_res
    assert notified_dup == ["child-b"]
    assert json.loads(dup_b_card.read_text(encoding="utf-8"))["parent_conversation_id"] == "parent-new"


def test_rebind_rebuilds_live_state_from_retired_predecessor_for_repeated_rebinds_and_predecessor_cid(
    tmp_path: Path,
) -> None:
    shifts_dir = tmp_path / "shifts"
    shifts_dir.mkdir(parents=True, exist_ok=True)
    lane_dir = tmp_path / "lane_video"
    lane_dir.mkdir(parents=True, exist_ok=True)

    cid_s1 = "l1-vid-s1"
    cid_s2 = "l1-vid-s2"
    # Predecessor index `<shifts_dir>/<cid_s1>.json` is intentionally ABSENT (Astra P1 #3):
    # live Shift 2 declares canonical `predecessor_cid` matching `scripts/pcp_engine.py`.
    s2_payload = {
        "conversation_id": cid_s2,
        "predecessor_cid": cid_s1,
        "parent_conversation_id": "l0-s1",
        "slot": "l1-video",
        "title": "[L1] Video Engine Shift 2",
        "status": "active",
        "active": True,
        "retired": False,
        "output_dir": str(lane_dir),
    }
    shared_card = lane_dir / "pcp_card.json"
    shared_card.write_text(json.dumps(s2_payload), encoding="utf-8")
    s2_index = shifts_dir / f"{cid_s2}.json"
    s2_index.write_text(json.dumps(s2_payload), encoding="utf-8")

    # Manifest entry carries retired predecessor metadata (Astra P1 #2).
    manifest_path = tmp_path / "manifest.json"
    out_manifest_path = tmp_path / "out_manifest.json"
    manifest_path.write_text(
        json.dumps(
            {
                "parent_conversation_id": "l0-s1",
                "conversations": [
                    {
                        "slot": "l1-video",
                        "conversation_id": cid_s1,
                        "parent_conversation_id": "l0-s1",
                        "title": "[SHIFT-ENDED] [L1] Video Engine Shift 1",
                        "status": "retired",
                        "retired": True,
                        "retired_utc": "2026-12-26T20:00:00Z",
                        "archived": True,
                        "active": False,
                        "retired_by": "l0-s1",
                        "retire_reason": "shift_rotation",
                        "output_dir": str(lane_dir),
                        "pcp_card_path": str(shared_card),
                        "pcp_card_indices": [str(shifts_dir / f"{cid_s1}.json")],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    notified_1: list[str] = []
    res1, rc1 = sup_cards.rebind_children(
        manifest_path=manifest_path,
        out_manifest_path=out_manifest_path,
        new_parent_cid="l0-s2",
        shifts_dir=str(shifts_dir),
        send_msg_fn=lambda cid, _msg: (notified_1.append(cid) or {"ok": True}),
    )
    assert rc1 == 0, res1
    assert notified_1 == [cid_s2]
    assert res1["warnings"] == [], res1["warnings"]

    for mpath in (manifest_path, out_manifest_path):
        mdata = json.loads(mpath.read_text(encoding="utf-8"))
        entry = mdata["conversations"][0]
        assert entry["conversation_id"] == cid_s2
        assert entry["parent_conversation_id"] == "l0-s2"
        assert entry["status"] == "active"
        assert entry["active"] is True
        for stale_key in ("retired", "retired_utc", "archived", "successor_cid", "retired_by", "retire_reason"):
            assert stale_key not in entry, (mpath.name, stale_key, entry)
        assert all(cid_s1 not in p for p in entry.get("pcp_card_indices", [])), entry

    # Second rebind (`l0-s2` -> `l0-s3`) MUST succeed on the updated manifest (never `inactive_status`).
    notified_2: list[str] = []
    res2, rc2 = sup_cards.rebind_children(
        manifest_path=manifest_path,
        new_parent_cid="l0-s3",
        shifts_dir=str(shifts_dir),
        send_msg_fn=lambda cid, _msg: (notified_2.append(cid) or {"ok": True}),
    )
    assert rc2 == 0, res2
    assert notified_2 == [cid_s2]
    assert res2["skipped"] == [], res2["skipped"]
    assert json.loads(s2_index.read_text(encoding="utf-8"))["parent_conversation_id"] == "l0-s3"


def test_relative_shifts_dir_retire_isolated_to_repo_root_not_cwd(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    wt_cwd = tmp_path / "wt_cwd"
    wt_target = tmp_path / "wt_target"
    cid = "cid-two-worktrees-2588"
    for wt in (wt_cwd, wt_target):
        sdir = wt / ".ops" / "shifts"
        sdir.mkdir(parents=True, exist_ok=True)
        (sdir / f"{cid}.json").write_text(
            json.dumps(
                {
                    "conversation_id": cid,
                    "status": "active",
                    "active": True,
                    "retired": False,
                }
            ),
            encoding="utf-8",
        )

    monkeypatch.chdir(wt_cwd)
    seen_liveness_dirs: list[Path | None] = []

    def fake_liveness(_cid: str, sdir: Path | None) -> dict[str, Any]:
        seen_liveness_dirs.append(sdir)
        return {"busy": False}

    def fake_cs(method: str, _payload: dict[str, Any]) -> dict[str, Any]:
        if method == "GetConversation":
            return {"conversation": {"annotations": {"title": "Target Shift"}}}
        return {"ok": True}

    res = sup_lifecycle.retire_conversation_tree(
        cid,
        archive=True,
        recursive=True,
        shifts_dir=".ops/shifts",
        repo_root=str(wt_target),
        drain_if_busy=True,
        check_child_liveness_fn=fake_liveness,
        call_cs_fn=fake_cs,
    )
    target_card = (wt_target / ".ops" / "shifts" / f"{cid}.json").resolve()
    cwd_card = (wt_cwd / ".ops" / "shifts" / f"{cid}.json").resolve()

    assert seen_liveness_dirs == [(wt_target / ".ops" / "shifts").resolve()]
    updated_resolved = {Path(p).resolve() for p in res["cards_updated"]}
    assert updated_resolved == {target_card}
    assert json.loads(target_card.read_text(encoding="utf-8"))["retired"] is True
    assert json.loads(cwd_card.read_text(encoding="utf-8"))["retired"] is False
    assert json.loads(cwd_card.read_text(encoding="utf-8"))["active"] is True


def test_public_hygiene_non_git_fallback_discovers_all_hard_privacy_rail_artifacts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    repo = _init_downstream_git_repo(tmp_path / "spitfire_git_fail", is_self_flag=False)
    protected_paths = (
        ".ops/captures/root_leak.png",
        "nested/.ops/captures/sub_leak.png",
        ".ops/tmp/frame.cul-capture.png",
        ".ops/DevToolsActivePort",
        ".ops/browser-profile/Cookies",
    )
    for rel in protected_paths:
        p = repo / rel
        p.parent.mkdir(parents=True, exist_ok=True)
        p.write_bytes(b"private-artifact")
    # Normal `.ops` runtime file must remain excluded from scanning.
    synthetic_local_path = "C:" + "\\Users\\" + "alice_local\\should_be_ignored\n"
    (repo / ".ops" / "CURRENT.md").write_text(synthetic_local_path, encoding="utf-8")

    # Simulate git ls-files failure to force the filesystem-walk fallback.
    def fail_check_output(*_args: Any, **_kwargs: Any) -> bytes:
        raise OSError("simulated git failure")

    monkeypatch.setattr(check_public_hygiene.subprocess, "check_output", fail_check_output)

    discovered = set(check_public_hygiene._discover_repo_files(repo))
    assert set(protected_paths).issubset(discovered), discovered
    assert ".ops/CURRENT.md" not in discovered

    report = check_public_hygiene.scan_repo(repo)
    assert report["ok"] is False
    flagged = {f["path"] for f in report["findings"]}
    assert set(protected_paths).issubset(flagged), report["findings"]
    assert ".ops/CURRENT.md" not in flagged
