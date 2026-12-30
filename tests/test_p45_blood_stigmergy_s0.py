"""Tests for P45-1 Pure-Blood S0 Stigmergy wiring and Python fallback parity."""

from __future__ import annotations

import math
from pathlib import Path
from unittest.mock import patch

import pytest

from fractalpus.stigmergic_board import pheromone as pheromone_mod
from fractalpus.stigmergic_board.board import StigmergicBoard, score_signals_s0
from fractalpus.stigmergic_board.pheromone import (
    DEFAULT_DECAY_LAMBDA,
    DEFAULT_REINFORCE_ALPHA,
    Pheromone,
    compute_decay_s0,
    resolve_stigmergy_s0_binary,
)


def _make_ph(
    pid: str,
    *,
    kind: str = "attract",
    scope: str = "app/core",
    summary: str = "test signal",
    created_at: float = 1000.0,
    ttl_seconds: float = 3600.0,
    strength: float = 1.0,
    access_count: int = 0,
    superseded_by: str | None = None,
) -> Pheromone:
    return Pheromone(
        pheromone_id=pid,
        kind=kind,  # type: ignore[arg-type]
        scope=scope,
        summary=summary,
        created_at=created_at,
        ttl_seconds=ttl_seconds,
        strength=strength,
        access_count=access_count,
        superseded_by=superseded_by,
    )


class TestResolveStigmergyS0Binary:
    def test_public_exports_present(self) -> None:
        assert "resolve_stigmergy_s0_binary" in pheromone_mod.__all__
        assert "compute_decay_s0" in pheromone_mod.__all__

    def test_env_empty_disables_binary(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", "")
        assert resolve_stigmergy_s0_binary() is None

    def test_env_nonexistent_returns_none(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        missing = tmp_path / "does_not_exist_stigmergy_s0.exe"
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", str(missing))
        assert resolve_stigmergy_s0_binary() is None

    def test_env_existing_file_returns_resolved_path(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        fake_bin = tmp_path / "stigmergy_s0.exe"
        fake_bin.write_bytes(b"stub")
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", str(fake_bin))
        assert resolve_stigmergy_s0_binary() == fake_bin.resolve()

    def test_disable_native_blood_opt_out(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        fake_bin = tmp_path / "stigmergy_s0.exe"
        fake_bin.write_bytes(b"stub")
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", str(fake_bin))
        monkeypatch.setenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", "1")
        assert resolve_stigmergy_s0_binary() is None

    def test_discovers_release_before_debug(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.delenv("FRACTALPUS_STIGMERGY_S0_BIN", raising=False)
        monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
        rel_dir = tmp_path / "fractalpus-native" / "stigmergy_s0" / "target" / "release"
        dbg_dir = tmp_path / "fractalpus-native" / "stigmergy_s0" / "target" / "debug"
        rel_dir.mkdir(parents=True)
        dbg_dir.mkdir(parents=True)
        dbg_bin = dbg_dir / "stigmergy_s0.exe"
        dbg_bin.write_bytes(b"dbg")
        assert resolve_stigmergy_s0_binary(repo_root=tmp_path) == dbg_bin.resolve()

        rel_bin = rel_dir / "stigmergy_s0.exe"
        rel_bin.write_bytes(b"rel")
        assert resolve_stigmergy_s0_binary(repo_root=tmp_path) == rel_bin.resolve()


class TestComputeDecayPythonFallback:
    def test_superseded_returns_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", "")
        eff, reason, engine = compute_decay_s0(
            strength=0.9,
            created_at=1000.0,
            ttl_seconds=3600.0,
            access_count=5,
            now=1100.0,
            superseded=True,
        )
        assert eff == 0.0
        assert reason == "superseded"
        assert engine == "python_fallback"

    def test_expired_returns_zero(self, monkeypatch: pytest.MonkeyPatch) -> None:
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", "")
        eff, reason, engine = compute_decay_s0(
            strength=0.9,
            created_at=1000.0,
            ttl_seconds=60.0,
            access_count=0,
            now=1060.0,
        )
        assert eff == 0.0
        assert reason == "expired"
        assert engine == "python_fallback"

    def test_zero_dt_preserves_clamped_strength(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", "")
        eff, reason, engine = compute_decay_s0(
            strength=0.75,
            created_at=1000.0,
            ttl_seconds=3600.0,
            access_count=0,
            now=1000.0,
        )
        assert math.isclose(eff, 0.75, rel_tol=1e-12)
        assert reason == "zero_dt"
        assert engine == "python_fallback"

    def test_reinforced_decays_slower_than_unreinforced(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", "")
        unreinf, r1, e1 = compute_decay_s0(
            strength=1.0,
            created_at=1000.0,
            ttl_seconds=7200.0,
            access_count=0,
            now=2000.0,
        )
        reinf, r2, e2 = compute_decay_s0(
            strength=1.0,
            created_at=1000.0,
            ttl_seconds=7200.0,
            access_count=5,
            now=2000.0,
        )
        assert r1 == "decayed" and e1 == "python_fallback"
        assert r2 == "decayed" and e2 == "python_fallback"
        expected_unreinf = math.exp(-DEFAULT_DECAY_LAMBDA * 1000.0)
        denom = 1.0 + DEFAULT_REINFORCE_ALPHA * math.log(6.0)
        expected_reinf = math.exp(-(DEFAULT_DECAY_LAMBDA * 1000.0) / denom)
        assert math.isclose(unreinf, expected_unreinf, rel_tol=1e-12)
        assert math.isclose(reinf, expected_reinf, rel_tol=1e-12)
        assert reinf > unreinf

    def test_effective_strength_wires_compute_decay_s0(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", "")
        ph = _make_ph("ph-eff", created_at=1000.0, ttl_seconds=3600.0, strength=0.8)
        with patch(
            "fractalpus.stigmergic_board.pheromone.compute_decay_s0",
            wraps=compute_decay_s0,
        ) as spy:
            val = ph.effective_strength(now=1500.0)
            spy.assert_called_once()
        assert isinstance(val, float)
        assert 0.0 < val < 0.8

    def test_corrupt_binary_falls_back_gracefully(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        fake_bin = tmp_path / "stigmergy_s0.exe"
        fake_bin.write_bytes(b"not-a-real-binary")
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", str(fake_bin))
        eff, reason, engine = compute_decay_s0(
            strength=0.6,
            created_at=1000.0,
            ttl_seconds=3600.0,
            access_count=0,
            now=1000.0,
        )
        assert math.isclose(eff, 0.6, rel_tol=1e-12)
        assert reason == "zero_dt"
        assert engine == "python_fallback"


class TestScoreSignalsAndBoard:
    def test_cone_match_and_arbitration_python_fallback(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", "")
        now = 1000.0
        signals = [
            _make_ph("exact-attract", kind="attract", scope="app/core", strength=0.9, created_at=now),
            _make_ph("child-repel", kind="repel", scope="app/core/db", strength=0.8, created_at=now),
            _make_ph("child-claim", kind="claim", scope="app/core/db", strength=0.4, created_at=now),
            _make_ph("anc-attract", kind="attract", scope="app", strength=0.5, created_at=now),
            _make_ph("anc-repel", kind="repel", scope="app", strength=0.5, created_at=now),
            _make_ph("unrelated", kind="attract", scope="other/mod", strength=0.7, created_at=now),
            _make_ph("sup", kind="attract", scope="app/core", strength=1.0, created_at=now, superseded_by="x"),
            _make_ph("exp", kind="attract", scope="app/core", strength=1.0, created_at=500.0, ttl_seconds=100.0),
            _make_ph("weak", kind="attract", scope="app/core", strength=0.01, created_at=now),
        ]
        result = score_signals_s0(signals, now=now, min_strength=0.05, prefix="app/core")
        assert result["ok"] is True
        assert result["engine"] == "python_fallback"
        assert set(result["ranked_ids"]) == {
            "exact-attract",
            "child-repel",
            "child-claim",
            "anc-attract",
            "anc-repel",
            "unrelated",
        }
        assert result["ranked_ids"][0] == "exact-attract"

        by_id = {entry["pheromone_id"]: entry for entry in result["scores"]}
        assert by_id["exact-attract"]["cone_match"] == 3
        assert by_id["child-repel"]["cone_match"] == 2
        assert by_id["anc-attract"]["cone_match"] == 1
        assert by_id["unrelated"]["cone_match"] == 0

        arb = {entry["scope"]: entry for entry in result["scope_arbitration"]}
        assert arb["app/core"]["verdict"] == "attract"
        assert arb["app/core/db"]["verdict"] == "repel"
        assert math.isclose(arb["app/core/db"]["net_score"], -0.6, rel_tol=1e-9)
        assert arb["app"]["verdict"] == "neutral"
        assert math.isclose(arb["app"]["net_score"], 0.0, abs_tol=1e-12)

    def test_ranking_tie_break_by_created_at_desc(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", "")
        now = 2000.0
        older = _make_ph("older", created_at=1990.0, strength=0.5, ttl_seconds=3600.0)
        newer = _make_ph("newer", created_at=2000.0, strength=0.5, ttl_seconds=3600.0)
        result = score_signals_s0([older, newer], now=now, min_strength=0.05)
        assert result["ranked_ids"] == ["newer", "older"]

    def test_board_recall_and_digest_wiring(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", "")
        now = 1000.0
        board = StigmergicBoard(board_dir=tmp_path / "board")
        try:
            board.post(
                pheromone_id="p-attract",
                kind="attract",
                scope="svc/api",
                summary="fast endpoint pattern",
                strength=0.9,
                created_at=now,
            )
            board.post(
                pheromone_id="p-repel",
                kind="repel",
                scope="svc/api/legacy",
                summary="deadlock hazard",
                strength=0.8,
                created_at=now,
            )
            board.post(
                pheromone_id="p-claim",
                kind="claim",
                scope="svc/api/legacy",
                summary="investigating deadlock",
                strength=0.4,
                created_at=now,
            )

            hits = board.recall("svc/api", now=now)
            assert [h.pheromone_id for h in hits] == ["p-attract", "p-repel", "p-claim"]

            digest = board.digest_for_agent("svc/api", use_jev=False, now=now)
            assert digest["s0_engine"] == "python_fallback"
            assert isinstance(digest["scope_arbitration"], list)
            arb = {item["scope"]: item for item in digest["scope_arbitration"]}
            assert arb["svc/api"]["verdict"] == "attract"
            assert arb["svc/api/legacy"]["verdict"] == "repel"

            empty_digest = board.digest_for_agent("nonexistent/scope", use_jev=False, now=now)
            assert empty_digest["s0_engine"] == "python_fallback"
            assert empty_digest["scope_arbitration"] == []
        finally:
            board.close()


class TestLiveNativeBloodS0Parity:
    def _require_native_bin(self, monkeypatch: pytest.MonkeyPatch) -> Path:
        monkeypatch.delenv("FRACTALPUS_STIGMERGY_S0_BIN", raising=False)
        monkeypatch.delenv("FRACTALPUS_DISABLE_NATIVE_BLOOD", raising=False)
        bin_path = resolve_stigmergy_s0_binary()
        if bin_path is None:
            pytest.skip("stigmergy_s0 native binary not built yet")
        return bin_path

    def test_decay_parity_native_vs_python(self, monkeypatch: pytest.MonkeyPatch) -> None:
        self._require_native_bin(monkeypatch)
        cases = [
            {"strength": 0.9, "created_at": 1000.0, "ttl_seconds": 3600.0, "access_count": 2, "now": 1500.0, "superseded": True},
            {"strength": 0.9, "created_at": 1000.0, "ttl_seconds": 60.0, "access_count": 0, "now": 1060.0, "superseded": False},
            {"strength": 0.7, "created_at": 1000.0, "ttl_seconds": 3600.0, "access_count": 0, "now": 1000.0, "superseded": False},
            {"strength": 1.0, "created_at": 1000.0, "ttl_seconds": 7200.0, "access_count": 0, "now": 2200.0, "superseded": False},
            {"strength": 0.85, "created_at": 1000.0, "ttl_seconds": 7200.0, "access_count": 7, "now": 2200.0, "superseded": False},
        ]
        for kwargs in cases:
            monkeypatch.delenv("FRACTALPUS_STIGMERGY_S0_BIN", raising=False)
            n_eff, n_reason, n_engine = compute_decay_s0(**kwargs)
            assert n_engine == "blood_s0"

            monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", "")
            p_eff, p_reason, p_engine = compute_decay_s0(**kwargs)
            assert p_engine == "python_fallback"

            assert n_reason == p_reason
            assert math.isclose(n_eff, p_eff, rel_tol=1e-9, abs_tol=1e-9)

    def test_score_signals_parity_native_vs_python(
        self, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        self._require_native_bin(monkeypatch)
        now = 5000.0
        signals = [
            _make_ph("s-exact", kind="attract", scope="pkg/mod", strength=0.9, created_at=4800.0, access_count=3),
            _make_ph("s-child-r", kind="repel", scope="pkg/mod/sub", strength=0.95, created_at=4900.0),
            _make_ph("s-child-c", kind="claim", scope="pkg/mod/sub", strength=0.4, created_at=4900.0),
            _make_ph("s-anc-a", kind="attract", scope="pkg", strength=0.6, created_at=4950.0),
            _make_ph("s-anc-r", kind="repel", scope="pkg", strength=0.6, created_at=4950.0),
            _make_ph("s-sup", kind="attract", scope="pkg/mod", strength=1.0, created_at=now, superseded_by="other"),
            _make_ph("s-weak", kind="attract", scope="pkg/mod", strength=0.01, created_at=now),
        ]
        monkeypatch.delenv("FRACTALPUS_STIGMERGY_S0_BIN", raising=False)
        native = score_signals_s0(signals, now=now, min_strength=0.05, prefix="pkg/mod")
        assert native["engine"] == "blood_s0"

        monkeypatch.setenv("FRACTALPUS_STIGMERGY_S0_BIN", "")
        py = score_signals_s0(signals, now=now, min_strength=0.05, prefix="pkg/mod")
        assert py["engine"] == "python_fallback"

        assert native["ranked_ids"] == py["ranked_ids"]
        n_scores = {s["pheromone_id"]: s for s in native["scores"]}
        p_scores = {s["pheromone_id"]: s for s in py["scores"]}
        for pid, p_entry in p_scores.items():
            assert n_scores[pid]["cone_match"] == p_entry["cone_match"]
            assert math.isclose(
                n_scores[pid]["effective_strength"],
                p_entry["effective_strength"],
                rel_tol=1e-9,
                abs_tol=1e-9,
            )

        n_arb = {a["scope"]: a for a in native["scope_arbitration"]}
        p_arb = {a["scope"]: a for a in py["scope_arbitration"]}
        assert set(n_arb) == set(p_arb)
        for scope_key, p_entry in p_arb.items():
            assert n_arb[scope_key]["verdict"] == p_entry["verdict"]
            assert math.isclose(
                n_arb[scope_key]["net_score"],
                p_entry["net_score"],
                rel_tol=1e-9,
                abs_tol=1e-9,
            )

    def test_board_digest_reports_blood_s0_engine(
        self, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        self._require_native_bin(monkeypatch)
        now = 1000.0
        board = StigmergicBoard(board_dir=tmp_path / "board_native")
        try:
            board.post(
                pheromone_id="n-1",
                kind="repel",
                scope="ops/deploy",
                summary="broken migration",
                strength=0.9,
                created_at=now,
            )
            digest = board.digest_for_agent("ops/deploy", use_jev=False, now=now)
            assert digest["s0_engine"] == "blood_s0"
            assert any(
                item["scope"] == "ops/deploy" and item["verdict"] == "repel"
                for item in digest["scope_arbitration"]
            )
        finally:
            board.close()
