"""Real-subprocess and unit tests for R47.5 disk-aware worktree pool topology guard.

Covers:
1. Non-central Mode A L3 shift-card resolution (card_hints.json, shifts_dir,
   output_dir, workspacePaths) and $ref dereferencing (1-hop, 2-hop, and
   broken/cyclic/depth>2 fail-closed).
2. Coordinator levels (L0, L1, L2) hard-blocked on invoke_subagent(research)
   for both central-indexed and non-central-indexed cards.
3. Unknown CID and spoofed cards (mismatched or empty conversation_id) fail
   closed to L0 and hard-block invoke_subagent(research).
4. Spoofed card_hints.json entries claiming L3 with missing or mismatched card
   files fail closed to L0 and hard-block invoke_subagent(research).
5. Multi-drive spillover ops coordinator-edit exemption (even when
   .ops/fractalpus.json overrides allowed_coordinator_edit_globs to [".ops/**"]),
   plus security rails blocking workspace source files, decoys, traversals,
   and unsafe FRACTALPUS_OPS_RUNTIME_DIR / FRACTALPUS_SHIFTS_DIR values.
6. Zero-eager-import subprocess check with PYTHONPATH="".
7. Isolated-mode (`python -I -S -B`) subprocess checks for Mode A L3 non-central
   card resolution, spillover ops exemptions, and zero `fractalpus` imports.
"""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
GUARD_SCRIPT = REPO_ROOT / "hooks" / "fractal_topology_guard.py"

_STRIPPED_ENV_KEYS = (
    "FRACTALPUS_LEVEL",
    "PCP_LEVEL",
    "FRACTALPUS_CARD_HINTS_PATH",
    "FRACTALPUS_SHIFTS_DIR",
    "PCP_SHIFTS_DIR",
    "FRACTALPUS_OUTPUT_DIR",
    "FRACTALPUS_PCP_CARD",
    "FRACTALPUS_REPO_ROOT",
    "FRACTALPUS_OPS_RUNTIME_DIR",
    "FRACTALPUS_OPS_DIR",
    "FRACTALPUS_SPILLOVER_OPS_DIR",
)


def _clean_env(
    tmp_path: Path,
    overrides: dict[str, str | None] | None = None,
) -> dict[str, str]:
    """Build a clean subprocess environment with PYTHONPATH="" and isolated hints."""
    env = os.environ.copy()
    env["TMP"] = env["TEMP"] = env["TMPDIR"] = str(tmp_path)
    env["PYTHONPATH"] = ""
    for key in _STRIPPED_ENV_KEYS:
        env.pop(key, None)
    # Isolate card_hints.json from host machine by default.
    env["FRACTALPUS_CARD_HINTS_PATH"] = str(tmp_path / "_no_card_hints.json")
    if overrides:
        for key, val in overrides.items():
            if val is None:
                env.pop(key, None)
            else:
                env[key] = val
    return env


def _run_guard(
    payload: dict[str, Any],
    tmp_path: Path,
    *,
    env_overrides: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    """Execute `python -I -S -B hooks/fractal_topology_guard.py` with PYTHONPATH=""."""
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", str(GUARD_SCRIPT)],
        input=json.dumps(payload),
        text=True,
        capture_output=True,
        cwd=str(tmp_path),
        env=_clean_env(tmp_path, env_overrides),
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"guard exited {proc.returncode}: stderr={proc.stderr!r}"
    stdout = proc.stdout.strip()
    assert stdout, f"empty stdout from guard: stderr={proc.stderr!r}"
    data = json.loads(stdout)
    assert isinstance(data, dict), f"expected dict response, got {type(data)}"
    return data


def _write_json(path: Path, data: dict[str, Any]) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2), encoding="utf-8")
    return path


def _make_primary_repo(tmp_path: Path, *, override_globs: list[str] | None = None) -> Path:
    repo = tmp_path / "primary_repo"
    (repo / ".ops" / "shifts").mkdir(parents=True, exist_ok=True)
    if override_globs is not None:
        _write_json(
            repo / ".ops" / "fractalpus.json",
            {"topology": {"allowed_coordinator_edit_globs": override_globs}},
        )
    return repo


def _research_subagent_payload(
    *,
    cwd: Path,
    conversation_id: str,
    extra: dict[str, Any] | None = None,
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "cwd": str(cwd),
        "conversationId": conversation_id,
        "invocationNum": 1,
        "toolCall": {
            "name": "invoke_subagent",
            "args": {"TypeName": "research", "Task": "investigate module"},
        },
    }
    if extra:
        payload.update(extra)
    return payload


def _is_blocked(res: dict[str, Any]) -> bool:
    return res.get("decision") in ("deny", "block")


# ---------------------------------------------------------------------------
# 1. Mode A L3 non-central shift-card resolution + $ref dereferencing
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("hint_key", ["card_path", "output_dir", "shifts_dir", "workspace_root"])
def test_mode_a_l3_non_central_allowed_via_card_hints(tmp_path: Path, hint_key: str) -> None:
    """Mode A L3 card outside primary repo is recognized via card_hints.json."""
    primary_repo = _make_primary_repo(tmp_path)
    external_dir = tmp_path / "ext_worktree"
    custom_out = tmp_path / "custom_out"
    cid = f"l3-hint-{hint_key}-001"

    ext_shift_card = _write_json(
        external_dir / ".ops" / "shifts" / f"{cid}.json",
        {"conversation_id": cid, "level": "L3", "role": "builder"},
    )
    out_card = _write_json(
        custom_out / "pcp_card.json",
        {"conversation_id": cid, "level": "L3", "role": "builder"},
    )
    assert not (primary_repo / ".ops" / "shifts" / f"{cid}.json").exists()

    entry_map = {
        "card_path": {"card_path": str(out_card)},
        "output_dir": {"output_dir": str(custom_out)},
        "shifts_dir": {"shifts_dir": str(ext_shift_card.parent)},
        "workspace_root": {"workspace_root": str(external_dir)},
    }
    hints_file = _write_json(
        tmp_path / "card_hints.json",
        {"entries": {cid: entry_map[hint_key]}},
    )

    res = _run_guard(
        _research_subagent_payload(cwd=primary_repo, conversation_id=cid),
        tmp_path,
        env_overrides={"FRACTALPUS_CARD_HINTS_PATH": str(hints_file)},
    )
    assert res == {"decision": "allow"}, res


def test_mode_a_l3_non_central_allowed_via_shifts_dir_env_and_payload(tmp_path: Path) -> None:
    """Mode A L3 card is recognized via FRACTALPUS_SHIFTS_DIR and payload['shifts_dir']."""
    primary_repo = _make_primary_repo(tmp_path)
    external_dir = tmp_path / "ext_worktree"
    cid = "l3-shifts-dir-001"
    shifts_dir = external_dir / ".ops" / "shifts"
    _write_json(shifts_dir / f"{cid}.json", {"conversation_id": cid, "level": "L3"})

    # (b1) FRACTALPUS_SHIFTS_DIR env var
    res_env = _run_guard(
        _research_subagent_payload(cwd=primary_repo, conversation_id=cid),
        tmp_path,
        env_overrides={"FRACTALPUS_SHIFTS_DIR": str(shifts_dir)},
    )
    assert res_env == {"decision": "allow"}, res_env

    # (b2) payload["shifts_dir"]
    res_payload = _run_guard(
        _research_subagent_payload(
            cwd=primary_repo,
            conversation_id=cid,
            extra={"shifts_dir": str(shifts_dir)},
        ),
        tmp_path,
    )
    assert res_payload == {"decision": "allow"}, res_payload


def test_mode_a_l3_non_central_allowed_via_output_dir_env_and_payload(tmp_path: Path) -> None:
    """Mode A L3 card is recognized via FRACTALPUS_OUTPUT_DIR and payload['output_dir']."""
    primary_repo = _make_primary_repo(tmp_path)
    custom_out = tmp_path / "custom_out"
    cid = "l3-output-dir-001"
    _write_json(custom_out / "pcp_card.json", {"conversation_id": cid, "level": "L3"})

    # (c1) FRACTALPUS_OUTPUT_DIR env var
    res_env = _run_guard(
        _research_subagent_payload(cwd=primary_repo, conversation_id=cid),
        tmp_path,
        env_overrides={"FRACTALPUS_OUTPUT_DIR": str(custom_out)},
    )
    assert res_env == {"decision": "allow"}, res_env

    # (c2) payload["output_dir"]
    res_payload = _run_guard(
        _research_subagent_payload(
            cwd=primary_repo,
            conversation_id=cid,
            extra={"output_dir": str(custom_out)},
        ),
        tmp_path,
    )
    assert res_payload == {"decision": "allow"}, res_payload


def test_mode_a_l3_non_central_allowed_via_workspace_paths(tmp_path: Path) -> None:
    """Mode A L3 card in external_dir is recognized via workspacePaths while cwd is primary repo."""
    primary_repo = _make_primary_repo(tmp_path)
    external_dir = tmp_path / "ext_worktree"
    cid = "l3-wspaths-001"
    _write_json(
        external_dir / ".ops" / "shifts" / f"{cid}.json",
        {"conversation_id": cid, "level": "L3"},
    )

    res = _run_guard(
        _research_subagent_payload(
            cwd=primary_repo,
            conversation_id=cid,
            extra={"workspacePaths": [str(primary_repo), str(external_dir)]},
        ),
        tmp_path,
    )
    assert res == {"decision": "allow"}, res


def test_ref_dereferencing_valid_1hop_and_2hop(tmp_path: Path) -> None:
    """Valid 1-hop and 2-hop $ref pointers resolve to L3 and allow invoke_subagent."""
    primary_repo = _make_primary_repo(tmp_path)
    ext_dir = tmp_path / "ext_refs"
    target_dir = tmp_path / "canonical_targets"

    # 1-hop: pointer -> target
    cid1 = "l3-ref-1hop"
    target1 = _write_json(target_dir / f"{cid1}.json", {"conversation_id": cid1, "level": "L3"})
    _write_json(ext_dir / "shifts1" / f"{cid1}.json", {"$ref": str(target1)})

    res1 = _run_guard(
        _research_subagent_payload(
            cwd=primary_repo,
            conversation_id=cid1,
            extra={"shifts_dir": str(ext_dir / "shifts1")},
        ),
        tmp_path,
    )
    assert res1 == {"decision": "allow"}, res1

    # 2-hop: pointer1 -> pointer2 -> target
    cid2 = "l3-ref-2hop"
    target2 = _write_json(target_dir / f"{cid2}.json", {"conversation_id": cid2, "level": "L3"})
    hop2 = _write_json(target_dir / f"{cid2}_hop2.json", {"$ref": str(target2)})
    _write_json(ext_dir / "shifts2" / f"{cid2}.json", {"$ref": str(hop2)})

    res2 = _run_guard(
        _research_subagent_payload(
            cwd=primary_repo,
            conversation_id=cid2,
            extra={"shifts_dir": str(ext_dir / "shifts2")},
        ),
        tmp_path,
    )
    assert res2 == {"decision": "allow"}, res2


def test_ref_dereferencing_broken_cyclic_and_depth_gt_2_fail_closed(tmp_path: Path) -> None:
    """Broken, cyclic, and depth>2 $ref chains fail closed to L0 and hard-block."""
    primary_repo = _make_primary_repo(tmp_path)
    ext_dir = tmp_path / "ext_bad_refs"

    # Broken $ref
    cid_broken = "l3-ref-broken"
    _write_json(
        ext_dir / "broken" / f"{cid_broken}.json",
        {"$ref": str(tmp_path / "does_not_exist.json"), "conversation_id": cid_broken, "level": "L3"},
    )
    res_broken = _run_guard(
        _research_subagent_payload(
            cwd=primary_repo,
            conversation_id=cid_broken,
            extra={"shifts_dir": str(ext_dir / "broken")},
        ),
        tmp_path,
    )
    assert _is_blocked(res_broken), res_broken

    # Cyclic $ref (A -> B -> A)
    cid_cycle = "l3-ref-cycle"
    cycle_a = ext_dir / "cycle" / f"{cid_cycle}.json"
    cycle_b = ext_dir / "cycle" / f"{cid_cycle}_b.json"
    _write_json(cycle_a, {"$ref": str(cycle_b), "conversation_id": cid_cycle, "level": "L3"})
    _write_json(cycle_b, {"$ref": str(cycle_a), "conversation_id": cid_cycle, "level": "L3"})
    res_cycle = _run_guard(
        _research_subagent_payload(
            cwd=primary_repo,
            conversation_id=cid_cycle,
            extra={"shifts_dir": str(ext_dir / "cycle")},
        ),
        tmp_path,
    )
    assert _is_blocked(res_cycle), res_cycle

    # Depth > 2 (3 hops: p1 -> p2 -> p3 -> target)
    cid_deep = "l3-ref-deep"
    target = _write_json(ext_dir / "deep" / "target.json", {"conversation_id": cid_deep, "level": "L3"})
    p3 = _write_json(ext_dir / "deep" / "p3.json", {"$ref": str(target)})
    p2 = _write_json(ext_dir / "deep" / "p2.json", {"$ref": str(p3)})
    _write_json(ext_dir / "deep" / f"{cid_deep}.json", {"$ref": str(p2)})
    res_deep = _run_guard(
        _research_subagent_payload(
            cwd=primary_repo,
            conversation_id=cid_deep,
            extra={"shifts_dir": str(ext_dir / "deep")},
        ),
        tmp_path,
    )
    assert _is_blocked(res_deep), res_deep


# ---------------------------------------------------------------------------
# 2. L0, L1, L2 (central and non-central) hard-blocked on invoke_subagent(research)
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["L0", "L1", "L2"])
@pytest.mark.parametrize("source", ["central", "card_hints", "shifts_dir", "output_dir"])
def test_coordinators_hard_blocked_on_research_subagent(
    tmp_path: Path,
    level: str,
    source: str,
) -> None:
    """L0, L1, L2 are hard-blocked from invoke_subagent(research) across all card sources."""
    primary_repo = _make_primary_repo(tmp_path)
    cid = f"coord-{level.lower()}-{source}-001"
    env_overrides: dict[str, str | None] = {}
    extra: dict[str, Any] = {}

    if source == "central":
        _write_json(
            primary_repo / ".ops" / "shifts" / f"{cid}.json",
            {"conversation_id": cid, "level": level},
        )
    elif source == "card_hints":
        ext_card = _write_json(
            tmp_path / "ext" / f"{cid}.json",
            {"conversation_id": cid, "level": level},
        )
        hints_file = _write_json(
            tmp_path / "card_hints.json",
            {"entries": {cid: {"card_path": str(ext_card)}}},
        )
        env_overrides["FRACTALPUS_CARD_HINTS_PATH"] = str(hints_file)
    elif source == "shifts_dir":
        sdir = tmp_path / "ext_shifts"
        _write_json(sdir / f"{cid}.json", {"conversation_id": cid, "level": level})
        extra["shifts_dir"] = str(sdir)
    elif source == "output_dir":
        odir = tmp_path / "ext_out"
        _write_json(odir / "pcp_card.json", {"conversation_id": cid, "level": level})
        extra["output_dir"] = str(odir)

    res = _run_guard(
        _research_subagent_payload(cwd=primary_repo, conversation_id=cid, extra=extra),
        tmp_path,
        env_overrides=env_overrides,
    )
    assert _is_blocked(res), res


# ---------------------------------------------------------------------------
# 3. Unknown CID and spoofed card fail closed to L0 and hard-block
# ---------------------------------------------------------------------------


def test_unknown_cid_and_spoofed_cards_fail_closed(tmp_path: Path) -> None:
    """Unknown CID, mismatched conversation_id, and empty conversation_id all fail closed."""
    primary_repo = _make_primary_repo(tmp_path)

    # Unknown CID
    res_unknown = _run_guard(
        _research_subagent_payload(cwd=primary_repo, conversation_id="cid-does-not-exist"),
        tmp_path,
    )
    assert _is_blocked(res_unknown), res_unknown

    # Spoofed card: mismatched conversation_id
    cid_mismatch = "cid-actual-001"
    sdir_mismatch = tmp_path / "spoof_mismatch"
    _write_json(
        sdir_mismatch / f"{cid_mismatch}.json",
        {"conversation_id": "cid-somebody-else", "level": "L3"},
    )
    res_mismatch = _run_guard(
        _research_subagent_payload(
            cwd=primary_repo,
            conversation_id=cid_mismatch,
            extra={"shifts_dir": str(sdir_mismatch)},
        ),
        tmp_path,
    )
    assert _is_blocked(res_mismatch), res_mismatch

    # Spoofed card: empty conversation_id
    cid_empty = "cid-empty-card-001"
    sdir_empty = tmp_path / "spoof_empty"
    _write_json(
        sdir_empty / f"{cid_empty}.json",
        {"conversation_id": "", "level": "L3"},
    )
    res_empty = _run_guard(
        _research_subagent_payload(
            cwd=primary_repo,
            conversation_id=cid_empty,
            extra={"shifts_dir": str(sdir_empty)},
        ),
        tmp_path,
    )
    assert _is_blocked(res_empty), res_empty


# ---------------------------------------------------------------------------
# 4. Hint in card_hints.json claiming L3 with missing or mismatched card fails closed
# ---------------------------------------------------------------------------


def test_card_hints_spoofed_l3_missing_or_mismatched_fails_closed(tmp_path: Path) -> None:
    """card_hints.json claiming level=L3 is never trusted without a verified on-disk card."""
    primary_repo = _make_primary_repo(tmp_path)

    # Deleted / missing card file
    cid_missing = "cid-hint-missing-001"
    hints_missing = _write_json(
        tmp_path / "hints_missing.json",
        {
            "entries": {
                cid_missing: {
                    "level": "L3",
                    "card_path": str(tmp_path / "deleted_card.json"),
                }
            }
        },
    )
    res_missing = _run_guard(
        _research_subagent_payload(cwd=primary_repo, conversation_id=cid_missing),
        tmp_path,
        env_overrides={"FRACTALPUS_CARD_HINTS_PATH": str(hints_missing)},
    )
    assert _is_blocked(res_missing), res_missing

    # Existing card file with mismatched conversation_id
    cid_mismatch = "cid-hint-mismatch-001"
    bad_card = _write_json(
        tmp_path / "wrong_cid_card.json",
        {"conversation_id": "other-cid-999", "level": "L3"},
    )
    hints_mismatch = _write_json(
        tmp_path / "hints_mismatch.json",
        {
            "entries": {
                cid_mismatch: {
                    "level": "L3",
                    "card_path": str(bad_card),
                }
            }
        },
    )
    res_mismatch = _run_guard(
        _research_subagent_payload(cwd=primary_repo, conversation_id=cid_mismatch),
        tmp_path,
        env_overrides={"FRACTALPUS_CARD_HINTS_PATH": str(hints_mismatch)},
    )
    assert _is_blocked(res_mismatch), res_mismatch


# ---------------------------------------------------------------------------
# 5. Multi-drive spillover ops exemption & security rails
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("level", ["L0", "L1"])
@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
@pytest.mark.parametrize(
    "target_path",
    [
        "C:/Fractalpus-ops-fast/cos_pr_leases/pr_2345.claim",
        "C:/Fractalpus-ops-fast/runs/slot/DONE.json",
        "/mnt/fast/myrepo-ops-fast/manifests/m.json",
    ],
)
def test_unconfigured_ops_names_do_not_grant_access(
    tmp_path: Path,
    level: str,
    tool_name: str,
    target_path: str,
) -> None:
    """A directory name alone never grants coordinator access."""
    ws_root = _make_primary_repo(tmp_path, override_globs=[".ops/**"])
    payload = {
        "cwd": str(ws_root),
        "level": level,
        "toolCall": {
            "name": tool_name,
            "args": {"Path": target_path},
        },
    }
    res = _run_guard(payload, tmp_path)
    assert res["decision"] == "deny", res


@pytest.mark.parametrize("level", ["L0", "L1", "L2"])
def test_external_ops_library_decoy_denied(tmp_path: Path, level: str) -> None:
    ws_root = _make_primary_repo(tmp_path)
    payload = {
        "cwd": str(ws_root),
        "level": level,
        "toolCall": {
            "name": "write_file",
            "args": {"Path": "C:/otherRepo/src/fractalpus-ops-library/main.py"},
        },
    }
    res = _run_guard(payload, tmp_path)
    assert res["decision"] == "deny", res


@pytest.mark.parametrize("env_key", ["FRACTALPUS_OPS_RUNTIME_DIR", "FRACTALPUS_SHIFTS_DIR"])
@pytest.mark.parametrize("level", ["L0", "L1"])
@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
def test_spillover_ops_env_configured_dir_allowed(
    env_key: str,
    tmp_path: Path,
    level: str,
    tool_name: str,
) -> None:
    """L0/L1 edits inside configured runtime directories are allowed even with ['.ops/**'] override."""
    ws_root = _make_primary_repo(tmp_path, override_globs=[".ops/**"])
    spillover_dir = tmp_path / "custom_spillover_dir"
    spillover_dir.mkdir(parents=True, exist_ok=True)
    target = spillover_dir / "leases" / "pr_999.claim"

    payload = {
        "cwd": str(ws_root),
        "level": level,
        "toolCall": {
            "name": tool_name,
            "args": {"Path": str(target)},
        },
    }
    res = _run_guard(
        payload,
        tmp_path,
        env_overrides={env_key: str(spillover_dir)},
    )
    assert res == {"decision": "allow"}, res


@pytest.mark.parametrize("level", ["L0", "L1"])
@pytest.mark.parametrize("tool_name", ["write_file", "edit_file"])
@pytest.mark.parametrize(
    "rel_target",
    [
        "fractalpus/bus/launch.py",
        "hooks/fractal_topology_guard.py",
        "src/foo-ops-fast/evil.py",
        "src/cos_pr_leases/evil.py",
    ],
)
def test_spillover_exemption_still_blocks_workspace_source_and_decoys(
    tmp_path: Path,
    level: str,
    tool_name: str,
    rel_target: str,
) -> None:
    """L0/L1 edits to workspace source files and decoy paths remain hard-blocked."""
    ws_root = _make_primary_repo(tmp_path, override_globs=[".ops/**"])
    payload = {
        "cwd": str(ws_root),
        "level": level,
        "toolCall": {
            "name": tool_name,
            "args": {"Path": str(ws_root / rel_target)},
        },
    }
    res = _run_guard(payload, tmp_path)
    assert _is_blocked(res), res


@pytest.mark.parametrize("level", ["L0", "L1"])
def test_spillover_exemption_blocks_traversal_into_workspace(tmp_path: Path, level: str) -> None:
    """Traversal from an external spillover-named path back into ws_root is hard-blocked."""
    ws_root = _make_primary_repo(tmp_path, override_globs=[".ops/**"])
    # Path traverses out of a spillover-named sibling dir into ws_root/fractalpus/bus/launch.py
    traversal_path = f"{(tmp_path / 'fake-ops-fast').as_posix()}/../{ws_root.name}/fractalpus/bus/launch.py"
    payload = {
        "cwd": str(ws_root),
        "level": level,
        "toolCall": {
            "name": "write_file",
            "args": {"Path": traversal_path},
        },
    }
    res = _run_guard(payload, tmp_path)
    assert _is_blocked(res), res


@pytest.mark.parametrize("env_key", ["FRACTALPUS_OPS_RUNTIME_DIR", "FRACTALPUS_SHIFTS_DIR"])
@pytest.mark.parametrize("bad_target", ["ws_root", "ancestor", "ws_src"])
def test_unsafe_ops_dir_env_does_not_exempt_workspace_source(
    tmp_path: Path,
    env_key: str,
    bad_target: str,
) -> None:
    """FRACTALPUS_OPS_RUNTIME_DIR / FRACTALPUS_SHIFTS_DIR pointing to ws_root, ancestor, or ws_root/src cannot exempt workspace source."""
    ws_root = _make_primary_repo(tmp_path, override_globs=[".ops/**"])
    src_dir = ws_root / "src"
    src_dir.mkdir(parents=True, exist_ok=True)

    env_val_map = {
        "ws_root": str(ws_root),
        "ancestor": str(ws_root.parent),
        "ws_src": str(src_dir),
    }
    payload = {
        "cwd": str(ws_root),
        "level": "L1",
        "toolCall": {
            "name": "write_file",
            "args": {"Path": str(src_dir / "app.py")},
        },
    }
    res = _run_guard(
        payload,
        tmp_path,
        env_overrides={env_key: env_val_map[bad_target]},
    )
    assert _is_blocked(res), res


# ---------------------------------------------------------------------------
# 6. Zero-eager-import subprocess check
# ---------------------------------------------------------------------------


def test_zero_eager_imports_with_empty_pythonpath(tmp_path: Path) -> None:
    """Importing hooks.fractal_topology_guard with PYTHONPATH="" must not eagerly import heavy modules."""
    # dataclasses -> inspect -> ast is a stdlib dependency on CPython 3.13.
    # Detect eager imports from hook code even when a module is already cached.
    code = """
import builtins, json, runpy, sys
original_import = builtins.__import__
loaded = set()
forbidden = {"config_loader", "pcp_engine", "ast", "subprocess", "self_test", "fractalpus"}
def record_import(name, globals=None, locals=None, fromlist=(), level=0):
    caller = (globals or {}).get("__name__", "")
    if caller == "<run_path>" or caller.startswith("hooks."):
        if forbidden.intersection(name.split(".")) or forbidden.intersection(fromlist or ()):
            loaded.add(name)
    return original_import(name, globals, locals, fromlist, level)
before = set(sys.modules)
builtins.__import__ = record_import
runpy.run_path(sys.argv[1])
builtins.__import__ = original_import
for name in set(sys.modules) - before:
    if (forbidden - {"ast"}).intersection(name.split(".")):
        loaded.add(name)
print(json.dumps(sorted(loaded)))
"""
    proc = subprocess.run(
        [sys.executable, "-I", "-S", "-B", "-c", code, str(GUARD_SCRIPT)],
        text=True,
        capture_output=True,
        cwd=str(tmp_path),
        env=_clean_env(tmp_path),
        timeout=30,
        check=False,
    )
    assert proc.returncode == 0, f"import check failed: stderr={proc.stderr!r}"
    loaded = json.loads(proc.stdout.strip())
    assert loaded == [], f"Unexpected eager imports: {loaded}"


# ---------------------------------------------------------------------------
# 7. Isolated-mode (`python -I -S -B`) contract checks (no repo on sys.path)
# ---------------------------------------------------------------------------


def test_isolated_mode_l3_non_central_and_coordinator_block(tmp_path: Path) -> None:
    """Under `python -I -S -B` (zero PYTHONPATH, cwd outside repo), L3 resolves and L1 blocks."""
    primary_repo = _make_primary_repo(tmp_path)
    external_dir = tmp_path / "ext_isolated"

    l3_cid = "iso-l3-card-001"
    l3_card = _write_json(
        external_dir / ".ops" / "shifts" / f"{l3_cid}.json",
        {"conversation_id": l3_cid, "level": "L3", "role": "builder"},
    )
    l1_cid = "iso-l1-card-001"
    l1_card = _write_json(
        external_dir / ".ops" / "shifts" / f"{l1_cid}.json",
        {"conversation_id": l1_cid, "level": "L1"},
    )
    hints_file = _write_json(
        tmp_path / "iso_card_hints.json",
        {
            "entries": {
                l3_cid: {"card_path": str(l3_card)},
                l1_cid: {"card_path": str(l1_card)},
            }
        },
    )

    res_l3 = _run_guard(
        _research_subagent_payload(cwd=primary_repo, conversation_id=l3_cid),
        tmp_path,
        env_overrides={"FRACTALPUS_CARD_HINTS_PATH": str(hints_file)},
    )
    assert res_l3 == {"decision": "allow"}, res_l3

    res_l1 = _run_guard(
        _research_subagent_payload(cwd=primary_repo, conversation_id=l1_cid),
        tmp_path,
        env_overrides={"FRACTALPUS_CARD_HINTS_PATH": str(hints_file)},
    )
    assert _is_blocked(res_l1), res_l1


def test_isolated_mode_spillover_ops_exemption_and_source_block(tmp_path: Path) -> None:
    """Under `python -I -S -B`, spillover ops paths are allowed and workspace source is blocked."""
    ws_root = _make_primary_repo(tmp_path, override_globs=[".ops/**"])

    res_allow = _run_guard(
        {
            "cwd": str(ws_root),
            "level": "L0",
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(ws_root / ".ops" / "cos_pr_leases" / "pr_2345.claim")},
            },
        },
        tmp_path,
    )
    assert res_allow == {"decision": "allow"}, res_allow

    res_block = _run_guard(
        {
            "cwd": str(ws_root),
            "level": "L1",
            "toolCall": {
                "name": "write_file",
                "args": {"Path": str(ws_root / "src" / "app.py")},
            },
        },
        tmp_path,
    )
    assert _is_blocked(res_block), res_block
