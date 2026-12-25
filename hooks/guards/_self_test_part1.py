"""Self-test checks 1-13 for `hooks/fractal_topology_guard.py`."""

from __future__ import annotations

import json
from pathlib import Path
from typing import Any


def run_part1(ftg: Any, *, td: str, repo: Path, cwd: str) -> None:


# 1. L0 direct edit src/app.py -> deny + [FRACTAL-TOPOLOGY GUARD] + launch-one --level L1
    r1 = ftg.handle_payload({
        "cwd": cwd,
        "level": "L0",
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
    })
    assert r1.get("decision") == "deny", r1
    assert "[FRACTAL-TOPOLOGY GUARD]" in r1["reason"], r1
    assert "fractalpus bus launch-one --level L1" in r1["reason"], r1
    assert "python -B scripts/org_bus.py" not in r1["reason"], r1

    # 2. L1 direct edit crates/core/lib.rs -> deny + launch-one --level L2
    r2 = ftg.handle_payload({
        "cwd": cwd,
        "level": "L1",
        "toolCall": {"name": "write_file", "args": {"Path": str(repo / "crates" / "core" / "lib.rs")}},
    })
    assert r2.get("decision") == "deny", r2
    assert "fractalpus bus launch-one --level L2" in r2["reason"], r2
    assert "python -B scripts/org_bus.py" not in r2["reason"], r2

    # 3. L0 flat swarm add -> deny + launch-one --level L1
    r3 = ftg.handle_payload({
        "cwd": cwd,
        "level": "L0",
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": "helper"}},
    })
    assert r3.get("decision") == "deny", r3
    assert "fractalpus bus launch-one --level L1" in r3["reason"], r3
    assert "python -B scripts/org_bus.py" not in r3["reason"], r3

    # 4. L1 flat swarm add -> deny + launch-one --level L2
    r4 = ftg.handle_payload({
        "cwd": cwd,
        "level": "L1",
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": "helper"}},
    })
    assert r4.get("decision") == "deny", r4
    assert "fractalpus bus launch-one --level L2" in r4["reason"], r4
    assert "python -B scripts/org_bus.py" not in r4["reason"], r4

    # 5. L0/L1 allowed metadata paths -> allow
    for rel in (
        ".ops/CURRENT.md",
        "dir/SHIFT_HANDOFF.md",
        "dir/deliverable.md",
        "dir/DONE.json",
        "dir/task_brief.md",
    ):
        for lvl in ("L0", "L1"):
            ra = ftg.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "edit_file", "args": {"Path": str(repo / rel)}},
            })
            assert ra.get("decision") == "allow", f"{lvl} {rel}: {ra}"

    # 6. L1 swarm status -> allow
    r6 = ftg.handle_payload({
        "cwd": cwd,
        "level": "L1",
        "toolCall": {"name": "swarm", "args": {"action": "status"}},
    })
    assert r6.get("decision") == "allow", r6

    # 7. Strict 4-tier default denies L2 direct edit and native swarm add; worker -> allow
    r7_l2_edit = ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
    })
    r7_l2_swarm = ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
    })
    assert r7_l2_edit.get("decision") == "deny", f"L2 edit: {r7_l2_edit}"
    assert r7_l2_swarm.get("decision") == "deny", f"L2 swarm: {r7_l2_swarm}"
    re_ok = ftg.handle_payload({
        "cwd": cwd,
        "level": "worker",
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
    })
    rs_ok = ftg.handle_payload({
        "cwd": cwd,
        "level": "worker",
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": "w1"}},
    })
    assert re_ok.get("decision") == "allow", f"worker edit: {re_ok}"
    assert rs_ok.get("decision") == "allow", f"worker swarm: {rs_ok}"

    # 8. enforce_topology_hook: false via temp repo .ops/fractalpus.json -> allow
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"topology": {"enforce_topology_hook": False}}),
        encoding="utf-8",
    )
    r8 = ftg.handle_payload({
        "cwd": cwd,
        "level": "L0",
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "app.py")}},
    })
    assert r8.get("decision") == "allow", r8
    (ops_dir / "fractalpus.json").unlink()

    # 9. PreInvocation 1-line pulse (invocationNum=0) & full reminder on postCompaction; invocationNum=1 or L3/worker -> {}
    sniper_max = int(ftg._load_topology(repo).get("sniper_max_files", ftg._DEFAULT_TOPOLOGY.get("sniper_max_files", 20)))
    for lvl, expected_pulse in (
        ("L0", "[FRACTAL-TOPOLOGY GUARD] L0 | GREEN | delegate via fractalpus bus launch-one --level L1"),
        (
            "L1",
            f"[FRACTAL-TOPOLOGY GUARD] L1 | GREEN | >={sniper_max + 1} files: launch-one --level L2 | 1-{sniper_max} files: launch-sniper --sniper-file <f>",
        ),
    ):
        r9 = ftg.handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 0})
        msg9 = r9["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert msg9 == expected_pulse, msg9
        assert "\n" not in msg9, msg9
        assert ftg.handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 1}) == {}
        r9_pc = ftg.handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 1, "postCompaction": True})
        msg9_pc = r9_pc["injectSteps"][0]["systemMessage"]["systemMessage"]
        assert "fractalpus board" in msg9_pc and "Epics & Sub-Issues" in msg9_pc and "\n" in msg9_pc, msg9_pc
    l2_rem_art = Path(td) / "art_l2_rem"
    r9_l2 = ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(l2_rem_art),
        "invocationNum": 0,
    })
    msg9_l2 = r9_l2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert msg9_l2 == f"[FRACTAL-TOPOLOGY GUARD] L2 | GREEN | >={sniper_max + 1} files: launch-one --level L3 | 1-{sniper_max} files: launch-sniper --sniper-file <f>", msg9_l2
    assert "\n" not in msg9_l2, msg9_l2
    r9_l2_pc = ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(l2_rem_art),
        "invocationNum": 1,
        "checkpointNum": 2,
    })
    msg9_l2_pc = r9_l2_pc["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Active caller level is L2 (`org_bus:L3`)" in msg9_l2_pc and "fractalpus bus launch-one --level L3" in msg9_l2_pc and "verifier" in msg9_l2_pc.lower(), msg9_l2_pc
    assert "fractalpus bus launch-one --level L3" in msg9_l2_pc, msg9_l2_pc
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(l2_rem_art),
        "invocationNum": 1,
    }) == {}
    for lvl in ("L3", "worker"):
        assert ftg.handle_payload({"cwd": cwd, "level": lvl, "invocationNum": 0}) == {}

    # 10. Codex tool_name / tool_input payload format -> hookSpecificOutput.permissionDecision == "deny"
    r10 = ftg.handle_payload({
        "cwd": cwd,
        "level": "L0",
        "tool_name": "Edit",
        "tool_input": {"file_path": str(repo / "src" / "app.py")},
    })
    assert r10.get("hookSpecificOutput", {}).get("permissionDecision") == "deny", r10

    # 11. Hard-block L0/L1 swarm add even when fanout_law is overridden to swarm:worker
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"topology": {"fanout_law": {"L0": "swarm:worker", "L1": "swarm:worker"}}}),
        encoding="utf-8",
    )
    for lvl, expected in (("L0", "L1"), ("L1", "L2")):
        r11 = ftg.handle_payload({
            "cwd": cwd,
            "level": lvl,
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "bypass-attempt"}},
        })
        assert r11.get("decision") == "deny", f"{lvl} override bypass: {r11}"
        assert f"fractalpus bus launch-one --level {expected} --role <" in r11["reason"], r11
        assert "--auto-role-layer" in r11["reason"], r11
        assert "python -B scripts/org_bus.py" not in r11["reason"], r11
    (ops_dir / "fractalpus.json").unlink()

    # 12. Portfolio pulse (offline merge-train awareness & anti-neutering)
    shifts_dir = Path(td) / "shifts"
    shifts_dir.mkdir()
    done_file = Path(td) / "sentinel.done"
    done_file.write_text("{}", encoding="utf-8")
    (shifts_dir / "a.json").write_text(json.dumps({"conversation_id": "cid-a", "status": "active"}), encoding="utf-8")
    (shifts_dir / "b.json").write_text(json.dumps({"conversation_id": "cid-b", "status": "active"}), encoding="utf-8")
    (shifts_dir / "retired.json").write_text(json.dumps({"conversation_id": "cid-r", "status": "retired"}), encoding="utf-8")
    (shifts_dir / "retired_utc.json").write_text(json.dumps({"conversation_id": "cid-ru", "status": "active", "retired_utc": "2026-12-18T00:00:00Z"}), encoding="utf-8")
    (shifts_dir / "archived.json").write_text(json.dumps({"conversation_id": "cid-arch", "status": "active", "archived": True}), encoding="utf-8")
    (shifts_dir / "archive").mkdir()
    (shifts_dir / "archive" / "nested.json").write_text(json.dumps({"conversation_id": "cid-nested", "status": "active"}), encoding="utf-8")
    (shifts_dir / "done.json").write_text(json.dumps({"conversation_id": "cid-d", "status": "active", "done_sentinel": str(done_file)}), encoding="utf-8")
    (shifts_dir / "bad.json").write_text("{corrupt", encoding="utf-8")

    p_quiet = ftg.evaluate_portfolio_pulse(
        repo,
        shifts_dir=shifts_dir,
        commits=["fix(a): one (#1)", "fix(b): two (#2)", "feat(c): break streak (#3)"],
    )
    assert p_quiet["state"] == "quiet" and p_quiet["message"] == "", p_quiet

    p_train_pr = ftg.evaluate_portfolio_pulse(
        repo,
        shifts_dir=shifts_dir,
        commits=["fix(a): one (#1)", "fix(b): two (#2)", "fix(c): three (#3)"],
    )
    assert p_train_pr["state"] == "merge_train_suppressed", p_train_pr
    assert "merge-train active (active_shifts=2, streak=3 distinct fixes)" in p_train_pr["message"], p_train_pr

    p_train_scope = ftg.evaluate_portfolio_pulse(
        repo,
        shifts_dir=shifts_dir,
        commits=["fix(hooks): one", "fix(bus): two", "fix(cli): three"],
    )
    assert p_train_scope["state"] == "merge_train_suppressed", p_train_scope

    p_rep_scope = ftg.evaluate_portfolio_pulse(
        repo,
        shifts_dir=shifts_dir,
        commits=["fix(hooks): one (#1)", "fix(hooks): two (#2)", "fix(bus): three (#3)"],
    )
    assert p_rep_scope["state"] == "thrashing_warning" and "[PORTFOLIO PULSE WARNING]" in p_rep_scope["message"], p_rep_scope

    p_rep_pr = ftg.evaluate_portfolio_pulse(
        repo,
        shifts_dir=shifts_dir,
        commits=["fix(a): one (#7)", "fix(b): two (#7)", "fix(c): three (#9)"],
    )
    assert p_rep_pr["state"] == "thrashing_warning" and "repeated_pr=#7" in p_rep_pr["reason"], p_rep_pr

    p_unscoped = ftg.evaluate_portfolio_pulse(
        repo,
        shifts_dir=shifts_dir,
        commits=["fix: one", "fix: two", "fix: three"],
    )
    assert p_unscoped["state"] == "thrashing_warning", p_unscoped

    solo_shifts = Path(td) / "solo_shifts"
    solo_shifts.mkdir()
    (solo_shifts / "only.json").write_text(json.dumps({"conversation_id": "cid-only", "status": "active"}), encoding="utf-8")
    p_solo = ftg.evaluate_portfolio_pulse(
        repo,
        shifts_dir=solo_shifts,
        commits=["fix(a): one (#1)", "fix(b): two (#2)", "fix(c): three (#3)"],
    )
    assert p_solo["state"] == "thrashing_warning" and "active_shifts=1<2" in p_solo["reason"], p_solo

    # Bounded manifest scan (depth <= 2) with deduplication & archive exclusion
    ops_rt = Path(td) / "ops_rt"
    (ops_rt / "wave1").mkdir(parents=True)
    (ops_rt / "wave1" / "manifest_l1.json").write_text(
        json.dumps({"status": "active", "conversations": [{"conversation_id": "cid-a", "slot": "a"}, {"conversation_id": "cid-m", "slot": "m"}]}),
        encoding="utf-8",
    )
    (ops_rt / "wave1" / "manifest_archived.json").write_text(
        json.dumps({"status": "active", "archived": True, "conversations": [{"conversation_id": "cid-m-arch", "slot": "ma"}]}),
        encoding="utf-8",
    )
    (ops_rt / "archive").mkdir()
    (ops_rt / "archive" / "manifest_old.json").write_text(
        json.dumps({"status": "active", "conversations": [{"conversation_id": "cid-m-old", "slot": "mo"}]}),
        encoding="utf-8",
    )
    assert ftg._count_active_shifts(
        repo,
        cfg={"paths": {"shifts_dir": str(solo_shifts), "ops_runtime_dir": str(ops_rt)}},
    ) == 3

    # Fail-open on non-git repo
    assert ftg.evaluate_portfolio_pulse(repo, shifts_dir=shifts_dir)["state"] == "quiet"

    # 13. Impulse-Gate (advisory, non-deadlocking, hard-blocks take precedence)
    for tname, targs in (
        ("edit_file", {"Path": str(repo / "src" / "a.py"), "Target": "x = 1", "Replacement": "time.sleep(0.5)"}),
        ("edit_file", {"Path": str(repo / "src" / "a.py"), "Edits": [{"Target": "a", "Replacement": "await asyncio.sleep(1)"}]}),
        ("write_file", {"Path": str(repo / "src" / "a.py"), "Content": "max_retries = 3"}),
        ("write_to_file", {"TargetFile": str(repo / "src" / "a.py"), "CodeContent": "# workaround"}),
        ("replace_file_content", {"TargetFile": str(repo / "src" / "a.py"), "ReplacementContent": "use_fallback = True"}),
        ("multi_replace_file_content", {"TargetFile": str(repo / "src" / "a.py"), "ReplacementChunks": [{"ReplacementContent": "except Exception:\n    pass"}]}),
        ("write_file", {"Path": str(repo / "src" / "a.py"), "Content": "FEATURE_FLAG_V2 = False"}),
        ("write_file", {"Path": str(repo / "src" / "a.py"), "Content": "enabled = False"}),
        ("write_file", {"Path": str(repo / "src" / "a.py"), "Content": "# quick band-aid"}),
        ("run_command", {"CommandLine": "gh pr create --title test"}),
    ):
        ig = ftg.evaluate_impulse_gate(tname, targs)
        assert "[IMPULSE-GATE — CURE THE SOURCE]" in ig, (tname, targs, ig)
        assert "1) Original end-user outcome?" in ig and "3) Does this diff cure the source" in ig, ig

    # Removing a workaround in Target does NOT trigger
    assert ftg.evaluate_impulse_gate(
        "edit_file",
        {"Path": str(repo / "src" / "a.py"), "Target": "time.sleep(5)  # workaround", "Replacement": "return real_result()"},
    ) == ""

    # L0 hard-block takes precedence over Impulse-Gate
    r13_block = ftg.handle_payload({
        "cwd": cwd,
        "level": "L0",
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py"), "Replacement": "time.sleep(1)"}},
    })
    assert r13_block.get("decision") == "deny", r13_block

    # L3 impulse edit -> advisory injectSteps with terminationBehavior == ""
    imp_art = Path(td) / "art_l3_imp"
    r13_adv = ftg.handle_payload({
        "cwd": cwd,
        "level": "L3",
        "artifactDirectoryPath": str(imp_art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py"), "Replacement": "time.sleep(1)"}},
    })
    assert r13_adv.get("terminationBehavior") == "" and "injectSteps" in r13_adv, r13_adv
    assert "[IMPULSE-GATE — CURE THE SOURCE]" in r13_adv["injectSteps"][0]["systemMessage"]["systemMessage"], r13_adv

    # L3 healthy edit stays allow (Codex stays {})
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L3",
        "artifactDirectoryPath": str(imp_art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "a.py"), "Replacement": "return 42"}},
    }) == {"decision": "allow"}
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L3",
        "artifactDirectoryPath": str(imp_art),
        "tool_name": "edit_file",
        "tool_input": {"Path": str(repo / "src" / "a.py"), "Replacement": "return 42"},
    }) == {}
