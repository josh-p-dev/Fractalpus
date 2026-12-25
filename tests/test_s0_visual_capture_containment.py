"""S0 visual capture containment, JPEG q80 default, metadata, TTL & FIFO ring-buffer tests."""

from __future__ import annotations

import asyncio
import base64
from datetime import datetime, timedelta, timezone
import hashlib
import json
import os
from pathlib import Path
import struct
import tempfile
import time
import zlib

import pytest

from fractalpus.cul import ab_diff_runner, visual_pr_gate, visual_qa_runner
from fractalpus.cul.ab_diff_runner import (
    TabSnapshot,
    _run_tab_journey,
    compare_tab_snapshots,
    run_ab_diff,
)
from fractalpus.cul.visual_pr_gate import (
    VisualPrGate,
    compute_image_diff_metrics,
    run_cli_auto_pr_visual_reflex,
)
from fractalpus.cul.visual_qa_runner import (
    CAPTURE_META_SCHEMA_VERSION,
    DEFAULT_CAPTURE_CODEC,
    DEFAULT_CAPTURE_QUALITY,
    DEFAULT_CAPTURE_TTL_HOURS,
    DEFAULT_RING_BUFFER_MAX_BYTES,
    CaptureContainmentError,
    enforce_capture_ring_buffer,
    resolve_visual_qa_capture_root,
    run_visual_qa,
    validate_private_capture_path,
    write_capture_metadata,
)


_MINIMAL_JPEG_BYTES = (
    b"\xff\xd8\xff\xe0\x00\x10JFIF\x00\x01\x01\x00\x00\x01\x00\x01\x00\x00"
    b"\xff\xdb\x00C\x00\x08\x06\x06\x07\x06\x05\x08\x07\x07\x07\x09\x09\x08\x0a\x0c"
    b"\x14\x0d\x0c\x0b\x0b\x0c\x19\x12\x13\x0f\x14\x1d\x1a\x1f\x1e\x1d\x1a\x1c"
    b"\x1c\x20\x24\x2e\x27\x20\x22\x2c\x23\x1c\x1c\x28\x37\x29\x2c\x30\x31\x34"
    b"\x34\x34\x1f\x27\x39\x3d\x38\x32\x3c\x2e\x33\x34\x32"
    b"\xff\xc0\x00\x0b\x08\x00\x01\x00\x01\x01\x01\x11\x00"
    b"\xff\xc4\x00\x14\x00\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x09"
    b"\xff\xc4\x00\x14\x10\x01\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00\x00"
    b"\xff\xda\x00\x08\x01\x01\x00\x00?\x00\xd2\xcf\x20\xff\xd9"
)


def _make_png_bytes(
    *,
    size: tuple[int, int] = (64, 64),
    color: tuple[int, int, int] = (32, 64, 128),
    draw_red_box: bool = False,
) -> bytes:
    """Build a valid RGB PNG using only stdlib struct + zlib."""
    w, h = size
    rows: list[bytes] = []
    bg = bytes(color)
    fg = bytes((255, 0, 0))
    for y in range(h):
        row = bytearray([0])  # filter type 0 (None)
        in_y = draw_red_box and (8 <= y < h - 8)
        for x in range(w):
            if in_y and (8 <= x < w - 8):
                row.extend(fg)
            else:
                row.extend(bg)
        rows.append(bytes(row))
    raw = b"".join(rows)

    def _chunk(tag: bytes, data: bytes) -> bytes:
        crc = zlib.crc32(tag + data) & 0xFFFFFFFF
        return struct.pack(">I", len(data)) + tag + data + struct.pack(">I", crc)

    ihdr = struct.pack(">IIBBBBB", w, h, 8, 2, 0, 0, 0)
    return (
        b"\x89PNG\r\n\x1a\n"
        + _chunk(b"IHDR", ihdr)
        + _chunk(b"IDAT", zlib.compress(raw, level=6))
        + _chunk(b"IEND", b"")
    )


def _make_jpeg_bytes(
    *,
    size: tuple[int, int] = (64, 64),
    color: tuple[int, int, int] = (32, 64, 128),
    draw_red_box: bool = False,
    quality: int = 80,
) -> bytes:
    import io

    pil_image = pytest.importorskip("PIL.Image")
    pil_draw = pytest.importorskip("PIL.ImageDraw")
    img = pil_image.new("RGB", size, color)
    if draw_red_box:
        draw = pil_draw.Draw(img)
        draw.rectangle([8, 8, size[0] - 8, size[1] - 8], fill=(255, 0, 0))
    buf = io.BytesIO()
    img.save(buf, format="JPEG", quality=quality)
    return buf.getvalue()


def _make_fake_git_repo(root: Path, *, worktree_file: bool = False) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    if worktree_file:
        (root / ".git").write_text("gitdir: ../real-repo/.git/worktrees/wt\n", encoding="utf-8")
    else:
        (root / ".git").mkdir(exist_ok=True)
    return root


# ---------------------------------------------------------------------------
# 1. Default Capture Root
# ---------------------------------------------------------------------------


def test_default_capture_root_windows(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("FRACTALPUS_VISUAL_QA_CAPTURE_ROOT", raising=False)
    monkeypatch.delenv("FRACTALPUS_OPS_ROOT", raising=False)
    if os.name == "nt" and Path("D:/").exists():
        root = resolve_visual_qa_capture_root()
        assert root == Path("D:/Fractalpus-ops/dogfood/visual_qa").resolve()
        temp_legacy = (Path(tempfile.gettempdir()) / "fractalpus_visual_qa").resolve()
        assert root != temp_legacy
    else:
        pytest.skip("Windows D:/ drive not available in this environment")


def test_default_capture_root_posix_fallback(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    fakehome = tmp_path / "fakehome"
    path_cls = type(tmp_path)
    monkeypatch.delenv("FRACTALPUS_VISUAL_QA_CAPTURE_ROOT", raising=False)
    monkeypatch.delenv("FRACTALPUS_OPS_ROOT", raising=False)
    monkeypatch.setattr(visual_qa_runner, "Path", path_cls)
    monkeypatch.setattr(os, "name", "posix")
    monkeypatch.setattr(path_cls, "home", classmethod(lambda cls: fakehome))

    root = resolve_visual_qa_capture_root()
    expected = (fakehome / ".local" / "share" / "fractalpus-ops" / "dogfood" / "visual_qa").resolve()
    assert root == expected


def test_capture_root_env_overrides_and_rejection(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    ops_dir = tmp_path / "ops"
    custom_dir = tmp_path / "custom"

    monkeypatch.delenv("FRACTALPUS_VISUAL_QA_CAPTURE_ROOT", raising=False)
    monkeypatch.setenv("FRACTALPUS_OPS_ROOT", str(ops_dir))
    assert resolve_visual_qa_capture_root() == (ops_dir / "dogfood" / "visual_qa").resolve()

    monkeypatch.setenv("FRACTALPUS_VISUAL_QA_CAPTURE_ROOT", str(custom_dir))
    assert resolve_visual_qa_capture_root() == custom_dir.resolve()

    fake_repo = _make_fake_git_repo(tmp_path / "repo")
    monkeypatch.setenv("FRACTALPUS_VISUAL_QA_CAPTURE_ROOT", str(fake_repo / "captures"))
    with pytest.raises(CaptureContainmentError):
        resolve_visual_qa_capture_root()

    temp_legacy = Path(tempfile.gettempdir()) / "fractalpus_visual_qa"
    monkeypatch.setenv("FRACTALPUS_VISUAL_QA_CAPTURE_ROOT", str(temp_legacy))
    with pytest.raises(CaptureContainmentError):
        resolve_visual_qa_capture_root()


# ---------------------------------------------------------------------------
# 2. Fail-Closed Containment Across All 3 Modules
# ---------------------------------------------------------------------------


def _build_forbidden_paths(tmp_path: Path) -> list[tuple[str, Path]]:
    real_repo_path = Path(__file__).resolve().parents[1] / "tmp_shot.jpg"
    fake_repo = _make_fake_git_repo(tmp_path / "synthetic_repo")
    fake_worktree = _make_fake_git_repo(tmp_path / "synthetic_wt", worktree_file=True)
    traversal_path = tmp_path / "outside" / ".." / "synthetic_repo" / "escape.jpg"
    temp_legacy_path = Path(tempfile.gettempdir()) / "fractalpus_visual_qa" / "shot.jpg"
    return [
        ("real_repo", real_repo_path),
        ("fake_repo", fake_repo / "shot.jpg"),
        ("fake_worktree", fake_worktree / "shot.jpg"),
        ("dotdot_traversal", traversal_path),
        ("temp_legacy", temp_legacy_path),
    ]


def test_validate_private_capture_path_rejects_forbidden(tmp_path: Path) -> None:
    for label, path in _build_forbidden_paths(tmp_path):
        with pytest.raises(CaptureContainmentError, match="."):
            validate_private_capture_path(path)
        assert label  # keep label used for clarity on failure

    safe = tmp_path / "shot.jpg"
    assert validate_private_capture_path(safe) == safe.resolve()


def test_validate_private_capture_path_rejects_symlink_into_repo(tmp_path: Path) -> None:
    fake_repo = _make_fake_git_repo(tmp_path / "symlink_repo")
    target = fake_repo / "secret.jpg"
    target.write_bytes(b"x")
    link = tmp_path / "escape_link.jpg"
    try:
        link.symlink_to(target)
    except OSError:
        pytest.skip("OS does not permit symlink creation without elevated privileges")

    with pytest.raises(CaptureContainmentError):
        validate_private_capture_path(link)


def test_all_three_modules_enforce_containment(tmp_path: Path) -> None:
    forbidden = _build_forbidden_paths(tmp_path)
    gate = VisualPrGate()

    for _label, bad_path in forbidden:
        with pytest.raises(CaptureContainmentError):
            run_visual_qa(target="http://127.0.0.1:1", out_path=bad_path)

        with pytest.raises(CaptureContainmentError):
            gate.verify_live_dxgi(baseline_png=b"", screenshot_out=bad_path)

        with pytest.raises(CaptureContainmentError):
            run_cli_auto_pr_visual_reflex(
                repo_root=tmp_path / "dummy_repo",
                screenshots_dir=bad_path.parent,
            )

        with pytest.raises(CaptureContainmentError):
            asyncio.run(
                run_ab_diff(
                    "http://127.0.0.1:1",
                    "http://127.0.0.1:2",
                    screenshots_dir=bad_path.parent,
                )
            )


# ---------------------------------------------------------------------------
# 3. JPEG q80 Default + Option B Parity + Sidecar Metadata
# ---------------------------------------------------------------------------


def test_defaults_constants() -> None:
    assert DEFAULT_CAPTURE_CODEC == "jpeg"
    assert DEFAULT_CAPTURE_QUALITY == 80
    assert DEFAULT_RING_BUFFER_MAX_BYTES == 500 * 1024 * 1024
    assert DEFAULT_CAPTURE_TTL_HOURS == 24.0
    assert CAPTURE_META_SCHEMA_VERSION == "1.0"


def test_run_visual_qa_default_jpeg_and_sidecar_metadata(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    private_root = tmp_path / "private_qa"
    monkeypatch.setenv("FRACTALPUS_VISUAL_QA_CAPTURE_ROOT", str(private_root))
    sample_jpg = _MINIMAL_JPEG_BYTES

    captured_kwargs: dict[str, object] = {}

    def fake_capture(url: str, screenshot_file: Path, **kwargs: object) -> dict[str, object]:
        captured_kwargs["url"] = url
        captured_kwargs["suffix"] = screenshot_file.suffix
        captured_kwargs.update(kwargs)
        assert kwargs.get("codec") == "jpeg"
        assert kwargs.get("quality") == 80
        assert screenshot_file.suffix == ".jpg"
        screenshot_file.parent.mkdir(parents=True, exist_ok=True)
        screenshot_file.write_bytes(sample_jpg)
        return (
            str(screenshot_file),
            hashlib.sha256(sample_jpg).hexdigest(),
            {
                "viewport": {"width": 1280, "height": 720},
                "document_scroll": {"width": 1280, "height": 720},
                "defects": [],
                "elements": [],
            },
        )

    monkeypatch.setattr(visual_qa_runner, "_capture_with_playwright", fake_capture)

    result = run_visual_qa(target="http://127.0.0.1:8080/app", out_path=None)
    assert result["screenshot_codec"] == "jpeg"

    jpg_files = list(private_root.glob("*.jpg"))
    assert len(jpg_files) == 1
    jpg_file = jpg_files[0]
    assert len(jpg_file.stem) == 12
    assert jpg_file.read_bytes() == sample_jpg

    meta_file = jpg_file.with_name(f"{jpg_file.name}.meta.json")
    assert meta_file.is_file()
    meta = json.loads(meta_file.read_text(encoding="utf-8"))
    assert meta["schema_version"] == CAPTURE_META_SCHEMA_VERSION
    assert meta["created_utc"]
    assert meta["expires_utc"]
    assert meta["ttl_hours"] == 24.0
    assert meta["codec"] == "jpeg"
    assert meta["quality"] == 80
    assert meta["max_ring_buffer_bytes"] == 500 * 1024 * 1024
    assert meta["size_bytes"] == len(sample_jpg)
    assert meta["sha256"] == hashlib.sha256(sample_jpg).hexdigest()
    assert Path(meta["capture_root"]).resolve() == private_root.resolve()


def test_run_visual_qa_explicit_jpg_not_overwritten_with_json(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
) -> None:
    sample_jpg = _MINIMAL_JPEG_BYTES
    out_file = tmp_path / "shot.jpg"

    def fake_capture(url: str, screenshot_file: Path, **kwargs: object) -> dict[str, object]:
        assert kwargs.get("codec") == "jpeg"
        assert kwargs.get("quality") == 80
        screenshot_file.write_bytes(sample_jpg)
        return (
            str(screenshot_file),
            hashlib.sha256(sample_jpg).hexdigest(),
            {
                "viewport": {"width": 1280, "height": 720},
                "document_scroll": {"width": 1280, "height": 720},
                "defects": [],
                "elements": [],
            },
        )

    monkeypatch.setattr(visual_qa_runner, "_capture_with_playwright", fake_capture)
    run_visual_qa(target="http://127.0.0.1:8080/app", out_path=out_file)

    assert out_file.read_bytes() == sample_jpg
    assert out_file.read_bytes().startswith(b"\xff\xd8\xff")


def test_visual_pr_gate_jpeg_pair_parity() -> None:
    pytest.importorskip("PIL")
    base_jpg = _make_jpeg_bytes()
    mutated_jpg = _make_jpeg_bytes(draw_red_box=True)

    gate = VisualPrGate()
    pass_res = gate.verify_pair(base_jpg, base_jpg)
    assert pass_res.verdict == "PASS"

    fail_res = gate.verify_pair(base_jpg, mutated_jpg)
    assert fail_res.verdict == "FAIL" or fail_res.mutated_tile_count > 0

    same_metrics = compute_image_diff_metrics(base_jpg, base_jpg)
    diff_metrics = compute_image_diff_metrics(base_jpg, mutated_jpg)
    assert same_metrics["mutated_tiles_count"] == 0
    assert diff_metrics["mutated_tiles_count"] > 0


def test_ab_diff_runner_default_jpeg_q80_and_sidecars(tmp_path: Path) -> None:
    base_png = _make_png_bytes()
    mutated_png = _make_png_bytes(draw_red_box=True)
    b64_base = base64.b64encode(_MINIMAL_JPEG_BYTES).decode("ascii")

    sent_cdp: list[tuple[str, dict[str, object] | None]] = []

    class _FakeManager:
        async def send_command(
            self,
            session_id: str,
            method: str,
            params: dict[str, object] | None = None,
            *,
            timeout: float | None = None,
        ) -> dict[str, object]:
            sent_cdp.append((method, params))
            if method == "Page.captureScreenshot":
                return {"result": {"data": b64_base}}
            if method == "Runtime.evaluate":
                return {"result": {"result": {"value": {"innerText": "ok", "domHash": "abc"}}}}
            return {"result": {}}

    asyncio.run(
        _run_tab_journey(
            _FakeManager(),
            "fake-session",
            "http://127.0.0.1:8080",
            "baseline",
            [],
            timeout=5.0,
            browser_pid=None,
            initial_hwnd=None,
        )
    )
    cap_calls = [params for method, params in sent_cdp if method == "Page.captureScreenshot"]
    assert cap_calls, "Expected Page.captureScreenshot CDP call"
    assert cap_calls[0] == {"format": "jpeg", "quality": 80}

    shots_dir = tmp_path / "ab_shots"

    async def _fake_runner(
        baseline_url: str,
        candidate_url: str,
        journey: object,
        *,
        headless: bool = True,
        timeout: float = 15.0,
    ) -> tuple[TabSnapshot, TabSnapshot]:
        return (
            TabSnapshot(
                url=baseline_url,
                role="baseline",
                screenshot_bytes=len(_MINIMAL_JPEG_BYTES),
                screenshot_png_bytes=_MINIMAL_JPEG_BYTES,
            ),
            TabSnapshot(
                url=candidate_url,
                role="candidate",
                screenshot_bytes=len(_MINIMAL_JPEG_BYTES),
                screenshot_png_bytes=_MINIMAL_JPEG_BYTES,
            ),
        )

    diff_result = asyncio.run(
        run_ab_diff(
            "http://127.0.0.1:1",
            "http://127.0.0.1:2",
            screenshots_dir=shots_dir,
            runner=_fake_runner,
        )
    )
    assert diff_result is not None
    assert (shots_dir / "baseline.jpg").is_file()
    assert (shots_dir / "candidate.jpg").is_file()
    assert (shots_dir / "baseline.jpg.meta.json").is_file()
    assert (shots_dir / "candidate.jpg.meta.json").is_file()

    same_snap = compare_tab_snapshots(
        TabSnapshot(
            url="http://127.0.0.1:1",
            role="baseline",
            screenshot_bytes=len(base_png),
            screenshot_png_bytes=base_png,
        ),
        TabSnapshot(
            url="http://127.0.0.1:2",
            role="candidate",
            screenshot_bytes=len(base_png),
            screenshot_png_bytes=base_png,
        ),
    )
    diff_snap = compare_tab_snapshots(
        TabSnapshot(
            url="http://127.0.0.1:1",
            role="baseline",
            screenshot_bytes=len(base_png),
            screenshot_png_bytes=base_png,
        ),
        TabSnapshot(
            url="http://127.0.0.1:2",
            role="candidate",
            screenshot_bytes=len(mutated_png),
            screenshot_png_bytes=mutated_png,
        ),
    )
    assert same_snap.checks["screenshot"]["diff_metrics"]["exact_match"] is True
    assert same_snap.checks["screenshot"]["diff_metrics"]["mean_abs_diff"] == 0.0
    assert diff_snap.checks["screenshot"]["diff_metrics"]["exact_match"] is False
    assert diff_snap.checks["screenshot"]["diff_metrics"]["mean_abs_diff"] > 0.0
    assert diff_snap.checks["screenshot"]["diff_metrics"]["mutated_tiles_count"] > 0


# ---------------------------------------------------------------------------
# 4. 24h TTL Expiration & Ring-Buffer FIFO Eviction
# ---------------------------------------------------------------------------


def test_ring_buffer_ttl_and_fifo_eviction(tmp_path: Path) -> None:
    capture_root = tmp_path / "ring_qa"
    capture_root.mkdir(parents=True, exist_ok=True)
    now_ts = time.time()
    now_dt = datetime.fromtimestamp(now_ts, tz=timezone.utc)

    # Non-capture files that must never be deleted
    keep_txt = capture_root / "keep.txt"
    keep_txt.write_text("keep me", encoding="utf-8")
    report_json = capture_root / "report.json"
    report_json.write_text('{"ok": true}', encoding="utf-8")

    # Outside file pointed to by symlink inside capture_root
    outside_target = tmp_path / "outside_precious.jpg"
    outside_target.write_bytes(b"precious" * 20)
    symlink_in_root = capture_root / "000000000000.jpg"
    symlink_created = False
    try:
        symlink_in_root.symlink_to(outside_target)
        symlink_created = True
    except OSError:
        pass

    # Expired capture (>24h via expires_utc and old mtime)
    expired_jpg = capture_root / "111111111111.jpg"
    expired_jpg.write_bytes(b"e" * 100)
    expired_meta, _expired_meta_dict = write_capture_metadata(
        expired_jpg,
        capture_root=capture_root,
        codec="jpeg",
        quality=80,
        ttl_hours=24.0,
        max_ring_buffer_bytes=250,
    )
    old_dt = now_dt - timedelta(hours=30)
    old_exp = now_dt - timedelta(hours=6)
    expired_meta_data = json.loads(expired_meta.read_text(encoding="utf-8"))
    expired_meta_data["created_utc"] = old_dt.isoformat()
    expired_meta_data["expires_utc"] = old_exp.isoformat()
    expired_meta.write_text(json.dumps(expired_meta_data), encoding="utf-8")
    os.utime(expired_jpg, (old_dt.timestamp(), old_dt.timestamp()))

    # Oldest valid capture (should be evicted FIFO to satisfy max_bytes=250)
    oldest_jpg = capture_root / "222222222222.jpg"
    oldest_jpg.write_bytes(b"o" * 150)
    write_capture_metadata(
        oldest_jpg,
        capture_root=capture_root,
        codec="jpeg",
        quality=80,
        ttl_hours=24.0,
        max_ring_buffer_bytes=250,
    )
    t_oldest = now_ts - 3600
    os.utime(oldest_jpg, (t_oldest, t_oldest))

    # Newest valid capture (fits inside max_bytes, should survive)
    newest_jpg = capture_root / "333333333333.jpg"
    newest_jpg.write_bytes(b"n" * 150)
    newest_meta, _newest_meta_dict = write_capture_metadata(
        newest_jpg,
        capture_root=capture_root,
        codec="jpeg",
        quality=80,
        ttl_hours=24.0,
        max_ring_buffer_bytes=1024,
    )
    t_newest = now_ts - 60
    os.utime(newest_jpg, (t_newest, t_newest))

    max_bytes = newest_jpg.stat().st_size + newest_meta.stat().st_size + 10
    enforce_capture_ring_buffer(
        capture_root,
        max_bytes=max_bytes,
        ttl_hours=24.0,
        now_ts=now_ts,
    )

    assert not expired_jpg.exists()
    assert not expired_meta.exists()
    assert not oldest_jpg.exists()
    assert not oldest_jpg.with_name(f"{oldest_jpg.name}.meta.json").exists()
    assert newest_jpg.exists()
    assert keep_txt.exists()
    assert report_json.exists()
    if symlink_created:
        assert outside_target.exists()
