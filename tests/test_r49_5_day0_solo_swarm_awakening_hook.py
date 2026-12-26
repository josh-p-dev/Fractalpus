"""Subprocess and lock contention tests for the R49.5 Stop/SessionEnd hook."""
from __future__ import annotations

from contextlib import ExitStack
import json
import os
from pathlib import Path
import subprocess
import sys
import time
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
HOOK_PATH = REPO_ROOT / "hooks" / "session_end_octopus_hook.py"


def _make_clean_env(extra: dict[str, str] | None = None) -> dict[str, str]:
    env = os.environ.copy()
    env["PYTHONPATH"] = ""
    env.pop("FRACTALPUS_OPS_DIR", None)
    env.pop("FRACTALPUS_STOP_HOOK_BUDGET_MS", None)
    if extra:
        env.update(extra)
    return env


def _run_hook(
    raw_input: str | bytes,
    *,
    cwd: Path,
    extra_env: dict[str, str] | None = None,
) -> subprocess.CompletedProcess[bytes]:
    stdin_bytes = raw_input.encode("utf-8") if isinstance(raw_input, str) else raw_input
    return subprocess.run(
        [sys.executable, str(HOOK_PATH)],
        input=stdin_bytes,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        cwd=str(cwd),
        env=_make_clean_env(extra_env),
        timeout=3,  # Includes interpreter startup. Time the hook itself externally below.
        check=False,
    )


def _assert_clean_json_exit(proc: subprocess.CompletedProcess[bytes]) -> dict[str, Any]:
    stderr_text = proc.stderr.decode("utf-8", errors="replace")
    stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
    assert proc.returncode == 0, f"Expected exit 0, got {proc.returncode}; stderr={stderr_text!r}"
    assert "Traceback (most recent call last)" not in stderr_text, f"Unexpected traceback: {stderr_text!r}"
    assert stdout_text, f"Expected JSON stdout, got empty; stderr={stderr_text!r}"
    data = json.loads(stdout_text)
    assert isinstance(data, dict), f"Expected JSON object, got {type(data)}"
    return data


def _read_jsonl(path: Path) -> list[dict[str, Any]]:
    if not path.is_file():
        return []
    entries: list[dict[str, Any]] = []
    for line in path.read_text(encoding="utf-8").splitlines():
        line = line.strip()
        if not line:
            continue
        parsed = json.loads(line)
        assert isinstance(parsed, dict)
        entries.append(parsed)
    return entries


def _init_ops(repo_dir: Path, fractalpus_cfg: dict[str, Any] | None = None) -> Path:
    ops_dir = repo_dir / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    if fractalpus_cfg is not None:
        (ops_dir / "fractalpus.json").write_text(
            json.dumps(fractalpus_cfg, indent=2) + "\n",
            encoding="utf-8",
        )
    return ops_dir


def _antigravity_payload(
    repo_dir: Path,
    *,
    commands: list[str] | None = None,
    errors: list[dict[str, Any] | str] | None = None,
    event_name: str = "Stop",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "conversationId": "conv-r49-5-test",
        "workspacePaths": [str(repo_dir)],
        "hook_event_name": event_name,
        "terminationBehavior": "allow",
    }
    if commands is not None:
        payload["commands"] = commands
    if errors is not None:
        payload["errors"] = errors
    return payload


def _claude_code_payload(
    repo_dir: Path,
    *,
    commands: list[str] | None = None,
    errors: list[dict[str, Any] | str] | None = None,
    event_name: str = "Stop",
) -> dict[str, Any]:
    payload: dict[str, Any] = {
        "claude_code_version": "1.0.0",
        "session_id": "sess-r49-5-test",
        "permission_mode": "default",
        "hook_event_name": event_name,
        "cwd": str(repo_dir),
    }
    if commands is not None:
        payload["commands"] = commands
    if errors is not None:
        payload["errors"] = errors
    return payload


def test_hook_script_exists() -> None:
    assert HOOK_PATH.is_file(), f"Missing hook script: {HOOK_PATH}"


def test_silent_noop_without_ops_and_does_not_create_ops(tmp_path: Path) -> None:
    parent_ops = _init_ops(tmp_path)
    repo = tmp_path / "uninitialized"
    (repo / ".git").mkdir(parents=True)
    for payload in (
        _antigravity_payload(repo, commands=["pytest -q", "pytest -q"]),
        _claude_code_payload(repo, commands=["git status", "git status"]),
    ):
        proc = _run_hook(json.dumps(payload), cwd=repo)
        data = _assert_clean_json_exit(proc)
        assert data == {}, f"Expected silent {{}} on uninitialized repo, got {data!r}"
        assert not (repo / ".ops").exists(), "Hook MUST NOT create .ops/ on uninitialized repo"
    assert not list(parent_ops.iterdir())


@pytest.mark.parametrize(
    "raw_input",
    [
        b"",
        b"   \n\t  ",
        b"{not valid json",
        b"\xef\xbb\xbf",
        b"\xef\xbb\xbf{broken",
        b"[]",
        b"null",
        json.dumps({"hook_event_name": "Stop", "args": None}).encode("utf-8"),
        ("\ufeff" + json.dumps({"hook_event_name": "Stop", "args": None, "toolCall": None})).encode("utf-8"),
    ],
)
def test_resilience_malformed_empty_bom_null_args(tmp_path: Path, raw_input: bytes) -> None:
    _init_ops(tmp_path)
    proc = _run_hook(raw_input, cwd=tmp_path)
    data = _assert_clean_json_exit(proc)
    assert isinstance(data, dict)
    if "elapsed_ms" in data:
        assert isinstance(data["elapsed_ms"], (int, float)) and float(data["elapsed_ms"]) >= 0.0


def test_utf8_bom_valid_payload_antigravity_and_budget(tmp_path: Path) -> None:
    _init_ops(tmp_path)
    payload = _antigravity_payload(tmp_path, commands=["pytest -q", "pytest -q"])
    bom_bytes = b"\xef\xbb\xbf" + json.dumps(payload).encode("utf-8")
    proc = _run_hook(bom_bytes, cwd=tmp_path)
    data = _assert_clean_json_exit(proc)
    assert data.get("decision") == "allow"
    assert data.get("organ") == "session_end_octopus_hook"
    assert isinstance(data.get("elapsed_ms"), (int, float))
    assert float(data["elapsed_ms"]) < 150.0, f"Budget exceeded: {data['elapsed_ms']}ms"


@pytest.fixture
def hook_module(monkeypatch: pytest.MonkeyPatch) -> ModuleType:
    monkeypatch.delenv("FRACTALPUS_OPS_DIR", raising=False)
    monkeypatch.delenv("FRACTALPUS_STOP_HOOK_BUDGET_MS", raising=False)
    monkeypatch.syspath_prepend(str(HOOK_PATH.parent))
    import session_end_octopus_hook

    return session_end_octopus_hook


def test_contended_journals_fail_open_without_unlocked_writes(tmp_path: Path, hook_module: ModuleType) -> None:
    ops = _init_ops(tmp_path)
    payload = _antigravity_payload(tmp_path, commands=["git status"] * 2, errors=["failed"])
    journals = ("octopus_promotions", "graveyard", "pheromones", "capability_ledger")
    with ExitStack() as locks:
        for name in journals:
            lock_path = ops / f".{name}.jsonl.lock"
            locks.enter_context(hook_module._fallback_file_lock(lock_path))
        with pytest.raises(TimeoutError):
            with hook_module._fallback_file_lock(lock_path, timeout_s=0):
                pytest.fail("Contended lock yielded without ownership")

        start = time.perf_counter()
        result = hook_module.run_stop_hook(payload)
        wall_ms = (time.perf_counter() - start) * 1000

    assert result["decision"] == "allow"
    assert wall_ms < 150
    assert result["elapsed_ms"] == pytest.approx(wall_ms, abs=5)
    assert result["effective"] == 0
    assert not list(ops.glob("*.jsonl"))
    assert not (ops / "smartscripts").exists()
    assert not (ops / "memory_rollup.json").exists()


def test_busy_pending_queue_preserves_recorded_promotions(tmp_path: Path, hook_module: ModuleType) -> None:
    ops = _init_ops(tmp_path)
    payload = _antigravity_payload(tmp_path, commands=["git status", "git push"] * 2)
    with hook_module._fallback_file_lock(ops / ".octopus_pending_tier_b.jsonl.lock"):
        result = hook_module.run_stop_hook(payload)
    assert result["tier_a_promoted"] == len(_read_jsonl(ops / "octopus_promotions.jsonl")) == 1
    assert result["tier_b_queued"] == 0
    assert not (ops / "octopus_pending_tier_b.jsonl").exists()


def test_expired_budget_skips_ledger(tmp_path: Path, hook_module: ModuleType) -> None:
    ops = _init_ops(tmp_path)
    result = hook_module.run_stop_hook(_claude_code_payload(tmp_path), budget_ms=0.001)
    assert result["decision"] == "allow"
    assert result["budget_exceeded"] is True
    assert not (ops / "capability_ledger.jsonl").exists()


def test_elapsed_includes_ledger_write(
    tmp_path: Path, hook_module: ModuleType, monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops = _init_ops(tmp_path)
    real_open = Path.open

    def delayed_open(self: Path, mode: str = "r", *args: Any, **kwargs: Any) -> Any:
        if self.name == "capability_ledger.jsonl" and "a" in mode:
            time.sleep(0.020)
        return real_open(self, mode, *args, **kwargs)

    monkeypatch.setattr(Path, "open", delayed_open)
    start = time.perf_counter()
    result = hook_module.run_stop_hook(_claude_code_payload(tmp_path))
    wall_ms = (time.perf_counter() - start) * 1000
    ledger_entries = _read_jsonl(ops / "capability_ledger.jsonl")
    assert ledger_entries
    assert 20 <= result["elapsed_ms"] < 150
    assert result["elapsed_ms"] >= ledger_entries[-1]["latency_ms"]
    assert result["elapsed_ms"] == pytest.approx(wall_ms, abs=5)


def test_tier_a_repeated_safe_commands_auto_promote_and_deduplicate(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)
    payload = _antigravity_payload(
        tmp_path,
        commands=["pytest -q", "git status", "pytest -q", "git status"],
    )
    proc1 = _run_hook(json.dumps(payload), cwd=tmp_path)
    data1 = _assert_clean_json_exit(proc1)
    assert isinstance(data1.get("elapsed_ms"), (int, float)) and float(data1["elapsed_ms"]) >= 0.0
    assert int(data1.get("effective", 0)) > 0

    smartscripts_dir = ops_dir / "smartscripts"
    assert smartscripts_dir.is_dir(), "Expected .ops/smartscripts/ to be created"
    smartscript_files = list(smartscripts_dir.glob("*.json"))
    assert len(smartscript_files) >= 2, f"Expected >=2 promoted smartscripts, found {smartscript_files}"
    for script in smartscript_files:
        assert json.loads(script.read_text(encoding="utf-8"))["shadow_verified"] is False

    promotions_path = ops_dir / "octopus_promotions.jsonl"
    promotions_1 = _read_jsonl(promotions_path)
    assert len(promotions_1) >= 2, f"Expected >=2 promotion receipts, got {promotions_1}"
    promoted_patterns = {str(item.get("pattern", "")) for item in promotions_1}
    assert any("pytest" in p for p in promoted_patterns), f"Missing pytest promotion in {promotions_1}"
    assert any("git status" in p for p in promoted_patterns), f"Missing git status promotion in {promotions_1}"
    for rec in promotions_1:
        assert rec.get("tier") == "A"
        assert rec.get("status") == "promoted"
        rollback = rec.get("rollback")
        assert isinstance(rollback, dict), f"Missing rollback metadata: {rec}"
        assert rollback.get("action") == "delete_file"
        assert rollback.get("path")
        assert Path(str(rec.get("smartscript_path", ""))).is_file()

    # Re-run with same payload: must be idempotent / deduplicated.
    proc2 = _run_hook(json.dumps(payload), cwd=tmp_path)
    data2 = _assert_clean_json_exit(proc2)
    assert isinstance(data2.get("elapsed_ms"), (int, float)) and float(data2["elapsed_ms"]) >= 0.0
    promotions_2 = _read_jsonl(promotions_path)
    assert len(promotions_2) == len(promotions_1), (
        f"Expected deduplicated promotion receipts on re-run: before={len(promotions_1)}, after={len(promotions_2)}"
    )
    smartscript_files_2 = list(smartscripts_dir.glob("*.json"))
    assert len(smartscript_files_2) == len(smartscript_files)


def test_tier_b_destructive_network_credential_fail_closed_no_autopromote(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)
    secret_tok = "ghp_" + "ABCDEFGHIJKLMNOPQRSTUVWX123456"
    tier_b_cmds = [
        "rm -rf build",
        "rm -rf build",
        "git push origin main",
        "git push origin main",
        "curl https://example.com",
        "curl https://example.com",
        f"curl -H 'Authorization: Bearer {secret_tok}' https://api.example.com",
        f"curl -H 'Authorization: Bearer {secret_tok}' https://api.example.com",
    ]
    payload = _claude_code_payload(tmp_path, commands=tier_b_cmds, event_name="Stop")
    proc = _run_hook(json.dumps(payload), cwd=tmp_path)
    data = _assert_clean_json_exit(proc)
    assert isinstance(data.get("elapsed_ms"), (int, float)) and float(data["elapsed_ms"]) >= 0.0

    # Tier-B must NOT auto-promote to .ops/smartscripts/
    smartscripts_dir = ops_dir / "smartscripts"
    if smartscripts_dir.exists():
        assert list(smartscripts_dir.glob("*.json")) == [], (
            f"Tier-B commands must NOT auto-promote: {list(smartscripts_dir.glob('*.json'))}"
        )

    pending_path = ops_dir / "octopus_pending_tier_b.jsonl"
    pending = _read_jsonl(pending_path)
    assert len(pending) >= 3, f"Expected >=3 fail-closed Tier-B queue entries, got {pending}"
    raw_pending_text = pending_path.read_text(encoding="utf-8")
    assert secret_tok not in raw_pending_text, "Raw secret token leaked into octopus_pending_tier_b.jsonl"
    for rec in pending:
        assert rec.get("status") == "pending_human_confirm"
        assert rec.get("tier") == "B"
        assert rec.get("reason")
        assert rec.get("ts_utc")


def test_graveyard_secret_redaction_and_deduplication(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)
    gh_secret = "ghp_" + "99887766554433221100AABBCCDDEEFF"
    sk_secret = "sk-" + "proj-" + "TestSecretKeyValue1234567890"
    bearer_secret = "eyJhbGciOiJIUzI1NiIsInR5cCI6IkpXVCJ9.payload.sig"
    errors = [
        f"Auth failed with token={gh_secret}",
        f"OpenAI error using {sk_secret}",
        f"HTTP 401 Authorization: Bearer {bearer_secret}",
        f"Auth failed with token={gh_secret}",  # duplicate
    ]
    payload = _antigravity_payload(tmp_path, errors=errors, event_name="Stop")
    proc1 = _run_hook(json.dumps(payload), cwd=tmp_path)
    data1 = _assert_clean_json_exit(proc1)
    assert isinstance(data1.get("elapsed_ms"), (int, float)) and float(data1["elapsed_ms"]) >= 0.0

    graveyard_path = ops_dir / "graveyard.jsonl"
    assert graveyard_path.is_file(), "Expected .ops/graveyard.jsonl to be written"
    raw_graveyard = graveyard_path.read_text(encoding="utf-8")
    assert gh_secret not in raw_graveyard, "Raw ghp_ token leaked into graveyard.jsonl"
    assert sk_secret not in raw_graveyard, "Raw sk- token leaked into graveyard.jsonl"
    assert bearer_secret not in raw_graveyard, "Raw Bearer token leaked into graveyard.jsonl"

    entries1 = _read_jsonl(graveyard_path)
    assert len(entries1) == 3, f"Expected 3 deduplicated graveyard entries, got {len(entries1)}: {entries1}"

    # Re-run with identical errors: must remain deduplicated.
    proc2 = _run_hook(json.dumps(payload), cwd=tmp_path)
    _assert_clean_json_exit(proc2)
    entries2 = _read_jsonl(graveyard_path)
    assert len(entries2) == len(entries1), (
        f"Expected deduplicated graveyard on re-run: before={len(entries1)}, after={len(entries2)}"
    )


def test_capability_ledger_recorded_for_both_harnesses(tmp_path: Path) -> None:
    ops_dir = _init_ops(tmp_path)
    ag_payload = _antigravity_payload(
        tmp_path,
        commands=["pytest -q", "pytest -q"],
        event_name="Stop",
    )
    cc_payload = _claude_code_payload(
        tmp_path,
        commands=["git diff", "git diff"],
        event_name="SessionEnd",
    )
    for payload in (ag_payload, cc_payload):
        proc = _run_hook(json.dumps(payload), cwd=tmp_path)
        data = _assert_clean_json_exit(proc)
        assert isinstance(data.get("elapsed_ms"), (int, float)) and float(data["elapsed_ms"]) >= 0.0

    ledger_entries = _read_jsonl(ops_dir / "capability_ledger.jsonl")
    assert len(ledger_entries) >= 2, f"Expected >=2 ledger entries, got {ledger_entries}"
    seen_events: set[str] = set()
    for entry in ledger_entries:
        assert entry.get("organ") == "session_end_octopus_hook"
        assert int(entry.get("invoked", 0)) >= 1
        assert int(entry.get("effective", 0)) > 0
        assert isinstance(entry.get("latency_ms"), (int, float))
        assert float(entry["latency_ms"]) >= 0.0
        assert entry.get("event_type")
        seen_events.add(str(entry["event_type"]))
    assert "Stop" in seen_events
    assert "SessionEnd" in seen_events


@pytest.mark.parametrize(
    "federation_cfg",
    [
        None,
        {},
        {"federation": {"enabled": False, "consent_state": "denied"}},
        {"federation": {"enabled": True, "consent_state": "pending"}},
        {"federation": {"enabled": False, "consent_state": "granted"}},
    ],
)
def test_local_bi_temporal_rollup_and_federation_consent_rail(
    tmp_path: Path,
    federation_cfg: dict[str, Any] | None,
) -> None:
    ops_dir = _init_ops(tmp_path, fractalpus_cfg=federation_cfg)
    payload = _claude_code_payload(
        tmp_path,
        commands=["pytest -q", "pytest -q"],
        errors=["Transient test failure"],
        event_name="Stop",
    )
    proc = _run_hook(json.dumps(payload), cwd=tmp_path)
    data = _assert_clean_json_exit(proc)
    assert isinstance(data.get("elapsed_ms"), (int, float)) and float(data["elapsed_ms"]) >= 0.0
    assert data.get("local_only") is True
    assert data.get("federation_emitted") is False

    rollup_path = ops_dir / "memory_rollup.json"
    assert rollup_path.is_file(), "Expected .ops/memory_rollup.json"
    rollup = json.loads(rollup_path.read_text(encoding="utf-8"))
    for field in ("valid_from_utc", "observed_at_utc", "updated_at_utc"):
        assert rollup.get(field), f"Missing bi-temporal field {field} in {rollup}"
    assert rollup.get("local_only") is True
    assert rollup.get("federation_emitted") is False

    pheromones_path = ops_dir / "pheromones.jsonl"
    assert pheromones_path.is_file(), "Expected .ops/pheromones.jsonl"
    pheromones = _read_jsonl(pheromones_path)
    assert len(pheromones) >= 1, "Expected at least one local pheromone entry"

    # Zero cross-project federation artifacts emitted when consent is not granted/enabled.
    for forbidden in ("federation_outbox.jsonl", "federation_events.jsonl", "federation_export.json"):
        assert not (ops_dir / forbidden).exists(), f"Unexpected federation artifact {forbidden}"
