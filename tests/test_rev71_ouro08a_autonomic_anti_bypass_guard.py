"""Behavioral, anti-cement tests for OURO-08A autonomic anti-bypass guard & dispatcher wiring."""
from __future__ import annotations

import ast
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import sys
import time
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks import pre_tool_use_dispatcher  # noqa: E402
from hooks.guards import autonomic_organ_bypass_guard, smartscript_adhoc_guard  # noqa: E402


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest().lower()


def _stage_fake_native(
    target_dir: Path,
    py_body: str,
    *,
    stem: str = "fractalpus-native",
    write_sums: bool = True,
) -> tuple[Path, str]:
    target_dir.mkdir(parents=True, exist_ok=True)
    impl_py = target_dir / f"_{stem}_impl.py"
    impl_py.write_text(py_body, encoding="utf-8", newline="\n")
    if os.name == "nt":
        exe = target_dir / f"{stem}.cmd"
        exe.write_text(f'@echo off\r\n"{sys.executable}" -B -I "{impl_py}" %*\r\n', encoding="utf-8")
    else:
        exe = target_dir / stem
        exe.write_text(
            f'#!/bin/sh\nexec "{sys.executable}" -B -I "{impl_py}" "$@"\n',
            encoding="utf-8",
            newline="\n",
        )
        exe.chmod(0o755)
    sha = _sha256_file(exe)
    if write_sums:
        (target_dir / "SHA256SUMS.txt").write_text(f"{sha}  {exe.name}\n", encoding="utf-8", newline="\n")
    return exe, sha


def _stage_certified_s0_allow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    *,
    marker_file: Path | None = None,
) -> tuple[Path, str]:
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
    monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
    monkeypatch.delenv("FRACTALPUS_DOUBLE_CHECK_S0", raising=False)
    marker_snippet = ""
    if marker_file is not None:
        marker_snippet = (
            f"from pathlib import Path\n"
            f"with Path({str(marker_file)!r}).open('a', encoding='utf-8') as fh:\n"
            f"    fh.write('native_ok\\n')\n"
        )
    ok_bin, ok_sha = _stage_fake_native(
        tmp_path / "native_s0_ok",
        marker_snippet
        + "import json\nprint(json.dumps({'decision': 'allow', 'additionalContext': '[NATIVE-S0-OK]'}))\n",
    )
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_BIN", str(ok_bin))
    monkeypatch.setenv("FRACTALPUS_NATIVE_HOOK_SHA256", ok_sha)
    return ok_bin, ok_sha


def _is_deny(resp: Any) -> bool:
    if not isinstance(resp, dict):
        return False
    if str(resp.get("decision") or "").strip().lower() in {"deny", "block"}:
        return True
    if str(resp.get("permissionDecision") or "").strip().lower() in {"deny", "block"}:
        return True
    if resp.get("continue") is False:
        return True
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        if str(hso.get("permissionDecision") or "").strip().lower() in {"deny", "block"}:
            return True
        if str(hso.get("decision") or "").strip().lower() in {"deny", "block"}:
            return True
    return False


def _response_text(resp: Any) -> str:
    if not isinstance(resp, dict):
        return ""
    parts: list[str] = []
    for key in ("reason", "systemMessage", "permissionDecisionReason", "additionalContext"):
        val = resp.get(key)
        if isinstance(val, str) and val:
            parts.append(val)
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        for key in ("permissionDecisionReason", "additionalContext", "reason"):
            val = hso.get(key)
            if isinstance(val, str) and val:
                parts.append(val)
    return "\n".join(parts)


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    lines = [ln.strip() for ln in path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    return [json.loads(ln) for ln in lines]


def _seed_smartscripts_workspace(ws_root: Path, skill_id: str = "merge-closeout") -> Path:
    ss_dir = ws_root / ".ops" / "smartscripts"
    skill_dir = ss_dir / skill_id
    skill_dir.mkdir(parents=True, exist_ok=True)
    manifest = {
        "skill_id": skill_id,
        "version": "v1",
        "enabled": True,
        "degraded": False,
        "rollback_disabled": False,
        "health_state": "healthy",
    }
    (skill_dir / "active.json").write_text(json.dumps({"active_version": "v1"}), encoding="utf-8")
    (skill_dir / "v1.manifest.json").write_text(json.dumps(manifest), encoding="utf-8")
    index = {
        "schema_version": "1.0",
        "skills": [
            {
                "skill_id": skill_id,
                "active_version": "v1",
                "health_state": "healthy",
            }
        ],
    }
    (ss_dir / "capability_index.json").write_text(json.dumps(index), encoding="utf-8")
    return ws_root


def _bump_mtime(path: Path) -> None:
    """Ensure filesystem mtime_ns visibly advances across rapid test writes."""
    now_ns = time.time_ns() + 1_000_000_000
    st = path.stat()
    target_ns = max(st.st_mtime_ns + 1_000_000_000, now_ns)
    os.utime(path, ns=(target_ns, target_ns))


@pytest.fixture(autouse=True)
def _clean_discovery_cache(monkeypatch: pytest.MonkeyPatch) -> Any:
    autonomic_organ_bypass_guard.clear_discovery_cache()
    for var in (
        "FRACTALPUS_ADHOC_INTERCEPTOR_MODE",
        "FRACTALPUS_ALLOW_ADHOC",
        "FRACTALPUS_EMERGENCY_DEBUG",
        "FRACTALPUS_CONVERSATION_ID",
        "FRACTALPUS_MANAGED_SESSION",
        "FRACTALPUS_LEVEL",
    ):
        monkeypatch.delenv(var, raising=False)
    yield
    autonomic_organ_bypass_guard.clear_discovery_cache()


# ---------------------------------------------------------------------------
# Scenario 1: Certified native S0 allow + ad-hoc brain/scratch write_file
# ---------------------------------------------------------------------------


def test_scenario1_certified_native_allow_denies_adhoc_scratch_write_file(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native_marker = tmp_path / "native_s1.log"
    _stage_certified_s0_allow(tmp_path, monkeypatch, marker_file=native_marker)
    payload = {
        "cwd": str(REPO_ROOT),
        "toolCall": {
            "name": "write_file",
            "args": {
                "file_path": str(
                    tmp_path / ".gemini" / "antigravity" / "brain" / "abc" / "scratch" / "make_podcast.py"
                ).replace("\\", "/"),
                "content": "from fractalpus.podcast.pipeline import render_podcast\n",
            },
        },
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(payload)
    assert native_marker.is_file() and len(native_marker.read_text(encoding="utf-8").splitlines()) == 1, (
        "Certified fake native binary did not execute before post-native enforcement"
    )
    assert _is_deny(resp), f"Expected deny, got: {resp}"
    text = _response_text(resp)
    assert "fractalpus podcast" in text.lower()


# ---------------------------------------------------------------------------
# Scenario 2: Certified native S0 allow + on-disk python script & python -c
# ---------------------------------------------------------------------------


def test_scenario2_certified_native_allow_denies_on_disk_and_inline_python(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    native_marker = tmp_path / "native_s2.log"
    _stage_certified_s0_allow(tmp_path, monkeypatch, marker_file=native_marker)
    scratch_script = tmp_path / "scratch" / "make_podcast.py"
    scratch_script.parent.mkdir(parents=True, exist_ok=True)
    scratch_script.write_text(
        "from fractalpus.podcast.pipeline import render_podcast\nrender_podcast()\n",
        encoding="utf-8",
    )

    on_disk_payload = {
        "cwd": str(REPO_ROOT),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": f'python -B "{scratch_script}"'},
        },
    }
    resp_disk = pre_tool_use_dispatcher.dispatch_pre_tool_use(on_disk_payload)
    assert _is_deny(resp_disk), f"Expected on-disk AST deny, got: {resp_disk}"
    assert "fractalpus podcast" in _response_text(resp_disk).lower()

    inline_payload = {
        "cwd": str(REPO_ROOT),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": 'python -c "from fractalpus.podcast.pipeline import render_podcast"'},
        },
    }
    resp_inline = pre_tool_use_dispatcher.dispatch_pre_tool_use(inline_payload)
    assert native_marker.is_file() and len(native_marker.read_text(encoding="utf-8").splitlines()) == 2, (
        "Certified fake native binary did not execute for both Scenario 2 calls"
    )
    assert _is_deny(resp_inline), f"Expected inline python -c deny, got: {resp_inline}"
    assert "fractalpus podcast" in _response_text(resp_inline).lower()


# ---------------------------------------------------------------------------
# Scenario 3: Dynamic coverage across real organs + synthetic organ & live mtime
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("organ_import", "expected_fragment"),
    [
        ("from fractalpus.humanizer import run\n", "fractalpus "),
        ("import fractalpus.podcast\n", "fractalpus "),
        ("from fractalpus.crystallizer import crystallize\n", "fractalpus compose"),
        ("from fractalpus.jev_craft import score_item\n", "fractalpus jev-craft"),
    ],
)
def test_scenario3_dynamic_coverage_real_organs(
    organ_import: str,
    expected_fragment: str,
) -> None:
    payload = {
        "cwd": str(REPO_ROOT),
        "toolCall": {
            "name": "write_file",
            "args": {
                "file_path": "scratch/adhoc_organ_check.py",
                "content": organ_import,
            },
        },
    }
    resp = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        payload,
        repo_root=REPO_ROOT,
        ops_dir=REPO_ROOT / ".ops",
    )
    assert _is_deny(resp), f"Expected deny for {organ_import!r}, got: {resp}"
    assert expected_fragment in _response_text(resp).lower()


def test_scenario3_synthetic_organ_portal_cmd_live_mtime_invalidation(tmp_path: Path) -> None:
    synth_repo = tmp_path / "synth_repo"
    pkg_dir = synth_repo / "fractalpus"
    organ_dir = pkg_dir / "acme_quantum"
    organ_dir.mkdir(parents=True, exist_ok=True)
    (pkg_dir / "__init__.py").write_text("", encoding="utf-8")
    (organ_dir / "__init__.py").write_text("VALUE = 1\n", encoding="utf-8")
    ops_dir = synth_repo / ".ops"

    adhoc_payload = {
        "cwd": str(synth_repo),
        "toolCall": {
            "name": "write_file",
            "args": {
                "file_path": "scratch/use_acme.py",
                "content": "from fractalpus.acme_quantum import VALUE\n",
            },
        },
    }

    # Stage 1: bare organ package (__init__.py only) -> discovered dynamically & denied
    caps1 = autonomic_organ_bypass_guard.discover_capabilities(repo_root=synth_repo, ops_dir=ops_dir)
    assert caps1 is not None
    resp1 = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        adhoc_payload,
        repo_root=synth_repo,
        ops_dir=ops_dir,
    )
    assert _is_deny(resp1), f"Synthetic organ should be denied, got: {resp1}"
    assert "fractalpus compose" in _response_text(resp1).lower()

    # Stage 2: add portal json WITHOUT clearing cache -> mtime invalidation picks up portal command
    portal_dir = pkg_dir / "smartscripts" / "auto_composer_packs"
    portal_dir.mkdir(parents=True, exist_ok=True)
    portal_file = portal_dir / "acme_quantum.portal.json"
    portal_file.write_text(
        json.dumps(
            {
                "id": "acme-quantum",
                "name": "acme_quantum",
                "command": "fractalpus compose --portal acme-quantum",
                "organs": ["acme_quantum"],
            }
        ),
        encoding="utf-8",
    )
    _bump_mtime(portal_dir)

    resp2 = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        adhoc_payload,
        repo_root=synth_repo,
        ops_dir=ops_dir,
    )
    assert _is_deny(resp2), f"Synthetic organ with portal should be denied, got: {resp2}"
    assert "fractalpus compose --portal acme-quantum" in _response_text(resp2).lower()

    # Stage 3: add acme_quantum_cmd.py WITHOUT clearing cache -> mtime invalidation promotes CLI verb
    cmd_dir = pkg_dir / "commands"
    cmd_dir.mkdir(parents=True, exist_ok=True)
    (cmd_dir / "acme_quantum_cmd.py").write_text("def run(): pass\n", encoding="utf-8")
    _bump_mtime(cmd_dir)

    resp3 = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        adhoc_payload,
        repo_root=synth_repo,
        ops_dir=ops_dir,
    )
    assert _is_deny(resp3), f"Synthetic organ with cmd should be denied, got: {resp3}"
    assert "fractalpus acme-quantum" in _response_text(resp3).lower()


# ---------------------------------------------------------------------------
# Scenario 4: Raw openrouter.ai & api.typesafe.ai HTTP bypasses
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        # Ad-hoc .py writes with requests / urllib.request
        {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "file_path": "scratch/raw_or.py",
                    "content": (
                        "import requests\n"
                        "requests.post('https://openrouter.ai/api/v1/chat/completions', json={})\n"
                    ),
                },
            },
        },
        {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "file_path": "tmp/raw_jev.py",
                    "content": (
                        "import urllib.request\n"
                        "urllib.request.urlopen('https://api.typesafe.ai/v1/evaluate')\n"
                    ),
                },
            },
        },
        # Raw shell curl & Invoke-RestMethod
        {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "curl -X POST https://openrouter.ai/api/v1/chat/completions -d '{}'"},
            },
        },
        {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "Invoke-RestMethod -Uri https://api.typesafe.ai/v1/evaluate -Method Post"},
            },
        },
        # Inline python -c with requests / urllib.request
        {
            "toolCall": {
                "name": "run_command",
                "args": {
                    "CommandLine": (
                        "python -c \"import requests; "
                        "requests.post('https://openrouter.ai/api/v1/chat/completions', json={})\""
                    ),
                },
            },
        },
        {
            "toolCall": {
                "name": "run_command",
                "args": {
                    "CommandLine": (
                        "python -c \"import urllib.request; "
                        "urllib.request.urlopen('https://api.typesafe.ai/v1/evaluate')\""
                    ),
                },
            },
        },
    ],
)
def test_scenario4_raw_openrouter_and_jev_http_bypasses_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
) -> None:
    _stage_certified_s0_allow(tmp_path, monkeypatch)
    resolved_payload = json.loads(json.dumps(payload))
    tool_args = resolved_payload.get("toolCall", {}).get("args", {})
    if isinstance(tool_args, dict) and isinstance(tool_args.get("file_path"), str):
        fp = tool_args["file_path"]
        if not Path(fp).is_absolute():
            tool_args["file_path"] = str(
                tmp_path / ".gemini" / "antigravity" / "brain" / "abc" / fp
            ).replace("\\", "/")
    full_payload = {"cwd": str(REPO_ROOT), **resolved_payload}
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(full_payload)
    assert _is_deny(resp), f"Expected raw HTTP bypass deny, got: {resp}"
    text = _response_text(resp)
    for token in ("OpenRouterClient", "jev_adapter", "BudgetLedger", "fractalpus intel", "fractalpus jev-craft"):
        assert token in text, f"Expected guidance token {token!r} in: {text}"


# ---------------------------------------------------------------------------
# Scenario 5: Certified native S0 allow + smartscript_adhoc_guard post-native
# ---------------------------------------------------------------------------


def test_scenario5_smartscript_adhoc_guard_runs_after_certified_native_allow(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stage_certified_s0_allow(tmp_path, monkeypatch)
    ws = _seed_smartscripts_workspace(tmp_path / "ss_ws", skill_id="merge-closeout")

    real_eval = smartscript_adhoc_guard.evaluate_pre_tool_use
    calls: list[dict[str, Any]] = []

    def _spy(payload: dict[str, Any], *args: Any, **kwargs: Any) -> Any:
        calls.append(payload)
        return real_eval(payload, *args, **kwargs)

    monkeypatch.setattr(smartscript_adhoc_guard, "evaluate_pre_tool_use", _spy)

    adhoc_cmd = "gh pr merge 42 --squash --delete-branch; git worktree remove C:/wt/pr-42; git worktree prune"
    payload = {
        "cwd": str(ws),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": adhoc_cmd},
        },
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(payload)
    assert len(calls) == 1, f"Expected exactly 1 smartscript_adhoc_guard call post-native, got {len(calls)}"
    assert _is_deny(resp), f"Expected smartscript_adhoc_guard deny after native allow, got: {resp}"
    assert "merge-closeout" in _response_text(resp)


# ---------------------------------------------------------------------------
# Scenario 6: Legitimate tracked repo edits & harmless python -c allowed +
#             SyntaxError fallback on partial edit_file / apply_patch snippets
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "payload",
    [
        {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "file_path": "fractalpus/podcast/foo.py",
                    "content": "from fractalpus.podcast.pipeline import render_podcast\n",
                },
            },
        },
        {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "file_path": str(REPO_ROOT / "fractalpus" / "podcast" / "foo.py"),
                    "content": "from fractalpus.podcast.pipeline import render_podcast\n",
                },
            },
        },
        {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "file_path": "tests/test_bar.py",
                    "content": "from fractalpus.podcast.pipeline import render_podcast\n",
                },
            },
        },
        {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "file_path": str(REPO_ROOT / "tests" / "test_bar.py"),
                    "content": "from fractalpus.podcast.pipeline import render_podcast\n",
                },
            },
        },
        {
            "toolCall": {
                "name": "write_file",
                "args": {
                    "file_path": "hooks/foo.py",
                    "content": "import json\n",
                },
            },
        },
        {
            "toolCall": {
                "name": "edit_file",
                "args": {
                    "Path": str(REPO_ROOT / "fractalpus" / "podcast" / "foo.py"),
                    "Target": "def old():",
                    "Replacement": "from fractalpus.podcast import pipeline\ndef new(:\n",
                },
            },
        },
        {
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "python -c \"import json; print(json.dumps({'ok': True}))\""},
            },
        },
    ],
)
def test_scenario6_legitimate_tracked_edits_and_harmless_python_c_allowed(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    payload: dict[str, Any],
) -> None:
    _stage_certified_s0_allow(tmp_path, monkeypatch)
    # Isolate autonomic_organ_bypass_guard checks from the host repo's mutable
    # .ops/scope_ledgers/ and shallow CI clones (fetch-depth: 1) where
    # git merge-base origin/main HEAD is unavailable for Tier-2 PlanContractV1.
    full_payload = {
        "cwd": str(REPO_ROOT),
        "plan_contract_override": {
            "reason": (
                "test_scenario6 isolates autonomic_organ_bypass_guard "
                "from repo scope ledger and shallow git merge-base"
            ),
            "expiry": (datetime.now(timezone.utc) + timedelta(hours=1)).strftime("%Y-%m-%dT%H:%M:%SZ"),
        },
        **payload,
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(full_payload)
    assert not _is_deny(resp), f"Legitimate call was denied: {resp}"
    assert resp.get("decision") == "allow"
    assert set(resp.keys()) <= {"decision", "reason", "permissionOverrides", "overwrite"}


def test_scenario6_partial_edit_and_apply_patch_syntaxerror_fallback_on_scratch_denied(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stage_certified_s0_allow(tmp_path, monkeypatch)

    partial_edit = {
        "cwd": str(REPO_ROOT),
        "toolCall": {
            "name": "edit_file",
            "args": {
                "Path": "scratch/partial_snippet.py",
                "Target": "pass",
                "Replacement": "from fractalpus.podcast import pipeline\ndef broken(:\n",
            },
        },
    }
    resp_edit = pre_tool_use_dispatcher.dispatch_pre_tool_use(partial_edit)
    assert _is_deny(resp_edit), f"Partial scratch edit_file should be denied, got: {resp_edit}"

    partial_patch = {
        "cwd": str(REPO_ROOT),
        "toolCall": {
            "name": "apply_patch",
            "args": {
                "patch": (
                    "*** Begin Patch\n"
                    "*** Update File: scratch/partial_snippet.py\n"
                    "@@\n"
                    "+from fractalpus.podcast import pipeline\n"
                    "+def unclosed(:\n"
                    "*** End Patch\n"
                ),
            },
        },
    }
    resp_patch = pre_tool_use_dispatcher.dispatch_pre_tool_use(partial_patch)
    assert _is_deny(resp_patch), f"Partial scratch apply_patch should be denied, got: {resp_patch}"


# ---------------------------------------------------------------------------
# Scenario 7: Audited escape hatches & short reason denial
# ---------------------------------------------------------------------------


def test_scenario7_escape_hatch_file_marker_and_cli_flag_and_short_reason(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _stage_certified_s0_allow(tmp_path, monkeypatch)

    # Case A: .ops exists -> allowed + [AUTONOMIC-ORGAN-ESCAPE-LOGGED] + 1 JSONL row
    ws_with_ops = tmp_path / "ws_with_ops"
    ops_dir = ws_with_ops / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    gaps_file = ops_dir / "capability_gaps.jsonl"

    valid_content = (
        "# FRACTALPUS_RAW_ADHOC_REASON: missing batch audio mux option in CLI\n"
        "from fractalpus.podcast.pipeline import render_podcast\n"
    )
    write_payload = {
        "cwd": str(ws_with_ops),
        "toolCall": {
            "name": "write_file",
            "args": {
                "file_path": "scratch/escaped.py",
                "content": valid_content,
            },
        },
    }
    resp_write = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        write_payload,
        repo_root=REPO_ROOT,
        ops_dir=ops_dir,
    )
    assert resp_write is not None and not _is_deny(resp_write)
    assert "[AUTONOMIC-ORGAN-ESCAPE-LOGGED]" in _response_text(resp_write)
    rows = _read_jsonl(gaps_file)
    assert len(rows) == 1
    assert "missing batch audio mux option in CLI" in rows[0]["reason"]

    # Case B: on-disk python <script>.py with valid marker -> 2nd JSONL row
    script_path = ws_with_ops / "scratch" / "escaped_run.py"
    script_path.parent.mkdir(parents=True, exist_ok=True)
    script_path.write_text(valid_content, encoding="utf-8")
    run_disk_payload = {
        "cwd": str(ws_with_ops),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": f'python "{script_path}"'},
        },
    }
    resp_disk = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        run_disk_payload,
        repo_root=REPO_ROOT,
        ops_dir=ops_dir,
    )
    assert resp_disk is not None and not _is_deny(resp_disk)
    assert "[AUTONOMIC-ORGAN-ESCAPE-LOGGED]" in _response_text(resp_disk)
    assert len(_read_jsonl(gaps_file)) == 2

    # Case C: CLI flag --raw-adhoc-reason "..." -> 3rd JSONL row
    cli_flag_payload = {
        "cwd": str(ws_with_ops),
        "toolCall": {
            "name": "run_command",
            "args": {
                "CommandLine": (
                    'python -c "from fractalpus.podcast.pipeline import render_podcast" '
                    '--raw-adhoc-reason "missing batch audio mux option"'
                ),
            },
        },
    }
    resp_cli = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        cli_flag_payload,
        repo_root=REPO_ROOT,
        ops_dir=ops_dir,
    )
    assert resp_cli is not None and not _is_deny(resp_cli)
    assert "[AUTONOMIC-ORGAN-ESCAPE-LOGGED]" in _response_text(resp_cli)
    assert len(_read_jsonl(gaps_file)) == 3

    # Case D: .ops does NOT exist -> allowed, MUST NOT create .ops/
    ws_no_ops = tmp_path / "ws_no_ops"
    ws_no_ops.mkdir(parents=True, exist_ok=True)
    no_ops_payload = {
        "cwd": str(ws_no_ops),
        "toolCall": {
            "name": "write_file",
            "args": {
                "file_path": "scratch/escaped_no_ops.py",
                "content": valid_content,
            },
        },
    }
    resp_no_ops = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        no_ops_payload,
        repo_root=REPO_ROOT,
        ops_dir=ws_no_ops / ".ops",
    )
    assert resp_no_ops is not None and not _is_deny(resp_no_ops)
    assert "[AUTONOMIC-ORGAN-ESCAPE-LOGGED]" in _response_text(resp_no_ops)
    assert not (ws_no_ops / ".ops").exists(), "Escape hatch MUST NOT create .ops/ when absent"

    # Case E: short reason (< 12 chars) -> still DENIED
    for short_reason in ("too short", "tmp"):
        short_file = {
            "cwd": str(ws_with_ops),
            "toolCall": {
                "name": "write_file",
                "args": {
                    "file_path": "scratch/short_escape.py",
                    "content": (
                        f"# FRACTALPUS_RAW_ADHOC_REASON: {short_reason}\n"
                        "from fractalpus.podcast.pipeline import render_podcast\n"
                    ),
                },
            },
        }
        assert _is_deny(
            autonomic_organ_bypass_guard.evaluate_pre_tool_use(
                short_file,
                repo_root=REPO_ROOT,
                ops_dir=ops_dir,
            )
        ), f"Short file marker reason {short_reason!r} must still deny"

        short_cli = {
            "cwd": str(ws_with_ops),
            "toolCall": {
                "name": "run_command",
                "args": {
                    "CommandLine": (
                        'python -c "from fractalpus.podcast.pipeline import render_podcast" '
                        f'--raw-adhoc-reason "{short_reason}"'
                    ),
                },
            },
        }
        assert _is_deny(
            autonomic_organ_bypass_guard.evaluate_pre_tool_use(
                short_cli,
                repo_root=REPO_ROOT,
                ops_dir=ops_dir,
            )
        ), f"Short CLI flag reason {short_reason!r} must still deny"


# ---------------------------------------------------------------------------
# Scenario 8: Pure-Python fallback path runs ONCE (no double-invocation) & hygiene
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("mode", ["env", "allow_native_false"])
def test_scenario8_pure_python_fallback_single_invocation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    mode: str,
) -> None:
    if mode == "env":
        monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
        allow_native = True
    else:
        monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", raising=False)
        allow_native = False

    ws = tmp_path / f"fb_{mode}"
    ops_dir = ws / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    gaps_file = ops_dir / "capability_gaps.jsonl"

    # Deny ad-hoc organ import
    deny_organ = pre_tool_use_dispatcher.dispatch_pre_tool_use(
        {
            "cwd": str(ws),
            "level": "L3",
            "toolCall": {
                "name": "write_file",
                "args": {
                    "file_path": "scratch/fb_podcast.py",
                    "content": "from fractalpus.podcast.pipeline import render_podcast\n",
                },
            },
        },
        allow_native=allow_native,
    )
    assert _is_deny(deny_organ)
    assert set(deny_organ.keys()) <= {"decision", "reason", "permissionOverrides", "overwrite"}
    assert "fractalpus podcast" in _response_text(deny_organ).lower()

    # Deny raw HTTP bypass
    deny_http = pre_tool_use_dispatcher.dispatch_pre_tool_use(
        {
            "cwd": str(ws),
            "level": "L3",
            "toolCall": {
                "name": "run_command",
                "args": {"CommandLine": "curl https://openrouter.ai/api/v1/chat/completions"},
            },
        },
        allow_native=allow_native,
    )
    assert _is_deny(deny_http)
    assert set(deny_http.keys()) <= {"decision", "reason", "permissionOverrides", "overwrite"}
    assert "openrouterclient" in _response_text(deny_http).lower()

    # Valid escape hatch logs EXACTLY 1 JSONL row (zero double-invocation)
    allow_escape = pre_tool_use_dispatcher.dispatch_pre_tool_use(
        {
            "cwd": str(ws),
            "level": "L3",
            "toolCall": {
                "name": "write_file",
                "args": {
                    "file_path": "scratch/fb_escaped.py",
                    "content": (
                        "# FRACTALPUS_RAW_ADHOC_REASON: missing batch audio mux option in CLI\n"
                        "from fractalpus.podcast.pipeline import render_podcast\n"
                    ),
                },
            },
        },
        allow_native=allow_native,
    )
    assert not _is_deny(allow_escape)
    assert set(allow_escape.keys()) <= {"decision", "reason", "permissionOverrides", "overwrite"}
    rows = _read_jsonl(gaps_file)
    assert len(rows) == 1, f"Expected exactly 1 JSONL log line, got {len(rows)}: {rows}"


def test_scenario8_guard_and_dispatcher_lf_and_zero_fractalpus_imports() -> None:
    targets = (
        REPO_ROOT / "hooks" / "guards" / "autonomic_organ_bypass_guard.py",
        REPO_ROOT / "hooks" / "pre_tool_use_dispatcher.py",
    )
    for path in targets:
        raw = path.read_bytes()
        assert b"\r\n" not in raw, f"{path.name} must use LF line endings only"
        tree = ast.parse(raw.decode("utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Import):
                for alias in node.names:
                    assert not alias.name.startswith("fractalpus"), (
                        f"{path.name} imports forbidden module {alias.name!r}"
                    )
            elif isinstance(node, ast.ImportFrom):
                mod = node.module or ""
                assert not mod.startswith("fractalpus"), (
                    f"{path.name} imports from forbidden module {mod!r}"
                )


# ---------------------------------------------------------------------------
# Pass-1 Astra P1 Fixes: Multi-file apply_patch, Chained Commands, Fallback
# ---------------------------------------------------------------------------


def test_pass1_fix1_multifile_apply_patch_permutation_symmetry(tmp_path: Path) -> None:
    ws = tmp_path / "ws_patch"
    ops_dir = ws / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    gaps_file = ops_dir / "capability_gaps.jsonl"

    sec_escaped = (
        "*** Add File: scratch/a_escaped.py\n"
        "+# FRACTALPUS_RAW_ADHOC_REASON: missing batch audio mux option in CLI\n"
        "+from fractalpus.podcast.pipeline import render_podcast\n"
    )
    sec_unescaped = (
        "*** Add File: scratch/b_unescaped.py\n"
        "+from fractalpus.podcast.pipeline import render_podcast\n"
    )
    sec_escaped_2 = (
        "*** Add File: scratch/a2_escaped.py\n"
        "+# FRACTALPUS_RAW_ADHOC_REASON: missing batch humanizer option in CLI\n"
        "+from fractalpus.humanizer import run\n"
    )

    # A+B (escaped first, unescaped second) -> DENY with 0 JSONL rows
    patch_ab = f"*** Begin Patch\n{sec_escaped}{sec_unescaped}*** End Patch\n"
    resp_ab = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        {"cwd": str(ws), "toolCall": {"name": "apply_patch", "args": {"patch": patch_ab}}},
        repo_root=REPO_ROOT,
        ops_dir=ops_dir,
    )
    assert _is_deny(resp_ab), f"A+B multi-file patch must deny, got: {resp_ab}"
    assert _read_jsonl(gaps_file) == [], "Denied A+B patch must write 0 capability_gaps rows"

    # B+A (unescaped first, escaped second) -> DENY with 0 JSONL rows
    patch_ba = f"*** Begin Patch\n{sec_unescaped}{sec_escaped}*** End Patch\n"
    resp_ba = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        {"cwd": str(ws), "toolCall": {"name": "apply_patch", "args": {"patch": patch_ba}}},
        repo_root=REPO_ROOT,
        ops_dir=ops_dir,
    )
    assert _is_deny(resp_ba), f"B+A multi-file patch must deny, got: {resp_ba}"
    assert _read_jsonl(gaps_file) == [], "Denied B+A patch must write 0 capability_gaps rows"

    # A1+A2 (both validly escaped) -> ALLOW with both rows written
    patch_a1a2 = f"*** Begin Patch\n{sec_escaped}{sec_escaped_2}*** End Patch\n"
    resp_a1a2 = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        {"cwd": str(ws), "toolCall": {"name": "apply_patch", "args": {"patch": patch_a1a2}}},
        repo_root=REPO_ROOT,
        ops_dir=ops_dir,
    )
    assert resp_a1a2 is not None and not _is_deny(resp_a1a2), f"A1+A2 patch must allow, got: {resp_a1a2}"
    assert "[AUTONOMIC-ORGAN-ESCAPE-LOGGED]" in _response_text(resp_a1a2)
    rows = _read_jsonl(gaps_file)
    assert len(rows) == 2, f"Expected 2 escape rows for A1+A2, got {len(rows)}: {rows}"


def test_pass1_fix2_chained_command_independent_escape_evaluation(tmp_path: Path) -> None:
    ws = tmp_path / "ws_chain"
    ops_dir = ws / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    gaps_file = ops_dir / "capability_gaps.jsonl"

    script_a = ws / "scratch" / "a.py"
    script_a.parent.mkdir(parents=True, exist_ok=True)
    script_a.write_text("from fractalpus.podcast.pipeline import render_podcast\n", encoding="utf-8")

    # Seg1 escaped + Seg2 unescaped -> DENY with 0 JSONL rows
    cmd_ab = (
        f'python "{script_a}" --raw-adhoc-reason "valid missing feature reason"; '
        "curl https://openrouter.ai/api/v1/chat/completions"
    )
    resp_ab = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        {"cwd": str(ws), "toolCall": {"name": "run_command", "args": {"CommandLine": cmd_ab}}},
        repo_root=REPO_ROOT,
        ops_dir=ops_dir,
    )
    assert _is_deny(resp_ab), f"Chained A+B must deny, got: {resp_ab}"
    assert _read_jsonl(gaps_file) == [], "Denied chained A+B must write 0 capability_gaps rows"

    # Seg1 unescaped + Seg2 escaped -> DENY with 0 JSONL rows
    cmd_ba = (
        "curl https://openrouter.ai/api/v1/chat/completions; "
        f'python "{script_a}" --raw-adhoc-reason "valid missing feature reason"'
    )
    resp_ba = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        {"cwd": str(ws), "toolCall": {"name": "run_command", "args": {"CommandLine": cmd_ba}}},
        repo_root=REPO_ROOT,
        ops_dir=ops_dir,
    )
    assert _is_deny(resp_ba), f"Chained B+A must deny, got: {resp_ba}"
    assert _read_jsonl(gaps_file) == [], "Denied chained B+A must write 0 capability_gaps rows"

    # Seg1 escaped + Seg2 escaped -> ALLOW with both rows logged
    cmd_both = (
        f'python "{script_a}" --raw-adhoc-reason "valid missing feature reason"; '
        'curl https://openrouter.ai/api/v1/chat/completions --raw-adhoc-reason "valid raw http diagnostic reason"'
    )
    resp_both = autonomic_organ_bypass_guard.evaluate_pre_tool_use(
        {"cwd": str(ws), "toolCall": {"name": "run_command", "args": {"CommandLine": cmd_both}}},
        repo_root=REPO_ROOT,
        ops_dir=ops_dir,
    )
    assert resp_both is not None and not _is_deny(resp_both), f"Both-escaped chain must allow, got: {resp_both}"
    assert "[AUTONOMIC-ORGAN-ESCAPE-LOGGED]" in _response_text(resp_both)
    rows = _read_jsonl(gaps_file)
    assert len(rows) == 2, f"Expected 2 escape rows for both-escaped chain, got {len(rows)}: {rows}"


def test_pass1_fix3_pure_python_fallback_smartscript_when_enforce_topology_hook_false(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_HOOKS", "1")
    ws = _seed_smartscripts_workspace(tmp_path / "ws_topo_off", skill_id="merge-closeout")
    (ws / ".ops" / "fractalpus.json").write_text(
        json.dumps({"topology": {"enforce_topology_hook": False}}),
        encoding="utf-8",
    )

    adhoc_cmd = "gh pr merge 42 --squash --delete-branch; git worktree remove C:/wt/pr-42; git worktree prune"
    payload = {
        "cwd": str(ws),
        "toolCall": {
            "name": "run_command",
            "args": {"CommandLine": adhoc_cmd},
        },
    }
    resp = pre_tool_use_dispatcher.dispatch_pre_tool_use(payload, allow_native=False)
    assert _is_deny(resp), f"Expected smartscript_adhoc_guard deny when enforce_topology_hook=False, got: {resp}"
    assert "merge-closeout" in _response_text(resp)


def test_ephemeral_jit_smartscripts_excluded_from_discovery_and_organ_commands(tmp_path: Path) -> None:
    repo = tmp_path / "repo"
    (repo / "fractalpus" / "widget").mkdir(parents=True, exist_ok=True)
    (repo / "fractalpus" / "widget" / "__init__.py").write_text("", encoding="utf-8")
    (repo / "fractalpus" / "widget" / "engine.py").write_text("def run(): return 1\n", encoding="utf-8")

    ops_dir = repo / ".ops"
    ss_dir = ops_dir / "smartscripts"
    ss_dir.mkdir(parents=True, exist_ok=True)

    # capability_index.json with noisy unpromoted jit-* and real curated ci-unblock
    (ss_dir / "capability_index.json").write_text(
        json.dumps(
            {
                "skills": [
                    {
                        "skill_id": "jit-env-pythonpath-python-07e8557c",
                        "workflow_name": "Autonomic JIT env-pythonpath-python",
                        "description": "Compiled SmartScript mentioning widget",
                    },
                    {
                        "skill_id": "ci-unblock",
                        "description": "Curated CI unblock workflow",
                    },
                ]
            }
        ),
        encoding="utf-8",
    )

    # Individual unpromoted JIT json mentioning widget
    (ss_dir / "jit-if-git-163e7dc7.json").write_text(
        json.dumps(
            {
                "id": "jit-if-git-163e7dc7",
                "workflow_name": "Autonomic JIT if-git",
                "description": "widget noise",
            }
        ),
        encoding="utf-8",
    )

    # Individual metadata-tagged unpromoted JIT json
    (ss_dir / "auto-shell-motif.json").write_text(
        json.dumps(
            {
                "id": "auto-shell-motif",
                "origin": "autonomic_jit_distiller",
                "description": "widget noise",
            }
        ),
        encoding="utf-8",
    )

    # Explicitly promoted JIT SmartScript -> MUST be discovered
    (ss_dir / "jit-promoted-widget.json").write_text(
        json.dumps(
            {
                "id": "jit-promoted-widget",
                "promoted": True,
                "description": "Graduated widget helper",
            }
        ),
        encoding="utf-8",
    )

    # Curated SmartScript mentioning widget -> MUST be discovered
    (ss_dir / "curated-widget-flow.json").write_text(
        json.dumps(
            {
                "id": "curated-widget-flow",
                "description": "Canonical widget runner",
            }
        ),
        encoding="utf-8",
    )

    caps = autonomic_organ_bypass_guard.discover_capabilities(repo_root=repo, ops_dir=ops_dir)
    discovered = caps["smartscripts"]

    assert "jit-env-pythonpath-python-07e8557c" not in discovered
    assert "jit-if-git-163e7dc7" not in discovered
    assert "auto-shell-motif" not in discovered

    assert "ci-unblock" in discovered
    assert "curated-widget-flow" in discovered
    assert "jit-promoted-widget" in discovered

    widget_cmd = caps["organ_commands"]["widget"]
    assert "jit-env-pythonpath" not in widget_cmd
    assert "jit-if-git" not in widget_cmd
    assert "auto-shell-motif" not in widget_cmd
    assert widget_cmd in {
        "fractalpus smartscripts run curated-widget-flow",
        "fractalpus smartscripts run jit-promoted-widget",
    }

