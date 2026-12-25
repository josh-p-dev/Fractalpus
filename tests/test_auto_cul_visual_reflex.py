"""Deterministic tests for Zero-Ceremony Auto-CUL Visual PR Gate & Jev Vision Reflex."""

from __future__ import annotations

import base64
import builtins
import json
import os
import struct
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest

from fractalpus.cul.auto_pr_visual_reflex import (
    DEFAULT_JEV_MODEL,
    UI_VISUAL_BASENAMES,
    UI_VISUAL_EXTENSIONS,
    append_cul_outcome,
    detect_changed_visual_files,
    format_pr_comment_markdown,
    is_visual_file,
    main,
    run_auto_pr_visual_reflex,
)
from fractalpus.cul.jev_vision_pyramid import load_png_rgb
from fractalpus.cul import visual_pr_gate
from fractalpus.jev_adapter import JevDecision
from fractalpus.jev_receipts import append_receipt

REPO_ROOT = Path(__file__).resolve().parents[1]
SCRIPT_PATH = REPO_ROOT / "scripts" / "auto_pr_visual_reflex.py"

VALID_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 80" width="120" height="80">
  <style>
    .bg { fill: #ffffff; }
    .fg { fill: #0d1117; }
    @media (prefers-color-scheme: dark) {
      .bg { fill: #0d1117; }
      .fg { fill: #f0f6fc; }
    }
    @media (prefers-color-scheme: light) {
      .bg { fill: #ffffff; }
      .fg { fill: #0d1117; }
    }
  </style>
  <rect class="bg" x="0" y="0" width="120" height="80" fill="#ffffff"/>
  <rect class="fg" x="16" y="16" width="88" height="48" rx="6" fill="#0969da"/>
  <text x="24" y="46" font-size="14" fill="#ffffff">OK</text>
</svg>
"""

DARK_SLAB_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 200 120" width="200" height="120">
  <rect x="0" y="0" width="200" height="120" fill="#0d1117"/>
  <rect x="20" y="20" width="160" height="80" rx="8" fill="#1f6feb"/>
  <text x="40" y="66" font-size="16" fill="#f0f6fc">Card</text>
</svg>
"""

ANIMATED_NO_REDUCED_MOTION_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 120 80" width="120" height="80">
  <rect x="0" y="0" width="120" height="80" fill="#ffffff"/>
  <circle cx="60" cy="40" r="18" fill="#0969da">
    <animate attributeName="r" values="12;20;12" dur="2s" repeatCount="indefinite"/>
  </circle>
</svg>
"""

MALFORMED_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"><g><unclosed></svg>"""

SCRIPT_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100">
  <rect x="0" y="0" width="100" height="100" fill="#ffffff"/>
  <script>alert(1)</script>
</svg>
"""

NO_VIEWBOX_SVG = """<svg xmlns="http://www.w3.org/2000/svg">
  <rect x="0" y="0" width="50" height="50" fill="#0969da"/>
</svg>
"""

BLANK_SVG = """<svg xmlns="http://www.w3.org/2000/svg" viewBox="0 0 100 100"></svg>"""


def _parse_png_size(png_bytes: bytes) -> tuple[int, int]:
    """Read (width, height) from PNG IHDR chunk."""
    assert png_bytes.startswith(b"\x89PNG\r\n\x1a\n"), "Asset payload is not a valid PNG"
    length, chunk_type = struct.unpack(">I4s", png_bytes[8:16])
    assert chunk_type == b"IHDR" and length == 13
    width, height = struct.unpack(">II", png_bytes[16:24])
    return width, height


def _decode_asset_bytes(asset_val: Any) -> bytes:
    """Decode bytes from either raw bytes or jev_adapter image dict mapping."""
    if isinstance(asset_val, (bytes, bytearray)):
        return bytes(asset_val)
    if isinstance(asset_val, dict):
        b64 = asset_val.get("data_base64") or asset_val.get("base64") or ""
        return base64.b64decode(b64)
    raise AssertionError(f"Unsupported asset payload type: {type(asset_val)!r}")


def _is_non_blank_png(path: Path) -> bool:
    """Return True if PNG decodes and has non-zero RGB variance."""
    width, height, rgb = load_png_rgb(path.read_bytes())
    assert width > 0 and height > 0
    if len(rgb) < 6:
        return False
    first = rgb[0:3]
    for off in range(3, len(rgb), 3):
        if rgb[off : off + 3] != first:
            return True
    return False


def _git(repo: Path, *args: str) -> subprocess.CompletedProcess[str]:
    env = {
        **os.environ,
        "GIT_AUTHOR_NAME": "Test Author",
        "GIT_AUTHOR_EMAIL": "test@example.com",
        "GIT_COMMITTER_NAME": "Test Author",
        "GIT_COMMITTER_EMAIL": "test@example.com",
    }
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        capture_output=True,
        text=True,
        check=True,
        env=env,
    )
    return proc


def _init_temp_git_repo(repo: Path) -> None:
    _git(repo, "init", "-b", "main")
    _git(repo, "config", "user.email", "test@example.com")
    _git(repo, "config", "user.name", "Test Author")
    (repo / "app.py").write_text("x = 1\n", encoding="utf-8")
    (repo / "page.html").write_text(
        "<!doctype html><html><body><div id='app'>Hello</div></body></html>\n",
        encoding="utf-8",
    )
    _git(repo, "add", ".")
    _git(repo, "commit", "-m", "initial")


def _make_jev_decision(
    *,
    status: str = "ok",
    answer: dict[str, Any] | None = None,
    model: str = DEFAULT_JEV_MODEL,
    call_id: str = "01900000-0000-7000-8000-000000000001",
    fallback_reason: str | None = None,
) -> JevDecision:
    return JevDecision(
        status=status,  # type: ignore[arg-type]
        answer=answer,
        requested_model=model,
        answered_model=model if status == "ok" else None,
        state_digest="sha256:" + "0" * 64,
        latency_ms=42,
        attempts=1,
        input_tokens=128 if status == "ok" else None,
        fallback_reason=fallback_reason,
        call_id=call_id,
        output_tokens=24 if status == "ok" else None,
        image_digests=(),
        receipt_emitted=False,
    )


def _block_playwright(monkeypatch: pytest.MonkeyPatch) -> None:
    real_import = builtins.__import__

    def _failing_import(name: str, *args: Any, **kwargs: Any) -> Any:
        if name == "playwright" or name.startswith("playwright."):
            raise ImportError("playwright disabled in test")
        return real_import(name, *args, **kwargs)

    monkeypatch.setattr(builtins, "__import__", _failing_import)


def _collect_finding_text(report: dict[str, Any]) -> str:
    return json.dumps(report, sort_keys=True, default=str)


def _iter_file_entries(report: dict[str, Any]) -> list[dict[str, Any]]:
    for key in ("files", "file_results", "results"):
        val = report.get(key)
        if isinstance(val, list) and all(isinstance(item, dict) for item in val):
            return val
    return []


# ---------------------------------------------------------------------------
# 1. Diff-gated activation & zero-ceremony no-op
# ---------------------------------------------------------------------------


def test_is_visual_file_extensions_and_basenames() -> None:
    for ext in UI_VISUAL_EXTENSIONS:
        assert is_visual_file(f"assets/sample{ext}") is True
        assert is_visual_file(Path(f"ui/component{ext.upper()}")) is True

    for basename in UI_VISUAL_BASENAMES:
        assert is_visual_file(basename) is True
        assert is_visual_file(f"docs/sub/{basename}") is True

    for non_visual in ("src/app.py", "config.json", "pyproject.toml", "notes.txt", "README.txt"):
        assert is_visual_file(non_visual) is False


def test_detect_changed_visual_files_explicit_filters_dedupes_sorts(tmp_path: Path) -> None:
    svg_a = tmp_path / "assets" / "a.svg"
    svg_b = tmp_path / "b.css"
    py_file = tmp_path / "main.py"
    svg_a.parent.mkdir(parents=True, exist_ok=True)
    svg_a.write_text(VALID_SVG, encoding="utf-8")
    svg_b.write_text("body { color: #000; }\n", encoding="utf-8")
    py_file.write_text("print('hi')\n", encoding="utf-8")

    result = detect_changed_visual_files(
        tmp_path,
        explicit_files=[
            "b.css",
            str(svg_a),
            "assets/a.svg",
            "main.py",
            "README.md",
            "data.json",
        ],
    )
    assert result == ["README.md", "assets/a.svg", "b.css"]


def test_detect_changed_visual_files_git_committed_and_uncommitted(tmp_path: Path) -> None:
    _init_temp_git_repo(tmp_path)
    _git(tmp_path, "checkout", "-b", "feat/ui")

    # Non-visual change only -> empty list
    (tmp_path / "app.py").write_text("x = 2\n", encoding="utf-8")
    _git(tmp_path, "add", "app.py")
    _git(tmp_path, "commit", "-m", "py only")
    assert detect_changed_visual_files(tmp_path, base_ref="main", head_ref="HEAD") == []

    # Committed visual change
    committed_svg = tmp_path / "committed.svg"
    committed_svg.write_text(VALID_SVG, encoding="utf-8")
    _git(tmp_path, "add", "committed.svg")
    _git(tmp_path, "commit", "-m", "add svg")

    # Uncommitted modified + untracked visual files
    (tmp_path / "page.html").write_text(
        "<!doctype html><html><body><div id='app'>Updated</div></body></html>\n",
        encoding="utf-8",
    )
    (tmp_path / "untracked.css").write_text("body { background: #fff; }\n", encoding="utf-8")
    (tmp_path / "ignored.py").write_text("y = 3\n", encoding="utf-8")

    changed = detect_changed_visual_files(tmp_path, base_ref="main", head_ref="HEAD")
    assert changed == ["committed.svg", "page.html", "untracked.css"]


def test_run_auto_pr_visual_reflex_noop_when_no_visual_files(tmp_path: Path) -> None:
    _init_temp_git_repo(tmp_path)
    (tmp_path / "app.py").write_text("x = 99\n", encoding="utf-8")

    report = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        base_ref="main",
        head_ref="HEAD",
        offline=True,
    )
    assert report["verdict"] == "PASS"
    assert report["activated"] is False
    assert report["reason"] == "no_visual_files_changed"
    assert report["files"] == []
    assert report["cost_usd"] == 0.0
    assert report["live_verified"] is False
    assert report["jev_vision_live"] is False


# ---------------------------------------------------------------------------
# 2. Tier-0 SVG & HTML structural blocking
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("filename", "content"),
    [
        ("malformed.svg", MALFORMED_SVG),
        ("script.svg", SCRIPT_SVG),
        ("no_viewbox.svg", NO_VIEWBOX_SVG),
        ("blank.svg", BLANK_SVG),
    ],
)
def test_tier0_svg_blocking_defects(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    filename: str,
    content: str,
) -> None:
    _block_playwright(monkeypatch)
    target = tmp_path / filename
    target.write_text(content, encoding="utf-8")

    report = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=[filename],
        offline=True,
        outcomes_path=tmp_path / "outcomes.jsonl",
    )
    assert report["activated"] is True
    assert report["verdict"] == "BLOCK"


def test_tier0_animated_svg_missing_reduced_motion_warns_not_blocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_playwright(monkeypatch)
    target = tmp_path / "spinner.svg"
    target.write_text(ANIMATED_NO_REDUCED_MOTION_SVG, encoding="utf-8")

    report = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["spinner.svg"],
        offline=True,
        outcomes_path=tmp_path / "outcomes.jsonl",
    )
    assert report["verdict"] == "WARN"
    assert "missing_prefers_reduced_motion_for_animation" in _collect_finding_text(report)


def test_tier0_html_diff_blocks_added_script_and_empty_dom(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_playwright(monkeypatch)
    _init_temp_git_repo(tmp_path)

    html_path = tmp_path / "page.html"
    html_path.write_text(
        "<!doctype html><html><body><div id='app'>Hi</div><script>evil()</script></body></html>\n",
        encoding="utf-8",
    )
    report_script = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        base_ref="main",
        head_ref="HEAD",
        explicit_files=["page.html"],
        offline=True,
        outcomes_path=tmp_path / "outcomes_script.jsonl",
    )
    assert report_script["verdict"] == "BLOCK"
    assert "script" in _collect_finding_text(report_script).lower()

    html_path.write_text("", encoding="utf-8")
    report_empty = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        base_ref="main",
        head_ref="HEAD",
        explicit_files=["page.html"],
        offline=True,
        outcomes_path=tmp_path / "outcomes_empty.jsonl",
    )
    assert report_empty["verdict"] == "BLOCK"


# ---------------------------------------------------------------------------
# 3. Dual-theme Dark/Light render & DOM/clipping/contrast assertions
# ---------------------------------------------------------------------------


def test_dual_theme_render_writes_dark_and_light_non_blank_pngs(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_playwright(monkeypatch)
    svg = tmp_path / "widget.svg"
    svg.write_text(VALID_SVG, encoding="utf-8")
    shots_dir = tmp_path / "shots"

    report = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["widget.svg"],
        offline=True,
        screenshots_dir=shots_dir,
        outcomes_path=tmp_path / "outcomes.jsonl",
    )
    dark_png = shots_dir / "widget_dark.png"
    light_png = shots_dir / "widget_light.png"
    assert dark_png.is_file()
    assert light_png.is_file()
    assert _is_non_blank_png(dark_png)
    assert _is_non_blank_png(light_png)
    assert report["verdict"] == "PASS"


def test_light_mode_dark_slab_detected_on_non_banner_but_not_on_banner(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_playwright(monkeypatch)
    card_svg = tmp_path / "topology_card.svg"
    card_svg.write_text(DARK_SLAB_SVG, encoding="utf-8")
    banner_svg = tmp_path / "hero_banner.svg"
    banner_svg.write_text(DARK_SLAB_SVG, encoding="utf-8")

    report_card = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["topology_card.svg"],
        offline=True,
        outcomes_path=tmp_path / "outcomes_card.jsonl",
    )
    assert report_card["verdict"] == "WARN"
    card_text = _collect_finding_text(report_card)
    assert "light_mode_dark_slab" in card_text
    assert report_card.get("light_mode_dark_slab_detected") is True or any(
        entry.get("light_mode_dark_slab_detected") is True for entry in _iter_file_entries(report_card)
    )

    report_banner = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["hero_banner.svg"],
        offline=True,
        outcomes_path=tmp_path / "outcomes_banner.jsonl",
    )
    banner_entries = _iter_file_entries(report_banner)
    assert len(banner_entries) == 1
    assert banner_entries[0]["light_mode_dark_slab_detected"] is False
    assert all("light_mode_dark_slab" not in w for w in banner_entries[0]["warnings"])
    assert all("light_mode_dark_slab" not in b for b in banner_entries[0]["blocking_findings"])
    assert report_banner["verdict"] == "PASS"


def test_playwright_unavailable_falls_back_to_rasterizer_cleanly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_playwright(monkeypatch)
    svg = tmp_path / "fallback_icon.svg"
    svg.write_text(VALID_SVG, encoding="utf-8")
    shots_dir = tmp_path / "fallback_shots"

    report = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["fallback_icon.svg"],
        offline=True,
        screenshots_dir=shots_dir,
        outcomes_path=tmp_path / "outcomes.jsonl",
    )
    assert report["verdict"] == "PASS"
    assert (shots_dir / "fallback_icon_dark.png").is_file()
    assert (shots_dir / "fallback_icon_light.png").is_file()
    assert _is_non_blank_png(shots_dir / "fallback_icon_dark.png")
    assert _is_non_blank_png(shots_dir / "fallback_icon_light.png")


# ---------------------------------------------------------------------------
# 4. Live jev-1.16.0 Vision QA padding (>= 512x512) & verdict behavior
# ---------------------------------------------------------------------------


def test_live_jev_vision_pads_small_images_to_512_and_passes(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_playwright(monkeypatch)
    svg = tmp_path / "tiny.svg"
    svg.write_text(VALID_SVG, encoding="utf-8")  # 120x80 source SVG

    captured_calls: list[dict[str, Any]] = []

    def _fake_ask_pack(
        state: dict[str, Any],
        questions: list[dict[str, Any]],
        **kwargs: Any,
    ) -> JevDecision:
        captured_calls.append({"state": state, "questions": questions, "kwargs": kwargs})
        assets = kwargs.get("assets") or {}
        assert len(assets) >= 1
        for asset_id, asset_val in assets.items():
            raw = _decode_asset_bytes(asset_val)
            w, h = _parse_png_size(raw)
            assert w >= 512 and h >= 512, f"Asset {asset_id} too small: {w}x{h}"

        assert kwargs.get("enable_images") is True
        assert kwargs.get("model") == DEFAULT_JEV_MODEL
        assert kwargs.get("caller_scope") == "fractalpus.cul.auto_pr_visual_reflex"

        answers: dict[str, Any] = {}
        for q in questions:
            qid = q["id"]
            if q.get("type") == "noul":
                val = 0.05 if ("defect" in qid or "clip" in qid or "overlap" in qid or "slab" in qid) else 0.95
                answers[qid] = {"noul": val, "probability": val}
            elif q.get("type") == "choice":
                opts = q.get("options") or ["pass", "warn", "block"]
                first_opt = opts[0] if isinstance(opts[0], str) else opts[0].get("id", "pass")
                answers[qid] = {"choice": first_opt, "probabilities": {first_opt: 0.96}}
        receipt_ledger_path = kwargs.get("receipt_ledger_path")
        if receipt_ledger_path is not None:
            append_receipt(
                {
                    "caller_scope": "fractalpus.cul.auto_pr_visual_reflex",
                    "modality": "vision",
                    "model": DEFAULT_JEV_MODEL,
                    "requested_model": DEFAULT_JEV_MODEL,
                    "answered_model": DEFAULT_JEV_MODEL,
                    "status": "ok",
                },
                path=receipt_ledger_path,
            )
        return _make_jev_decision(status="ok", answer={"answers": answers})

    report = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["tiny.svg"],
        live=True,
        offline=False,
        model=DEFAULT_JEV_MODEL,
        outcomes_path=tmp_path / "outcomes.jsonl",
        receipts_path=tmp_path / "receipts.jsonl",
        ask_pack_fn=_fake_ask_pack,
    )
    assert len(captured_calls) >= 1
    assert report["verdict"] == "PASS"
    assert report["files"][0]["jev"]["receipt_verified"] is True
    assert report["live_verified"] is True
    assert report["jev_vision_live"] is True


def test_live_jev_high_confidence_defect_blocks(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_playwright(monkeypatch)
    svg = tmp_path / "defective.svg"
    svg.write_text(VALID_SVG, encoding="utf-8")

    def _defect_ask_pack(
        _state: dict[str, Any],
        questions: list[dict[str, Any]],
        **_kwargs: Any,
    ) -> JevDecision:
        answers: dict[str, Any] = {}
        for q in questions:
            qid = q["id"]
            if q.get("type") == "noul":
                answers[qid] = {"noul": 0.92, "probability": 0.92}
            elif q.get("type") == "choice":
                opts = q.get("options") or ["pass", "warn", "block"]
                last_opt = opts[-1] if isinstance(opts[-1], str) else opts[-1].get("id", "block")
                answers[qid] = {"choice": last_opt, "probabilities": {last_opt: 0.95}}
        return _make_jev_decision(status="ok", answer={"answers": answers})

    report = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["defective.svg"],
        live=True,
        offline=False,
        outcomes_path=tmp_path / "outcomes.jsonl",
        receipts_path=tmp_path / "receipts.jsonl",
        ask_pack_fn=_defect_ask_pack,
    )
    assert report["verdict"] == "BLOCK"
    assert report["jev_vision_live"] is True


# ---------------------------------------------------------------------------
# 5. Honest offline fallback & secret redaction
# ---------------------------------------------------------------------------


def test_offline_mode_sets_local_deterministic_honestly(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_playwright(monkeypatch)
    svg = tmp_path / "offline.svg"
    svg.write_text(VALID_SVG, encoding="utf-8")

    called = False

    def _should_not_run(*_args: Any, **_kwargs: Any) -> JevDecision:
        nonlocal called
        called = True
        return _make_jev_decision()

    report = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["offline.svg"],
        live=True,
        offline=True,
        outcomes_path=tmp_path / "outcomes.jsonl",
        ask_pack_fn=_should_not_run,
    )
    assert called is False
    assert report["jev_vision_live"] is False
    assert report["live_verified"] is False
    assert report["evidence_class"] == "local_deterministic"


def test_live_ask_pack_exception_and_unavailable_redact_secrets(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_playwright(monkeypatch)
    svg = tmp_path / "secret_err.svg"
    svg.write_text(VALID_SVG, encoding="utf-8")
    fake_secret = "sk-" + "live-" + "SYNTHETICTESTTOKEN1234567890"

    def _raising_ask_pack(*_args: Any, **_kwargs: Any) -> JevDecision:
        raise RuntimeError(f"Auth failed with Bearer {fake_secret}")

    report_exc = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["secret_err.svg"],
        live=True,
        offline=False,
        outcomes_path=tmp_path / "outcomes_exc.jsonl",
        ask_pack_fn=_raising_ask_pack,
    )
    assert report_exc["jev_vision_live"] is False
    assert report_exc["live_verified"] is False
    assert report_exc["evidence_class"] == "local_deterministic"
    exc_fb = report_exc["files"][0]["jev"].get("fallback_reason")
    assert exc_fb
    assert fake_secret not in _collect_finding_text(report_exc)

    def _unavailable_ask_pack(*_args: Any, **_kwargs: Any) -> JevDecision:
        return _make_jev_decision(
            status="unavailable",
            answer=None,
            fallback_reason=f"upstream 401 token={fake_secret}",
        )

    report_unavail = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["secret_err.svg"],
        live=True,
        offline=False,
        outcomes_path=tmp_path / "outcomes_unavail.jsonl",
        ask_pack_fn=_unavailable_ask_pack,
    )
    assert report_unavail["jev_vision_live"] is False
    assert report_unavail["live_verified"] is False
    assert report_unavail["evidence_class"] == "local_deterministic"
    unavail_fb = report_unavail["files"][0]["jev"].get("fallback_reason")
    assert unavail_fb
    assert fake_secret not in _collect_finding_text(report_unavail)


# ---------------------------------------------------------------------------
# 6. Telemetry append (append_cul_outcome) & schema
# ---------------------------------------------------------------------------


def test_append_cul_outcome_writes_valid_jsonl_and_preserves_lines(tmp_path: Path) -> None:
    outcomes_path = tmp_path / "cul_outcomes.jsonl"
    required_fields = {
        "timestamp_utc",
        "command",
        "backend",
        "task_success",
        "action_latency_ms",
        "dirty_rect_hit",
        "preempted",
        "abstained",
        "budget_exhausted",
        "tier",
        "assertion_id",
        "target",
        "zero_dollar_local",
        "verdict",
        "theme",
        "file",
        "jev_call_id",
    }

    for idx in range(2):
        ret = append_cul_outcome(
            {
                "timestamp_utc": "2026-12-25T05:00:00+00:00",
                "command": "auto_pr_visual_reflex",
                "backend": "raster_fallback",
                "task_success": idx == 0,
                "action_latency_ms": 12.5 + idx,
                "dirty_rect_hit": False,
                "preempted": False,
                "abstained": False,
                "budget_exhausted": False,
                "tier": "tier0",
                "assertion_id": f"check_{idx}",
                "target": f"assets/item_{idx}.svg",
                "zero_dollar_local": True,
                "verdict": "PASS" if idx == 0 else "WARN",
                "theme": "light" if idx == 0 else "dark",
                "file": f"assets/item_{idx}.svg",
                "jev_call_id": None,
            },
            outcomes_path=outcomes_path,
        )
        assert Path(ret) == outcomes_path

    lines = [ln for ln in outcomes_path.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(lines) == 2
    for idx, line in enumerate(lines):
        parsed = json.loads(line)
        missing = required_fields - set(parsed.keys())
        assert not missing, f"Row {idx} missing fields: {sorted(missing)}"
        assert parsed["file"] == f"assets/item_{idx}.svg"

    # Also verify real pipeline emission writes all required telemetry fields
    svg = tmp_path / "telemetry_item.svg"
    svg.write_text(VALID_SVG, encoding="utf-8")
    pipe_outcomes = tmp_path / "pipeline_outcomes.jsonl"
    run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["telemetry_item.svg"],
        offline=True,
        outcomes_path=pipe_outcomes,
    )
    pipe_lines = [ln for ln in pipe_outcomes.read_text(encoding="utf-8").splitlines() if ln.strip()]
    assert len(pipe_lines) == 2
    themes = set()
    for line in pipe_lines:
        parsed = json.loads(line)
        missing = required_fields - set(parsed.keys())
        assert not missing, f"Pipeline row missing fields: {sorted(missing)}"
        themes.add(parsed["theme"])
    assert themes == {"dark", "light"}


# ---------------------------------------------------------------------------
# 7. PR Comment Markdown, visual_pr_gate export, & CLI
# ---------------------------------------------------------------------------


def test_format_pr_comment_markdown_contains_key_sections(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_playwright(monkeypatch)
    svg = tmp_path / "diagram.svg"
    svg.write_text(DARK_SLAB_SVG, encoding="utf-8")

    report = run_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["diagram.svg"],
        offline=True,
        outcomes_path=tmp_path / "outcomes.jsonl",
    )
    md = format_pr_comment_markdown(report)
    assert "WARN" in md
    assert "diagram.svg" in md
    assert "light_mode_dark_slab" in md
    assert "local_deterministic" in md
    assert "|" in md  # markdown table


def test_visual_pr_gate_exports_run_cli_auto_pr_visual_reflex(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    _block_playwright(monkeypatch)
    assert "run_cli_auto_pr_visual_reflex" in visual_pr_gate.__all__
    svg = tmp_path / "exported.svg"
    svg.write_text(VALID_SVG, encoding="utf-8")

    report = visual_pr_gate.run_cli_auto_pr_visual_reflex(
        repo_root=tmp_path,
        explicit_files=["exported.svg"],
        offline=True,
        outcomes_path=tmp_path / "outcomes.jsonl",
    )
    assert report["verdict"] == "PASS"
    assert report["activated"] is True


def test_main_cli_exit_codes_and_markdown_out(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
    capsys: pytest.CaptureFixture[str],
) -> None:
    _block_playwright(monkeypatch)
    (tmp_path / "ok.svg").write_text(VALID_SVG, encoding="utf-8")
    (tmp_path / "warn.svg").write_text(ANIMATED_NO_REDUCED_MOTION_SVG, encoding="utf-8")
    (tmp_path / "bad.svg").write_text(MALFORMED_SVG, encoding="utf-8")

    md_out = tmp_path / "pr_comment.md"
    rc_pass = main(
        [
            "--repo-root",
            str(tmp_path),
            "--files",
            "ok.svg",
            "--offline",
            "--json",
            "--markdown-out",
            str(md_out),
            "--outcomes-path",
            str(tmp_path / "o1.jsonl"),
        ]
    )
    assert rc_pass == 0
    payload = json.loads(capsys.readouterr().out)
    assert payload["verdict"] == "PASS"
    assert md_out.is_file()
    assert "ok.svg" in md_out.read_text(encoding="utf-8")

    rc_warn = main(
        [
            "--repo-root",
            str(tmp_path),
            "--files",
            "warn.svg",
            "--offline",
            "--json",
            "--outcomes-path",
            str(tmp_path / "o2.jsonl"),
        ]
    )
    assert rc_warn == 0
    capsys.readouterr()

    rc_warn_strict = main(
        [
            "--repo-root",
            str(tmp_path),
            "--files",
            "warn.svg",
            "--offline",
            "--strict",
            "--json",
            "--outcomes-path",
            str(tmp_path / "o3.jsonl"),
        ]
    )
    assert rc_warn_strict == 1
    capsys.readouterr()

    rc_block = main(
        [
            "--repo-root",
            str(tmp_path),
            "--files",
            "bad.svg",
            "--offline",
            "--json",
            "--outcomes-path",
            str(tmp_path / "o4.jsonl"),
        ]
    )
    assert rc_block == 1
    assert json.loads(capsys.readouterr().out)["verdict"] == "BLOCK"


def test_cli_script_subprocess_runs_cleanly(tmp_path: Path) -> None:
    assert SCRIPT_PATH.is_file(), f"Missing CLI script: {SCRIPT_PATH}"
    (tmp_path / "sub.svg").write_text(VALID_SVG, encoding="utf-8")
    proc = subprocess.run(
        [
            sys.executable,
            "-B",
            str(SCRIPT_PATH),
            "--repo-root",
            str(tmp_path),
            "--files",
            "sub.svg",
            "--offline",
            "--json",
            "--outcomes-path",
            str(tmp_path / "sub_outcomes.jsonl"),
        ],
        capture_output=True,
        text=True,
        check=False,
    )
    assert proc.returncode == 0, f"stderr={proc.stderr!r}\nstdout={proc.stdout!r}"
    data = json.loads(proc.stdout)
    assert data["verdict"] == "PASS"
    assert data["activated"] is True
