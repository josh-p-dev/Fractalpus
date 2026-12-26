"""Behavioral tests for hooks/session_start_consent_and_memory.py (R47-10)."""

from __future__ import annotations

import dataclasses
import importlib.util
import json
import os
import subprocess
import sys
import types
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
HOOK_PATH = REPO_ROOT / "hooks" / "session_start_consent_and_memory.py"

FEDERATION_CONFIG_DIR = Path.home() / ".config" / "fractalpus" / "federation"

CONE_BLOCK = "[Cone Memory & Pheromones]\n- [repel:hooks] avoid blocking"
ONBOARDING_CHOICES = (
    "Grant for all my local Fractalpus repos",
    "Grant only for selected peer repos",
    "Keep disabled (don't ask again)",
)
ONBOARDING_DIRECTIVE = (
    "[FEDERATION_CONSENT_ONBOARDING]\n"
    "Choose your federation consent policy:\n"
    f"- {ONBOARDING_CHOICES[0]}\n"
    f"- {ONBOARDING_CHOICES[1]}\n"
    f"- {ONBOARDING_CHOICES[2]}"
)


@dataclasses.dataclass
class _StubConeInjectionResult:
    block: str
    owned_globs: list[str]
    ppr_hits: list[str] | int
    pheromone_hits: list[str] | int
    scar_hits: list[str] | int
    elapsed_ms: float
    cache_hit: bool
    ledger_recorded: bool
    effective: bool


@dataclasses.dataclass
class _StubOnboardingDirective:
    should_prompt: bool
    consent_state: str
    directive_text: str


def _load_hook_module() -> types.ModuleType:
    """Load hooks/session_start_consent_and_memory.py directly via importlib."""
    spec = importlib.util.spec_from_file_location(
        "session_start_consent_and_memory_under_test",
        HOOK_PATH,
    )
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _install_stub_module(
    monkeypatch: pytest.MonkeyPatch,
    fullname: str,
    **attrs: Any,
) -> types.ModuleType:
    """Install a stub module (and missing parent packages) into sys.modules."""
    parts = fullname.split(".")
    for i in range(1, len(parts)):
        parent_name = ".".join(parts[:i])
        if parent_name not in sys.modules:
            parent_mod = types.ModuleType(parent_name)
            parent_mod.__path__ = []  # type: ignore[attr-defined]
            monkeypatch.setitem(sys.modules, parent_name, parent_mod)
    mod = types.ModuleType(fullname)
    for key, value in attrs.items():
        setattr(mod, key, value)
    monkeypatch.setitem(sys.modules, fullname, mod)
    return mod


def _snapshot_dir(path: Path) -> dict[str, tuple[int, int]] | None:
    """Return a snapshot of file relative paths -> (size, mtime_ns), or None if absent."""
    if not path.exists():
        return None
    snapshot: dict[str, tuple[int, int]] = {}
    for entry in sorted(path.rglob("*")):
        rel = entry.relative_to(path).as_posix()
        if entry.is_file():
            st = entry.stat()
            snapshot[rel] = (st.st_size, st.st_mtime_ns)
        else:
            snapshot[rel + "/"] = (-1, -1)
    return snapshot


def _subprocess_env() -> dict[str, str]:
    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    return env


def test_standalone_missing_sibling_modules(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_hook_module()
    # Force ImportError even when sibling modules exist in the environment.
    monkeypatch.setitem(sys.modules, "fractalpus.memory_cone_injector", None)
    monkeypatch.setitem(sys.modules, "fractalpus.federation_consent.onboarding", None)

    before_global = _snapshot_dir(FEDERATION_CONFIG_DIR)
    result = hook.run_session_start_hook(tmp_path)
    after_global = _snapshot_dir(FEDERATION_CONFIG_DIR)

    assert result["additionalContext"] == ""
    assert result["hookSpecificOutput"] == {
        "hookEventName": "SessionStart",
        "additionalContext": "",
    }
    assert result["cone_memory"]["available"] is False
    assert result["cone_memory"]["effective"] is False
    assert result["cone_memory"]["ppr_hits"] == 0
    assert result["cone_memory"]["pheromone_hits"] == 0
    assert result["cone_memory"]["scar_hits"] == 0
    assert result["cone_memory"]["chars"] == 0
    assert result["cone_memory"]["ledger_recorded"] is False

    assert result["federation_onboarding"]["available"] is False
    assert result["federation_onboarding"]["should_prompt"] is False

    assert result["mcp_mount_detected"] is False
    assert isinstance(result["elapsed_ms"], (int, float))
    assert result["elapsed_ms"] >= 0.0

    # Zero files created in repo or in ~/.config/fractalpus/federation/.
    assert list(tmp_path.rglob("*")) == []
    assert after_global == before_global


def test_combined_emission_with_dataclass_stubs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_hook_module()

    def _inject_cone_memory(repo_root: Any, **kwargs: Any) -> _StubConeInjectionResult:
        return _StubConeInjectionResult(
            block=CONE_BLOCK,
            owned_globs=list(kwargs.get("owned_globs") or []),
            ppr_hits=["hooks/a.py", "hooks/b.py"],
            pheromone_hits=["repel:hooks"],
            scar_hits=["scar:1", "scar:2", "scar:3"],
            elapsed_ms=4.25,
            cache_hit=False,
            ledger_recorded=True,
            effective=True,
        )

    def _evaluate_onboarding(repo_root: Any, **kwargs: Any) -> _StubOnboardingDirective:
        return _StubOnboardingDirective(
            should_prompt=True,
            consent_state="unasked",
            directive_text=ONBOARDING_DIRECTIVE,
        )

    _install_stub_module(
        monkeypatch,
        "fractalpus.memory_cone_injector",
        inject_cone_memory=_inject_cone_memory,
    )
    _install_stub_module(
        monkeypatch,
        "fractalpus.federation_consent.onboarding",
        evaluate_onboarding_prompt=_evaluate_onboarding,
    )

    result = hook.run_session_start_hook(
        tmp_path,
        trigger="PreCompact",
        owned_globs=["hooks/*.py"],
    )

    expected_combined = f"{CONE_BLOCK}\n\n{ONBOARDING_DIRECTIVE}"
    assert result["additionalContext"] == expected_combined
    for choice in ONBOARDING_CHOICES:
        assert choice in result["additionalContext"]

    assert result["hookSpecificOutput"] == {
        "hookEventName": "PreCompact",
        "additionalContext": expected_combined,
    }

    cm = result["cone_memory"]
    assert cm["available"] is True
    assert cm["effective"] is True
    assert cm["chars"] == len(CONE_BLOCK)
    assert cm["ppr_hits"] == 2
    assert cm["pheromone_hits"] == 1
    assert cm["scar_hits"] == 3
    assert cm["ledger_recorded"] is True
    assert cm["elapsed_ms"] == pytest.approx(4.25)

    fo = result["federation_onboarding"]
    assert fo["available"] is True
    assert fo["should_prompt"] is True
    assert fo["consent_state"] == "unasked"


def test_combined_emission_with_dict_stubs_and_empty_suppression(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_hook_module()

    def _inject_dict(repo_root: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "block": CONE_BLOCK,
            "owned_globs": [],
            "ppr_hits": 4,
            "pheromone_hits": 2,
            "scar_hits": 1,
            "elapsed_ms": 1.5,
            "cache_hit": True,
            "ledger_recorded": False,
            "effective": True,
        }

    def _onboard_dict(repo_root: Any, **kwargs: Any) -> dict[str, Any]:
        return {
            "should_prompt": True,
            "consent_state": "unasked",
            "directive_text": ONBOARDING_DIRECTIVE,
        }

    _install_stub_module(
        monkeypatch,
        "fractalpus.memory_cone_injector",
        inject_cone_memory=_inject_dict,
    )
    _install_stub_module(
        monkeypatch,
        "fractalpus.federation_consent.onboarding",
        evaluate_onboarding_prompt=_onboard_dict,
    )

    result = hook.run_session_start_hook(tmp_path)
    assert result["additionalContext"] == f"{CONE_BLOCK}\n\n{ONBOARDING_DIRECTIVE}"
    assert result["cone_memory"]["available"] is True
    assert result["cone_memory"]["effective"] is True
    assert result["cone_memory"]["ppr_hits"] == 4
    assert result["cone_memory"]["pheromone_hits"] == 2
    assert result["cone_memory"]["scar_hits"] == 1
    assert result["cone_memory"]["ledger_recorded"] is False
    assert result["federation_onboarding"]["should_prompt"] is True

    # Now neither emits -> empty additionalContext.
    _install_stub_module(
        monkeypatch,
        "fractalpus.memory_cone_injector",
        inject_cone_memory=lambda *a, **kw: {
            "block": "",
            "effective": False,
            "ppr_hits": 0,
            "pheromone_hits": 0,
            "scar_hits": 0,
            "elapsed_ms": 0.1,
            "ledger_recorded": False,
        },
    )
    _install_stub_module(
        monkeypatch,
        "fractalpus.federation_consent.onboarding",
        evaluate_onboarding_prompt=lambda *a, **kw: {
            "should_prompt": False,
            "consent_state": "granted",
            "directive_text": ONBOARDING_DIRECTIVE,
        },
    )

    empty_result = hook.run_session_start_hook(tmp_path)
    assert empty_result["additionalContext"] == ""
    assert empty_result["hookSpecificOutput"]["additionalContext"] == ""
    assert empty_result["federation_onboarding"]["should_prompt"] is False
    assert empty_result["federation_onboarding"]["consent_state"] == "granted"


def test_one_time_onboarding_suppression_and_zero_writes_outside_tmp(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_hook_module()
    marker_path = tmp_path / ".ops" / "consent_state.json"
    global_consent_file = tmp_path / "global_consent.json"
    seen_global_paths: list[Any] = []

    def _stateful_onboarding(
        repo_root: Any,
        *,
        trigger: str = "SessionStart",
        global_consent_path: Any = None,
        mark_prompted: bool = True,
    ) -> _StubOnboardingDirective:
        seen_global_paths.append(global_consent_path)
        state = {"consent_state": "unasked", "prompted": False}
        if marker_path.is_file():
            state = json.loads(marker_path.read_text(encoding="utf-8"))

        consent_state = state["consent_state"]
        if consent_state in ("granted", "declined") or state.get("prompted"):
            return _StubOnboardingDirective(
                should_prompt=False,
                consent_state=consent_state,
                directive_text="",
            )

        if mark_prompted:
            marker_path.parent.mkdir(parents=True, exist_ok=True)
            state["prompted"] = True
            marker_path.write_text(json.dumps(state), encoding="utf-8")

        return _StubOnboardingDirective(
            should_prompt=True,
            consent_state=consent_state,
            directive_text=ONBOARDING_DIRECTIVE,
        )

    monkeypatch.setitem(sys.modules, "fractalpus.memory_cone_injector", None)
    _install_stub_module(
        monkeypatch,
        "fractalpus.federation_consent.onboarding",
        evaluate_onboarding_prompt=_stateful_onboarding,
    )

    before_global = _snapshot_dir(FEDERATION_CONFIG_DIR)

    # mark_prompted=False emits without writing marker.
    r0 = hook.run_session_start_hook(
        tmp_path,
        global_consent_path=global_consent_file,
        mark_prompted=False,
    )
    assert r0["federation_onboarding"]["should_prompt"] is True
    assert "[FEDERATION_CONSENT_ONBOARDING]" in r0["additionalContext"]
    assert not marker_path.exists()

    # First call with mark_prompted=True emits and writes marker inside tmp_path.
    r1 = hook.run_session_start_hook(
        tmp_path,
        global_consent_path=global_consent_file,
        mark_prompted=True,
    )
    assert r1["federation_onboarding"]["should_prompt"] is True
    assert marker_path.is_file()

    # Second call suppresses because already prompted.
    r2 = hook.run_session_start_hook(
        tmp_path,
        global_consent_path=global_consent_file,
        mark_prompted=True,
    )
    assert r2["federation_onboarding"]["should_prompt"] is False
    assert r2["additionalContext"] == ""

    # Explicit "granted" suppresses 100%.
    marker_path.write_text(
        json.dumps({"consent_state": "granted", "prompted": False}),
        encoding="utf-8",
    )
    r_granted = hook.run_session_start_hook(
        tmp_path,
        global_consent_path=global_consent_file,
    )
    assert r_granted["federation_onboarding"]["should_prompt"] is False
    assert r_granted["federation_onboarding"]["consent_state"] == "granted"
    assert r_granted["additionalContext"] == ""

    # Explicit "declined" suppresses 100%.
    marker_path.write_text(
        json.dumps({"consent_state": "declined", "prompted": False}),
        encoding="utf-8",
    )
    r_declined = hook.run_session_start_hook(
        tmp_path,
        global_consent_path=global_consent_file,
    )
    assert r_declined["federation_onboarding"]["should_prompt"] is False
    assert r_declined["federation_onboarding"]["consent_state"] == "declined"
    assert r_declined["additionalContext"] == ""

    after_global = _snapshot_dir(FEDERATION_CONFIG_DIR)
    assert seen_global_paths == [global_consent_file] * 5
    assert after_global == before_global


@pytest.mark.parametrize(
    "rel_path",
    [
        None,
        ".ops/living_mcp_descriptor.json",
        ".ops/mcp_server_descriptor.json",
        ".mcp.json",
    ],
)
def test_read_only_living_mcp_mount_detection(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    rel_path: str | None,
) -> None:
    hook = _load_hook_module()
    monkeypatch.setitem(sys.modules, "fractalpus.memory_cone_injector", None)
    monkeypatch.setitem(sys.modules, "fractalpus.federation_consent.onboarding", None)

    if rel_path is not None:
        descriptor = tmp_path / rel_path
        descriptor.parent.mkdir(parents=True, exist_ok=True)
        descriptor.write_text('{"name": "living-mcp"}', encoding="utf-8")

    before_repo = _snapshot_dir(tmp_path)
    result = hook.run_session_start_hook(tmp_path)
    after_repo = _snapshot_dir(tmp_path)

    assert result["mcp_mount_detected"] is (rel_path is not None)
    assert result["additionalContext"] == ""
    assert result["hookSpecificOutput"]["additionalContext"] == ""
    assert after_repo == before_repo


def test_argument_forwarding(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_hook_module()
    cone_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []
    onboard_calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _capture_cone(*args: Any, **kwargs: Any) -> dict[str, Any]:
        cone_calls.append((args, kwargs))
        return {"block": "", "effective": False}

    def _capture_onboard(*args: Any, **kwargs: Any) -> dict[str, Any]:
        onboard_calls.append((args, kwargs))
        return {"should_prompt": False, "consent_state": "unasked", "directive_text": ""}

    _install_stub_module(
        monkeypatch,
        "fractalpus.memory_cone_injector",
        inject_cone_memory=_capture_cone,
    )
    _install_stub_module(
        monkeypatch,
        "fractalpus.federation_consent.onboarding",
        evaluate_onboarding_prompt=_capture_onboard,
    )

    shift_card = tmp_path / "shifts" / "card.md"
    shifts_dir = tmp_path / "shifts"
    ledger_path = tmp_path / ".ops" / "ledger.jsonl"
    global_consent_path = tmp_path / "global_consent.json"

    hook.run_session_start_hook(
        tmp_path,
        trigger="Resume",
        owned_globs=["hooks/*.py", "tests/*.py"],
        conversation_id="conv-42",
        shift_card_path=shift_card,
        shifts_dir=shifts_dir,
        pcp_context="pcp-summary",
        task_context="task-summary",
        max_memory_chars=320,
        global_consent_path=global_consent_path,
        mark_prompted=False,
        record_ledger=False,
        ledger_path=ledger_path,
    )

    assert len(cone_calls) == 1
    cone_args, cone_kwargs = cone_calls[0]
    assert Path(cone_args[0]) == tmp_path
    assert cone_kwargs["owned_globs"] == ["hooks/*.py", "tests/*.py"]
    assert cone_kwargs["conversation_id"] == "conv-42"
    assert cone_kwargs["shift_card_path"] == shift_card
    assert cone_kwargs["shifts_dir"] == shifts_dir
    assert cone_kwargs["pcp_context"] == "pcp-summary"
    assert cone_kwargs["task_context"] == "task-summary"
    assert cone_kwargs["max_chars"] == 320
    assert cone_kwargs["record_ledger"] is False
    assert cone_kwargs["ledger_path"] == ledger_path

    assert len(onboard_calls) == 1
    onboard_args, onboard_kwargs = onboard_calls[0]
    assert Path(onboard_args[0]) == tmp_path
    assert onboard_kwargs["trigger"] == "Resume"
    assert onboard_kwargs["global_consent_path"] == global_consent_path
    assert onboard_kwargs["mark_prompted"] is False


def test_cli_subprocess_flags_and_stdin_and_isolated(tmp_path: Path) -> None:
    # 1. --repo <tmp_path> --json with PYTHONPATH="" and cwd=tmp_path.
    proc_flag = subprocess.run(
        [sys.executable, str(HOOK_PATH), "--repo", str(tmp_path), "--json"],
        cwd=str(tmp_path),
        env=_subprocess_env(),
        input=b"",
        capture_output=True,
        check=False,
    )
    assert proc_flag.returncode == 0, proc_flag.stderr.decode("utf-8", "replace")
    data_flag = json.loads(proc_flag.stdout.decode("utf-8"))
    assert "additionalContext" in data_flag
    assert "hookSpecificOutput" in data_flag
    assert data_flag["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert data_flag["hookSpecificOutput"]["additionalContext"] == data_flag["additionalContext"]

    # 2. Stdin JSON hook payload.
    payload = {
        "cwd": str(tmp_path),
        "conversation_id": "cid-1",
        "owned_globs": ["hooks/a.py"],
        "hook_event_name": "SessionStart",
        "pcp_context": "ctx",
        "task_context": "task",
    }
    proc_stdin = subprocess.run(
        [sys.executable, str(HOOK_PATH)],
        cwd=str(tmp_path),
        env=_subprocess_env(),
        input=json.dumps(payload).encode("utf-8"),
        capture_output=True,
        check=False,
    )
    assert proc_stdin.returncode == 0, proc_stdin.stderr.decode("utf-8", "replace")
    data_stdin = json.loads(proc_stdin.stdout.decode("utf-8"))
    assert data_stdin["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert "additionalContext" in data_stdin

    # 3. Isolated stdlib-only mode (python -I).
    proc_iso = subprocess.run(
        [sys.executable, "-I", str(HOOK_PATH), "--repo", str(tmp_path), "--json"],
        cwd=str(tmp_path),
        env=_subprocess_env(),
        input=b"",
        capture_output=True,
        check=False,
    )
    assert proc_iso.returncode == 0, proc_iso.stderr.decode("utf-8", "replace")
    data_iso = json.loads(proc_iso.stdout.decode("utf-8"))
    assert "additionalContext" in data_iso
    assert "hookSpecificOutput" in data_iso


@pytest.mark.parametrize(
    "bad_stdin",
    [
        b"{not valid json",
        b"\xef\xbb\xbf[1,2,3]",
        b"\xff\xfe",
    ],
)
def test_fail_closed_malformed_stdin_json(tmp_path: Path, bad_stdin: bytes) -> None:
    proc = subprocess.run(
        [sys.executable, str(HOOK_PATH), "--repo", str(tmp_path)],
        cwd=str(tmp_path),
        env=_subprocess_env(),
        input=bad_stdin,
        capture_output=True,
        check=False,
    )
    assert proc.returncode == 0
    stderr_text = proc.stderr.decode("utf-8", "replace")
    assert "Traceback" not in stderr_text
    data = json.loads(proc.stdout.decode("utf-8"))
    assert "additionalContext" in data
    assert "hookSpecificOutput" in data


def test_fail_closed_module_exceptions_isolate_healthy_organ(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_hook_module()

    def _boom(*args: Any, **kwargs: Any) -> Any:
        raise RuntimeError("boom")

    def _healthy_onboard(*args: Any, **kwargs: Any) -> _StubOnboardingDirective:
        return _StubOnboardingDirective(
            should_prompt=True,
            consent_state="unasked",
            directive_text=ONBOARDING_DIRECTIVE,
        )

    def _healthy_cone(*args: Any, **kwargs: Any) -> _StubConeInjectionResult:
        return _StubConeInjectionResult(
            block=CONE_BLOCK,
            owned_globs=[],
            ppr_hits=1,
            pheromone_hits=0,
            scar_hits=0,
            elapsed_ms=0.5,
            cache_hit=False,
            ledger_recorded=False,
            effective=True,
        )

    # Cone raises, onboarding stays healthy.
    _install_stub_module(monkeypatch, "fractalpus.memory_cone_injector", inject_cone_memory=_boom)
    _install_stub_module(
        monkeypatch,
        "fractalpus.federation_consent.onboarding",
        evaluate_onboarding_prompt=_healthy_onboard,
    )
    r1 = hook.run_session_start_hook(tmp_path)
    assert r1["cone_memory"]["available"] is False
    assert r1["cone_memory"]["effective"] is False
    assert r1["federation_onboarding"]["available"] is True
    assert r1["federation_onboarding"]["should_prompt"] is True
    assert r1["additionalContext"] == ONBOARDING_DIRECTIVE

    # Onboarding raises, cone stays healthy.
    _install_stub_module(
        monkeypatch,
        "fractalpus.memory_cone_injector",
        inject_cone_memory=_healthy_cone,
    )
    _install_stub_module(
        monkeypatch,
        "fractalpus.federation_consent.onboarding",
        evaluate_onboarding_prompt=_boom,
    )
    r2 = hook.run_session_start_hook(tmp_path)
    assert r2["cone_memory"]["available"] is True
    assert r2["cone_memory"]["effective"] is True
    assert r2["federation_onboarding"]["available"] is False
    assert r2["federation_onboarding"]["should_prompt"] is False
    assert r2["additionalContext"] == CONE_BLOCK

    # Both raise -> still returns valid empty result.
    _install_stub_module(monkeypatch, "fractalpus.memory_cone_injector", inject_cone_memory=_boom)
    _install_stub_module(
        monkeypatch,
        "fractalpus.federation_consent.onboarding",
        evaluate_onboarding_prompt=_boom,
    )
    r3 = hook.run_session_start_hook(tmp_path)
    assert r3["cone_memory"]["available"] is False
    assert r3["federation_onboarding"]["available"] is False
    assert r3["additionalContext"] == ""


def test_fail_closed_nonexistent_repo_root(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    hook = _load_hook_module()
    monkeypatch.setitem(sys.modules, "fractalpus.memory_cone_injector", None)
    monkeypatch.setitem(sys.modules, "fractalpus.federation_consent.onboarding", None)

    missing = tmp_path / "does" / "not" / "exist"
    result = hook.run_session_start_hook(missing)
    assert result["additionalContext"] == ""
    assert result["mcp_mount_detected"] is False
    assert result["hookSpecificOutput"]["hookEventName"] == "SessionStart"
    assert not missing.exists()
