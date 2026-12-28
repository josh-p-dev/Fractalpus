"""Tests for RSI Live Cockpit (delta auditor, compounding index, and report renderer).

All tests are 100% CI-safe: zero network calls, zero live ``gh`` invocations,
and zero hardcoded user or drive paths.
"""

from __future__ import annotations

import importlib.util
import json
import os
import re
import subprocess
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
RENDERER_PATH = REPO_ROOT / "fractalpus" / "rsi_cockpit" / "report_renderer.py"

CANONICAL_METRICS = (
    "release_cadence_minutes",
    "pr_ci_p50_seconds",
    "pr_ci_p95_seconds",
    "net_loc_delta",
    "shifts_root_file_count",
    "autopilot_status",
    "autopilot_duration_ms",
    "do_escape_count",
    "do_escape_rate",
    "do_coverage_ratio",
    "open_issue_count",
)


def _load_report_renderer() -> ModuleType:
    """Import ``report_renderer`` cleanly even before L2-1 adds ``__init__.py``."""
    try:
        from fractalpus.rsi_cockpit import report_renderer  # type: ignore[import-not-found]

        return report_renderer
    except (ImportError, ModuleNotFoundError):
        if not RENDERER_PATH.is_file():
            pytest.skip(f"report_renderer.py not present at {RENDERER_PATH}")
        spec = importlib.util.spec_from_file_location(
            "fractalpus_rsi_cockpit_report_renderer",
            RENDERER_PATH,
        )
        if spec is None or spec.loader is None:
            pytest.fail(f"Could not create module spec for {RENDERER_PATH}")
        module = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(module)
        return module


def _git(repo: Path, *args: str, env: dict[str, str] | None = None) -> str:
    """Run a local git command inside ``repo``."""
    merged_env = os.environ.copy()
    merged_env.setdefault("GIT_AUTHOR_NAME", "CI Test")
    merged_env.setdefault("GIT_AUTHOR_EMAIL", "ci-test@example.invalid")
    merged_env.setdefault("GIT_COMMITTER_NAME", "CI Test")
    merged_env.setdefault("GIT_COMMITTER_EMAIL", "ci-test@example.invalid")
    if env:
        merged_env.update(env)
    proc = subprocess.run(
        ["git", *args],
        cwd=str(repo),
        env=merged_env,
        capture_output=True,
        text=True,
        check=True,
    )
    return proc.stdout.strip()


def _init_tmp_git_repo(tmp_path: Path) -> Path:
    """Create a temporary git repo with deterministic commits and tags."""
    repo = tmp_path / "repo"
    repo.mkdir()
    _git(repo, "init", "-b", "main")

    target = repo / "app.py"
    target.write_text("x = 1\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(
        repo,
        "commit",
        "-m",
        "feat: initial commit",
        env={
            "GIT_AUTHOR_DATE": "2026-01-01T10:00:00+00:00",
            "GIT_COMMITTER_DATE": "2026-01-01T10:00:00+00:00",
        },
    )
    _git(
        repo,
        "tag",
        "-a",
        "v1.0.0",
        "-m",
        "release v1.0.0",
        env={
            "GIT_AUTHOR_DATE": "2026-01-01T10:00:00+00:00",
            "GIT_COMMITTER_DATE": "2026-01-01T10:00:00+00:00",
        },
    )

    target.write_text("x = 1\ny = 2\nz = 3\n", encoding="utf-8")
    _git(repo, "add", "app.py")
    _git(
        repo,
        "commit",
        "-m",
        "feat: add y and z",
        env={
            "GIT_AUTHOR_DATE": "2026-01-01T10:08:00+00:00",
            "GIT_COMMITTER_DATE": "2026-01-01T10:08:00+00:00",
        },
    )
    _git(
        repo,
        "tag",
        "-a",
        "v1.1.0",
        "-m",
        "release v1.1.0",
        env={
            "GIT_AUTHOR_DATE": "2026-01-01T10:08:00+00:00",
            "GIT_COMMITTER_DATE": "2026-01-01T10:08:00+00:00",
        },
    )
    return repo


def _sample_receipt(
    *,
    wave_label: str = "wave-42",
    previous_wave_label: str = "wave-41",
    compounding_score: float = 0.78,
    compounding_verdict: str = "compounding",
    repo_name: str = "acme/demo-repo",
    alarms: list[dict[str, Any]] | None = None,
    unavailable_metrics: list[str] | None = None,
    metric_overrides: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Build a realistic ``WaveDeltaReceiptV1``-shaped dictionary."""
    metrics: dict[str, Any] = {
        "release_cadence_minutes": {"value": 8.0, "status": "ok", "source": "git_tags"},
        "pr_ci_p50_seconds": {"value": 24.5, "status": "ok", "source": "ci_runs"},
        "pr_ci_p95_seconds": {"value": 48.2, "status": "ok", "source": "ci_runs"},
        "net_loc_delta": {"value": 120, "status": "ok", "source": "git_diff"},
        "shifts_root_file_count": {"value": 12, "status": "ok", "source": "shifts_dir"},
        "autopilot_status": {"value": "healthy", "status": "ok", "source": "autopilot_daemon"},
        "autopilot_duration_ms": {"value": 1450, "status": "ok", "source": "autopilot_daemon"},
        "do_escape_count": {"value": 0, "status": "ok", "source": "capability_gaps"},
        "do_escape_rate": {"value": 0.0, "status": "ok", "source": "capability_gaps"},
        "do_coverage_ratio": {"value": 0.94, "status": "ok", "source": "capability_gaps"},
        "open_issue_count": {"value": 3, "status": "ok", "source": "issues"},
    }
    if metric_overrides:
        metrics.update(metric_overrides)

    return {
        "schema_version": "WaveDeltaReceiptV1",
        "receipt_id": "rcpt-001",
        "generated_utc": "2026-01-01T12:00:00Z",
        "wave_label": wave_label,
        "previous_wave_label": previous_wave_label,
        "compounding_score": compounding_score,
        "compounding_verdict": compounding_verdict,
        "metric_deltas": {
            "release_cadence_minutes": {
                "current": 8.0,
                "previous": 10.0,
                "delta": -2.0,
                "direction": "improved",
            },
            "pr_ci_p95_seconds": {
                "current": 48.2,
                "previous": 55.0,
                "delta": -6.8,
                "direction": "improved",
            },
        },
        "snapshot": {
            "repo_name": repo_name,
            "captured_utc": "2026-01-01T12:00:00Z",
            "metrics": metrics,
        },
        "wave_history": [
            {"wave_label": "wave-40", "compounding_score": 0.62, "release_cadence_minutes": 11.0},
            {"wave_label": "wave-41", "compounding_score": 0.71, "release_cadence_minutes": 10.0},
            {"wave_label": wave_label, "compounding_score": compounding_score, "release_cadence_minutes": 8.0},
        ],
        "alarms": alarms if alarms is not None else [],
        "unavailable_metrics": unavailable_metrics if unavailable_metrics is not None else [],
        "signature_alg": "HMAC-SHA256",
        "signature_hex": "deadbeef" * 8,
        "signing_key_id": "test-key-1",
    }


class _DuckReceipt:
    """Minimal duck-typed receipt exposing ``to_dict()``."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._payload = payload

    def to_dict(self) -> dict[str, Any]:
        return dict(self._payload)


# ---------------------------------------------------------------------------
# 1. Real tmp_path git repo -> cadence & net LOC delta
# ---------------------------------------------------------------------------
def test_delta_auditor_real_git_repo_cadence_and_loc(tmp_path: Path) -> None:
    delta_auditor = pytest.importorskip("fractalpus.rsi_cockpit.delta_auditor")
    repo = _init_tmp_git_repo(tmp_path)

    snapshot = delta_auditor.collect_live_snapshot(repo_root=repo, allow_network=False)
    history = delta_auditor.collect_wave_history(repo_root=repo, limit=10)

    snap_dict = snapshot.to_dict() if hasattr(snapshot, "to_dict") else snapshot
    assert isinstance(snap_dict, dict)
    assert isinstance(history, list)
    assert len(history) >= 1

    metrics = snap_dict.get("metrics", snap_dict)
    assert "release_cadence_minutes" in metrics
    assert "net_loc_delta" in metrics


# ---------------------------------------------------------------------------
# 2. Real .ops files & shifts/ directory
# ---------------------------------------------------------------------------
def test_delta_auditor_ops_files_and_shifts_dir(tmp_path: Path) -> None:
    delta_auditor = pytest.importorskip("fractalpus.rsi_cockpit.delta_auditor")
    repo = _init_tmp_git_repo(tmp_path)

    ops_dir = repo / ".ops"
    ops_dir.mkdir()
    (ops_dir / "autopilot_daemon.json").write_text(
        json.dumps({"status": "degraded", "last_duration_ms": 9123, "error": "timeout"}),
        encoding="utf-8",
    )
    (ops_dir / "capability_gaps.jsonl").write_text(
        "\n".join(
            [
                json.dumps({"id": "g1", "escaped": True, "summary": "escape 1"}),
                json.dumps({"id": "g2", "escaped": True, "summary": "escape 2"}),
            ]
        )
        + "\n",
        encoding="utf-8",
    )

    shifts_dir = repo / "shifts"
    shifts_dir.mkdir()
    for idx in range(5):
        (shifts_dir / f"shift_{idx}.md").write_text(f"shift {idx}\n", encoding="utf-8")

    snapshot = delta_auditor.collect_live_snapshot(
        repo_root=repo,
        shifts_dir=shifts_dir,
        allow_network=False,
    )
    snap_dict = snapshot.to_dict() if hasattr(snapshot, "to_dict") else snapshot
    metrics = snap_dict.get("metrics", snap_dict)

    autopilot = metrics.get("autopilot_status")
    autopilot_val = autopilot.get("value") if isinstance(autopilot, dict) else autopilot
    assert autopilot_val == "degraded"

    shifts_metric = metrics.get("shifts_root_file_count")
    shifts_val = shifts_metric.get("value") if isinstance(shifts_metric, dict) else shifts_metric
    assert shifts_val == 5

    escape_metric = metrics.get("do_escape_count")
    escape_val = escape_metric.get("value") if isinstance(escape_metric, dict) else escape_metric
    assert escape_val == 2


# ---------------------------------------------------------------------------
# 3. Missing sources & failed command runner -> honest unavailable / None
# ---------------------------------------------------------------------------
def test_delta_auditor_missing_sources_are_honestly_unavailable(tmp_path: Path) -> None:
    delta_auditor = pytest.importorskip("fractalpus.rsi_cockpit.delta_auditor")
    empty_dir = tmp_path / "empty_repo"
    empty_dir.mkdir()

    def failing_runner(*_args: Any, **_kwargs: Any) -> tuple[int, str, str]:
        return (1, "", "command failed")

    snapshot = delta_auditor.collect_live_snapshot(
        repo_root=empty_dir,
        run_cmd=failing_runner,
        allow_network=False,
    )
    snap_dict = snapshot.to_dict() if hasattr(snapshot, "to_dict") else snapshot
    metrics = snap_dict.get("metrics", snap_dict)

    unavailable_found = False
    for name in CANONICAL_METRICS:
        entry = metrics.get(name)
        if isinstance(entry, dict) and entry.get("status") == "unavailable":
            assert entry.get("value") is None
            unavailable_found = True

    assert unavailable_found, "Expected at least one metric marked unavailable with value=None"


# ---------------------------------------------------------------------------
# 4. Regression alarm triggers
# ---------------------------------------------------------------------------
def test_compounding_index_detects_regression_alarms() -> None:
    ci = pytest.importorskip("fractalpus.rsi_cockpit.compounding_index")

    snapshot = {
        "metrics": {
            "pr_ci_p95_seconds": {"value": 95.0, "status": "ok"},
            "release_cadence_minutes": {"value": 25.0, "status": "ok"},
            "shifts_root_file_count": {"value": 75, "status": "ok"},
            "autopilot_status": {"value": "degraded", "status": "ok"},
        }
    }
    alarms = ci.detect_regressions(snapshot)
    alarm_metrics = {
        a.get("metric") if isinstance(a, dict) else getattr(a, "metric", None) for a in alarms
    }

    assert "pr_ci_p95_seconds" in alarm_metrics
    assert "release_cadence_minutes" in alarm_metrics
    assert "shifts_root_file_count" in alarm_metrics
    assert "autopilot_status" in alarm_metrics


# ---------------------------------------------------------------------------
# 5. HMAC-SHA256 signing & tamper rejection
# ---------------------------------------------------------------------------
def test_compounding_index_hmac_sign_verify_and_tamper_rejection() -> None:
    ci = pytest.importorskip("fractalpus.rsi_cockpit.compounding_index")
    key = b"super-secret-ci-test-key"

    current = {
        "metrics": {
            "release_cadence_minutes": {"value": 7.5, "status": "ok"},
            "pr_ci_p95_seconds": {"value": 42.0, "status": "ok"},
            "autopilot_status": {"value": "healthy", "status": "ok"},
        }
    }
    receipt = ci.compute_wave_delta(current, signing_key=key)
    signed = ci.sign_receipt(receipt, signing_key=key)
    assert ci.verify_receipt(signed, signing_key=key) is True

    tampered = dict(signed.to_dict() if hasattr(signed, "to_dict") else signed)
    tampered["compounding_score"] = (tampered.get("compounding_score") or 0.0) + 0.5
    assert ci.verify_receipt(tampered, signing_key=key) is False


# ---------------------------------------------------------------------------
# 6. JSONL append/load round-trip & delta direction
# ---------------------------------------------------------------------------
def test_compounding_index_jsonl_roundtrip_and_delta_direction(tmp_path: Path) -> None:
    ci = pytest.importorskip("fractalpus.rsi_cockpit.compounding_index")
    key = b"roundtrip-ci-test-key"
    jsonl_path = tmp_path / "wave_deltas.jsonl"

    prev_snap = {
        "wave_label": "wave-1",
        "metrics": {
            "release_cadence_minutes": {"value": 12.0, "status": "ok"},
            "pr_ci_p95_seconds": {"value": 40.0, "status": "ok"},
        },
    }
    curr_snap = {
        "wave_label": "wave-2",
        "metrics": {
            "release_cadence_minutes": {"value": 8.0, "status": "ok"},
            "pr_ci_p95_seconds": {"value": 70.0, "status": "ok"},
        },
    }

    receipt = ci.compute_wave_delta(curr_snap, previous=prev_snap, signing_key=key)
    ci.append_wave_delta_jsonl(receipt, jsonl_path)
    loaded = ci.load_wave_deltas_jsonl(jsonl_path)

    assert len(loaded) == 1
    first = loaded[0].to_dict() if hasattr(loaded[0], "to_dict") else loaded[0]
    deltas = first.get("metric_deltas", {})
    assert deltas["release_cadence_minutes"].get("direction") == "improved"
    assert deltas["pr_ci_p95_seconds"].get("direction") == "regressed"


# ---------------------------------------------------------------------------
# 7. Standalone HTML & Markdown renderer tests
# ---------------------------------------------------------------------------
def test_renderer_html_zero_external_cdn_and_three_svgs() -> None:
    rr = _load_report_renderer()
    html = rr.render_cockpit_html(_sample_receipt())

    lower = html.lower()
    assert "http://" not in lower
    assert "https://" not in lower
    assert "<script src=" not in lower
    assert "<link href=" not in lower
    assert "@import url(" not in lower

    svg_count = len(re.findall(r"<svg\b", html, flags=re.IGNORECASE))
    assert svg_count == 3, f"Expected 3 inline <svg> elements, found {svg_count}"


def test_renderer_html_xss_escaping() -> None:
    rr = _load_report_renderer()
    xss = "<script>alert(1)</script>"
    receipt = _sample_receipt(
        wave_label=f"wave-{xss}",
        repo_name=f"org/{xss}",
        alarms=[
            {
                "severity": "critical",
                "metric": "pr_ci_p95_seconds",
                "observed": 99.0,
                "threshold": 60.0,
                "message": f"boom {xss}",
            }
        ],
        metric_overrides={
            "open_issue_count": {
                "value": None,
                "status": "unavailable",
                "reason": f"gh error {xss}",
                "error": f"fatal {xss}",
            }
        },
        unavailable_metrics=["open_issue_count"],
    )

    html = rr.render_cockpit_html(receipt)
    assert xss not in html
    assert "&lt;script&gt;alert(1)&lt;/script&gt;" in html


def test_renderer_html_and_markdown_unavailable_metric_is_honest() -> None:
    rr = _load_report_renderer()
    receipt = _sample_receipt(
        metric_overrides={
            "open_issue_count": {
                "value": None,
                "status": "unavailable",
                "reason": "network disabled",
            }
        },
        unavailable_metrics=["open_issue_count"],
    )

    html = rr.render_cockpit_html(receipt)
    md = rr.render_cockpit_markdown(receipt)

    assert "UNAVAILABLE" in html.upper()
    assert "UNAVAILABLE" in md.upper()


def test_renderer_html_and_markdown_alarm_visibility_and_all_clear() -> None:
    rr = _load_report_renderer()
    alarm_receipt = _sample_receipt(
        alarms=[
            {
                "severity": "high",
                "metric": "pr_ci_p95_seconds",
                "observed": 88.5,
                "threshold": 60.0,
                "message": "CI p95 exceeded threshold",
            }
        ]
    )
    html_alarm = rr.render_cockpit_html(alarm_receipt)
    md_alarm = rr.render_cockpit_markdown(alarm_receipt)

    for output in (html_alarm, md_alarm):
        assert "high" in output.lower()
        assert "pr_ci_p95_seconds" in output
        assert "88.5" in output
        assert "60" in output

    clear_receipt = _sample_receipt(alarms=[])
    html_clear = rr.render_cockpit_html(clear_receipt)
    assert "all clear" in html_clear.lower()


def test_renderer_write_cockpit_reports_and_duck_typed_receipt(tmp_path: Path) -> None:
    rr = _load_report_renderer()
    payload = _sample_receipt()
    duck = _DuckReceipt(payload)

    assert rr.render_cockpit_html(duck) == rr.render_cockpit_html(payload)
    assert rr.render_cockpit_markdown(duck) == rr.render_cockpit_markdown(payload)

    paths = rr.write_cockpit_reports(duck, reports_dir=tmp_path)
    assert set(paths.keys()) >= {"html", "markdown"}
    html_path = Path(paths["html"])
    md_path = Path(paths["markdown"])
    assert html_path.name == "rsi_cockpit_live.html"
    assert md_path.name == "rsi_cockpit_live.md"
    assert html_path.is_file()
    assert md_path.is_file()


# ---------------------------------------------------------------------------
# 8. Full run_live_cockpit end-to-end
# ---------------------------------------------------------------------------
def test_run_live_cockpit_end_to_end(tmp_path: Path) -> None:
    pytest.importorskip("fractalpus.rsi_cockpit.delta_auditor")
    ci = pytest.importorskip("fractalpus.rsi_cockpit.compounding_index")
    rr = _load_report_renderer()

    repo = _init_tmp_git_repo(tmp_path)
    result = rr.run_live_cockpit(repo, allow_network=False)

    assert result is not None
    assert result["verified"] is True
    # Locate generated artifacts anywhere inside tmp_repo
    found_html = list(repo.rglob("rsi_cockpit_live.html"))
    found_md = list(repo.rglob("rsi_cockpit_live.md"))
    found_jsonl = list(repo.rglob("wave_deltas.jsonl"))

    assert found_html, "Expected rsi_cockpit_live.html to be created"
    assert found_md, "Expected rsi_cockpit_live.md to be created"
    assert found_jsonl, "Expected wave_deltas.jsonl to be created"

    records = ci.load_wave_deltas_jsonl(found_jsonl[0])
    assert len(records) >= 1
    key_path = repo / ".ops" / "rsi" / ".hmac_key"
    assert ci.verify_receipt(records[-1], key_path=key_path) is True
