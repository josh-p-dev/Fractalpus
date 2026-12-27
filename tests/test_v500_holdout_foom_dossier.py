"""Behavioral, parity, privacy, and anti-leak tests for the v5.0.0 #368 Holdout FOOM dossier.

All expected counts, rates, e-values, and verdicts are derived dynamically from
``benchmarks/rev56_foom_crucible/receipts/v500_holdout_live_receipt.json`` so the
suite stays truthful regardless of the measured PASS/FAIL outcome. Holdout oracle
and challenge strings are loaded dynamically at runtime via ``split_seal`` so zero
raw holdout content is hardcoded in this test file.
"""

from __future__ import annotations

import importlib.util
import json
import math
from pathlib import Path
import re
import sys
from typing import Any

import pytest

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from benchmarks.rev56_foom_crucible import runner as crucible_runner  # noqa: E402
from benchmarks.rev56_foom_crucible.split_seal import (  # noqa: E402
    HOLDOUT_SEAL_SHA256,
    final_holdout,
    holdout_seal_sha256,
    train_view,
)

BUILDER_SCRIPT = ROOT / "scripts" / "build_foom_receipt.py"
RECEIPT_PATH = (
    ROOT / "benchmarks" / "rev56_foom_crucible" / "receipts" / "v500_holdout_live_receipt.json"
)
MD_PATH = ROOT / "docs" / "FOOM_RECEIPT.md"
HTML_PATH = ROOT / "docs" / "foom_scorecard.html"

EXPECTED_HOLDOUT_SEAL = (
    "7b86f55c82eadee13003e500e786cd936a2053860ab743901b1075b38bffc819"
)
ARMS = ("A", "B", "C", "D", "E")
CONTRASTS = ("B-A", "B-E", "B-C", "D-A")
VALID_VERDICTS = frozenset({"CONFIRMED", "FALSIFIED", "INCONCLUSIVE"})
HOLDOUT_CLUSTER_COUNT = 12
MIN_LEAK_SNIPPET_LEN = 24

_EXPLICIT_SECRET_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("USER_HOME placeholder", re.compile(r"<USER_HOME>")),
    ("USER placeholder", re.compile(r"<USER>")),
    ("Windows user home path", re.compile(r"(?i)[A-Z]:[\\/]+Users[\\/]+")),
    ("POSIX /Users/ path", re.compile(r"/Users/")),
    ("POSIX /home/ path", re.compile(r"/home/")),
    ("OpenAI/OpenRouter sk- key", re.compile(r"\bsk-[A-Za-z0-9_\-]{8,}\b")),
    ("GitHub ghp_ token", re.compile(r"\bghp_[A-Za-z0-9]{12,}\b")),
    ("GitHub PAT", re.compile(r"\bgithub_pat_[A-Za-z0-9_]{12,}\b")),
    ("Google AIza key", re.compile(r"\bAIza[0-9A-Za-z_\-]{12,}\b")),
    ("Jev key", re.compile(r"\bjev_[A-Za-z0-9_\-]{8,}\b")),
    ("Bearer token", re.compile(r"(?i)\bBearer\s+[A-Za-z0-9._\-+/=]{8,}")),
)


def _load_builder():
    spec = importlib.util.spec_from_file_location("foom_builder", BUILDER_SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


builder = _load_builder()


def _is_finite_nonneg(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
        and float(value) >= 0.0
    )


def _is_finite_num(value: Any) -> bool:
    return (
        not isinstance(value, bool)
        and isinstance(value, (int, float))
        and math.isfinite(float(value))
    )


def _load_receipt_raw() -> tuple[str, dict[str, Any]]:
    assert RECEIPT_PATH.is_file(), f"Missing holdout receipt: {RECEIPT_PATH}"
    text = RECEIPT_PATH.read_text(encoding="utf-8")
    data = json.loads(text)
    assert isinstance(data, dict), "Holdout receipt must be a JSON object"
    return text, data


def _extract_embedded_html_receipt(page: str) -> dict[str, Any]:
    match = re.search(r'<script[^>]*\bid="receipt"[^>]*>(.*?)</script>', page, re.S)
    assert match is not None, 'Missing <script id="receipt"> JSON block in scorecard HTML'
    parsed = json.loads(match.group(1))
    assert isinstance(parsed, dict), "Embedded scorecard receipt must be a JSON object"
    return parsed


def _collect_long_strings(node: Any, out: set[str]) -> None:
    if isinstance(node, str):
        stripped = node.strip()
        if len(stripped) >= MIN_LEAK_SNIPPET_LEN:
            out.add(stripped)
        return
    if isinstance(node, dict):
        for val in node.values():
            _collect_long_strings(val, out)
        return
    if isinstance(node, (list, tuple)):
        for item in node:
            _collect_long_strings(item, out)


def _collect_holdout_leak_needles() -> set[str]:
    """Load holdout challenge/oracle strings dynamically without hardcoding them."""
    view = final_holdout(EXPECTED_HOLDOUT_SEAL)
    public_ids = set(view.cluster_ids)
    needles: set[str] = set()
    for cid in view.cluster_ids:
        spec = view.spec(cid)
        challenge, expected = crucible_runner._task(spec, live=False)
        _collect_long_strings(challenge, needles)
        _collect_long_strings(expected, needles)
    # Remove public cluster identifiers if any happen to be >= 24 chars.
    return {s for s in needles if s not in public_ids}


def test_holdout_receipt_schema_seal_and_arms() -> None:
    _, raw = _load_receipt_raw()
    norm = builder.normalize_live_crucible(raw)

    assert raw.get("mode") == "holdout"
    assert raw.get("live") is True
    assert norm["mode"] == "holdout"
    assert norm["live"] is True

    seal = raw.get("holdout_seal_sha256")
    assert isinstance(seal, str) and len(seal) == 64
    assert re.fullmatch(r"[0-9a-f]{64}", seal)
    assert seal == EXPECTED_HOLDOUT_SEAL
    assert seal == HOLDOUT_SEAL_SHA256
    assert seal == holdout_seal_sha256()

    verdict = raw.get("verdict")
    assert verdict in VALID_VERDICTS
    assert norm["verdict"] == verdict

    clusters = norm["clusters"]
    assert len(clusters) == HOLDOUT_CLUSTER_COUNT

    arms = norm["arms"]
    assert set(ARMS).issubset(arms)
    arm_spend_sum = 0.0
    for arm_key in ARMS:
        entry = arms[arm_key]
        assert isinstance(entry["pass_count"], int)
        assert entry["total_clusters"] == HOLDOUT_CLUSTER_COUNT
        assert 0 <= entry["pass_count"] <= entry["total_clusters"]
        expected_rate = entry["pass_count"] / entry["total_clusters"]
        assert entry["pass_rate"] == pytest.approx(expected_rate, abs=1e-5)
        assert isinstance(entry["total_tokens"], int) and entry["total_tokens"] >= 0
        assert _is_finite_nonneg(entry["total_usd"])
        assert _is_finite_nonneg(entry["mean_latency_ms"])
        arm_spend_sum += float(entry["total_usd"])

    contrasts = norm["contrasts"]
    assert set(CONTRASTS).issubset(contrasts.keys())
    for ckey in CONTRASTS:
        centry = contrasts[ckey]
        assert _is_finite_nonneg(centry["e_value"])
        assert _is_finite_num(centry["mean"])
        assert _is_finite_num(centry["lower"])
        assert _is_finite_num(centry["upper"])
        assert centry["lower"] <= centry["upper"]

    organ_receipts = norm["organ_receipts"]
    assert _is_finite_nonneg(organ_receipts["total_usd"])
    assert _is_finite_nonneg(arm_spend_sum)


def test_holdout_per_cluster_consistency() -> None:
    _, raw = _load_receipt_raw()
    norm = builder.normalize_live_crucible(raw)

    holdout_ids = set(final_holdout(EXPECTED_HOLDOUT_SEAL).cluster_ids)
    train_ids = set(train_view().cluster_ids)
    receipt_ids = {cl["id"] for cl in norm["clusters"]}

    assert len(norm["clusters"]) == HOLDOUT_CLUSTER_COUNT
    assert receipt_ids == holdout_ids
    assert receipt_ids.isdisjoint(train_ids)

    for arm_key in ARMS:
        passed_from_clusters = sum(
            1 for cl in norm["clusters"] if cl["arms"].get(arm_key, {}).get("passed") is True
        )
        assert passed_from_clusters == norm["arms"][arm_key]["pass_count"]


@pytest.mark.parametrize(
    "artifact_path",
    [RECEIPT_PATH, MD_PATH, HTML_PATH],
    ids=["receipt_json", "foom_receipt_md", "foom_scorecard_html"],
)
def test_public_artifacts_privacy_clean(artifact_path: Path) -> None:
    assert artifact_path.is_file(), f"Missing artifact: {artifact_path}"
    text = artifact_path.read_text(encoding="utf-8")

    builder.assert_public_privacy_clean(text)

    for label, pattern in _EXPLICIT_SECRET_PATTERNS:
        assert pattern.search(text) is None, f"Privacy violation ({label}) in {artifact_path.name}"


@pytest.mark.parametrize(
    "artifact_path",
    [RECEIPT_PATH, MD_PATH, HTML_PATH],
    ids=["receipt_json", "foom_receipt_md", "foom_scorecard_html"],
)
def test_zero_holdout_oracle_or_challenge_leaks(artifact_path: Path) -> None:
    assert artifact_path.is_file(), f"Missing artifact: {artifact_path}"
    text = artifact_path.read_text(encoding="utf-8")

    needles = _collect_holdout_leak_needles()
    assert needles, "Expected non-empty dynamic holdout leak-needle set"

    leaked_count = sum(1 for needle in needles if needle in text)
    # Report only count (never echo oracle/challenge strings into test logs).
    assert leaked_count == 0, (
        f"Detected {leaked_count} raw holdout oracle/challenge snippet(s) in {artifact_path.name}"
    )


def test_foom_receipt_md_and_html_parity_with_json() -> None:
    _, raw = _load_receipt_raw()
    norm = builder.normalize_live_crucible(raw)

    assert MD_PATH.is_file(), f"Missing markdown dossier: {MD_PATH}"
    assert HTML_PATH.is_file(), f"Missing HTML scorecard: {HTML_PATH}"

    md_text = MD_PATH.read_text(encoding="utf-8")
    html_text = HTML_PATH.read_text(encoding="utf-8")

    # No external script loading in the self-contained HTML scorecard.
    assert not re.search(r"<script\b[^>]*\bsrc\s*=", html_text, re.I)

    embedded = _extract_embedded_html_receipt(html_text)
    embedded_lc = embedded.get("live_crucible")
    assert isinstance(embedded_lc, dict), "Embedded scorecard receipt missing live_crucible"

    assert embedded_lc["mode"] == "holdout"
    assert embedded_lc["live"] is True
    assert embedded_lc["holdout_seal_sha256"] == norm["holdout_seal_sha256"]
    assert embedded_lc["verdict"] == norm["verdict"]
    assert len(embedded_lc["clusters"]) == HOLDOUT_CLUSTER_COUNT

    for arm_key in ARMS:
        src_arm = norm["arms"][arm_key]
        emb_arm = embedded_lc["arms"][arm_key]
        assert emb_arm["pass_count"] == src_arm["pass_count"]
        assert emb_arm["total_clusters"] == src_arm["total_clusters"]
        assert emb_arm["pass_rate"] == pytest.approx(src_arm["pass_rate"], abs=1e-5)

    for ckey in CONTRASTS:
        src_c = norm["contrasts"][ckey]
        emb_c = embedded_lc["contrasts"][ckey]
        assert emb_c["e_value"] == pytest.approx(src_c["e_value"], abs=1e-6)
        assert emb_c["mean"] == pytest.approx(src_c["mean"], abs=1e-6)
        assert emb_c["lower"] == pytest.approx(src_c["lower"], abs=1e-6)
        assert emb_c["upper"] == pytest.approx(src_c["upper"], abs=1e-6)

    seal_prefix = norm["holdout_seal_sha256"][:16]
    assert seal_prefix in md_text
    assert seal_prefix in html_text
    assert norm["verdict"] in md_text
    assert norm["verdict"] in html_text
    assert "Holdout (12-Cluster · 5-Arm Measured Run)" in md_text
    assert "Holdout (12-Cluster · 5-Arm Measured Run)" in html_text
    assert "Caught Ourselves Lying & Fixed It" in md_text
    assert "Caught Ourselves Lying &amp; Fixed It" in html_text

    for arm_key in ARMS:
        arm = norm["arms"][arm_key]
        pt = f"{arm['pass_count']}/{arm['total_clusters']}"
        rate_str = builder._fmt_rate(arm["pass_rate"])
        assert pt in md_text and pt in html_text
        assert rate_str in md_text and rate_str in html_text

    for ckey in CONTRASTS:
        ev_str = builder._fmt_e(norm["contrasts"][ckey]["e_value"])
        assert ckey in md_text and ckey in html_text
        assert ev_str in md_text and ev_str in html_text
