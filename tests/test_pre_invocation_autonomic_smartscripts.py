"""Behavioral tests for smartscript_reflex PreInvocation cell and do_router auto-compose."""

from __future__ import annotations

import hashlib
import hmac
import importlib
import json
import socket
import sys
import time
import urllib.request
from pathlib import Path
from typing import Any

import pytest

from fractalpus.do_router import DoRouter, dispatch_do
from fractalpus.smartscripts import autonomic_compose_hook

WORKTREE_ROOT = Path(__file__).resolve().parent.parent


def _load_reflex_cell():
    if str(WORKTREE_ROOT) not in sys.path:
        sys.path.insert(0, str(WORKTREE_ROOT))
    return importlib.import_module("hooks.pre_invocation_cells.smartscript_reflex")


def _forbid_network(monkeypatch: pytest.MonkeyPatch) -> None:
    def _boom(*_args: Any, **_kwargs: Any) -> None:
        raise AssertionError("network forbidden")

    monkeypatch.setattr(socket, "create_connection", _boom)
    monkeypatch.setattr(urllib.request, "urlopen", _boom)


def _verify_hmac_signature(receipt: dict[str, Any], secret_key: str) -> bool:
    sig = receipt.get("signature")
    if not isinstance(sig, str) or not sig:
        return False
    unsigned = {k: v for k, v in receipt.items() if k != "signature"}
    canonical = json.dumps(
        unsigned,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
        default=str,
    ).encode("utf-8")
    expected = hmac.new(secret_key.encode("utf-8"), canonical, hashlib.sha256).hexdigest()
    return hmac.compare_digest(sig, expected)


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data), encoding="utf-8")
    return path


def _fake_suggestion(intent: str = "fetch data and build report") -> dict[str, Any]:
    return {
        "matched": True,
        "intent": intent,
        "summary": "Composable 2-step SmartScript (port_graph): fetch_pack -> report_pack",
        "command": "fractalpus smartscript compose --intent 'fetch data and build report'",
        "pack_ids": ["fetch_pack", "report_pack"],
        "edges": [],
        "layers": [["fetch_pack"], ["report_pack"]],
        "estimated_cost_usd": 0.0,
        "estimated_latency_ms": 2.5,
        "solve_ms": 0.4,
        "tier_used": "s0",
    }


# ---------------------------------------------------------------------------
# hooks/pre_invocation_cells/smartscript_reflex.py
# ---------------------------------------------------------------------------


def test_reflex_cell_metadata() -> None:
    cell = _load_reflex_cell()
    assert cell.CELL_NAME == "smartscript_reflex"
    assert cell.CELL_PRIORITY == 50
    assert callable(cell.handle_pre_invocation)


def test_reflex_cell_multi_step_and_notices_dict_format(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cell = _load_reflex_cell()
    _forbid_network(monkeypatch)
    monkeypatch.setattr(
        autonomic_compose_hook,
        "suggest_composition",
        lambda prompt, repo_root=".": _fake_suggestion(prompt),
    )

    # Warm lazy imports before measuring the S0 fast-path latency budget.
    cell.handle_pre_invocation({"prompt": "hi", "repo_root": str(tmp_path)})

    notice_path = tmp_path / ".ops" / "smartscripts" / "pending_pre_invocation_notices.json"
    _write_json(
        notice_path,
        {
            "notices": [
                "First string notice",
                {"message": "Second dict message notice"},
                {"summary": "Third dict summary notice"},
            ]
        },
    )

    payload = {
        "prompt": "fetch data and build report",
        "repo_root": str(tmp_path),
    }

    # Warm call on empty state would import lazy modules; measure active call directly.
    started = time.perf_counter()
    result = cell.handle_pre_invocation(payload)
    elapsed_ms = (time.perf_counter() - started) * 1000.0

    assert elapsed_ms < 100.0, f"expected <100ms fast path, got {elapsed_ms:.3f}ms"
    assert isinstance(result, dict)
    steps = result.get("injectSteps", [])
    ctx = result.get("additionalContext", "")
    assert isinstance(steps, list) and len(steps) >= 2
    assert "fetch_pack" in ctx and "report_pack" in ctx
    assert "First string notice" in ctx
    assert "Second dict message notice" in ctx
    assert "Third dict summary notice" in ctx

    # Second call must NOT re-emit drained notices.
    second = cell.handle_pre_invocation(
        {"prompt": "hi", "repo_root": str(tmp_path)}
    )
    second_ctx = second.get("additionalContext", "")
    assert "First string notice" not in second_ctx
    assert "Second dict message notice" not in second_ctx
    assert "Third dict summary notice" not in second_ctx


def test_reflex_cell_notices_list_format_and_drain(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cell = _load_reflex_cell()
    _forbid_network(monkeypatch)
    monkeypatch.setattr(autonomic_compose_hook, "suggest_composition", lambda *a, **kw: None)

    # Warm lazy imports before measuring the S0 fast-path latency budget.
    cell.handle_pre_invocation({"prompt": "hi", "repo_root": str(tmp_path)})

    notice_path = tmp_path / ".ops" / "smartscripts" / "pending_pre_invocation_notices.json"
    _write_json(notice_path, ["List notice alpha", {"text": "List notice beta"}])

    first = cell.handle_pre_invocation({"prompt": "hi", "cwd": str(tmp_path)})
    assert "List notice alpha" in first.get("additionalContext", "")
    assert "List notice beta" in first.get("additionalContext", "")

    second = cell.handle_pre_invocation({"prompt": "hi", "cwd": str(tmp_path)})
    assert second == {}


def test_reflex_cell_prompt_extraction_variants(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cell = _load_reflex_cell()
    _forbid_network(monkeypatch)

    seen_prompts: list[str] = []

    def _capture(prompt: str, repo_root: Any = ".") -> dict[str, Any] | None:
        seen_prompts.append(prompt)
        return None

    monkeypatch.setattr(autonomic_compose_hook, "suggest_composition", _capture)

    cell.handle_pre_invocation({"prompt": "from prompt", "repo_root": str(tmp_path)})
    cell.handle_pre_invocation({"userPrompt": "from userPrompt", "repo_root": str(tmp_path)})
    cell.handle_pre_invocation(
        {
            "messages": [
                {"role": "user", "content": "earlier user message"},
                {"role": "assistant", "content": "assistant reply"},
                {"role": "user", "content": "last user message"},
            ],
            "repo_root": str(tmp_path),
        }
    )

    assert seen_prompts == ["from prompt", "from userPrompt", "last user message"]


def test_reflex_cell_fail_open_on_corrupted_json_and_suggest_error(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cell = _load_reflex_cell()
    _forbid_network(monkeypatch)

    # Warm lazy imports before measuring the S0 fast-path latency budget.
    cell.handle_pre_invocation({"prompt": "hi", "repo_root": str(tmp_path)})

    notice_path = tmp_path / ".ops" / "smartscripts" / "pending_pre_invocation_notices.json"
    notice_path.parent.mkdir(parents=True, exist_ok=True)
    notice_path.write_text("{corrupted json", encoding="utf-8")

    def _raise_runtime(*_args: Any, **_kwargs: Any) -> dict[str, Any] | None:
        raise RuntimeError("boom in suggest_composition")

    monkeypatch.setattr(autonomic_compose_hook, "suggest_composition", _raise_runtime)

    out = cell.handle_pre_invocation(
        {"prompt": "scan repo and generate summary", "repo_root": str(tmp_path)}
    )
    assert out == {}


def test_reflex_cell_non_composable_single_word_returns_empty(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    cell = _load_reflex_cell()
    _forbid_network(monkeypatch)

    out = cell.handle_pre_invocation({"prompt": "hello", "repo_root": str(tmp_path)})
    assert out == {}


# ---------------------------------------------------------------------------
# fractalpus/do_router.py
# ---------------------------------------------------------------------------


def test_do_router_auto_compose_crystallized_from_smartscripts_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_network(monkeypatch)
    secret = "test-do-router-secret-key"

    manifest = _write_json(
        tmp_path / ".ops" / "smartscripts" / "invoice_pipeline.smartscript.json",
        {
            "skill_id": "invoice_pipeline",
            "name": "Invoice Pipeline",
            "summary": "Parse invoice PDFs and export ledger CSV",
            "keywords": ["invoice", "pdf", "ledger", "csv", "export"],
            "pack_ids": ["pdf_parser", "ledger_exporter"],
        },
    )

    router = DoRouter(
        repo_root=tmp_path,
        ops_dir=tmp_path / ".ops",
        receipt_secret=secret,
    )
    receipt = router.dispatch(
        "parse invoice pdf and export ledger csv",
        allow_auto_compose=True,
    )

    assert receipt["route"] == "AUTO_COMPOSE_CRYSTALLIZED"
    assert receipt["auto_compose"]["matched"] is True
    assert receipt["auto_compose"]["source"] == "crystallized"
    assert Path(receipt["matched_script"]).resolve() == manifest.resolve()
    assert isinstance(receipt.get("smartscript_plan"), dict)
    assert _verify_hmac_signature(receipt, secret)


def test_do_router_auto_compose_crystallized_from_compositions_dir(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_network(monkeypatch)
    secret = "test-do-router-secret-key-2"

    manifest = _write_json(
        tmp_path / ".ops" / "smartscripts" / "compositions" / "release_audit.json",
        {
            "id": "release_audit",
            "goal": "audit release notes and verify changelog signatures",
            "summary": "Release audit composition",
            "pack_ids": ["notes_auditor", "sig_verifier"],
        },
    )

    receipt = dispatch_do(
        "audit release notes and verify changelog signatures",
        repo_root=tmp_path,
        ops_dir=tmp_path / ".ops",
        receipt_secret=secret,
        allow_auto_compose=True,
    )

    assert receipt["route"] == "AUTO_COMPOSE_CRYSTALLIZED"
    assert receipt["auto_compose"]["matched"] is True
    assert Path(receipt["matched_script"]).resolve() == manifest.resolve()
    assert _verify_hmac_signature(receipt, secret)


def test_do_router_auto_compose_dynamic_fallback(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_network(monkeypatch)
    secret = "test-do-router-dynamic-secret"
    monkeypatch.setattr(
        autonomic_compose_hook,
        "suggest_composition",
        lambda intent, repo_root=".": _fake_suggestion(intent),
    )

    receipt = dispatch_do(
        "fetch data and build report",
        repo_root=tmp_path,
        ops_dir=tmp_path / ".ops",
        receipt_secret=secret,
        allow_auto_compose=True,
    )

    assert receipt["route"] == "AUTO_COMPOSE_DYNAMIC"
    assert receipt["auto_compose"]["matched"] is True
    assert receipt["auto_compose"]["source"] == "dynamic"
    assert receipt["pack_ids"] == ["fetch_pack", "report_pack"]
    assert isinstance(receipt.get("smartscript_plan"), dict)
    assert _verify_hmac_signature(receipt, secret)


def test_do_router_allow_auto_compose_false_preserves_pass_through(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_network(monkeypatch)
    secret = "test-do-router-no-auto-secret"

    _write_json(
        tmp_path / ".ops" / "smartscripts" / "invoice_pipeline.smartscript.json",
        {
            "skill_id": "invoice_pipeline",
            "keywords": ["invoice", "pdf", "ledger", "csv", "export"],
        },
    )

    receipt = dispatch_do(
        "parse invoice pdf and export ledger csv",
        repo_root=tmp_path,
        ops_dir=tmp_path / ".ops",
        receipt_secret=secret,
        allow_auto_compose=False,
    )

    assert receipt["route"] in {"PASS_THROUGH", "INTELLIGENCE_UNAVAILABLE"}
    assert "auto_compose" not in receipt
    assert _verify_hmac_signature(receipt, secret)


def test_do_router_fail_open_when_no_pack_matches(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _forbid_network(monkeypatch)
    secret = "test-do-router-fail-open-secret"
    monkeypatch.setattr(autonomic_compose_hook, "suggest_composition", lambda *a, **kw: None)

    receipt = dispatch_do(
        "hello",
        repo_root=tmp_path,
        ops_dir=tmp_path / ".ops",
        receipt_secret=secret,
        allow_auto_compose=True,
    )

    assert receipt["route"] in {"PASS_THROUGH", "INTELLIGENCE_UNAVAILABLE"}
    assert "auto_compose" not in receipt
    assert _verify_hmac_signature(receipt, secret)
