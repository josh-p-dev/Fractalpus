"""Wave 7 combined regression tests for v3.2.0 crucible P1/P2 cures.

Covers:
- Ticket #1731 (`fractalpus/cul/visual_qa_runner.py`, `fractalpus/cul/jev_vision_pyramid.py`):
  Wheel-safe packaged `fractalpus.jev_adapter.ask_pack` resolution with zero bare `scripts.*`
  imports and zero `sys.path` mutations.
- Ticket #1732 (`fractalpus/cul/ab_diff_runner.py`, `fractalpus/cul/jev_vision_pyramid.py`,
  `fractalpus/cul/visual_pr_gate.py`):
  Structured JSON error payloads on CLI missing-file / invalid input (no tracebacks) and
  deterministic `format_visual_gate_error` / `run_visual_pr_gate_safe` helpers.
- Ticket #1733 (`fractalpus/rsi/cli.py`):
  Real CLI wiring for `shadow-eval`, `promote`, and `rollback`, immutable-rail enforcement,
  Tier-1/Tier-2 gating, and monkeypatch priority preservation.
- Ticket #1734 (`fractalpus/jev_adapter.py` / `scripts/jev_adapter.py`):
  Dict-typed `choice.criteria` on the wire, sequence-to-dict normalization preserving rotation
  order, `validate_request_payload` enforcement, and proxy re-export integrity.
- Ticket #1735 (`fractalpus/cul/visual_pr_gate.py`):
  `<300ms` cold and warm `1280x720` textured mutated `VisualPrGate.verify_pair()`, single-read
  guarantee, and float32 NumPy vs pure-stdlib parity preserving thin-stroke `(+2, +1)` accuracy.
- Ticket #1736 (`fractalpus/live_probes.py`, `fractalpus/capability_discovery.py`,
  `scripts/peer_reviewer.py`):
  Platform-aware `effective_budget_ms` calibration, canonical-path module cache deduplication,
  honest over-budget reporting, and banned `default_model` scrubbing on disabled peer reviewers.
- Ticket #1737 (`fractalpus/status_reader.py`):
  `routing_ledger.jsonl` `timestamp` and `record_type` parsing in `recent_events`, Dad-mode-safe
  summary synthesis, cost-honesty preservation, newest-first ordering, and `format_verbose`.

All tests run offline with zero `sys.path` mutations, zero bare `from scripts` imports,
zero committed PNGs, and zero `.ops/` side effects.
"""

from __future__ import annotations

import ast
import copy
import importlib.util
import inspect
import io
import json
import os
import re
import subprocess
import sys
import time
import types
import urllib.request
from pathlib import Path
from typing import Any

import pytest

import fractalpus.jev_adapter as jev_adapter
from fractalpus import capability_discovery, live_probes
from fractalpus import status_reader as sr
from fractalpus.cul import ab_diff_runner, jev_vision_pyramid, visual_pr_gate, visual_qa_runner
from fractalpus.cul.errors import BlockedOriginError, KillSwitchError
from fractalpus.cul.jev_vision_pyramid import generate_overlapping_tiles
from fractalpus.cul.visual_pr_gate import (
    VisualPrGate,
    VisualPrGateConfig,
    compute_image_diff_metrics,
    format_visual_gate_error,
    run_visual_pr_gate_safe,
)
from fractalpus.rsi import autopr as rsi_autopr
from fractalpus.rsi import cli as rsi_cli
from fractalpus.rsi import experiment as rsi_experiment
from fractalpus.rsi import lineage as rsi_lineage


# =============================================================================
# Shared Helpers
# =============================================================================


def _resolve_repo_root() -> Path:
    for candidate in (
        Path(live_probes.__file__).resolve().parent.parent,
        Path(sr.__file__).resolve().parent.parent,
        Path(__file__).resolve().parent.parent,
    ):
        if (candidate / "fractalpus" / "live_probes.py").is_file():
            return candidate
    return Path(live_probes.__file__).resolve().parent.parent


_REPO_ROOT = _resolve_repo_root()

_UUID_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}",
    re.IGNORECASE,
)


def _scan_module_for_scripts_and_sys_path(module_path: Path) -> list[str]:
    source = module_path.read_text(encoding="utf-8")
    tree = ast.parse(source, filename=str(module_path))
    violations: list[str] = []

    for node in ast.walk(tree):
        if isinstance(node, ast.ImportFrom):
            mod = node.module or ""
            if mod == "scripts" or mod.startswith("scripts."):
                violations.append(f"L{node.lineno}: from {mod} import ...")
        elif isinstance(node, ast.Import):
            for alias in node.names:
                if alias.name == "scripts" or alias.name.startswith("scripts."):
                    violations.append(f"L{node.lineno}: import {alias.name}")
        elif isinstance(node, ast.Attribute) and node.attr in {"insert", "append"}:
            val = node.value
            if (
                isinstance(val, ast.Attribute)
                and val.attr == "path"
                and isinstance(val.value, ast.Name)
                and val.value.id == "sys"
            ):
                violations.append(f"L{node.lineno}: sys.path.{node.attr}(...)")

    if "scripts.jev_adapter" in source:
        violations.append("literal reference to scripts.jev_adapter")
    return violations


def _make_textured_ui_pngs(tmp_path: Path) -> tuple[Path, Path]:
    """Synthesize realistic UI-like textured 1280x720 PNGs with 6 mutated tiles."""
    np = pytest.importorskip("numpy")
    pil_image = pytest.importorskip("PIL.Image")

    w, h = 1280, 720
    yy, xx = np.mgrid[0:h, 0:w]
    r = ((xx * 180) // w + 25 + ((xx ^ yy) & 15)).clip(0, 255).astype(np.uint8)
    g = ((yy * 160) // h + 30 + (((xx * 3) ^ (yy * 5)) & 15)).clip(0, 255).astype(np.uint8)
    b = (((xx + yy) * 120) // (w + h) + 50).clip(0, 255).astype(np.uint8)
    base = np.stack([r, g, b], axis=-1)

    # Navbar + crisp 2px accent border
    base[0:56, :, :] = (20, 28, 44)
    base[56:58, :, :] = (96, 165, 250)

    # Cards with 2px borders and 2px crisp horizontal strokes
    cards = [
        (40, 80, 360, 260),
        (460, 80, 360, 260),
        (880, 80, 360, 260),
        (40, 380, 360, 280),
        (460, 380, 360, 280),
        (880, 380, 360, 280),
    ]
    for cx, cy, cw, ch in cards:
        base[cy : cy + ch, cx : cx + cw] = (30, 41, 59)
        base[cy : cy + 2, cx : cx + cw] = (148, 163, 184)
        base[cy + ch - 2 : cy + ch, cx : cx + cw] = (148, 163, 184)
        base[cy : cy + ch, cx : cx + 2] = (148, 163, 184)
        base[cy : cy + ch, cx + cw - 2 : cx + cw] = (148, 163, 184)
        for line_i in range(6):
            ly = cy + 24 + line_i * 28
            for seg in range(0, cw - 48, 14):
                base[ly : ly + 2, cx + 20 + seg : cx + 20 + seg + 9] = (226, 232, 240)

    cand = base.copy()
    tiles = generate_overlapping_tiles(w, h, overlap_ratio=0.20)
    assert len(tiles) >= 6
    step = max(1, len(tiles) // 6)
    chosen_indices = [min(len(tiles) - 1, i * step) for i in range(6)]
    for k, idx in enumerate(chosen_indices):
        _tid, tx, ty, tw, th = tiles[idx]
        rw, rh = min(140, tw // 2), min(120, th // 2)
        rx, ry = tx + (tw - rw) // 2, ty + (th - rh) // 2
        cand[ry : ry + rh, rx : rx + rw] = (245, 158, 11) if k % 2 == 0 else (239, 68, 68)
        cand[ry + 12 : ry + 14, rx + 10 : rx + rw - 10] = (255, 255, 255)

    base_path = tmp_path / "base_1280x720.png"
    cand_path = tmp_path / "cand6_1280x720.png"
    pil_image.fromarray(base, mode="RGB").save(base_path, format="PNG")
    pil_image.fromarray(cand, mode="RGB").save(cand_path, format="PNG")
    return base_path, cand_path


def _write_json(path: Path, data: Any) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data, indent=2, sort_keys=True) + "\n", encoding="utf-8")
    return path


def _write_proposal(ops_dir: Path, mutation_id: str, payload: dict[str, Any]) -> Path:
    data = {"mutation_id": mutation_id, **payload}
    return _write_json(ops_dir / "rsi" / "proposals" / f"{mutation_id}.json", data)


def _run_rsi_cli_inproc(
    argv: list[str],
    capsys: pytest.CaptureFixture[str],
) -> tuple[int, dict[str, Any]]:
    rc = rsi_cli.main(argv)
    captured = capsys.readouterr()
    raw = captured.out.strip()
    assert raw, f"expected JSON on stdout for argv={argv!r}; stderr={captured.err!r}"
    return rc, json.loads(raw)


def _worktree_env() -> dict[str, str]:
    worktree_root = str(Path(rsi_cli.__file__).resolve().parents[2])
    env = dict(os.environ)
    existing = env.get("PYTHONPATH", "")
    env["PYTHONPATH"] = f"{worktree_root}{os.pathsep}{existing}" if existing else worktree_root
    return env


OFFLINE_BASE_URL = "https://offline.invalid"
PLACEHOLDER_KEY = "synthetic-placeholder-value"


class _FakeHTTPResponse:
    """Minimal context-manager HTTP response for offline opener injection."""

    def __init__(self, payload: dict[str, Any]) -> None:
        self._buf = io.BytesIO(json.dumps(payload).encode("utf-8"))
        self.headers: dict[str, str] = {"Content-Type": "application/json"}

    def read(self) -> bytes:
        return self._buf.read()

    def __enter__(self) -> _FakeHTTPResponse:
        return self

    def __exit__(self, *_exc: object) -> bool:
        return False


def _jev_impl_module() -> Any:
    mod = inspect.getmodule(jev_adapter.main)
    assert mod is not None, "fractalpus.jev_adapter.main must belong to a loaded module"
    return mod


def _install_offline_auth_and_block_network(
    monkeypatch: pytest.MonkeyPatch,
    impl_mod: Any,
) -> None:
    monkeypatch.setenv("JEV_API_KEY", PLACEHOLDER_KEY)
    monkeypatch.delenv("JEV_API_KEY_FILE", raising=False)
    monkeypatch.setattr(
        impl_mod,
        "resolve_api_key",
        lambda **_kw: (PLACEHOLDER_KEY, "env"),
    )

    def _forbid_urlopen(*_args: Any, **_kwargs: Any) -> Any:
        raise AssertionError("Real network access is forbidden in this test")

    monkeypatch.setattr(urllib.request, "urlopen", _forbid_urlopen)


def _route_response_opener(seen_bodies: list[dict[str, Any]]):
    def _opener(req: Any, timeout: float = 5.0) -> _FakeHTTPResponse:
        assert timeout > 0
        body = json.loads(req.data.decode("utf-8"))
        seen_bodies.append(body)
        return _FakeHTTPResponse(
            {
                "model": body["model"],
                "answers": {
                    "route": {
                        "choice": "local",
                        "probabilities": {"local": 0.85, "escalate": 0.15},
                    }
                },
                "usage": {"input_tokens": 120},
            }
        )

    return _opener


def _load_peer_reviewer_module() -> Any:
    script_path = _REPO_ROOT / "scripts" / "peer_reviewer.py"
    spec = importlib.util.spec_from_file_location("_test_1736_peer_reviewer", str(script_path))
    assert spec is not None and spec.loader is not None, f"Cannot load {script_path}"
    mod = importlib.util.module_from_spec(spec)
    sys.modules["_test_1736_peer_reviewer"] = mod
    try:
        spec.loader.exec_module(mod)
    except Exception:
        sys.modules.pop("_test_1736_peer_reviewer", None)
        raise
    return mod


def _make_status_repo(tmp_path: Path) -> Path:
    ops = tmp_path / ".ops"
    ops.mkdir(parents=True, exist_ok=True)
    (ops / "MISSION.json").write_text(
        json.dumps(
            {
                "schema_version": "1.0",
                "title": "Test Mission 1737",
                "state": "active",
                "objective": "Verify routing_ledger.jsonl recent_events parsing",
            }
        ),
        encoding="utf-8",
    )
    return tmp_path


def _write_routing_ledger(repo: Path, records: list[dict[str, Any]]) -> Path:
    path = repo / ".ops" / "routing_ledger.jsonl"
    path.write_text(
        "\n".join(json.dumps(rec) for rec in records) + "\n",
        encoding="utf-8",
    )
    return path


# =============================================================================
# Section 1: Ticket #1731 — Wheel-Safe Packaged ask_pack Resolution
# =============================================================================


def test_w7_1731_visual_qa_runner_resolves_packaged_ask_pack_without_scripts(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    import fractalpus.jev_adapter as pkg_jev_adapter

    resolved = visual_qa_runner._resolve_default_ask_pack()
    assert resolved is pkg_jev_adapter.ask_pack

    for mod in (visual_qa_runner, jev_vision_pyramid, ab_diff_runner, visual_pr_gate):
        assert mod.__file__ is not None
        assert _scan_module_for_scripts_and_sys_path(Path(mod.__file__)) == []

    captured: dict[str, Any] = {}

    class _SpyPyramid:
        def __init__(self, *, ask_pack_fn: Any = None, **kwargs: Any) -> None:
            captured["ask_pack_fn"] = ask_pack_fn
            captured["kwargs"] = kwargs

        def inspect_visual_defects(self, *args: Any, **kwargs: Any) -> Any:
            return jev_vision_pyramid.VisualPyramidResult(
                matches=[],
                abstained=False,
                abstain_reason=None,
                tiles_total=1,
                tiles_pruned=0,
                prune_ratio=0.0,
                requests_made=0,
                latency_ms=1.0,
                estimated_cost_usd=0.0,
                answered_model="spy-jev",
                cache_written=False,
            )

    monkeypatch.setattr(visual_qa_runner, "JevVisualPyramid", _SpyPyramid)
    fake_shot = tmp_path / "shot.png"
    fake_shot.write_bytes(b"placeholder")
    audit, defects = visual_qa_runner._run_vision_audit("jev-pyramid", str(fake_shot))

    assert captured["ask_pack_fn"] is pkg_jev_adapter.ask_pack
    assert audit["mode"] == "jev-pyramid"
    assert audit["status"] == "ok"
    assert defects == []


def test_w7_1731_jev_vision_pyramid_default_ask_pack_wheel_safe(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    calls: list[tuple[tuple[Any, ...], dict[str, Any]]] = []

    def _fake_ask_pack(*args: Any, **kwargs: Any) -> dict[str, Any]:
        calls.append((args, kwargs))
        return {"model": "fake-packaged-jev", "answers": {"q1": {"noul": 0.1}}}

    fake_mod = types.ModuleType("fractalpus.jev_adapter")
    fake_mod.ask_pack = _fake_ask_pack  # type: ignore[attr-defined]

    monkeypatch.setitem(sys.modules, "scripts", None)
    monkeypatch.setitem(sys.modules, "scripts.jev_adapter", None)
    monkeypatch.setitem(sys.modules, "fractalpus.jev_adapter", fake_mod)

    res_direct = jev_vision_pyramid._lazy_default_ask_pack({"s": 1}, [{"id": "q1"}])
    assert res_direct["model"] == "fake-packaged-jev"

    pyramid = jev_vision_pyramid.JevVisualPyramid()
    res_instance = pyramid._ask_pack_fn({"s": 2}, [{"id": "q2"}])
    assert res_instance["model"] == "fake-packaged-jev"
    assert len(calls) == 2
    assert calls[0][0] == ({"s": 1}, [{"id": "q1"}])
    assert calls[1][0] == ({"s": 2}, [{"id": "q2"}])


# =============================================================================
# Section 2: Ticket #1732 — Structured JSON Error Payloads on Missing/Invalid Input
# =============================================================================


def test_w7_1732_ab_diff_main_json_missing_file_stdout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_assertions = tmp_path / "missing_assertions.json"
    rc = ab_diff_runner.main(
        [
            "--baseline-url",
            "http://127.0.0.1:1",
            "--candidate-url",
            "http://127.0.0.1:2",
            "--assertions-path",
            str(missing_assertions),
            "--json",
        ]
    )
    out, err = capsys.readouterr()
    assert rc == 1
    assert "Traceback" not in out
    assert "Traceback" not in err
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["verdict"] == "FAIL"
    assert payload["error"] == "file_not_found"
    assert isinstance(payload["detail"], str) and payload["detail"]

    missing_journey = tmp_path / "missing_journey.json"
    rc_j = ab_diff_runner.main(
        [
            "--baseline-url",
            "http://127.0.0.1:1",
            "--candidate-url",
            "http://127.0.0.1:2",
            "--journey-path",
            str(missing_journey),
            "--json",
        ]
    )
    out_j, err_j = capsys.readouterr()
    assert rc_j == 1
    assert "Traceback" not in out_j
    assert "Traceback" not in err_j
    payload_j = json.loads(out_j)
    assert payload_j["ok"] is False
    assert payload_j["verdict"] == "FAIL"
    assert payload_j["error"] == "file_not_found"
    assert isinstance(payload_j["detail"], str) and payload_j["detail"]

    bad_assertions = tmp_path / "bad_assertions.json"
    bad_assertions.write_text("{not valid json", encoding="utf-8")
    rc_v = ab_diff_runner.main(
        [
            "--baseline-url",
            "http://127.0.0.1:1",
            "--candidate-url",
            "http://127.0.0.1:2",
            "--assertions-path",
            str(bad_assertions),
            "--json",
        ]
    )
    out_v, err_v = capsys.readouterr()
    assert rc_v == 1
    assert "Traceback" not in out_v
    assert "Traceback" not in err_v
    payload_v = json.loads(out_v)
    assert payload_v["ok"] is False
    assert payload_v["verdict"] == "FAIL"
    assert payload_v["error"] == "invalid_input"
    assert isinstance(payload_v["detail"], str) and payload_v["detail"]

    rc_non_json = ab_diff_runner.main(
        [
            "--baseline-url",
            "http://127.0.0.1:1",
            "--candidate-url",
            "http://127.0.0.1:2",
            "--assertions-path",
            str(missing_assertions),
        ]
    )
    out_nj, err_nj = capsys.readouterr()
    assert rc_non_json == 1
    assert out_nj == ""
    assert "Traceback" not in err_nj
    payload_nj = json.loads(err_nj)
    assert payload_nj["ok"] is False
    assert payload_nj["verdict"] == "FAIL"
    assert payload_nj["error"] == "file_not_found"
    assert isinstance(payload_nj["detail"], str) and payload_nj["detail"]


def test_w7_1732_jev_vision_pyramid_main_missing_image_json_stdout(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    missing_img = tmp_path / "missing.png"
    rc = jev_vision_pyramid.main(["inspect", "--image", str(missing_img)])
    out, err = capsys.readouterr()
    assert rc == 1
    assert "Traceback" not in out
    assert "Traceback" not in err
    payload = json.loads(out)
    assert payload["ok"] is False
    assert payload["verdict"] == "FAIL"
    assert payload["error"] == "file_not_found"
    assert isinstance(payload["detail"], str) and payload["detail"]


def test_w7_1732_visual_pr_gate_missing_file_error_helper(tmp_path: Path) -> None:
    """Deterministic error formatter and safe wrapper handle missing files without tracebacks."""
    pil_image = pytest.importorskip("PIL.Image")

    assert "format_visual_gate_error" in visual_pr_gate.__all__
    assert "run_visual_pr_gate_safe" in visual_pr_gate.__all__

    missing_file = tmp_path / "no_such_image.png"
    e_fnf = format_visual_gate_error(
        FileNotFoundError(2, "No such file", str(missing_file)),
        context="unit_fnf",
    )
    assert e_fnf == {
        "ok": False,
        "verdict": "FAIL",
        "error": "file_not_found",
        "detail": "[Errno 2] No such file: " + repr(str(missing_file)),
        "path": str(missing_file),
        "context": "unit_fnf",
    }

    e_perm = format_visual_gate_error(PermissionError(13, "Denied", str(missing_file)))
    assert e_perm["error"] == "permission_denied"
    assert e_perm["path"] == str(missing_file)
    assert "context" not in e_perm

    e_os = format_visual_gate_error(OSError(5, "I/O error"))
    assert e_os["error"] == "os_error"
    assert "path" not in e_os

    e_val = format_visual_gate_error(ValueError("bad input"), context="decode")
    assert e_val["error"] == "invalid_input"
    assert e_val["context"] == "decode"

    e_ks = format_visual_gate_error(KillSwitchError("engaged"))
    assert e_ks["error"] == "kill_switch"

    e_bo = format_visual_gate_error(BlockedOriginError("blocked"))
    assert e_bo["error"] == "blocked_origin"

    e_rt = format_visual_gate_error(RuntimeError("boom"))
    assert e_rt["error"] == "runtime_error"

    valid_path = tmp_path / "valid.png"
    pil_image.new("RGB", (32, 32), (16, 32, 64)).save(valid_path, format="PNG")
    missing_base = tmp_path / "missing_base.png"
    missing_cand = tmp_path / "missing_cand.png"

    res_missing_base = run_visual_pr_gate_safe(
        missing_base, valid_path, target_label="missing_base_case"
    )
    assert res_missing_base["ok"] is False
    assert res_missing_base["verdict"] == "FAIL"
    assert res_missing_base["error"] == "file_not_found"
    assert res_missing_base["context"] == "missing_base_case"
    assert "Traceback" not in json.dumps(res_missing_base)

    res_missing_cand = run_visual_pr_gate_safe(
        valid_path, missing_cand, target_label="missing_cand_case"
    )
    assert res_missing_cand["ok"] is False
    assert res_missing_cand["verdict"] == "FAIL"
    assert res_missing_cand["error"] == "file_not_found"
    assert res_missing_cand["context"] == "missing_cand_case"
    assert "Traceback" not in json.dumps(res_missing_cand)

    gate = VisualPrGate()
    with pytest.raises(FileNotFoundError):
        gate.verify_pair(missing_base, valid_path)
    with pytest.raises(FileNotFoundError):
        gate.verify_pair(valid_path, missing_cand)


# =============================================================================
# Section 3: Ticket #1735 — <300ms 1280x720 VisualPrGate + No Double-Read + Parity
# =============================================================================


def test_w7_1735_verify_pair_no_double_file_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """VisualPrGate.verify_pair reads each input file exactly once (no peek+reload double read)."""
    base_path, cand_path = _make_textured_ui_pngs(tmp_path)

    real_read = visual_pr_gate._read_raw_bytes
    calls: list[Path | str | bytes] = []

    def _counting_read(source: bytes | str | Path) -> bytes:
        calls.append(source)
        return real_read(source)

    monkeypatch.setattr(visual_pr_gate, "_read_raw_bytes", _counting_read)

    receipt = VisualPrGate().verify_pair(base_path, cand_path, target_label="no_double_read")
    assert receipt.verdict in ("FAIL", "WARN")
    assert len(calls) == 2, f"Expected 2 _read_raw_bytes calls (once per file), got {len(calls)}"


def test_w7_1735_1280x720_textured_mutated_warm_and_cold_under_300ms(
    tmp_path: Path,
) -> None:
    """Both warm and cold subprocess verify_pair on 6-tile mutated 1280x720 PNGs run < 300ms."""
    base_path, cand_path = _make_textured_ui_pngs(tmp_path)
    gate = VisualPrGate()

    # Warm timing (1 warmup + 1 measured)
    gate.verify_pair(base_path, cand_path, target_label="warmup")
    t0 = time.perf_counter()
    warm_receipt = gate.verify_pair(base_path, cand_path, target_label="warm_6tile")
    warm_ms = (time.perf_counter() - t0) * 1000.0

    assert warm_receipt.verdict in ("FAIL", "WARN")
    assert len(warm_receipt.mutated_tiles) >= 6
    assert warm_ms < 300.0, f"Warm 6-tile 1280x720 verify_pair too slow: {warm_ms:.2f}ms"

    # Cold subprocess timing (uses module parent dir as cwd; zero sys.path mutation)
    assert visual_pr_gate.__file__ is not None
    pkg_parent_dir = str(Path(visual_pr_gate.__file__).resolve().parents[2])
    code = (
        "import json, time; "
        "from fractalpus.cul.visual_pr_gate import VisualPrGate; "
        "gate = VisualPrGate(); "
        f"t0 = time.perf_counter(); r = gate.verify_pair({str(base_path)!r}, {str(cand_path)!r}); "
        "elapsed_ms = (time.perf_counter() - t0) * 1000.0; "
        "print(json.dumps({'elapsed_ms': elapsed_ms, 'verdict': r.verdict, 'mutated': len(r.mutated_tiles)}))"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", code],
        cwd=pkg_parent_dir,
        capture_output=True,
        text=True,
        check=True,
    )
    cold = json.loads(proc.stdout.strip())
    assert cold["verdict"] in ("FAIL", "WARN")
    assert cold["mutated"] >= 6
    assert cold["elapsed_ms"] < 300.0, (
        f"Cold subprocess 6-tile 1280x720 verify_pair too slow: {cold['elapsed_ms']:.2f}ms"
    )


def test_w7_1735_numpy_stdlib_parity_and_thin_stroke_preserved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Optimized float32 luma + tile metrics + ROI shift keep <=1e-4 parity and (+2, +1) thin-stroke accuracy."""
    np = pytest.importorskip("numpy")
    pil_image = pytest.importorskip("PIL.Image")
    assert visual_pr_gate._np is not None

    # 1. Exact (+2, +1) thin-stroke shift detection at 1280x720
    w, h = 1280, 720
    base_arr = np.zeros((h, w, 3), dtype=np.uint8)
    cand_arr = np.zeros((h, w, 3), dtype=np.uint8)
    base_arr[101:103, 100:401] = (255, 255, 255)
    cand_arr[102:104, 102:403] = (255, 255, 255)

    la = visual_pr_gate._rgb_to_luma_np(base_arr, w, h)
    lb = visual_pr_gate._rgb_to_luma_np(cand_arr, w, h)
    assert la.dtype == np.float32
    assert lb.dtype == np.float32
    assert visual_pr_gate._estimate_roi_shift_np(la, lb, 0, 0, 768, 288, 4) == (2, 1)

    # 2. Parity vs pure-stdlib across metrics and shift
    pw, ph = 64, 64
    p_base = np.full((ph, pw, 3), (20, 24, 32), dtype=np.uint8)
    p_cand = np.full((ph, pw, 3), (20, 24, 32), dtype=np.uint8)
    p_base[14:28, 14:28] = (240, 220, 80)
    p_cand[15:29, 16:30] = (240, 220, 80)

    b_bytes = p_base.tobytes()
    c_bytes = p_cand.tobytes()

    la_np = visual_pr_gate._rgb_to_luma_np(b_bytes, pw, ph)
    lb_np = visual_pr_gate._rgb_to_luma_np(c_bytes, pw, ph)
    mad_np, ssim_np, ncc_np = visual_pr_gate._compute_tile_metrics_np(la_np, lb_np, 0, 0, 40, 40)
    shift_np = visual_pr_gate._estimate_roi_shift_np(la_np, lb_np, 0, 0, 40, 40, 4)

    std_a = visual_pr_gate._extract_tile_luma(b_bytes, pw, 0, 0, 40, 40)
    std_b = visual_pr_gate._extract_tile_luma(c_bytes, pw, 0, 0, 40, 40)
    mad_std, ssim_std, ncc_std = visual_pr_gate._compute_tile_metrics(std_a, std_b)
    shift_std = visual_pr_gate._estimate_roi_shift(b_bytes, c_bytes, pw, ph, 0, 0, 40, 40, 4)

    assert mad_np == pytest.approx(mad_std, abs=1e-4)
    assert ssim_np == pytest.approx(ssim_std, abs=1e-4)
    assert ncc_np == pytest.approx(ncc_std, abs=1e-4)
    assert shift_np == shift_std == (2, 1)

    # Also verify compute_image_diff_metrics parity between NumPy and pure-stdlib
    cfg = VisualPrGateConfig(tile_grid=(2, 2), overlap_ratio=0.20, roi_shift_tolerance_px=4)
    buf_b, buf_c = io.BytesIO(), io.BytesIO()
    pil_image.fromarray(p_base, mode="RGB").save(buf_b, format="PNG")
    pil_image.fromarray(p_cand, mode="RGB").save(buf_c, format="PNG")
    png_b, png_c = buf_b.getvalue(), buf_c.getvalue()

    m_np = compute_image_diff_metrics(
        png_b, png_c, tile_grid=(2, 2), overlap_ratio=0.20, dhash_max_hamming=-1
    )
    r_np = VisualPrGate(cfg).verify_pair(png_b, png_c, target_label="parity_np")

    monkeypatch.setattr(visual_pr_gate, "_np", None)
    monkeypatch.setattr(visual_pr_gate, "_PILImage", None)
    monkeypatch.setattr(visual_pr_gate, "_PILImageChops", None)
    monkeypatch.setattr(visual_pr_gate, "_PILImageStat", None)

    m_std = compute_image_diff_metrics(
        png_b, png_c, tile_grid=(2, 2), overlap_ratio=0.20, dhash_max_hamming=-1
    )
    r_std = VisualPrGate(cfg).verify_pair(png_b, png_c, target_label="parity_std")

    assert r_np.verdict == r_std.verdict
    assert r_np.tier2_roi_shifts == r_std.tier2_roi_shifts
    assert m_np["mutated_tiles_count"] == m_std["mutated_tiles_count"]
    assert m_np["mean_abs_diff"] == pytest.approx(m_std["mean_abs_diff"], abs=1e-4)
    assert m_np["min_ssim_proxy"] == pytest.approx(m_std["min_ssim_proxy"], abs=1e-4)
    assert m_np["min_ncc_score"] == pytest.approx(m_std["min_ncc_score"], abs=1e-4)


# =============================================================================
# Section 4: Ticket #1733 — fractalpus.rsi.cli Wiring & Rail Enforcement
# =============================================================================


@pytest.mark.parametrize(
    ("argv_tail", "expected_command", "expected_dry_run", "expected_auto_pr", "expected_tier"),
    [
        (["shadow-eval", "--json"], "shadow-eval", None, None, None),
        (["promote", "--json"], "promote", False, False, 1),
        (["promote", "--json", "--dry-run"], "promote", True, False, 1),
        (["promote", "--json", "--auto-pr", "--dry-run"], "promote", True, True, 2),
    ],
)
def test_w7_1733_empty_ops_returns_no_candidates_without_creating_ops(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv_tail: list[str],
    expected_command: str,
    expected_dry_run: bool | None,
    expected_auto_pr: bool | None,
    expected_tier: int | None,
) -> None:
    ops_dir = tmp_path / ".ops"
    argv = [argv_tail[0], "--ops-dir", str(ops_dir), *argv_tail[1:]]
    rc, payload = _run_rsi_cli_inproc(argv, capsys)

    assert rc == rsi_cli.EXIT_OK
    assert payload["ok"] is True
    assert payload["command"] == expected_command
    assert payload.get("error") != "module_unavailable"

    result = payload["result"]
    assert result["status"] == "no_candidates"
    assert result["promoted"] is False
    if expected_dry_run is not None:
        assert result["dry_run"] is expected_dry_run
    if expected_auto_pr is not None:
        assert result["auto_pr"] is expected_auto_pr
    if expected_tier is not None:
        assert result["tier"] == expected_tier

    expected_mod = (
        "fractalpus.rsi.experiment" if expected_command == "shadow-eval" else "fractalpus.rsi.autopr"
    )
    assert result["backend"]["module"] == expected_mod
    assert not ops_dir.exists()


def test_w7_1733_isolated_cwd_subprocess_exercises_worktree_cli_empty_ops(tmp_path: Path) -> None:
    env = _worktree_env()
    expected_cli_path = Path(rsi_cli.__file__).resolve()

    probe = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "from pathlib import Path; import fractalpus.rsi.cli as c; print(Path(c.__file__).resolve())",
        ],
        cwd=tmp_path,
        env=env,
        capture_output=True,
        text=True,
        check=True,
    )
    assert Path(probe.stdout.strip()).resolve() == expected_cli_path

    commands = [
        ["shadow-eval", "--json"],
        ["promote", "--json"],
        ["promote", "--json", "--dry-run"],
        ["promote", "--json", "--auto-pr", "--dry-run"],
    ]
    for sub_argv in commands:
        proc = subprocess.run(
            [sys.executable, "-B", "-m", "fractalpus.rsi", *sub_argv],
            cwd=tmp_path,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == rsi_cli.EXIT_OK, f"{sub_argv}: stderr={proc.stderr!r} stdout={proc.stdout!r}"
        payload = json.loads(proc.stdout)
        assert payload["ok"] is True
        assert payload.get("error") != "module_unavailable"
        assert payload["result"]["status"] == "no_candidates"
        assert payload["result"]["promoted"] is False

    assert not (tmp_path / ".ops").exists()


def test_w7_1733_explicit_missing_mutation_id_returns_not_found(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / ".ops"

    rc_shadow, payload_shadow = _run_rsi_cli_inproc(
        ["shadow-eval", "--mutation-id", "nonexistent", "--ops-dir", str(ops_dir), "--json"],
        capsys,
    )
    assert rc_shadow == rsi_cli.EXIT_FAILURE
    assert payload_shadow["ok"] is False
    assert payload_shadow["error"] == "candidate_not_found"
    assert payload_shadow["error"] != "module_unavailable"
    assert payload_shadow["result"]["status"] == "candidate_not_found"

    rc_promote, payload_promote = _run_rsi_cli_inproc(
        ["promote", "--mutation-id", "nonexistent", "--ops-dir", str(ops_dir), "--json"],
        capsys,
    )
    assert rc_promote == rsi_cli.EXIT_FAILURE
    assert payload_promote["ok"] is False
    assert payload_promote["error"] == "candidate_not_found"
    assert payload_promote["error"] != "module_unavailable"
    assert payload_promote["result"]["status"] == "candidate_not_found"

    rc_rollback, payload_rollback = _run_rsi_cli_inproc(
        ["rollback", "--mutation-id", "nonexistent", "--ops-dir", str(ops_dir), "--dry-run", "--json"],
        capsys,
    )
    assert rc_rollback == rsi_cli.EXIT_FAILURE
    assert payload_rollback["ok"] is False
    assert payload_rollback["error"] == "mutation_not_found"
    assert payload_rollback["error"] != "module_unavailable"

    assert not ops_dir.exists()


def test_w7_1733_shadow_eval_paired_blind_and_min_effect_size(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / ".ops"
    _write_proposal(
        ops_dir,
        "mut-paired-01",
        {
            "surface": "prompt_tuning",
            "target": "fractalpus/smartscripts/sample.py",
            "title": "Paired blind eval candidate",
        },
    )
    holdout_path = _write_json(
        tmp_path / "holdout_paired.json",
        {
            "baseline": [0.0] * 30,
            "candidate": [1.0] * 30,
        },
    )

    rc_ok, payload_ok = _run_rsi_cli_inproc(
        [
            "shadow-eval",
            "--mutation-id",
            "mut-paired-01",
            "--ops-dir",
            str(ops_dir),
            "--holdout-pack",
            str(holdout_path),
            "--min-effect-size",
            "0.1",
            "--json",
        ],
        capsys,
    )
    assert rc_ok == rsi_cli.EXIT_OK
    assert payload_ok["ok"] is True
    res_ok = payload_ok["result"]
    assert res_ok["status"] == "evaluated"
    assert res_ok["mode"] == "paired_blind"
    assert res_ok["immutable_check"] == "allowed"
    assert res_ok["promoted"] is False
    assert res_ok["raw_verdict"] == "PROMOTE"
    assert res_ok["meets_min_effect_size"] is True
    assert res_ok["verdict"] == "PROMOTE"
    assert res_ok["receipt"]["num_pairs"] == 30
    assert res_ok["receipt"]["wins"] == 30
    assert res_ok["receipt"]["losses"] == 0
    assert res_ok["receipt"]["final_e_value"] >= 20.0
    assert "ExperimentScientist" in res_ok["backend"]["classes"]

    rc_high, payload_high = _run_rsi_cli_inproc(
        [
            "shadow-eval",
            "--mutation-id",
            "mut-paired-01",
            "--ops-dir",
            str(ops_dir),
            "--holdout-pack",
            str(holdout_path),
            "--min-effect-size",
            "1.5",
            "--json",
        ],
        capsys,
    )
    assert rc_high == rsi_cli.EXIT_OK
    assert payload_high["ok"] is True
    res_high = payload_high["result"]
    assert res_high["mode"] == "paired_blind"
    assert res_high["raw_verdict"] == "PROMOTE"
    assert res_high["meets_min_effect_size"] is False
    assert res_high["verdict"] == "INCONCLUSIVE"
    assert res_high["promoted"] is False


def test_w7_1733_shadow_eval_anytime_stream_and_fail_closed_missing_ess(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / ".ops"
    _write_proposal(
        ops_dir,
        "mut-stream-01",
        {
            "surface": "prompt_tuning",
            "target": "fractalpus/smartscripts/sample.py",
            "rationale": "Anytime stream check",
        },
    )
    pos_pack = _write_json(
        tmp_path / "holdout_stream_pos.json",
        {
            "observations": [8.0] * 60,
            "ess": 80.0,
            "clipping_rate": 0.05,
        },
    )
    rc_pos, payload_pos = _run_rsi_cli_inproc(
        [
            "shadow-eval",
            "--mutation-id",
            "mut-stream-01",
            "--ops-dir",
            str(ops_dir),
            "--holdout-pack",
            str(pos_pack),
            "--json",
        ],
        capsys,
    )
    assert rc_pos == rsi_cli.EXIT_OK
    assert payload_pos["ok"] is True
    res_pos = payload_pos["result"]
    assert res_pos["status"] == "evaluated"
    assert res_pos["mode"] == "anytime_stream"
    assert res_pos["immutable_check"] == "allowed"
    assert res_pos["verdict"] == "CONFIRMED"
    assert res_pos["reason"] == "ville_threshold_crossed"
    assert res_pos["e_value"] >= 20.0
    assert res_pos["steps_executed"] > 0
    assert res_pos["promoted"] is False
    assert len(res_pos["provenance_sha256"]) == 64
    assert "AnytimeScientist" in res_pos["backend"]["classes"]

    missing_ess_pack = _write_json(
        tmp_path / "holdout_stream_missing_ess.json",
        {"observations": [8.0] * 60},
    )
    rc_fc, payload_fc = _run_rsi_cli_inproc(
        [
            "shadow-eval",
            "--mutation-id",
            "mut-stream-01",
            "--ops-dir",
            str(ops_dir),
            "--holdout-pack",
            str(missing_ess_pack),
            "--json",
        ],
        capsys,
    )
    assert rc_fc == rsi_cli.EXIT_OK
    assert payload_fc["ok"] is True
    res_fc = payload_fc["result"]
    assert res_fc["mode"] == "anytime_stream"
    assert res_fc["ess"] == 0.0
    assert res_fc["clipping_rate"] == 1.0
    assert res_fc["steps_executed"] == 0
    assert res_fc["verdict"] == "INCONCLUSIVE"
    assert res_fc["reason"] == "ope_prescreen_failed"
    assert res_fc["promoted"] is False


def test_w7_1733_shadow_eval_proposal_without_eval_data_is_awaiting(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / ".ops"
    _write_proposal(
        ops_dir,
        "mut-awaiting-01",
        {
            "surface": "prompt_tuning",
            "target": "fractalpus/smartscripts/sample.py",
        },
    )
    rc, payload = _run_rsi_cli_inproc(
        ["shadow-eval", "--mutation-id", "mut-awaiting-01", "--ops-dir", str(ops_dir), "--json"],
        capsys,
    )
    assert rc == rsi_cli.EXIT_OK
    assert payload["ok"] is True
    res = payload["result"]
    assert res["status"] == "awaiting_eval_data"
    assert res["immutable_check"] == "allowed"
    assert res["verdict"] == "INCONCLUSIVE"
    assert res["promoted"] is False
    assert res["e_value"] is None
    assert res["effect_size"] is None


def test_w7_1733_promote_tier1_dry_run_and_activate_and_rollback(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
) -> None:
    ops_dir = tmp_path / ".ops"
    mutation_id = "mut-tier1-01"
    surface = "prompt_tuning"
    overlay_payload = {"weight": 1.25, "mode": "tight"}
    _write_proposal(
        ops_dir,
        mutation_id,
        {
            "surface": surface,
            "target": "fractalpus/smartscripts/sample.py",
            "tier": 1,
            "payload": overlay_payload,
        },
    )

    overlay_path = ops_dir / "rsi" / "overlays" / f"{mutation_id}.json"
    active_pointer_path = ops_dir / "rsi" / "overlays" / f"active_{surface}.json"

    rc_dry, payload_dry = _run_rsi_cli_inproc(
        ["promote", "--mutation-id", mutation_id, "--ops-dir", str(ops_dir), "--dry-run", "--json"],
        capsys,
    )
    assert rc_dry == rsi_cli.EXIT_OK
    assert payload_dry["ok"] is True
    assert payload_dry["result"]["status"] == "dry_run_allowed"
    assert payload_dry["result"]["tier"] == 1
    assert payload_dry["result"]["dry_run"] is True
    assert payload_dry["result"]["promoted"] is False
    assert payload_dry["result"]["immutable_check"] == "allowed"
    assert not overlay_path.exists()
    assert not active_pointer_path.exists()

    rc_act, payload_act = _run_rsi_cli_inproc(
        ["promote", "--mutation-id", mutation_id, "--ops-dir", str(ops_dir), "--json"],
        capsys,
    )
    assert rc_act == rsi_cli.EXIT_OK
    assert payload_act["ok"] is True
    assert payload_act["result"]["status"] == "active"
    assert payload_act["result"]["tier"] == 1
    assert payload_act["result"]["promoted"] is True
    assert overlay_path.is_file()
    assert active_pointer_path.is_file()

    stored_overlay = json.loads(overlay_path.read_text(encoding="utf-8"))
    assert stored_overlay["status"] == "active"
    assert stored_overlay["payload"] == overlay_payload

    rc_rb_dry, payload_rb_dry = _run_rsi_cli_inproc(
        ["rollback", "--mutation-id", mutation_id, "--ops-dir", str(ops_dir), "--dry-run", "--json"],
        capsys,
    )
    assert rc_rb_dry == rsi_cli.EXIT_OK
    assert payload_rb_dry["ok"] is True
    assert payload_rb_dry["handler"] == "fractalpus.rsi.autopr.rollback_tier1_overlay"
    assert payload_rb_dry["result"]["status"] == "dry_run_would_rollback"
    assert payload_rb_dry["result"]["current_status"] == "active"
    assert payload_rb_dry["result"]["would_remove_active_pointer"] is True
    assert payload_rb_dry["result"]["dry_run"] is True
    assert json.loads(overlay_path.read_text(encoding="utf-8"))["status"] == "active"
    assert active_pointer_path.is_file()

    rc_rb, payload_rb = _run_rsi_cli_inproc(
        ["rollback", "--mutation-id", mutation_id, "--ops-dir", str(ops_dir), "--json"],
        capsys,
    )
    assert rc_rb == rsi_cli.EXIT_OK
    assert payload_rb["ok"] is True
    assert payload_rb["handler"] == "fractalpus.rsi.autopr.rollback_tier1_overlay"
    assert payload_rb["result"]["status"] == "rolled_back"
    assert payload_rb["result"]["active_pointer_removed"] is True
    assert json.loads(overlay_path.read_text(encoding="utf-8"))["status"] == "rolled_back"
    assert not active_pointer_path.exists()


@pytest.mark.parametrize("extra_flags", [[], ["--dry-run"]])
def test_w7_1733_promote_tier2_auto_pr_fail_closed_on_missing_gate_evidence(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    extra_flags: list[str],
) -> None:
    ops_dir = tmp_path / ".ops"
    _write_proposal(
        ops_dir,
        "mut-tier2-01",
        {
            "surface": "smartscript",
            "target_paths": ["fractalpus/smartscripts/sample.py"],
            "tier": 2,
            "diff_text": (
                "--- a/fractalpus/smartscripts/sample.py\n"
                "+++ b/fractalpus/smartscripts/sample.py\n"
                "@@ -1 +1 @@\n-x = 1\n+x = 2\n"
            ),
        },
    )
    rc, payload = _run_rsi_cli_inproc(
        [
            "promote",
            "--mutation-id",
            "mut-tier2-01",
            "--ops-dir",
            str(ops_dir),
            "--auto-pr",
            *extra_flags,
            "--json",
        ],
        capsys,
    )
    assert rc == rsi_cli.EXIT_FAILURE
    assert payload["ok"] is False
    assert payload["error"] == "tier2_gate_blocked"
    result = payload["result"]
    assert result["status"] == "blocked"
    assert result["tier"] == 2
    assert result["auto_pr"] is True
    assert result["promoted"] is False
    assert result["gate_result"]["allowed"] is False
    assert result["gate_result"]["reasons"]


@pytest.mark.parametrize("command", ["shadow-eval", "promote"])
@pytest.mark.parametrize(
    ("mutation_id", "proposal_body", "expected_code_prefix"),
    [
        (
            "mut-imm-path",
            {"surface": "prompt_tuning", "target": "fractalpus/rsi/immutable_rails.py", "payload": {"k": "v"}},
            "NC-RAIL-",
        ),
        (
            "mut-imm-surface",
            {"surface": "safety_rails", "target": "fractalpus/smartscripts/sample.py", "payload": {"k": "v"}},
            "NC-RAIL-04",
        ),
    ],
)
def test_w7_1733_immutable_rail_blocks_shadow_eval_and_promote(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    command: str,
    mutation_id: str,
    proposal_body: dict[str, Any],
    expected_code_prefix: str,
) -> None:
    ops_dir = tmp_path / ".ops"
    _write_proposal(ops_dir, mutation_id, proposal_body)
    rc, payload = _run_rsi_cli_inproc(
        [command, "--mutation-id", mutation_id, "--ops-dir", str(ops_dir), "--json"],
        capsys,
    )
    assert rc == rsi_cli.EXIT_IMMUTABLE_RAIL
    assert payload["ok"] is False
    assert payload["error"] == "immutable_rail_violation"
    assert payload["exit_code"] == rsi_cli.EXIT_IMMUTABLE_RAIL
    assert str(payload["violation_code"]).startswith(expected_code_prefix)


def test_w7_1733_monkeypatch_priority_preserved(
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ops_dir = tmp_path / ".ops"
    calls: list[tuple[str, dict[str, Any]]] = []

    def fake_shadow_eval(**kwargs: Any) -> dict[str, Any]:
        calls.append(("shadow_eval", kwargs))
        return {"status": "patched_shadow", "echo": kwargs["mutation_id"]}

    def fake_promote(**kwargs: Any) -> dict[str, Any]:
        calls.append(("promote", kwargs))
        return {"status": "patched_promote", "dry_run": kwargs["dry_run"], "auto_pr": kwargs["auto_pr"]}

    def fake_autopr_rollback(**kwargs: Any) -> dict[str, Any]:
        calls.append(("autopr_rollback", kwargs))
        return {"status": "patched_autopr_rollback", "mutation_id": kwargs["mutation_id"]}

    monkeypatch.setattr(rsi_experiment, "shadow_eval", fake_shadow_eval, raising=False)
    monkeypatch.setattr(rsi_autopr, "promote", fake_promote, raising=False)
    monkeypatch.setattr(rsi_autopr, "rollback", fake_autopr_rollback, raising=False)

    rc_s, payload_s = _run_rsi_cli_inproc(
        ["shadow-eval", "--mutation-id", "m-patch", "--ops-dir", str(ops_dir), "--min-effect-size", "0.25", "--json"],
        capsys,
    )
    assert rc_s == rsi_cli.EXIT_OK
    assert payload_s["ok"] is True
    assert payload_s["result"] == {"status": "patched_shadow", "echo": "m-patch"}

    rc_p, payload_p = _run_rsi_cli_inproc(
        ["promote", "--mutation-id", "m-patch", "--ops-dir", str(ops_dir), "--dry-run", "--auto-pr", "--json"],
        capsys,
    )
    assert rc_p == rsi_cli.EXIT_OK
    assert payload_p["ok"] is True
    assert payload_p["result"] == {"status": "patched_promote", "dry_run": True, "auto_pr": True}

    rc_r, payload_r = _run_rsi_cli_inproc(
        ["rollback", "--mutation-id", "m-patch", "--ops-dir", str(ops_dir), "--dry-run", "--json"],
        capsys,
    )
    assert rc_r == rsi_cli.EXIT_OK
    assert payload_r["ok"] is True
    assert payload_r["handler"] == "fractalpus.rsi.autopr.rollback"
    assert payload_r["result"] == {"status": "patched_autopr_rollback", "mutation_id": "m-patch"}

    monkeypatch.delattr(rsi_autopr, "rollback", raising=False)

    def fake_lineage_rollback(*, mutation_id: str, ops_dir: Path, dry_run: bool) -> dict[str, Any]:
        calls.append(("lineage_rollback", {"mutation_id": mutation_id, "ops_dir": ops_dir, "dry_run": dry_run}))
        return {"status": "patched_lineage_rollback", "mutation_id": mutation_id, "dry_run": dry_run}

    monkeypatch.setattr(rsi_lineage, "rollback_promotion", fake_lineage_rollback)
    rc_lr, payload_lr = _run_rsi_cli_inproc(
        ["rollback", "--mutation-id", "m-lineage", "--ops-dir", str(ops_dir), "--dry-run", "--json"],
        capsys,
    )
    assert rc_lr == rsi_cli.EXIT_OK
    assert payload_lr["ok"] is True
    assert payload_lr["handler"] == "fractalpus.rsi.lineage.rollback_promotion"
    assert payload_lr["result"] == {
        "status": "patched_lineage_rollback",
        "mutation_id": "m-lineage",
        "dry_run": True,
    }

    assert [name for name, _ in calls] == [
        "shadow_eval",
        "promote",
        "autopr_rollback",
        "lineage_rollback",
    ]


# =============================================================================
# Section 5: Ticket #1734 — Jev Dict-Typed choice.criteria & Wire Normalization
# =============================================================================


def test_w7_1734_proxy_reexports_core_symbols() -> None:
    """fractalpus.jev_adapter cleanly re-exports main, validate_request_payload, and ask_pack."""
    impl_mod = _jev_impl_module()
    expected = ("main", "validate_request_payload", "ask_pack")
    for name in expected:
        assert name in jev_adapter.__all__, f"{name!r} missing from __all__"
        exported = getattr(jev_adapter, name)
        assert callable(exported), f"{name!r} must be callable"
        assert exported is getattr(impl_mod, name)


@pytest.mark.parametrize(
    "argv,expected_passes",
    [
        (["--live"], 1),
        (["--live", "--verify-order"], 2),
    ],
)
def test_w7_1734_main_live_sends_dict_choice_criteria(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    argv: list[str],
    expected_passes: int,
) -> None:
    """main(['--live', ...]) sends dict-typed choice.criteria for sample_questions['route']."""
    impl_mod = _jev_impl_module()
    _install_offline_auth_and_block_network(monkeypatch, impl_mod)

    seen_calls: list[list[dict[str, Any]]] = []
    seen_bodies: list[dict[str, Any]] = []
    fake_opener = _route_response_opener(seen_bodies)
    tmp_receipt_path = tmp_path / "jev_receipts.jsonl"
    real_ask_pack = impl_mod.ask_pack

    def _wrapped_ask_pack(state: Any, questions: Any, **kwargs: Any) -> Any:
        seen_calls.append(copy.deepcopy(list(questions)))
        kwargs["base_url"] = OFFLINE_BASE_URL
        kwargs["opener"] = fake_opener
        kwargs["emit_receipt"] = False
        kwargs["receipt_ledger_path"] = tmp_receipt_path
        kwargs["max_retries"] = 0
        return real_ask_pack(state, questions, **kwargs)

    monkeypatch.setattr(impl_mod, "ask_pack", _wrapped_ask_pack)

    rc = jev_adapter.main(argv)
    captured = capsys.readouterr()

    assert rc == 0
    assert PLACEHOLDER_KEY not in captured.out
    assert PLACEHOLDER_KEY not in captured.err
    assert not tmp_receipt_path.exists()

    assert len(seen_calls) == 1
    route_q = next(q for q in seen_calls[0] if q.get("id") == "route")
    assert route_q["type"] == "choice"
    assert isinstance(route_q["criteria"], dict)
    assert len(route_q["criteria"]) >= 2
    assert list(route_q["criteria"].keys()) == ["local", "escalate"]

    assert len(seen_bodies) == expected_passes
    wire_q_pass1 = seen_bodies[0]["questions"]["route"]
    assert isinstance(wire_q_pass1["criteria"], dict)
    assert wire_q_pass1["criteria"] == route_q["criteria"]
    assert list(wire_q_pass1["criteria"].keys()) == ["local", "escalate"]

    if expected_passes == 2:
        wire_q_pass2 = seen_bodies[1]["questions"]["route"]
        assert isinstance(wire_q_pass2["criteria"], dict)
        assert wire_q_pass2["criteria"] == route_q["criteria"]
        assert list(wire_q_pass2["criteria"].keys()) == ["escalate", "local"]

    parsed_out = json.loads(captured.out)
    assert parsed_out["status"] == "ok"


@pytest.mark.parametrize(
    "raw_criteria",
    [
        ["local", "escalate"],
        ("local", "escalate"),
    ],
    ids=["list", "tuple"],
)
def test_w7_1734_sequence_choice_criteria_normalized_preserving_order(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    raw_criteria: list[str] | tuple[str, ...],
) -> None:
    """Sequence choice.criteria normalize to ordered dicts on pass 1 and rotated pass 2."""
    impl_mod = _jev_impl_module()
    _install_offline_auth_and_block_network(monkeypatch, impl_mod)

    seen_bodies: list[dict[str, Any]] = []
    fake_opener = _route_response_opener(seen_bodies)
    tmp_receipt_path = tmp_path / "jev_receipts.jsonl"

    questions = [{"id": "route", "type": "choice", "criteria": raw_criteria}]
    questions_snapshot = copy.deepcopy(questions)
    criteria_type = type(raw_criteria)

    decision = jev_adapter.ask_pack(
        {"task": "routing_probe"},
        questions,
        base_url=OFFLINE_BASE_URL,
        verify_order=True,
        opener=fake_opener,
        emit_receipt=False,
        receipt_ledger_path=tmp_receipt_path,
        max_retries=0,
    )

    assert decision.status == "ok"
    assert decision.verification_state == "verified"
    assert decision.verification_detail is not None
    assert decision.verification_detail["passes_sent"] == 2
    assert decision.verification_detail["wire_orders_distinct"] is True
    assert not tmp_receipt_path.exists()

    assert len(seen_bodies) == 2
    wire_crit_1 = seen_bodies[0]["questions"]["route"]["criteria"]
    wire_crit_2 = seen_bodies[1]["questions"]["route"]["criteria"]

    assert isinstance(wire_crit_1, dict)
    assert wire_crit_1 == {"local": "local", "escalate": "escalate"}
    assert list(wire_crit_1.keys()) == ["local", "escalate"]

    assert isinstance(wire_crit_2, dict)
    assert wire_crit_2 == {"escalate": "escalate", "local": "local"}
    assert list(wire_crit_2.keys()) == ["escalate", "local"]

    # Caller input must never be mutated.
    assert questions == questions_snapshot
    assert type(questions[0]["criteria"]) is criteria_type


def test_w7_1734_validate_request_payload_accepts_non_empty_dict_criteria() -> None:
    """validate_request_payload accepts a non-empty dict choice.criteria."""
    payload = {
        "model": jev_adapter.DEFAULT_MODEL,
        "state": {"task": "routing_probe"},
        "questions": {
            "route": {
                "type": "choice",
                "criteria": {
                    "local": "Handle with deterministic rules.",
                    "escalate": "Escalate for deeper verification.",
                },
            }
        },
    }
    raw_bytes = jev_adapter.validate_request_payload(payload)
    assert isinstance(raw_bytes, bytes)
    decoded = json.loads(raw_bytes.decode("utf-8"))
    assert decoded["questions"]["route"]["criteria"] == payload["questions"]["route"]["criteria"]


@pytest.mark.parametrize(
    "bad_criteria,expected_match",
    [
        (["local", "escalate"], "non-empty mapping"),
        (("local", "escalate"), "non-empty mapping"),
        ([], "non-empty mapping"),
        ({}, "non-empty mapping"),
        ("local", "non-empty mapping"),
        (b"local", "unsupported value type: bytes"),
        (None, "non-empty mapping"),
        (42, "non-empty mapping"),
    ],
    ids=["list", "tuple", "empty_list", "empty_dict", "str", "bytes", "none", "int"],
)
def test_w7_1734_validate_request_payload_rejects_invalid_choice_criteria(
    bad_criteria: Any,
    expected_match: str,
) -> None:
    """validate_request_payload raises ValueError for non-mapping or empty choice.criteria."""
    payload = {
        "model": jev_adapter.DEFAULT_MODEL,
        "state": {"task": "routing_probe"},
        "questions": {
            "route": {
                "type": "choice",
                "criteria": bad_criteria,
            }
        },
    }
    with pytest.raises(ValueError, match=expected_match):
        jev_adapter.validate_request_payload(payload)


def test_w7_2b_clean_pythonpath_subprocess_rsi_and_jev_dry_run(tmp_path: Path) -> None:
    """With PYTHONPATH='', worktree RSI CLI and Jev --dry-run both execute cleanly."""
    worktree_root = Path(rsi_cli.__file__).resolve().parents[2]
    tmp_ops = tmp_path / ".ops"
    env = dict(os.environ)
    env["PYTHONPATH"] = ""

    for subcmd in ("shadow-eval", "promote"):
        proc = subprocess.run(
            [
                sys.executable,
                "-B",
                "-m",
                "fractalpus.rsi",
                subcmd,
                "--ops-dir",
                str(tmp_ops),
                "--json",
            ],
            cwd=worktree_root,
            env=env,
            capture_output=True,
            text=True,
        )
        assert proc.returncode == 0, f"{subcmd} failed: stdout={proc.stdout!r} stderr={proc.stderr!r}"
        payload = json.loads(proc.stdout)
        assert payload["ok"] is True
        assert payload["command"] == subcmd
        assert payload.get("error") != "module_unavailable"
        assert "module_unavailable" not in proc.stdout
        assert payload["result"]["status"] == "no_candidates"

    jev_proc = subprocess.run(
        [
            sys.executable,
            "-B",
            "-c",
            "import fractalpus.jev_adapter as ja, sys; sys.exit(ja.main(['--dry-run']))",
        ],
        cwd=worktree_root,
        env=env,
        capture_output=True,
        text=True,
    )
    assert jev_proc.returncode == 0, f"jev --dry-run failed: stdout={jev_proc.stdout!r} stderr={jev_proc.stderr!r}"
    jev_payload = json.loads(jev_proc.stdout)
    assert jev_payload["mode"] == "dry_run"
    assert jev_payload["network_called"] is False
    assert not tmp_ops.exists()


# =============================================================================
# Section 6: Ticket #1736 Part A — Live Probes Budget Honesty & Calibration
# =============================================================================


def test_w7_1736_probe_specs_nominal_budget_sum_preserved() -> None:
    probe_ids = [spec.id for spec in live_probes.PROBE_SPECS]
    assert probe_ids
    assert len(probe_ids) == len(set(probe_ids))
    assert all(spec.budget_ms > 0 for spec in live_probes.PROBE_SPECS)
    assert sum(spec.budget_ms for spec in live_probes.PROBE_SPECS) == 1920


def test_w7_1736_effective_budget_ms_posix_and_windows() -> None:
    assert hasattr(live_probes, "effective_budget_ms"), "effective_budget_ms helper missing"
    for spec in live_probes.PROBE_SPECS:
        posix_budget = live_probes.effective_budget_ms(spec, is_windows=False)
        win_budget = live_probes.effective_budget_ms(spec, is_windows=True)

        assert type(posix_budget) is int
        assert posix_budget == spec.budget_ms

        assert type(win_budget) is int
        assert win_budget > 0
        assert win_budget >= spec.budget_ms, (
            f"Windows budget for {spec.id} ({win_budget}ms) < nominal ({spec.budget_ms}ms)"
        )


def test_w7_1736_load_module_from_path_deduplicates_by_canonical_path(tmp_path: Path) -> None:
    counter_file = tmp_path / "exec_count.log"
    mod_file = tmp_path / "shared_graveyard_probe.py"
    mod_file.write_text(
        "from pathlib import Path\n"
        f"Path({str(counter_file)!r}).open('a', encoding='utf-8').write('exec\\n')\n"
        "TOKEN = object()\n",
        encoding="utf-8",
    )
    nested_dir = tmp_path / "sub"
    nested_dir.mkdir()
    unnormalized_path = nested_dir / ".." / mod_file.name
    canonical_key = str(mod_file.resolve())

    logical_names = ("_lp_graveyard_recall", "_lp_graveyard_graph", "_lp_prior_art")
    saved_cache = dict(live_probes._MOD_CACHE)
    saved_locks = dict(live_probes._MOD_LOCKS)
    saved_sys_modules = {name: sys.modules.get(name) for name in logical_names}
    try:
        for store in (live_probes._MOD_CACHE, live_probes._MOD_LOCKS):
            for k in list(store.keys()):
                if canonical_key in (k if isinstance(k, tuple) else (k,)):
                    store.pop(k, None)

        m1 = live_probes._load_module_from_path("_lp_graveyard_recall", mod_file)
        m2 = live_probes._load_module_from_path("_lp_graveyard_graph", unnormalized_path)
        m3 = live_probes._load_module_from_path("_lp_prior_art", mod_file.resolve())

        assert m1 is m2 is m3
        assert m1.TOKEN is m2.TOKEN is m3.TOKEN

        lines = counter_file.read_text(encoding="utf-8").splitlines()
        assert len(lines) == 1, f"Expected 1 module execution, got {len(lines)}"

        assert canonical_key in live_probes._MOD_CACHE
        assert canonical_key in live_probes._MOD_LOCKS
        tuple_cache_hits = [
            k for k in live_probes._MOD_CACHE.keys() if isinstance(k, tuple) and canonical_key in k
        ]
        tuple_lock_hits = [
            k for k in live_probes._MOD_LOCKS.keys() if isinstance(k, tuple) and canonical_key in k
        ]
        assert tuple_cache_hits == []
        assert tuple_lock_hits == []
    finally:
        live_probes._MOD_CACHE.clear()
        live_probes._MOD_CACHE.update(saved_cache)
        live_probes._MOD_LOCKS.clear()
        live_probes._MOD_LOCKS.update(saved_locks)
        for name, prev in saved_sys_modules.items():
            if prev is None:
                sys.modules.pop(name, None)
            else:
                sys.modules[name] = prev


def test_w7_1736_synthetic_slow_probe_emits_over_budget_and_warning(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    probe_id = "core.bus_contract"
    forced_budget_ms = 10

    def _slow_runner(
        repo_root: Path,
        temp_dir: Path,
        env: dict[str, str],
        timeout_s: float,
    ) -> tuple[str, str, str]:
        time.sleep(0.06)
        return "UNIT_VERIFIED", "", ""

    monkeypatch.setitem(live_probes._PROBE_RUNNERS, probe_id, _slow_runner)
    monkeypatch.setattr(
        live_probes,
        "effective_budget_ms",
        lambda spec, is_windows=None: forced_budget_ms if spec.id == probe_id else spec.budget_ms,
    )
    if hasattr(live_probes, "WINDOWS_BUDGET_MS") and isinstance(live_probes.WINDOWS_BUDGET_MS, dict):
        monkeypatch.setitem(live_probes.WINDOWS_BUDGET_MS, probe_id, forced_budget_ms)

    report = live_probes.run_live_probes(
        repo_root=_REPO_ROOT,
        probe_ids=[probe_id],
        global_budget_ms=1950,
    )

    assert len(report["probes"]) == 1
    row = report["probes"][0]
    assert row["id"] == probe_id
    assert row["budget_ms"] == forced_budget_ms
    assert row["duration_ms"] > forced_budget_ms
    assert row["over_budget"] is True
    assert row["budget_ratio"] > 1.0

    assert report["over_budget_count"] >= 1
    assert probe_id in report["over_budget_probes"]
    assert report["budget_status"] == "warn"
    assert set(report["summary"].keys()) == set(live_probes.HONESTY_LEVELS)
    assert len(report["summary"]) == 6

    table = live_probes.format_table(report)
    assert "CAPABILITY | STATUS | LATENCY | BUDGET | REMEDIATION" in table
    assert "OVER_BUDGET" in table
    assert "BUDGET WARNING" in table


def test_w7_1736_synthetic_fast_probes_report_ok_budget(monkeypatch: pytest.MonkeyPatch) -> None:
    fast_ids = ["core.bus_contract", "core.config_loader"]

    def _fast_runner(
        repo_root: Path,
        temp_dir: Path,
        env: dict[str, str],
        timeout_s: float,
    ) -> tuple[str, str, str]:
        return "UNIT_VERIFIED", "", ""

    for pid in fast_ids:
        monkeypatch.setitem(live_probes._PROBE_RUNNERS, pid, _fast_runner)

    report = live_probes.run_live_probes(
        repo_root=_REPO_ROOT,
        probe_ids=fast_ids,
        global_budget_ms=1950,
    )

    assert len(report["probes"]) == len(fast_ids)
    for row in report["probes"]:
        assert row["over_budget"] is False
        assert row["budget_ratio"] <= 1.0

    assert report["over_budget_count"] == 0
    assert report["over_budget_probes"] == []
    assert report["budget_status"] == "ok"
    assert set(report["summary"].keys()) == set(live_probes.HONESTY_LEVELS)

    table = live_probes.format_table(report)
    assert "CAPABILITY | STATUS | LATENCY | BUDGET | REMEDIATION" in table
    assert "OVER_BUDGET" not in table
    assert "BUDGET WARNING" not in table


# =============================================================================
# Section 7: Ticket #1736 Part B — Banned Model Scrub (capability_discovery & peer_reviewer)
# =============================================================================


def test_w7_1736_sanitize_peer_reviewers_alias_and_does_not_mutate_input() -> None:
    assert callable(capability_discovery.sanitize_peer_reviewers_metadata)
    assert (
        capability_discovery.scrub_banned_models_from_peer_reviewers
        is capability_discovery.sanitize_peer_reviewers_metadata
    )

    raw = {
        "max_passes_per_pr": 1,
        "providers": {
            "claude_code": {
                "enabled": False,
                "cli": "claude",
                "default_model": "claude-opus-4-6",
                "effort": "auto",
            },
            "codex": {
                "enabled": False,
                "cli": "codex",
                "default_model": "gpt-5.3-codex",
                "effort": "auto",
            },
        },
        "claude_code": {
            "enabled": False,
            "cli": "claude",
            "default_model": "claude-opus-4-6",
            "effort": "auto",
        },
        "codex": {
            "enabled": False,
            "cli": "codex",
            "default_model": "gpt-5.3-codex",
            "effort": "auto",
        },
    }
    snapshot = copy.deepcopy(raw)
    cleaned = capability_discovery.sanitize_peer_reviewers_metadata(raw)

    assert raw == snapshot, "sanitize_peer_reviewers_metadata must not mutate caller dict"
    assert cleaned is not raw


@pytest.mark.parametrize(
    "banned_model",
    ["claude-opus-4-6", "claude-sonnet-4", "gemini-flash-lite"],
)
def test_w7_1736_sanitize_peer_reviewers_scrubs_disabled_summary_and_bare_maps(
    banned_model: str,
) -> None:
    summary_input = {
        "providers": {
            "claude_code": {"enabled": False, "default_model": banned_model},
            "codex": {"enabled": False, "default_model": "gpt-5.3-codex"},
        },
        "claude_code": {"enabled": False, "default_model": banned_model},
        "codex": {"enabled": False, "default_model": "gpt-5.3-codex"},
    }
    summary_out = capability_discovery.sanitize_peer_reviewers_metadata(summary_input)
    assert summary_out["providers"]["claude_code"]["default_model"] is None
    assert summary_out["providers"]["claude_code"]["default_model_scrubbed"] is True
    assert summary_out["claude_code"]["default_model"] is None
    assert summary_out["claude_code"]["default_model_scrubbed"] is True
    assert summary_out["providers"]["codex"]["default_model"] == "gpt-5.3-codex"
    assert not summary_out["providers"]["codex"].get("default_model_scrubbed")

    bare_input = {
        "claude_code": {"enabled": False, "default_model": banned_model},
        "codex": {"enabled": False, "default_model": "gpt-5.3-codex"},
    }
    bare_out = capability_discovery.sanitize_peer_reviewers_metadata(bare_input)
    assert bare_out["claude_code"]["default_model"] is None
    assert bare_out["claude_code"]["default_model_scrubbed"] is True
    assert bare_out["codex"]["default_model"] == "gpt-5.3-codex"
    assert not bare_out["codex"].get("default_model_scrubbed")


def test_w7_1736_sanitize_peer_reviewers_preserves_enabled_provider() -> None:
    payload = {
        "providers": {
            "claude_code": {"enabled": True, "default_model": "claude-opus-4-6"},
            "codex": {"enabled": False, "default_model": "claude-sonnet-4"},
        },
        "claude_code": {"enabled": True, "default_model": "claude-opus-4-6"},
        "codex": {"enabled": False, "default_model": "claude-sonnet-4"},
    }
    out = capability_discovery.sanitize_peer_reviewers_metadata(payload)
    assert out["providers"]["claude_code"]["default_model"] == "claude-opus-4-6"
    assert not out["providers"]["claude_code"].get("default_model_scrubbed")
    assert out["claude_code"]["default_model"] == "claude-opus-4-6"
    assert not out["claude_code"].get("default_model_scrubbed")
    assert out["providers"]["codex"]["default_model"] is None
    assert out["providers"]["codex"]["default_model_scrubbed"] is True


def test_w7_1736_sanitize_peer_reviewers_respects_unban_and_allow_overrides(tmp_path: Path) -> None:
    payload = {
        "claude_code": {"enabled": False, "default_model": "claude-opus-4-6"},
        "codex": {"enabled": False, "default_model": "claude-sonnet-4"},
    }

    out_unban = capability_discovery.sanitize_peer_reviewers_metadata(
        payload,
        banned_models={
            "universal_substrings": ["claude", "opus", "sonnet"],
            "unban_substrings": ["claude", "opus"],
        },
    )
    assert out_unban["claude_code"]["default_model"] == "claude-opus-4-6"
    assert out_unban["codex"]["default_model"] is None
    assert out_unban["codex"]["default_model_scrubbed"] is True

    out_allow = capability_discovery.sanitize_peer_reviewers_metadata(
        payload,
        banned_models={
            "universal_substrings": ["claude", "opus", "sonnet"],
            "allow_overrides": ["claude-sonnet-4"],
        },
    )
    assert out_allow["claude_code"]["default_model"] is None
    assert out_allow["claude_code"]["default_model_scrubbed"] is True
    assert out_allow["codex"]["default_model"] == "claude-sonnet-4"

    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "banned_models": {
                    "universal_substrings": ["claude", "opus", "sonnet"],
                    "unban_substrings": ["claude", "opus"],
                    "allow_overrides": ["claude-sonnet-4"],
                }
            }
        ),
        encoding="utf-8",
    )
    out_repo = capability_discovery.sanitize_peer_reviewers_metadata(payload, repo_root=tmp_path)
    assert out_repo["claude_code"]["default_model"] == "claude-opus-4-6"
    assert out_repo["codex"]["default_model"] == "claude-sonnet-4"


def test_w7_1736_detect_peer_reviewers_scrubs_disabled_claude_code(
    tmp_path: Path,
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.delenv("FRACTALPUS_CONFIG", raising=False)
    monkeypatch.delenv("FRACTALPUS_USER_CONFIG", raising=False)
    ops_dir = tmp_path / ".ops"
    ops_dir.mkdir(parents=True, exist_ok=True)
    (ops_dir / "fractalpus.json").write_text(
        json.dumps(
            {
                "peer_reviewers": {
                    "claude_code": {
                        "enabled": False,
                        "default_model": "claude-opus-4-6",
                    }
                }
            }
        ),
        encoding="utf-8",
    )

    peer_reviewer = _load_peer_reviewer_module()
    result = peer_reviewer.detect_peer_reviewers(cwd=tmp_path)

    assert result["providers"]["claude_code"]["enabled"] is False
    assert result["providers"]["claude_code"]["default_model"] is None
    assert result["providers"]["claude_code"]["default_model_scrubbed"] is True
    assert result["claude_code"]["default_model"] is None
    assert result["claude_code"]["default_model_scrubbed"] is True


# =============================================================================
# Section 8: Ticket #1737 — v3-status recent_events Parsing of routing_ledger.jsonl
# =============================================================================


def test_w7_1737_normalize_timestamp_priority_order() -> None:
    full = {
        "ts_utc": "2026-12-25T04:00:00Z",
        "timestamp_utc": "2026-12-25T03:00:00Z",
        "timestamp": "2026-12-25T02:00:00Z",
        "ts": "2026-12-25T01:00:00Z",
    }
    assert sr._normalize_timestamp(full) == "2026-12-25T04:00:00Z"

    no_ts_utc = {k: v for k, v in full.items() if k != "ts_utc"}
    assert sr._normalize_timestamp(no_ts_utc) == "2026-12-25T03:00:00Z"

    no_utc_keys = {k: v for k, v in no_ts_utc.items() if k != "timestamp_utc"}
    assert sr._normalize_timestamp(no_utc_keys) == "2026-12-25T02:00:00Z"

    only_ts = {"ts": "2026-12-25T01:00:00Z"}
    assert sr._normalize_timestamp(only_ts) == "2026-12-25T01:00:00Z"


def test_w7_1737_normalize_timestamp_iso_string_and_invalid_fallthrough() -> None:
    rec = {
        "record_type": "jev_gate_call",
        "timestamp": "2026-12-25T06:45:12.123456Z",
        "gate": "pr_gate",
    }
    assert sr._normalize_timestamp(rec) == "2026-12-25T06:45:12.123456Z"
    assert sr._normalize_timestamp({"timestamp": "  2026-12-25T06:45:12Z  "}) == "2026-12-25T06:45:12Z"
    assert sr._normalize_timestamp({"ts": 1735109112}) == "1735109112"
    assert sr._normalize_timestamp({"timestamp": 1735109112.5}) == "1735109112.5"
    assert sr._normalize_timestamp({"ts_utc": 0}) == "0"

    for bad in (None, "", "   \t\n  ", True, False, float("nan"), float("inf"), float("-inf"), [], {}):
        assert sr._normalize_timestamp({"ts_utc": bad}) is None
        assert (
            sr._normalize_timestamp(
                {
                    "ts_utc": bad,
                    "timestamp_utc": bad,
                    "timestamp": "2026-12-25T05:00:00Z",
                    "ts": "2026-12-25T01:00:00Z",
                }
            )
            == "2026-12-25T05:00:00Z"
        )


def test_w7_1737_routing_ledger_jev_gate_call_and_cost_honesty(tmp_path: Path) -> None:
    repo = _make_status_repo(tmp_path)
    _write_routing_ledger(
        repo,
        [
            {
                "record_type": "jev_gate_call",
                "timestamp": "2026-12-25T06:30:00Z",
                "gate": "pr_gate",
                "mode": "live",
                "jev_status": "ok",
                "input_tokens": 1200,
                "latency_ms": 145,
                "estimated_usd_cost": 0.000048,
                "model": "jev-s1",
                "state_digest": "deadbeef12345678",
                "call_id": "12345678-1234-1234-1234-123456789abc",
            }
        ],
    )

    view = sr.read_status(repo)
    assert view["exit_code"] == 0

    events = view["recent_events"]
    assert len(events) == 1
    ev = events[0]
    assert ev["stream"] == "routing_ledger.jsonl"
    assert ev["timestamp"] == "2026-12-25T06:30:00Z"
    assert ev["event"] == "jev_gate_call"
    assert ev["cost_usd"] is None

    summary = ev["summary"]
    assert "gate=pr_gate" in summary
    assert "mode=live" in summary
    assert "jev_status=ok" in summary
    assert "{" not in summary and "}" not in summary
    assert not _UUID_RE.search(summary)

    assert view["cost"]["state"] == "unmeasured"
    assert view["cost"]["total_usd"] is None
    assert view["cost"]["measured_items"] == 0


def test_w7_1737_routing_ledger_effort_route_spool_and_event_type(tmp_path: Path) -> None:
    repo = _make_status_repo(tmp_path)
    _write_routing_ledger(
        repo,
        [
            {
                "record_type": "effort_route",
                "timestamp": "2026-12-25T06:31:00Z",
                "effort": "high",
                "active_gear": "cruise",
                "reason": "core code diff",
                "source": "auto_router",
            },
            {
                "record_type": "spool_filter_prediction",
                "timestamp": "2026-12-25T06:32:00Z",
                "action": "keep",
                "mode": "shadow",
                "source": "spool_filter",
            },
            {
                "event_type": "fallback_telemetry_event",
                "timestamp": "2026-12-25T06:33:00Z",
                "status": "ok",
            },
        ],
    )

    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    by_event = {ev["event"]: ev for ev in view["recent_events"]}

    assert by_event["effort_route"]["timestamp"] == "2026-12-25T06:31:00Z"
    assert "effort=high" in by_event["effort_route"]["summary"]
    assert "active_gear=cruise" in by_event["effort_route"]["summary"]
    assert "source=auto_router" in by_event["effort_route"]["summary"]
    assert "reason=core code diff" in by_event["effort_route"]["summary"]

    assert by_event["spool_filter_prediction"]["timestamp"] == "2026-12-25T06:32:00Z"
    assert "action=keep" in by_event["spool_filter_prediction"]["summary"]
    assert "mode=shadow" in by_event["spool_filter_prediction"]["summary"]
    assert "source=spool_filter" in by_event["spool_filter_prediction"]["summary"]

    assert by_event["fallback_telemetry_event"]["timestamp"] == "2026-12-25T06:33:00Z"
    assert "status=ok" in by_event["fallback_telemetry_event"]["summary"]


def test_w7_1737_recent_events_event_name_priority_and_summary_preservation(tmp_path: Path) -> None:
    repo = _make_status_repo(tmp_path)
    _write_routing_ledger(
        repo,
        [
            {
                "timestamp": "2026-12-25T06:06:00Z",
                "event": "ev_wins",
                "record_type": "rt_loses",
                "event_type": "et_loses",
                "kind": "kind_loses",
                "action": "act_loses",
                "summary": "Explicit summary wins verbatim",
                "message": "ignored",
            },
            {
                "timestamp": "2026-12-25T06:05:00Z",
                "record_type": "rt_wins",
                "event_type": "et_loses",
                "summary": "",
                "message": "Explicit message wins verbatim",
            },
            {
                "timestamp": "2026-12-25T06:04:00Z",
                "event_type": "et_wins",
                "note": "Explicit note wins verbatim",
            },
            {"timestamp": "2026-12-25T06:03:00Z", "kind": "kind_wins", "action": "act_loses"},
            {"timestamp": "2026-12-25T06:02:00Z", "action": "act_wins"},
            {"timestamp": "2026-12-25T06:01:00Z"},
        ],
    )

    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    assert [ev["event"] for ev in view["recent_events"]] == [
        "ev_wins",
        "rt_wins",
        "et_wins",
        "kind_wins",
        "act_wins",
        "event",
    ]
    assert view["recent_events"][0]["summary"] == "Explicit summary wins verbatim"
    assert view["recent_events"][1]["summary"] == "Explicit message wins verbatim"
    assert view["recent_events"][2]["summary"] == "Explicit note wins verbatim"


def test_w7_1737_recent_events_summary_filters_unsafe_and_non_scalar_fields(tmp_path: Path) -> None:
    repo = _make_status_repo(tmp_path)
    _write_routing_ledger(
        repo,
        [
            {
                "timestamp": "2026-12-25T06:20:00Z",
                "record_type": "jev_gate_call",
                "gate": {"nested": "dict_should_be_skipped"},
                "action": ["list", "should", "be", "skipped"],
                "effort": None,
                "active_gear": "   ",
                "mode": "12345678-1234-1234-1234-123456789abc",
                "jev_status": "ok {raw_brace}",
                "source": "gate_cli",
                "reason": "detail " + ("x" * 300),
                "status": "pass",
            },
            {
                "timestamp": "2026-12-25T06:19:00Z",
                "record_type": "custom_ping",
                "gate": {},
                "action": [],
                "reason": None,
            },
        ],
    )

    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    summary = view["recent_events"][0]["summary"]
    assert "dict_should_be_skipped" not in summary
    assert "gate=" not in summary
    assert "action=" not in summary
    assert "mode=" not in summary
    assert not _UUID_RE.search(summary)
    assert "{" not in summary and "}" not in summary
    assert "jev_status=ok raw_brace" in summary
    assert "source=gate_cli" in summary
    assert len(summary) <= 200
    assert summary.endswith("...")

    assert view["recent_events"][1]["event"] == "custom_ping"
    assert view["recent_events"][1]["summary"] == ""


def test_w7_1737_recent_events_newest_first_mixed_keys_and_format_verbose(tmp_path: Path) -> None:
    repo = _make_status_repo(tmp_path)
    _write_routing_ledger(
        repo,
        [
            {"ts": "2026-12-25T01:00:00Z", "record_type": "oldest_ts", "status": "ok"},
            {"ts_utc": "2026-12-25T04:00:00Z", "record_type": "newest_ts_utc", "gate": "pr_gate"},
            {"timestamp": "2026-12-25T02:00:00Z", "record_type": "jev_gate_call", "gate": "plan_gate", "jev_status": "ok"},
            {"timestamp_utc": "2026-12-25T03:00:00Z", "record_type": "effort_route", "effort": "medium"},
        ],
    )

    view = sr.read_status(repo)
    assert view["exit_code"] == 0
    assert [(ev["timestamp"], ev["event"]) for ev in view["recent_events"]] == [
        ("2026-12-25T04:00:00Z", "newest_ts_utc"),
        ("2026-12-25T03:00:00Z", "effort_route"),
        ("2026-12-25T02:00:00Z", "jev_gate_call"),
        ("2026-12-25T01:00:00Z", "oldest_ts"),
    ]

    verbose = sr.format_verbose(view)
    assert "Recent Events:" in verbose
    assert "- event: " not in verbose
    assert "2026-12-25T02:00:00Z jev_gate_call:" in verbose
    assert "gate=plan_gate" in verbose
    assert "2026-12-25T03:00:00Z effort_route:" in verbose
    assert "effort=medium" in verbose


# =============================================================================
# Section 9: Wheel-Isolation (PYTHONPATH="") & AST Hygiene Checks (#1736 + #1737)
# =============================================================================


def test_w7_2c_empty_pythonpath_isolated_imports_and_execution(tmp_path: Path) -> None:
    repo = _make_status_repo(tmp_path)
    _write_routing_ledger(
        repo,
        [
            {
                "record_type": "jev_gate_call",
                "timestamp": "2026-12-25T06:45:00Z",
                "gate": "pr_gate",
                "mode": "dry_run",
                "jev_status": "ok",
                "estimated_usd_cost": 0.0,
            }
        ],
    )

    env = dict(os.environ)
    env["PYTHONPATH"] = ""
    env["PYTHONDONTWRITEBYTECODE"] = "1"
    snippet = (
        "import sys; "
        "from fractalpus import capability_discovery as cd, live_probes as lp, status_reader as sr; "
        "assert callable(cd.sanitize_peer_reviewers_metadata); "
        "assert callable(lp.effective_budget_ms); "
        "view = sr.read_status(sys.argv[1]); "
        "assert view['exit_code'] == 0, view; "
        "ev = view['recent_events'][0]; "
        "assert ev['event'] == 'jev_gate_call', ev; "
        "assert ev['timestamp'] == '2026-12-25T06:45:00Z', ev; "
        "assert view['cost']['state'] == 'unmeasured', view['cost']; "
        "print('ISOLATED_OK')"
    )
    proc = subprocess.run(
        [sys.executable, "-B", "-c", snippet, str(repo)],
        cwd=str(_REPO_ROOT),
        env=env,
        capture_output=True,
        text=True,
        timeout=20,
        check=False,
    )
    assert proc.returncode == 0, f"stdout={proc.stdout!r}\nstderr={proc.stderr!r}"
    assert "ISOLATED_OK" in proc.stdout


def test_w7_2c_ast_no_bare_scripts_imports_or_sys_path_mutations() -> None:
    targets = (
        _REPO_ROOT / "fractalpus" / "live_probes.py",
        _REPO_ROOT / "fractalpus" / "capability_discovery.py",
        _REPO_ROOT / "fractalpus" / "status_reader.py",
        _REPO_ROOT / "scripts" / "peer_reviewer.py",
    )
    bad_imports: list[str] = []
    bad_path_calls: list[str] = []

    for path in targets:
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.ImportFrom) and node.level == 0 and node.module:
                if node.module == "scripts" or node.module.startswith("scripts."):
                    bad_imports.append(f"{path.name}:L{node.lineno}: from {node.module} import ...")
            elif isinstance(node, ast.Import):
                for alias in node.names:
                    if alias.name == "scripts" or alias.name.startswith("scripts."):
                        bad_imports.append(f"{path.name}:L{node.lineno}: import {alias.name}")
            elif isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute):
                if node.func.attr in ("insert", "append"):
                    target = node.func.value
                    if (
                        isinstance(target, ast.Attribute)
                        and target.attr == "path"
                        and isinstance(target.value, ast.Name)
                        and target.value.id == "sys"
                    ):
                        bad_path_calls.append(f"{path.name}:L{node.lineno}: sys.path.{node.func.attr}(...)")

    assert bad_imports == [], f"Forbidden bare scripts imports: {bad_imports}"
    assert bad_path_calls == [], f"Forbidden sys.path mutations: {bad_path_calls}"
