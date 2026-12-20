"""Offline pytest suite for Wave 12.4 atomic org_bus dispatch, unified globs,
polyglot cache env, and safe gh_board defaults.

Purely local/offline: monkeypatched RPCs, tmp_path registries/manifests,
zero live network or GitHub CLI calls.
"""
from __future__ import annotations

import argparse
import json
import sys
import threading
import time
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCRIPTS_DIR = REPO_ROOT / "scripts"
if str(SCRIPTS_DIR) not in sys.path:
    sys.path.insert(0, str(SCRIPTS_DIR))

import gh_board  # noqa: E402
import org_bus  # noqa: E402
import pcp_engine  # noqa: E402


# ---------------------------------------------------------------------------
# Shared fixtures & helpers
# ---------------------------------------------------------------------------


@pytest.fixture(autouse=True)
def _isolate_env(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Keep tests isolated from machine-local configs and ambient env vars."""
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(tmp_path / "no_user_cfg.json"))
    monkeypatch.setenv("FRACTALPUS_ROOT", str(tmp_path))
    monkeypatch.setenv("PLUGIN_ROOT", str(REPO_ROOT))
    monkeypatch.delenv("ANTIGRAVITY_CONVERSATION_ID", raising=False)
    monkeypatch.delenv("ANTIGRAVITY_PROJECT_ID", raising=False)


def _patch_launch_side_effects(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    """Stub non-RPC side effects (model routing, GH binding, PCP card minting)."""
    monkeypatch.setattr(org_bus, "resolve_project_id", lambda explicit="", **kw: explicit or "proj-test")
    monkeypatch.setattr(org_bus, "route_model_for_role", lambda *a, **kw: "test-model-low")
    monkeypatch.setattr(org_bus, "_enforce_gh_issue_binding", lambda **kw: None)
    monkeypatch.setattr(org_bus, "_enforce_peer_swarm_fairness", lambda **kw: None)
    monkeypatch.setattr(org_bus, "format_scars_for_launch", lambda *a, **kw: "")

    def _fake_mint_shift_card(**kw: Any) -> tuple[dict[str, Any], list[Path]]:
        out = Path(kw["output_card"])
        out.parent.mkdir(parents=True, exist_ok=True)
        card = {
            "conversation_id": kw["conversation_id"],
            "slot": kw["slot"],
            "level": kw["level"],
            "role": kw["role"],
        }
        out.write_text(json.dumps(card), encoding="utf-8")
        return card, [out]

    monkeypatch.setattr(pcp_engine, "mint_shift_card", _fake_mint_shift_card)
    monkeypatch.setattr(
        org_bus,
        "_index_shift_card_to_central_dir",
        lambda card_obj, written_cards, **kw: list(written_cards),
    )
    monkeypatch.setattr(org_bus, "_patch_written_shift_cards", lambda *a, **kw: None)


def _make_launch_one_args(
    tmp_path: Path,
    *,
    slot: str,
    reg_path: Path,
    owned_globs: list[str] | None = None,
    issue: str = "",
    epic: str = "",
    no_gh_issue: bool = False,
    allow_glob_overlap: bool = False,
    level: str = "L2",
    role: str = "builder",
) -> argparse.Namespace:
    brief = tmp_path / f"{slot}_brief.md"
    brief.write_text(f"# Brief for {slot}\n", encoding="utf-8")
    out_dir = tmp_path / "out" / slot
    out_dir.mkdir(parents=True, exist_ok=True)
    return argparse.Namespace(
        slot=slot,
        title=f"Test {slot}",
        model="",
        tags="test",
        brief_file=str(brief),
        output_dir=str(out_dir),
        registry_json=str(reg_path),
        project_id="proj-test",
        level=level,
        role=role,
        parent_cid="",
        child_manifest="",
        handoff_file="",
        epic=epic,
        issue=issue,
        parent_issue="",
        pcp_pin=[],
        custom_layer=[],
        repo_root=str(tmp_path),
        shifts_dir=str(tmp_path / "shifts"),
        owned_glob=list(owned_globs or []),
        allow_glob_overlap=allow_glob_overlap,
        auto_role_layer=False,
        sniper=False,
        sniper_file=[],
        allow_l0_model=False,
        no_gh_issue=no_gh_issue,
        allow_peer_takeover=False,
    )


def _make_batch_manifest(
    tmp_path: Path,
    conversations: list[dict[str, Any]],
    *,
    name: str = "manifest.json",
) -> Path:
    prepared: list[dict[str, Any]] = []
    for entry in conversations:
        item = dict(entry)
        slot = item["slot"]
        brief = tmp_path / f"{slot}_brief.md"
        brief.write_text(f"# Brief for {slot}\n", encoding="utf-8")
        out_dir = tmp_path / "batch_out" / slot
        out_dir.mkdir(parents=True, exist_ok=True)
        item.setdefault("title", f"Batch {slot}")
        item.setdefault("brief_path", str(brief))
        item.setdefault("output_dir", str(out_dir))
        item.setdefault("level", "L2")
        item.setdefault("role", "builder")
        item.setdefault("no_gh_issue", True)
        prepared.append(item)
    spec = tmp_path / name
    spec.write_text(
        json.dumps({"project_id": "proj-test", "conversations": prepared}, indent=2),
        encoding="utf-8",
    )
    return spec


def _make_batch_args(
    tmp_path: Path,
    manifest_path: Path,
    *,
    slot: str = "",
    force_relaunch: bool = False,
    allow_glob_overlap: bool = False,
    no_gh_issue: bool = True,
    strict_topology: bool = False,
) -> argparse.Namespace:
    return argparse.Namespace(
        manifest=str(manifest_path),
        slot=slot,
        project_id="proj-test",
        repo_root=str(tmp_path),
        shifts_dir=str(tmp_path / "shifts"),
        parent_cid="",
        force_relaunch=force_relaunch,
        no_gh_issue=no_gh_issue,
        allow_peer_takeover=False,
        allow_glob_overlap=allow_glob_overlap,
        strict_topology=strict_topology,
    )


def _read_registry(path: Path) -> dict[str, Any]:
    return json.loads(path.read_text(encoding="utf-8"))


# ---------------------------------------------------------------------------
# 1. Unified Glob Engine parity & delegation
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("pat_a", "pat_b", "expected"),
    [
        ("src/**/*.ts", "src/**/*.py", False),
        ("src/**/a.js", "src/**/b.js", False),
        ("src/**/*.ts", "src/components/Button.ts", True),
        ("scripts/org_bus*.py", "scripts/org_bus_supervisor.py", True),
    ],
)
def test_globs_may_overlap_parity(pat_a: str, pat_b: str, expected: bool) -> None:
    gb_res = gh_board.globs_may_overlap(pat_a, pat_b)
    ob_res = org_bus.globs_may_overlap(pat_a, pat_b)
    assert gb_res is expected
    assert ob_res is expected
    assert ob_res == gb_res


@pytest.mark.parametrize(
    "raw_pattern",
    [
        r"src\components\Button.ts",
        "./src/utils/*.py",
        "src//nested///file.ts",
        "scripts/org_bus*.py",
    ],
)
def test_normalize_owned_glob_valid_parity(raw_pattern: str) -> None:
    assert org_bus.normalize_owned_glob(raw_pattern) == gh_board.normalize_owned_glob(raw_pattern)


@pytest.mark.parametrize(
    "bad_pattern",
    [
        "../outside/file.py",
        "src/../../escape.py",
        "/etc/passwd",
        "C:\\Windows\\System32\\cmd.exe",
    ],
)
def test_normalize_owned_glob_rejects_traversal_and_abs_parity(bad_pattern: str) -> None:
    with pytest.raises(ValueError):
        gh_board.normalize_owned_glob(bad_pattern)
    with pytest.raises(ValueError):
        org_bus.normalize_owned_glob(bad_pattern)


def test_org_bus_globs_may_overlap_delegates_to_gh_board(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[str, str]] = []

    def _spy(pat_a: str, pat_b: str) -> bool:
        calls.append((pat_a, pat_b))
        return True

    monkeypatch.setattr(gh_board, "globs_may_overlap", _spy)
    assert org_bus.globs_may_overlap("a/*.py", "b/*.py") is True
    assert calls == [("a/*.py", "b/*.py")]


def test_org_bus_normalize_owned_glob_delegates_to_gh_board(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[str] = []

    def _spy(pattern: str) -> str:
        calls.append(pattern)
        return "delegated.py"

    monkeypatch.setattr(gh_board, "normalize_owned_glob", _spy)
    assert org_bus.normalize_owned_glob("raw.py") == "delegated.py"
    assert calls == ["raw.py"]


# ---------------------------------------------------------------------------
# 2. Transactional cmd_launch_one reservations & concurrency
# ---------------------------------------------------------------------------


def _run_two_launch_ones(
    args_a: argparse.Namespace,
    args_b: argparse.Namespace,
    *,
    entered_first: threading.Event,
    release_first: threading.Event,
    barrier: threading.Barrier | None = None,
) -> tuple[list[tuple[str, str]], list[tuple[str, BaseException]]]:
    successes: list[tuple[str, str]] = []
    errors: list[tuple[str, BaseException]] = []
    res_lock = threading.Lock()

    def _worker(label: str, ns: argparse.Namespace, is_first: bool) -> None:
        if not is_first and barrier is None:
            assert entered_first.wait(timeout=5.0), "first thread never entered RPC"
        try:
            org_bus.cmd_launch_one(ns)
            with res_lock:
                successes.append((label, ns.slot))
        except BaseException as exc:  # noqa: BLE001
            with res_lock:
                errors.append((label, exc))
        finally:
            if not is_first:
                release_first.set()

    t1 = threading.Thread(target=_worker, args=("A", args_a, True))
    t2 = threading.Thread(target=_worker, args=("B", args_b, False))
    t1.start()
    t2.start()
    t1.join(timeout=10.0)
    t2.join(timeout=10.0)
    assert not t1.is_alive() and not t2.is_alive()
    return successes, errors


def test_launch_one_concurrent_overlapping_globs_one_wins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_launch_side_effects(monkeypatch, tmp_path)
    reg_path = tmp_path / "registry.json"
    entered = threading.Event()
    release = threading.Event()
    rpc_calls = 0

    def _fake_rpc(**kw: Any) -> tuple[dict[str, Any], str]:
        nonlocal rpc_calls
        rpc_calls += 1
        entered.set()
        assert release.wait(timeout=5.0)
        return {"id": f"cid-{rpc_calls}", "state": {"runState": "RUNNING"}}, "test-model-low"

    monkeypatch.setattr(org_bus, "create_full_conversation", _fake_rpc)

    a = _make_launch_one_args(tmp_path, slot="lane-a", reg_path=reg_path, owned_globs=["src/**/*.ts"], no_gh_issue=True)
    b = _make_launch_one_args(tmp_path, slot="lane-b", reg_path=reg_path, owned_globs=["src/components/Button.ts"], no_gh_issue=True)

    successes, errors = _run_two_launch_ones(a, b, entered_first=entered, release_first=release)
    assert len(successes) == 1
    assert len(errors) == 1
    assert isinstance(errors[0][1], ValueError)
    assert rpc_calls == 1

    data = _read_registry(reg_path)
    assert len(data["conversations"]) == 1
    assert data["conversations"][0]["slot"] == "lane-a"
    assert data["conversations"][0]["status"] == "launched"


def test_launch_one_concurrent_same_slot_one_wins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_launch_side_effects(monkeypatch, tmp_path)
    reg_path = tmp_path / "registry.json"
    entered = threading.Event()
    release = threading.Event()
    rpc_calls = 0

    def _fake_rpc(**kw: Any) -> tuple[dict[str, Any], str]:
        nonlocal rpc_calls
        rpc_calls += 1
        entered.set()
        assert release.wait(timeout=5.0)
        return {"id": f"cid-{rpc_calls}", "state": {"runState": "RUNNING"}}, "test-model-low"

    monkeypatch.setattr(org_bus, "create_full_conversation", _fake_rpc)

    a = _make_launch_one_args(tmp_path, slot="same-slot", reg_path=reg_path, owned_globs=["a/*.py"], no_gh_issue=True)
    b = _make_launch_one_args(tmp_path, slot="same-slot", reg_path=reg_path, owned_globs=["b/*.py"], no_gh_issue=True)

    successes, errors = _run_two_launch_ones(a, b, entered_first=entered, release_first=release)
    assert len(successes) == 1
    assert len(errors) == 1
    assert isinstance(errors[0][1], ValueError)
    assert rpc_calls == 1


def test_launch_one_concurrent_same_ticket_issue_one_wins(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_launch_side_effects(monkeypatch, tmp_path)
    reg_path = tmp_path / "registry.json"
    entered = threading.Event()
    release = threading.Event()
    rpc_calls = 0

    def _fake_rpc(**kw: Any) -> tuple[dict[str, Any], str]:
        nonlocal rpc_calls
        rpc_calls += 1
        entered.set()
        assert release.wait(timeout=5.0)
        return {"id": f"cid-{rpc_calls}", "state": {"runState": "RUNNING"}}, "test-model-low"

    monkeypatch.setattr(org_bus, "create_full_conversation", _fake_rpc)

    a = _make_launch_one_args(tmp_path, slot="slot-1", reg_path=reg_path, owned_globs=["a/*.py"], issue="123")
    b = _make_launch_one_args(tmp_path, slot="slot-2", reg_path=reg_path, owned_globs=["b/*.py"], issue="123")

    successes, errors = _run_two_launch_ones(a, b, entered_first=entered, release_first=release)
    assert len(successes) == 1
    assert len(errors) == 1
    assert isinstance(errors[0][1], ValueError)
    assert rpc_calls == 1

    data = _read_registry(reg_path)
    assert len(data["conversations"]) == 1
    assert data["conversations"][0].get("ticket_issue") == "123"


def test_launch_one_concurrent_disjoint_globs_both_succeed_in_parallel(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_launch_side_effects(monkeypatch, tmp_path)
    reg_path = tmp_path / "registry.json"
    barrier = threading.Barrier(2, timeout=5.0)
    counter_lock = threading.Lock()
    rpc_calls = 0

    def _fake_rpc(**kw: Any) -> tuple[dict[str, Any], str]:
        nonlocal rpc_calls
        with counter_lock:
            rpc_calls += 1
            idx = rpc_calls
        # Proves manifest lock is NOT held during RPC!
        barrier.wait()
        return {"id": f"cid-disjoint-{idx}", "state": {"runState": "RUNNING"}}, "test-model-low"

    monkeypatch.setattr(org_bus, "create_full_conversation", _fake_rpc)

    a = _make_launch_one_args(tmp_path, slot="disjoint-a", reg_path=reg_path, owned_globs=["src/**/*.ts"], no_gh_issue=True)
    b = _make_launch_one_args(tmp_path, slot="disjoint-b", reg_path=reg_path, owned_globs=["src/**/*.py"], no_gh_issue=True)

    entered = threading.Event()
    release = threading.Event()
    successes, errors = _run_two_launch_ones(a, b, entered_first=entered, release_first=release, barrier=barrier)
    assert errors == []
    assert len(successes) == 2

    data = _read_registry(reg_path)
    slots = {c["slot"] for c in data["conversations"]}
    assert slots == {"disjoint-a", "disjoint-b"}
    assert all(c["status"] == "launched" and c.get("conversation_id") for c in data["conversations"])


@pytest.mark.parametrize("fail_mode", ["exception", "missing_id"])
def test_launch_one_rpc_failure_cleans_pending_reservation_and_retry_succeeds(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    fail_mode: str,
) -> None:
    _patch_launch_side_effects(monkeypatch, tmp_path)
    reg_path = tmp_path / "registry.json"
    attempt = 0

    def _flaky_rpc(**kw: Any) -> tuple[dict[str, Any], str]:
        nonlocal attempt
        attempt += 1
        if attempt == 1:
            if fail_mode == "exception":
                raise RuntimeError("boom rpc")
            return {"state": {"runState": "RUNNING"}}, "test-model-low"
        return {"id": "cid-retry-ok", "state": {"runState": "RUNNING"}}, "test-model-low"

    monkeypatch.setattr(org_bus, "create_full_conversation", _flaky_rpc)

    args = _make_launch_one_args(
        tmp_path,
        slot="flaky-slot",
        reg_path=reg_path,
        owned_globs=["scripts/flaky.py"],
        issue="456",
    )
    with pytest.raises(RuntimeError):
        org_bus.cmd_launch_one(args)

    after_fail = _read_registry(reg_path)
    assert after_fail["conversations"] == []

    assert org_bus.cmd_launch_one(args) == 0
    after_retry = _read_registry(reg_path)
    assert len(after_retry["conversations"]) == 1
    assert after_retry["conversations"][0]["conversation_id"] == "cid-retry-ok"
    assert after_retry["conversations"][0]["status"] == "launched"


def test_launch_one_prunes_expired_reservation(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_launch_side_effects(monkeypatch, tmp_path)
    reg_path = tmp_path / "registry.json"
    old_ts = (datetime.now(timezone.utc) - timedelta(seconds=org_bus.RESERVATION_TTL_SECONDS + 60)).strftime(
        "%Y-%m-%dT%H:%M:%SZ"
    )
    reg_path.write_text(
        json.dumps(
            {
                "project_id": "proj-test",
                "conversations": [
                    {
                        "slot": "reclaimed-slot",
                        "owned_globs": ["src/shared.py"],
                        "ticket_issue": "789",
                        "status": "reserving",
                        "reserve_utc": old_ts,
                        "reserve_expires_utc": old_ts,
                        "reservation_token": "expired-tok-1",
                    }
                ],
            }
        ),
        encoding="utf-8",
    )

    monkeypatch.setattr(
        org_bus,
        "create_full_conversation",
        lambda **kw: ({"id": "cid-reclaimed", "state": {"runState": "RUNNING"}}, "test-model-low"),
    )

    args = _make_launch_one_args(
        tmp_path,
        slot="reclaimed-slot",
        reg_path=reg_path,
        owned_globs=["src/shared.py"],
        issue="789",
    )
    assert org_bus.cmd_launch_one(args) == 0

    data = _read_registry(reg_path)
    assert len(data["conversations"]) == 1
    assert data["conversations"][0]["conversation_id"] == "cid-reclaimed"
    assert data["conversations"][0]["status"] == "launched"


def test_launch_one_allow_glob_overlap_bypass(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_launch_side_effects(monkeypatch, tmp_path)
    reg_path = tmp_path / "registry.json"
    reg_path.write_text(
        json.dumps(
            {
                "project_id": "proj-test",
                "conversations": [
                    {
                        "slot": "existing-slot",
                        "conversation_id": "cid-existing",
                        "status": "launched",
                        "owned_globs": ["src/**/*.ts"],
                    }
                ],
            }
        ),
        encoding="utf-8",
    )
    monkeypatch.setattr(
        org_bus,
        "create_full_conversation",
        lambda **kw: ({"id": "cid-overlap-ok", "state": {"runState": "RUNNING"}}, "test-model-low"),
    )

    args = _make_launch_one_args(
        tmp_path,
        slot="new-overlap-slot",
        reg_path=reg_path,
        owned_globs=["src/app.ts"],
        no_gh_issue=True,
        allow_glob_overlap=True,
    )
    assert org_bus.cmd_launch_one(args) == 0
    data = _read_registry(reg_path)
    assert {c["slot"] for c in data["conversations"]} == {"existing-slot", "new-overlap-slot"}


# ---------------------------------------------------------------------------
# 3. Concurrent batch cmd_launch
# ---------------------------------------------------------------------------


def test_batch_launch_concurrent_capped_at_4_and_preserves_order(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_launch_side_effects(monkeypatch, tmp_path)
    slots = [f"lane-{i}" for i in range(5)]
    manifest_path = _make_batch_manifest(
        tmp_path,
        [{"slot": s, "owned_globs": [f"pkg_{i}/*.py"]} for i, s in enumerate(slots)],
    )

    barrier = threading.Barrier(4, timeout=5.0)
    state_lock = threading.Lock()
    in_flight = 0
    max_in_flight = 0
    first_wave_done = threading.Event()
    delays = {
        "Batch lane-0": 0.16,
        "Batch lane-1": 0.12,
        "Batch lane-2": 0.08,
        "Batch lane-3": 0.04,
        "Batch lane-4": 0.0,
    }

    def _fake_rpc(**kw: Any) -> tuple[dict[str, Any], str]:
        nonlocal in_flight, max_in_flight
        title = kw["title"]
        with state_lock:
            in_flight += 1
            if in_flight > max_in_flight:
                max_in_flight = in_flight
            is_first_four = title != "Batch lane-4"
        if is_first_four:
            barrier.wait()
            first_wave_done.set()
        else:
            assert first_wave_done.is_set()
        time.sleep(delays[title])
        with state_lock:
            in_flight -= 1
        return {"id": f"cid-{title.split()[-1]}", "state": {"runState": "RUNNING"}}, "test-model-low"

    monkeypatch.setattr(org_bus, "create_full_conversation", _fake_rpc)

    assert org_bus.cmd_launch(_make_batch_args(tmp_path, manifest_path)) == 0
    assert max_in_flight == 4

    data = _read_registry(manifest_path)
    assert [c["slot"] for c in data["conversations"]] == slots
    for i, c in enumerate(data["conversations"]):
        assert c["conversation_id"] == f"cid-lane-{i}"
        assert c["status"] == "launched"


def test_batch_launch_partial_failure_cleans_failed_and_persists_succeeded(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _patch_launch_side_effects(monkeypatch, tmp_path)
    manifest_path = _make_batch_manifest(
        tmp_path,
        [
            {"slot": "ok-0", "owned_globs": ["a/*.py"]},
            {"slot": "bad-1", "owned_globs": ["b/*.py"]},
            {"slot": "ok-2", "owned_globs": ["c/*.py"]},
        ],
    )

    def _fake_rpc(**kw: Any) -> tuple[dict[str, Any], str]:
        if kw["title"] == "Batch bad-1":
            raise RuntimeError("lane bad-1 rpc failed")
        return {"id": f"cid-{kw['title'].split()[-1]}", "state": {"runState": "RUNNING"}}, "test-model-low"

    monkeypatch.setattr(org_bus, "create_full_conversation", _fake_rpc)

    with pytest.raises(RuntimeError, match="bad-1"):
        org_bus.cmd_launch(_make_batch_args(tmp_path, manifest_path))

    data = _read_registry(manifest_path)
    convs = data["conversations"]
    assert [c["slot"] for c in convs] == ["ok-0", "ok-2"]
    assert all(c["status"] == "launched" and c["conversation_id"].startswith("cid-ok-") for c in convs)


@pytest.mark.parametrize("conflict_kind", ["glob_overlap", "duplicate_ticket", "active_reserving"])
def test_batch_launch_preflight_conflict_rejects_before_any_rpc(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    conflict_kind: str,
) -> None:
    _patch_launch_side_effects(monkeypatch, tmp_path)
    rpc_calls = 0

    def _no_rpc(**kw: Any) -> tuple[dict[str, Any], str]:
        nonlocal rpc_calls
        rpc_calls += 1
        return {"id": "should-not-happen"}, "test-model-low"

    monkeypatch.setattr(org_bus, "create_full_conversation", _no_rpc)

    if conflict_kind == "glob_overlap":
        convs = [
            {"slot": "c-0", "owned_globs": ["src/**/*.ts"]},
            {"slot": "c-1", "owned_globs": ["src/index.ts"]},
        ]
        slot_arg = ""
    elif conflict_kind == "duplicate_ticket":
        convs = [
            {"slot": "c-0", "owned_globs": ["a/*.py"], "ticket_issue": "555"},
            {"slot": "c-1", "owned_globs": ["b/*.py"], "ticket_issue": "555"},
        ]
        slot_arg = ""
    else:
        future_ts = (datetime.now(timezone.utc) + timedelta(seconds=60)).strftime("%Y-%m-%dT%H:%M:%SZ")
        now_ts = datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
        convs = [
            {
                "slot": "c-0",
                "owned_globs": ["a/*.py"],
                "status": "reserving",
                "reserve_utc": now_ts,
                "reserve_expires_utc": future_ts,
                "reservation_token": "live-tok-1",
            },
        ]
        slot_arg = "c-0"

    manifest_path = _make_batch_manifest(tmp_path, convs)
    with pytest.raises(ValueError):
        org_bus.cmd_launch(_make_batch_args(tmp_path, manifest_path, slot=slot_arg))
    assert rpc_calls == 0


# ---------------------------------------------------------------------------
# 4. Lock-safe polyglot cache env
# ---------------------------------------------------------------------------


def test_resolve_polyglot_cache_env(tmp_path: Path) -> None:
    wt = tmp_path / "wt_alpha"
    wt.mkdir()
    env = org_bus.resolve_polyglot_cache_env(wt)
    root = wt.resolve()
    assert set(env.keys()) == {"UV_CACHE_DIR", "PNPM_STORE_DIR", "GOMODCACHE", "SCCACHE_DIR"}
    assert env["UV_CACHE_DIR"] == str(root / ".shared-caches" / "uv")
    assert env["PNPM_STORE_DIR"] == str(root / ".shared-caches" / "pnpm")
    assert env["GOMODCACHE"] == str(root / ".shared-caches" / "gomodcache")
    assert env["SCCACHE_DIR"] == str(root / ".shared-caches" / "sccache")
    assert "CARGO_TARGET_DIR" not in env
    assert "VIRTUAL_ENV" not in env
    assert all(".venv" not in v for v in env.values())


# ---------------------------------------------------------------------------
# 5. Safe gh_board sub-issue parent default & container exclusion
# ---------------------------------------------------------------------------


def test_build_add_subissue_mutation_replace_parent_default_and_override() -> None:
    default_mut = gh_board.build_add_subissue_mutation("P", "C")
    assert "replaceParent: false" in default_mut["query"]
    assert "replaceParent: true" not in default_mut["query"]
    assert default_mut["variables"] == {"parentId": "P", "childId": "C"}

    override_mut = gh_board.build_add_subissue_mutation("P", "C", replace_parent=True)
    assert "replaceParent: true" in override_mut["query"]
    assert "replaceParent: false" not in override_mut["query"]


def test_cli_link_parser_replace_parent_flag() -> None:
    parser = gh_board._build_parser()
    ns_default = parser.parse_args(["link", "--epic", "10", "--issue", "20"])
    assert ns_default.replace_parent is False

    ns_flag = parser.parse_args(["link", "--epic", "10", "--issue", "20", "--replace-parent"])
    assert ns_flag.replace_parent is True


@pytest.mark.parametrize("replace_flag", [False, True])
def test_cmd_link_forwards_replace_parent(
    monkeypatch: pytest.MonkeyPatch,
    replace_flag: bool,
) -> None:
    seen_replace: list[bool] = []
    orig_builder = gh_board.build_add_subissue_mutation

    def _spy_builder(parent_id: str, child_id: str, *, replace_parent: bool = False) -> dict[str, Any]:
        seen_replace.append(replace_parent)
        return orig_builder(parent_id, child_id, replace_parent=replace_parent)

    monkeypatch.setattr(gh_board, "resolve_repo", lambda r="": "org/repo")
    monkeypatch.setattr(gh_board, "_get_issue_node", lambda repo, num: {"id": f"NODE-{num}", "number": num})
    monkeypatch.setattr(gh_board, "build_add_subissue_mutation", _spy_builder)
    monkeypatch.setattr(gh_board, "graphql", lambda q, v=None: {})

    ns = argparse.Namespace(repo="org/repo", epic=10, issue=20, replace_parent=replace_flag)
    assert gh_board.cmd_link(ns) == 0
    assert seen_replace == [replace_flag]


@pytest.mark.parametrize(
    ("labels", "expected"),
    [
        (["type:epic", "level:L1"], True),
        (["type:mega-epic"], True),
        (["TYPE:MEGA-EPIC"], True),
        ([{"name": "type:epic"}], True),
        ([{"name": " type:mega-epic "}], True),
        ([{"name": "type:feature"}, {"name": "status:ready"}], False),
        (["type:feature", "level:L2"], False),
        ([], False),
        ([None, 123, {"name": None}, {"other": "x"}], False),
        ([None, {"name": "type:epic"}], True),
    ],
)
def test_is_container_issue(labels: list[Any], expected: bool) -> None:
    assert gh_board.is_container_issue(labels) is expected


def test_cmd_board_places_epic_and_mega_epic_under_active_epics_not_ready_queue(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    issues = [
        {
            "number": 1,
            "title": "Standard Epic",
            "labels": [{"name": "type:epic"}],
            "milestone": None,
            "url": "https://example.test/1",
        },
        {
            "number": 2,
            "title": "Mega Epic",
            "labels": [{"name": "type:mega-epic"}],
            "milestone": None,
            "url": "https://example.test/2",
        },
        {
            "number": 3,
            "title": "Normal Feature",
            "labels": [{"name": "type:feature"}],
            "milestone": None,
            "url": "https://example.test/3",
        },
    ]
    monkeypatch.setattr(gh_board, "resolve_repo", lambda r="": "org/repo")
    monkeypatch.setattr(gh_board, "_load_org_config", lambda: {})
    monkeypatch.setattr(gh_board, "run_gh", lambda cmd: json.dumps(issues))

    ns = argparse.Namespace(repo="org/repo", format="md")
    assert gh_board.cmd_board(ns) == 0
    out = capsys.readouterr().out

    epics_section = out.split("## Active Epics", 1)[1].split("## ", 1)[0]
    ready_section = out.split("## Ready Queue", 1)[1].split("## ", 1)[0]

    assert "#1 Standard Epic" in epics_section
    assert "#2 Mega Epic" in epics_section
    assert "#1 Standard Epic" not in ready_section
    assert "#2 Mega Epic" not in ready_section
    assert "#3 Normal Feature" in ready_section
