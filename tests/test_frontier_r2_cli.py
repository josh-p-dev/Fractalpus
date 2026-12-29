"""Tests for the frontier-cul-hardening CLI command module."""

from __future__ import annotations

import argparse
import ast
import json
import re
import types
from pathlib import Path
from typing import Any

import pytest

from fractalpus.commands import discover_commands
from fractalpus.commands import frontier_cul_hardening_cmd as cmd_mod

CMD_SOURCE_PATH = Path(cmd_mod.__file__).resolve()
HEX64_RE = re.compile(r"^[0-9a-f]{64}$")


class _FakeReport:
    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def to_dict(self) -> dict[str, Any]:
        return dict(self._payload)


class _FakeDecision:
    def __init__(
        self,
        url: str,
        *,
        allowed: bool,
        reason: str = "ok",
        allow_loopback_hosts: list[str] | None = None,
        redirect_chain: list[str] | None = None,
    ) -> None:
        self.url = url
        self.allowed = allowed
        self.reason = reason
        self.allow_loopback_hosts = list(allow_loopback_hosts or [])
        self.redirect_chain = list(redirect_chain or [])

    def to_dict(self) -> dict[str, Any]:
        return {
            "url": self.url,
            "allowed": self.allowed,
            "reason": self.reason,
            "allow_loopback_hosts": self.allow_loopback_hosts,
            "redirect_chain": self.redirect_chain,
        }


class _FakeTabPauseController:
    def __init__(self, tabs: dict[str, dict[str, Any]] | None = None) -> None:
        self._tabs: dict[str, dict[str, Any]] = (
            {k: dict(v) for k, v in tabs.items()} if tabs else {}
        )

    @classmethod
    def from_dict(cls, data: dict[str, Any]) -> _FakeTabPauseController:
        raw_tabs = data.get("tabs", {})
        return cls(tabs=raw_tabs if isinstance(raw_tabs, dict) else {})

    def to_dict(self) -> dict[str, Any]:
        return {"tabs": {k: dict(v) for k, v in self._tabs.items()}}

    def register_tab(self, tab_id: str, url: str = "") -> dict[str, Any]:
        entry = {
            "tab_id": tab_id,
            "url": url,
            "state": "autonomous",
            "wall_type": None,
            "reason": "",
            "approver": None,
        }
        self._tabs[tab_id] = entry
        return dict(entry)

    def trigger_hard_wall(
        self,
        tab_id: str,
        wall_type: str = "payment",
        reason: str = "",
        url: str = "",
    ) -> dict[str, Any]:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab_id: {tab_id}")
        entry = self._tabs[tab_id]
        entry["state"] = "paused"
        entry["wall_type"] = wall_type
        entry["reason"] = reason
        if url:
            entry["url"] = url
        return dict(entry)

    def approve_tab(self, tab_id: str, approver: str = "human") -> dict[str, Any]:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab_id: {tab_id}")
        entry = self._tabs[tab_id]
        entry["state"] = "approved"
        entry["approver"] = approver
        return dict(entry)

    def resume_autonomous(self, tab_id: str) -> dict[str, Any]:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab_id: {tab_id}")
        entry = self._tabs[tab_id]
        entry["state"] = "autonomous"
        return dict(entry)

    def abort_tab(self, tab_id: str, reason: str = "") -> dict[str, Any]:
        if tab_id not in self._tabs:
            raise ValueError(f"unknown tab_id: {tab_id}")
        entry = self._tabs[tab_id]
        entry["state"] = "aborted"
        if reason:
            entry["reason"] = reason
        return dict(entry)

    def can_execute_autonomously(self, tab_id: str) -> bool:
        entry = self._tabs.get(tab_id)
        if entry is None:
            return False
        return entry["state"] in {"autonomous", "approved"}

    def snapshot(self) -> dict[str, Any]:
        return {"tabs": {k: dict(v) for k, v in self._tabs.items()}}


class _FakePlaybook:
    def __init__(
        self,
        playbook_id: str,
        *,
        replay_cost_usd: float = 0.0,
        provenance_sha256: str = "a" * 64,
        fingerprint: str = "fp-match",
        steps: list[dict[str, Any]] | None = None,
    ) -> None:
        self.playbook_id = playbook_id
        self.schema_version = "CerebellumPlaybookV1"
        self.replay_cost_usd = replay_cost_usd
        self.provenance_sha256 = provenance_sha256
        self.ui_layout_fingerprint = fingerprint
        self.steps = list(steps or [])

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": self.schema_version,
            "playbook_id": self.playbook_id,
            "replay_cost_usd": self.replay_cost_usd,
            "provenance_sha256": self.provenance_sha256,
            "ui_layout_fingerprint": self.ui_layout_fingerprint,
            "steps": list(self.steps),
        }


class _FakeReplayResult:
    def __init__(
        self,
        *,
        status: str,
        fallback_to_vision: bool,
        steps_executed: int,
        replay_cost_usd: float = 0.0,
    ) -> None:
        self.status = status
        self.fallback_to_vision = fallback_to_vision
        self.steps_executed = steps_executed
        self.replay_cost_usd = replay_cost_usd

    def to_dict(self) -> dict[str, Any]:
        return {
            "status": self.status,
            "fallback_to_vision": self.fallback_to_vision,
            "steps_executed": self.steps_executed,
            "replay_cost_usd": self.replay_cost_usd,
        }


class _FakePlaybookCompilationError(Exception):
    pass


def _make_fake_ssrf_guard(
    *,
    matrix_calls: list[str | None] | None = None,
    ssrf_calls: list[dict[str, Any]] | None = None,
    break_platform_honesty: bool = False,
) -> types.SimpleNamespace:
    def probe_platform_matrix(os_override: str | None = None) -> _FakeReport:
        if matrix_calls is not None:
            matrix_calls.append(os_override)
        target_os = os_override or "linux"
        if target_os == "windows":
            caps = {
                "windows_hdesk_win32": "available",
                "linux_xvfb_wayland_atspi": "unsupported_on_os",
                "macos_quartz_ax": "unsupported_on_os",
            }
        elif target_os == "macos":
            caps = {
                "windows_hdesk_win32": "unsupported_on_os",
                "linux_xvfb_wayland_atspi": "unsupported_on_os",
                "macos_quartz_ax": "available",
            }
        else:
            caps = {
                "windows_hdesk_win32": "available"
                if break_platform_honesty
                else "unsupported_on_os",
                "linux_xvfb_wayland_atspi": "available",
                "macos_quartz_ax": "unsupported_on_os",
            }
        return _FakeReport(
            {
                "os": target_os,
                "capabilities": caps,
            }
        )

    def check_ssrf_url(
        url: str,
        *,
        allow_loopback_hosts: list[str] | None = None,
        redirect_chain: list[str] | None = None,
        dns_resolver: Any = None,
    ) -> _FakeDecision:
        if ssrf_calls is not None:
            ssrf_calls.append(
                {
                    "url": url,
                    "allow_loopback_hosts": list(allow_loopback_hosts or []),
                    "redirect_chain": list(redirect_chain or []),
                    "dns_resolver": dns_resolver,
                }
            )
        targets = [url, *(redirect_chain or [])]
        blocked_markers = (
            "169.254.169.254",
            "2852039166",
            "0xa9fea9fe",
            "0251.0376.0251.0376",
            "file://",
            "gopher://",
            "javascript:",
            "blocked.invalid",
        )
        for candidate in targets:
            lowered = candidate.lower()
            if any(marker in lowered for marker in blocked_markers):
                return _FakeDecision(
                    url,
                    allowed=False,
                    reason="ssrf_blocked",
                    allow_loopback_hosts=allow_loopback_hosts,
                    redirect_chain=redirect_chain,
                )
        return _FakeDecision(
            url,
            allowed=True,
            reason="allowed",
            allow_loopback_hosts=allow_loopback_hosts,
            redirect_chain=redirect_chain,
        )

    return types.SimpleNamespace(
        probe_platform_matrix=probe_platform_matrix,
        check_ssrf_url=check_ssrf_url,
        TabPauseController=_FakeTabPauseController,
    )


def _make_fake_playbook_compiler(
    *,
    raise_on_compile: Exception | None = None,
    replay_cost_usd: float = 0.0,
) -> types.SimpleNamespace:
    class _FakeCompiler:
        def compile_from_traces(
            self,
            traces: list[dict[str, Any]],
            *,
            playbook_id: str = "compiled_playbook",
            min_repeats: int = 3,
            allow_loopback_hosts: list[str] | None = None,
        ) -> _FakePlaybook:
            if raise_on_compile is not None:
                raise raise_on_compile
            fingerprint = "fp-match"
            if traces and isinstance(traces[0], dict):
                fingerprint = str(
                    traces[0].get("ui_layout_fingerprint")
                    or traces[0].get("layout_fingerprint")
                    or "fp-match"
                )
            return _FakePlaybook(
                playbook_id=playbook_id,
                replay_cost_usd=replay_cost_usd,
                provenance_sha256="b" * 64,
                fingerprint=fingerprint,
                steps=[{"action": "click", "target": "submit"}],
            )

        def replay(
            self,
            playbook: _FakePlaybook,
            *,
            ui_state: dict[str, Any] | None = None,
            ui_layout_fingerprint: str | None = None,
            current_fingerprint: str | None = None,
        ) -> _FakeReplayResult:
            observed_fp = ui_layout_fingerprint or current_fingerprint
            if observed_fp is None and isinstance(ui_state, dict):
                observed_fp = (
                    ui_state.get("ui_layout_fingerprint")
                    or ui_state.get("layout_fingerprint")
                    or ui_state.get("ui_fingerprint")
                )
            if observed_fp and observed_fp != playbook.ui_layout_fingerprint:
                return _FakeReplayResult(
                    status="fallback_to_vision",
                    fallback_to_vision=True,
                    steps_executed=0,
                    replay_cost_usd=0.0,
                )
            return _FakeReplayResult(
                status="ok",
                fallback_to_vision=False,
                steps_executed=len(playbook.steps),
                replay_cost_usd=playbook.replay_cost_usd,
            )

        def to_json(self, playbook: _FakePlaybook) -> str:
            return json.dumps(playbook.to_dict(), indent=2, sort_keys=True)

    return types.SimpleNamespace(
        CerebellumPlaybookCompiler=_FakeCompiler,
        PlaybookCompilationError=_FakePlaybookCompilationError,
        SCHEMA_VERSION="CerebellumPlaybookV1",
    )


def _build_parser() -> argparse.ArgumentParser:
    root = argparse.ArgumentParser(prog="fractalpus")
    sub = root.add_subparsers(dest="command")
    cmd_mod.COMMAND_SPEC.register_parser(sub)
    return root


def _invoke(
    argv: list[str], capsys: pytest.CaptureFixture[str]
) -> tuple[int, dict[str, Any]]:
    parser = _build_parser()
    args = parser.parse_args(["frontier-cul-hardening", *argv])
    rc = int(cmd_mod.COMMAND_SPEC.handler(args))
    out = capsys.readouterr().out.strip()
    assert out, f"Expected JSON stdout for argv={argv!r}"
    return rc, json.loads(out)


def _stub_both_modules(
    monkeypatch: pytest.MonkeyPatch,
    *,
    guard: Any | None,
    compiler: Any | None,
) -> None:
    monkeypatch.setattr(cmd_mod, "_load_ssrf_guard_module", lambda: guard)
    monkeypatch.setattr(cmd_mod, "_load_playbook_compiler_module", lambda: compiler)


def _make_sample_traces() -> list[dict[str, Any]]:
    return [
        {
            "ui_layout_fingerprint": "fp-match",
            "steps": [{"action": "click", "target": "submit"}],
        }
        for _ in range(3)
    ]


# ---------------------------------------------------------------------------
# 1. Registration & Auto-Discovery
# ---------------------------------------------------------------------------


def test_command_spec_discovered_and_exposes_all_subcommands() -> None:
    specs = discover_commands()
    if isinstance(specs, dict):
        names = set(specs.keys())
    else:
        names = {spec.name for spec in specs}
    assert "frontier-cul-hardening" in names

    parser = _build_parser()
    subparsers_actions = [
        a for a in parser._actions if isinstance(a, argparse._SubParsersAction)
    ]
    cmd_parser = subparsers_actions[0].choices["frontier-cul-hardening"]
    nested_actions = [
        a for a in cmd_parser._actions if isinstance(a, argparse._SubParsersAction)
    ]
    assert nested_actions, "frontier-cul-hardening must register subcommands"
    registered_subcommands = set(nested_actions[0].choices.keys())
    expected = {
        "platform-matrix",
        "ssrf-check",
        "compile-playbook",
        "tab-gate",
        "verify",
        "status",
    }
    assert expected.issubset(registered_subcommands)


# ---------------------------------------------------------------------------
# 2. Graceful Degradation When Sibling Modules Are Absent
# ---------------------------------------------------------------------------


def test_status_when_modules_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_both_modules(monkeypatch, guard=None, compiler=None)
    rc, payload = _invoke(["status", "--json"], capsys)
    assert rc == 0
    assert payload["ready"] is False
    assert payload["modules"]["platform_matrix_ssrf_guard"] is False
    assert payload["modules"]["cerebellum_playbook_compiler"] is False
    assert payload["platform_matrix"] is None
    assert payload["playbook_schema_version"] is None


@pytest.mark.parametrize(
    "argv",
    [
        ["platform-matrix", "--json"],
        ["ssrf-check", "https://public.example", "--json"],
        ["compile-playbook", "--traces-file", "missing.json", "--json"],
        ["tab-gate", "--tab-id", "tab_1", "--action", "status", "--json"],
    ],
)
def test_subcommands_degrade_with_exit_2_when_modules_missing(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
) -> None:
    _stub_both_modules(monkeypatch, guard=None, compiler=None)
    rc, payload = _invoke(argv, capsys)
    assert rc == 2
    assert payload["available"] is False


def test_verify_degrades_when_modules_missing(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_both_modules(monkeypatch, guard=None, compiler=None)

    rc_no_fail, payload_no_fail = _invoke(["verify", "--json"], capsys)
    assert rc_no_fail == 2
    assert payload_no_fail["ok"] is False
    assert payload_no_fail["available"] is False

    rc_fail, payload_fail = _invoke(["verify", "--json", "--fail-on-violation"], capsys)
    assert rc_fail == 1
    assert payload_fail["ok"] is False


# ---------------------------------------------------------------------------
# 3. End-to-End Behavior With Stub Modules
# ---------------------------------------------------------------------------


def test_status_ready_with_modules_present(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_both_modules(
        monkeypatch,
        guard=_make_fake_ssrf_guard(),
        compiler=_make_fake_playbook_compiler(),
    )
    rc, payload = _invoke(["status", "--json"], capsys)
    assert rc == 0
    assert payload["ready"] is True
    assert payload["modules"]["platform_matrix_ssrf_guard"] is True
    assert payload["modules"]["cerebellum_playbook_compiler"] is True
    assert payload["playbook_schema_version"] == "CerebellumPlaybookV1"
    assert isinstance(payload["platform_matrix"], dict)


def test_platform_matrix_forwards_os_override(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    matrix_calls: list[str | None] = []
    _stub_both_modules(
        monkeypatch,
        guard=_make_fake_ssrf_guard(matrix_calls=matrix_calls),
        compiler=_make_fake_playbook_compiler(),
    )
    rc, payload = _invoke(["platform-matrix", "--os", "linux", "--json"], capsys)
    assert rc == 0
    assert matrix_calls == ["linux"]
    assert payload["os"] == "linux"
    assert isinstance(payload["capabilities"], dict)


def test_ssrf_check_allowed_blocked_and_forwards_flags(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    ssrf_calls: list[dict[str, Any]] = []
    _stub_both_modules(
        monkeypatch,
        guard=_make_fake_ssrf_guard(ssrf_calls=ssrf_calls),
        compiler=_make_fake_playbook_compiler(),
    )

    rc_ok, payload_ok = _invoke(
        [
            "ssrf-check",
            "https://public.example/docs",
            "--redirect",
            "https://public.example/next",
            "--allow-loopback",
            "localhost",
            "--json",
        ],
        capsys,
    )
    assert rc_ok == 0
    assert payload_ok["allowed"] is True
    assert ssrf_calls[-1]["redirect_chain"] == ["https://public.example/next"]
    assert ssrf_calls[-1]["allow_loopback_hosts"] == ["localhost"]

    rc_blk, payload_blk = _invoke(
        [
            "ssrf-check",
            "https://public.example/go",
            "--redirect",
            "http://169.254.169.254/latest/meta-data/",
            "--json",
        ],
        capsys,
    )
    assert rc_blk == 1
    assert payload_blk["allowed"] is False


def test_compile_playbook_success_and_error_paths(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _stub_both_modules(
        monkeypatch,
        guard=_make_fake_ssrf_guard(),
        compiler=_make_fake_playbook_compiler(),
    )

    traces_file = tmp_path / "traces.json"
    traces_file.write_text(json.dumps(_make_sample_traces()), encoding="utf-8")
    out_file = tmp_path / "nested" / "playbook.json"

    rc, payload = _invoke(
        [
            "compile-playbook",
            "--traces-file",
            str(traces_file),
            "--playbook-id",
            "checkout_flow",
            "--min-repeats",
            "3",
            "--out",
            str(out_file),
            "--json",
        ],
        capsys,
    )
    assert rc == 0
    assert payload["playbook_id"] == "checkout_flow"
    assert out_file.exists()
    written = json.loads(out_file.read_text(encoding="utf-8"))
    assert written["playbook_id"] == "checkout_flow"

    # Missing file
    rc_missing, _ = _invoke(
        ["compile-playbook", "--traces-file", str(tmp_path / "nope.json"), "--json"],
        capsys,
    )
    assert rc_missing == 1

    # Invalid JSON
    bad_json = tmp_path / "bad.json"
    bad_json.write_text("{not valid json", encoding="utf-8")
    rc_bad, _ = _invoke(
        ["compile-playbook", "--traces-file", str(bad_json), "--json"], capsys
    )
    assert rc_bad == 1

    # Non-list JSON
    non_list = tmp_path / "dict.json"
    non_list.write_text(json.dumps({"not": "a list"}), encoding="utf-8")
    rc_dict, _ = _invoke(
        ["compile-playbook", "--traces-file", str(non_list), "--json"], capsys
    )
    assert rc_dict == 1

    # PlaybookCompilationError from compiler
    _stub_both_modules(
        monkeypatch,
        guard=_make_fake_ssrf_guard(),
        compiler=_make_fake_playbook_compiler(
            raise_on_compile=_FakePlaybookCompilationError("drift too high")
        ),
    )
    rc_err, _ = _invoke(
        ["compile-playbook", "--traces-file", str(traces_file), "--json"], capsys
    )
    assert rc_err == 1


def test_tab_gate_full_lifecycle_and_value_error(
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
    tmp_path: Path,
) -> None:
    _stub_both_modules(
        monkeypatch,
        guard=_make_fake_ssrf_guard(),
        compiler=_make_fake_playbook_compiler(),
    )
    state_file = tmp_path / "state" / "tab_gate.json"

    for action, extra in [
        ("register", ["--url", "https://public.example/checkout"]),
        ("pause", ["--wall-type", "payment", "--reason", "checkout"]),
        ("approve", ["--approver", "operator"]),
        ("resume", []),
        ("abort", ["--reason", "done"]),
        ("status", []),
    ]:
        rc, payload = _invoke(
            [
                "tab-gate",
                "--tab-id",
                "tab_42",
                "--action",
                action,
                "--state-file",
                str(state_file),
                *extra,
                "--json",
            ],
            capsys,
        )
        assert rc == 0, f"action={action} failed"
        assert payload["ok"] is True
        assert payload["action"] == action
        assert payload["tab_id"] == "tab_42"
        assert state_file.exists()

    persisted = json.loads(state_file.read_text(encoding="utf-8"))
    assert "tab_42" in persisted["tabs"]
    assert persisted["tabs"]["tab_42"]["state"] == "aborted"

    # Triggering ValueError on an unknown tab_id -> exit 1
    rc_err, payload_err = _invoke(
        [
            "tab-gate",
            "--tab-id",
            "unknown_tab",
            "--action",
            "pause",
            "--state-file",
            str(state_file),
            "--json",
        ],
        capsys,
    )
    assert rc_err == 1
    assert payload_err["ok"] is False


def test_verify_passes_all_invariants_and_records_telemetry(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_both_modules(
        monkeypatch,
        guard=_make_fake_ssrf_guard(),
        compiler=_make_fake_playbook_compiler(),
    )
    telemetry_calls: list[dict[str, Any]] = []
    monkeypatch.setattr(
        cmd_mod,
        "_emit_cli_activation",
        lambda **kwargs: telemetry_calls.append(kwargs),
    )

    rc, payload = _invoke(["verify", "--json", "--fail-on-violation"], capsys)
    assert rc == 0
    assert payload["ok"] is True
    assert payload["available"] is True
    assert payload["violations"] == []
    assert HEX64_RE.match(payload["receipt_sha256"])
    assert len(telemetry_calls) == 1
    assert telemetry_calls[0].get("phase") == "verify"
    assert telemetry_calls[0].get("receipt_id") == payload["receipt_sha256"]


def test_verify_violation_exit_codes(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    _stub_both_modules(
        monkeypatch,
        guard=_make_fake_ssrf_guard(break_platform_honesty=True),
        compiler=_make_fake_playbook_compiler(),
    )

    rc_fail, payload_fail = _invoke(
        ["verify", "--json", "--fail-on-violation"], capsys
    )
    assert rc_fail == 1
    assert payload_fail["ok"] is False
    assert payload_fail["violations"]

    rc_soft, payload_soft = _invoke(["verify", "--json"], capsys)
    assert rc_soft == 0
    assert payload_soft["ok"] is False
    assert payload_soft["violations"]


# ---------------------------------------------------------------------------
# 4. Static AST Reachability Check
# ---------------------------------------------------------------------------


def test_static_ast_imports_sibling_cul_modules() -> None:
    source = CMD_SOURCE_PATH.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(CMD_SOURCE_PATH))

    imported_from_cul: set[str] = set()
    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom) and node.module == "fractalpus.cul":
            for alias in node.names:
                imported_from_cul.add(alias.name)

    assert "platform_matrix_ssrf_guard" in imported_from_cul
    assert "cerebellum_playbook_compiler" in imported_from_cul
