"""Self-test checks 14-18 for `hooks/fractal_topology_guard.py`."""

from __future__ import annotations

import hashlib
import json
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any


def run_part2(ftg: Any, *, td: str, repo: Path, cwd: str) -> None:
    ops_dir = repo / ".ops"
    # 14. L3 normalization & permissions
    l3_norm_art = Path(td) / "art_l3_norm"
    for raw_l3 in ("L3", "l3", "level-3", "level_3", "level3", "level 3", "3"):
        assert ftg._normalize_level(raw_l3) == "L3", raw_l3
        assert ftg.handle_payload({
            "cwd": cwd,
            "level": raw_l3,
            "artifactDirectoryPath": str(l3_norm_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "x.py")}},
        }) == {"decision": "allow"}
        assert ftg.handle_payload({
            "cwd": cwd,
            "level": raw_l3,
            "artifactDirectoryPath": str(l3_norm_art),
            "toolCall": {"name": "swarm", "args": {"action": "add", "name": "sub-1"}},
        }) == {"decision": "allow"}
        assert ftg.handle_payload({
            "cwd": cwd,
            "level": raw_l3,
            "artifactDirectoryPath": str(l3_norm_art),
            "toolCall": {"name": "invoke_subagent", "args": {"Role": "Verifier"}},
        }) == {"decision": "allow"}

    # 15. L2->L3 sidecar tracker (nudge, delegation unlock, sniper hatch, strict mode)
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"topology": {"l2_enforce_mode": "nudge", "l2_direct_edit_soft_limit": 2}}),
        encoding="utf-8",
    )
    nudge_art = Path(td) / "art_l2_nudge"
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(nudge_art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "a.py")}},
    }) == {"decision": "allow"}
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(nudge_art),
        "invocationNum": 1,
    }) == {}
    # Second file crosses soft_limit=2 -> allowed in nudge mode, sets pending_nudge
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(nudge_art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "tests" / "test_a.py")}},
    }) == {"decision": "allow"}
    nudge_state = ftg._load_l2_state({"artifactDirectoryPath": str(nudge_art)})
    assert nudge_state["pending_nudge"] is True
    assert sorted(nudge_state["concern_buckets"]) == ["code", "tests"], nudge_state
    nudge_out = ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(nudge_art),
        "invocationNum": 2,
    })
    nudge_msg = nudge_out["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[FRACTAL-TOPOLOGY L2->L3 NUDGE]" in nudge_msg, nudge_msg
    assert "fractalpus bus launch-one --level L3" in nudge_msg and "invoke_subagent" in nudge_msg, nudge_msg
    assert "python -B scripts/org_bus.py" not in nudge_msg, nudge_msg
    assert ftg._load_l2_state({"artifactDirectoryPath": str(nudge_art)})["pending_nudge"] is False
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(nudge_art),
        "invocationNum": 3,
    }) == {}

    # Delegation via org_bus launch-one --level L3 unlocks & verifier flag recorded
    ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(nudge_art),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "python -B scripts/org_bus.py launch-one --level L3 --role verifier"}},
    })
    post_del = ftg._load_l2_state({"artifactDirectoryPath": str(nudge_art)})
    assert post_del["l3_delegations"] == 1 and post_del["verifier_spawned"] is True, post_del

    # Sniper escape hatch allows 2 files without nudge
    sniper_art = Path(td) / "art_l2_sniper"
    for fname in ("scripts/s1.py", "scripts/s2.py"):
        assert ftg.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "sniper": True,
            "artifactDirectoryPath": str(sniper_art),
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / fname)}},
        }) == {"decision": "allow"}
    assert ftg._load_l2_state({"artifactDirectoryPath": str(sniper_art)})["pending_nudge"] is False

    # Strict mode blocks L2 swarm add, blocks crossing edit until delegation, and allows invoke_subagent
    strict_art = Path(td) / "art_l2_strict"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"topology": {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 2}}),
        encoding="utf-8",
    )
    strict_swarm = ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(strict_art),
        "toolCall": {"name": "swarm", "args": {"action": "add", "name": "native-w"}},
    })
    assert strict_swarm.get("decision") == "deny", strict_swarm
    assert "fractalpus bus launch-one --level L3" in strict_swarm["reason"], strict_swarm
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(strict_art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "x.py")}},
    }) == {"decision": "allow"}
    strict_deny = ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(strict_art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "y.py")}},
    })
    assert strict_deny.get("decision") == "deny", strict_deny
    assert "[FRACTAL-TOPOLOGY GUARD] STRICT L2->L3 BLOCK" in strict_deny["reason"], strict_deny
    assert "fractalpus bus launch-one --level L3" in strict_deny["reason"], strict_deny
    assert "python -B scripts/org_bus.py" not in strict_deny["reason"], strict_deny
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(strict_art),
        "toolCall": {"name": "invoke_subagent", "args": {"Role": "l3-impl"}},
    }) == {"decision": "allow"}
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(strict_art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "y.py")}},
    }).get("decision") == "deny"
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(strict_art),
        "toolCall": {"name": "run_command", "args": {"CommandLine": "fractalpus bus launch-one --level L3 --role builder"}},
    }).get("decision") == "allow"
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(strict_art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "y.py")}},
    }) == {"decision": "allow"}

    # Strict mode with l2_direct_edit_soft_limit=0:
    # (a) valid sniper L2 is ALLOWED
    # (b) non-sniper L2 is DENIED with l2_direct_edit_soft_limit=0 and launch-one --level L3
    soft0_art = Path(td) / "art_l2_soft0"
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"topology": {"l2_enforce_mode": "strict", "l2_direct_edit_soft_limit": 0}}),
        encoding="utf-8",
    )
    assert ftg._load_topology(repo)["l2_direct_edit_soft_limit"] == 0
    ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(soft0_art),
        "toolCall": {"name": "invoke_subagent", "args": {"Role": "l3-impl"}},
    })
    soft0_sniper_ok = ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "sniper": True,
        "artifactDirectoryPath": str(soft0_art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "first.py")}},
    })
    assert soft0_sniper_ok.get("decision") == "allow", soft0_sniper_ok
    soft0_deny = ftg.handle_payload({
        "cwd": cwd,
        "level": "L2",
        "artifactDirectoryPath": str(soft0_art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "scripts" / "second.py")}},
    })
    assert soft0_deny.get("decision") == "deny", soft0_deny
    assert "l2_direct_edit_soft_limit=0" in soft0_deny["reason"], soft0_deny
    assert "fractalpus bus launch-one --level L3" in soft0_deny["reason"], soft0_deny
    (ops_dir / "fractalpus.json").unlink()

    # 16. Hard-block L4+ launches at ANY level + P2 regex/bypass/false-positive checks
    for lvl in ("L0", "L1", "L2", "L3", "worker"):
        for bad_cmd in (
            "python -B scripts/org_bus.py launch-one --level L4 --role builder",
            "fractalpus bus launch --level level-5",
            "python -m scripts.org_bus launch-one --lev=L4",
            "python -m fractalpus.cli bus launch-one --level L4",
            '$lvl = "L4"; fractalpus bus launch-one --level $lvl',
            '$a = @("--level", "L4"); fractalpus bus launch-one @a',
        ):
            blk = ftg.handle_payload({
                "cwd": cwd,
                "level": lvl,
                "toolCall": {"name": "run_command", "args": {"CommandLine": bad_cmd}},
            })
            assert blk.get("decision") == "deny", (lvl, bad_cmd, blk)
            assert "HARD BLOCK: Depth > L3 (L4+) is forbidden" in blk["reason"], blk

    benign_art = Path(td) / "art_l2_benign"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"topology": {"l2_enforce_mode": "nudge", "l2_direct_edit_soft_limit": 2}}),
        encoding="utf-8",
    )
    for benign_cmd in (
        "# fractalpus bus launch-one --level L4",
        "pytest -k l4_block # fractalpus bus launch-one --level L4",
        "python -m pytest tests/test_guard.py -k 'fractalpus bus launch-one --level L4'",
        "rg 'fractalpus bus launch-one --level L4' hooks/",
        "Select-String 'fractalpus bus launch-one --level L4' hooks/fractal_topology_guard.py",
        "Write-Host 'fractalpus bus launch-one --level L4'",
        "Set-Content note.txt 'fractalpus bus launch-one --level L4'",
    ):
        ok_cmd = ftg.handle_payload({
            "cwd": cwd,
            "level": "L2",
            "artifactDirectoryPath": str(benign_art),
            "toolCall": {"name": "run_command", "args": {"CommandLine": benign_cmd}},
        })
        assert ok_cmd.get("decision") == "allow", (benign_cmd, ok_cmd)
    (ops_dir / "fractalpus.json").unlink()

    assert ftg._strip_extended_length_prefix(r"\\?\C:\repo\src\a.py") == "C:/repo/src/a.py"
    assert ftg._strip_extended_length_prefix(r"\\?\UNC\server\share\a.py") == "//server/share/a.py"

    # 17. Immutable contract lock (contract.sha256)
    fake_hash = "a" * 64
    (repo / ftg._CONTRACT_FILENAME).write_text(f"# pinned\n{fake_hash}  src/locked.py\n", encoding="utf-8")
    (ops_dir / ftg._CONTRACT_FILENAME).write_text(f"{fake_hash} *.ops/CURRENT.md\n", encoding="utf-8")
    for lvl in ("L0", "L1", "L2", "L3", "worker"):
        cd_deny = ftg.handle_payload({
            "cwd": cwd,
            "level": lvl,
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "locked.py")}},
        })
        assert cd_deny.get("decision") == "deny" and "contract.sha256" in cd_deny["reason"], (lvl, cd_deny)
    # apply_patch pinned target denied
    ap_deny = ftg.handle_payload({
        "cwd": cwd,
        "level": "L3",
        "toolCall": {"name": "apply_patch", "args": {"patch": "*** Begin Patch\n*** Update File: src/locked.py\n*** End Patch"}},
    })
    assert ap_deny.get("decision") == "deny" and "contract.sha256" in ap_deny["reason"], ap_deny
    # L0 allowed coordinator path still blocked when pinned
    l0_ops_deny = ftg.handle_payload({
        "cwd": cwd,
        "level": "L0",
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / ".ops" / "CURRENT.md")}},
    })
    assert l0_ops_deny.get("decision") == "deny" and "contract.sha256" in l0_ops_deny["reason"], l0_ops_deny
    # Bad unlock tokens fail closed (expired, missing reason, non-L1, corrupt JSON)
    for bad_tok in (
        {"path": "src/locked.py", "unlocked_by": "L1", "Reason": "ok", "Expiry": "2020-01-01T00:00:00Z"},
        {"path": "src/locked.py", "unlocked_by": "L1", "Reason": "  ", "Expiry": "2099-01-01T00:00:00Z"},
        {"path": "src/locked.py", "unlocked_by": "L2", "Reason": "ok", "Expiry": "2099-01-01T00:00:00Z"},
        {"path": "src/locked.py", "unlocked_by": "invalid_role", "Reason": "ok", "Expiry": "2099-01-01T00:00:00Z"},
    ):
        bd = ftg.handle_payload({
            "cwd": cwd,
            "level": "L3",
            "contractUnlock": bad_tok,
            "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "locked.py")}},
        })
        assert bd.get("decision") == "deny", (bad_tok, bd)
    (ops_dir / ftg._CONTRACT_UNLOCK_FILENAME).write_text("{corrupt", encoding="utf-8")
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L3",
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "locked.py")}},
    }).get("decision") == "deny"
    # Valid L1 unlock token allows edit
    (ops_dir / ftg._CONTRACT_UNLOCK_FILENAME).write_text(
        json.dumps({
            "path": "src/locked.py",
            "unlocked_by": "L1",
            "Reason": "Approved contract bump",
            "Expiry": "2099-01-01T00:00:00Z",
        }),
        encoding="utf-8",
    )
    lock_art = Path(td) / "art_l3_lock"
    assert ftg.handle_payload({
        "cwd": cwd,
        "level": "L3",
        "artifactDirectoryPath": str(lock_art),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / "src" / "locked.py")}},
    }).get("decision") == "allow"
    (ops_dir / ftg._CONTRACT_UNLOCK_FILENAME).unlink()
    (ops_dir / ftg._CONTRACT_FILENAME).unlink()
    (repo / ftg._CONTRACT_FILENAME).unlink()

    # 18. P1-B6 atomic write retry + _l2_state_lock / _modify_l2_state
    retry_path = Path(td) / "retry_state.json"
    orig_replace = os.replace
    calls = {"n": 0}

    def _flaky_replace(src: str | os.PathLike[str], dst: str | os.PathLike[str]) -> None:
        calls["n"] += 1
        if calls["n"] < 3:
            raise PermissionError("simulated transient lock")
        orig_replace(src, dst)

    os.replace = _flaky_replace  # type: ignore[assignment]
    try:
        ftg._atomic_write_json(retry_path, {"ok": True})
    finally:
        os.replace = orig_replace  # type: ignore[assignment]
    assert calls["n"] == 3 and json.loads(retry_path.read_text(encoding="utf-8")) == {"ok": True}
