from __future__ import annotations

import hashlib
import json
import threading
from pathlib import Path
from types import SimpleNamespace

import pytest

from fractalpus.ghost_hands.crucible_leaderboard import (
    VERIFICATION_TIER_LIVE,
    VERIFICATION_TIER_UNIT,
    CrucibleLeaderboard,
    LeaderboardEntry,
    compute_percentiles,
    entry_from_crucible_report,
    provenance_to_verification_tier,
)
from fractalpus.ghost_hands.selector_migrator import (
    SelectorStep,
    apply_migration_patch,
    detect_drift,
    evaluate_html_fixture_crucible,
    rollback_migration_patch,
    synthesize_migration_patch,
)

BASELINE_HTML = """<!doctype html>
<html>
  <body>
    <main id="app">
      <form id="checkout-form">
        <button id="submit-btn" class="btn primary" data-testid="checkout-submit" aria-label="Complete Purchase" role="button">
          Complete Purchase
        </button>
        <input id="email-field" type="email" name="customer_email" data-testid="email-input" placeholder="you@example.com" />
      </form>
    </main>
  </body>
</html>
"""

MUTATED_HTML = """<!doctype html>
<html>
  <body>
    <div class="layout-shell-v2">
      <section class="card-container">
        <div class="actions-wrapper">
          <button id="pay-now-v2" class="action-cta" data-testid="checkout-submit" aria-label="Complete Purchase" role="button">
            Complete Purchase
          </button>
        </div>
        <div class="field-group">
          <input id="contact-email-v2" type="email" name="customer_email" data-testid="email-input" placeholder="you@example.com" />
        </div>
      </section>
    </div>
  </body>
</html>
"""

DELETED_ELEMENT_HTML = """<!doctype html>
<html>
  <body>
    <main id="app">
      <p>Nothing actionable here.</p>
    </main>
  </body>
</html>
"""

AMBIGUOUS_HTML = """<!doctype html>
<html>
  <body>
    <div class="row">
      <button class="action" role="button">Confirm</button>
      <button class="action" role="button">Confirm</button>
    </div>
  </body>
</html>
"""


def _make_entry(
    *,
    run_id: str,
    timestamp_utc: str,
    app_fixture_id: str = "checkout_fixture",
    adapter_exercised: str = "html_dom_crucible",
    pass_rate: float = 1.0,
    passed_steps: int = 2,
    total_steps: int = 2,
    p50_latency_ms: float = 10.0,
    p95_latency_ms: float = 20.0,
    verification_tier: str = VERIFICATION_TIER_UNIT,
    provenance: str = "local_html_fixture",
    git_sha: str = "deadbeef",
) -> LeaderboardEntry:
    return LeaderboardEntry(
        run_id=run_id,
        timestamp_utc=timestamp_utc,
        app_fixture_id=app_fixture_id,
        adapter_exercised=adapter_exercised,
        pass_rate=pass_rate,
        passed_steps=passed_steps,
        total_steps=total_steps,
        p50_latency_ms=p50_latency_ms,
        p95_latency_ms=p95_latency_ms,
        git_sha=git_sha,
        verification_tier=verification_tier,
        provenance=provenance,
    )


def test_html_fixture_crucible_persists_real_leaderboard_entry(tmp_path: Path) -> None:
    board = CrucibleLeaderboard(tmp_path / "leaderboard.jsonl", repo_root=tmp_path)
    steps = [
        SelectorStep(step_id="submit", selector="#submit-btn", expected_text="Complete Purchase"),
        SelectorStep(step_id="email", selector="#email-field", expected_tag="input"),
    ]

    result = evaluate_html_fixture_crucible(
        BASELINE_HTML,
        steps,
        app_fixture_id="checkout_app",
        adapter_exercised="html_dom_crucible",
        leaderboard=board,
        verification_tier=VERIFICATION_TIER_UNIT,
        provenance="local_html_fixture",
        git_sha="abc1234",
        metadata={"suite": "acceptance"},
    )

    assert result.total_steps == 2
    assert result.passed_steps == 2
    assert result.pass_rate == 1.0
    assert result.p50_latency_ms >= 0.0
    assert result.p95_latency_ms >= result.p50_latency_ms
    assert result.leaderboard_entry is not None

    loaded = board.load_entries()
    assert len(loaded) == 1
    entry = loaded[0]
    assert entry.app_fixture_id == "checkout_app"
    assert entry.adapter_exercised == "html_dom_crucible"
    assert entry.pass_rate == 1.0
    assert entry.passed_steps == 2
    assert entry.total_steps == 2
    assert entry.p50_latency_ms == result.p50_latency_ms
    assert entry.p95_latency_ms == result.p95_latency_ms
    assert entry.timestamp_utc
    assert entry.git_sha == "abc1234"
    assert entry.verification_tier == VERIFICATION_TIER_UNIT
    assert len(entry.entry_sha256) == 64
    assert entry.entry_sha256 == result.leaderboard_entry.entry_sha256

    roundtripped = LeaderboardEntry.from_dict(entry.to_dict())
    assert roundtripped.entry_sha256 == entry.entry_sha256


def test_trend_alerts_recovery_empty_single_noise_and_baseline_window(tmp_path: Path) -> None:
    board = CrucibleLeaderboard(tmp_path / "leaderboard.jsonl", repo_root=tmp_path)

    empty = board.compute_trend(
        app_fixture_id="checkout_fixture",
        adapter_exercised="html_dom_crucible",
        verification_tier=VERIFICATION_TIER_UNIT,
    )
    assert empty.run_count == 0
    assert empty.pass_rate_delta == 0.0
    assert empty.p50_latency_delta_ms == 0.0
    assert empty.p95_latency_delta_ms == 0.0
    assert empty.regression_detected is False
    assert empty.alerts == ()

    board.append(
        _make_entry(
            run_id="r1",
            timestamp_utc="2026-12-30T00:00:01Z",
            pass_rate=1.0,
            passed_steps=10,
            total_steps=10,
            p50_latency_ms=10.0,
            p95_latency_ms=20.0,
        )
    )
    single = board.compute_trend(
        app_fixture_id="checkout_fixture",
        adapter_exercised="html_dom_crucible",
        verification_tier=VERIFICATION_TIER_UNIT,
    )
    assert single.run_count == 1
    assert single.pass_rate_delta == 0.0
    assert single.regression_detected is False
    assert single.alerts == ()

    # Regress pass rate (critical) and p50/p95 latency (warning/critical)
    board.append(
        _make_entry(
            run_id="r2",
            timestamp_utc="2026-12-30T00:00:02Z",
            pass_rate=0.80,
            passed_steps=8,
            total_steps=10,
            p50_latency_ms=13.5,
            p95_latency_ms=35.0,
        )
    )
    regressed = board.compute_trend(
        app_fixture_id="checkout_fixture",
        adapter_exercised="html_dom_crucible",
        verification_tier=VERIFICATION_TIER_UNIT,
    )
    assert regressed.regression_detected is True
    by_metric = {alert.metric: alert for alert in regressed.alerts}
    assert by_metric["pass_rate"].severity == "critical"
    assert by_metric["p50_latency_ms"].severity == "warning"
    assert by_metric["p95_latency_ms"].severity == "critical"

    # Subsequent improvement clears alerts
    board.append(
        _make_entry(
            run_id="r3",
            timestamp_utc="2026-12-30T00:00:03Z",
            pass_rate=1.0,
            passed_steps=10,
            total_steps=10,
            p50_latency_ms=10.0,
            p95_latency_ms=20.0,
        )
    )
    recovered = board.compute_trend(
        app_fixture_id="checkout_fixture",
        adapter_exercised="html_dom_crucible",
        verification_tier=VERIFICATION_TIER_UNIT,
    )
    assert recovered.regression_detected is False
    assert recovered.alerts == ()

    # Sub-millisecond noise below latency_min_delta_ms must not alert
    noise_board = CrucibleLeaderboard(tmp_path / "noise.jsonl", repo_root=tmp_path)
    noise_board.append(
        _make_entry(run_id="n1", timestamp_utc="2026-12-30T00:01:01Z", p50_latency_ms=0.2, p95_latency_ms=0.4)
    )
    noise_board.append(
        _make_entry(run_id="n2", timestamp_utc="2026-12-30T00:01:02Z", p50_latency_ms=0.8, p95_latency_ms=1.1)
    )
    noisy = noise_board.compute_trend(
        app_fixture_id="checkout_fixture",
        adapter_exercised="html_dom_crucible",
        verification_tier=VERIFICATION_TIER_UNIT,
        latency_min_delta_ms=1.0,
    )
    assert noisy.regression_detected is False
    assert noisy.alerts == ()

    # baseline_window median mode uses median of prior window
    window_board = CrucibleLeaderboard(tmp_path / "window.jsonl", repo_root=tmp_path)
    for idx, (rate, p50, p95) in enumerate(
        [(1.0, 10.0, 20.0), (1.0, 50.0, 80.0), (1.0, 12.0, 22.0), (0.90, 20.0, 40.0)],
        start=1,
    ):
        window_board.append(
            _make_entry(
                run_id=f"w{idx}",
                timestamp_utc=f"2026-12-30T00:02:0{idx}Z",
                pass_rate=rate,
                passed_steps=int(rate * 10),
                total_steps=10,
                p50_latency_ms=p50,
                p95_latency_ms=p95,
            )
        )
    window_trend = window_board.compute_trend(
        app_fixture_id="checkout_fixture",
        adapter_exercised="html_dom_crucible",
        verification_tier=VERIFICATION_TIER_UNIT,
        baseline_window=3,
    )
    # Median of [10.0, 50.0, 12.0] is 12.0; median of [20.0, 80.0, 22.0] is 22.0
    assert window_trend.baseline_p50_ms == pytest.approx(12.0)
    assert window_trend.baseline_p95_ms == pytest.approx(22.0)
    assert window_trend.regression_detected is True


def test_tier_isolation_provenance_mapping_and_duck_typed_report(tmp_path: Path) -> None:
    assert provenance_to_verification_tier("native_live") == VERIFICATION_TIER_LIVE
    assert provenance_to_verification_tier("synthetic") == VERIFICATION_TIER_UNIT
    assert provenance_to_verification_tier("local_html_fixture") == VERIFICATION_TIER_UNIT
    assert provenance_to_verification_tier("mock") == VERIFICATION_TIER_UNIT
    with pytest.raises(ValueError):
        provenance_to_verification_tier("mystery_backend")

    p50, p95 = compute_percentiles([10.0, 20.0, 30.0, 40.0])
    assert p50 == pytest.approx(25.0)
    assert p95 > p50
    assert compute_percentiles([]) == (0.0, 0.0)

    report = SimpleNamespace(
        scenarios=[
            SimpleNamespace(ok=True, duration_ms=12.0),
            SimpleNamespace(ok=False, duration_ms=28.0),
        ],
        execution_provenance="native_live",
        timestamp_utc="2026-12-30T01:00:00Z",
    )
    live_entry = entry_from_crucible_report(
        report,
        app_fixture_id="shared_app",
        adapter_exercised="desktop_adapter",
        git_sha="feedface",
    )
    assert live_entry.verification_tier == VERIFICATION_TIER_LIVE
    assert live_entry.passed_steps == 1
    assert live_entry.total_steps == 2
    assert live_entry.pass_rate == pytest.approx(0.5)

    board = CrucibleLeaderboard(tmp_path / "tiers.jsonl", repo_root=tmp_path)
    board.append(
        _make_entry(
            run_id="u1",
            timestamp_utc="2026-12-30T01:00:01Z",
            app_fixture_id="shared_app",
            adapter_exercised="desktop_adapter",
            pass_rate=1.0,
            p50_latency_ms=10.0,
            p95_latency_ms=15.0,
            verification_tier=VERIFICATION_TIER_UNIT,
            provenance="local_html_fixture",
        )
    )
    board.append(
        _make_entry(
            run_id="u2",
            timestamp_utc="2026-12-30T01:00:02Z",
            app_fixture_id="shared_app",
            adapter_exercised="desktop_adapter",
            pass_rate=1.0,
            p50_latency_ms=10.5,
            p95_latency_ms=15.5,
            verification_tier=VERIFICATION_TIER_UNIT,
            provenance="local_html_fixture",
        )
    )
    board.append(live_entry)

    unit_trend = board.compute_trend(
        app_fixture_id="shared_app",
        adapter_exercised="desktop_adapter",
        verification_tier=VERIFICATION_TIER_UNIT,
    )
    live_trend = board.compute_trend(
        app_fixture_id="shared_app",
        adapter_exercised="desktop_adapter",
        verification_tier=VERIFICATION_TIER_LIVE,
    )
    assert unit_trend.run_count == 2
    assert unit_trend.regression_detected is False
    assert live_trend.run_count == 1
    assert live_trend.latest_pass_rate == pytest.approx(0.5)

    summary = board.summarize_by_tier()
    assert summary[VERIFICATION_TIER_UNIT]["run_count"] == 2
    assert summary[VERIFICATION_TIER_LIVE]["run_count"] == 1
    assert summary[VERIFICATION_TIER_UNIT]["cohort_count"] == 1
    assert summary[VERIFICATION_TIER_LIVE]["cohort_count"] == 1


def test_concurrent_appends_no_retention_cap_and_corrupt_line_error(tmp_path: Path) -> None:
    path = tmp_path / "concurrent.jsonl"
    board = CrucibleLeaderboard(path, repo_root=tmp_path)
    errors: list[BaseException] = []

    def worker(tid: int) -> None:
        try:
            for seq in range(20):
                board.append(
                    _make_entry(
                        run_id=f"t{tid}-r{seq}",
                        timestamp_utc=f"2026-12-30T02:{tid:02d}:{seq:02d}Z",
                    )
                )
        except BaseException as exc:  # noqa: BLE001  # pragma: no cover
            errors.append(exc)

    threads = [threading.Thread(target=worker, args=(i,)) for i in range(8)]
    for t in threads:
        t.start()
    for t in threads:
        t.join()

    assert errors == []
    entries = board.load_entries()
    assert len(entries) == 160
    assert len({e.run_id for e in entries}) == 160

    # No retention cap: append 250 more entries (410 total) and confirm all retained
    for idx in range(250):
        board.append(
            _make_entry(
                run_id=f"retain-{idx}",
                timestamp_utc="2026-12-30T03:00:00Z",
            )
        )
    all_entries = board.load_entries()
    assert len(all_entries) == 410

    # Corrupt line raises explicit ValueError with line number
    corrupt_path = tmp_path / "corrupt.jsonl"
    corrupt_board = CrucibleLeaderboard(corrupt_path, repo_root=tmp_path)
    corrupt_board.append(_make_entry(run_id="ok-1", timestamp_utc="2026-12-30T04:00:00Z"))
    with corrupt_path.open("a", encoding="utf-8") as fh:
        fh.write("{not valid json\n")

    with pytest.raises(ValueError, match="2"):
        corrupt_board.load_entries()


def test_full_drift_auto_heal_apply_and_reverify(tmp_path: Path) -> None:
    board = CrucibleLeaderboard(tmp_path / "heal.jsonl", repo_root=tmp_path)
    selector_map_path = tmp_path / "selectors.json"
    initial_map = {"submit": "#submit-btn"}
    selector_map_path.write_text(json.dumps(initial_map, indent=2), encoding="utf-8")

    # 1. Baseline HTML passes 100%
    baseline_result = evaluate_html_fixture_crucible(
        BASELINE_HTML,
        [SelectorStep(step_id="submit", selector=initial_map["submit"], expected_text="Complete Purchase")],
        app_fixture_id="checkout_heal",
        leaderboard=board,
    )
    assert baseline_result.pass_rate == 1.0

    # 2. Mutated HTML breaks old selector -> detect_drift flags "missing"
    findings = detect_drift(MUTATED_HTML, initial_map)
    assert len(findings) == 1
    assert findings[0].status == "missing"

    # 3. Synthesize patch using baseline_html
    patch = synthesize_migration_patch(
        MUTATED_HTML,
        "#submit-btn",
        step_id="submit",
        baseline_html=BASELINE_HTML,
    )
    assert patch.status == "ready"
    assert patch.deopt_bailout is None
    assert patch.new_selector is not None

    # 4. Apply atomically to JSON selector map on disk
    apply_result = apply_migration_patch(selector_map_path, patch, html=MUTATED_HTML)
    assert apply_result.ok is True
    assert apply_result.applied is True
    assert apply_result.rolled_back is False
    assert apply_result.verification_pass_rate == 1.0

    patched_map = json.loads(selector_map_path.read_text(encoding="utf-8"))
    assert patched_map["submit"] == patch.new_selector

    # 5. Re-verify mutated HTML with patched selector map -> 100% pass rate restored
    reverify_result = evaluate_html_fixture_crucible(
        MUTATED_HTML,
        [SelectorStep(step_id="submit", selector=patched_map["submit"], expected_text="Complete Purchase")],
        app_fixture_id="checkout_heal",
        leaderboard=board,
    )
    assert reverify_result.pass_rate == 1.0
    assert len(board.load_entries()) == 2


def test_rollback_safety_on_verifier_failure_exception_and_direct_rollback(tmp_path: Path) -> None:
    map_path = tmp_path / "selectors.json"
    original_bytes = b'{\n  "submit": "#submit-btn"\n}\n'
    map_path.write_bytes(original_bytes)
    expected_hash = hashlib.sha256(original_bytes).hexdigest()

    patch = synthesize_migration_patch(
        MUTATED_HTML,
        "#submit-btn",
        step_id="submit",
        baseline_html=BASELINE_HTML,
    )
    assert patch.status == "ready"

    # Verifier returns 0.5 (failure)
    res_fail = apply_migration_patch(map_path, patch, verifier=lambda _m: 0.5)
    assert res_fail.ok is False
    assert res_fail.applied is False
    assert res_fail.rolled_back is True
    assert res_fail.pre_hash == expected_hash
    assert res_fail.post_hash == expected_hash
    assert map_path.read_bytes() == original_bytes
    assert res_fail.deopt_bailout is not None
    assert res_fail.deopt_bailout.reason == "post_patch_verification_failed"

    # Verifier raises RuntimeError
    def boom(_m: dict[str, str]) -> float:
        raise RuntimeError("verification exploded")

    res_exc = apply_migration_patch(map_path, patch, verifier=boom)
    assert res_exc.ok is False
    assert res_exc.applied is False
    assert res_exc.rolled_back is True
    assert res_exc.post_hash == res_exc.pre_hash == expected_hash
    assert map_path.read_bytes() == original_bytes
    assert res_exc.deopt_bailout is not None
    assert res_exc.deopt_bailout.reason == "post_patch_verification_failed"

    # Direct rollback_migration_patch on file target
    applied_file = apply_migration_patch(map_path, patch)
    assert applied_file.ok is True
    assert map_path.read_bytes() != original_bytes
    assert rollback_migration_patch(map_path, applied_file.patch) is True
    assert map_path.read_bytes() == original_bytes

    # Direct rollback_migration_patch on dict target
    target_dict = {"submit": "#submit-btn"}
    applied_dict = apply_migration_patch(target_dict, patch)
    assert applied_dict.ok is True
    assert target_dict["submit"] == patch.new_selector
    assert rollback_migration_patch(target_dict, applied_dict.patch) is True
    assert target_dict == {"submit": "#submit-btn"}


def test_fail_closed_deopt_bailout_for_deleted_and_ambiguous_elements() -> None:
    deleted_patch = synthesize_migration_patch(
        DELETED_ELEMENT_HTML,
        "#submit-btn",
        step_id="submit",
        baseline_html=BASELINE_HTML,
    )
    assert deleted_patch.new_selector is None
    assert deleted_patch.status == "deopt_bailout"
    assert deleted_patch.deopt_bailout is not None

    ambiguous_patch = synthesize_migration_patch(
        AMBIGUOUS_HTML,
        "#missing-confirm",
        step_id="confirm",
        expected_hints={"text": "Confirm", "role": "button", "tag": "button"},
    )
    assert ambiguous_patch.new_selector is None
    assert ambiguous_patch.status == "deopt_bailout"
    assert ambiguous_patch.deopt_bailout is not None
