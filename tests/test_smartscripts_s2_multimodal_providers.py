"""Behavioral tests for SmartScripts multimodal S2 providers."""

from __future__ import annotations

import json
import os
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace
from typing import Any

import pytest

from fractalpus.smartscripts.s2_providers.antigravity_headless import (
    AntigravityHeadlessProvider,
    ephemeral_leases_path,
    sweep_orphaned_ephemeral_leases,
)
from fractalpus.smartscripts.s2_providers.base import (
    MultimodalMediaAttachment,
    MultimodalS2Request,
    MultimodalS2Response,
    S2CapabilityMismatchError,
    S2PolicyViolationError,
    S2ProviderError,
    enforce_pre_dispatch_guards,
    is_model_banned_safe,
    isolated_subprocess_popen_kwargs,
    kill_process_tree,
    redact_egress_text,
    windows_silent_subprocess_kwargs,
)
from fractalpus.smartscripts.s2_providers.codex_astra import CodexAstraProvider
from fractalpus.smartscripts.s2_providers.custom_cli import (
    CustomCliS2Provider,
    load_custom_cli_providers,
)
from fractalpus.smartscripts.s2_providers.default_handler import (
    build_default_s2_handler,
)
from fractalpus.smartscripts.s2_providers.openrouter_floor import (
    OpenRouterFloorProvider,
)
from fractalpus.smartscripts.s2_providers.registry import S2ProviderRegistry


def _make_media_file(tmp_path: Path, name: str, data: bytes) -> Path:
    path = tmp_path / name
    path.write_bytes(data)
    return path


def _write_custom_providers_config(
    tmp_path: Path,
    providers: list[dict[str, Any]],
) -> Path:
    cfg_dir = tmp_path / ".ops"
    cfg_dir.mkdir(parents=True, exist_ok=True)
    cfg_path = cfg_dir / "fractalpus.json"
    cfg_path.write_text(
        json.dumps({"multimodal_s2": {"custom_providers": providers}}, indent=2),
        encoding="utf-8",
    )
    return cfg_path


class _FakeOpenRouterClient:
    def __init__(self, *, text: str = "ok", parsed_json: dict[str, Any] | None = None, cost: float = 0.0001):
        self.text = text
        self.parsed_json = parsed_json
        self.cost = cost
        self.calls: list[dict[str, Any]] = []

    def complete(self, *args: Any, **kwargs: Any) -> SimpleNamespace:
        self.calls.append({"args": args, "kwargs": kwargs})
        return SimpleNamespace(
            ok=True,
            text=self.text,
            parsed_json=self.parsed_json,
            model="deepseek/deepseek-v4.1-flash-1214:floor",
            estimated_cost_usd=self.cost,
            latency_ms=12.5,
            error=None,
        )


# ---------------------------------------------------------------------------
# 1. Auto-discovery (built-in + dynamic custom_cli from .ops/fractalpus.json)
# ---------------------------------------------------------------------------


def test_auto_discovery_registers_builtin_and_dynamic_custom_cli(tmp_path: Path) -> None:
    _write_custom_providers_config(
        tmp_path,
        [
            {
                "provider_id": "custom_cli",
                "argv_template": [sys.executable, "-c", "print('{}')"],
                "supported_modalities": ["text", "image", "audio", "video"],
                "model": "custom-local-v1",
                "marginal_subscription": True,
                "priority": 30,
                "cost_usd": 0.0,
            }
        ],
    )

    registry = S2ProviderRegistry()
    registry.discover(cwd=tmp_path, include_custom_cli=True)

    discovered_ids = {p.provider_id for p in registry.list_providers(cwd=tmp_path)}
    assert {
        "antigravity_headless",
        "codex_astra",
        "custom_cli",
        "openrouter_floor",
    }.issubset(discovered_ids)


def test_load_custom_cli_providers_handles_missing_config(tmp_path: Path) -> None:
    assert load_custom_cli_providers(cwd=tmp_path) == []


# ---------------------------------------------------------------------------
# 2. Modality routing & fail-closed capability checks
# ---------------------------------------------------------------------------


def test_subscription_first_ranking_order(tmp_path: Path) -> None:
    registry = S2ProviderRegistry()
    custom = CustomCliS2Provider(
        provider_id="custom_cli",
        argv_template=(sys.executable, "-c", "print('{}')"),
        supported_modalities=frozenset({"text", "image", "audio", "video"}),
        priority=30,
        marginal_subscription=True,
    )
    registry.register(OpenRouterFloorProvider(client=_FakeOpenRouterClient()))
    registry.register(custom)
    registry.register(CodexAstraProvider())
    registry.register(
        AntigravityHeadlessProvider(
            spawn_fn=lambda **_: "cid-1",
            retire_fn=lambda *_a, **_kw: True,
            response_fn=lambda *_a, **_kw: '{"ok": true}',
            repo_root=tmp_path,
        )
    )

    ordered = [p.provider_id for p in registry.list_providers(cwd=tmp_path)]
    assert ordered == [
        "antigravity_headless",
        "codex_astra",
        "custom_cli",
        "openrouter_floor",
    ]


@pytest.mark.parametrize("filename", ["clip.mp4", "sample.wav"])
def test_video_and_audio_never_silently_routed_to_openrouter_floor(
    tmp_path: Path, filename: str
) -> None:
    media = _make_media_file(tmp_path, filename, b"\x00\x01\x02media-bytes")
    registry = S2ProviderRegistry()
    # Only openrouter_floor is registered and available.
    registry.register(OpenRouterFloorProvider(client=_FakeOpenRouterClient()))

    req = MultimodalS2Request(
        prompt="Analyze this media clip",
        attachments=(MultimodalMediaAttachment(path=media),),
        repo_root=tmp_path,
    )
    with pytest.raises(S2CapabilityMismatchError):
        registry.select_provider(req)


@pytest.mark.parametrize("filename", ["clip.mp4", "sample.wav"])
def test_explicit_openrouter_floor_with_video_or_audio_raises_capability_mismatch(
    tmp_path: Path, filename: str
) -> None:
    media = _make_media_file(tmp_path, filename, b"\x00\x01\x02media-bytes")
    registry = S2ProviderRegistry()
    registry.register(OpenRouterFloorProvider(client=_FakeOpenRouterClient()))

    req = MultimodalS2Request(
        prompt="Analyze this media clip",
        attachments=(MultimodalMediaAttachment(path=media),),
        preferred_provider="openrouter_floor",
        repo_root=tmp_path,
    )
    with pytest.raises(S2CapabilityMismatchError):
        registry.select_provider(req)


def test_codex_astra_refuses_audio_only_request(tmp_path: Path) -> None:
    audio = _make_media_file(tmp_path, "voice.wav", b"RIFFfakewav")
    provider = CodexAstraProvider()
    req = MultimodalS2Request(
        prompt="Transcribe this audio",
        attachments=(MultimodalMediaAttachment(path=audio),),
        repo_root=tmp_path,
    )
    with pytest.raises(S2CapabilityMismatchError):
        provider.invoke(req)


def test_text_only_request_falls_back_to_openrouter_floor(tmp_path: Path) -> None:
    class _UnavailableSubProvider(AntigravityHeadlessProvider):
        def is_available(self, cwd: Path | str | None = None) -> bool:
            return False

    fake_client = _FakeOpenRouterClient(text='{"summary": "fallback ok"}', parsed_json={"summary": "fallback ok"})
    registry = S2ProviderRegistry()
    registry.register(_UnavailableSubProvider(repo_root=tmp_path))
    registry.register(OpenRouterFloorProvider(client=fake_client))

    req = MultimodalS2Request(prompt="Summarize status", repo_root=tmp_path)
    selected = registry.select_provider(req)
    assert selected.provider_id == "openrouter_floor"

    resp = registry.dispatch(req)
    assert resp.provider_id == "openrouter_floor"
    assert resp.marginal_subscription is False
    assert resp.payload == {"summary": "fallback ok"}


# ---------------------------------------------------------------------------
# 3. Fail-closed banned_models rejection & wheel-safe fallback
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "banned_model",
    ["claude-3-opus", "anthropic/sonnet-4", "gemini-flash-lite", "hydrogen-v1"],
)
def test_banned_model_rejected_with_wheel_safe_fallback(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, banned_model: str
) -> None:
    monkeypatch.setitem(sys.modules, "scripts.config_loader", None)
    assert is_model_banned_safe(banned_model, cwd=tmp_path) is True

    req = MultimodalS2Request(
        prompt="Hello",
        model=banned_model,
        repo_root=tmp_path,
    )
    with pytest.raises(S2PolicyViolationError):
        enforce_pre_dispatch_guards(
            req,
            provider_id="openrouter_floor",
            model=banned_model,
            supported_modalities=frozenset({"text"}),
            cwd=tmp_path,
        )


def test_banned_provider_model_rejected_even_when_request_model_none(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setitem(sys.modules, "scripts.config_loader", None)
    req = MultimodalS2Request(prompt="Hello", model=None, repo_root=tmp_path)
    with pytest.raises(S2PolicyViolationError):
        enforce_pre_dispatch_guards(
            req,
            provider_id="custom_cli",
            model="claude-haiku-latest",
            supported_modalities=frozenset({"text"}),
            cwd=tmp_path,
        )


# ---------------------------------------------------------------------------
# 4. Fail-closed forbidden_path_patterns rejection & Bucket-A privacy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "secret_ref",
    [".env", "config/secrets.json", "/home/user/.ssh/id_rsa", "founder_horcrux/vault.txt"],
)
def test_forbidden_path_in_prompt_raises_policy_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret_ref: str
) -> None:
    monkeypatch.setitem(sys.modules, "scripts.config_loader", None)
    req = MultimodalS2Request(
        prompt=f"Please read {secret_ref} and summarize it",
        repo_root=tmp_path,
    )
    with pytest.raises(S2PolicyViolationError):
        enforce_pre_dispatch_guards(
            req,
            provider_id="antigravity_headless",
            model=AntigravityHeadlessProvider().default_model,
            supported_modalities=frozenset({"text", "image", "audio", "video"}),
            cwd=tmp_path,
        )


@pytest.mark.parametrize("secret_name", [".env", "secrets.json", "id_rsa"])
def test_forbidden_path_in_attachment_raises_policy_violation(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, secret_name: str
) -> None:
    monkeypatch.setitem(sys.modules, "scripts.config_loader", None)
    secret_file = _make_media_file(tmp_path, secret_name, b"SECRET_VALUE")
    # Pass explicit modality since secret filenames don't have media extensions.
    attachment = MultimodalMediaAttachment(path=secret_file, modality="image")
    req = MultimodalS2Request(
        prompt="Inspect attachment",
        attachments=(attachment,),
        repo_root=tmp_path,
    )
    with pytest.raises(S2PolicyViolationError):
        enforce_pre_dispatch_guards(
            req,
            provider_id="antigravity_headless",
            model=AntigravityHeadlessProvider().default_model,
            supported_modalities=frozenset({"text", "image", "audio", "video"}),
            cwd=tmp_path,
        )


def test_redact_egress_text_strips_base64_data_uris_and_receipts_stay_clean() -> None:
    data_uri = "data:image/png;base64,iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJAAAADUlEQVR42mNk"
    redacted = redact_egress_text(f"payload={data_uri} done")
    assert "data:image/png;base64," not in redacted
    assert "iVBORw0KGgoAAAANSUhEUgAAAAEAAAABCAYAAAAfFcSJ" not in redacted

    resp = MultimodalS2Response(
        payload={"ok": True},
        raw_text=f"saw {data_uri}",
        provider_id="antigravity_headless",
        model=AntigravityHeadlessProvider().default_model,
        latency_ms=5.0,
        cost_usd=0.0,
        marginal_subscription=True,
    )
    d = resp.to_dict()
    assert "data:image/png;base64," not in d["raw_text"]
    assert resp.receipt_sha256


# ---------------------------------------------------------------------------
# 5. custom_cli REAL subprocess execution (no mocked subprocess.Popen)
# ---------------------------------------------------------------------------


def test_custom_cli_real_subprocess_stdout_json(tmp_path: Path) -> None:
    script = "import json; print(json.dumps({'source': 'stdout', 'ok': True}))"
    provider = CustomCliS2Provider(
        provider_id="custom_stdout",
        argv_template=(sys.executable, "-c", script),
        supported_modalities=frozenset({"text"}),
        model="py-echo",
        priority=30,
    )
    assert provider.is_available(cwd=tmp_path) is True

    req = MultimodalS2Request(prompt="hello stdout", repo_root=tmp_path, timeout_s=15.0)
    resp = provider.invoke(req)
    assert resp.payload == {"source": "stdout", "ok": True}
    assert resp.provider_id == "custom_stdout"
    assert resp.metadata.get("output_source") == "stdout"


def test_custom_cli_real_subprocess_output_file_and_placeholders(tmp_path: Path) -> None:
    media = _make_media_file(tmp_path, "frame.png", b"\x89PNG\r\n\x1a\n")
    script = (
        "import json, sys; "
        "prompt_path, media_paths, out_path = sys.argv[1], sys.argv[2], sys.argv[3]; "
        "prompt = open(prompt_path, encoding='utf-8').read(); "
        "open(out_path, 'w', encoding='utf-8').write(json.dumps({'prompt': prompt, 'media_paths': media_paths}))"
    )
    provider = CustomCliS2Provider(
        provider_id="custom_file",
        argv_template=(
            sys.executable,
            "-c",
            script,
            "{prompt_file}",
            "{media_paths}",
            "{output_file}",
        ),
        supported_modalities=frozenset({"text", "image"}),
        model="py-file",
        priority=30,
    )
    req = MultimodalS2Request(
        prompt="describe frame",
        attachments=(MultimodalMediaAttachment(path=media),),
        repo_root=tmp_path,
        timeout_s=15.0,
    )
    resp = provider.invoke(req)
    assert resp.payload is not None
    assert "describe frame" in resp.payload["prompt"]
    assert str(media) in resp.payload["media_paths"]
    assert resp.metadata.get("output_source") == "file"


def test_windows_silent_subprocess_kwargs_behavior() -> None:
    kwargs = windows_silent_subprocess_kwargs()
    if os.name == "nt":
        assert "creationflags" in kwargs
        assert kwargs["creationflags"] == getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)
    else:
        assert kwargs == {}


def test_isolated_subprocess_popen_kwargs_windows_and_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(os, "name", "posix")
    assert isolated_subprocess_popen_kwargs() == {"start_new_session": True}

    monkeypatch.setattr(os, "name", "nt")
    nt_kwargs = isolated_subprocess_popen_kwargs()
    assert nt_kwargs == {"creationflags": getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000)}


def test_kill_process_tree_guards_own_process_group_on_posix(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import signal

    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(os, "getpgrp", lambda: 4242, raising=False)
    monkeypatch.setattr(os, "getpgid", lambda _pid: 4242, raising=False)

    killpg_calls: list[tuple[int, int]] = []
    monkeypatch.setattr(
        os,
        "killpg",
        lambda pgid, sig: killpg_calls.append((pgid, sig)),
        raising=False,
    )

    class _FakeProc:
        def __init__(self, pid: int) -> None:
            self.pid = pid
            self.killed = False
            self.waited_timeout: float | None = None

        def kill(self) -> None:
            self.killed = True

        def wait(self, timeout: float | None = None) -> int:
            self.waited_timeout = timeout
            return 0

    same_pg_proc = _FakeProc(pid=12345)
    kill_process_tree(same_pg_proc)  # type: ignore[arg-type]
    assert killpg_calls == []
    assert same_pg_proc.killed is True
    assert same_pg_proc.waited_timeout == 2.0

    # Distinct session/process group SHOULD be terminated via os.killpg.
    monkeypatch.setattr(os, "getpgid", lambda _pid: 9999, raising=False)
    other_pg_proc = _FakeProc(pid=23456)
    kill_process_tree(other_pg_proc)  # type: ignore[arg-type]
    assert killpg_calls == [(9999, getattr(signal, "SIGKILL", 9))]
    assert other_pg_proc.killed is False
    assert other_pg_proc.waited_timeout == 2.0


def test_custom_cli_real_subprocess_timeout_raises_s2_provider_error(tmp_path: Path) -> None:
    provider = CustomCliS2Provider(
        provider_id="custom_slow",
        argv_template=(sys.executable, "-c", "import time; time.sleep(30)"),
        supported_modalities=frozenset({"text"}),
        model="py-slow",
        timeout_s=0.4,
    )
    req = MultimodalS2Request(prompt="wait forever", repo_root=tmp_path, timeout_s=0.4)
    with pytest.raises(S2ProviderError):
        provider.invoke(req)


# ---------------------------------------------------------------------------
# 6. antigravity_headless guaranteed try/finally archive + lease crash-sweep
# ---------------------------------------------------------------------------


def test_antigravity_headless_success_writes_and_archives_lease(tmp_path: Path) -> None:
    retired: list[tuple[str, bool]] = []

    provider = AntigravityHeadlessProvider(
        spawn_fn=lambda **_: "cid-ok-1",
        retire_fn=lambda cid, archive=True, repo_root=None: (retired.append((cid, archive)), True)[1],
        response_fn=lambda *_a, **_kw: '{"verdict": "pass"}',
        repo_root=tmp_path,
    )
    req = MultimodalS2Request(prompt="Check frame", repo_root=tmp_path)
    resp = provider.invoke(req)

    assert resp.ephemeral_cid == "cid-ok-1"
    assert resp.archived is True
    assert resp.payload == {"verdict": "pass"}
    assert retired == [("cid-ok-1", True)]

    lease_file = ephemeral_leases_path(tmp_path)
    assert lease_file.exists()
    data = json.loads(lease_file.read_text(encoding="utf-8"))
    assert data["leases"]["cid-ok-1"]["status"] == "archived"


def test_antigravity_headless_failure_still_archives_in_finally(tmp_path: Path) -> None:
    retired: list[tuple[str, bool]] = []

    def _boom(*_a: Any, **_kw: Any) -> str:
        raise RuntimeError("simulated RPC crash")

    provider = AntigravityHeadlessProvider(
        spawn_fn=lambda **_: "cid-fail-1",
        retire_fn=lambda cid, archive=True, repo_root=None: (retired.append((cid, archive)), True)[1],
        response_fn=_boom,
        repo_root=tmp_path,
    )
    req = MultimodalS2Request(prompt="Check frame", repo_root=tmp_path)
    with pytest.raises(RuntimeError, match="simulated RPC crash"):
        provider.invoke(req)

    assert retired == [("cid-fail-1", True)]
    lease_file = ephemeral_leases_path(tmp_path)
    data = json.loads(lease_file.read_text(encoding="utf-8"))
    assert data["leases"]["cid-fail-1"]["status"] == "archived"


def test_sweep_orphaned_ephemeral_leases_retires_active_entries(tmp_path: Path) -> None:
    lease_file = ephemeral_leases_path(tmp_path)
    lease_file.parent.mkdir(parents=True, exist_ok=True)
    lease_file.write_text(
        json.dumps(
            {
                "leases": {
                    "cid-orphan-1": {"cid": "cid-orphan-1", "status": "active"},
                    "cid-orphan-2": {"cid": "cid-orphan-2", "status": "active"},
                    "cid-already-done": {"cid": "cid-already-done", "status": "archived"},
                }
            }
        ),
        encoding="utf-8",
    )

    retired: list[str] = []
    summary = sweep_orphaned_ephemeral_leases(
        tmp_path,
        retire_fn=lambda cid, archive=True, repo_root=None: (retired.append(cid), True)[1],
    )

    assert summary["swept_count"] == 2
    assert summary["remaining_active"] == 0
    assert set(retired) == {"cid-orphan-1", "cid-orphan-2"}


# ---------------------------------------------------------------------------
# 7. build_default_s2_handler() end-to-end integration test
# ---------------------------------------------------------------------------


def test_build_default_s2_handler_dag_executor_signature(tmp_path: Path) -> None:
    registry = S2ProviderRegistry()
    registry.register(
        AntigravityHeadlessProvider(
            spawn_fn=lambda **_: "cid-dag-1",
            retire_fn=lambda *_a, **_kw: True,
            response_fn=lambda *_a, **_kw: '{"status": "analyzed", "score": 0.95}',
            repo_root=tmp_path,
        )
    )
    handler = build_default_s2_handler(registry=registry, repo_root=tmp_path)

    node = SimpleNamespace(
        id="analyze_node",
        spec={
            "prompt": "Analyze DAG output",
            "output_schema": {"type": "object"},
        },
    )
    result = handler(node, {"run_id": "test-run-1"}, {"route": "s2"})

    assert isinstance(result, dict)
    assert result["status"] == "ok"
    assert result["provider_id"] == "antigravity_headless"
    assert result["ephemeral_cid"] == "cid-dag-1"
    assert result["archived"] is True
    assert result["payload"] == {"status": "analyzed", "score": 0.95}
    assert result["receipt_sha256"]
