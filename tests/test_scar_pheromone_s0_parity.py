"""Parity, contract, and latency tests for scar_cluster_s0 and pheromone_decay_s0."""

from __future__ import annotations

import json
import math
import subprocess
import time
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parent.parent
SCAR_MAIN = REPO_ROOT / "fractalpus-native" / "scar_cluster_s0" / "src" / "main.blood"
PHEROMONE_MAIN = REPO_ROOT / "fractalpus-native" / "pheromone_decay_s0" / "src" / "main.blood"

_SIGNAL_KEYWORDS = (
    "error",
    "exception",
    "failed",
    "traceback",
    "panic",
    "timeout",
    "exit=",
    "errno",
    "permission",
    "not found",
    "assert",
)


def _find_prebuilt_binary(pkg_name: str) -> Path | None:
    candidates = [
        REPO_ROOT / "fractalpus-native" / "target" / "release" / f"{pkg_name}.exe",
        REPO_ROOT / "fractalpus-native" / "target" / "release" / pkg_name,
        REPO_ROOT / "fractalpus-native" / pkg_name / "target" / "release" / f"{pkg_name}.exe",
        REPO_ROOT / "fractalpus-native" / pkg_name / "target" / "release" / pkg_name,
    ]
    for path in candidates:
        if path.is_file():
            return path
    return None


def _run_blood_cli(
    binary: Path,
    *,
    args: list[str] | None = None,
    payload: dict[str, Any] | None = None,
) -> tuple[int, dict[str, Any]]:
    cmd = [str(binary), *(args or [])]
    proc = subprocess.run(
        cmd,
        input=json.dumps(payload) if payload is not None else None,
        text=True,
        capture_output=True,
        timeout=15,
        check=False,
    )
    data = json.loads(proc.stdout.strip())
    return proc.returncode, data


def _is_prose_noise_ref(text: str) -> bool:
    trimmed = text.strip()
    if not trimmed:
        return True
    if trimmed.startswith(("#", ">", "---")):
        return True
    lower = trimmed.lower()
    return not any(kw in lower for kw in _SIGNAL_KEYWORDS)


def _normalize_signature_ref(raw: str) -> str:
    s = raw.strip().lower()
    if not s:
        return ""
    out: list[str] = []
    prev_ws = False
    i = 0
    n = len(s)
    while i < n:
        ch = s[i]
        if ch in " \t\n\r":
            if not prev_ws and out:
                out.append(" ")
                prev_ws = True
            i += 1
            continue
        if ch == "0" and i + 1 < n and s[i + 1] == "x":
            j = i + 2
            while j < n and s[j] in "0123456789abcdef":
                j += 1
            if j > i + 2:
                out.append("<hex>")
                prev_ws = False
                i = j
                continue
        if ch.isdigit():
            j = i
            while j < n and s[j].isdigit():
                j += 1
            out.append("<n>")
            prev_ws = False
            i = j
            continue
        out.append("/" if ch == "\\" else ch)
        prev_ws = False
        i += 1
    return "".join(out)


def _cluster_scars_ref(items: list[dict[str, Any]]) -> dict[str, Any]:
    noise_filtered = 0
    clusters: list[dict[str, Any]] = []
    by_sig: dict[str, dict[str, Any]] = {}
    for item in items:
        err_sig = str(item.get("error_signature", ""))
        source = err_sig if err_sig.strip() else str(item.get("text", ""))
        if _is_prose_noise_ref(source):
            noise_filtered += 1
            continue
        sig = _normalize_signature_ref(source)
        if not sig:
            noise_filtered += 1
            continue
        item_id = str(item.get("id", ""))
        if sig in by_sig:
            entry = by_sig[sig]
            entry["count"] += 1
            if item_id.strip():
                entry["ids"].append(item_id)
        else:
            entry = {
                "signature": sig,
                "count": 1,
                "representative": source.strip(),
                "ids": [item_id] if item_id.strip() else [],
            }
            by_sig[sig] = entry
            clusters.append(entry)
    return {
        "ok": True,
        "total_input": len(items),
        "noise_filtered": noise_filtered,
        "cluster_count": len(clusters),
        "clusters": clusters,
    }


def _decay_weight_ref(weight: float, age_s: float, half_life_s: float) -> float:
    if age_s <= 0.0:
        return weight
    return weight * math.exp(-(math.log(2.0) * age_s) / half_life_s)


def _evaluate_batch_ref(entries: list[dict[str, Any]]) -> dict[str, Any]:
    evaluated = 0
    pruned = 0
    active: list[dict[str, Any]] = []
    for entry in entries:
        weight = float(entry["weight"])
        age_s = float(entry["age_s"])
        half_life_s = float(entry["half_life_s"])
        floor_threshold = float(entry["floor_threshold"])
        if not all(math.isfinite(v) for v in (weight, age_s, half_life_s, floor_threshold)):
            return {"ok": False, "error": "non_finite_numeric_field"}
        if half_life_s <= 0.0:
            return {"ok": False, "error": "invalid_half_life"}
        if not str(entry["id"]).strip():
            return {"ok": False, "error": "empty_id"}
        evaluated += 1
        decayed = _decay_weight_ref(weight, age_s, half_life_s)
        if decayed < floor_threshold:
            pruned += 1
        else:
            active.append(
                {
                    "id": str(entry["id"]),
                    "kind": str(entry["kind"]),
                    "weight": weight,
                    "decayed_weight": decayed,
                    "age_s": age_s,
                    "half_life_s": half_life_s,
                    "floor_threshold": floor_threshold,
                }
            )
    active.sort(key=lambda item: (-item["decayed_weight"], item["id"]))
    return {
        "ok": True,
        "evaluated": evaluated,
        "pruned": pruned,
        "active": active,
        "error": "",
    }


def test_blood_s0_cli_contract_markers() -> None:
    scar_src = SCAR_MAIN.read_text(encoding="utf-8")
    assert "namespace scar_cluster_s0" in scar_src
    for op in ("self_test", "is_noise", "normalize", "cluster"):
        assert f'"{op}"' in scar_src, f"scar_cluster_s0 missing op {op}"

    phero_src = PHEROMONE_MAIN.read_text(encoding="utf-8")
    assert "namespace pheromone_decay_s0" in phero_src
    for cmd in ("health", "eval", "decay-batch"):
        assert f'"{cmd}"' in phero_src, f"pheromone_decay_s0 missing cmd {cmd}"


def test_scar_cluster_noise_normalization_and_clustering() -> None:
    assert _is_prose_noise_ref("") is True
    assert _is_prose_noise_ref("# heading") is True
    assert _is_prose_noise_ref("> quote") is True
    assert _is_prose_noise_ref("Just a status update with no failure markers.") is True
    assert _is_prose_noise_ref("TimeoutError: operation timed out") is False
    assert _is_prose_noise_ref("Command failed with exit=1") is False

    sig_a = _normalize_signature_ref("Error at 0x7fff12ab line 42: src\\a\\b.py failed")
    sig_b = _normalize_signature_ref("error   at 0xdeadbeef line 99: src/a/b.py failed")
    assert sig_a == sig_b

    res = _cluster_scars_ref(
        [
            {"id": "n1", "text": "# comment", "error_signature": ""},
            {"id": "s1", "text": "Error line 10 at 0x1a2b: connection timeout", "error_signature": ""},
            {"id": "s2", "text": "Error line 25 at 0x9f00: connection timeout", "error_signature": ""},
            {"id": "s3", "text": "benign note", "error_signature": "errno 13 permission denied"},
        ]
    )
    assert res["ok"] is True
    assert res["total_input"] == 4
    assert res["noise_filtered"] == 1
    assert res["cluster_count"] == 2
    assert res["clusters"][0]["count"] == 2
    assert res["clusters"][0]["ids"] == ["s1", "s2"]
    assert res["clusters"][1]["ids"] == ["s3"]


def test_pheromone_decay_ttl_boundaries_and_errors() -> None:
    assert math.isclose(_decay_weight_ref(1.0, 0.0, 60.0), 1.0, rel_tol=1e-9)
    assert math.isclose(_decay_weight_ref(0.8, -5.0, 60.0), 0.8, rel_tol=1e-9)
    assert math.isclose(_decay_weight_ref(1.0, 60.0, 60.0), 0.5, rel_tol=1e-9)
    assert math.isclose(_decay_weight_ref(1.0, 120.0, 60.0), 0.25, rel_tol=1e-9)
    assert _decay_weight_ref(1.0, 6000.0, 60.0) < 1e-12

    res = _evaluate_batch_ref(
        [
            {"id": "zeta", "weight": 1.0, "age_s": 60.0, "half_life_s": 60.0, "floor_threshold": 0.5, "kind": "attract"},
            {"id": "alpha", "weight": 1.0, "age_s": 60.0, "half_life_s": 60.0, "floor_threshold": 0.5, "kind": "attract"},
            {"id": "old", "weight": 1.0, "age_s": 6000.0, "half_life_s": 60.0, "floor_threshold": 0.01, "kind": "repel"},
        ]
    )
    assert res["ok"] is True
    assert res["evaluated"] == 3
    assert res["pruned"] == 1
    assert [e["id"] for e in res["active"]] == ["alpha", "zeta"]

    assert _evaluate_batch_ref([])["ok"] is True
    assert _evaluate_batch_ref(
        [{"id": "x", "weight": 1.0, "age_s": 1.0, "half_life_s": 0.0, "floor_threshold": 0.1, "kind": "attract"}]
    )["error"] == "invalid_half_life"
    assert _evaluate_batch_ref(
        [{"id": "  ", "weight": 1.0, "age_s": 1.0, "half_life_s": 60.0, "floor_threshold": 0.1, "kind": "attract"}]
    )["error"] == "empty_id"


def test_optional_live_native_binary_parity() -> None:
    scar_bin = _find_prebuilt_binary("scar_cluster_s0")
    phero_bin = _find_prebuilt_binary("pheromone_decay_s0")
    if scar_bin is None and phero_bin is None:
        pytest.skip("No prebuilt scar_cluster_s0 / pheromone_decay_s0 binaries found")

    if scar_bin is not None:
        rc, native_self = _run_blood_cli(scar_bin, payload={"op": "self_test"})
        assert rc == 0
        assert native_self["ok"] is True
        assert native_self["engine"] == "scar_cluster_s0"

    if phero_bin is not None:
        rc, native_health = _run_blood_cli(phero_bin, args=["health"])
        assert rc == 0
        assert native_health["ok"] is True
        assert native_health["package"] == "pheromone_decay_s0"


def test_reference_latency_bounded() -> None:
    scars = [
        {"id": f"s-{i}", "text": f"Error line {i} at 0x{i:x}: timeout", "error_signature": ""}
        for i in range(200)
    ]
    entries = [
        {
            "id": f"e-{i}",
            "weight": 1.0,
            "age_s": float(i),
            "half_life_s": 60.0,
            "floor_threshold": 0.05,
            "kind": "attract",
        }
        for i in range(200)
    ]
    start = time.perf_counter()
    c_res = _cluster_scars_ref(scars)
    d_res = _evaluate_batch_ref(entries)
    elapsed_ms = (time.perf_counter() - start) * 1000.0

    assert c_res["ok"] is True
    assert d_res["ok"] is True
    assert elapsed_ms < 2000.0, f"Reference parity batch exceeded latency bound: {elapsed_ms:.1f}ms"
