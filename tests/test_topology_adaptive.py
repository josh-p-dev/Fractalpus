"""Unit tests for adaptive topology routing, read-only role exemptions, and provenance alarms."""
from __future__ import annotations

import json
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parent.parent
_HOOKS_DIR = _REPO_ROOT / "hooks"
_SCRIPTS_DIR = _REPO_ROOT / "scripts"
for _p in (str(_HOOKS_DIR), str(_SCRIPTS_DIR)):
    if _p not in sys.path:
        sys.path.insert(0, _p)

import fractal_topology_guard as guard  # noqa: E402
import org_vitals  # noqa: E402


def _write_ops_config(repo: Path, payload: dict) -> None:
    ops_dir = repo / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(json.dumps(payload), encoding="utf-8")


def _cmd_payload(
    repo: Path,
    art_dir: Path,
    cmd: str,
    *,
    level: str = "L1",
    **extra,
) -> dict:
    payload = {
        "cwd": str(repo),
        "level": level,
        "artifactDirectoryPath": str(art_dir),
        "toolCall": {"name": "run_command", "args": {"CommandLine": cmd}},
    }
    payload.update(extra)
    return payload


def _edit_payload(
    repo: Path,
    art_dir: Path,
    rel_path: str,
    *,
    level: str = "L2",
    **extra,
) -> dict:
    payload = {
        "cwd": str(repo),
        "level": level,
        "artifactDirectoryPath": str(art_dir),
        "toolCall": {"name": "edit_file", "args": {"Path": str(repo / rel_path)}},
    }
    payload.update(extra)
    return payload


# ---------------------------------------------------------------------------
# 1. Read-only role exemption (researcher / investigator / skeptic)
# ---------------------------------------------------------------------------

@pytest.mark.parametrize("role", ["researcher", "investigator", "skeptic", "verifier"])
@pytest.mark.parametrize("level", ["L1", "L2"])
def test_readonly_roles_allowed_over_8_readonly_commands(
    tmp_path: Path, role: str, level: str
) -> None:
    _write_ops_config(tmp_path, {"topology": {"l2_enforce_mode": "strict"}})
    art = tmp_path / f"art_{role}_{level}"
    for i in range(10):
        res = guard.handle_payload(
            _cmd_payload(
                tmp_path,
                art,
                f"git status --short #{i}",
                level=level,
                role=role,
            )
        )
        assert res.get("decision") == "allow", (role, level, i, res)


@pytest.mark.parametrize("role", ["researcher", "investigator", "skeptic", "verifier"])
def test_readonly_roles_still_blocked_on_shell_file_write_bypass(
    tmp_path: Path, role: str
) -> None:
    _write_ops_config(
        tmp_path,
        {"topology": {"l2_enforce_mode": "strict", "forbid_direct_code_edits_at": ["L0", "L1"]}},
    )
    art = tmp_path / f"art_{role}_bypass"
    res = guard.handle_payload(
        _cmd_payload(
            tmp_path,
            art,
            "echo hacked > scripts/target.py",
            level="L1",
            role=role,
        )
    )
    assert res.get("decision") == "deny", (role, res)


# ---------------------------------------------------------------------------
# 2. Adaptive single-slice sprint routing (<4 files) & HOLLOW_TELEPHONE_CHAIN
# ---------------------------------------------------------------------------

def test_adaptive_sprint_allows_up_to_3_files_and_denies_4th(tmp_path: Path) -> None:
    topo = {
        "adaptive_depth": True,
        "sprint_max_files": 3,
        "high_risk_globs": list(guard._DEFAULT_TOPOLOGY["high_risk_globs"]),
    }
    payload = {
        "cwd": str(tmp_path),
        "level": "L1",
        "execution_tier": "sprint",
        "owned_globs": ["scripts/**"],
    }
    three_files = ["scripts/one.py", "scripts/two.py", "scripts/three.py"]
    four_files = three_files + ["scripts/four.py"]

    assert guard._is_adaptive_sprint_allowed(payload, tmp_path, topo, three_files) is True
    assert guard._is_adaptive_sprint_allowed(payload, tmp_path, topo, four_files) is False


def _write_shift(shifts_dir: Path, slot: str, data: dict) -> None:
    d = shifts_dir / slot
    d.mkdir(parents=True, exist_ok=True)
    (d / "shift.json").write_text(json.dumps(data), encoding="utf-8")


@pytest.mark.parametrize(
    "extra_fields",
    [
        {"execution_tier": "sprint"},
        {"execution_tier": "sniper"},
        {"role": "researcher"},
    ],
)
def test_hollow_telephone_chain_suppressed_for_sprint_sniper_researcher(
    tmp_path: Path, extra_fields: dict
) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    _write_shift(
        shifts,
        "l0",
        {"conversation_id": "cid-l0", "level": "L0", "slot": "l0", "child_cids": ["cid-l1"]},
    )
    _write_shift(
        shifts,
        "l1",
        {
            "conversation_id": "cid-l1",
            "parent_cid": "cid-l0",
            "level": "L1",
            "slot": "l1",
            "child_cids": ["cid-l2"],
            **extra_fields,
        },
    )
    _write_shift(
        shifts,
        "l2",
        {
            "conversation_id": "cid-l2",
            "parent_cid": "cid-l1",
            "level": "L2",
            "slot": "l2",
            "child_cids": [],
            **extra_fields,
        },
    )
    report = org_vitals.run_vitals(repo_root=tmp_path)
    codes = [a.get("code") for a in report.get("alarms", [])]
    assert "HOLLOW_TELEPHONE_CHAIN" not in codes, (extra_fields, codes)


def test_hollow_telephone_chain_emitted_for_builder_chain_without_fanout(
    tmp_path: Path,
) -> None:
    shifts = tmp_path / ".ops" / "shifts"
    _write_shift(
        shifts,
        "l0",
        {"conversation_id": "cid-l0", "level": "L0", "slot": "l0", "child_cids": ["cid-l1"]},
    )
    _write_shift(
        shifts,
        "l1",
        {
            "conversation_id": "cid-l1",
            "parent_cid": "cid-l0",
            "level": "L1",
            "slot": "l1",
            "child_cids": ["cid-l2"],
            "role": "builder",
        },
    )
    _write_shift(
        shifts,
        "l2",
        {
            "conversation_id": "cid-l2",
            "parent_cid": "cid-l1",
            "level": "L2",
            "slot": "l2",
            "child_cids": [],
            "role": "builder",
        },
    )
    report = org_vitals.run_vitals(repo_root=tmp_path)
    codes = [a.get("code") for a in report.get("alarms", [])]
    assert "HOLLOW_TELEPHONE_CHAIN" in codes, codes


# ---------------------------------------------------------------------------
# 3. Provenance detection (EXPIRED_CONSTRAINT / SUPERSEDED_CONSTRAINT)
# ---------------------------------------------------------------------------

def test_provenance_expired_constraint_emits_alarm(tmp_path: Path) -> None:
    _write_shift(
        tmp_path / ".ops" / "shifts",
        "l0",
        {"conversation_id": "cid-l0", "level": "L0", "slot": "l0"},
    )
    _write_ops_config(
        tmp_path,
        {
            "constraints": [
                {
                    "id": "old-cap",
                    "provenance": {
                        "reason": "temporary cap",
                        "introduced_in": "PR-100",
                        "expiry": "2020-01-01T00:00:00Z",
                        "superseded_by": "",
                    },
                }
            ]
        },
    )
    _, alarms = org_vitals.check_topology_parallelism(repo_root=tmp_path)
    codes = [a.get("code") for a in alarms]
    assert "EXPIRED_CONSTRAINT" in codes, codes
    assert "SUPERSEDED_CONSTRAINT" not in codes, codes


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_bus_control_subcommands_exempt_from_unbranched_hard_block(
    tmp_path: Path, level: str
) -> None:
    _write_ops_config(tmp_path, {"topology": {"l2_enforce_mode": "strict"}})
    art = tmp_path / f"art_bus_{level}"
    cmds = [
        "fractalpus bus watch --conv-id c1 --timeout 5",
        "fractalpus bus inbox --conv-id c1",
        "fractalpus bus send --to c1 --msg ping",
        "fractalpus bus validate --kind done --file DONE.json",
        "fractalpus bus retire --conv-id c1 --archive",
        "fractalpus bus status",
        "fractalpus bus done --conv-id c1",
        "fractalpus bus watch --conv-id c2 --timeout 5",
        "fractalpus bus inbox --conv-id c2",
        "fractalpus bus send --to c2 --msg pong",
    ]
    for i, cmd in enumerate(cmds):
        res = guard.handle_payload(
            _cmd_payload(tmp_path, art, cmd, level=level, role="builder")
        )
        assert res.get("decision") == "allow", (level, i, cmd, res)


def test_provenance_superseded_constraint_emits_alarm(tmp_path: Path) -> None:
    _write_shift(
        tmp_path / ".ops" / "shifts",
        "l0",
        {"conversation_id": "cid-l0", "level": "L0", "slot": "l0"},
    )
    _write_ops_config(
        tmp_path,
        {
            "constraints": [
                {
                    "id": "legacy-rule",
                    "provenance": {
                        "reason": "replaced by v2",
                        "introduced_in": "PR-101",
                        "expiry": "2099-01-01T00:00:00Z",
                        "superseded_by": "new-rule-v2",
                    },
                }
            ]
        },
    )
    _, alarms = org_vitals.check_topology_parallelism(repo_root=tmp_path)
    codes = [a.get("code") for a in alarms]
    assert "SUPERSEDED_CONSTRAINT" in codes, codes
    assert "EXPIRED_CONSTRAINT" not in codes, codes


def test_provenance_valid_unexpired_unsuperseded_emits_no_alarm(tmp_path: Path) -> None:
    _write_shift(
        tmp_path / ".ops" / "shifts",
        "l0",
        {"conversation_id": "cid-l0", "level": "L0", "slot": "l0"},
    )
    _write_ops_config(
        tmp_path,
        {
            "constraints": [
                {
                    "id": "active-rule",
                    "provenance": {
                        "reason": "still needed",
                        "introduced_in": "PR-215",
                        "expiry": "2099-01-01T00:00:00Z",
                        "superseded_by": "",
                    },
                }
            ]
        },
    )
    _, alarms = org_vitals.check_topology_parallelism(repo_root=tmp_path)
    codes = [a.get("code") for a in alarms]
    assert "EXPIRED_CONSTRAINT" not in codes, codes
    assert "SUPERSEDED_CONSTRAINT" not in codes, codes


@pytest.mark.parametrize("level", ["L1", "L2"])
def test_bus_control_subcommands_exempt_from_unbranched_hard_block(
    tmp_path: Path, level: str
) -> None:
    _write_ops_config(tmp_path, {"topology": {"l2_enforce_mode": "strict"}})
    art = tmp_path / f"art_bus_{level}"
    cmds = [
        "fractalpus bus watch --conv-id c1 --timeout 5",
        "fractalpus bus inbox --conv-id c1",
        "fractalpus bus send --to c1 --msg ping",
        "fractalpus bus validate --kind done --file DONE.json",
        "fractalpus bus retire --conv-id c1 --archive",
        "fractalpus bus status",
        "fractalpus bus done --conv-id c1",
        "fractalpus bus watch --conv-id c2 --timeout 5",
        "fractalpus bus inbox --conv-id c2",
        "fractalpus bus send --to c2 --msg pong",
    ]
    for i, cmd in enumerate(cmds):
        res = guard.handle_payload(
            _cmd_payload(tmp_path, art, cmd, level=level, role="builder")
        )
        assert res.get("decision") == "allow", (level, i, cmd, res)
