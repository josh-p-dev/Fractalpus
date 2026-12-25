"""Focused unit tests for `hooks/session_start.py` CURRENT.md staleness, plugin sync, watches, and inbox."""
from __future__ import annotations

import importlib.util
import io
import json
import os
import subprocess
import sys
import time
from pathlib import Path
from typing import Any
from unittest import mock

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SESSION_START_PATH = REPO_ROOT / "hooks" / "session_start.py"


def _load_session_start():
    spec = importlib.util.spec_from_file_location("session_start_current_test", SESSION_START_PATH)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


def _git(repo: Path, *args: str) -> str:
    proc = subprocess.run(
        ["git", "-C", str(repo), *args],
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_minimal_ops_repo(ws: Path, *, current_md: str = "# Board\nAll good.\n") -> Path:
    ops = ws / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    canonical = str(ws.resolve())
    (ops / "MISSION.json").write_text(
        json.dumps(
            {
                "status": "active",
                "scope_repo": canonical,
                "superseded_by": "",
            }
        ),
        encoding="utf-8",
    )
    (ops / "CURRENT.md").write_text(current_md, encoding="utf-8")
    return ops


def test_parse_current_baseline_sha_comment_and_main_at() -> None:
    ss = _load_session_start()
    assert ss.parse_current_baseline_sha("<!-- fractalpus:baseline=abc1234 -->\n# Board") == "abc1234"
    assert ss.parse_current_baseline_sha("Baseline: main @ deadbeef1234\n# Board") == "deadbeef1234"
    assert ss.parse_current_baseline_sha("# Board\nNo baseline here.") is None


def test_staleness_banner_prepended_when_behind_head(tmp_path: Path) -> None:
    ss = _load_session_start()
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "base commit")
    base_sha = _git(repo, "rev-parse", "--short", "HEAD")

    # Advance 2 commits ahead of baseline
    (repo / "a.txt").write_text("one\n", encoding="utf-8")
    _git(repo, "commit", "-am", "second commit")
    (repo / "a.txt").write_text("two\n", encoding="utf-8")
    _git(repo, "commit", "-am", "third commit")

    body = f"<!-- fractalpus:baseline={base_sha} -->\n# Status\nAll good."
    banner = ss._get_current_staleness_banner(repo, body)
    assert "[STALE: 2 commits behind HEAD]" in banner
    assert "third commit" in banner
    assert "second commit" in banner


def test_staleness_banner_empty_when_at_head(tmp_path: Path) -> None:
    ss = _load_session_start()
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test User")
    (repo / "a.txt").write_text("base\n", encoding="utf-8")
    _git(repo, "add", "a.txt")
    _git(repo, "commit", "-m", "base commit")
    head_sha = _git(repo, "rev-parse", "HEAD")

    body = f"Baseline: main @ {head_sha}\n# Status\nFresh."
    assert ss._get_current_staleness_banner(repo, body) == ""


def test_truncate_current_md_no_mid_word_slice() -> None:
    ss = _load_session_start()
    body = "# Section One\nalpha beta gamma\n\n## Section Two\nunavailable word should never be sliced\n"
    truncated = ss._truncate_current_md(body, 55, "CURRENT.md")
    assert "...[truncated at 55 chars; read `CURRENT.md` directly]" in truncated
    assert "unava" not in truncated
    assert "# Section One" in truncated


def test_truncate_current_md_preserves_bottom_guardrails() -> None:
    ss = _load_session_start()
    filler = "\n".join(f"- item {i}: status nominal" for i in range(1, 40))
    guardrails = "## Guardrails\n- NEVER touch production DB directly\n- Always run unit tests"
    body = f"# Mission\n{filler}\n\n{guardrails}"
    truncated = ss._truncate_current_md(body, 320, "CURRENT.md")
    assert "...[truncated at 320 chars; read `CURRENT.md` directly]" in truncated
    assert "## Guardrails" in truncated
    assert "NEVER touch production DB directly" in truncated
    assert "Always run unit tests" in truncated


def test_auto_sync_manifest_same_version_rebuild_and_orphan_pruning(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", raising=False)
    ss = _load_session_start()

    src = tmp_path / "wheel_root"
    dst = tmp_path / "plugin_dst"
    (src / "hooks" / "nested").mkdir(parents=True)
    dst.mkdir(parents=True)

    (dst / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "1.0.0"}), encoding="utf-8")
    (src / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "1.1.0"}), encoding="utf-8")
    (src / "hooks" / "keep.py").write_text("VALUE = 1\n", encoding="utf-8")
    (src / "hooks" / "nested" / "old.py").write_text("OLD = True\n", encoding="utf-8")

    # 1. First sync writes .fractalpus-installed-files.json with tree_sha256 and files.
    msg1 = ss.auto_sync_plugin_if_needed(plugin_dir=dst, wheel_version="1.1.0", wheel_plugin_root=src)
    assert "1.0.0" in msg1 and "1.1.0" in msg1
    manifest_path = dst / ".fractalpus-installed-files.json"
    assert manifest_path.is_file()
    manifest1 = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest1["version"] == "1.1.0"
    assert isinstance(manifest1.get("tree_sha256"), str) and len(manifest1["tree_sha256"]) == 64
    assert "hooks/keep.py" in manifest1["files"]
    assert "hooks/nested/old.py" in manifest1["files"]

    # 2. Same-version rebuild (changed content, same SemVer) re-syncs automatically.
    (src / "hooks" / "keep.py").write_text("VALUE = 2\n", encoding="utf-8")
    # 3. Remove orphan file from source payload; it must be unlinked and empty parent pruned.
    (src / "hooks" / "nested" / "old.py").unlink()
    (src / "hooks" / "nested").rmdir()

    msg2 = ss.auto_sync_plugin_if_needed(plugin_dir=dst, wheel_version="1.1.0", wheel_plugin_root=src)
    assert "1.1.0" in msg2
    assert (dst / "hooks" / "keep.py").read_text(encoding="utf-8") == "VALUE = 2\n"
    assert not (dst / "hooks" / "nested" / "old.py").exists()
    assert not (dst / "hooks" / "nested").exists()

    manifest2 = json.loads(manifest_path.read_text(encoding="utf-8"))
    assert manifest2["tree_sha256"] != manifest1["tree_sha256"]
    assert "hooks/keep.py" in manifest2["files"]
    assert "hooks/nested/old.py" not in manifest2["files"]


def test_auto_sync_fast_noop_when_version_and_hash_match(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.delenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", raising=False)
    ss = _load_session_start()

    src = tmp_path / "wheel_root"
    dst = tmp_path / "plugin_dst"
    (src / "hooks").mkdir(parents=True)
    dst.mkdir(parents=True)

    (dst / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "1.0.0"}), encoding="utf-8")
    (src / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "1.0.1"}), encoding="utf-8")
    (src / "hooks" / "a.py").write_text("X = 1\n", encoding="utf-8")

    # Initial sync to populate manifest.
    assert ss.auto_sync_plugin_if_needed(plugin_dir=dst, wheel_version="1.0.1", wheel_plugin_root=src) != ""
    target_file = dst / "hooks" / "a.py"
    mtime_before = target_file.stat().st_mtime_ns

    t0 = time.perf_counter()
    result = ss.auto_sync_plugin_if_needed(plugin_dir=dst, wheel_version="1.0.1", wheel_plugin_root=src)
    elapsed_ms = (time.perf_counter() - t0) * 1000.0

    assert result == ""
    if os.environ.get("FRACTALPUS_RUN_BENCHMARKS") == "1":
        assert elapsed_ms < 200.0
    assert target_file.stat().st_mtime_ns == mtime_before


@pytest.mark.parametrize("git_kind", ["dir", "file"])
def test_auto_sync_git_checkout_emits_drift_warning_without_mutation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, git_kind: str
) -> None:
    monkeypatch.delenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", raising=False)
    ss = _load_session_start()

    src = tmp_path / "wheel_root"
    dst = tmp_path / "plugin_dst"
    src.mkdir(parents=True)
    dst.mkdir(parents=True)

    if git_kind == "dir":
        (dst / ".git").mkdir()
    else:
        (dst / ".git").write_text("gitdir: ../.git/worktrees/test\n", encoding="utf-8")

    (dst / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "1.0.0"}), encoding="utf-8")
    (src / "plugin.json").write_text(json.dumps({"name": "fractalpus", "version": "2.0.0"}), encoding="utf-8")
    (src / "marker.txt").write_text("should-not-copy\n", encoding="utf-8")

    warning = ss.auto_sync_plugin_if_needed(plugin_dir=dst, wheel_version="2.0.0", wheel_plugin_root=src)
    assert warning != ""
    assert "DRIFT" in warning.upper()
    assert "1.0.0" in warning and "2.0.0" in warning
    assert not (dst / "marker.txt").exists()
    assert not (dst / ".auto_sync.lock").exists()
    assert json.loads((dst / "plugin.json").read_text(encoding="utf-8"))["version"] == "1.0.0"


def test_restore_persisted_watches_contract_and_dict_formats(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", "1")
    ss = _load_session_start()

    ws = tmp_path / "ws"
    ops = _init_minimal_ops_repo(ws)
    watches_path = ops / "bus_watches.json"

    # Case 1: {"watches": {"w1": {...}}} (dict-of-dicts)
    watches_path.write_text(
        json.dumps({"watches": {"w1": {"conversation_id": "abc", "status": "active"}}}),
        encoding="utf-8",
    )

    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    class _FakeSupervisor:
        @staticmethod
        def restore_persisted_watches(*args: Any, **kwargs: Any) -> int:
            calls.append((args, kwargs))
            return 0

    monkeypatch.setattr(ss, "_load_script_module", lambda name: _FakeSupervisor() if name == "org_bus_supervisor" else None)

    resp1 = ss.build_session_injection({"cwd": str(ws)})
    text1 = resp1["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[ACTIVE BUS WATCHES]" in text1
    assert "abc" in text1
    assert calls, "restore_persisted_watches should have been called"
    _, kwargs = calls[-1]
    assert kwargs.get("watches_path") == watches_path
    assert kwargs.get("watches_path") != ws
    assert kwargs.get("repo_root") == ws.resolve()

    # Case 2: {"w1": {"conversation_id": "xyz", "status": "active"}} (top-level dict-of-dicts)
    watches_path.write_text(
        json.dumps({"w1": {"conversation_id": "xyz", "status": "active"}}),
        encoding="utf-8",
    )
    resp2 = ss.build_session_injection({"cwd": str(ws)})
    text2 = resp2["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "[ACTIVE BUS WATCHES]" in text2
    assert "xyz" in text2


def test_bom_prefixed_stdin_json_emits_valid_json(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", "1")
    ss = _load_session_start()

    ws = tmp_path / "ws"
    _init_minimal_ops_repo(ws)

    raw_payload = ("\ufeff" + json.dumps({"cwd": str(ws)})).encode("utf-8")
    fake_stdin = io.TextIOWrapper(io.BytesIO(raw_payload), encoding="utf-8")
    fake_stdout = io.StringIO()

    with mock.patch.object(sys, "stdin", fake_stdin), mock.patch.object(sys, "stdout", fake_stdout):
        rc = ss.main()

    assert rc in (0, None)
    parsed = json.loads(fake_stdout.getvalue())
    assert "injectSteps" in parsed


def test_safe_cid_prevents_path_traversal_outside_bus_inbox(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", "1")
    ss = _load_session_start()

    ws = tmp_path / "ws"
    ops = _init_minimal_ops_repo(ws)
    (ops / "bus_inbox").mkdir(parents=True, exist_ok=True)
    # Place a decoy JSON file outside bus_inbox that traversal "../../evil" would try to reach.
    evil_target = tmp_path / "evil.json"
    evil_target.write_text(
        json.dumps(
            {
                "messages": [
                    {
                        "id": "evil-1",
                        "status": "queued",
                        "from": "attacker",
                        "body": "SHOULD_NOT_LEAK",
                    }
                ]
            }
        ),
        encoding="utf-8",
    )

    resp = ss.build_session_injection({"cwd": str(ws), "conversationId": "../../evil"})
    text = json.dumps(resp)
    assert "SHOULD_NOT_LEAK" not in text
    assert json.loads(evil_target.read_text(encoding="utf-8"))["messages"][0]["status"] == "queued"


def test_deferred_inbox_delivered_only_after_stdout_flush(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("FRACTALPUS_NO_AUTO_PLUGIN_SYNC", "1")
    ss = _load_session_start()

    ws = tmp_path / "ws"
    ops = _init_minimal_ops_repo(ws)
    inbox_dir = ops / "bus_inbox"
    inbox_dir.mkdir(parents=True, exist_ok=True)
    inbox_file = inbox_dir / "conv123_msg-1.json"
    inbox_file.write_text(
        json.dumps(
            {
                "message_id": "msg-1",
                "status": "queued",
                "from": "l2",
                "body": "hello world",
            }
        ),
        encoding="utf-8",
    )

    # 1. If stdout.write fails, durable inbox JSON must remain "queued".
    raw_payload = json.dumps({"cwd": str(ws), "conversationId": "conv123"}).encode("utf-8")

    class _FailingStdout:
        def write(self, _data: str) -> int:
            raise OSError("broken pipe")

        def flush(self) -> None:
            pass

    with (
        mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw_payload), encoding="utf-8")),
        mock.patch.object(sys, "stdout", _FailingStdout()),
    ):
        with pytest.raises(OSError, match="broken pipe"):
            ss.main()

    after_fail = json.loads(inbox_file.read_text(encoding="utf-8"))
    assert after_fail["status"] == "queued"

    # 2. When stdout.write + flush succeed, durable inbox JSON transitions to "delivered".
    good_stdout = io.StringIO()
    with (
        mock.patch.object(sys, "stdin", io.TextIOWrapper(io.BytesIO(raw_payload), encoding="utf-8")),
        mock.patch.object(sys, "stdout", good_stdout),
    ):
        rc = ss.main()

    assert rc in (0, None)
    assert "hello world" in good_stdout.getvalue()
    after_ok = json.loads(inbox_file.read_text(encoding="utf-8"))
    assert after_ok["status"] == "delivered"
