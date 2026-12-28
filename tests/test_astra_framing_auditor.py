"""Behavioral tests for fractalpus.quality.astra_framing_auditor and dispatcher wiring."""

from __future__ import annotations

import json
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.astra_pool import dispatcher
from fractalpus.quality import astra_framing_auditor as auditor


class _FakeJevGates:
    def __init__(self, *, effort: str = "high", fail: bool = False) -> None:
        self.calls: list[dict[str, Any]] = []
        self._effort = effort
        self._fail = fail

    def resolve_proportional_sniper_effort(self, **kwargs: Any) -> dict[str, Any]:
        self.calls.append(dict(kwargs))
        if self._fail:
            raise RuntimeError("offline_no_key")
        return {"effort": self._effort, "reason": "fake_live_triage", "fallback_used": False}


class _UnavailablePortable:
    def discover_codex_exe(self) -> Path:
        raise FileNotFoundError("codex not installed")


def test_resolve_astra_model_slug_uses_config_loader_ssot() -> None:
    slug = auditor.resolve_astra_model_slug()
    assert isinstance(slug, str) and slug.strip()
    source = Path(auditor.__file__).read_text(encoding="utf-8")
    assert '"gpt-6.3-astra"' not in source
    assert "'gpt-6.3-astra'" not in source


def test_validate_pass_budget_enforces_single_pass_cap() -> None:
    assert auditor.validate_pass_budget(1) == auditor.MAX_FRAMING_AUDIT_PASSES
    for invalid in (0, -1, 2, 5, True, False):
        with pytest.raises(ValueError):
            auditor.validate_pass_budget(invalid)  # type: ignore[arg-type]


def test_run_jev_framing_triage_defaults_to_auto_and_falls_back_offline() -> None:
    gates = _FakeJevGates(effort="xhigh")
    triage = auditor.run_jev_framing_triage(
        target_kind="wave_plan",
        summary_text="Plan replaces live checks with mocks.",
        files=["fractalpus/quality/astra_framing_auditor.py"],
        jev_gates_module=gates,
    )
    assert gates.calls
    assert gates.calls[0]["live"] == "auto"
    assert gates.calls[0]["live"] is not False
    assert triage["invoked"] is True
    assert triage["effort"] == "xhigh"
    assert triage["fallback_used"] is False

    failing_gates = _FakeJevGates(fail=True)
    degraded = auditor.run_jev_framing_triage(
        target_kind="wave_plan",
        summary_text="Offline run",
        jev_gates_module=failing_gates,
    )
    assert failing_gates.calls[0]["live"] == "auto"
    assert degraded["invoked"] is True
    assert degraded["fallback_used"] is True
    assert degraded["effort"] == "high"
    assert "offline_no_key" in degraded["reason"]


def test_parse_framing_audit_report_json_and_markdown() -> None:
    json_report = """Verdict: PASS
```json
{
  "verdict": "PASS",
  "findings": [
    {
      "category": "proxy_substitution",
      "severity": "P1",
      "title": "Regex substitutes for behavioral check",
      "evidence": "plan.md uses substring matching instead of executing the CLI.",
      "reframe": "Run the real command and inspect exit code plus JSON output."
    }
  ]
}
```"""
    verdict, findings = auditor.parse_framing_audit_report(json_report)
    assert verdict == "CHALLENGE"
    assert findings
    assert findings[0].category == "proxy_substitution"
    assert findings[0].severity == "P1"
    assert "Regex substitutes" in findings[0].title

    md_report = (
        "Verdict: CHALLENGE\n"
        "1. [P0] Hidden assumption: assumes Codex CLI is always installed locally.\n"
        "2. [P2] Architectural framing: boundary between dispatcher and receipt store is blurry.\n"
    )
    md_verdict, md_findings = auditor.parse_framing_audit_report(md_report)
    assert md_verdict == "CHALLENGE"
    categories = {f.category for f in md_findings}
    assert "hidden_assumption" in categories
    assert "architectural_framing" in categories


def test_graceful_degradation_when_codex_unavailable_with_honest_receipt(tmp_path: Path) -> None:
    gates = _FakeJevGates(effort="medium")
    receipt_file = tmp_path / "framing_receipt.json"
    result = auditor.audit_major_pr_framing(
        pr_ref="#3333",
        diff_summary="Adds framing-challenge audit orchestrator.",
        repo_root=tmp_path,
        files=["fractalpus/quality/astra_framing_auditor.py"],
        receipt_path=receipt_file,
        jev_gates_module=gates,
        portable_module=_UnavailablePortable(),
    )
    assert result.ok is False
    assert result.status == "degraded"
    assert result.verdict == "DEGRADED"
    assert result.codex_available is False
    assert result.degraded is True
    assert result.degradation_reason == "codex_cli_unavailable"
    assert result.passes_used == 0
    assert result.max_passes == 1
    assert receipt_file.is_file()
    persisted = json.loads(receipt_file.read_text(encoding="utf-8"))
    assert persisted["status"] == "degraded"
    assert persisted["codex_available"] is False
    assert persisted["jev_triage"]["live_mode"] == "auto"


def test_dispatcher_audit_wave_plan_framing_invokes_live_jev_and_emits_findings(tmp_path: Path) -> None:
    gates = _FakeJevGates(effort="high")
    seen_calls: list[dict[str, Any]] = []

    def fake_codex_runner(payload: dict[str, Any]) -> dict[str, Any]:
        seen_calls.append(dict(payload))
        return {
            "exit_code": 0,
            "report_text": (
                "Verdict: CHALLENGE\n"
                "1. [P1] Proxy substitution: plan measures line count instead of live wiring.\n"
            ),
        }

    receipt = dispatcher.audit_wave_plan_framing(
        repo_root=tmp_path,
        wave_id="rev57-test",
        plan_text="Wave plan for cross-family framing audits.",
        files=["fractalpus/astra_pool/dispatcher.py"],
        receipt_path=tmp_path / "wave_framing.json",
        codex_runner=fake_codex_runner,
        jev_gates_module=gates,
    )
    assert receipt["ok"] is True
    assert receipt["status"] == "completed"
    assert receipt["verdict"] == "CHALLENGE"
    assert receipt["passes_used"] == 1
    assert receipt["max_passes"] == 1
    assert gates.calls and gates.calls[0]["live"] == "auto"
    assert gates.calls[0]["live"] is not False
    assert seen_calls and seen_calls[0]["max_passes"] == 1
    assert seen_calls[0]["model"] == auditor.resolve_astra_model_slug(tmp_path)
    assert receipt["findings"]
    assert receipt["findings"][0]["category"] == "proxy_substitution"
    assert Path(receipt["receipt_path"]).is_file()


def test_dispatcher_run_one_never_passes_none_as_live_jev(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    gates = _FakeJevGates(effort="low")
    fake_portable = SimpleNamespace(
        DEFAULT_EFFORT="medium",
        jev_gates=gates,
        _collect_git_diff=lambda _cwd: (["a.py"], "diff --git a/a.py b/a.py"),
        build_codex_argv=lambda **kwargs: ["python", "-c", "pass"],
        _kill_process_tree=lambda _proc: None,
    )

    class _FakeProc:
        returncode = 0

        def __enter__(self) -> _FakeProc:
            return self

        def __exit__(self, *_: Any) -> None:
            return None

        def communicate(self, *_args: Any, **_kwargs: Any) -> tuple[bytes, bytes]:
            return (b"", b"")

        def poll(self) -> int:
            return 0

        def kill(self) -> None:
            return None

    monkeypatch.setattr(dispatcher.subprocess, "Popen", lambda *a, **kw: _FakeProc())
    mission = dispatcher.AstraMissionSpec(
        slot="s1",
        mode="audit",
        cwd=tmp_path,
        prompt="Test prompt",
        output_path=tmp_path / "out.md",
        effort="auto",
    )
    dispatcher._run_one(
        mission,
        fake_portable,  # type: ignore[arg-type]
        Path("codex"),
        tmp_path / "ledger.jsonl",
        "wave-test",
        live_jev=None,  # type: ignore[arg-type]
    )
    assert gates.calls
    assert gates.calls[0]["live"] == "auto"
