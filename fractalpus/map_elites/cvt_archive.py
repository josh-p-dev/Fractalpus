"""Pure-stdlib CVT-MAP-Elites archive and CMA-ME/CMA-MAE adaptive multi-emitter scheduler.

Provides:
- Deterministic seeded Lloyd k-means Centroidal Voronoi Tessellation (CVT)
  with immutable centroid versioning and canonical lowest-index tie-breaking.
- HMAC-SHA256 signed admission receipts failing closed on missing, tampered,
  or version-mismatched admissions.
- Atomic cross-platform archive persistence and JSONL journaling reusing
  ``fractalpus.rsi._io`` without nested locks.
- Adaptive multi-emitter CMA-ME / CMA-MAE scheduler with strictly bounded
  step sizes and diagonal covariance variances.
"""

from __future__ import annotations

import hashlib
import hmac
import json
import math
import os
import random
from abc import ABC, abstractmethod
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from fractalpus.rsi._io import (
    atomic_write_text,
    file_lock,
    read_jsonl_safe,
    sha256_canonical_json,
    utc_now_iso,
)

CVT_SCHEMA_VERSION = "fractalpus.map_elites.cvt_archive.v1"
DEFAULT_CVT_AXES: tuple[str, ...] = (
    "quality",
    "latency",
    "cost",
    "simplicity",
    "generality",
    "novelty",
    "robustness",
)
DEFAULT_CVT_ARCHIVE_PATH = Path(".ops") / "cvt_map_elites_archive.json"
DEFAULT_CVT_JOURNAL_PATH = Path(".ops") / "cvt_map_elites_journal.jsonl"
DEFAULT_SIGNING_KEY_DOMAIN = "fractalpus.cvt_map_elites.admission.v1"


class CentroidVersionError(ValueError):
    """Raised when a candidate, receipt, or persisted archive centroid version mismatches."""


class UnsignedAdmissionError(ValueError):
    """Raised when an admission receipt is missing, invalid, tampered, or mismatched."""


def _norm_float(value: float) -> float:
    fval = float(value)
    if not math.isfinite(fval):
        raise ValueError(f"Expected finite float, got {value!r}")
    return 0.0 if fval == 0.0 else fval


def _clamp(value: float, lo: float, hi: float) -> float:
    if not math.isfinite(value):
        return lo
    if value < lo:
        return lo
    if value > hi:
        return hi
    return 0.0 if value == 0.0 else value


def _extract_descriptor_values(
    descriptor: Sequence[float] | Mapping[str, float],
    axes: Sequence[str],
) -> tuple[float, ...]:
    axis_tuple = tuple(axes)
    if isinstance(descriptor, Mapping):
        missing = [axis for axis in axis_tuple if axis not in descriptor]
        if missing:
            raise ValueError(f"Descriptor mapping missing required axes: {missing}")
        return tuple(_norm_float(descriptor[axis]) for axis in axis_tuple)
    if isinstance(descriptor, (str, bytes, bytearray)):
        raise TypeError("Descriptor must be a numeric sequence or mapping, not string/bytes")
    if not isinstance(descriptor, Sequence):
        raise TypeError(f"Descriptor must be a sequence or mapping, got {type(descriptor).__name__}")
    if len(descriptor) != len(axis_tuple):
        raise ValueError(
            f"Descriptor dimension mismatch: expected {len(axis_tuple)} for axes {axis_tuple}, "
            f"got {len(descriptor)}"
        )
    return tuple(_norm_float(v) for v in descriptor)


def default_signing_key() -> bytes:
    """Return the deterministic local signing key derived from DEFAULT_SIGNING_KEY_DOMAIN."""
    return hashlib.sha256(DEFAULT_SIGNING_KEY_DOMAIN.encode("utf-8")).digest()


def compute_descriptor_digest(
    descriptor: Sequence[float] | Mapping[str, float],
    axes: Sequence[str],
) -> str:
    """Return canonical SHA-256 hex digest for a descriptor over the given axes."""
    axis_tuple = tuple(str(a) for a in axes)
    values = _extract_descriptor_values(descriptor, axis_tuple)
    return sha256_canonical_json({"axes": list(axis_tuple), "values": list(values)})


def compute_centroid_version(
    centroids: Sequence[Sequence[float]],
    axes: Sequence[str],
    bounds: Sequence[tuple[float, float]],
) -> str:
    """Return immutable SHA-256 hex digest uniquely identifying a CVT tessellation."""
    axis_tuple = tuple(str(a) for a in axes)
    bound_list = [[_norm_float(lo), _norm_float(hi)] for lo, hi in bounds]
    centroid_list = [[_norm_float(c) for c in row] for row in centroids]
    return sha256_canonical_json(
        {
            "axes": list(axis_tuple),
            "bounds": bound_list,
            "centroids": centroid_list,
        }
    )


def _receipt_signing_bytes(
    *,
    candidate_id: str,
    centroid_version: str,
    descriptor_digest: str,
    fitness: float,
    key_id: str,
) -> bytes:
    payload = {
        "candidate_id": str(candidate_id),
        "centroid_version": str(centroid_version),
        "descriptor_digest": str(descriptor_digest),
        "fitness": _norm_float(fitness),
        "key_id": str(key_id),
    }
    return json.dumps(payload, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
        "utf-8"
    )


@dataclass(frozen=True)
class AdmissionReceipt:
    """Signed HMAC-SHA256 receipt authorizing admission of a candidate into a CVT archive."""

    candidate_id: str
    centroid_version: str
    descriptor_digest: str
    fitness: float
    signature: str
    issued_utc: str = ""
    key_id: str = "local_default"

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "centroid_version": self.centroid_version,
            "descriptor_digest": self.descriptor_digest,
            "fitness": _norm_float(self.fitness),
            "signature": self.signature,
            "issued_utc": self.issued_utc,
            "key_id": self.key_id,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> AdmissionReceipt:
        if not isinstance(data, Mapping):
            raise UnsignedAdmissionError("AdmissionReceipt data must be a mapping")
        try:
            candidate_id = str(data["candidate_id"])
            centroid_version = str(data["centroid_version"])
            descriptor_digest = str(data["descriptor_digest"])
            fitness = _norm_float(data["fitness"])
            signature = str(data["signature"])
            issued_utc = str(data.get("issued_utc", ""))
            key_id = str(data.get("key_id", "local_default"))
        except (KeyError, TypeError, ValueError) as exc:
            raise UnsignedAdmissionError(f"Malformed AdmissionReceipt: {exc}") from exc
        return cls(
            candidate_id=candidate_id,
            centroid_version=centroid_version,
            descriptor_digest=descriptor_digest,
            fitness=fitness,
            signature=signature,
            issued_utc=issued_utc,
            key_id=key_id,
        )


def create_admission_receipt(
    *,
    candidate_id: str,
    centroid_version: str,
    descriptor_digest: str,
    fitness: float,
    signing_key: bytes | None = None,
    issued_utc: str = "",
    key_id: str = "local_default",
) -> AdmissionReceipt:
    """Mint a signed HMAC-SHA256 AdmissionReceipt for a candidate."""
    if not candidate_id or not isinstance(candidate_id, str):
        raise ValueError("candidate_id must be a non-empty string")
    if not centroid_version or not isinstance(centroid_version, str):
        raise ValueError("centroid_version must be a non-empty string")
    if not descriptor_digest or not isinstance(descriptor_digest, str):
        raise ValueError("descriptor_digest must be a non-empty string")
    norm_fitness = _norm_float(fitness)
    key = default_signing_key() if signing_key is None else bytes(signing_key)
    ts = issued_utc or utc_now_iso()
    sig_bytes = _receipt_signing_bytes(
        candidate_id=candidate_id,
        centroid_version=centroid_version,
        descriptor_digest=descriptor_digest,
        fitness=norm_fitness,
        key_id=key_id,
    )
    signature = hmac.new(key, sig_bytes, hashlib.sha256).hexdigest()
    return AdmissionReceipt(
        candidate_id=candidate_id,
        centroid_version=centroid_version,
        descriptor_digest=descriptor_digest,
        fitness=norm_fitness,
        signature=signature,
        issued_utc=ts,
        key_id=key_id,
    )


def verify_admission_receipt(
    receipt: Any,
    *,
    candidate_id: str,
    centroid_version: str,
    descriptor_digest: str,
    fitness: float,
    signing_key: bytes | None = None,
) -> bool:
    """Verify an AdmissionReceipt using constant-time HMAC comparison.

    Fails closed (returns ``False``) on ``None``, wrong type, tampered signature,
    or any mismatch in ``candidate_id``, ``centroid_version``, ``descriptor_digest``,
    or ``fitness``.
    """
    if not isinstance(receipt, AdmissionReceipt):
        return False
    if not receipt.signature or not isinstance(receipt.signature, str):
        return False
    try:
        expected_fitness = _norm_float(fitness)
        receipt_fitness = _norm_float(receipt.fitness)
    except (TypeError, ValueError):
        return False
    if receipt.candidate_id != str(candidate_id):
        return False
    if receipt.centroid_version != str(centroid_version):
        return False
    if receipt.descriptor_digest != str(descriptor_digest):
        return False
    if receipt_fitness != expected_fitness:
        return False
    try:
        key = default_signing_key() if signing_key is None else bytes(signing_key)
        sig_bytes = _receipt_signing_bytes(
            candidate_id=receipt.candidate_id,
            centroid_version=receipt.centroid_version,
            descriptor_digest=receipt.descriptor_digest,
            fitness=receipt_fitness,
            key_id=receipt.key_id,
        )
        expected_sig = hmac.new(key, sig_bytes, hashlib.sha256).hexdigest()
    except Exception:
        return False
    return hmac.compare_digest(receipt.signature, expected_sig)


@dataclass(frozen=True)
class CVTArchiveConfig:
    """Immutable configuration for a CVT-MAP-Elites archive."""

    axes: tuple[str, ...] = DEFAULT_CVT_AXES
    bounds: tuple[tuple[float, float], ...] | None = None
    n_niches: int = 64
    seed: int = 42
    n_samples: int = 0
    max_lloyd_iters: int = 50
    lloyd_tol: float = 1e-6
    alpha: float = 0.05
    f_min: float = 0.0
    archive_path: Path | None = None
    journal_path: Path | None = None

    def __post_init__(self) -> None:
        axes_tuple = tuple(str(a) for a in self.axes)
        if len(axes_tuple) < 2:
            raise ValueError(f"CVTArchiveConfig requires at least 2 axes, got {len(axes_tuple)}")
        if len(set(axes_tuple)) != len(axes_tuple):
            raise ValueError(f"CVTArchiveConfig axes must be unique, got {axes_tuple}")
        if any(not a for a in axes_tuple):
            raise ValueError("CVTArchiveConfig axes must be non-empty strings")
        object.__setattr__(self, "axes", axes_tuple)

        if self.bounds is None:
            bounds_tuple = tuple((0.0, 1.0) for _ in axes_tuple)
        else:
            if len(self.bounds) != len(axes_tuple):
                raise ValueError(
                    f"bounds length ({len(self.bounds)}) must match axes length ({len(axes_tuple)})"
                )
            parsed_bounds: list[tuple[float, float]] = []
            for lo, hi in self.bounds:
                flo = _norm_float(lo)
                fhi = _norm_float(hi)
                if not (flo < fhi):
                    raise ValueError(f"Each bound must satisfy lo < hi, got ({flo}, {fhi})")
                parsed_bounds.append((flo, fhi))
            bounds_tuple = tuple(parsed_bounds)
        object.__setattr__(self, "bounds", bounds_tuple)

        n_niches = int(self.n_niches)
        if n_niches < 1:
            raise ValueError(f"n_niches must be >= 1, got {n_niches}")
        object.__setattr__(self, "n_niches", n_niches)

        object.__setattr__(self, "seed", int(self.seed))

        n_samples = int(self.n_samples)
        if n_samples <= 0:
            n_samples = max(256, n_niches * 16)
        object.__setattr__(self, "n_samples", n_samples)

        max_lloyd_iters = int(self.max_lloyd_iters)
        if max_lloyd_iters < 1:
            raise ValueError(f"max_lloyd_iters must be >= 1, got {max_lloyd_iters}")
        object.__setattr__(self, "max_lloyd_iters", max_lloyd_iters)

        lloyd_tol = _norm_float(self.lloyd_tol)
        if lloyd_tol < 0.0:
            raise ValueError(f"lloyd_tol must be >= 0.0, got {lloyd_tol}")
        object.__setattr__(self, "lloyd_tol", lloyd_tol)

        alpha = _norm_float(self.alpha)
        if not (0.0 < alpha <= 1.0):
            raise ValueError(f"alpha must be in (0, 1], got {alpha}")
        object.__setattr__(self, "alpha", alpha)

        object.__setattr__(self, "f_min", _norm_float(self.f_min))

        if self.archive_path is not None:
            object.__setattr__(self, "archive_path", Path(self.archive_path))
        if self.journal_path is not None:
            object.__setattr__(self, "journal_path", Path(self.journal_path))

    def to_dict(self) -> dict[str, Any]:
        return {
            "axes": list(self.axes),
            "bounds": [[lo, hi] for lo, hi in self.bounds],
            "n_niches": self.n_niches,
            "seed": self.seed,
            "n_samples": self.n_samples,
            "max_lloyd_iters": self.max_lloyd_iters,
            "lloyd_tol": self.lloyd_tol,
            "alpha": self.alpha,
            "f_min": self.f_min,
            "archive_path": str(self.archive_path) if self.archive_path is not None else None,
            "journal_path": str(self.journal_path) if self.journal_path is not None else None,
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CVTArchiveConfig:
        raw_bounds = data.get("bounds")
        bounds = (
            tuple((float(b[0]), float(b[1])) for b in raw_bounds)
            if raw_bounds is not None
            else None
        )
        return cls(
            axes=tuple(data.get("axes", DEFAULT_CVT_AXES)),
            bounds=bounds,
            n_niches=int(data.get("n_niches", 64)),
            seed=int(data.get("seed", 42)),
            n_samples=int(data.get("n_samples", 0)),
            max_lloyd_iters=int(data.get("max_lloyd_iters", 50)),
            lloyd_tol=float(data.get("lloyd_tol", 1e-6)),
            alpha=float(data.get("alpha", 0.05)),
            f_min=float(data.get("f_min", 0.0)),
            archive_path=Path(data["archive_path"]) if data.get("archive_path") else None,
            journal_path=Path(data["journal_path"]) if data.get("journal_path") else None,
        )


@dataclass(frozen=True)
class CVTEliteEntry:
    """Stored elite entry in a CVT-MAP-Elites archive niche."""

    candidate_id: str
    descriptor: tuple[float, ...]
    fitness: float
    niche_id: int
    centroid_version: str
    descriptor_digest: str
    receipt: AdmissionReceipt
    payload_ref: str = ""
    parent_id: str | None = None
    generation: int = 0
    mutation_operator: str = "direct"
    timestamp_utc: str = ""
    metadata: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return {
            "candidate_id": self.candidate_id,
            "descriptor": [_norm_float(v) for v in self.descriptor],
            "fitness": _norm_float(self.fitness),
            "niche_id": int(self.niche_id),
            "centroid_version": self.centroid_version,
            "descriptor_digest": self.descriptor_digest,
            "receipt": self.receipt.to_dict(),
            "payload_ref": self.payload_ref,
            "parent_id": self.parent_id,
            "generation": int(self.generation),
            "mutation_operator": self.mutation_operator,
            "timestamp_utc": self.timestamp_utc,
            "metadata": dict(self.metadata),
        }

    @classmethod
    def from_dict(cls, data: Mapping[str, Any]) -> CVTEliteEntry:
        raw_receipt = data.get("receipt")
        if raw_receipt is None:
            raise UnsignedAdmissionError("CVTEliteEntry missing admission receipt")
        receipt = (
            raw_receipt
            if isinstance(raw_receipt, AdmissionReceipt)
            else AdmissionReceipt.from_dict(raw_receipt)
        )
        return cls(
            candidate_id=str(data["candidate_id"]),
            descriptor=tuple(_norm_float(v) for v in data["descriptor"]),
            fitness=_norm_float(data["fitness"]),
            niche_id=int(data["niche_id"]),
            centroid_version=str(data["centroid_version"]),
            descriptor_digest=str(data["descriptor_digest"]),
            receipt=receipt,
            payload_ref=str(data.get("payload_ref", "")),
            parent_id=str(data["parent_id"]) if data.get("parent_id") is not None else None,
            generation=int(data.get("generation", 0)),
            mutation_operator=str(data.get("mutation_operator", "direct")),
            timestamp_utc=str(data.get("timestamp_utc", "")),
            metadata=dict(data.get("metadata") or {}),
        )


@dataclass(frozen=True)
class CVTInsertResult:
    """Outcome of attempting to insert a signed candidate into a CVT archive."""

    accepted: bool
    niche_id: int
    centroid_version: str
    displaced_id: str | None = None
    threshold_before: float = 0.0
    threshold_after: float = 0.0
    improvement_delta: float = 0.0
    reason: str = ""


def _squared_distance(a: Sequence[float], b: Sequence[float]) -> float:
    total = 0.0
    for av, bv in zip(a, b):
        diff = av - bv
        total += diff * diff
    return total


def _assign_niche_exact(point: Sequence[float], centroids: Sequence[Sequence[float]]) -> int:
    best_idx = 0
    best_dist = math.inf
    for idx, centroid in enumerate(centroids):
        dist = _squared_distance(point, centroid)
        # Strict '<' guarantees canonical tie-breaking to lowest centroid index.
        if dist < best_dist:
            best_dist = dist
            best_idx = idx
    return best_idx


def _compute_cvt_centroids(config: CVTArchiveConfig) -> tuple[tuple[float, ...], ...]:
    """Generate deterministic CVT centroids via seeded Lloyd k-means iteration."""
    rng = random.Random(config.seed)
    bounds = config.bounds
    dim = len(config.axes)
    k = config.n_niches

    samples: list[list[float]] = [
        [rng.uniform(lo, hi) for lo, hi in bounds]
        for _ in range(config.n_samples)
    ]

    if k <= len(samples):
        centroids: list[list[float]] = [list(pt) for pt in rng.sample(samples, k)]
    else:
        centroids = [list(pt) for pt in samples]
        while len(centroids) < k:
            centroids.append([rng.uniform(lo, hi) for lo, hi in bounds])

    for _ in range(config.max_lloyd_iters):
        sums: list[list[float]] = [[0.0] * dim for _ in range(k)]
        counts: list[int] = [0] * k
        for pt in samples:
            idx = _assign_niche_exact(pt, centroids)
            counts[idx] += 1
            acc = sums[idx]
            for d in range(dim):
                acc[d] += pt[d]

        max_shift = 0.0
        for idx in range(k):
            count = counts[idx]
            if count == 0:
                continue
            old = centroids[idx]
            new_c = [sums[idx][d] / count for d in range(dim)]
            shift = math.sqrt(_squared_distance(old, new_c))
            if shift > max_shift:
                max_shift = shift
            centroids[idx] = new_c

        if max_shift <= config.lloyd_tol:
            break

    return tuple(tuple(_norm_float(v) for v in row) for row in centroids)


class CVTArchive:
    """Thread- and process-safe CVT-MAP-Elites archive with signed admission gating."""

    def __init__(
        self,
        config: CVTArchiveConfig | None = None,
        *,
        centroids: Sequence[Sequence[float]] | None = None,
        signing_key: bytes | None = None,
    ) -> None:
        self._config = config if config is not None else CVTArchiveConfig()
        self._signing_key = default_signing_key() if signing_key is None else bytes(signing_key)

        if centroids is not None:
            parsed_centroids = tuple(
                tuple(_norm_float(v) for v in row) for row in centroids
            )
            if len(parsed_centroids) != self._config.n_niches:
                raise ValueError(
                    f"centroids count ({len(parsed_centroids)}) must match "
                    f"config.n_niches ({self._config.n_niches})"
                )
            for row in parsed_centroids:
                if len(row) != len(self._config.axes):
                    raise ValueError(
                        f"Centroid dimension ({len(row)}) must match axes length "
                        f"({len(self._config.axes)})"
                    )
            self._centroids = parsed_centroids
        else:
            self._centroids = _compute_cvt_centroids(self._config)

        self._centroid_version = compute_centroid_version(
            self._centroids,
            self._config.axes,
            self._config.bounds,
        )
        self._thresholds: list[float] = [self._config.f_min for _ in range(self._config.n_niches)]
        self._elites: dict[int, CVTEliteEntry] = {}

    @property
    def config(self) -> CVTArchiveConfig:
        return self._config

    @property
    def axes(self) -> tuple[str, ...]:
        return self._config.axes

    @property
    def bounds(self) -> tuple[tuple[float, float], ...]:
        return self._config.bounds

    @property
    def dim(self) -> int:
        return len(self._config.axes)

    @property
    def n_niches(self) -> int:
        return self._config.n_niches

    @property
    def centroids(self) -> tuple[tuple[float, ...], ...]:
        return self._centroids

    @property
    def centroid_version(self) -> str:
        return self._centroid_version

    @property
    def thresholds(self) -> tuple[float, ...]:
        return tuple(self._thresholds)

    @property
    def elites(self) -> dict[int, CVTEliteEntry]:
        return dict(self._elites)

    @property
    def archive_path(self) -> Path | None:
        return self._config.archive_path

    @property
    def journal_path(self) -> Path | None:
        return self._config.journal_path

    def __len__(self) -> int:
        return len(self._elites)

    def normalize_descriptor(
        self,
        descriptor: Sequence[float] | Mapping[str, float],
    ) -> tuple[float, ...]:
        raw = _extract_descriptor_values(descriptor, self._config.axes)
        return tuple(_clamp(v, lo, hi) for v, (lo, hi) in zip(raw, self._config.bounds))

    def descriptor_digest(
        self,
        descriptor: Sequence[float] | Mapping[str, float],
    ) -> str:
        norm = self.normalize_descriptor(descriptor)
        return compute_descriptor_digest(norm, self._config.axes)

    def assign_niche(self, descriptor: Sequence[float] | Mapping[str, float]) -> int:
        norm = self.normalize_descriptor(descriptor)
        return _assign_niche_exact(norm, self._centroids)

    def mint_receipt(
        self,
        *,
        candidate_id: str,
        descriptor: Sequence[float] | Mapping[str, float],
        fitness: float,
        centroid_version: str | None = None,
        key_id: str = "local_default",
    ) -> AdmissionReceipt:
        cv = self._centroid_version if centroid_version is None else str(centroid_version)
        desc_digest = self.descriptor_digest(descriptor)
        return create_admission_receipt(
            candidate_id=candidate_id,
            centroid_version=cv,
            descriptor_digest=desc_digest,
            fitness=fitness,
            signing_key=self._signing_key,
            key_id=key_id,
        )

    def _validate_admission(
        self,
        *,
        candidate_id: str,
        descriptor: Sequence[float] | Mapping[str, float],
        fitness: float,
        receipt: Any,
        centroid_version: str | None,
    ) -> tuple[tuple[float, ...], str, float, int]:
        if centroid_version is not None and str(centroid_version) != self._centroid_version:
            raise CentroidVersionError(
                f"centroid_version mismatch: got {centroid_version!r}, "
                f"archive requires {self._centroid_version!r}"
            )
        if not isinstance(receipt, AdmissionReceipt):
            raise UnsignedAdmissionError(
                f"Admission requires a valid AdmissionReceipt, got {type(receipt).__name__}"
            )
        if receipt.centroid_version != self._centroid_version:
            raise CentroidVersionError(
                f"Receipt centroid_version mismatch: got {receipt.centroid_version!r}, "
                f"archive requires {self._centroid_version!r}"
            )
        norm_desc = self.normalize_descriptor(descriptor)
        desc_digest = compute_descriptor_digest(norm_desc, self._config.axes)
        norm_fitness = _norm_float(fitness)
        if not verify_admission_receipt(
            receipt,
            candidate_id=candidate_id,
            centroid_version=self._centroid_version,
            descriptor_digest=desc_digest,
            fitness=norm_fitness,
            signing_key=self._signing_key,
        ):
            raise UnsignedAdmissionError(
                f"AdmissionReceipt verification failed for candidate {candidate_id!r}"
            )
        niche_id = _assign_niche_exact(norm_desc, self._centroids)
        return norm_desc, desc_digest, norm_fitness, niche_id

    def _apply_insert(
        self,
        *,
        candidate_id: str,
        norm_desc: tuple[float, ...],
        desc_digest: str,
        norm_fitness: float,
        niche_id: int,
        receipt: AdmissionReceipt,
        payload_ref: str,
        parent_id: str | None,
        generation: int,
        mutation_operator: str,
        metadata: Mapping[str, Any] | None,
    ) -> tuple[CVTInsertResult, CVTEliteEntry | None]:
        existing = self._elites.get(niche_id)
        threshold_before = self._thresholds[niche_id]
        alpha = self._config.alpha

        if existing is not None and norm_fitness <= existing.fitness:
            return (
                CVTInsertResult(
                    accepted=False,
                    niche_id=niche_id,
                    centroid_version=self._centroid_version,
                    displaced_id=None,
                    threshold_before=threshold_before,
                    threshold_after=threshold_before,
                    improvement_delta=0.0,
                    reason="below_elite_fitness",
                ),
                None,
            )

        displaced_id = existing.candidate_id if existing is not None else None
        threshold_after = _norm_float((1.0 - alpha) * threshold_before + alpha * norm_fitness)
        improvement_delta = _norm_float(norm_fitness - threshold_before)
        ts = utc_now_iso()
        entry = CVTEliteEntry(
            candidate_id=str(candidate_id),
            descriptor=norm_desc,
            fitness=norm_fitness,
            niche_id=niche_id,
            centroid_version=self._centroid_version,
            descriptor_digest=desc_digest,
            receipt=receipt,
            payload_ref=str(payload_ref),
            parent_id=str(parent_id) if parent_id is not None else None,
            generation=int(generation),
            mutation_operator=str(mutation_operator),
            timestamp_utc=ts,
            metadata=dict(metadata) if metadata is not None else {},
        )
        self._elites[niche_id] = entry
        self._thresholds[niche_id] = threshold_after
        reason = "displaced_elite" if displaced_id is not None else "filled_empty_niche"
        return (
            CVTInsertResult(
                accepted=True,
                niche_id=niche_id,
                centroid_version=self._centroid_version,
                displaced_id=displaced_id,
                threshold_before=threshold_before,
                threshold_after=threshold_after,
                improvement_delta=improvement_delta,
                reason=reason,
            ),
            entry,
        )

    def insert(
        self,
        *,
        candidate_id: str,
        descriptor: Sequence[float] | Mapping[str, float],
        fitness: float,
        receipt: AdmissionReceipt | None,
        centroid_version: str | None = None,
        payload_ref: str = "",
        parent_id: str | None = None,
        generation: int = 0,
        mutation_operator: str = "direct",
        metadata: Mapping[str, Any] | None = None,
        persist: bool = False,
    ) -> CVTInsertResult:
        """Validate receipt & centroid version and insert candidate into its Voronoi niche."""
        norm_desc, desc_digest, norm_fitness, niche_id = self._validate_admission(
            candidate_id=candidate_id,
            descriptor=descriptor,
            fitness=fitness,
            receipt=receipt,
            centroid_version=centroid_version,
        )
        assert isinstance(receipt, AdmissionReceipt)
        result, _entry = self._apply_insert(
            candidate_id=candidate_id,
            norm_desc=norm_desc,
            desc_digest=desc_digest,
            norm_fitness=norm_fitness,
            niche_id=niche_id,
            receipt=receipt,
            payload_ref=payload_ref,
            parent_id=parent_id,
            generation=generation,
            mutation_operator=mutation_operator,
            metadata=metadata,
        )
        if persist and result.accepted:
            self.save()
        return result

    def _resolve_archive_path(self, path: Path | str | None = None) -> Path:
        if path is not None:
            return Path(path)
        if self._config.archive_path is not None:
            return self._config.archive_path
        return DEFAULT_CVT_ARCHIVE_PATH

    def _resolve_journal_path(self, archive_path: Path) -> Path:
        if self._config.journal_path is not None:
            return self._config.journal_path
        return archive_path.with_name(DEFAULT_CVT_JOURNAL_PATH.name)

    def _serialize_json(self) -> str:
        return json.dumps(self.to_dict(), indent=2, sort_keys=True, ensure_ascii=False) + "\n"

    def _reload_state_from_dict(self, data: Mapping[str, Any]) -> None:
        loaded_cv = str(data.get("centroid_version", ""))
        if loaded_cv != self._centroid_version:
            raise CentroidVersionError(
                f"On-disk archive centroid_version mismatch: got {loaded_cv!r}, "
                f"expected {self._centroid_version!r}"
            )
        raw_thresholds = data.get("thresholds")
        if isinstance(raw_thresholds, list) and len(raw_thresholds) == self._config.n_niches:
            new_thresholds = [_norm_float(t) for t in raw_thresholds]
        else:
            new_thresholds = [self._config.f_min for _ in range(self._config.n_niches)]

        new_elites: dict[int, CVTEliteEntry] = {}
        raw_elites = data.get("elites", {})
        if isinstance(raw_elites, Mapping):
            items = raw_elites.items()
        elif isinstance(raw_elites, list):
            items = ((str(item["niche_id"]), item) for item in raw_elites)
        else:
            items = ()

        for raw_key, raw_entry in items:
            entry = CVTEliteEntry.from_dict(raw_entry)
            if entry.centroid_version != self._centroid_version:
                raise CentroidVersionError(
                    f"Elite {entry.candidate_id!r} centroid_version mismatch"
                )
            if not verify_admission_receipt(
                entry.receipt,
                candidate_id=entry.candidate_id,
                centroid_version=self._centroid_version,
                descriptor_digest=entry.descriptor_digest,
                fitness=entry.fitness,
                signing_key=self._signing_key,
            ):
                raise UnsignedAdmissionError(
                    f"Stored elite {entry.candidate_id!r} failed receipt verification"
                )
            niche_id = int(raw_key)
            new_elites[niche_id] = entry

        self._elites = new_elites
        self._thresholds = new_thresholds

    def insert_atomic(
        self,
        *,
        candidate_id: str,
        descriptor: Sequence[float] | Mapping[str, float],
        fitness: float,
        receipt: AdmissionReceipt | None,
        centroid_version: str | None = None,
        payload_ref: str = "",
        parent_id: str | None = None,
        generation: int = 0,
        mutation_operator: str = "direct",
        metadata: Mapping[str, Any] | None = None,
        archive_path: Path | str | None = None,
        journal_path: Path | str | None = None,
        timeout_s: float = 15.0,
    ) -> CVTInsertResult:
        """Linearizably reload, verify, merge, persist archive, and append signed journal record.

        Acquires a single exclusive ``file_lock(target_archive_path)`` and performs
        the journal append directly inside that critical section to avoid nested
        locking while guaranteeing zero lost updates and zero JSONL corruption.
        """
        norm_desc, desc_digest, norm_fitness, niche_id = self._validate_admission(
            candidate_id=candidate_id,
            descriptor=descriptor,
            fitness=fitness,
            receipt=receipt,
            centroid_version=centroid_version,
        )
        assert isinstance(receipt, AdmissionReceipt)

        target_archive = self._resolve_archive_path(archive_path)
        target_journal = (
            Path(journal_path)
            if journal_path is not None
            else self._resolve_journal_path(target_archive)
        )

        with file_lock(target_archive, timeout_s=timeout_s):
            if target_archive.exists():
                try:
                    raw_text = target_archive.read_text(encoding="utf-8").strip()
                except OSError as exc:
                    raise RuntimeError(f"Failed reading CVT archive {target_archive}: {exc}") from exc
                if raw_text:
                    data = json.loads(raw_text)
                    self._reload_state_from_dict(data)

            result, entry = self._apply_insert(
                candidate_id=candidate_id,
                norm_desc=norm_desc,
                desc_digest=desc_digest,
                norm_fitness=norm_fitness,
                niche_id=niche_id,
                receipt=receipt,
                payload_ref=payload_ref,
                parent_id=parent_id,
                generation=generation,
                mutation_operator=mutation_operator,
                metadata=metadata,
            )

            if result.accepted and entry is not None:
                atomic_write_text(target_archive, self._serialize_json())
                target_journal.parent.mkdir(parents=True, exist_ok=True)
                journal_record = {
                    "schema_version": CVT_SCHEMA_VERSION,
                    "event": "cvt_elite_inserted",
                    "displaced_id": result.displaced_id,
                    "threshold_before": result.threshold_before,
                    "threshold_after": result.threshold_after,
                    "improvement_delta": result.improvement_delta,
                    "reason": result.reason,
                    **entry.to_dict(),
                }
                line = (
                    json.dumps(
                        journal_record,
                        sort_keys=True,
                        separators=(",", ":"),
                        ensure_ascii=False,
                    )
                    + "\n"
                ).encode("utf-8")
                with target_journal.open("ab") as fh:
                    fh.write(line)
                    fh.flush()
                    os.fsync(fh.fileno())

        return result

    def cell_digest(self) -> str:
        """Return canonical SHA-256 digest of current archive cell occupancy and winners."""
        items = [
            {
                "niche_id": niche_id,
                "candidate_id": entry.candidate_id,
                "fitness": _norm_float(entry.fitness),
                "descriptor_digest": entry.descriptor_digest,
            }
            for niche_id, entry in sorted(self._elites.items())
        ]
        return sha256_canonical_json(
            {
                "centroid_version": self._centroid_version,
                "elites": items,
            }
        )

    def niche_digest(self) -> str:
        """Alias for ``cell_digest()``."""
        return self.cell_digest()

    def top_elites(self, limit: int | None = None) -> list[CVTEliteEntry]:
        """Return stored elites sorted by descending fitness then ascending candidate_id."""
        ordered = sorted(
            self._elites.values(),
            key=lambda e: (-e.fitness, e.candidate_id),
        )
        if limit is not None:
            return ordered[: max(0, int(limit))]
        return ordered

    def coverage_metrics(self) -> dict[str, Any]:
        """Return coverage, QD-score, fitness, and threshold summary metrics."""
        occupied = len(self._elites)
        n_niches = self._config.n_niches
        coverage = occupied / n_niches if n_niches > 0 else 0.0
        fitnesses = [e.fitness for e in self._elites.values()]
        qd_score = sum(fitnesses)
        max_fitness = max(fitnesses) if fitnesses else 0.0
        mean_fitness = (qd_score / occupied) if occupied else 0.0
        mean_threshold = sum(self._thresholds) / n_niches if n_niches > 0 else 0.0
        return {
            "n_niches": n_niches,
            "occupied_niches": occupied,
            "coverage": coverage,
            "qd_score": qd_score,
            "max_fitness": max_fitness,
            "mean_fitness": mean_fitness,
            "mean_threshold": mean_threshold,
            "centroid_version": self._centroid_version,
        }

    def read_journal(self, path: Path | str | None = None) -> list[dict[str, Any]]:
        """Read JSONL journal entries safely using ``fractalpus.rsi._io.read_jsonl_safe``."""
        target_archive = self._resolve_archive_path()
        target_journal = Path(path) if path is not None else self._resolve_journal_path(target_archive)
        return read_jsonl_safe(target_journal)

    def to_dict(self) -> dict[str, Any]:
        return {
            "schema_version": CVT_SCHEMA_VERSION,
            "config": self._config.to_dict(),
            "centroids": [list(row) for row in self._centroids],
            "centroid_version": self._centroid_version,
            "thresholds": list(self._thresholds),
            "elites": {
                str(niche_id): entry.to_dict()
                for niche_id, entry in sorted(self._elites.items())
            },
        }

    @classmethod
    def from_dict(
        cls,
        data: Mapping[str, Any],
        *,
        signing_key: bytes | None = None,
    ) -> CVTArchive:
        if not isinstance(data, Mapping):
            raise ValueError("CVTArchive data must be a mapping")
        config = CVTArchiveConfig.from_dict(data["config"])
        centroids = data.get("centroids")
        archive = cls(config, centroids=centroids, signing_key=signing_key)
        archive._reload_state_from_dict(data)
        return archive

    def save(self, path: Path | str | None = None) -> Path:
        """Atomically persist this archive to JSON."""
        target = self._resolve_archive_path(path)
        return atomic_write_text(target, self._serialize_json())

    @classmethod
    def load(
        cls,
        path: Path | str,
        *,
        signing_key: bytes | None = None,
    ) -> CVTArchive:
        """Load and verify a persisted CVTArchive from JSON."""
        target = Path(path)
        data = json.loads(target.read_text(encoding="utf-8"))
        archive = cls.from_dict(data, signing_key=signing_key)
        # Preserve the actual loaded path if config did not record one.
        if archive._config.archive_path is None:
            new_cfg = CVTArchiveConfig(
                axes=archive._config.axes,
                bounds=archive._config.bounds,
                n_niches=archive._config.n_niches,
                seed=archive._config.seed,
                n_samples=archive._config.n_samples,
                max_lloyd_iters=archive._config.max_lloyd_iters,
                lloyd_tol=archive._config.lloyd_tol,
                alpha=archive._config.alpha,
                f_min=archive._config.f_min,
                archive_path=target,
                journal_path=archive._config.journal_path,
            )
            archive._config = new_cfg
        return archive


@dataclass(frozen=True)
class EmitterConfig:
    """Configuration for CMA-ME / CMA-MAE emitters with strict variance bounds."""

    batch_size: int = 8
    sigma_init: float = 0.2
    sigma_min: float = 1e-3
    sigma_max: float = 1.0
    learning_rate: float = 0.2
    alpha: float = 0.05
    seed: int = 42

    def __post_init__(self) -> None:
        batch_size = int(self.batch_size)
        if batch_size < 1:
            raise ValueError(f"batch_size must be >= 1, got {batch_size}")
        object.__setattr__(self, "batch_size", batch_size)

        sigma_min = _norm_float(self.sigma_min)
        sigma_max = _norm_float(self.sigma_max)
        sigma_init = _norm_float(self.sigma_init)
        if not (0.0 < sigma_min < sigma_max):
            raise ValueError(
                f"Must satisfy 0 < sigma_min < sigma_max, got ({sigma_min}, {sigma_max})"
            )
        if not (sigma_min <= sigma_init <= sigma_max):
            raise ValueError(
                f"Must satisfy sigma_min <= sigma_init <= sigma_max, "
                f"got {sigma_init} not in [{sigma_min}, {sigma_max}]"
            )
        object.__setattr__(self, "sigma_min", sigma_min)
        object.__setattr__(self, "sigma_max", sigma_max)
        object.__setattr__(self, "sigma_init", sigma_init)

        lr = _norm_float(self.learning_rate)
        if not (0.0 < lr <= 1.0):
            raise ValueError(f"learning_rate must be in (0, 1], got {lr}")
        object.__setattr__(self, "learning_rate", lr)

        alpha = _norm_float(self.alpha)
        if not (0.0 < alpha <= 1.0):
            raise ValueError(f"alpha must be in (0, 1], got {alpha}")
        object.__setattr__(self, "alpha", alpha)

        object.__setattr__(self, "seed", int(self.seed))


@dataclass(frozen=True)
class EmitterStepResult:
    """Telemetry snapshot emitted after one emitter ``tell(...)`` update."""

    emitter_name: str
    candidates_evaluated: int
    accepted_count: int
    best_fitness: float
    mean_improvement: float
    sigma: float
    cov_min: float
    cov_max: float
    cov_diag: tuple[float, ...]


class BaseEmitter(ABC):
    """Abstract base class for CMA-ME / CMA-MAE emitters with bounded covariance."""

    def __init__(
        self,
        dim: int,
        config: EmitterConfig | None = None,
        *,
        name: str = "emitter",
        initial_mean: Sequence[float] | None = None,
    ) -> None:
        if dim < 2:
            raise ValueError(f"Emitter dim must be >= 2, got {dim}")
        self._dim = int(dim)
        self._config = config if config is not None else EmitterConfig()
        self._name = str(name)
        self._rng = random.Random(self._config.seed)
        if initial_mean is not None:
            if len(initial_mean) != self._dim:
                raise ValueError(
                    f"initial_mean length ({len(initial_mean)}) must match dim ({self._dim})"
                )
            self._mean = [_norm_float(v) for v in initial_mean]
        else:
            self._mean = [0.5] * self._dim
        self._sigma = self._bound_scale(self._config.sigma_init)
        self._cov_diag = [self._bound_scale(self._config.sigma_init) for _ in range(self._dim)]

    @property
    def name(self) -> str:
        return self._name

    @property
    def config(self) -> EmitterConfig:
        return self._config

    @property
    def rng(self) -> random.Random:
        return self._rng

    @property
    def mean(self) -> tuple[float, ...]:
        return tuple(self._mean)

    @property
    def sigma(self) -> float:
        return self._sigma

    @property
    def cov_diag(self) -> tuple[float, ...]:
        return tuple(self._cov_diag)

    def _bound_scale(self, value: float) -> float:
        return _clamp(value, self._config.sigma_min, self._config.sigma_max)

    def _sample_candidates(
        self,
        archive: CVTArchive,
        base: Sequence[float],
        batch_size: int,
        *,
        direction: Sequence[float] | None = None,
    ) -> list[tuple[float, ...]]:
        bounds = archive.bounds
        out: list[tuple[float, ...]] = []
        for _ in range(batch_size):
            point: list[float] = []
            step_mag = self._rng.gauss(0.0, 1.0) if direction is not None else 0.0
            for d in range(self._dim):
                lo, hi = bounds[d]
                span = hi - lo
                if span <= 0.0 or not math.isfinite(span):
                    point.append(lo)
                    continue
                std = math.sqrt(max(self._config.sigma_min, self._sigma * self._cov_diag[d]))
                std = _clamp(std, self._config.sigma_min, self._config.sigma_max)
                delta = self._rng.gauss(0.0, std * span)
                if direction is not None:
                    delta += step_mag * direction[d] * std * span
                raw = base[d] + delta
                point.append(_clamp(raw, lo, hi))
            out.append(tuple(point))
        return out

    def _recombine_and_adapt(
        self,
        archive: CVTArchive,
        candidates: Sequence[Sequence[float]],
        ranks: Sequence[int],
        accepted_count: int,
        best_fitness: float,
        mean_improvement: float,
    ) -> EmitterStepResult:
        n = len(candidates)
        lr = self._config.learning_rate
        if n > 0 and ranks:
            mu = max(1, len(ranks) // 2)
            selected = ranks[:mu]
            raw_weights = [math.log(mu + 0.5) - math.log(i + 1) for i in range(mu)]
            w_sum = sum(raw_weights)
            if w_sum > 0.0 and math.isfinite(w_sum):
                weights = [w / w_sum for w in raw_weights]
            else:
                weights = [1.0 / mu] * mu

            old_mean = list(self._mean)
            new_mean = [0.0] * self._dim
            for w, idx in zip(weights, selected):
                cand = candidates[idx]
                for d in range(self._dim):
                    new_mean[d] += w * cand[d]

            for d in range(self._dim):
                lo, hi = archive.bounds[d]
                blended = (1.0 - lr) * old_mean[d] + lr * new_mean[d]
                self._mean[d] = _clamp(blended, lo, hi)

            # Diagonal covariance adaptation strictly bounded to [sigma_min, sigma_max].
            new_cov: list[float] = []
            for d in range(self._dim):
                lo, hi = archive.bounds[d]
                span = hi - lo
                if span <= 0.0 or not math.isfinite(span):
                    new_cov.append(self._bound_scale(self._cov_diag[d]))
                    continue
                var = 0.0
                for w, idx in zip(weights, selected):
                    diff = (candidates[idx][d] - old_mean[d]) / span
                    if math.isfinite(diff):
                        var += w * (diff * diff)
                if not math.isfinite(var):
                    var = self._cov_diag[d]
                updated = (1.0 - lr) * self._cov_diag[d] + lr * math.sqrt(max(0.0, var))
                new_cov.append(self._bound_scale(updated))
            self._cov_diag = new_cov

        # Step-size adaptation via 1/5th-style acceptance feedback, strictly bounded.
        accept_rate = (accepted_count / n) if n > 0 else 0.0
        target_rate = 0.2
        scale_factor = math.exp(lr * (accept_rate - target_rate))
        if not math.isfinite(scale_factor) or scale_factor <= 0.0:
            scale_factor = 1.0
        self._sigma = self._bound_scale(self._sigma * scale_factor)

        cov_tuple = tuple(self._cov_diag)
        safe_best = best_fitness if math.isfinite(best_fitness) else 0.0
        safe_imp = mean_improvement if math.isfinite(mean_improvement) else 0.0
        return EmitterStepResult(
            emitter_name=self._name,
            candidates_evaluated=n,
            accepted_count=accepted_count,
            best_fitness=_norm_float(safe_best),
            mean_improvement=_norm_float(safe_imp),
            sigma=self._sigma,
            cov_min=min(cov_tuple),
            cov_max=max(cov_tuple),
            cov_diag=cov_tuple,
        )

    def _select_base(self, archive: CVTArchive) -> tuple[float, ...]:
        if len(archive) > 0:
            elites = list(archive.elites.values())
            chosen = self._rng.choice(elites)
            return chosen.descriptor
        return tuple(self._mean)

    @abstractmethod
    def ask(
        self,
        archive: CVTArchive,
        batch_size: int | None = None,
    ) -> list[tuple[float, ...]]:
        """Propose a batch of candidate descriptors in ``archive.bounds``."""

    @abstractmethod
    def tell(
        self,
        archive: CVTArchive,
        candidates: Sequence[Sequence[float]],
        fitnesses: Sequence[float],
        results: Sequence[CVTInsertResult],
    ) -> EmitterStepResult:
        """Update emitter state from evaluated candidate fitnesses and archive results."""


class ImprovementEmitter(BaseEmitter):
    """CMA-MAE emitter ranking candidates by soft-threshold improvement delta."""

    def __init__(
        self,
        dim: int,
        config: EmitterConfig | None = None,
        *,
        name: str = "improvement",
        initial_mean: Sequence[float] | None = None,
    ) -> None:
        super().__init__(dim, config, name=name, initial_mean=initial_mean)

    def ask(
        self,
        archive: CVTArchive,
        batch_size: int | None = None,
    ) -> list[tuple[float, ...]]:
        bs = self._config.batch_size if batch_size is None else max(1, int(batch_size))
        return self._sample_candidates(archive, self._mean, bs)

    def tell(
        self,
        archive: CVTArchive,
        candidates: Sequence[Sequence[float]],
        fitnesses: Sequence[float],
        results: Sequence[CVTInsertResult],
    ) -> EmitterStepResult:
        n = min(len(candidates), len(fitnesses), len(results))
        if n == 0:
            return self._recombine_and_adapt(archive, (), (), 0, 0.0, 0.0)
        safe_fits = [float(f) if math.isfinite(float(f)) else -math.inf for f in fitnesses[:n]]
        improvements = [
            float(r.improvement_delta) if r.accepted and math.isfinite(r.improvement_delta) else 0.0
            for r in results[:n]
        ]
        ranks = sorted(
            range(n),
            key=lambda i: (1 if results[i].accepted else 0, improvements[i], safe_fits[i]),
            reverse=True,
        )
        accepted_count = sum(1 for r in results[:n] if r.accepted)
        best_fitness = max(safe_fits) if any(math.isfinite(f) for f in safe_fits) else 0.0
        mean_imp = sum(improvements) / n
        return self._recombine_and_adapt(
            archive,
            candidates[:n],
            ranks,
            accepted_count,
            best_fitness,
            mean_imp,
        )


class OptimizingEmitter(BaseEmitter):
    """CMA-ME emitter ranking candidates strictly by objective fitness."""

    def __init__(
        self,
        dim: int,
        config: EmitterConfig | None = None,
        *,
        name: str = "optimizing",
        initial_mean: Sequence[float] | None = None,
    ) -> None:
        super().__init__(dim, config, name=name, initial_mean=initial_mean)

    def ask(
        self,
        archive: CVTArchive,
        batch_size: int | None = None,
    ) -> list[tuple[float, ...]]:
        bs = self._config.batch_size if batch_size is None else max(1, int(batch_size))
        return self._sample_candidates(archive, self._mean, bs)

    def tell(
        self,
        archive: CVTArchive,
        candidates: Sequence[Sequence[float]],
        fitnesses: Sequence[float],
        results: Sequence[CVTInsertResult],
    ) -> EmitterStepResult:
        n = min(len(candidates), len(fitnesses), len(results))
        if n == 0:
            return self._recombine_and_adapt(archive, (), (), 0, 0.0, 0.0)
        safe_fits = [float(f) if math.isfinite(float(f)) else -math.inf for f in fitnesses[:n]]
        improvements = [
            float(r.improvement_delta) if r.accepted and math.isfinite(r.improvement_delta) else 0.0
            for r in results[:n]
        ]
        ranks = sorted(range(n), key=lambda i: safe_fits[i], reverse=True)
        accepted_count = sum(1 for r in results[:n] if r.accepted)
        best_fitness = max(safe_fits) if any(math.isfinite(f) for f in safe_fits) else 0.0
        mean_imp = sum(improvements) / n
        return self._recombine_and_adapt(
            archive,
            candidates[:n],
            ranks,
            accepted_count,
            best_fitness,
            mean_imp,
        )


class RandomDirectionEmitter(BaseEmitter):
    """CMA-ME emitter exploring along random unit directions from existing elites."""

    def __init__(
        self,
        dim: int,
        config: EmitterConfig | None = None,
        *,
        name: str = "random_direction",
        initial_mean: Sequence[float] | None = None,
    ) -> None:
        super().__init__(dim, config, name=name, initial_mean=initial_mean)
        self._last_direction: tuple[float, ...] = tuple(
            1.0 / math.sqrt(dim) for _ in range(dim)
        )

    def _draw_unit_direction(self) -> tuple[float, ...]:
        vec = [self._rng.gauss(0.0, 1.0) for _ in range(self._dim)]
        norm = math.sqrt(sum(v * v for v in vec))
        if norm <= 0.0 or not math.isfinite(norm):
            return tuple(1.0 / math.sqrt(self._dim) for _ in range(self._dim))
        return tuple(v / norm for v in vec)

    def ask(
        self,
        archive: CVTArchive,
        batch_size: int | None = None,
    ) -> list[tuple[float, ...]]:
        bs = self._config.batch_size if batch_size is None else max(1, int(batch_size))
        base = self._select_base(archive)
        direction = self._draw_unit_direction()
        self._last_direction = direction
        return self._sample_candidates(archive, base, bs, direction=direction)

    def tell(
        self,
        archive: CVTArchive,
        candidates: Sequence[Sequence[float]],
        fitnesses: Sequence[float],
        results: Sequence[CVTInsertResult],
    ) -> EmitterStepResult:
        n = min(len(candidates), len(fitnesses), len(results))
        if n == 0:
            return self._recombine_and_adapt(archive, (), (), 0, 0.0, 0.0)
        safe_fits = [float(f) if math.isfinite(float(f)) else -math.inf for f in fitnesses[:n]]
        improvements = [
            float(r.improvement_delta) if r.accepted and math.isfinite(r.improvement_delta) else 0.0
            for r in results[:n]
        ]
        ranks = sorted(
            range(n),
            key=lambda i: (1 if results[i].accepted else 0, improvements[i], safe_fits[i]),
            reverse=True,
        )
        accepted_count = sum(1 for r in results[:n] if r.accepted)
        best_fitness = max(safe_fits) if any(math.isfinite(f) for f in safe_fits) else 0.0
        mean_imp = sum(improvements) / n
        return self._recombine_and_adapt(
            archive,
            candidates[:n],
            ranks,
            accepted_count,
            best_fitness,
            mean_imp,
        )


def _derive_emitter_config(base: EmitterConfig, seed_offset: int) -> EmitterConfig:
    return EmitterConfig(
        batch_size=base.batch_size,
        sigma_init=base.sigma_init,
        sigma_min=base.sigma_min,
        sigma_max=base.sigma_max,
        learning_rate=base.learning_rate,
        alpha=base.alpha,
        seed=base.seed + seed_offset,
    )


class CMAMEScheduler:
    """Round-robin multi-emitter CMA-ME / CMA-MAE scheduler over a CVTArchive."""

    def __init__(
        self,
        archive: CVTArchive,
        config: EmitterConfig | None = None,
        *,
        emitters: Sequence[BaseEmitter] | None = None,
    ) -> None:
        self._archive = archive
        self._config = config if config is not None else EmitterConfig()
        if emitters is not None:
            if len(emitters) < 1:
                raise ValueError("CMAMEScheduler requires at least one emitter")
            self._emitters = list(emitters)
        else:
            dim = archive.dim
            self._emitters = [
                ImprovementEmitter(dim, _derive_emitter_config(self._config, 0)),
                OptimizingEmitter(dim, _derive_emitter_config(self._config, 1)),
                RandomDirectionEmitter(dim, _derive_emitter_config(self._config, 2)),
            ]
        self._next_idx = 0
        self._step_count = 0

    @property
    def archive(self) -> CVTArchive:
        return self._archive

    @property
    def config(self) -> EmitterConfig:
        return self._config

    @property
    def emitters(self) -> tuple[BaseEmitter, ...]:
        return tuple(self._emitters)

    def ask(self) -> tuple[BaseEmitter, list[tuple[float, ...]]]:
        """Select the next emitter round-robin and ask it for a batch of candidates."""
        emitter = self._emitters[self._next_idx % len(self._emitters)]
        self._next_idx += 1
        candidates = emitter.ask(self._archive)
        return emitter, candidates

    def tell(
        self,
        emitter: BaseEmitter,
        candidates: Sequence[Sequence[float]],
        fitnesses: Sequence[float],
        results: Sequence[CVTInsertResult],
    ) -> EmitterStepResult:
        """Report evaluation outcomes back to the emitter."""
        return emitter.tell(self._archive, candidates, fitnesses, results)

    def step(
        self,
        eval_fn: Callable[[tuple[float, ...]], float],
        *,
        id_prefix: str = "cma",
    ) -> EmitterStepResult:
        """Execute one full ask -> evaluate -> signed-insert -> tell cycle."""
        emitter, candidates = self.ask()
        self._step_count += 1
        step_id = self._step_count
        fitnesses: list[float] = []
        results: list[CVTInsertResult] = []
        for idx, cand in enumerate(candidates):
            fitness = _norm_float(eval_fn(cand))
            candidate_id = f"{id_prefix}-{emitter.name}-{step_id}-{idx}"
            receipt = self._archive.mint_receipt(
                candidate_id=candidate_id,
                descriptor=cand,
                fitness=fitness,
            )
            res = self._archive.insert(
                candidate_id=candidate_id,
                descriptor=cand,
                fitness=fitness,
                receipt=receipt,
                generation=step_id,
                mutation_operator=emitter.name,
            )
            fitnesses.append(fitness)
            results.append(res)
        return self.tell(emitter, candidates, fitnesses, results)


__all__ = [
    "AdmissionReceipt",
    "BaseEmitter",
    "CMAMEScheduler",
    "CVTArchive",
    "CVTArchiveConfig",
    "CVTEliteEntry",
    "CVTInsertResult",
    "CVT_SCHEMA_VERSION",
    "CentroidVersionError",
    "DEFAULT_CVT_ARCHIVE_PATH",
    "DEFAULT_CVT_AXES",
    "DEFAULT_CVT_JOURNAL_PATH",
    "DEFAULT_SIGNING_KEY_DOMAIN",
    "EmitterConfig",
    "EmitterStepResult",
    "ImprovementEmitter",
    "OptimizingEmitter",
    "RandomDirectionEmitter",
    "UnsignedAdmissionError",
    "compute_centroid_version",
    "compute_descriptor_digest",
    "create_admission_receipt",
    "default_signing_key",
    "verify_admission_receipt",
]
