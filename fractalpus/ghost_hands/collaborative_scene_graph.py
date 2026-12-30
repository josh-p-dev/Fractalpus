from __future__ import annotations

import hashlib
import json
import os
import re
import tempfile
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta, timezone
from pathlib import Path
from typing import Any

CANONICAL_SCENE_LAYERS: tuple[str, ...] = (
    "geometry",
    "materials",
    "lighting",
    "camera",
)


class CollaborativeSceneError(RuntimeError):
    """Base error for collaborative scene assembly operations."""


class LayerLockConflictError(CollaborativeSceneError):
    """Raised when a layer lease is already held by another seat/owner or overlaps."""


class SceneHandoffIntegrityError(CollaborativeSceneError):
    """Raised when a scene handoff receipt fails cryptographic or structural verification."""


class CanonLawViolationError(CollaborativeSceneError):
    """Raised when an action violates Canon Law 1 hardware input purity."""


_FORBIDDEN_HOLLOWING_PATTERNS: tuple[tuple[str, re.Pattern[str]], ...] = (
    ("blender --background", re.compile(r"blender\s+--background", re.IGNORECASE)),
    ("--background --python", re.compile(r"--background\s+--python", re.IGNORECASE)),
    ("bpy", re.compile(r"\bbpy\b", re.IGNORECASE)),
    ("import bpy", re.compile(r"import\s+bpy\b", re.IGNORECASE)),
    ("fluidsynth", re.compile(r"\bfluidsynth\b", re.IGNORECASE)),
    ("reaper -renderproject", re.compile(r"reaper\s+-renderproject", re.IGNORECASE)),
    ("wm_settext", re.compile(r"\bwm_settext\b", re.IGNORECASE)),
    ("tkinter", re.compile(r"\btkinter\b", re.IGNORECASE)),
    ("runtime.evaluate", re.compile(r"runtime\.evaluate", re.IGNORECASE)),
    ("urllib.request", re.compile(r"urllib\.request", re.IGNORECASE)),
    ("curl", re.compile(r"\bcurl\b", re.IGNORECASE)),
    ("requests.get", re.compile(r"requests\.get", re.IGNORECASE)),
    ("requests.post", re.compile(r"requests\.post", re.IGNORECASE)),
    ("osc_bypass", re.compile(r"osc_bypass", re.IGNORECASE)),
    ("rpc_bypass", re.compile(r"rpc_bypass", re.IGNORECASE)),
    ("headless_render", re.compile(r"headless_render", re.IGNORECASE)),
    ("cdp_bypass", re.compile(r"cdp_bypass", re.IGNORECASE)),
)


def _iter_action_strings(value: Any) -> list[str]:
    """Recursively collect string fragments from an action specification."""
    if value is None:
        return []
    if isinstance(value, str):
        return [value]
    if isinstance(value, Mapping):
        collected: list[str] = []
        for k, v in value.items():
            collected.extend(_iter_action_strings(k))
            collected.extend(_iter_action_strings(v))
        return collected
    if isinstance(value, Sequence) and not isinstance(value, (bytes, bytearray)):
        collected = []
        for item in value:
            collected.extend(_iter_action_strings(item))
        return collected
    return [str(value)]


def validate_hardware_input_purity(
    action_spec: str | Mapping[str, Any] | Sequence[Any],
) -> None:
    """Validate that an action specification obeys Canon Law 1 hardware input purity.

    Raises CanonLawViolationError if any headless, scripting-bypass, or hollowing
    shortcut is detected.
    """
    for fragment in _iter_action_strings(action_spec):
        for label, pattern in _FORBIDDEN_HOLLOWING_PATTERNS:
            if pattern.search(fragment):
                raise CanonLawViolationError(
                    f"Canon Law 1 violation: forbidden hollowing shortcut '{label}' "
                    f"detected in action spec: {fragment!r}"
                )


def _utc_now() -> datetime:
    return datetime.now(timezone.utc)


def _format_utc(dt: datetime) -> str:
    return dt.astimezone(timezone.utc).isoformat()


def _parse_utc(ts: str) -> datetime:
    dt = datetime.fromisoformat(ts)
    if dt.tzinfo is None:
        return dt.replace(tzinfo=timezone.utc)
    return dt.astimezone(timezone.utc)


def _normalize_layer(layer: str) -> str:
    normalized = layer.strip().replace("\\", "/")
    while "//" in normalized:
        normalized = normalized.replace("//", "/")
    normalized = normalized.strip("/")
    if not normalized:
        raise CollaborativeSceneError("Layer name must be a non-empty string.")
    return normalized


def _layers_overlap(layer_a: str, layer_b: str) -> bool:
    if layer_a == layer_b:
        return True
    return layer_a.startswith(f"{layer_b}/") or layer_b.startswith(f"{layer_a}/")


def _safe_slug(name: str) -> str:
    cleaned = re.sub(r"[^A-Za-z0-9._-]+", "_", name.strip()).strip("._")
    return cleaned or "scene"


def _canonical_json_bytes(payload: Any) -> bytes:
    return json.dumps(
        payload,
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=True,
    ).encode("utf-8")


def _sha256_bytes(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _sha256_file(path: Path) -> str:
    digest = hashlib.sha256()
    with path.open("rb") as handle:
        while True:
            chunk = handle.read(65536)
            if not chunk:
                break
            digest.update(chunk)
    return digest.hexdigest()


def _atomic_write_json(target_path: Path, payload: Mapping[str, Any]) -> None:
    target_path.parent.mkdir(parents=True, exist_ok=True)
    serialized = json.dumps(payload, indent=2, sort_keys=True, ensure_ascii=True)
    tmp_path: Path | None = None
    try:
        with tempfile.NamedTemporaryFile(
            mode="w",
            encoding="utf-8",
            dir=target_path.parent,
            prefix=f".{target_path.name}.",
            suffix=".tmp",
            delete=False,
        ) as tmp_file:
            tmp_path = Path(tmp_file.name)
            tmp_file.write(serialized)
            tmp_file.flush()
            os.fsync(tmp_file.fileno())
        os.replace(tmp_path, target_path)
    except Exception:
        if tmp_path is not None and tmp_path.exists():
            try:
                tmp_path.unlink()
            except OSError:
                pass
        raise


def _compute_layer_manifest_sha256(
    layer: str,
    asset_digests: Mapping[str, str],
) -> str:
    payload = {
        "layer": layer,
        "asset_digests": {k: asset_digests[k] for k in sorted(asset_digests)},
    }
    return _sha256_bytes(_canonical_json_bytes(payload))


def _compute_scene_manifest_sha256(
    scene_id: str,
    contributions: Mapping[str, SceneLayerContribution],
) -> str:
    payload = {
        "scene_id": scene_id,
        "layers": [
            {
                "layer": layer,
                "manifest_sha256": contributions[layer].manifest_sha256,
            }
            for layer in sorted(contributions)
        ],
    }
    return _sha256_bytes(_canonical_json_bytes(payload))


def _compute_receipt_sha256(receipt_body: Mapping[str, Any]) -> str:
    body = {k: v for k, v in receipt_body.items() if k != "receipt_sha256"}
    return _sha256_bytes(_canonical_json_bytes(body))


@dataclass(frozen=True)
class LayerLease:
    layer: str
    seat_id: str
    owner_id: str
    acquired_utc: str
    expires_utc: str
    asset_manifest_sha256: str
    lease_id: str
    version: int = 1

    def is_expired(self, now: datetime | None = None) -> bool:
        check_time = now or _utc_now()
        return _parse_utc(self.expires_utc) <= check_time

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "seat_id": self.seat_id,
            "owner_id": self.owner_id,
            "acquired_utc": self.acquired_utc,
            "expires_utc": self.expires_utc,
            "asset_manifest_sha256": self.asset_manifest_sha256,
            "lease_id": self.lease_id,
            "version": self.version,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> LayerLease:
        return cls(
            layer=str(data["layer"]),
            seat_id=str(data["seat_id"]),
            owner_id=str(data["owner_id"]),
            acquired_utc=str(data["acquired_utc"]),
            expires_utc=str(data["expires_utc"]),
            asset_manifest_sha256=str(data.get("asset_manifest_sha256", "")),
            lease_id=str(data["lease_id"]),
            version=int(data.get("version", 1)),
        )


@dataclass(frozen=True)
class SceneLayerContribution:
    layer: str
    seat_id: str
    owner_id: str
    asset_paths: tuple[str, ...]
    asset_digests: dict[str, str]
    manifest_sha256: str
    hardware_actions: tuple[Any, ...]
    recorded_utc: str
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "layer": self.layer,
            "seat_id": self.seat_id,
            "owner_id": self.owner_id,
            "asset_paths": list(self.asset_paths),
            "asset_digests": dict(self.asset_digests),
            "manifest_sha256": self.manifest_sha256,
            "hardware_actions": list(self.hardware_actions),
            "recorded_utc": self.recorded_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SceneLayerContribution:
        return cls(
            layer=str(data["layer"]),
            seat_id=str(data["seat_id"]),
            owner_id=str(data["owner_id"]),
            asset_paths=tuple(str(p) for p in data.get("asset_paths", ())),
            asset_digests={
                str(k): str(v) for k, v in dict(data.get("asset_digests", {})).items()
            },
            manifest_sha256=str(data["manifest_sha256"]),
            hardware_actions=tuple(data.get("hardware_actions", ())),
            recorded_utc=str(data["recorded_utc"]),
            metadata=dict(data.get("metadata", {})),
        )


@dataclass(frozen=True)
class SceneHandoffReceipt:
    scene_id: str
    version: int
    created_utc: str
    contributions: dict[str, SceneLayerContribution]
    active_leases: dict[str, LayerLease]
    scene_manifest_sha256: str
    receipt_sha256: str
    previous_receipt_sha256: str | None = None

    def to_dict(self) -> dict[str, Any]:
        return {
            "scene_id": self.scene_id,
            "version": self.version,
            "created_utc": self.created_utc,
            "contributions": {
                layer: contrib.to_dict()
                for layer, contrib in sorted(self.contributions.items())
            },
            "active_leases": {
                layer: lease.to_dict()
                for layer, lease in sorted(self.active_leases.items())
            },
            "scene_manifest_sha256": self.scene_manifest_sha256,
            "receipt_sha256": self.receipt_sha256,
            "previous_receipt_sha256": self.previous_receipt_sha256,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> SceneHandoffReceipt:
        raw_contribs = data.get("contributions", {})
        raw_leases = data.get("active_leases", {})
        if not isinstance(raw_contribs, Mapping) or not isinstance(raw_leases, Mapping):
            raise SceneHandoffIntegrityError(
                "Receipt contributions and active_leases must be mappings."
            )
        prev = data.get("previous_receipt_sha256")
        return cls(
            scene_id=str(data["scene_id"]),
            version=int(data["version"]),
            created_utc=str(data["created_utc"]),
            contributions={
                str(layer): SceneLayerContribution.from_dict(contrib)
                for layer, contrib in raw_contribs.items()
            },
            active_leases={
                str(layer): LayerLease.from_dict(lease)
                for layer, lease in raw_leases.items()
            },
            scene_manifest_sha256=str(data["scene_manifest_sha256"]),
            receipt_sha256=str(data["receipt_sha256"]),
            previous_receipt_sha256=None if prev is None else str(prev),
        )


class CollaborativeSceneGraph:
    """File-backed collaborative scene assembly coordinator with disjoint layer leases."""

    def __init__(self, scene_id: str, state_dir: Path | str) -> None:
        if not scene_id or not scene_id.strip():
            raise CollaborativeSceneError("scene_id must be a non-empty string.")
        self.scene_id = scene_id.strip()
        self.state_dir = Path(state_dir)
        self.state_dir.mkdir(parents=True, exist_ok=True)
        self._state_path = self.state_dir / f"{_safe_slug(self.scene_id)}.scene_state.json"

        self._version: int = 0
        self._last_receipt_sha256: str | None = None
        self._leases: dict[str, LayerLease] = {}
        self._contributions: dict[str, SceneLayerContribution] = {}

        if self._state_path.exists():
            self._load_state()
        else:
            self._save_state()

    def _load_state(self) -> None:
        if not self._state_path.exists():
            return
        raw = json.loads(self._state_path.read_text(encoding="utf-8"))
        self._version = int(raw.get("version", 0))
        prev = raw.get("last_receipt_sha256")
        self._last_receipt_sha256 = None if prev is None else str(prev)
        self._leases = {
            str(layer): LayerLease.from_dict(lease_data)
            for layer, lease_data in raw.get("leases", {}).items()
        }
        self._contributions = {
            str(layer): SceneLayerContribution.from_dict(contrib_data)
            for layer, contrib_data in raw.get("contributions", {}).items()
        }

    def _save_state(self) -> None:
        payload = {
            "scene_id": self.scene_id,
            "version": self._version,
            "last_receipt_sha256": self._last_receipt_sha256,
            "leases": {
                layer: lease.to_dict()
                for layer, lease in sorted(self._leases.items())
            },
            "contributions": {
                layer: contrib.to_dict()
                for layer, contrib in sorted(self._contributions.items())
            },
        }
        _atomic_write_json(self._state_path, payload)

    def _prune_expired_leases(self, now: datetime | None = None) -> bool:
        check_time = now or _utc_now()
        expired = [
            layer
            for layer, lease in self._leases.items()
            if lease.is_expired(check_time)
        ]
        for layer in expired:
            del self._leases[layer]
        return bool(expired)

    def acquire_layer_lock(
        self,
        layer: str,
        seat_id: str,
        owner_id: str,
        *,
        asset_manifest_sha256: str = "",
        ttl_seconds: float = 300.0,
    ) -> LayerLease:
        if ttl_seconds <= 0:
            raise CollaborativeSceneError("ttl_seconds must be positive.")
        norm_layer = _normalize_layer(layer)
        self._load_state()
        now = _utc_now()
        self._prune_expired_leases(now)

        for existing_layer, existing_lease in self._leases.items():
            if not _layers_overlap(norm_layer, existing_layer):
                continue
            same_owner = (
                existing_lease.seat_id == seat_id
                and existing_lease.owner_id == owner_id
            )
            if existing_layer == norm_layer and same_owner:
                renewed = LayerLease(
                    layer=norm_layer,
                    seat_id=seat_id,
                    owner_id=owner_id,
                    acquired_utc=_format_utc(now),
                    expires_utc=_format_utc(now + timedelta(seconds=ttl_seconds)),
                    asset_manifest_sha256=(
                        asset_manifest_sha256
                        if asset_manifest_sha256
                        else existing_lease.asset_manifest_sha256
                    ),
                    lease_id=existing_lease.lease_id,
                    version=existing_lease.version + 1,
                )
                self._leases[norm_layer] = renewed
                self._save_state()
                return renewed

            if not same_owner:
                raise LayerLockConflictError(
                    f"Layer '{norm_layer}' conflicts with active lease on "
                    f"'{existing_layer}' held by seat='{existing_lease.seat_id}', "
                    f"owner='{existing_lease.owner_id}'."
                )

        lease = LayerLease(
            layer=norm_layer,
            seat_id=seat_id,
            owner_id=owner_id,
            acquired_utc=_format_utc(now),
            expires_utc=_format_utc(now + timedelta(seconds=ttl_seconds)),
            asset_manifest_sha256=asset_manifest_sha256,
            lease_id=uuid.uuid4().hex,
            version=1,
        )
        self._leases[norm_layer] = lease
        self._save_state()
        return lease

    def renew_layer_lock(
        self,
        layer: str,
        seat_id: str,
        owner_id: str,
        *,
        ttl_seconds: float = 300.0,
        asset_manifest_sha256: str | None = None,
    ) -> LayerLease:
        if ttl_seconds <= 0:
            raise CollaborativeSceneError("ttl_seconds must be positive.")
        norm_layer = _normalize_layer(layer)
        self._load_state()
        now = _utc_now()
        self._prune_expired_leases(now)

        existing = self._leases.get(norm_layer)
        if existing is None:
            raise LayerLockConflictError(
                f"Cannot renew lease on '{norm_layer}': no active lease exists."
            )
        if existing.seat_id != seat_id or existing.owner_id != owner_id:
            raise LayerLockConflictError(
                f"Cannot renew lease on '{norm_layer}': held by "
                f"seat='{existing.seat_id}', owner='{existing.owner_id}'."
            )

        renewed = LayerLease(
            layer=norm_layer,
            seat_id=seat_id,
            owner_id=owner_id,
            acquired_utc=existing.acquired_utc,
            expires_utc=_format_utc(now + timedelta(seconds=ttl_seconds)),
            asset_manifest_sha256=(
                existing.asset_manifest_sha256
                if asset_manifest_sha256 is None
                else asset_manifest_sha256
            ),
            lease_id=existing.lease_id,
            version=existing.version + 1,
        )
        self._leases[norm_layer] = renewed
        self._save_state()
        return renewed

    def release_layer_lock(self, layer: str, seat_id: str, owner_id: str) -> bool:
        norm_layer = _normalize_layer(layer)
        self._load_state()
        now = _utc_now()
        pruned = self._prune_expired_leases(now)

        existing = self._leases.get(norm_layer)
        if existing is None:
            if pruned:
                self._save_state()
            return False
        if existing.seat_id != seat_id or existing.owner_id != owner_id:
            raise LayerLockConflictError(
                f"Cannot release lease on '{norm_layer}': held by "
                f"seat='{existing.seat_id}', owner='{existing.owner_id}'."
            )

        del self._leases[norm_layer]
        self._save_state()
        return True

    def list_active_leases(self) -> dict[str, LayerLease]:
        self._load_state()
        if self._prune_expired_leases():
            self._save_state()
        return dict(self._leases)

    def verify_disjoint_ownership(self) -> bool:
        active = self.list_active_leases()
        layers = list(active.keys())
        for idx, layer_a in enumerate(layers):
            lease_a = active[layer_a]
            for layer_b in layers[idx + 1 :]:
                lease_b = active[layer_b]
                if _layers_overlap(layer_a, layer_b) and (
                    lease_a.seat_id != lease_b.seat_id
                    or lease_a.owner_id != lease_b.owner_id
                ):
                    return False
        return True

    def record_layer_contribution(
        self,
        layer: str,
        seat_id: str,
        owner_id: str,
        *,
        asset_files: Sequence[Path | str] = (),
        asset_digests: Mapping[str, str] | None = None,
        hardware_actions: Sequence[Any] = (),
        metadata: Mapping[str, Any] | None = None,
    ) -> SceneLayerContribution:
        validate_hardware_input_purity(hardware_actions)

        norm_layer = _normalize_layer(layer)
        self._load_state()
        now = _utc_now()
        self._prune_expired_leases(now)

        existing = self._leases.get(norm_layer)
        if existing is None or (
            existing.seat_id != seat_id or existing.owner_id != owner_id
        ):
            raise LayerLockConflictError(
                f"Layer '{norm_layer}' is not actively leased by "
                f"seat='{seat_id}', owner='{owner_id}'."
            )

        merged_digests: dict[str, str] = {}
        if asset_digests is not None:
            for key, digest_val in asset_digests.items():
                merged_digests[str(key)] = str(digest_val)

        recorded_paths: list[str] = []
        for raw_file in asset_files:
            file_path = Path(raw_file)
            if not file_path.is_file():
                raise CollaborativeSceneError(
                    f"Asset file does not exist or is not a file: {file_path}"
                )
            path_str = str(file_path)
            recorded_paths.append(path_str)
            merged_digests[path_str] = _sha256_file(file_path)

        manifest_sha256 = _compute_layer_manifest_sha256(norm_layer, merged_digests)

        contribution = SceneLayerContribution(
            layer=norm_layer,
            seat_id=seat_id,
            owner_id=owner_id,
            asset_paths=tuple(recorded_paths),
            asset_digests=merged_digests,
            manifest_sha256=manifest_sha256,
            hardware_actions=tuple(hardware_actions),
            recorded_utc=_format_utc(now),
            metadata=dict(metadata) if metadata is not None else {},
        )

        self._contributions[norm_layer] = contribution
        self._leases[norm_layer] = LayerLease(
            layer=existing.layer,
            seat_id=existing.seat_id,
            owner_id=existing.owner_id,
            acquired_utc=existing.acquired_utc,
            expires_utc=existing.expires_utc,
            asset_manifest_sha256=manifest_sha256,
            lease_id=existing.lease_id,
            version=existing.version,
        )
        self._save_state()
        return contribution

    def write_handoff_receipt(
        self,
        receipt_path: Path | str | None = None,
    ) -> SceneHandoffReceipt:
        self._load_state()
        now = _utc_now()
        self._prune_expired_leases(now)

        next_version = self._version + 1
        scene_manifest_sha256 = _compute_scene_manifest_sha256(
            self.scene_id,
            self._contributions,
        )

        draft = SceneHandoffReceipt(
            scene_id=self.scene_id,
            version=next_version,
            created_utc=_format_utc(now),
            contributions=dict(self._contributions),
            active_leases=dict(self._leases),
            scene_manifest_sha256=scene_manifest_sha256,
            receipt_sha256="",
            previous_receipt_sha256=self._last_receipt_sha256,
        )
        receipt_sha256 = _compute_receipt_sha256(draft.to_dict())

        receipt = SceneHandoffReceipt(
            scene_id=draft.scene_id,
            version=draft.version,
            created_utc=draft.created_utc,
            contributions=draft.contributions,
            active_leases=draft.active_leases,
            scene_manifest_sha256=draft.scene_manifest_sha256,
            receipt_sha256=receipt_sha256,
            previous_receipt_sha256=draft.previous_receipt_sha256,
        )

        target_path = (
            Path(receipt_path)
            if receipt_path is not None
            else self.state_dir
            / f"{_safe_slug(self.scene_id)}.handoff_v{next_version}.json"
        )
        _atomic_write_json(target_path, receipt.to_dict())

        self._version = next_version
        self._last_receipt_sha256 = receipt_sha256
        self._save_state()
        return receipt

    @classmethod
    def load_and_verify_handoff_receipt(
        cls,
        receipt_path: Path | str,
        *,
        verify_asset_files: bool = False,
    ) -> SceneHandoffReceipt:
        path = Path(receipt_path)
        try:
            raw_text = path.read_text(encoding="utf-8")
            raw_data = json.loads(raw_text)
        except (OSError, json.JSONDecodeError) as exc:
            raise SceneHandoffIntegrityError(
                f"Failed to read or parse handoff receipt at {path}: {exc}"
            ) from exc

        if not isinstance(raw_data, Mapping):
            raise SceneHandoffIntegrityError(
                f"Handoff receipt at {path} must be a JSON object."
            )

        try:
            receipt = SceneHandoffReceipt.from_dict(raw_data)
        except (KeyError, TypeError, ValueError) as exc:
            raise SceneHandoffIntegrityError(
                f"Handoff receipt at {path} is structurally invalid: {exc}"
            ) from exc

        for layer, contrib in receipt.contributions.items():
            expected_layer_sha = _compute_layer_manifest_sha256(
                contrib.layer,
                contrib.asset_digests,
            )
            if contrib.manifest_sha256 != expected_layer_sha:
                raise SceneHandoffIntegrityError(
                    f"Layer '{layer}' manifest_sha256 mismatch: expected "
                    f"{expected_layer_sha}, got {contrib.manifest_sha256}."
                )

        expected_scene_sha = _compute_scene_manifest_sha256(
            receipt.scene_id,
            receipt.contributions,
        )
        if receipt.scene_manifest_sha256 != expected_scene_sha:
            raise SceneHandoffIntegrityError(
                f"Scene manifest_sha256 mismatch: expected {expected_scene_sha}, "
                f"got {receipt.scene_manifest_sha256}."
            )

        expected_receipt_sha = _compute_receipt_sha256(receipt.to_dict())
        if receipt.receipt_sha256 != expected_receipt_sha:
            raise SceneHandoffIntegrityError(
                f"Receipt SHA-256 mismatch: expected {expected_receipt_sha}, "
                f"got {receipt.receipt_sha256}."
            )

        if verify_asset_files:
            for layer, contrib in receipt.contributions.items():
                for asset_path_str in contrib.asset_paths:
                    expected_digest = contrib.asset_digests.get(asset_path_str)
                    if expected_digest is None:
                        raise SceneHandoffIntegrityError(
                            f"Layer '{layer}' missing digest for asset '{asset_path_str}'."
                        )
                    asset_file = Path(asset_path_str)
                    if not asset_file.is_file():
                        raise SceneHandoffIntegrityError(
                            f"Layer '{layer}' asset file missing on disk: {asset_file}"
                        )
                    actual_digest = _sha256_file(asset_file)
                    if actual_digest != expected_digest:
                        raise SceneHandoffIntegrityError(
                            f"Layer '{layer}' asset file '{asset_file}' digest mismatch: "
                            f"expected {expected_digest}, got {actual_digest}."
                        )

        return receipt

    def resume_from_receipt(
        self,
        receipt_path: Path | str,
        *,
        verify_asset_files: bool = False,
    ) -> SceneHandoffReceipt:
        receipt = self.load_and_verify_handoff_receipt(
            receipt_path,
            verify_asset_files=verify_asset_files,
        )
        if receipt.scene_id != self.scene_id:
            raise SceneHandoffIntegrityError(
                f"Receipt scene_id '{receipt.scene_id}' does not match graph "
                f"scene_id '{self.scene_id}'."
            )

        self._load_state()
        self._contributions = dict(receipt.contributions)
        self._version = receipt.version
        self._last_receipt_sha256 = receipt.receipt_sha256
        self._save_state()
        return receipt
