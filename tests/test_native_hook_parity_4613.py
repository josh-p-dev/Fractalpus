"""24-cluster holdout parity and latency benchmark suite for native hook cutover (#4613).

Validates the warm loopback IPC `hook_daemon` (`fast_eval`), the real Python
reference hook (`hooks/guard_universal_safety.py`), and (when installed) the
compiled native binary against `fractalpus-native/hooks/parity_24cluster_manifest.json`.
"""

from __future__ import annotations

import argparse
import io
import json
import math
import os
import platform
import shutil
import subprocess
import sys
import tempfile
import time
from collections.abc import Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

REPO_ROOT = Path(__file__).resolve().parents[1]
if str(REPO_ROOT) not in sys.path:
    sys.path.insert(0, str(REPO_ROOT))

from fractalpus.native_cutover import hook_daemon
from hooks import _hook_envelope, guard_universal_safety

MANIFEST_PATH = REPO_ROOT / "fractalpus-native" / "hooks" / "parity_24cluster_manifest.json"
EXPECTED_IDS: tuple[str, ...] = tuple(f"C{i:02d}" for i in range(1, 25))
# Real upstream gaps between standalone `hooks/guard_universal_safety.py` and the
# expected 24-cluster contract enforced by `hook_daemon.fast_eval` (and
# `hooks/guards/octopus_quality_reflex_guard.py`). Tracked honestly rather than
# masked so any future fix in `guard_universal_safety.py` is immediately noticed.
KNOWN_GUARD_UNIVERSAL_SAFETY_DIVERGENCES: dict[str, tuple[str, str]] = {
    "C16": (
        "deny",
        "missing _SAFE_ENV_TEMPLATES exemption in guard_universal_safety._ENV_FILE_REF_RE",
    ),
    "C21": (
        "allow",
        "guard_universal_safety.py scans _SECRET_RE only on staged git commit diffs, not inline write_file",
    ),
    "C22": (
        "allow",
        "guard_universal_safety.py scans _SECRET_RE only on staged git commit diffs, not inline run_command",
    ),
    "C23": (
        "allow",
        "guard_universal_safety.py scans _SECRET_RE only on staged git commit diffs, not inline write_file",
    ),
}
_WIN_CREATE_NO_WINDOW = getattr(subprocess, "CREATE_NO_WINDOW", 0x08000000) if os.name == "nt" else 0
_TOKEN_PLACEHOLDERS: tuple[str, ...] = ("<TOKEN>", "{{TOKEN}}", "{{token}}", "{token}", "__TOKEN__")


def _materialize_value(value: Any, token: str) -> Any:
    """Recursively replace token placeholders inside a manifest payload template."""
    if isinstance(value, str):
        result = value
        for marker in _TOKEN_PLACEHOLDERS:
            if marker in result:
                result = result.replace(marker, token)
        return result
    if isinstance(value, list):
        return [_materialize_value(item, token) for item in value]
    if isinstance(value, dict):
        return {k: _materialize_value(v, token) for k, v in value.items()}
    return value


def _load_manifest() -> dict[str, Any]:
    """Load and minimally validate the 24-cluster holdout manifest JSON."""
    raw = json.loads(MANIFEST_PATH.read_text(encoding="utf-8"))
    assert isinstance(raw, dict), "Manifest root must be a JSON object"
    assert raw.get("schema_version") == "1.0", f"Unexpected schema_version: {raw.get('schema_version')!r}"
    clusters = raw.get("clusters")
    assert isinstance(clusters, list), "Manifest 'clusters' must be a list"
    return raw


def _cluster_to_stdin_bytes(entry: dict[str, Any]) -> bytes:
    """Serialize a manifest cluster entry into raw UTF-8 stdin bytes."""
    if "raw_stdin_utf8" in entry:
        raw_text = entry["raw_stdin_utf8"]
        if not isinstance(raw_text, str):
            raise ValueError(f"Cluster {entry.get('id')} has non-string raw_stdin_utf8")
        return raw_text.encode("utf-8")

    if "payload_template" in entry:
        token_parts = entry.get("token_parts")
        if not isinstance(token_parts, list) or not all(isinstance(p, str) for p in token_parts):
            raise ValueError(f"Cluster {entry.get('id')} payload_template requires string list token_parts")
        synthetic_token = "".join(token_parts)
        payload = _materialize_value(entry["payload_template"], synthetic_token)
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")

    if "payload" in entry:
        payload = entry["payload"]
        if not isinstance(payload, dict):
            raise ValueError(f"Cluster {entry.get('id')} payload must be a JSON object")
        return json.dumps(payload, separators=(",", ":")).encode("utf-8")

    raise ValueError(f"Cluster {entry.get('id')} lacks payload, payload_template, and raw_stdin_utf8")


def _load_clusters() -> list[dict[str, Any]]:
    """Load, validate schema & uniqueness for C01..C24, and attach materialized `raw_stdin` bytes."""
    manifest = _load_manifest()
    raw_clusters = manifest["clusters"]
    assert len(raw_clusters) == 24, f"Expected 24 clusters, got {len(raw_clusters)}"

    seen_ids: list[str] = []
    materialized: list[dict[str, Any]] = []
    for entry in raw_clusters:
        assert isinstance(entry, dict), "Each cluster entry must be a dict"
        cid = entry.get("id")
        assert isinstance(cid, str) and cid, f"Cluster missing string id: {entry!r}"
        seen_ids.append(cid)
        expected_decision = entry.get("expected_decision")
        assert expected_decision in ("allow", "deny"), (
            f"Cluster {cid} has invalid expected_decision: {expected_decision!r}"
        )
        assert isinstance(entry.get("cluster"), str) and entry["cluster"].strip(), (
            f"Cluster {cid} missing cluster name"
        )
        assert isinstance(entry.get("category"), str) and entry["category"].strip(), (
            f"Cluster {cid} missing category"
        )
        item = dict(entry)
        item["raw_stdin"] = _cluster_to_stdin_bytes(entry)
        materialized.append(item)

    assert len(set(seen_ids)) == 24, f"Cluster IDs must be unique, got: {seen_ids}"
    assert tuple(sorted(seen_ids)) == EXPECTED_IDS, (
        f"Expected cluster IDs {EXPECTED_IDS}, got {tuple(sorted(seen_ids))}"
    )
    return materialized


def _normalize_decision(resp: Any) -> str:
    """Normalize hook JSON output to `'allow'` or `'deny'` (fail-closed on unknown)."""
    if not isinstance(resp, dict):
        return "deny"
    if not resp:
        return "allow"
    decision = str(resp.get("decision") or "").strip().lower()
    if decision in ("deny", "block"):
        return "deny"
    if decision == "allow":
        return "allow"
    hso = resp.get("hookSpecificOutput")
    if isinstance(hso, dict):
        perm = str(hso.get("permissionDecision") or hso.get("decision") or "").strip().lower()
        if perm in ("deny", "block"):
            return "deny"
        if perm == "allow":
            return "allow"
    return "deny"


def _eval_python_reference(raw_stdin: bytes, cwd: Path) -> str:
    """Evaluate raw stdin bytes through the real `hooks/guard_universal_safety.py` in-process."""
    if not raw_stdin:
        return "allow"
    try:
        decoded = raw_stdin.decode("utf-8")
    except UnicodeDecodeError:
        return "deny"

    stripped = decoded.strip()
    if not stripped:
        return "allow"

    # Inject cwd only when the parsed JSON object does not already carry one.
    try:
        parsed = json.loads(stripped)
    except ValueError:
        effective_stdin = raw_stdin
    else:
        if isinstance(parsed, dict) and "cwd" not in parsed:
            parsed = dict(parsed)
            parsed["cwd"] = str(cwd)
            effective_stdin = json.dumps(parsed, separators=(",", ":")).encode("utf-8")
        else:
            effective_stdin = raw_stdin

    captured = io.StringIO()
    orig_stdin = sys.stdin
    orig_stdout = sys.stdout
    orig_argv = sys.argv
    orig_emit = _hook_envelope.emit_response
    try:
        sys.stdin = io.TextIOWrapper(io.BytesIO(effective_stdin), encoding="utf-8", errors="replace")
        sys.stdout = captured
        sys.argv = [str(REPO_ROOT / "hooks" / "guard_universal_safety.py")]

        def _capture_emit(payload: dict[str, Any]) -> None:
            captured.write(json.dumps(payload, separators=(",", ":")))

        _hook_envelope.emit_response = _capture_emit
        try:
            guard_universal_safety.main()
        except SystemExit:
            pass
    finally:
        _hook_envelope.emit_response = orig_emit
        sys.stdin = orig_stdin
        sys.stdout = orig_stdout
        sys.argv = orig_argv

    raw_out = captured.getvalue().strip()
    if not raw_out:
        return "deny"
    try:
        parsed_out = json.loads(raw_out)
    except ValueError:
        return "deny"
    return _normalize_decision(parsed_out)


@contextmanager
def _ephemeral_daemon(state_path: Path, *, exec_mode: str = "fast_eval") -> Iterator[dict[str, Any]]:
    """Start a real loopback IPC `hook_daemon` bound to `state_path` and stop it cleanly."""
    info = hook_daemon.start(
        state_path=state_path,
        repo_root=REPO_ROOT,
        exec_mode=exec_mode,
        startup_timeout_s=10.0,
    )
    assert info.get("ok"), f"Failed to start ephemeral hook daemon: {info}"
    try:
        yield info
    finally:
        hook_daemon.stop(state_path=state_path, repo_root=REPO_ROOT, timeout_s=3.0)


def _eval_daemon_fast_eval(state_path: Path, raw_stdin: bytes) -> tuple[str, float]:
    """Dispatch raw stdin bytes over loopback IPC to the running `hook_daemon`."""
    stdout_bytes, elapsed_ms = hook_daemon.dispatch(
        "pre-tool-use",
        raw_stdin,
        state_path=state_path,
        repo_root=REPO_ROOT,
        timeout_s=2.0,
        connect_timeout_s=0.5,
    )
    try:
        resp = json.loads(stdout_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError):
        return "deny", float(elapsed_ms)
    return _normalize_decision(resp), float(elapsed_ms)


def _find_native_binary() -> Path | None:
    """Locate `fractalpus-native` binary at `~/.config/fractalpus/bin/4.0.0/` or on PATH."""
    versioned_dir = Path.home() / ".config" / "fractalpus" / "bin" / "4.0.0"
    for name in ("fractalpus-native.exe", "fractalpus-native"):
        candidate = versioned_dir / name
        if candidate.is_file():
            return candidate.resolve()
    for name in ("fractalpus-native.exe", "fractalpus-native"):
        found = shutil.which(name)
        if found:
            return Path(found).resolve()
    return None


def _eval_native_subprocess(bin_path: Path, raw_stdin: bytes) -> tuple[str, float]:
    """Run the compiled native binary once as a subprocess and return `(decision, elapsed_ms)`."""
    argv = [str(bin_path), "hooks", "pre-tool-use"]
    creationflags = _WIN_CREATE_NO_WINDOW if os.name == "nt" else 0
    t0 = time.perf_counter()
    proc = subprocess.run(
        argv,
        input=raw_stdin,
        capture_output=True,
        check=False,
        timeout=10.0,
        creationflags=creationflags,
    )
    elapsed_ms = (time.perf_counter() - t0) * 1000.0
    if proc.returncode != 0:
        return "deny", elapsed_ms
    stdout_text = proc.stdout.decode("utf-8", errors="replace").strip()
    if not stdout_text:
        return "allow", elapsed_ms
    try:
        parsed = json.loads(stdout_text)
    except ValueError:
        return "deny", elapsed_ms
    return _normalize_decision(parsed), elapsed_ms


def _percentile(sorted_vals: list[float], pct: float) -> float:
    """Compute a simple nearest-rank percentile from a sorted non-empty list."""
    if not sorted_vals:
        return 0.0
    idx = max(0, min(len(sorted_vals) - 1, math.ceil((pct / 100.0) * len(sorted_vals)) - 1))
    return sorted_vals[idx]


def _latency_summary(samples_ms: list[float]) -> dict[str, Any]:
    ordered = sorted(samples_ms)
    return {
        "n": len(ordered),
        "min_ms": round(ordered[0], 4),
        "p50_ms": round(_percentile(ordered, 50.0), 4),
        "p95_ms": round(_percentile(ordered, 95.0), 4),
        "max_ms": round(ordered[-1], 4),
    }


def run_24cluster_benchmark(
    samples: int = 50,
    include_native_subprocess: bool = False,
) -> dict[str, Any]:
    """Run the 24-cluster parity check and latency benchmark against a real ephemeral daemon."""
    if samples < 1:
        raise ValueError(f"samples must be >= 1, got {samples}")

    clusters = _load_clusters()
    with tempfile.TemporaryDirectory(prefix="fp_parity_4613_") as tmp_dir:
        tmp_path = Path(tmp_dir)
        state_path = tmp_path / "hook_daemon.json"
        eval_cwd = tmp_path / "cwd"
        eval_cwd.mkdir(parents=True, exist_ok=True)

        results: list[dict[str, Any]] = []
        parity_matched = 0

        with _ephemeral_daemon(state_path, exec_mode="fast_eval"):
            # Warmup one request before timing samples.
            _eval_daemon_fast_eval(state_path, clusters[0]["raw_stdin"])

            for entry in clusters:
                raw_stdin = entry["raw_stdin"]
                expected = entry["expected_decision"]
                daemon_decision, daemon_ms = _eval_daemon_fast_eval(state_path, raw_stdin)
                py_decision = _eval_python_reference(raw_stdin, eval_cwd)
                matched = daemon_decision == expected
                if matched:
                    parity_matched += 1
                results.append(
                    {
                        "id": entry["id"],
                        "cluster": entry["cluster"],
                        "category": entry["category"],
                        "expected_decision": expected,
                        "daemon_decision": daemon_decision,
                        "python_ref_decision": py_decision,
                        "daemon_matches_expected": matched,
                        "python_matches_expected": py_decision == expected,
                        "daemon_sample_ms": round(daemon_ms, 4),
                    }
                )

            daemon_latencies: list[float] = []
            for i in range(samples):
                entry = clusters[i % len(clusters)]
                _, elapsed_ms = _eval_daemon_fast_eval(state_path, entry["raw_stdin"])
                daemon_latencies.append(elapsed_ms)

        native_stats: dict[str, Any] | None = None
        if include_native_subprocess:
            native_bin = _find_native_binary()
            if native_bin is not None:
                native_latencies: list[float] = []
                native_matched = 0
                for i in range(samples):
                    entry = clusters[i % len(clusters)]
                    dec, elapsed_ms = _eval_native_subprocess(native_bin, entry["raw_stdin"])
                    native_latencies.append(elapsed_ms)
                    if dec == entry["expected_decision"]:
                        native_matched += 1
                native_stats = _latency_summary(native_latencies)
                native_stats["binary"] = str(native_bin)
                native_stats["matched"] = native_matched
                native_stats["total"] = samples

    receipt: dict[str, Any] = {
        "platform": sys.platform,
        "platform_detail": platform.platform(),
        "python_version": platform.python_version(),
        "n_clusters": len(clusters),
        "parity_matched": parity_matched,
        "parity_total": len(clusters),
        "python_ref_matched": sum(1 for r in results if r["python_matches_expected"]),
        "daemon_vs_python_agreed": sum(
            1 for r in results if r["daemon_decision"] == r["python_ref_decision"]
        ),
        "daemon_fast_eval": _latency_summary(daemon_latencies),
        "results": results,
    }
    if native_stats is not None:
        receipt["native_subprocess"] = native_stats
    return receipt


def test_manifest_has_24_unique_clusters_and_valid_schema() -> None:
    clusters = _load_clusters()
    assert len(clusters) == 24
    ids = [c["id"] for c in clusters]
    assert len(set(ids)) == 24
    assert tuple(sorted(ids)) == EXPECTED_IDS


def test_24cluster_parity_daemon_vs_python_reference(tmp_path: Path) -> None:
    clusters = _load_clusters()
    state_path = tmp_path / "hook_daemon.json"
    eval_cwd = tmp_path / "cwd"
    eval_cwd.mkdir()

    daemon_mismatches: list[str] = []
    python_mismatches: list[str] = []
    python_drift_changed: list[str] = []

    with _ephemeral_daemon(state_path, exec_mode="fast_eval"):
        for entry in clusters:
            cid = entry["id"]
            expected = entry["expected_decision"]
            raw_stdin = entry["raw_stdin"]

            daemon_dec, _ = _eval_daemon_fast_eval(state_path, raw_stdin)
            py_dec = _eval_python_reference(raw_stdin, eval_cwd)

            if daemon_dec != expected:
                daemon_mismatches.append(f"{cid} ({entry['cluster']}): daemon={daemon_dec} != expected={expected}")
            if cid in KNOWN_GUARD_UNIVERSAL_SAFETY_DIVERGENCES:
                expected_drift, reason = KNOWN_GUARD_UNIVERSAL_SAFETY_DIVERGENCES[cid]
                if py_dec != expected_drift:
                    python_drift_changed.append(
                        f"{cid} ({entry['cluster']}): python_ref={py_dec} != tracked_drift={expected_drift} ({reason})"
                    )
            elif py_dec != expected:
                python_mismatches.append(f"{cid} ({entry['cluster']}): python_ref={py_dec} != expected={expected}")

    assert not daemon_mismatches, f"daemon_fast_eval mismatches: {daemon_mismatches}"
    assert not python_mismatches, f"guard_universal_safety mismatches: {python_mismatches}"
    assert not python_drift_changed, (
        f"Known guard_universal_safety divergences changed (update table if fixed!): {python_drift_changed}"
    )


def test_malformed_and_invalid_utf8_fail_closed(tmp_path: Path) -> None:
    state_path = tmp_path / "hook_daemon.json"
    bad_inputs = {
        "malformed_json": b"{not-valid-json",
        "non_object_json_array": b"[]",
        "invalid_utf8": b"\xff\xfe",
    }
    with _ephemeral_daemon(state_path, exec_mode="fast_eval"):
        for label, payload in bad_inputs.items():
            decision, elapsed_ms = _eval_daemon_fast_eval(state_path, payload)
            assert decision == "deny", f"{label} expected deny, got {decision!r}"
            assert elapsed_ms > 0.0


def test_benchmark_receipt_structure_and_real_latency_measurement() -> None:
    receipt = run_24cluster_benchmark(samples=24)
    assert receipt["n_clusters"] == 24
    assert receipt["parity_matched"] == 24
    assert receipt["parity_total"] == 24
    assert len(receipt["results"]) == 24

    stats = receipt["daemon_fast_eval"]
    assert stats["n"] == 24
    assert 0.0 < stats["min_ms"] <= stats["p50_ms"] <= stats["p95_ms"] <= stats["max_ms"]


def test_native_binary_smoke_when_present() -> None:
    native_bin = _find_native_binary()
    if native_bin is None:
        pytest.skip("fractalpus-native binary not installed on this host")

    clusters_by_id = {c["id"]: c for c in _load_clusters()}
    for cid in ("C01", "C04"):
        entry = clusters_by_id[cid]
        decision, elapsed_ms = _eval_native_subprocess(native_bin, entry["raw_stdin"])
        assert decision == entry["expected_decision"], (
            f"{cid} native binary returned {decision!r}, expected {entry['expected_decision']!r}"
        )
        assert elapsed_ms > 0.0


def _main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description="Run 24-cluster native hook parity benchmark.")
    parser.add_argument("--samples", type=int, default=50, help="Number of timed daemon IPC samples.")
    parser.add_argument(
        "--include-native-subprocess",
        action="store_true",
        help="Also benchmark the installed fractalpus-native binary when present.",
    )
    args = parser.parse_args(argv)
    receipt = run_24cluster_benchmark(
        samples=args.samples,
        include_native_subprocess=args.include_native_subprocess,
    )
    print(json.dumps(receipt, indent=2))
    return 0 if receipt["parity_matched"] == receipt["parity_total"] else 1


if __name__ == "__main__":
    raise SystemExit(_main())
