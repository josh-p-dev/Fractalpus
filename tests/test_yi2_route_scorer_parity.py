"""Parity tests for Pure-Blood skill_route_s0 route_scorer (score-routes / route-score)."""

from __future__ import annotations

import json
import os
import re
import shutil
import subprocess
import sys
from pathlib import Path

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
CRATE_DIR = REPO_ROOT / "fractalpus-native" / "skill_route_s0"
BLOOD_LOCATOR = REPO_ROOT / "fractalpus-native" / "toolchain" / "blood_locator.py"


def _find_blood_exe() -> str | None:
    if BLOOD_LOCATOR.is_file():
        proc = subprocess.run(
            [sys.executable, "-B", str(BLOOD_LOCATOR), "--tool", "blood"],
            capture_output=True,
            text=True,
            encoding="utf-8",
            timeout=10,
            check=False,
        )
        candidate = proc.stdout.strip()
        if proc.returncode == 0 and candidate and Path(candidate).is_file():
            return candidate
    return shutil.which("blood")


def _rs_normalize(text: str) -> str:
    chars: list[str] = []
    for ch in text:
        code = ord(ch)
        if 65 <= code <= 90:
            chars.append(chr(code + 32))
        else:
            chars.append(ch)
    lowered = "".join(chars)
    parts: list[str] = []
    current: list[str] = []
    for ch in lowered:
        if ord(ch) in (32, 9, 10, 13):
            if current:
                parts.append("".join(current))
                current = []
        else:
            current.append(ch)
    if current:
        parts.append("".join(current))
    return " ".join(parts)


def _rs_split_tokens(text: str) -> list[str]:
    lowered = "".join(chr(ord(c) + 32) if 65 <= ord(c) <= 90 else c for c in text)
    return re.findall(r"[a-z0-9]+", lowered)


def _reference_score_routes(payload: dict[str, object]) -> dict[str, object]:
    query = str(payload.get("query", ""))
    extra_tokens = list(payload.get("tokens", []))  # type: ignore[arg-type]
    candidates = list(payload.get("candidates", []))  # type: ignore[arg-type]

    seen_query: set[str] = set()
    query_tokens: list[str] = []
    for tok in _rs_split_tokens(query):
        if tok not in seen_query:
            seen_query.add(tok)
            query_tokens.append(tok)
    for item in extra_tokens:
        for tok in _rs_split_tokens(str(item)):
            if tok not in seen_query:
                seen_query.add(tok)
                query_tokens.append(tok)

    norm_query = _rs_normalize(query)
    ranked: list[dict[str, object]] = []

    for cand in candidates:
        assert isinstance(cand, dict)
        if not cand["enabled"]:
            continue
        name = str(cand["name"])
        norm_name = _rs_normalize(name)
        exact_match = bool(norm_query) and norm_name == norm_query
        prefix_match = (
            (not exact_match)
            and bool(norm_query)
            and bool(norm_name)
            and (norm_name.startswith(norm_query) or norm_query.startswith(norm_name))
        )
        exact_bonus = 1000 if exact_match else 0
        prefix_bonus = 400 if prefix_match else 0

        candidate_tokens: set[str] = set(_rs_split_tokens(name))
        for kw in cand["keywords"]:
            kw_str = str(kw)
            norm_kw = _rs_normalize(kw_str)
            if norm_kw:
                candidate_tokens.add(norm_kw)
            candidate_tokens.update(_rs_split_tokens(kw_str))

        keyword_hits = sum(1 for t in query_tokens if t in candidate_tokens)
        keyword_bonus = keyword_hits * 150
        base_priority = int(cand["priority"]) * 10
        lat = max(0, int(cand["latency_ms"]))
        cost = max(0, int(cand["cost_units"]))
        penalty = (lat // 50) + (cost * 5)
        score = base_priority + exact_bonus + prefix_bonus + keyword_bonus - penalty

        ranked.append(
            {
                "name": name,
                "score": score,
                "exact_match": exact_match,
                "prefix_match": prefix_match,
                "keyword_hits": keyword_hits,
                "penalty": penalty,
            }
        )

    ranked.sort(key=lambda r: (-int(r["score"]), str(r["name"])))  # type: ignore[arg-type]
    best_route = str(ranked[0]["name"]) if ranked else ""
    return {
        "ok": True,
        "ranked": ranked,
        "best_route": best_route,
        "engine": "skill_route_s0.route_scorer",
    }


@pytest.fixture(scope="module")
def skill_route_bin(tmp_path_factory: pytest.TempPathFactory) -> Path:
    blood_exe = _find_blood_exe()
    if not blood_exe:
        pytest.skip("blood compiler not available")

    build_dir = tmp_path_factory.mktemp("skill_route_s0_build")
    iso_db = build_dir / "blood_iso_db"
    iso_db.mkdir(parents=True, exist_ok=True)
    exe_suffix = ".exe" if os.name == "nt" else ""
    out_bin = build_dir / f"skill_route_s0{exe_suffix}"

    proc = subprocess.run(
        [blood_exe, "--db", str(iso_db), "build", "--release", "-o", str(out_bin)],
        cwd=CRATE_DIR,
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=180,
        check=False,
    )
    assert proc.returncode == 0, (
        f"blood build failed (rc={proc.returncode}):\nstdout={proc.stdout}\nstderr={proc.stderr}"
    )
    assert out_bin.is_file(), f"expected compiled binary at {out_bin}"
    return out_bin


def _invoke_raw(
    binary: Path, cmd: str, raw_stdin: str
) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [str(binary), cmd],
        input=raw_stdin,
        text=True,
        capture_output=True,
        encoding="utf-8",
        timeout=15,
        check=False,
    )


def _invoke_json(
    binary: Path, payload: dict[str, object], cmd: str = "score-routes"
) -> tuple[dict[str, object], str]:
    proc = _invoke_raw(binary, cmd, json.dumps(payload))
    assert proc.returncode == 0, (
        f"{cmd} failed (rc={proc.returncode}): stdout={proc.stdout!r} stderr={proc.stderr!r}"
    )
    return json.loads(proc.stdout), proc.stdout


def test_exact_prefix_keyword_ranking_parity(skill_route_bin: Path) -> None:
    payload: dict[str, object] = {
        "query": "  Build   Report  ",
        "tokens": [],
        "candidates": [
            {
                "name": "keyword-only",
                "priority": 10,
                "keywords": ["report", "summary"],
                "enabled": True,
                "latency_ms": 0,
                "cost_units": 0,
            },
            {
                "name": "build report v2",
                "priority": 0,
                "keywords": ["report"],
                "enabled": True,
                "latency_ms": 0,
                "cost_units": 0,
            },
            {
                "name": "build report",
                "priority": 0,
                "keywords": [],
                "enabled": True,
                "latency_ms": 0,
                "cost_units": 0,
            },
            {
                "name": "unrelated",
                "priority": 5,
                "keywords": ["deploy"],
                "enabled": True,
                "latency_ms": 0,
                "cost_units": 0,
            },
        ],
    }

    actual, _ = _invoke_json(skill_route_bin, payload)
    expected = _reference_score_routes(payload)

    assert actual == expected
    assert actual["best_route"] == "build report"
    names = [entry["name"] for entry in actual["ranked"]]  # type: ignore[union-attr]
    assert names == ["build report", "build report v2", "keyword-only", "unrelated"]


def test_deterministic_tie_breaking_and_repeatability(skill_route_bin: Path) -> None:
    payload: dict[str, object] = {
        "query": "lint",
        "tokens": [],
        "candidates": [
            {
                "name": "zebra",
                "priority": 5,
                "keywords": ["lint"],
                "enabled": True,
                "latency_ms": 0,
                "cost_units": 0,
            },
            {
                "name": "alpha",
                "priority": 5,
                "keywords": ["lint"],
                "enabled": True,
                "latency_ms": 0,
                "cost_units": 0,
            },
            {
                "name": "middle",
                "priority": 5,
                "keywords": ["lint"],
                "enabled": True,
                "latency_ms": 0,
                "cost_units": 0,
            },
        ],
    }

    first_data, first_stdout = _invoke_json(skill_route_bin, payload)
    second_data, second_stdout = _invoke_json(skill_route_bin, payload)

    assert first_stdout == second_stdout
    assert first_data == second_data
    assert first_data == _reference_score_routes(payload)
    assert [r["name"] for r in first_data["ranked"]] == ["alpha", "middle", "zebra"]  # type: ignore[union-attr]
    assert first_data["best_route"] == "alpha"


def test_disabled_routes_excluded(skill_route_bin: Path) -> None:
    payload: dict[str, object] = {
        "query": "deploy",
        "tokens": [],
        "candidates": [
            {
                "name": "deploy",
                "priority": 999,
                "keywords": ["deploy"],
                "enabled": False,
                "latency_ms": 0,
                "cost_units": 0,
            },
            {
                "name": "deploy-safe",
                "priority": 1,
                "keywords": ["release"],
                "enabled": True,
                "latency_ms": 0,
                "cost_units": 0,
            },
        ],
    }

    actual, _ = _invoke_json(skill_route_bin, payload)
    assert actual == _reference_score_routes(payload)
    assert actual["best_route"] == "deploy-safe"
    assert len(actual["ranked"]) == 1  # type: ignore[arg-type]


def test_latency_and_cost_penalty_and_negative_clamping(skill_route_bin: Path) -> None:
    payload: dict[str, object] = {
        "query": "search",
        "tokens": [],
        "candidates": [
            {
                "name": "slow-expensive",
                "priority": 10,
                "keywords": ["search"],
                "enabled": True,
                "latency_ms": 500,
                "cost_units": 8,
            },
            {
                "name": "fast-cheap",
                "priority": 10,
                "keywords": ["search"],
                "enabled": True,
                "latency_ms": 49,
                "cost_units": 1,
            },
            {
                "name": "negative-clamped",
                "priority": 10,
                "keywords": ["search"],
                "enabled": True,
                "latency_ms": -250,
                "cost_units": -4,
            },
        ],
    }

    actual, _ = _invoke_json(skill_route_bin, payload)
    assert actual == _reference_score_routes(payload)
    ranked = actual["ranked"]
    assert isinstance(ranked, list)
    assert [r["name"] for r in ranked] == [
        "negative-clamped",
        "fast-cheap",
        "slow-expensive",
    ]
    assert ranked[0]["penalty"] == 0
    assert ranked[1]["penalty"] == 5
    assert ranked[2]["penalty"] == 50


def test_tokens_boosting_and_deduplication(skill_route_bin: Path) -> None:
    payload: dict[str, object] = {
        "query": "auth auth",
        "tokens": ["AUTH", "oauth", "oauth", "token-check"],
        "candidates": [
            {
                "name": "identity-service",
                "priority": 0,
                "keywords": ["auth", "oauth", "token"],
                "enabled": True,
                "latency_ms": 0,
                "cost_units": 0,
            },
            {
                "name": "auth-only",
                "priority": 0,
                "keywords": ["auth"],
                "enabled": True,
                "latency_ms": 0,
                "cost_units": 0,
            },
        ],
    }

    actual, _ = _invoke_json(skill_route_bin, payload)
    assert actual == _reference_score_routes(payload)
    ranked = actual["ranked"]
    assert isinstance(ranked, list)
    # Unique query tokens: ["auth", "oauth", "token", "check"]
    # identity-service hits 3 unique tokens: auth, oauth, token (not double-counted)
    assert ranked[0]["name"] == "identity-service"
    assert ranked[0]["keyword_hits"] == 3
    assert ranked[1]["name"] == "auth-only"
    assert ranked[1]["keyword_hits"] == 1


def test_empty_and_all_disabled_candidates(skill_route_bin: Path) -> None:
    empty_payload: dict[str, object] = {
        "query": "anything",
        "tokens": [],
        "candidates": [],
    }
    actual_empty, _ = _invoke_json(skill_route_bin, empty_payload)
    assert actual_empty == {
        "ok": True,
        "ranked": [],
        "best_route": "",
        "engine": "skill_route_s0.route_scorer",
    }

    disabled_payload: dict[str, object] = {
        "query": "anything",
        "tokens": [],
        "candidates": [
            {
                "name": "anything",
                "priority": 100,
                "keywords": ["anything"],
                "enabled": False,
                "latency_ms": 0,
                "cost_units": 0,
            }
        ],
    }
    actual_disabled, _ = _invoke_json(skill_route_bin, disabled_payload)
    assert actual_disabled == actual_empty


def test_route_score_alias_matches_score_routes(skill_route_bin: Path) -> None:
    payload: dict[str, object] = {
        "query": "format code",
        "tokens": ["python"],
        "candidates": [
            {
                "name": "format code",
                "priority": 2,
                "keywords": ["python", "style"],
                "enabled": True,
                "latency_ms": 100,
                "cost_units": 2,
            },
            {
                "name": "format",
                "priority": 3,
                "keywords": ["code"],
                "enabled": True,
                "latency_ms": 20,
                "cost_units": 0,
            },
        ],
    }

    primary_data, primary_stdout = _invoke_json(
        skill_route_bin, payload, cmd="score-routes"
    )
    alias_data, alias_stdout = _invoke_json(
        skill_route_bin, payload, cmd="route-score"
    )

    assert alias_stdout == primary_stdout
    assert alias_data == primary_data
    assert alias_data == _reference_score_routes(payload)


def test_malformed_json_returns_error(skill_route_bin: Path) -> None:
    proc = _invoke_raw(skill_route_bin, "score-routes", "{not valid json")
    assert proc.returncode != 0
    data = json.loads(proc.stdout)
    assert data["ok"] is False
    assert data["error"] == "invalid_json"
