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
        (f"INFO {label} routine log line\n" * 600)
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


def test_write_spool_uses_atomic_os_replace(tmp_path: Path, monkeypatch) -> None:
    """Mutant M261-2: write_spool writes temp file then atomically renames via os.replace."""
    import os

    replace_calls: list[tuple[str, str]] = []
    orig_replace = os.replace

    def _spy_replace(src, dst) -> None:
        replace_calls.append((str(src), str(dst)))
        orig_replace(src, dst)

    monkeypatch.setattr(os, "replace", _spy_replace)
    payload = "atomic spool content " * 200
    spool_dir = tmp_path / "spools"
    p, _digest = spool.write_spool(payload, spool_dir=spool_dir)

    assert len(replace_calls) == 1
    assert replace_calls[0][1] == str(p)
    assert p.read_text(encoding="utf-8") == payload
    assert list(spool_dir.glob("*.tmp")) == []


def test_handle_post_tool_use_respects_raw_spool_threshold_1500(
    tmp_path: Path, monkeypatch
) -> None:
    """Mutant M261-2: handle_post_tool_use honors jev.spool_threshold_bytes=1500 from raw config."""
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home_dir / ".config"))
    monkeypatch.delenv("JEV_API_KEY", raising=False)
    monkeypatch.chdir(tmp_path)

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"jev": {"enabled": False, "spool_threshold_bytes": 1500}}),
        encoding="utf-8",
    )

    # Simulate config_loader stripping spool_threshold_bytes.
    _patch_config(monkeypatch, {"jev": {"enabled": False}})
    _patch_jev_adapter(monkeypatch, is_configured=False, has_cache_key_fn=True)

    calls: list[dict] = []
    orig_filter = spool.filter_tool_output

    def _spy_filter(raw_text: str, **kwargs):
        calls.append(dict(kwargs))
        kwargs.setdefault("spool_dir", tmp_path / "spools")
        kwargs.setdefault("ledger_path", tmp_path / "ledger.jsonl")
        return orig_filter(raw_text, **kwargs)

    monkeypatch.setattr(spool, "filter_tool_output", _spy_filter)

    # Below 1500 bytes -> skipped (None).
    assert spool.handle_post_tool_use({"tool_name": "run_command", "tool_output": "a" * 1000}) is None
    assert calls == []

    # Between 1500 and 4096 bytes -> spooled because threshold_bytes=1500.
    res = spool.handle_post_tool_use({"tool_name": "run_command", "tool_output": "b" * 2000})
    assert res is not None
    assert res["spooled"] is True
    assert res["threshold_bytes"] == 1500
    assert res["spool_bytes"] == 2000
    assert res["verdict"] == res["action"]
    assert len(calls) == 1
    assert calls[0]["threshold_bytes"] == 1500


def test_post_tool_use_filter_alias_enables_live(tmp_path: Path, monkeypatch) -> None:
    """Mutant #2: post_tool_use_filter alias in raw config enables live=True."""
    home_dir = tmp_path / "home"
    home_dir.mkdir()
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home_dir / ".config"))
    monkeypatch.setenv("JEV_API_KEY", _SENTINEL_KEY)
    monkeypatch.chdir(tmp_path)

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "jev": {
                    "enabled": True,
                    "live_hooks": {"post_tool_use_filter": True},
                }
            }
        ),
        encoding="utf-8",
    )

    # Simulate config_loader stripping unknown/alias key post_tool_use_filter.
    _patch_config(monkeypatch, {"jev": {"enabled": True, "live_hooks": {}}})
    _patch_jev_adapter(monkeypatch, is_configured=True, has_cache_key_fn=True)

    calls: list[dict] = []
    orig_filter = spool.filter_tool_output

    def _spy_filter(raw_text: str, **kwargs):
        calls.append(dict(kwargs))
        inner_kw = dict(kwargs)
        inner_kw["live"] = False
        inner_kw.setdefault("spool_dir", tmp_path / "spools")
        inner_kw.setdefault("ledger_path", tmp_path / "ledger.jsonl")
        return orig_filter(raw_text, **inner_kw)

    monkeypatch.setattr(spool, "filter_tool_output", _spy_filter)

    res = spool.handle_post_tool_use(_oversized_payload("alias-live"))
    assert res is not None
    assert len(calls) == 1
    assert calls[0]["live"] is True


# ---------------------------------------------------------------------------
# P0-A tests: tile coverage, total timeout vs partial failure vs abstention
# ---------------------------------------------------------------------------


def _make_fake_search_result(**kwargs):
    from types import SimpleNamespace

    defaults = {
        "status": "ok",
        "fallback_reason": None,
        "tiles_total": 2,
        "tiles_succeeded": 2,
        "tiles_failed": 0,
        "partial_coverage": False,
        "failure_reasons": [],
        "citations": [],
        "abstained": False,
    }
    defaults.update(kwargs)
    return SimpleNamespace(**defaults)


def test_p0a_total_timeout_never_jev_never_evicted(tmp_path: Path, monkeypatch) -> None:
    """P0-A: tiles_failed=2, tiles_succeeded=0 -> source != 'jev', action != 'evict_to_graveyard'."""
    fake_res = _make_fake_search_result(
        status="ok",
        fallback_reason="timeout",
        tiles_total=2,
        tiles_succeeded=0,
        tiles_failed=2,
        partial_coverage=False,
        failure_reasons=["tile-0:timeout", "tile-1:timeout"],
        citations=[],
    )
    monkeypatch.setattr(spool.jev_tile_search, "search_haystack", lambda *a, **kw: fake_res)

    raw = ("INFO normal log\n" * 1200) + "Command exited with code 0\n"
    res = spool.filter_tool_output(
        raw,
        spool_dir=tmp_path / "spools",
        ledger_path=tmp_path / "ledger.jsonl",
        live=True,
    )
    assert res["source"] != "jev"
    assert res["action"] != "evict_to_graveyard"
    assert res["coverage"]["tiles_failed"] == 2
    assert res["coverage"]["tiles_succeeded"] == 0
    assert res["failure_reasons"] == ["tile-0:timeout", "tile-1:timeout"]


def test_p0a_partial_coverage_failing_cmd_never_evicted(tmp_path: Path, monkeypatch) -> None:
    """P0-A: partial_coverage on failing command -> action != 'evict_to_graveyard'."""
    fake_res = _make_fake_search_result(
        status="ok",
        fallback_reason=None,
        tiles_total=2,
        tiles_succeeded=1,
        tiles_failed=1,
        partial_coverage=True,
        failure_reasons=["tile-1:http_529"],
        citations=[],
    )
    monkeypatch.setattr(spool.jev_tile_search, "search_haystack", lambda *a, **kw: fake_res)

    raw = ("INFO build output\n" * 1100) + "Command exited with code 1\nAssertionError: failed\n"
    res = spool.filter_tool_output(
        raw,
        spool_dir=tmp_path / "spools",
        ledger_path=tmp_path / "ledger.jsonl",
        live=True,
    )
    assert res["action"] != "evict_to_graveyard"
    assert res["coverage"]["partial_coverage"] is True
    assert res["coverage"]["tiles_failed"] == 1
    assert res["coverage"]["tiles_succeeded"] == 1
    assert "tile-1:http_529" in res["failure_reasons"]


def test_p0a_genuine_abstention_allows_evict_to_graveyard(tmp_path: Path, monkeypatch) -> None:
    """P0-A: 0 failed tiles, all succeeded, abstained_low_relevance -> allows evict_to_graveyard."""
    fake_res = _make_fake_search_result(
        status="ok",
        fallback_reason="abstained_low_relevance",
        tiles_total=2,
        tiles_succeeded=2,
        tiles_failed=0,
        partial_coverage=False,
        failure_reasons=[],
        citations=[],
        abstained=True,
    )
    monkeypatch.setattr(spool.jev_tile_search, "search_haystack", lambda *a, **kw: fake_res)

    raw = ("INFO harmless routine log line\n" * 650)
    res = spool.filter_tool_output(
        raw,
        spool_dir=tmp_path / "spools",
        ledger_path=tmp_path / "ledger.jsonl",
        live=True,
    )
    assert res["source"] == "jev"
    assert res["action"] == "evict_to_graveyard"
    assert res["coverage"]["tiles_failed"] == 0
    assert res["coverage"]["partial_coverage"] is False


# ---------------------------------------------------------------------------
# Finding #11, #14 (producer), #28, #29 killing regression tests
# ---------------------------------------------------------------------------


def _isolate_home_and_env(monkeypatch, tmp_path: Path) -> Path:
    home_dir = tmp_path / "home"
    home_dir.mkdir(exist_ok=True)
    monkeypatch.setenv("HOME", str(home_dir))
    monkeypatch.setenv("USERPROFILE", str(home_dir))
    monkeypatch.setenv("XDG_CONFIG_HOME", str(home_dir / ".config"))
    monkeypatch.delenv("FRACTALPUS_USER_CONFIG", raising=False)
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.setenv("JEV_API_KEY", _SENTINEL_KEY)
    monkeypatch.chdir(tmp_path)
    return home_dir


def test_string_false_in_hook_flags_does_not_enable_live(tmp_path: Path, monkeypatch) -> None:
    """#11: string 'false'/'true' in tool_output_filter or post_tool_use_filter never enables live."""
    _isolate_home_and_env(monkeypatch, tmp_path)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    _patch_config(monkeypatch, {"jev": {"enabled": True, "live_hooks": {}}})
    _patch_jev_adapter(monkeypatch, is_configured=True, has_cache_key_fn=True)

    for bad_val in ("false", "true", 1):
        (ops_dir / "fractalpus.json").write_text(
            json.dumps(
                {
                    "jev": {
                        "enabled": True,
                        "live_hooks": {
                            "tool_output_filter": bad_val,
                            "post_tool_use_filter": bad_val,
                        },
                    }
                }
            ),
            encoding="utf-8",
        )
        settings = spool._resolve_live_filter_settings(repo_root=tmp_path)
        assert settings["live"] is False
        assert settings["reason"] == "hook_disabled"


def test_higher_priority_canonical_false_overrides_lower_true(tmp_path: Path, monkeypatch) -> None:
    """#11: higher-priority tool_output_filter=False overrides lower True; canonical wins same layer."""
    home_dir = _isolate_home_and_env(monkeypatch, tmp_path)
    user_cfg = home_dir / ".config" / "fractalpus" / "config.json"
    user_cfg.parent.mkdir(parents=True, exist_ok=True)
    user_cfg.write_text(
        json.dumps(
            {
                "jev": {
                    "enabled": True,
                    "live_hooks": {"tool_output_filter": True, "post_tool_use_filter": True},
                }
            }
        ),
        encoding="utf-8",
    )
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"jev": {"live_hooks": {"tool_output_filter": False}}}),
        encoding="utf-8",
    )
    _patch_config(monkeypatch, {"jev": {"enabled": True, "live_hooks": {"tool_output_filter": True}}})
    _patch_jev_adapter(monkeypatch, is_configured=True, has_cache_key_fn=True)

    settings = spool._resolve_live_filter_settings(repo_root=tmp_path)
    assert settings["live"] is False
    assert settings["reason"] == "hook_disabled"

    # Same-layer canonical False beats alias True.
    (ops_dir / "fractalpus.local.json").write_text(
        json.dumps(
            {
                "jev": {
                    "live_hooks": {"tool_output_filter": False, "post_tool_use_filter": True}
                }
            }
        ),
        encoding="utf-8",
    )
    settings_same = spool._resolve_live_filter_settings(repo_root=tmp_path)
    assert settings_same["live"] is False
    assert settings_same["reason"] == "hook_disabled"


def test_fractalpus_user_config_env_precedence(tmp_path: Path, monkeypatch) -> None:
    """#11: FRACTALPUS_USER_CONFIG alone replaces default ~/.config and ~/.fractalpus files."""
    home_dir = _isolate_home_and_env(monkeypatch, tmp_path)
    default_user = home_dir / ".fractalpus" / "config.json"
    default_user.parent.mkdir(parents=True, exist_ok=True)
    default_user.write_text(
        json.dumps({"jev": {"enabled": True, "live_hooks": {"tool_output_filter": True}}}),
        encoding="utf-8",
    )
    env_user = tmp_path / "custom_user_config.json"
    env_user.write_text(json.dumps({"jev": {"enabled": True, "live_hooks": {}}}), encoding="utf-8")
    monkeypatch.setenv("FRACTALPUS_USER_CONFIG", str(env_user))

    _patch_config(monkeypatch, {"jev": {"enabled": True, "live_hooks": {}}})
    _patch_jev_adapter(monkeypatch, is_configured=True, has_cache_key_fn=True)

    settings = spool._resolve_live_filter_settings(repo_root=tmp_path)
    assert settings["live"] is False
    assert settings["reason"] == "hook_disabled"


def test_higher_priority_jev_enabled_false_overrides_lower_hook_true(
    tmp_path: Path, monkeypatch
) -> None:
    """#11: jev.enabled=False in higher-priority overlay overrides tool_output_filter=True below."""
    _isolate_home_and_env(monkeypatch, tmp_path)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir()
    (ops_dir / "fractalpus.json").write_text(
        json.dumps({"jev": {"enabled": True, "live_hooks": {"tool_output_filter": True}}}),
        encoding="utf-8",
    )
    (ops_dir / "fractalpus.local.json").write_text(
        json.dumps({"jev": {"enabled": False}}),
        encoding="utf-8",
    )
    _patch_config(monkeypatch, {"jev": {"enabled": True, "live_hooks": {"tool_output_filter": True}}})
    _patch_jev_adapter(monkeypatch, is_configured=True, has_cache_key_fn=True)

    settings = spool._resolve_live_filter_settings(repo_root=tmp_path)
    assert settings["live"] is False
    assert settings["reason"] == "jev_disabled"


def test_observer_expected_and_witnessed_only_on_jev_source(tmp_path: Path, monkeypatch) -> None:
    """#14: observer_expected.jsonl written on live call; witnessed ONLY when source=='jev'."""
    witnessed_calls: list[dict] = []

    def _fake_witness(event_id, **kwargs):
        ops_dir = Path(kwargs["ops_dir"])
        entry = {"event_id": event_id, **kwargs}
        witnessed_calls.append(entry)
        with (ops_dir / "observer_witnessed.jsonl").open("a", encoding="utf-8") as fh:
            fh.write(json.dumps(entry, default=str) + "\n")
        return entry

    monkeypatch.setattr(spool.org_vitals, "record_witnessed_event", _fake_witness, raising=False)

    # Case 1: live Jev success -> both expected and witnessed written.
    ok_res = _make_fake_search_result(
        status="ok",
        fallback_reason=None,
        tiles_total=1,
        tiles_succeeded=1,
        tiles_failed=0,
        partial_coverage=False,
        failure_reasons=[],
        citations=[],
        abstained=True,
    )
    monkeypatch.setattr(spool.jev_tile_search, "search_haystack", lambda *a, **kw: ok_res)
    ops_ok = tmp_path / "ok_ops"
    raw = "INFO harmless line\n" * 1000
    res_ok = spool.filter_tool_output(
        raw,
        spool_dir=ops_ok / "spools",
        ledger_path=ops_ok / "routing_ledger.jsonl",
        live=True,
    )
    assert res_ok["source"] == "jev"
    expected_ok = [
        json.loads(line)
        for line in (ops_ok / "observer_expected.jsonl").read_text(encoding="utf-8").splitlines()
    ]
    assert len(expected_ok) == 1
    assert expected_ok[0]["event_id"] == f"tool_output_filter:{res_ok['sha256']}"
    assert (ops_ok / "observer_witnessed.jsonl").is_file()
    assert len(witnessed_calls) == 1

    # Case 2: outage / offline_deterministic -> expected written, witnessed NOT written.
    fail_res = _make_fake_search_result(
        status="fallback",
        fallback_reason="timeout",
        tiles_total=2,
        tiles_succeeded=0,
        tiles_failed=2,
        partial_coverage=False,
        failure_reasons=["timeout"],
        citations=[],
    )
    monkeypatch.setattr(spool.jev_tile_search, "search_haystack", lambda *a, **kw: fail_res)
    ops_fail = tmp_path / "fail_ops"
    res_fail = spool.filter_tool_output(
        raw,
        spool_dir=ops_fail / "spools",
        ledger_path=ops_fail / "routing_ledger.jsonl",
        live=True,
    )
    assert res_fail["source"] == "offline_deterministic"
    assert (ops_fail / "observer_expected.jsonl").is_file()
    assert not (ops_fail / "observer_witnessed.jsonl").exists()
    assert len(witnessed_calls) == 1


def test_real_jev_tile_search_timeout_reasons_propagate(tmp_path: Path, monkeypatch) -> None:
    """#28: real jev_tile_search TileSearchResult timeout reasons propagate without vanishing."""
    monkeypatch.setenv("JEV_API_KEY", _SENTINEL_KEY)

    def _timeout_opener(req, timeout=5.0):
        raise TimeoutError("timed out")

    raw = ("INFO build step\n" * 1200) + "Command exited with code 1\nAssertionError: boom\n"
    ledger = tmp_path / "ledger.jsonl"
    res = spool.filter_tool_output(
        raw,
        spool_dir=tmp_path / "spools",
        ledger_path=ledger,
        opener=_timeout_opener,
        live=True,
    )
    assert res["source"] == "offline_deterministic"
    assert res["action"] != "evict_to_graveyard"
    assert res["failure_reasons"], "expected real jev_tile_search failure_reasons to propagate"
    ledger_entry = json.loads(ledger.read_text(encoding="utf-8").strip())
    assert ledger_entry["failure_reasons"] == res["failure_reasons"]


def test_partial_live_success_retains_jev_source_and_partial_coverage(
    tmp_path: Path, monkeypatch
) -> None:
    """#29: 4 live successes + 1 timeout with citation score 0.9262 stays source=='jev'."""
    from types import SimpleNamespace

    cit = SimpleNamespace(score=0.9262, format=lambda: "cmd.log:L10-L12")
    fake_res = _make_fake_search_result(
        status="ok",
        fallback_reason="timeout",
        tiles_total=5,
        tiles_succeeded=4,
        tiles_failed=1,
        partial_coverage=True,
        failure_reasons=["timeout"],
        citations=[cit],
        abstained=False,
    )
    monkeypatch.setattr(spool.jev_tile_search, "search_haystack", lambda *a, **kw: fake_res)

    raw = ("INFO routine output\n" * 1000) + "Command exited with code 0\n"
    res = spool.filter_tool_output(
        raw,
        spool_dir=tmp_path / "spools",
        ledger_path=tmp_path / "ledger.jsonl",
        live=True,
    )
    assert res["source"] == "jev"
    assert res["coverage"]["partial_coverage"] is True
    assert res["coverage"]["tiles_succeeded"] == 4
    assert res["coverage"]["tiles_failed"] == 1
    assert res["failure_reasons"] == ["timeout"]
    assert res["action"] != "evict_to_graveyard"


# ---------------------------------------------------------------------------
# F-4 tests: main() routing, >=16KB threshold, honest telemetry, done_audit
# ---------------------------------------------------------------------------


def test_main_routes_strictly_through_handle_post_tool_use(monkeypatch, capsys) -> None:
    """F-4: main() parses stdin JSON and routes strictly through handle_post_tool_use()."""
    import io

    seen: list[dict] = []

    def _spy_handle(payload):
        seen.append(dict(payload))
        return {"spooled": False, "host_replaced": False, "jev_calls": 0, "bytes_saved_verified": 0}

    monkeypatch.setattr(spool, "handle_post_tool_use", _spy_handle)
    monkeypatch.setattr(sys, "stdin", io.StringIO(json.dumps({"tool_name": "run_command", "tool_output": "ok"})))

    rc = spool.main([])
    assert rc == 0
    assert len(seen) == 1
    assert seen[0]["tool_name"] == "run_command"
    out = json.loads(capsys.readouterr().out)
    assert out["bytes_saved_verified"] == 0


def test_default_threshold_16kb_no_jev_calls_under_16kb(monkeypatch, tmp_path: Path) -> None:
    """F-4: default threshold >= 16384, hook_enabled defaults False, no Jev calls on <16KB."""
    assert spool.DEFAULT_THRESHOLD_BYTES >= 16384
    _isolate_home_and_env(monkeypatch, tmp_path)
    _patch_config(monkeypatch, {})
    _patch_jev_adapter(monkeypatch, is_configured=True, has_cache_key_fn=True)

    settings = spool._resolve_live_filter_settings(repo_root=tmp_path)
    assert settings["hook_enabled"] is False
    assert settings["live"] is False
    assert settings["host_supports_output_replacement"] is False
    assert settings["threshold_bytes"] >= 16384

    search_calls: list[str] = []
    monkeypatch.setattr(
        spool.jev_tile_search,
        "search_haystack",
        lambda *a, **kw: search_calls.append("called"),
    )

    small_10kb = "INFO routine output\n" * 500  # ~10KB < 16KB
    assert len(small_10kb.encode("utf-8")) < 16384
    assert spool.handle_post_tool_use({"tool_name": "run_command", "tool_output": small_10kb}) is None
    assert search_calls == []


def test_honest_telemetry_host_replaced_false_zero_bytes_saved(tmp_path: Path) -> None:
    """F-4: host_supports_output_replacement=False emits host_replaced=False, bytes_saved_verified=0."""
    raw = "INFO routine output\n" * 1000  # > 16KB
    ledger = tmp_path / "routing_ledger.jsonl"
    res = spool.filter_tool_output(
        raw,
        spool_dir=tmp_path / "spools",
        ledger_path=ledger,
        live=False,
        host_supports_output_replacement=False,
    )
    assert res["spooled"] is True
    assert res["host_replaced"] is False
    assert res["jev_calls"] == 0
    assert res["bytes_saved_verified"] == 0
    entry = json.loads(ledger.read_text(encoding="utf-8").strip())
    assert entry["host_replaced"] is False
    assert entry["jev_calls"] == 0
    assert entry["bytes_saved_verified"] == 0


def test_post_tool_use_done_audit_before_notify_and_surfaces_warning(
    tmp_path: Path, monkeypatch
) -> None:
    """F-4: post_tool_use runs _maybe_audit_done_receipt BEFORE sender and surfaces mismatch warning."""
    from hooks import post_tool_use

    done_path = tmp_path / "DONE.json"
    done_path.write_text(
        json.dumps(
            {
                "slot": "l3-impl-spooler",
                "conversation_id": "cid-child",
                "parent_conversation_id": "cid-parent",
                "level": "L3",
                "role": "impl",
                "status": "completed",
            }
        ),
        encoding="utf-8",
    )

    events: list[str] = []
    sent_messages: list[tuple[str, str]] = []

    def _fake_audit(path, data, *, timeout_s=3.0):
        events.append("audit")
        return {"status": "mismatch", "claims_match_receipts": False}

    def _fake_sender(parent_cid: str, message: str):
        events.append("notify")
        sent_messages.append((parent_cid, message))

    monkeypatch.setattr(post_tool_use, "_maybe_audit_done_receipt", _fake_audit)
    payload = {"tool_name": "write_file", "tool_input": {"Path": str(done_path)}}
    ok = post_tool_use.handle_post_tool_use(payload, notify_fn=_fake_sender)

    assert ok is True
    assert events == ["audit", "notify"]
    assert len(sent_messages) == 1
    assert sent_messages[0][0] == "cid-parent"
    assert "WARNING=claims_match_receipts_false(status=mismatch)" in sent_messages[0][1]


def test_antigravity_tool_result_extracted_and_spooled(tmp_path: Path) -> None:
    oversized = "INFO antigravity stdout line\n" * 40
    payload = {
        "toolCall": {"name": "run_command"},
        "toolResult": {"stdout": oversized, "stderr": "boom"},
    }
    res = spool.handle_post_tool_use(
        payload,
        threshold_bytes=200,
        spool_dir=tmp_path / "spools",
        ledger_path=tmp_path / "ledger.jsonl",
        offline=True,
    )
    assert res is not None
    assert res["spooled"] is True
    assert Path(res["spool_path"]).is_file()
    assert "boom" in Path(res["spool_path"]).read_text(encoding="utf-8")
    assert (tmp_path / "ledger.jsonl").is_file()


def test_cli_flags_honored(tmp_path: Path) -> None:
    sdir = tmp_path / "custom_spools"
    ledger = tmp_path / "custom_ledger.jsonl"
    inp = tmp_path / "payload.json"
    body = "INFO cli payload line\n" * 25  # ~550B > 100B
    inp.write_text(json.dumps({"tool_name": "run_command", "tool_output": body}), encoding="utf-8")

    rc = spool.main([
        "--threshold-bytes", "100",
        "--spool-dir", str(sdir),
        "--ledger-path", str(ledger),
        "--offline",
        "--file", str(inp),
    ])
    assert rc == 0
    assert sdir.is_dir()
    assert list(sdir.glob("*.txt"))
    assert ledger.is_file()


def test_receipt_dedup_skips_second_prediction(tmp_path: Path) -> None:
    sdir = tmp_path / "spools"
    ledger = tmp_path / "ledger.jsonl"
    raw = "INFO duplicate oversized output\n" * 100

    res1 = spool.filter_tool_output(
        raw,
        threshold_bytes=200,
        spool_dir=sdir,
        ledger_path=ledger,
        live=False,
    )
    assert res1["spooled"] is True
    assert res1.get("dedup_skipped") is not True

    res2 = spool.filter_tool_output(
        raw,
        threshold_bytes=200,
        spool_dir=sdir,
        ledger_path=ledger,
        live=False,
    )
    assert res2["spooled"] is True
    assert res2["dedup_skipped"] is True
    assert res2["jev_calls"] == 0

    lines = [
        json.loads(line)
        for line in ledger.read_text(encoding="utf-8").splitlines()
        if line.strip()
    ]
    pred_lines = [e for e in lines if e.get("event") == "spool_filter_prediction"]
    assert len(pred_lines) == 1


def test_consumer_decision_bool_not_string(tmp_path: Path, monkeypatch) -> None:
    witnessed: list[dict] = []

    def _fake_witness(event_id, **kwargs):
        rec = {"event_id": event_id, **kwargs}
        witnessed.append(rec)
        return rec

    monkeypatch.setattr(spool.org_vitals, "record_witnessed_event", _fake_witness, raising=False)

    # Case 1: evict_to_graveyard -> consumer_decision is False (strict bool)
    ok_evict = _make_fake_search_result(
        status="ok",
        fallback_reason="abstained_low_relevance",
        tiles_total=1,
        tiles_succeeded=1,
        tiles_failed=0,
        partial_coverage=False,
        failure_reasons=[],
        citations=[],
        abstained=True,
    )
    monkeypatch.setattr(spool.jev_tile_search, "search_haystack", lambda *a, **kw: ok_evict)
    res_evict = spool.filter_tool_output(
        "INFO harmless line evict\n" * 100,
        threshold_bytes=200,
        spool_dir=tmp_path / "evict" / "spools",
        ledger_path=tmp_path / "evict" / "ledger.jsonl",
        live=True,
    )
    assert res_evict["action"] == "evict_to_graveyard"
    assert len(witnessed) == 1
    assert isinstance(witnessed[0]["consumer_decision"], bool)
    assert witnessed[0]["consumer_decision"] is False

    # Case 2: compress_to_receipt / keep_verbatim -> consumer_decision is True (strict bool)
    from types import SimpleNamespace

    cit = SimpleNamespace(score=0.95, format=lambda: "cmd.log:L1-L5")
    ok_keep = _make_fake_search_result(
        status="ok",
        fallback_reason=None,
        tiles_total=1,
        tiles_succeeded=1,
        tiles_failed=0,
        partial_coverage=False,
        failure_reasons=[],
        citations=[cit],
        abstained=False,
    )
    monkeypatch.setattr(spool.jev_tile_search, "search_haystack", lambda *a, **kw: ok_keep)
    res_keep = spool.filter_tool_output(
        "INFO important output keep\n" * 100,
        threshold_bytes=200,
        spool_dir=tmp_path / "keep" / "spools",
        ledger_path=tmp_path / "keep" / "ledger.jsonl",
        live=True,
    )
    assert res_keep["action"] in ("compress_to_receipt", "keep_verbatim")
    assert len(witnessed) == 2
    assert isinstance(witnessed[1]["consumer_decision"], bool)
    assert witnessed[1]["consumer_decision"] is True


def test_jev_tile_search_timeout_cap_falls_back(monkeypatch) -> None:
    import time

    def _slow_search(*a, **kw):
        time.sleep(5.0)
        return _make_fake_search_result()

    monkeypatch.setattr(spool.jev_tile_search, "search_haystack", _slow_search)
    t0 = time.monotonic()
    res = spool.classify_keep_filter(
        "INFO some oversized log output\n" * 100,
        spool_path="cmd.log",
        receipts={"exit_code": 0, "has_secret_risk": False},
        live=True,
    )
    elapsed = time.monotonic() - t0
    assert elapsed < 3.5
    assert res["source"] == "offline_deterministic"
    assert res["fallback_reason"] == "timeout"


def test_extract_deterministic_receipts_no_redos() -> None:
    """DEFECT-1 / P5-DEF-07: _FILE_PATH_RE and sibling regexes stay linear on 60KB repetitive inputs."""
    import time

    cases = {
        "x_60k": "x" * 60000,
        "a_slash_30k": "a/" * 30000,
        "ones_60k": "1" * 60000,
        "a_dot_30k": "a." * 30000,
        "exit_code_6k": "exit code " * 6000,
    }
    for label, payload in cases.items():
        t0 = time.perf_counter()
        res = spool.extract_deterministic_receipts(payload)
        elapsed_ms = (time.perf_counter() - t0) * 1000.0
        assert elapsed_ms < 500.0, f"{label} took {elapsed_ms:.2f}ms (expected < 500ms)"
        assert res["file_paths"] == []

