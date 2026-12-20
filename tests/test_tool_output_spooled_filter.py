"""Unit tests for hooks/tool_output_spooled_filter.py."""

from __future__ import annotations

import json
import sys
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parent.parent
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from hooks import tool_output_spooled_filter as spool  # noqa: E402


def test_small_output_not_spooled(tmp_path: Path) -> None:
    res = spool.filter_tool_output(
        "small output",
        threshold_bytes=4096,
        spool_dir=tmp_path / "spools",
        ledger_path=tmp_path / "ledger.jsonl",
        live=False,
    )
    assert res["spooled"] is False
    assert res["text"] == "small output"
    assert not (tmp_path / "spools").exists()


def test_write_spool_dedup(tmp_path: Path) -> None:
    payload = "hello world " * 500
    p1, h1 = spool.write_spool(payload, spool_dir=tmp_path / "spools")
    p2, h2 = spool.write_spool(payload, spool_dir=tmp_path / "spools")
    assert p1 == p2
    assert h1 == h2
    assert p1.read_text(encoding="utf-8") == payload
    assert len(list((tmp_path / "spools").glob("*.txt"))) == 1


def test_extract_deterministic_receipts() -> None:
    text = (
        "Command exited with code 1\n"
        "See scripts/jev_tile_search.py and https://github.com/org/repo/pull/208\n"
        "Commit deadbeef1234 merged\n"
        "FAILED tests/test_demo.py::test_x\n"
        "AssertionError: boom\n"
    )
    rec = spool.extract_deterministic_receipts(text)
    assert rec["exit_code"] == 1
    assert "scripts/jev_tile_search.py" in rec["file_paths"]
    assert "deadbeef1234" in rec["shas"]
    assert "https://github.com/org/repo/pull/208" in rec["pr_urls"]
    assert len(rec["failing_assertions"]) >= 2
    assert rec["has_secret_risk"] is False


def test_filter_oversized_offline_compact_card_and_ledger(tmp_path: Path) -> None:
    raw = (
        ("INFO normal log line\n" * 220)
        + "Command exited with code 2\n"
        + "Commit abcdef1234\n"
        + "https://github.com/org/repo/pull/42\n"
        + "AssertionError: expected ok\n"
    )
    assert len(raw.encode("utf-8")) > 4096
    ledger = tmp_path / "routing_ledger.jsonl"
    summarizer_calls: list[str] = []

    def _fake_summarizer(text: str, receipts: dict) -> str:
        summarizer_calls.append("called")
        return "Failure in demo check with exit=2."

    res = spool.filter_tool_output(
        raw,
        threshold_bytes=4096,
        spool_dir=tmp_path / "spools",
        ledger_path=ledger,
        live=False,
        llm_summarizer=_fake_summarizer,
    )
    assert res["spooled"] is True
    assert res["source"] == "offline_deterministic"
    assert res["action"] == "compress_to_receipt"
    assert res["llm_used"] is True
    assert len(summarizer_calls) == 1
    assert res["card_bytes"] <= spool.TARGET_CARD_MAX_BYTES
    assert Path(res["spool_path"]).is_file()
    assert ledger.is_file()
    entry = json.loads(ledger.read_text(encoding="utf-8").strip())
    assert entry["event"] == "spool_filter_prediction"
    assert entry["spool_sha256"] == res["sha256"]


def test_record_spool_reread_brier_calibration(tmp_path: Path) -> None:
    ledger = tmp_path / "routing_ledger.jsonl"
    e_ok = spool.record_spool_reread_label(
        "aaa111",
        was_reread=False,
        predicted_prob=0.8,
        ledger_path=ledger,
    )
    assert e_ok["correct"] == 1
    assert abs(e_ok["brier_error"] - 0.04) < 1e-6

    e_miss = spool.record_spool_reread_label(
        "bbb222",
        was_reread=True,
        predicted_prob=0.9,
        ledger_path=ledger,
    )
    assert e_miss["correct"] == 0
    assert abs(e_miss["brier_error"] - 0.81) < 1e-6

    lines = [json.loads(line) for line in ledger.read_text(encoding="utf-8").splitlines()]
    assert len(lines) == 2


# ---------------------------------------------------------------------------
# Frozen Contract E tests (M4 PostToolUse live keep-filter gating & hygiene)
# ---------------------------------------------------------------------------

_SENTINEL_KEY = "fake-jev-secret-sentinel-12345"


def _oversized_payload(label: str = "contract-e") -> dict:
    body = (
        (f"INFO {label} routine log line\n" * 240)
        + "Command exited with code 1\n"
        + "Commit deadbeef1234\n"
        + "AssertionError: expected ok\n"
    )
    assert len(body.encode("utf-8")) > spool.DEFAULT_THRESHOLD_BYTES
    return {"tool_name": "run_command", "tool_output": body}


def _patch_config(monkeypatch, cfg: dict) -> None:
    """Patch config_loader and any direct reference on spool."""
    for mod_name in ("scripts.config_loader", "config_loader"):
        try:
            mod = __import__(mod_name, fromlist=["*"])
        except ImportError:
            continue
        if hasattr(mod, "load_config"):
            monkeypatch.setattr(mod, "load_config", lambda *a, _c=cfg, **kw: _c, raising=False)
        if hasattr(mod, "resolve_jev_config"):
            jev_section = _c_jev = cfg.get("jev", {})
            monkeypatch.setattr(
                mod, "resolve_jev_config", lambda *a, _j=jev_section, **kw: _j, raising=False
            )
    if hasattr(spool, "load_config"):
        monkeypatch.setattr(spool, "load_config", lambda *a, _c=cfg, **kw: _c, raising=False)
    if hasattr(spool, "resolve_jev_config"):
        monkeypatch.setattr(
            spool, "resolve_jev_config", lambda *a, _j=cfg.get("jev", {}), **kw: _j, raising=False
        )


def _patch_jev_adapter(
    monkeypatch,
    *,
    is_configured: bool,
    has_cache_key_fn: bool,
) -> None:
    """Patch jev_adapter and any direct reference on spool."""
    fake_cache_fn = lambda *a, **kw: "cache-key-sentinel"
    for mod_name in ("scripts.jev_adapter", "jev_adapter"):
        try:
            mod = __import__(mod_name, fromlist=["*"])
        except ImportError:
            continue
        monkeypatch.setattr(mod, "is_configured", lambda *a, _v=is_configured, **kw: _v, raising=False)
        if has_cache_key_fn:
            monkeypatch.setattr(mod, "compute_judgment_cache_key", fake_cache_fn, raising=False)
        elif hasattr(mod, "compute_judgment_cache_key"):
            monkeypatch.delattr(mod, "compute_judgment_cache_key", raising=False)
    adapter = getattr(spool, "jev_adapter", None)
    if adapter is not None:
        monkeypatch.setattr(adapter, "is_configured", lambda *a, _v=is_configured, **kw: _v, raising=False)
        if has_cache_key_fn:
            monkeypatch.setattr(adapter, "compute_judgment_cache_key", fake_cache_fn, raising=False)
        elif hasattr(adapter, "compute_judgment_cache_key"):
            monkeypatch.delattr(adapter, "compute_judgment_cache_key", raising=False)


def test_default_offline_config_keeps_live_false(monkeypatch, tmp_path: Path) -> None:
    """Contract E.1: default/missing jev config keeps live=False with 0 network calls."""
    monkeypatch.setenv("JEV_API_KEY", _SENTINEL_KEY)
    _patch_config(monkeypatch, {})
    _patch_jev_adapter(monkeypatch, is_configured=True, has_cache_key_fn=True)

    calls: list[dict] = []
    orig_filter = spool.filter_tool_output

    def _spy_filter(raw_text: str, **kwargs):
        calls.append(dict(kwargs))
        kwargs.setdefault("spool_dir", tmp_path / "spools")
        kwargs.setdefault("ledger_path", tmp_path / "ledger.jsonl")
        return orig_filter(raw_text, **kwargs)

    monkeypatch.setattr(spool, "filter_tool_output", _spy_filter)

    # Ensure zero network/transport calls occur.
    import urllib.request

    def _forbid_urlopen(*a, **kw):
        raise AssertionError("network call forbidden under offline default config")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)

    res = spool.handle_post_tool_use(_oversized_payload("offline-default"))
    assert res is not None
    assert res["spooled"] is True
    assert res["source"] == "offline_deterministic"
    assert len(calls) == 1
    assert calls[0].get("live") is False


def test_enabled_live_config_invokes_live_jev_keep_filter(monkeypatch, tmp_path: Path) -> None:
    """Contract E.2: enabled config + key + W105-J guard invokes live=True.

    Mutation gate: must fail if handle_post_tool_use() hardcodes live=False.
    """
    monkeypatch.setenv("JEV_API_KEY", _SENTINEL_KEY)
    cfg = {
        "jev": {
            "enabled": True,
            "model": "jev-1.16.0",
            "live_hooks": {"tool_output_filter": True},
        }
    }
    _patch_config(monkeypatch, cfg)
    _patch_jev_adapter(monkeypatch, is_configured=True, has_cache_key_fn=True)

    calls: list[dict] = []
    orig_filter = spool.filter_tool_output

    def _spy_filter(raw_text: str, **kwargs):
        calls.append(dict(kwargs))
        kwargs.setdefault("spool_dir", tmp_path / "spools")
        kwargs.setdefault("ledger_path", tmp_path / "ledger.jsonl")
        # Pass live=False to the inner call only after recording requested live flag.
        inner_kw = dict(kwargs)
        inner_kw["live"] = False
        return orig_filter(raw_text, **inner_kw)

    monkeypatch.setattr(spool, "filter_tool_output", _spy_filter)

    res = spool.handle_post_tool_use(_oversized_payload("live-enabled"))
    assert res is not None
    assert len(calls) == 1
    call_kw = calls[0]
    assert call_kw.get("live") is True

    budget = call_kw.get("budget")
    if budget is not None:
        assert budget.max_tiles_per_call <= 16
        assert budget.max_input_bytes <= 131072
        assert budget.timeout_s <= 4.0

    model = call_kw.get("model")
    if model is not None:
        assert model == "jev-1.16.0"


def test_missing_w105j_gate_keeps_live_off(monkeypatch, tmp_path: Path) -> None:
    """Contract E.3: missing compute_judgment_cache_key keeps live=False."""
    monkeypatch.setenv("JEV_API_KEY", _SENTINEL_KEY)
    cfg = {
        "jev": {
            "enabled": True,
            "model": "jev-1.16.0",
            "live_hooks": {"tool_output_filter": True},
        }
    }
    _patch_config(monkeypatch, cfg)
    _patch_jev_adapter(monkeypatch, is_configured=True, has_cache_key_fn=False)

    calls: list[dict] = []
    orig_filter = spool.filter_tool_output

    def _spy_filter(raw_text: str, **kwargs):
        calls.append(dict(kwargs))
        kwargs.setdefault("spool_dir", tmp_path / "spools")
        kwargs.setdefault("ledger_path", tmp_path / "ledger.jsonl")
        return orig_filter(raw_text, **kwargs)

    monkeypatch.setattr(spool, "filter_tool_output", _spy_filter)

    res = spool.handle_post_tool_use(_oversized_payload("missing-w105j"))
    assert res is not None
    assert len(calls) == 1
    assert calls[0].get("live") is False


def test_disabled_jev_enabled_gates_live_off(monkeypatch, tmp_path: Path) -> None:
    """Contract E.4: jev.enabled=False gates live=False even if tool_output_filter=True."""
    monkeypatch.setenv("JEV_API_KEY", _SENTINEL_KEY)
    cfg = {
        "jev": {
            "enabled": False,
            "model": "jev-1.16.0",
            "live_hooks": {"tool_output_filter": True},
        }
    }
    _patch_config(monkeypatch, cfg)
    _patch_jev_adapter(monkeypatch, is_configured=True, has_cache_key_fn=True)

    calls: list[dict] = []
    orig_filter = spool.filter_tool_output

    def _spy_filter(raw_text: str, **kwargs):
        calls.append(dict(kwargs))
        kwargs.setdefault("spool_dir", tmp_path / "spools")
        kwargs.setdefault("ledger_path", tmp_path / "ledger.jsonl")
        return orig_filter(raw_text, **kwargs)

    monkeypatch.setattr(spool, "filter_tool_output", _spy_filter)

    res = spool.handle_post_tool_use(_oversized_payload("jev-disabled"))
    assert res is not None
    assert len(calls) == 1
    assert calls[0].get("live") is False


def test_fail_open_missing_key_429_529_timeout_zero_secret_leak(
    monkeypatch, tmp_path: Path, capsys
) -> None:
    """Contract E.5: fail-open on missing key, 429/529, timeout with zero secret leaks."""
    monkeypatch.setenv("JEV_API_KEY", _SENTINEL_KEY)
    payload = _oversized_payload("fail-open")

    # Case A: missing key (is_configured=False)
    cfg = {
        "jev": {
            "enabled": True,
            "live_hooks": {"tool_output_filter": True},
        }
    }
    _patch_config(monkeypatch, cfg)
    _patch_jev_adapter(monkeypatch, is_configured=False, has_cache_key_fn=True)

    res_missing = spool.handle_post_tool_use(payload)
    assert res_missing is not None
    assert res_missing["spooled"] is True
    assert res_missing["source"] == "offline_deterministic"

    # Case B: simulated 429, 529, and timeout errors in live transport
    _patch_jev_adapter(monkeypatch, is_configured=True, has_cache_key_fn=True)
    for err_label in ("HTTP 429 attempt_limit", "HTTP 529 unavailable_reason", "TimeoutError"):
        def _failing_opener(*a, _lbl=err_label, **kw):
            raise TimeoutError(f"{_lbl} key={_SENTINEL_KEY}")

        res_err = spool.filter_tool_output(
            payload["tool_output"],
            spool_dir=tmp_path / "spools",
            ledger_path=tmp_path / "ledger.jsonl",
            opener=_failing_opener,
            live=True,
        )
        assert res_err["spooled"] is True
        assert res_err["source"] == "offline_deterministic"
        assert _SENTINEL_KEY not in json.dumps(res_err)

    captured = capsys.readouterr()
    assert _SENTINEL_KEY not in captured.out
    assert _SENTINEL_KEY not in captured.err
    assert _SENTINEL_KEY not in json.dumps(res_missing)


def test_hooks_json_post_tool_use_schema_and_matchers() -> None:
    """Contract E.6: hooks.json is strict JSON with valid PostToolUse run_command entry."""
    hooks_path = REPO_ROOT / "hooks.json"
    data = json.loads(hooks_path.read_text(encoding="utf-8"))
    assert isinstance(data, dict)

    post_entries: list[dict] = []
    for section in data.values():
        if isinstance(section, dict) and isinstance(section.get("PostToolUse"), list):
            post_entries.extend(section["PostToolUse"])

    assert post_entries, "expected at least one PostToolUse entry in hooks.json"

    matchers = {entry.get("matcher") for entry in post_entries if isinstance(entry, dict)}
    required_matchers = {
        "run_command",
        "write_file",
        "edit_file",
        "write_to_file",
        "replace_file_content",
        "multi_replace_file_content",
    }
    assert required_matchers.issubset(matchers)

    run_cmd_entries = [e for e in post_entries if e.get("matcher") == "run_command"]
    assert run_cmd_entries
    hooks_list = run_cmd_entries[0].get("hooks", [])
    assert hooks_list
    hook = hooks_list[0]
    assert "hooks/post_tool_use.py" in hook.get("command", "")
    timeout = hook.get("timeout")
    assert isinstance(timeout, (int, float)) and not isinstance(timeout, bool)
    assert 0 < timeout <= 10
