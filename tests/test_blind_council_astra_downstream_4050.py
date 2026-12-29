"""Regression tests for #4050: blind-council Astra script resolution in downstream repos."""
from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

from fractalpus.smartscripts.nozzles import blind_council


class _FakeOpenRouterClient:
    """Minimal stub client for non-Astra lenses."""

    def chat(self, **kwargs: Any) -> dict[str, Any]:
        return {
            "text": "Structured memo from stub OpenRouter lens.",
            "model": blind_council.OPENROUTER_DEEPSEEK_V41_1214_MODEL,
            "prompt_tokens": 10,
            "completion_tokens": 12,
            "cost_usd": 0.0,
        }


def test_resolve_astra_script_path_in_standalone_downstream_repo(tmp_path: Path) -> None:
    """A standalone downstream repo with no local scripts/ resolves the packaged script."""
    downstream_repo = tmp_path / "standalone-downstream-repo"
    downstream_repo.mkdir()
    assert not (downstream_repo / "scripts").exists()

    resolved = blind_council._resolve_astra_script_path(downstream_repo)
    assert resolved is not None
    assert resolved.is_file()
    assert resolved.name == "invoke_astra_portable.py"


def test_resolve_astra_script_path_prefers_local_repo_override(tmp_path: Path) -> None:
    """If a repo defines its own scripts/invoke_astra_portable.py, it takes priority."""
    local_repo = tmp_path / "repo-with-local-script"
    local_script = local_repo / "scripts" / "invoke_astra_portable.py"
    local_script.parent.mkdir(parents=True)
    local_script.write_text("# local override\n", encoding="utf-8")

    resolved = blind_council._resolve_astra_script_path(local_repo)
    assert resolved == local_script


def test_blind_council_include_astra_invokes_packaged_script_in_downstream_repo(
    tmp_path: Path,
    monkeypatch: Any,
) -> None:
    """Running blind-council with include_astra=True in a downstream repo invokes packaged Astra."""
    downstream_repo = tmp_path / "downstream-app"
    downstream_repo.mkdir()
    assert not (downstream_repo / "scripts").exists()

    captured_calls: list[dict[str, Any]] = []

    def _fake_subprocess_run(cmd: list[str], **kwargs: Any) -> subprocess.CompletedProcess[str]:
        captured_calls.append({"cmd": list(cmd), "cwd": kwargs.get("cwd")})
        if "--output" in cmd:
            out_idx = cmd.index("--output") + 1
            Path(cmd[out_idx]).write_text("Cross-family Astra review memo.", encoding="utf-8")
        return subprocess.CompletedProcess(args=cmd, returncode=0, stdout="ok", stderr="")

    monkeypatch.setattr(blind_council.subprocess, "run", _fake_subprocess_run)

    result = blind_council.run_blind_council(
        question="Should we ship this architecture?",
        repo_root=downstream_repo,
        client=_FakeOpenRouterClient(),
        include_astra=True,
        codex_available=True,
    )

    assert len(captured_calls) == 1
    invoked_script = Path(captured_calls[0]["cmd"][1])
    assert invoked_script.is_file()
    assert invoked_script.name == "invoke_astra_portable.py"
    assert captured_calls[0]["cwd"] == str(downstream_repo)

    astra_lenses = [
        rec for rec in result["lens_receipts"] if rec.get("backend") == "astra"
    ]
    assert len(astra_lenses) == 1
    assert astra_lenses[0]["ok"] is True
    assert astra_lenses[0].get("backend_fallback_reason") != "astra_script_missing"
    for rec in result["lens_receipts"]:
        assert rec.get("backend_fallback_reason") != "astra_script_missing"
