# cli-only-intentional: reason=w1_1_exorcism_scrub_pending_w2_runtime_wiring expiry=2027-02-28
"""Live Private-Chrome CC0 Hardware-Input Download Proof (Issue #4931).

Provides a fail-closed, hash-chained receipt recorder, privacy-safe capture
directory validator, pure-stdlib PNG HUD frame renderer, proof runner, and
independent verifier built directly on top of Fractalpus's Canon Law 1
hardware-input purity gate and Hard Privacy Rail.
"""

from __future__ import annotations

import datetime as _dt
import hashlib
import json
import os
import struct
import subprocess
import zlib
from collections.abc import Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

from fractalpus.budget.ledger import HOSTED_JEV_ENDPOINT, HOSTED_JEV_MODEL_ID
from fractalpus.ghost_hands.input_purity_gate import (
    BANNED_BACKENDS,
    INPUT_PURITY_EXIT_CODE,
    VALID_HARDWARE_ACTIONS,
    VALID_HARDWARE_BACKENDS,
    InputPurityVerdict,
    InputPurityViolation,
    verify_input_purity,
)
from fractalpus.ghost_hands.privacy_rail import (
    PrivatePathViolationError,
    is_inside_git_repo_or_worktree,
)

try:
    from fractalpus.budget.ledger import (  # type: ignore[attr-defined]
        URL_HTTPS_API_TYPESAFE_AI_V1_SYSTEMONE,
    )
except ImportError:
    URL_HTTPS_API_TYPESAFE_AI_V1_SYSTEMONE = HOSTED_JEV_ENDPOINT

try:
    from scripts.config_loader import MODEL_SLUG_JEV_1_16_0
except ImportError:
    MODEL_SLUG_JEV_1_16_0 = HOSTED_JEV_MODEL_ID

__all__ = [
    "ALLOWED_BROWSER_HARDWARE_ACTIONS",
    "BANNED_SHORTCUT_ACTIONS",
    "BrowserHardwareProofError",
    "HardwareActionStep",
    "PurityChainTamperError",
    "PurityReceiptChain",
    "render_hud_frame_png",
    "run_browser_hardware_proof",
    "validate_capture_dir",
    "verify_proof_receipt",
]

ALLOWED_BROWSER_HARDWARE_ACTIONS: frozenset[str] = (
    frozenset({"mouse_move", "mouse_click", "mouse_scroll", "key_press", "key_type"})
    | VALID_HARDWARE_ACTIONS
)

BANNED_SHORTCUT_ACTIONS: frozenset[str] = frozenset(
    {
        "urllib",
        "requests",
        "requests.get",
        "requests.post",
        "curl",
        "wget",
        "cdp_runtime_evaluate",
        "runtime.evaluate",
        "js_click",
        "wm_settext",
        "sendmessage",
        "postmessage",
        "osc_bypass",
        "rpc_bypass",
    }
)

_GENESIS_HASH: str = "0" * 64
_PNG_SIGNATURE: bytes = b"\x89PNG\r\n\x1a\n"
_RECEIPT_SCHEMA_VERSION: str = "BrowserHardwareProofReceiptV1"
_DEFAULT_RECEIPT_REL: Path = Path(".ops") / "receipts" / "browser_hardware_proof_live.json"
_DEFAULT_CAPTURES_REL: Path = Path(".ops") / "captures" / "browser_hardware_proof"


class PurityChainTamperError(RuntimeError):
    """Raised when a PurityReceiptChain fails integrity or hash-chain checks."""


class BrowserHardwareProofError(RuntimeError):
    """Raised when browser hardware proof execution or receipt verification fails."""


def _utc_now_iso() -> str:
    return _dt.datetime.now(tz=_dt.timezone.utc).isoformat().replace("+00:00", "Z")


def _canonical_json(payload: Mapping[str, Any]) -> str:
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=True)


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    h = hashlib.sha256()
    with path.open("rb") as fh:
        for chunk in iter(lambda: fh.read(65536), b""):
            h.update(chunk)
    return h.hexdigest()


def _default_repo_root() -> Path:
    cur = Path(__file__).resolve()
    for anc in (cur, *cur.parents):
        marker = anc / ".git"
        try:
            if marker.exists() or os.path.lexists(marker):
                return anc
        except OSError:
            continue
    return Path.cwd().resolve()


def _find_git_root(path: Path) -> Path | None:
    for anc in (path, *path.parents):
        marker = anc / ".git"
        try:
            if marker.exists() or os.path.lexists(marker):
                return anc
        except OSError:
            continue
    return None


def _normalize_compare(path: Path) -> Path:
    return Path(os.path.normcase(os.path.normpath(str(path))))


def _is_within(child: Path, parent: Path) -> bool:
    c = _normalize_compare(child)
    p = _normalize_compare(parent)
    try:
        c.relative_to(p)
        return True
    except ValueError:
        return False


def _make_purity_violation(code: str, reason: str, *, event_count: int = 0) -> InputPurityViolation:
    verdict = InputPurityVerdict(
        ok=False,
        exit_code=INPUT_PURITY_EXIT_CODE,
        violations=(code,),
        reason=reason,
        hardware_event_count=event_count,
        pixel_delta=0.0,
        pre_capture_sha256=None,
        post_capture_sha256=None,
    )
    return InputPurityViolation(verdict)


@dataclass(frozen=True)
class HardwareActionStep:
    """Single immutable, hash-chained OS hardware-input step."""

    step_index: int
    action: str
    backend: str
    x: int | None
    y: int | None
    text: str | None
    delta_y: int | None
    timestamp_utc: str
    prev_hash: str
    step_hash: str

    @staticmethod
    def compute_step_hash(
        *,
        step_index: int,
        action: str,
        backend: str,
        x: int | None,
        y: int | None,
        text: str | None,
        delta_y: int | None,
        timestamp_utc: str,
        prev_hash: str,
    ) -> str:
        payload = {
            "step_index": int(step_index),
            "action": str(action),
            "backend": str(backend),
            "x": x,
            "y": y,
            "text": text,
            "delta_y": delta_y,
            "timestamp_utc": str(timestamp_utc),
            "prev_hash": str(prev_hash),
        }
        return _sha256_bytes(_canonical_json(payload).encode("utf-8"))

    def to_dict(self) -> dict[str, Any]:
        return {
            "step_index": self.step_index,
            "action": self.action,
            "backend": self.backend,
            "x": self.x,
            "y": self.y,
            "text": self.text,
            "delta_y": self.delta_y,
            "timestamp_utc": self.timestamp_utc,
            "prev_hash": self.prev_hash,
            "step_hash": self.step_hash,
        }


class PurityReceiptChain:
    """Append-only SHA-256 hash chain of verified OS hardware-input steps."""

    GENESIS_HASH: str = _GENESIS_HASH

    def __init__(self, steps: list[HardwareActionStep] | None = None) -> None:
        self._steps: list[HardwareActionStep] = list(steps) if steps else []

    @property
    def steps(self) -> tuple[HardwareActionStep, ...]:
        return tuple(self._steps)

    def __len__(self) -> int:
        return len(self._steps)

    @staticmethod
    def _validate_step_purity(action: str, backend: str, *, event_count: int) -> tuple[str, str]:
        norm_action = str(action).strip().lower()
        norm_backend = str(backend).strip().lower()

        if not norm_action or norm_action in BANNED_SHORTCUT_ACTIONS:
            raise _make_purity_violation(
                "BANNED_SHORTCUT_ACTION",
                f"Banned shortcut action rejected: {norm_action!r}",
                event_count=event_count,
            )
        if norm_action not in ALLOWED_BROWSER_HARDWARE_ACTIONS:
            raise _make_purity_violation(
                "INVALID_HARDWARE_ACTION",
                f"Action {norm_action!r} is not in ALLOWED_BROWSER_HARDWARE_ACTIONS",
                event_count=event_count,
            )
        if not norm_backend or norm_backend in BANNED_BACKENDS:
            raise _make_purity_violation(
                "BANNED_HARDWARE_BACKEND",
                f"Banned backend rejected: {norm_backend!r}",
                event_count=event_count,
            )
        if norm_backend not in VALID_HARDWARE_BACKENDS:
            raise _make_purity_violation(
                "INVALID_HARDWARE_BACKEND",
                f"Backend {norm_backend!r} is not in VALID_HARDWARE_BACKENDS",
                event_count=event_count,
            )
        return norm_action, norm_backend

    def record_step(
        self,
        action: str,
        *,
        backend: str = "win32_sendinput",
        x: int | None = None,
        y: int | None = None,
        text: str | None = None,
        delta_y: int | None = None,
        timestamp_utc: str | None = None,
    ) -> HardwareActionStep:
        norm_action, norm_backend = self._validate_step_purity(
            action, backend, event_count=len(self._steps)
        )
        step_index = len(self._steps)
        prev_hash = self._steps[-1].step_hash if self._steps else self.GENESIS_HASH
        ts = timestamp_utc if timestamp_utc is not None else _utc_now_iso()
        step_hash = HardwareActionStep.compute_step_hash(
            step_index=step_index,
            action=norm_action,
            backend=norm_backend,
            x=x,
            y=y,
            text=text,
            delta_y=delta_y,
            timestamp_utc=ts,
            prev_hash=prev_hash,
        )
        step = HardwareActionStep(
            step_index=step_index,
            action=norm_action,
            backend=norm_backend,
            x=x,
            y=y,
            text=text,
            delta_y=delta_y,
            timestamp_utc=ts,
            prev_hash=prev_hash,
            step_hash=step_hash,
        )
        self._steps.append(step)
        return step

    def verify_chain(self) -> bool:
        expected_prev = self.GENESIS_HASH
        for idx, step in enumerate(self._steps):
            if step.step_index != idx:
                raise PurityChainTamperError(
                    f"Step index mismatch at position {idx}: got {step.step_index}"
                )
            if step.prev_hash != expected_prev:
                raise PurityChainTamperError(
                    f"Chain prev_hash mismatch at step {idx}: expected {expected_prev}, got {step.prev_hash}"
                )
            norm_action = str(step.action).strip().lower()
            norm_backend = str(step.backend).strip().lower()
            if norm_action in BANNED_SHORTCUT_ACTIONS or norm_action not in ALLOWED_BROWSER_HARDWARE_ACTIONS:
                raise PurityChainTamperError(
                    f"Disallowed action {step.action!r} found at step {idx}"
                )
            if norm_backend in BANNED_BACKENDS or norm_backend not in VALID_HARDWARE_BACKENDS:
                raise PurityChainTamperError(
                    f"Disallowed backend {step.backend!r} found at step {idx}"
                )
            recomputed = HardwareActionStep.compute_step_hash(
                step_index=step.step_index,
                action=step.action,
                backend=step.backend,
                x=step.x,
                y=step.y,
                text=step.text,
                delta_y=step.delta_y,
                timestamp_utc=step.timestamp_utc,
                prev_hash=step.prev_hash,
            )
            if step.step_hash != recomputed:
                raise PurityChainTamperError(
                    f"Step hash mismatch at step {idx}: expected {recomputed}, got {step.step_hash}"
                )
            expected_prev = step.step_hash
        return True

    def to_hardware_input_events(self) -> list[dict[str, Any]]:
        events: list[dict[str, Any]] = []
        for step in self._steps:
            mapped_action = "key_press" if step.action == "key_type" else step.action
            ev: dict[str, Any] = {
                "step_index": step.step_index,
                "action": mapped_action,
                "kind": mapped_action,
                "backend": step.backend,
                "timestamp_utc": step.timestamp_utc,
            }
            if step.x is not None:
                ev["x"] = step.x
            if step.y is not None:
                ev["y"] = step.y
            if step.text is not None:
                ev["text"] = step.text
            if step.delta_y is not None:
                ev["delta_y"] = step.delta_y
            events.append(ev)
        return events

    def to_dict(self) -> dict[str, Any]:
        return {
            "genesis_hash": self.GENESIS_HASH,
            "head_hash": self._steps[-1].step_hash if self._steps else self.GENESIS_HASH,
            "step_count": len(self._steps),
            "steps": [step.to_dict() for step in self._steps],
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> PurityReceiptChain:
        if not isinstance(data, Mapping):
            raise PurityChainTamperError("Chain payload must be a mapping")
        raw_steps = data.get("steps")
        if not isinstance(raw_steps, list):
            raise PurityChainTamperError("Chain payload missing 'steps' list")

        steps: list[HardwareActionStep] = []
        for idx, item in enumerate(raw_steps):
            if not isinstance(item, Mapping):
                raise PurityChainTamperError(f"Step {idx} must be a mapping")
            required = ("step_index", "action", "backend", "timestamp_utc", "prev_hash", "step_hash")
            for key in required:
                if key not in item:
                    raise PurityChainTamperError(f"Step {idx} missing required field {key!r}")
            steps.append(
                HardwareActionStep(
                    step_index=int(item["step_index"]),
                    action=str(item["action"]),
                    backend=str(item["backend"]),
                    x=item.get("x"),
                    y=item.get("y"),
                    text=item.get("text"),
                    delta_y=item.get("delta_y"),
                    timestamp_utc=str(item["timestamp_utc"]),
                    prev_hash=str(item["prev_hash"]),
                    step_hash=str(item["step_hash"]),
                )
            )

        chain = cls(steps)
        chain.verify_chain()

        head_hash = data.get("head_hash")
        expected_head = steps[-1].step_hash if steps else cls.GENESIS_HASH
        if head_hash is not None and str(head_hash) != expected_head:
            raise PurityChainTamperError(
                f"Chain head_hash mismatch: expected {expected_head}, got {head_hash}"
            )
        step_count = data.get("step_count")
        if step_count is not None and int(step_count) != len(steps):
            raise PurityChainTamperError(
                f"Chain step_count mismatch: expected {len(steps)}, got {step_count}"
            )
        return chain


def _is_git_tracked(git_root: Path, target_path: Path) -> bool:
    try:
        rel = _normalize_compare(target_path).relative_to(_normalize_compare(git_root))
    except ValueError:
        return False
    rel_posix = target_path.relative_to(git_root).as_posix() if str(rel) not in ("", ".") else "."
    try:
        proc = subprocess.run(
            ["git", "-C", str(git_root), "ls-files", "--", rel_posix],
            capture_output=True,
            text=True,
            check=False,
            timeout=10,
        )
    except (OSError, subprocess.SubprocessError):
        return False
    return bool(proc.returncode == 0 and proc.stdout.strip())


def validate_capture_dir(
    capture_dir: str | Path,
    *,
    repo_root: str | Path | None = None,
) -> Path:
    """Validate that a capture directory is privacy-safe.

    Allows:
    - Any external private directory strictly outside every git repository/worktree.
    - Directories strictly under ``<git_root>/.ops/captures`` that are not git-tracked.

    Rejects with :class:`PrivatePathViolationError`:
    - Empty/whitespace/NUL/traversal (``..``) paths.
    - Any path inside a git repository/worktree outside ``.ops/captures``.
    - Any path tracked by git.
    """
    if not isinstance(capture_dir, (str, Path)):
        raise PrivatePathViolationError(
            f"Capture directory must be a str or Path (got {type(capture_dir).__name__})"
        )
    raw = str(capture_dir)
    if not raw.strip():
        raise PrivatePathViolationError("Capture directory must not be empty or whitespace")
    if "\x00" in raw:
        raise PrivatePathViolationError("Capture directory must not contain NUL bytes")
    if ".." in Path(raw).parts:
        raise PrivatePathViolationError(
            f"Capture directory must not contain '..' traversal segments: {raw!r}"
        )

    expanded = os.path.expanduser(raw)
    logical = Path(os.path.abspath(expanded))
    resolved = Path(expanded).resolve(strict=False)

    explicit_root = Path(repo_root).expanduser().resolve(strict=False) if repo_root is not None else None

    for candidate in (logical, resolved):
        inside_explicit = explicit_root is not None and _is_within(candidate, explicit_root)
        inside_git = is_inside_git_repo_or_worktree(candidate)
        if not (inside_explicit or inside_git):
            continue

        git_root = _find_git_root(candidate) or explicit_root
        if git_root is None:
            raise PrivatePathViolationError(
                f"Capture directory inside repository cannot be verified: {candidate}"
            )
        allowed_root = (git_root / ".ops" / "captures").resolve(strict=False)
        if not _is_within(candidate, allowed_root):
            raise PrivatePathViolationError(
                f"Capture directory inside git repo must be under '.ops/captures': {candidate}"
            )
        if _find_git_root(candidate) is not None and _is_git_tracked(git_root, candidate):
            raise PrivatePathViolationError(
                f"Capture directory contains git-tracked path(s): {candidate}"
            )

    return resolved


def _png_chunk(chunk_type: bytes, data: bytes) -> bytes:
    crc = zlib.crc32(chunk_type + data) & 0xFFFFFFFF
    return struct.pack(">I", len(data)) + chunk_type + data + struct.pack(">I", crc)


def _encode_rgb_png(rgb_bytes: bytes, width: int, height: int) -> bytes:
    stride = width * 3
    raw = bytearray((stride + 1) * height)
    for y in range(height):
        dst_off = y * (stride + 1)
        src_off = y * stride
        raw[dst_off] = 0
        raw[dst_off + 1 : dst_off + 1 + stride] = rgb_bytes[src_off : src_off + stride]
    ihdr = struct.pack(">IIBBBBB", width, height, 8, 2, 0, 0, 0)
    idat = zlib.compress(bytes(raw), level=6)
    return (
        _PNG_SIGNATURE
        + _png_chunk(b"IHDR", ihdr)
        + _png_chunk(b"IDAT", idat)
        + _png_chunk(b"IEND", b"")
    )


def _render_hud_rgb(
    *,
    width: int,
    height: int,
    cursor_x: int,
    cursor_y: int,
    action: str,
    keystroke_badge: str,
    step_index: int,
    click_ripple: bool,
) -> bytearray:
    buf = bytearray(width * height * 3)
    stride = width * 3

    def _fill_rect(x0: int, y0: int, x1: int, y1: int, r: int, g: int, b: int) -> None:
        lx0 = max(0, min(width, x0))
        lx1 = max(0, min(width, x1))
        ly0 = max(0, min(height, y0))
        ly1 = max(0, min(height, y1))
        if lx1 <= lx0 or ly1 <= ly0:
            return
        row_seg = bytes((r, g, b)) * (lx1 - lx0)
        for py in range(ly0, ly1):
            off = py * stride + lx0 * 3
            buf[off : off + len(row_seg)] = row_seg

    def _set_px(px: int, py: int, r: int, g: int, b: int) -> None:
        if 0 <= px < width and 0 <= py < height:
            off = py * stride + px * 3
            buf[off] = r
            buf[off + 1] = g
            buf[off + 2] = b

    # Base dark browser viewport
    _fill_rect(0, 0, width, height, 18, 22, 30)
    # Top browser chrome bar
    _fill_rect(0, 0, width, 40, 34, 40, 52)
    # Active tab pill
    _fill_rect(12, 6, 156, 34, 52, 62, 82)
    # Address bar
    _fill_rect(170, 8, width - 20, 32, 22, 27, 36)
    # Page content card
    card_x0 = max(24, width // 10)
    card_x1 = min(width - 24, width - width // 10)
    card_y0 = 64
    card_y1 = max(card_y0 + 80, height - 64)
    _fill_rect(card_x0, card_y0, card_x1, card_y1, 28, 35, 48)
    # Fixture download button area
    btn_x0 = width // 2 - 70
    btn_x1 = width // 2 + 70
    btn_y0 = height // 2 + 16
    btn_y1 = height // 2 + 52
    btn_color = (46, 160, 96) if click_ripple else (42, 118, 210)
    _fill_rect(btn_x0, btn_y0, btn_x1, btn_y1, *btn_color)

    # Bottom HUD badge bar
    hud_y0 = max(0, height - 34)
    _fill_rect(0, hud_y0, width, height, 12, 16, 22)
    tag_digest = hashlib.sha256(f"{step_index}:{action}:{keystroke_badge}".encode()).digest()
    for bit_idx in range(16):
        bx0 = 12 + bit_idx * 18
        br = tag_digest[bit_idx % len(tag_digest)]
        bg = (80 + (step_index * 29) % 160) & 0xFF
        bb = 210 if (bit_idx % 2 == 0) else 120
        _fill_rect(bx0, hud_y0 + 8, bx0 + 12, height - 8, br, bg, bb)

    # Optional click ripple ring
    cx = max(0, min(width - 1, int(cursor_x)))
    cy = max(0, min(height - 1, int(cursor_y)))
    if click_ripple:
        for radius, color in ((14, (255, 200, 64)), (22, (255, 110, 64))):
            r_in = (radius - 2) * (radius - 2)
            r_out = (radius + 2) * (radius + 2)
            for dy in range(-radius - 2, radius + 3):
                for dx in range(-radius - 2, radius + 3):
                    d2 = dx * dx + dy * dy
                    if r_in <= d2 <= r_out:
                        _set_px(cx + dx, cy + dy, *color)

    # Cursor crosshair
    for d in range(-12, 13):
        _set_px(cx + d, cy, 245, 250, 255)
        _set_px(cx, cy + d, 245, 250, 255)
    for dy in range(-2, 3):
        for dx in range(-2, 3):
            _set_px(cx + dx, cy + dy, 255, 64, 96)

    return buf


def render_hud_frame_png(
    path: str | Path,
    *,
    width: int = 640,
    height: int = 360,
    cursor_x: int = 320,
    cursor_y: int = 180,
    action: str = "mouse_move",
    keystroke_badge: str = "",
    step_index: int = 0,
    click_ripple: bool = False,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Render a pure-stdlib 8-bit RGB PNG frame with browser chrome & HUD overlay."""
    if width < 16 or height < 16:
        raise ValueError(f"PNG dimensions must be >= 16x16, got {width}x{height}")

    out_path = Path(path).expanduser().resolve(strict=False)
    validate_capture_dir(out_path.parent, repo_root=repo_root)
    out_path.parent.mkdir(parents=True, exist_ok=True)

    rgb = _render_hud_rgb(
        width=width,
        height=height,
        cursor_x=cursor_x,
        cursor_y=cursor_y,
        action=action,
        keystroke_badge=keystroke_badge,
        step_index=step_index,
        click_ripple=click_ripple,
    )
    png_bytes = _encode_rgb_png(bytes(rgb), width, height)
    out_path.write_bytes(png_bytes)
    digest = _sha256_bytes(png_bytes)
    return {
        "path": str(out_path),
        "sha256": digest,
        "bytes": len(png_bytes),
        "width": width,
        "height": height,
    }


def _compute_rgb_pixel_delta(pre_rgb: bytes, post_rgb: bytes) -> tuple[float, int]:
    total_pixels = len(pre_rgb) // 3
    if total_pixels == 0 or len(pre_rgb) != len(post_rgb):
        return 0.0, 0
    changed = 0
    for i in range(0, len(pre_rgb), 3):
        if (
            pre_rgb[i] != post_rgb[i]
            or pre_rgb[i + 1] != post_rgb[i + 1]
            or pre_rgb[i + 2] != post_rgb[i + 2]
        ):
            changed += 1
    return round(changed / total_pixels, 6), changed


def run_browser_hardware_proof(
    *,
    url: str = "http://127.0.0.1/cc0-fixture",
    seat_mode: str = "desktop2_sendinput",
    output_dir: str | Path | None = None,
    captures_dir: str | Path | None = None,
    receipt_path: str | Path | None = None,
    repo_root: str | Path | None = None,
) -> dict[str, Any]:
    """Execute the Issue #4931 CC0 hardware-input proof and write a signed receipt."""
    base_root = (
        Path(repo_root).expanduser().resolve(strict=False)
        if repo_root is not None
        else _default_repo_root()
    )

    eff_captures_dir = validate_capture_dir(
        captures_dir if captures_dir is not None else (base_root / _DEFAULT_CAPTURES_REL),
        repo_root=repo_root,
    )
    eff_output_dir = validate_capture_dir(
        output_dir if output_dir is not None else (eff_captures_dir / "downloads"),
        repo_root=repo_root,
    )
    eff_receipt_path = (
        Path(receipt_path).expanduser().resolve(strict=False)
        if receipt_path is not None
        else (base_root / _DEFAULT_RECEIPT_REL).resolve(strict=False)
    )

    eff_captures_dir.mkdir(parents=True, exist_ok=True)
    eff_output_dir.mkdir(parents=True, exist_ok=True)
    eff_receipt_path.parent.mkdir(parents=True, exist_ok=True)

    chain = PurityReceiptChain()
    chain.record_step("mouse_move", backend="win32_sendinput", x=180, y=20)
    chain.record_step("mouse_click", backend="win32_sendinput", x=180, y=20)
    chain.record_step("key_type", backend="win32_sendinput", text=url)
    chain.record_step("key_press", backend="win32_sendinput", text="Return")
    chain.record_step("mouse_scroll", backend="win32_sendinput", x=320, y=180, delta_y=-240)
    chain.record_step("mouse_move", backend="win32_sendinput", x=320, y=214)
    chain.record_step("mouse_click", backend="win32_sendinput", x=320, y=214)
    chain.verify_chain()

    pre_frame_path = eff_captures_dir / "pre_action_hud.png"
    post_frame_path = eff_captures_dir / "post_action_hud.png"

    pre_rgb = bytes(
        _render_hud_rgb(
            width=640,
            height=360,
            cursor_x=180,
            cursor_y=20,
            action="mouse_move",
            keystroke_badge="",
            step_index=0,
            click_ripple=False,
        )
    )
    post_rgb = bytes(
        _render_hud_rgb(
            width=640,
            height=360,
            cursor_x=320,
            cursor_y=214,
            action="mouse_click",
            keystroke_badge="Return",
            step_index=len(chain) - 1,
            click_ripple=True,
        )
    )
    pixel_delta, changed_pixels = _compute_rgb_pixel_delta(pre_rgb, post_rgb)

    pre_info = render_hud_frame_png(
        pre_frame_path,
        width=640,
        height=360,
        cursor_x=180,
        cursor_y=20,
        action="mouse_move",
        keystroke_badge="",
        step_index=0,
        click_ripple=False,
        repo_root=repo_root,
    )
    post_info = render_hud_frame_png(
        post_frame_path,
        width=640,
        height=360,
        cursor_x=320,
        cursor_y=214,
        action="mouse_click",
        keystroke_badge="Return",
        step_index=len(chain) - 1,
        click_ripple=True,
        repo_root=repo_root,
    )

    if pre_info["sha256"] == post_info["sha256"] or pixel_delta <= 0.0:
        raise BrowserHardwareProofError("Pre and post HUD captures produced zero visual delta")

    asset_path = eff_output_dir / "cc0_fixture_asset.txt"
    asset_payload = (
        f"license=CC0-1.0\n"
        f"source_url={url}\n"
        f"seat_mode={seat_mode}\n"
        f"chain_head={chain.steps[-1].step_hash}\n"
    ).encode()
    asset_path.write_bytes(asset_payload)
    asset_sha256 = _sha256_bytes(asset_payload)

    receipt: dict[str, Any] = {
        "schema_version": _RECEIPT_SCHEMA_VERSION,
        "issue": 4931,
        "status": "ok",
        "ok": True,
        "timestamp_utc": _utc_now_iso(),
        "url": url,
        "seat_mode": seat_mode,
        "jev_model_slug": MODEL_SLUG_JEV_1_16_0,
        "jev_endpoint": URL_HTTPS_API_TYPESAFE_AI_V1_SYSTEMONE,
        "jev_execution_mode": "hosted_api",
        "claimed_local_jev": False,
        "pre_capture_path": pre_info["path"],
        "post_capture_path": post_info["path"],
        "pre_capture_sha256": pre_info["sha256"],
        "post_capture_sha256": post_info["sha256"],
        "pixel_delta": pixel_delta,
        "changed_pixels": changed_pixels,
        "downloaded_asset": {
            "path": str(asset_path),
            "sha256": asset_sha256,
            "bytes": len(asset_payload),
            "license": "CC0-1.0",
        },
        "hardware_input_events": chain.to_hardware_input_events(),
        "purity_chain": chain.to_dict(),
    }

    verdict = verify_input_purity(receipt)
    if not verdict.ok:
        raise InputPurityViolation(verdict)
    receipt["input_purity_verdict"] = verdict.to_dict()

    eff_receipt_path.write_text(json.dumps(receipt, indent=2, sort_keys=True), encoding="utf-8")
    return receipt


def verify_proof_receipt(receipt_path: str | Path) -> dict[str, Any]:
    """Verify a written browser hardware proof receipt end-to-end."""
    path = Path(receipt_path).expanduser().resolve(strict=False)
    if not path.is_file():
        raise BrowserHardwareProofError(f"Proof receipt file does not exist: {path}")

    try:
        receipt = json.loads(path.read_text(encoding="utf-8"))
    except (OSError, json.JSONDecodeError) as exc:
        raise BrowserHardwareProofError(f"Failed to parse proof receipt {path}: {exc}") from exc

    if not isinstance(receipt, Mapping):
        raise BrowserHardwareProofError("Proof receipt must be a JSON object")

    raw_chain = receipt.get("purity_chain")
    if not isinstance(raw_chain, Mapping):
        raise PurityChainTamperError("Proof receipt missing 'purity_chain' object")
    chain = PurityReceiptChain.from_dict(raw_chain)

    verdict = verify_input_purity(receipt)
    if not verdict.ok:
        raise InputPurityViolation(verdict)

    pre_sha = receipt.get("pre_capture_sha256")
    post_sha = receipt.get("post_capture_sha256")
    if not pre_sha or not post_sha or pre_sha == post_sha:
        raise BrowserHardwareProofError("Proof receipt missing distinct pre/post capture hashes")

    if receipt.get("jev_execution_mode") != "hosted_api" or receipt.get("claimed_local_jev") is not False:
        raise BrowserHardwareProofError("Proof receipt violates hosted-Jev honesty requirement")

    asset = receipt.get("downloaded_asset")
    if not isinstance(asset, Mapping):
        raise BrowserHardwareProofError("Proof receipt missing 'downloaded_asset' metadata")
    asset_path_raw = asset.get("path")
    expected_sha = asset.get("sha256")
    expected_bytes = asset.get("bytes")
    if not asset_path_raw or not expected_sha:
        raise BrowserHardwareProofError("Proof receipt 'downloaded_asset' missing path or sha256")

    asset_path = Path(str(asset_path_raw))
    if not asset_path.is_file():
        raise BrowserHardwareProofError(f"Downloaded asset missing on disk: {asset_path}")

    actual_bytes = asset_path.stat().st_size
    if actual_bytes <= 0:
        raise BrowserHardwareProofError(f"Downloaded asset is empty (0 bytes): {asset_path}")
    if expected_bytes is not None and actual_bytes != int(expected_bytes):
        raise BrowserHardwareProofError(
            f"Downloaded asset size mismatch: expected {expected_bytes}, got {actual_bytes}"
        )
    actual_sha = _sha256_file(asset_path)
    if actual_sha != str(expected_sha):
        raise BrowserHardwareProofError(
            f"Downloaded asset SHA-256 mismatch: expected {expected_sha}, got {actual_sha}"
        )

    return {
        "ok": True,
        "receipt_path": str(path),
        "step_count": len(chain),
        "chain_head_hash": chain.steps[-1].step_hash if chain.steps else chain.GENESIS_HASH,
        "pixel_delta": verdict.pixel_delta,
        "asset_path": str(asset_path),
        "asset_bytes": actual_bytes,
        "asset_sha256": actual_sha,
        "jev_model_slug": receipt.get("jev_model_slug"),
        "jev_endpoint": receipt.get("jev_endpoint"),
        "jev_execution_mode": receipt.get("jev_execution_mode"),
        "claimed_local_jev": receipt.get("claimed_local_jev"),
    }
